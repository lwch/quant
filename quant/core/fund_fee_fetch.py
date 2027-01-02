"""
fund_fee_fetch.py - 场外基金交易费率自动抓取（天天基金 F10 费率页）

数据来源
--------
https://fundf10.eastmoney.com/jjfl_{code}.html

解析内容
--------
- 申购费率：取最小金额档（散户档）。页面同时展示「原费率 | 天天基金优惠费率」，
  有优惠费率时优先采用优惠费率（与实际成交一致，如 A 类 1 折 0.08%）；固定金额
  「每笔 X 元」的档位不适用按比例费率引擎，跳过。
- 赎回费率：按持有自然日分档，转换为引擎 redemption_tiers 语义
  （持有天数 < max_days 适用该档费率，超出最高档为 0）。费率为 0 的档位丢弃。
- 销售服务费率：年费率，已逐日计入净值，引擎不重复扣减，仅作对照展示。

缓存策略
--------
data/cache/fund_fees/{code}.json，TTL 30 天（费率极少变动）。抓取失败时若有
过期缓存则回退使用过期缓存，否则返回 None（由 fund_fee_config 回退到份额类别
默认费率）。任何失败都不抛出异常，保证回测/模拟盘不被网络问题阻塞。

本模块不 import quant.core.config，避免循环引用；缓存目录约定与 config.CACHE_DIR
保持一致（BASE_DIR / data / cache / fund_fees）。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parents[2]
FEE_CACHE_DIR = BASE_DIR / "data" / "cache" / "fund_fees"
FEE_TTL_SECONDS = 30 * 86400  # 费率极少变动，30 天刷新一次
_JJFL_URL = "https://fundf10.eastmoney.com/jjfl_{code}.html"

_MEMO: dict[str, tuple[float, dict | None]] = {}  # code -> (ts, fee) 进程内短缓存
_MEMO_TTL = 300
_MEMO_LOCK = threading.Lock()

_RATE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)
_CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def _strip_tags(html: str) -> str:
    """去掉标签与 HTML 实体，保留纯文本。"""
    text = re.sub(r"<[^>]+>", "", html)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    return text.strip()


def _section(html: str, title: str) -> str | None:
    """定位 h4 标题为 title 的费率表格区块（到该区块第一个 </table>）。"""
    i = html.find(f">{title}<")
    if i < 0:
        return None
    j = html.find("</table>", i)
    return html[i:j] if j > 0 else None


def _parse_rate(text: str) -> float | None:
    m = _RATE_RE.search(text)
    return float(m.group(1)) / 100 if m else None


def _parse_purchase(section: str) -> float | None:
    """申购费率：取最小金额档，优先天天基金优惠费率；跳过「每笔 X 元」固定档。"""
    for row in _ROW_RE.findall(section):
        cells = _CELL_RE.findall(row)
        if len(cells) < 2:
            continue
        cell = cells[1]
        if "每笔" in cell:
            continue
        # 页面格式：原费率 | 优惠费率（有优惠时原费率在 <strike> 内）
        if "|" in cell:
            cell = cell.split("|")[-1]
        rate = _parse_rate(cell)
        if rate is not None:
            return rate
    return None


def _parse_period(text: str) -> tuple[int | None, int | None]:
    """解析持有期限描述，返回 (lower, upper) 天（闭区间，None 表示开放）。"""
    text = text.replace(" ", "").replace(",", "，")
    m = re.match(r"^(?:持有)?不满?于(\d+)天$", text)
    if m:
        return None, int(m.group(1)) - 1
    m = re.match(r"^小于等于(\d+)天$", text)
    if m:
        return None, int(m.group(1))
    m = re.match(r"^小于(\d+)天$", text)
    if m:
        return None, int(m.group(1)) - 1
    m = re.match(r"^大于等于(\d+)天，小于等于(\d+)天$", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.match(r"^大于等于(\d+)天，小于(\d+)天$", text)
    if m:
        return int(m.group(1)), int(m.group(2)) - 1
    m = re.match(r"^大于等于(\d+)天$", text)
    if m:
        return int(m.group(1)), None
    return None, None


def _parse_redemption(section: str) -> list[dict]:
    """赎回费率分档 → 引擎 redemption_tiers（持有 < max_days 适用该档，超出为 0）。

    费率为 0 的档位丢弃（引擎按顺序取第一个命中的档位，保留 0 档会错误屏蔽
    后续非零档）；开放式末档若费率非零，用超大 max_days 表达。
    """
    tiers: list[tuple[int, float]] = []
    for row in _ROW_RE.findall(section):
        cells = _CELL_RE.findall(row)
        if len(cells) < 2:
            continue
        rate = _parse_rate(_strip_tags(cells[1]))
        if rate is None:
            continue
        lower, upper = _parse_period(_strip_tags(cells[0]))
        if upper is None:
            if rate > 0:
                tiers.append((10**6, rate))
            continue
        if rate > 0 and upper >= 0:
            tiers.append((upper + 1, rate))
    # 按持有天数升序，同档去重
    tiers.sort(key=lambda t: t[0])
    return [{"max_days": d, "fee": f} for d, f in dict(tiers).items()]


def _parse_sales_service(html: str) -> float | None:
    m = re.search(r"销售服务费率</td>\s*<td[^>]*>([\d.]+)%", html)
    return float(m.group(1)) / 100 if m else None


def fetch_fund_fee(code: str) -> dict | None:
    """抓取单只基金的费率配置；页面缺失或解析失败返回 None。"""
    code = str(code)
    import requests

    try:
        r = requests.get(
            _JJFL_URL.format(code=code),
            timeout=10,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
                )
            },
        )
        r.raise_for_status()
        html = r.text
    except Exception as exc:
        logger.warning("基金 %s 费率页抓取失败：%s", code, exc)
        return None

    try:
        purchase = _parse_purchase(_section(html, "申购费率") or "")
        tiers = _parse_redemption(_section(html, "赎回费率") or "")
        sales_service = _parse_sales_service(html)
    except Exception as exc:
        logger.warning("基金 %s 费率解析失败：%s", code, exc)
        return None

    if purchase is None and not tiers:
        logger.warning("基金 %s 费率页无可识别的申购/赎回费率", code)
        return None

    return {
        "purchase_fee": purchase,
        "sales_service_fee": sales_service,
        "redemption_tiers": tiers,
        "source_site": "天天基金网（费率来源基金公司公告）",
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _read_cache(code: str) -> dict | None:
    path = FEE_CACHE_DIR / f"{code}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _write_cache(code: str, fee: dict) -> None:
    try:
        FEE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = FEE_CACHE_DIR / f"{code}.json"
        path.write_text(json.dumps(fee, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except Exception as exc:
        logger.warning("基金 %s 费率缓存写入失败：%s", code, exc)


def cached_fund_fee(code: str, force: bool = False) -> dict | None:
    """带缓存的费率获取：缓存新鲜（TTL 内）直接用，否则抓取并落盘。

    抓取失败时回退过期缓存；连过期缓存都没有则返回 None，由调用方
    （fund_fee_config）回退份额类别默认费率。进程内 5 分钟短缓存避免同一次
    回测/页面刷新重复请求。
    """
    code = str(code)
    now = time.time()
    with _MEMO_LOCK:
        memo = _MEMO.get(code)
        if memo and not force and now - memo[0] < _MEMO_TTL:
            return memo[1]

    fee: dict | None = None
    cache = _read_cache(code)
    fresh = bool(cache) and not force and (
        now - (cache.get("_ts") or 0) < FEE_TTL_SECONDS
    )
    if fresh:
        fee = cache
    else:
        fee = fetch_fund_fee(code)
        if fee is not None:
            fee = dict(fee)
            fee["_ts"] = now
            _write_cache(code, fee)
        elif cache:
            # 抓取失败回退过期缓存，并把过期时间戳顺延，避免每次都重新请求
            fee = dict(cache)
            fee["_ts"] = now
            fee["stale"] = True
            _write_cache(code, fee)
            logger.info("基金 %s 费率抓取失败，使用过期缓存（fetched_at=%s）",
                        code, cache.get("fetched_at"))

    with _MEMO_LOCK:
        _MEMO[code] = (now, fee)
    return fee
