"""
archive.py - 每日日报自动存档（生成自包含离线 HTML 文件）

复用 web/pages/report.html 的样式与前端渲染逻辑：把当日 /api/report 的数据内联进页面，
去掉 PWA 外链与交互按钮，产出无需联网、无需访问内网服务即可打开的完整日报 HTML。

存档目录默认为 output/reports（Docker 下由 REPORT_ARCHIVE_DIR 指向持久化卷 /app/reports）；
文件名按报告数据所在日期（as_of，即最新交易日）命名：ETF区间报告-日报-YYYY-MM-DD.html，
同一数据日期重复运行覆盖同一文件，与保存当天无关。支持按文件名删除指定存档或清空全部存档；
每次存档成功后自动滚动清理，仅保留最近 N 份（默认 100，环境变量 REPORT_ARCHIVE_KEEP
提供部署级初始值，设置页「全局配置」可覆盖并立即生效）。
"""

from __future__ import annotations

import html
import json
import os
import re
from datetime import datetime
from pathlib import Path

from quant.core import config
from quant.reports import market_report

ARCHIVE_DIR = Path(
    os.environ.get("REPORT_ARCHIVE_DIR")
    or (config.OUTPUT_DIR / "reports")
)
REPORT_HTML = config.BASE_DIR / "web" / "pages" / "report.html"
SAFE_NAME = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff._-]+\.html$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATE_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})")
# 保留常量以兼容旧引用；实际清理上限每次读取全局配置，支持页面修改后立即生效
KEEP_LIMIT = config.DEFAULT_ARCHIVE_KEEP


def keep_limit() -> int:
    """当前生效的日报存档保留份数（全局配置优先，其次环境变量/默认值）。"""
    return int(config.archive_config()["keep"])


def _valid_day(value) -> str | None:
    """校验并返回 YYYY-MM-DD 日期字符串，非法时返回 None。"""
    s = str(value or "")
    if not DAY_RE.match(s):
        return None
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        return None
    return s

_INIT_BLOCK = (
    'var QP = new URLSearchParams(location.search);\n'
    'var INIT_PERIOD = QP.get("period");\n'
    'load(["daily", "weekly", "monthly"].indexOf(INIT_PERIOD) >= 0 ? INIT_PERIOD : "daily");\n'
    'if("serviceWorker" in navigator){ navigator.serviceWorker.register("/sw.js"); }'
)


def build_offline_html(d: dict, period: str = "daily") -> str:
    """把报告数据与 web/pages/report.html 打包成单文件离线 HTML。"""
    src = REPORT_HTML.read_text(encoding="utf-8")
    if _INIT_BLOCK not in src:
        raise RuntimeError("report.html 初始化脚本结构已变化，无法生成离线存档")

    as_of = str(d.get("as_of") or "—")
    generated_at = str(d.get("generated_at") or "")
    period_label = {"daily": "日报", "weekly": "周报", "monthly": "月报"}.get(period, "日报")
    title = f"ETF区间报告-{period_label}-{as_of}"
    badge = f"每日自动存档 · {period_label} · 数据截至 {as_of} · 无需联网或访问内网服务"
    foot = (
        f"ETF量化 · 数据截至 {as_of} · 生成于 {generated_at or '—'} "
        "· 本页面为离线快照，可直接在微信或浏览器中打开查看"
    )

    # 隐藏顶栏交互按钮、周期切换与分享弹窗，仅保留静态报告内容
    extra_css = (
        "\n#status,.hd-tabs,.dlg-mask,.poster-lb,.save-toast,.nav-group,"
        "#hTop,#hAll,#chartBtn,#tableBtn{display:none!important}"
    )
    src = src.replace("</style>", extra_css + "\n</style>", 1)
    src = re.sub(r'<link rel="manifest"[^>]*>\s*', "", src, count=1)
    src = re.sub(r'<link rel="apple-touch-icon"[^>]*>\s*', "", src, count=1)
    # 离线存档不显示顶栏，移除公共头部与主题的外链/初始化脚本，保持单文件自包含
    for pat in (
        r'<link rel="stylesheet" href="/header\.css">\s*',
        r'<link rel="stylesheet" href="/theme\.css">\s*',
        r'<script>window\.HEADER=[\s\S]*?;</script>\s*',
        r'<script src="/header\.js"></script>\s*',
        r'<script src="/theme\.js"></script>\s*',
    ):
        src = re.sub(pat, "", src, count=1)
    src = src.replace(
        "<title>ETF量化 · 区间涨跌报告</title>",
        "<title>" + html.escape(title) + "</title>",
        1,
    )

    # JSON 内联时转义 "</"，防止数据中出现 </script> 提前闭合
    data_json = json.dumps(d, ensure_ascii=False).replace("</", "<\\/")
    init = (
        "var ARCHIVE_DATA = " + data_json + ";\n"
        "state.period = " + json.dumps(period) + ";\n"
        "render(ARCHIVE_DATA);\n"
        "var __bd = document.createElement('div'); __bd.className = 'offline-badge'; "
        "__bd.textContent = " + json.dumps(badge, ensure_ascii=False) + ";\n"
        "document.querySelector('.wrap').insertBefore(__bd, document.getElementById('content'));\n"
        "var __ft = document.createElement('div'); __ft.className = 'offline-foot'; "
        "__ft.textContent = " + json.dumps(foot, ensure_ascii=False) + ";\n"
        "document.getElementById('content').appendChild(__ft);"
    )
    return src.replace(_INIT_BLOCK, init, 1)


