"""
notify.py - 微信推送配置与消息发送

支持三种可直接推送到微信的通道：
  1. wecom_bot  : 企业微信群机器人 Webhook（markdown 消息，推送到企业微信/微信群）
  2. serverchan : Server酱 Turbo（SendKey，推送到个人微信服务号）
  3. custom     : 自定义 HTTP Webhook（POST JSON {"title":..., "content":...}）

配置保存在本机 data/wechat_config.json（不入库，权限 0600），
通过 Web 页面「微信推送配置」卡片维护；定时任务调用 send_daily_signal() 推送模拟信号。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

import config
import data
import engine
import strategies

CONFIG_PATH = Path(
    os.environ.get("WECHAT_CONFIG_PATH") or (config.BASE_DIR / "data" / "wechat_config.json")
)

CHANNELS = {
    "wecom_bot": "企业微信群机器人",
    "serverchan": "Server酱（个人微信）",
    "custom": "自定义 Webhook",
}

DEFAULT_CONFIG = {
    "enabled": False,
    "channel": "wecom_bot",
    "webhook_url": "",
    "send_key": "",
    "custom_url": "",
    "last_sent_at": None,
    "last_status": "",
}

_EDITABLE = ("enabled", "channel", "webhook_url", "send_key", "custom_url")


def load_config() -> dict:
    """读取本地微信配置；文件缺失或损坏时返回默认值。"""
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                cfg.update({k: stored[k] for k in DEFAULT_CONFIG if k in stored})
        except (OSError, ValueError):
            pass
    if cfg["channel"] not in CHANNELS:
        cfg["channel"] = "wecom_bot"
    cfg["enabled"] = bool(cfg["enabled"])
    return cfg


def save_config(patch: dict) -> dict:
    """更新配置并落盘（0600）。空字符串或脱敏占位符不会覆盖已有凭据。"""
    cfg = load_config()
    for key in _EDITABLE:
        if key not in patch:
            continue
        val = patch[key]
        if key == "enabled":
            cfg[key] = bool(val)
        elif key == "channel":
            if str(val) in CHANNELS:
                cfg[key] = str(val)
        else:
            s = str(val or "").strip()
            if not s or "****" in s:
                continue  # 留空或脱敏值 = 保持原凭据不变
            cfg[key] = s
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    return cfg


def clear_target() -> dict:
    """清除当前渠道凭据。"""
    cfg = load_config()
    ch = cfg["channel"]
    field = {"wecom_bot": "webhook_url", "serverchan": "send_key", "custom": "custom_url"}[ch]
    cfg[field] = ""
    cfg["enabled"] = False
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    return cfg


def _mask(text: str) -> str:
    """脱敏展示，仅保留头尾少量字符。"""
    if not text:
        return ""
    if len(text) <= 12:
        return text[:2] + "****" + text[-2:]
    return text[:8] + "****" + text[-6:]


def public_config() -> dict:
    """返回给前端的脱敏配置（不泄露完整 Webhook URL / SendKey）。"""
    cfg = load_config()
    ch = cfg["channel"]
    field = {"wecom_bot": "webhook_url", "serverchan": "send_key", "custom": "custom_url"}[ch]
    return {
        "enabled": cfg["enabled"],
        "channel": ch,
        "channels": CHANNELS,
        "configured": bool(cfg[field]),
        "masked_target": _mask(cfg[field]),
        "last_sent_at": cfg["last_sent_at"],
        "last_status": cfg["last_status"],
        "config_file": (
            str(CONFIG_PATH.relative_to(config.BASE_DIR))
            if CONFIG_PATH.is_relative_to(config.BASE_DIR) else str(CONFIG_PATH)
        ),
    }


def _target_of(cfg: dict) -> str:
    ch = cfg["channel"]
    field = {"wecom_bot": "webhook_url", "serverchan": "send_key", "custom": "custom_url"}[ch]
    return str(cfg.get(field) or "").strip()


def _http_post(url: str, body: bytes, content_type: str) -> tuple[bool, str]:
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": content_type}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return True, raw[:500]
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:300]}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def send_message(title: str, content: str, cfg: dict | None = None) -> dict:
    """按当前配置发送一条微信消息，返回 {success, message}。"""
    cfg = cfg or load_config()
    ch = cfg["channel"]
    target = _target_of(cfg)
    if not target:
        return {"success": False, "message": f"尚未配置{CHANNELS[ch]}的凭据"}
    if not cfg["enabled"]:
        return {"success": False, "message": "微信推送未启用，请先勾选「启用推送」"}

    if ch == "wecom_bot":
        if not target.startswith(("http://", "https://")):
            return {"success": False, "message": "企业微信 Webhook 需以 http(s):// 开头"}
        md = f"### {title}\n{content}"[:4000]
        ok, raw = _http_post(
            target,
            json.dumps({"msgtype": "markdown", "markdown": {"content": md}}, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )
        msg = "发送成功" if ok else f"发送失败：{raw}"
        if ok:
            try:
                res = json.loads(raw)
                if res.get("errcode") not in (0, None):
                    ok, msg = False, f"企业微信返回错误：{res.get('errmsg', raw)}"
            except ValueError:
                pass
    elif ch == "serverchan":
        key = target.removeprefix("https://sctapi.ftqq.com/").removesuffix(".send")
        url = f"https://sctapi.ftqq.com/{key}.send"
        form = urllib.parse.urlencode({"title": title[:100], "desp": content[:6000]}).encode("utf-8")
        ok, raw = _http_post(url, form, "application/x-www-form-urlencoded; charset=utf-8")
        msg = "发送成功" if ok else f"发送失败：{raw}"
        if ok:
            try:
                res = json.loads(raw)
                if res.get("code") not in (0, 200, None):
                    ok, msg = False, f"Server酱返回错误：{res.get('message', raw)}"
            except ValueError:
                pass
    else:  # custom
        if not target.startswith(("http://", "https://")):
            return {"success": False, "message": "自定义 Webhook 需以 http(s):// 开头"}
        ok, raw = _http_post(
            target,
            json.dumps({"title": title, "content": content}, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )
        msg = "发送成功" if ok else f"发送失败：{raw}"

    cfg["last_sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cfg["last_status"] = ("成功" if ok else "失败") + " · " + msg[:120]
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    return {"success": ok, "message": msg}


def build_daily_signal_message() -> tuple[str, str]:
    """用最新交易日行情生成模拟盘信号（不依赖 Web 服务常驻）。"""
    codes = list(config.SECTOR_ETFS.keys())
    universe, meta = data.load_universe(codes, config.DATA_CONFIG["start"], config.DATA_CONFIG["end"])
    trade_cfg = dict(config.TRADE_CONFIG)
    risk_cfg = dict(config.RISK_CONFIG)
    lines = [
        f"数据源：{meta.get('source', '未知')} · 行情截止：{meta.get('end', '未知')}",
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]
    as_of = ""
    for name, label in (("cycle_rotation", "牛熊轮动"), ("monthly_rebalance", "月末再平衡")):
        sim = engine.SimAccount(universe, strategies.build_strategy(name), trade_cfg, risk_cfg)
        sig = sim.get_signal()
        as_of = as_of or sig["as_of"]
        cur = sig["current_positions"]
        tgt = sig["target_weights_next_day"]
        orders = sig["orders"]
        cur_s = "、".join(f"{config.etf_name(c)} {p['shares']:.0f}份" for c, p in cur.items()) or "空仓"
        tgt_s = "、".join(f"{config.etf_name(c)} {w*100:.0f}%" for c, w in tgt.items()) or "空仓"
        ord_s = "、".join(f"{o['action']}{o['name']}" for o in orders) or "无调仓"
        lines += [
            f"**{label}**",
            f"模拟权益 ¥{sig['final_equity']:,.2f} · 现金 ¥{sig['cash']:,.2f}（信号日 {sig['as_of']}）",
            f"当前持仓：{cur_s}",
            f"次日目标：{tgt_s}",
            f"待执行订单：{ord_s}",
            "",
        ]
    rc = risk_cfg
    lines.append(
        f"风控：个股止损 {rc['stop_loss']*100:.0f}% · 移动止盈回撤 {rc['take_profit_trail']*100:.0f}% · "
        f"冷却 {rc['take_profit_cooldown']} 日 · 高位门槛 {rc['take_profit_min_gap']*100:.0f}%"
    )
    title = f"📊 ETF 模拟信号 · {as_of or datetime.now().strftime('%Y-%m-%d')}"
    return title, "\n".join(lines)


def send_daily_signal(cfg: dict | None = None) -> dict:
    """生成并推送当日模拟盘信号；返回发送结果与消息正文。"""
    title, content = build_daily_signal_message()
    res = send_message(title, content, cfg)
    return {**res, "title": title, "content": content}