def archive_path(day: str | None = None, as_of: str | None = None) -> Path:
    """返回日报存档路径：优先用报告数据日期 as_of，其次 day，最后回退运行当天。"""
    target = _valid_day(as_of) or _valid_day(day) or datetime.now().strftime("%Y-%m-%d")
    return ARCHIVE_DIR / f"ETF区间报告-日报-{target}.html"


def list_archives(limit: int | None = None) -> list[dict]:
    """按数据日期（文件名中的日期）倒序返回已存档的日报文件信息。

    limit 为 None 时返回全部，由调用方（前端分页）控制展示范围。
    """
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for p in ARCHIVE_DIR.glob("*.html"):
        if not SAFE_NAME.match(p.name):
            continue
        st = p.stat()
        m = DATE_NAME.search(p.name)
        files.append({
            "name": p.name,
            "date": m.group(1) if m else "",
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    files.sort(key=lambda x: (x["date"] or x["mtime"][:10], x["mtime"]), reverse=True)
    return files[:limit] if limit is not None else files


def prune_archives(keep: int | None = None) -> list[str]:
    """滚动清理旧存档：按数据日期倒序仅保留最新 keep 份，返回被删除的文件名。"""
    limit = max(1, int(keep)) if keep is not None else keep_limit()
    overflow = list_archives()[limit:]
    deleted = []
    for item in overflow:
        name = item["name"]
        if not SAFE_NAME.match(name):
            continue
        p = ARCHIVE_DIR / name
        try:
            p.unlink()
            deleted.append(name)
        except OSError:
            continue
    return deleted


def get_archive_path(filename: str) -> Path | None:
    """安全解析存档文件名，防止目录穿越。"""
    if not SAFE_NAME.match(filename or ""):
        return None
    p = ARCHIVE_DIR / filename
    return p if p.is_file() else None


def save_daily_report(force: bool = False, day: str | None = None) -> dict:
    """生成并保存日报 HTML 存档（以数据日期 as_of 命名，原子替换避免半写入）。"""
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    d = market_report.build_report(period="daily", refresh=force)
    as_of = _valid_day(d.get("as_of")) or _valid_day(day) or datetime.now().strftime("%Y-%m-%d")
    path = archive_path(as_of=as_of)
    if path.exists() and not force:
        pruned = prune_archives()
        msg = f"数据截至 {as_of} 的日报已存档：{path.name}"
        if pruned:
            msg += f"（已清理 {len(pruned)} 份旧存档）"
        return {
            "success": True,
            "skipped": True,
            "filename": path.name,
            "path": str(path),
            "as_of": as_of,
            "size": path.stat().st_size,
            "pruned": pruned,
            "message": msg,
        }
    content = build_offline_html(d, "daily")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    pruned = prune_archives()
    msg = f"已保存日报存档：{path.name}（数据截至 {as_of}）"
    if pruned:
        msg += f"（已清理 {len(pruned)} 份旧存档）"
    return {
        "success": True,
        "skipped": False,
        "filename": path.name,
        "path": str(path),
        "as_of": as_of,
        "size": path.stat().st_size,
        "pruned": pruned,
        "message": msg,
    }


def delete_archive(filename: str) -> dict:
    """删除指定的日报存档（仅允许存档目录内的合规 .html 文件）。"""
    p = get_archive_path(filename)
    if not p:
        return {"success": False, "error": "存档文件不存在或文件名非法"}
    try:
        p.unlink()
    except OSError as exc:  # noqa: BLE001
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    return {"success": True, "deleted": [p.name], "count": 1,
            "message": f"已删除存档：{p.name}"}


def clear_archives() -> dict:
    """清空全部合规的日报存档文件（不影响目录内其它文件）。"""
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    deleted = []
    for p in sorted(ARCHIVE_DIR.glob("*.html")):
        if not SAFE_NAME.match(p.name):
            continue
        try:
            p.unlink()
            deleted.append(p.name)
        except OSError:
            continue
    return {"success": True, "deleted": deleted, "count": len(deleted),
            "message": f"已清空 {len(deleted)} 份日报存档"}
