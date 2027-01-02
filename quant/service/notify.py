"""
notify.py - 微信推送配置与消息发送

支持五种可直接推送到微信的通道：
  1. wecom_bot      : 企业微信群机器人 Webhook（markdown 消息，推送到企业微信/微信群）
  2. serverchan     : Server酱 Turbo（SendKey，推送到个人微信服务号）
  3. pushplus_direct: PushPlus 一对一消息（Token，不填 to 发给自己；填好友令牌则发好友消息）
  4. pushplus       : PushPlus 一对多消息（Token + 群组编码 topic，推送给群内所有成员；
                      多个群组用逗号分隔逐个发送）
  5. custom         : 自定义 HTTP Webhook（POST JSON {"title":..., "content":...}）

配置保存在本机 data/wechat_config.json（不入库，权限 0600），
通过 Web 页面「微信推送配置」卡片维护；定时任务调用 send_daily_signal() 推送模拟信号。
"""

from __future__ import annotations

import html
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from quant.core import config, data, engine, strategies
from quant.reports import bull_radar

CONFIG_PATH = Path(
    os.environ.get("WECHAT_CONFIG_PATH") or (config.BASE_DIR / "data" / "wechat_config.json")
)

CHANNELS = {
    "wecom_bot": "企业微信群机器人",
    "serverchan": "Server酱（个人微信）",
    "pushplus_direct": "PushPlus（一对一/好友）",
    "pushplus": "PushPlus（一对多/群组）",
    "custom": "自定义 Webhook",
}

# 每个渠道的主凭据字段（第 0 个）与附属字段
CHANNEL_FIELDS = {
    "wecom_bot": ("webhook_url",),
    "serverchan": ("send_key",),
    "pushplus_direct": ("pushplus_token", "pushplus_to"),
    "pushplus": ("pushplus_token", "pushplus_topic"),
    "custom": ("custom_url",),
}

DEFAULT_CONFIG = {
    "enabled": False,
    "channel": "wecom_bot",
    "webhook_url": "",
    "send_key": "",
    "custom_url": "",
    "pushplus_token": "",
    "pushplus_to": "",
    "pushplus_topic": "",
    "last_sent_at": None,
    "last_status": "",
}

_EDITABLE = (
    "enabled", "channel", "webhook_url", "send_key", "custom_url",
    "pushplus_token", "pushplus_to", "pushplus_topic",
)

# PushPlus 接口返回码说明（https://www.pushplus.plus/push2.html）
PUSHPLUS_ERRORS = {
    888: "积分不足，需充值",
    900: "账号发送受限（请求次数过多）",
    903: "无效的用户令牌",
    905: "账户未实名认证，无法调用发送接口",
}
PUSHPLUS_URL = os.environ.get("PUSHPLUS_API_URL") or "https://www.pushplus.plus/send"
PUSHPLUS_CHANNELS = ("pushplus_direct", "pushplus")


def _pushplus_error(code, detail: str) -> str:
    hint = PUSHPLUS_ERRORS.get(code) or PUSHPLUS_ERRORS.get(str(code), "")
    return (
        f"PushPlus 返回错误 code={code}"
        + (f"（{hint}）" if hint else "")
        + f"：{detail}"
    )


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
            if key in ("pushplus_topic", "pushplus_to"):
                # 群组编码 / 好友令牌允许清空（逗号分隔多项并规范化）
                cfg[key] = ",".join(x.strip() for x in s.split(",") if x.strip())
                continue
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
    """清除当前渠道凭据（PushPlus 同时清除好友令牌或群组编码）。"""
    cfg = load_config()
    for field in CHANNEL_FIELDS[cfg["channel"]]:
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
    """返回给前端的脱敏配置（不泄露完整 Webhook URL / SendKey / Token）。"""
    cfg = load_config()
    ch = cfg["channel"]
    target = _target_of(cfg)
    data = {
        "enabled": cfg["enabled"],
        "channel": ch,
        "channels": CHANNELS,
        "configured": bool(target),
        "masked_target": _mask(target),
        "last_sent_at": cfg["last_sent_at"],
        "last_status": cfg["last_status"],
        "config_file": (
            str(CONFIG_PATH.relative_to(config.BASE_DIR))
            if CONFIG_PATH.is_relative_to(config.BASE_DIR) else str(CONFIG_PATH)
        ),
    }
    # PushPlus 一对一/一对多共用同一个 Token，切换通道时前端仍需显示其配置状态
    data["pushplus_token_masked"] = _mask(cfg["pushplus_token"])
    data["pushplus_configured"] = bool(cfg["pushplus_token"])
    if ch in ("pushplus_direct", "pushplus"):
        data["pushplus_to"] = cfg["pushplus_to"]
        data["pushplus_topic"] = cfg["pushplus_topic"]
    return data


def _target_of(cfg: dict) -> str:
    return str(cfg.get(CHANNEL_FIELDS[cfg["channel"]][0]) or "").strip()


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


def _send_pushplus_once(body: dict, label: str) -> tuple[bool, str]:
    """发一次 PushPlus 请求并解析返回码（code=200 仅代表请求已受理）。"""
    ok, raw = _http_post(
        PUSHPLUS_URL,
        json.dumps(body, ensure_ascii=False).encode("utf-8"),
        "application/json; charset=utf-8",
    )
    if not ok:
        return False, f"{label}：发送失败 {raw}"
    try:
        res = json.loads(raw)
    except ValueError:
        res = {}
    code = res.get("code")
    if code == 200 or str(code) == "200":
        return True, f"{label}：请求已受理（流水号 {res.get('data', '')}）"
    return False, f"{label}：{_pushplus_error(code, res.get('msg') or raw)}"


def send_message(
    title: str, content: str, cfg: dict | None = None, template: str | None = None
) -> dict:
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
    elif ch in ("pushplus_direct", "pushplus"):
        # PushPlus 三种消息方式：不传 topic/to = 一对一发给自己；to = 好友消息；topic = 一对多群组消息。
        # 官方限制 topic 与 to 不能共用（同时传入时优先 topic），因此按所选通道只传对应字段。
        base = {
            "token": target,
            "title": title[:100],
            "content": content[:6000],
            "template": template if template in ("html", "markdown", "txt") else "markdown",
        }
        if ch == "pushplus_direct":
            friends = [
                x.strip() for x in str(cfg.get("pushplus_to") or "").split(",") if x.strip()
            ]
            body = dict(base)
            if friends:
                body["to"] = ",".join(friends)
                label = f"好友消息（{len(friends)} 位）"
            else:
                label = "一对一（发给自己）"
            ok, msg = _send_pushplus_once(body, label)
        else:
            topics = [
                t.strip() for t in str(cfg.get("pushplus_topic") or "").split(",") if t.strip()
            ] or [""]
            ok, parts = True, []
            for topic in topics:
                body = dict(base)
                if topic:
                    body["topic"] = topic
                one_ok, part = _send_pushplus_once(
                    body, f"群组 {topic}" if topic else "一对一（发给自己）"
                )
                ok = ok and one_ok
                parts.append(part)
            msg = "；".join(parts)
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


def collect_daily_signal() -> dict:
    """用最新交易日行情生成模拟盘信号数据（不依赖 Web 服务常驻）。

    定时推送前按「最新交易日」补抓：严格模式下只要标的缓存落后于数据源
    已披露的最新交易日，就只重新抓取这些标的并写回缓存，确保推送的是当日收盘数据。
    """
    saved = config.load_global_config()["backtest"]
    extra_codes = set()
    for p in saved["params"].values():
        for k in config.CODE_PARAM_KEYS:
            if p.get(k):
                extra_codes.add(config.normalize_code(p[k]))
    codes = list(dict.fromkeys(list(config.SECTOR_ETFS.keys()) + sorted(extra_codes)))
    universe, meta = data.load_universe(
        codes, config.DATA_CONFIG["start"], config.DATA_CONFIG["end"], strict_latest=True
    )
    trade_cfg = config.trade_config()
    if saved.get("initial_capital"):
        trade_cfg = {**trade_cfg, "initial_capital": float(saved["initial_capital"])}
    risk_cfg = config.effective_risk_config()
    labels = {
        "cycle_rotation": "牛熊轮动",
        "monthly_rebalance": "月末再平衡",
        "dividend_swing": "基金高抛低吸",
    }
    # 每日模拟盘始终覆盖全部内置策略，只沿用最近一次回测保存的参数/风控/资金，
    # 不因单次只回测了某一个策略而减少推送内容。
    names = list(labels)
    strategies_data = []
    as_of = ""
    for name in names:
        label = labels.get(name, name)
        strat = strategies.build_strategy(name, config.effective_strategy_params(name))
        sim = engine.SimAccount(universe, strat, trade_cfg, risk_cfg)
        sig = sim.get_signal()
        as_of = as_of or sig["as_of"]
        cur = sig["current_positions"]
        tgt = sig["target_weights_next_day"]
        orders = sig["orders"]
        cur_s = "、".join(f"{config.etf_name(c)} {p['shares']:,.0f}份" for c, p in cur.items()) or "空仓"
        tgt_s = "、".join(f"{config.etf_name(c)} {w*100:.0f}%" for c, w in tgt.items()) or "空仓"
        ord_s = "、".join(f"{o['action']}{o['name']}" for o in orders) or "无调仓"
        strategies_data.append({
            "label": label,
            "as_of": sig["as_of"],
            "equity": sig["final_equity"],
            "cash": sig["cash"],
            "positions": cur_s,
            "targets": tgt_s,
            "orders": orders,
            "orders_text": ord_s,
        })
    return {
        "source": meta.get("source", "未知"),
        "end": meta.get("end", "未知"),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": as_of,
        "strategies": strategies_data,
        "risk": risk_cfg,
    }


def build_daily_signal_message(d: dict | None = None) -> tuple[str, str]:
    """生成纯文本/Markdown 格式的模拟盘信号（企业微信、Server酱、自定义 Webhook）。"""
    d = d or collect_daily_signal()
    lines = [
        f"数据源：{d['source']} · 行情截止：{d['end']}",
        f"生成时间：{d['generated_at']}",
        "",
    ]
    for s in d["strategies"]:
        lines += [
            f"**{s['label']}**",
            f"模拟权益 ¥{s['equity']:,.2f} · 现金 ¥{s['cash']:,.2f}（信号日 {s['as_of']}）",
            f"当前持仓：{s['positions']}",
            f"次日目标：{s['targets']}",
            f"待执行订单：{s['orders_text']}",
            "",
        ]
    rc = d["risk"]
    lines.append(
        f"风控：个股止损 {rc['stop_loss']*100:.0f}% · 移动止盈回撤 {rc['take_profit_trail']*100:.0f}% · "
        f"冷却 {rc['take_profit_cooldown']} 日 · 高位门槛 {rc['take_profit_min_gap']*100:.0f}%"
    )
    title = f"📊 ETF 模拟信号 · {d['as_of'] or datetime.now().strftime('%Y-%m-%d')}"
    return title, "\n".join(lines)


def _pill(text: str, bg: str, fg: str) -> str:
    """PushPlus HTML 标签胶囊（纯内联样式，兼容微信服务号渲染）。"""
    return (
        f'<span style="display:inline-block;background:{bg};color:{fg};padding:2px 8px;'
        f'margin:2px 4px 2px 0;border-radius:4px;font-size:12px">{html.escape(text)}</span>'
    )


def build_daily_signal_html(d: dict | None = None) -> tuple[str, str]:
    """生成 PushPlus HTML 卡片式模拟盘信号（template=html）。"""
    d = d or collect_daily_signal()
    esc = html.escape
    as_of = d["as_of"] or datetime.now().strftime("%Y-%m-%d")
    title = f"📊 ETF 模拟信号 · {as_of}"
    parts = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\','
        '\'Helvetica Neue\',Arial,sans-serif;color:#1f2937;font-size:14px;line-height:1.7;'
        'max-width:640px;margin:0 auto">',
        '<div style="background:#1e3a8a;color:#ffffff;padding:16px 18px;border-radius:10px">',
        '<div style="font-size:18px;font-weight:700;letter-spacing:.3px">📊 ETF 模拟盘信号</div>',
        f'<div style="font-size:12px;opacity:.85;margin-top:6px">信号日 {esc(as_of)} · '
        f'数据截止 {esc(d["end"])} · {esc(d["source"])}</div>',
        "</div>",
    ]
    palette = [("#1d4ed8", "#eff6ff"), ("#7c3aed", "#f5f3ff"), ("#0f766e", "#f0fdfa")]
    for idx, s in enumerate(d["strategies"]):
        accent, tint = palette[idx % len(palette)]
        targets_html = "".join(
            _pill(t.strip(), tint, accent) for t in s["targets"].split("、")
        ) if s["targets"] != "空仓" else '<span style="color:#94a3b8">空仓</span>'
        if not s["orders"]:
            orders_html = '<span style="color:#94a3b8">无调仓</span>'
        else:
            order_pills = []
            for o in s["orders"]:
                action = o["action"]
                if "买" in action:
                    bg, fg = "#fee2e2", "#b91c1c"  # 买入红色
                elif "卖" in action:
                    bg, fg = "#dcfce7", "#15803d"  # 卖出绿色
                else:
                    bg, fg = "#e0f2fe", "#0369a1"
                order_pills.append(_pill(f"{action} {o['name']}", bg, fg))
            orders_html = "".join(order_pills)
        parts += [
            f'<div style="border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;'
            f'margin-top:14px;background:#ffffff">',
            f'<div style="font-size:15px;font-weight:700;color:{accent};'
            f'border-left:4px solid {accent};padding-left:8px;margin-bottom:10px">{esc(s["label"])}</div>',
            '<div style="background:#f8fafc;border-radius:6px;padding:10px 12px;margin-bottom:10px">',
            '<div style="font-size:12px;color:#64748b">模拟权益</div>',
            f'<div style="font-size:21px;font-weight:700;color:#b91c1c;line-height:1.3">'
            f'¥{s["equity"]:,.2f}</div>',
            f'<div style="font-size:12px;color:#64748b;margin-top:2px">可用现金 ¥{s["cash"]:,.2f}'
            f' · 信号日 {esc(s["as_of"])}</div>',
            "</div>",
            '<table style="width:100%;border-collapse:collapse;font-size:13px">',
            f'<tr><td style="padding:5px 0;color:#64748b;width:76px">当前持仓</td>'
            f'<td style="padding:5px 0">{esc(s["positions"])}</td></tr>',
            f'<tr><td style="padding:5px 0;color:#64748b;vertical-align:top">次日目标</td>'
            f'<td style="padding:5px 0">{targets_html}</td></tr>',
            f'<tr><td style="padding:5px 0;color:#64748b;vertical-align:top">待执行订单</td>'
            f'<td style="padding:5px 0">{orders_html}</td></tr>',
            "</table>",
            "</div>",
        ]
    rc = d["risk"]
    parts += [
        '<div style="background:#f8fafc;border-left:3px solid #64748b;padding:9px 12px;'
        'border-radius:4px;margin-top:14px;font-size:12px;color:#475569">'
        "🛡️ 风控：个股止损 "
        f"{rc['stop_loss']*100:.0f}% · 移动止盈回撤 {rc['take_profit_trail']*100:.0f}% · "
        f"冷却 {rc['take_profit_cooldown']} 日 · 高位门槛 {rc['take_profit_min_gap']*100:.0f}%"
        "</div>",
        '<div style="font-size:11px;color:#94a3b8;margin-top:14px;text-align:center">'
        f"生成于 {esc(d['generated_at'])} · 模拟盘信号，仅供研究参考，不构成投资建议</div>",
        "</div>",
    ]
    return title, "".join(parts)


def build_test_html() -> tuple[str, str]:
    """生成 PushPlus HTML 测试卡片。"""
    title = "✅ ETF 量化系统 · 微信推送测试"
    content = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\','
        '\'Helvetica Neue\',Arial,sans-serif;color:#1f2937;font-size:14px;line-height:1.7;'
        'max-width:640px;margin:0 auto">'
        '<div style="background:#15803d;color:#ffffff;padding:16px 18px;border-radius:10px">'
        '<div style="font-size:18px;font-weight:700">✅ 推送通道已连通</div>'
        '<div style="font-size:12px;opacity:.85;margin-top:6px">PushPlus · ETF 量化回测系统</div>'
        "</div>"
        '<div style="border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px;margin-top:14px">'
        "每天将按「每日定时推送」设定的时间自动发送当日模拟盘信号与牛市雷达日报，"
        "包含各策略权益、持仓、次日目标、待执行订单、风控参数及贴近 260 日线的 ETF 清单。"
        "</div>"
        '<div style="font-size:11px;color:#94a3b8;margin-top:12px;text-align:center">'
        "模拟盘信号，仅供研究参考，不构成投资建议</div></div>"
    )
    return title, content


def send_bull_report(cfg: dict | None = None, threshold: float | None = None,
                     force: bool = False) -> dict:
    """刷新牛市雷达数据并推送当日微信报告（沿用设置页微信配置）。

    force=False 时复用当日已生成的雷达报告缓存（推送失败重试不会重复刷新行情）；
    force=True 强制重新拉取观察池与 200 只 ETF 日线后再推送。
    """
    cfg = cfg or load_config()
    report = bull_radar.daily_report(
        threshold=threshold if threshold is not None else bull_radar.DEFAULT_THRESHOLD,
        refresh=True,
        force=force,
    )
    title = report["title"]
    push_ready = bool(cfg["enabled"] and _target_of(cfg))
    if cfg["channel"] in PUSHPLUS_CHANNELS:
        res = send_message(title, report["html"], cfg, template="html")
    else:
        res = send_message(title, report["markdown"], cfg)
    return {
        **res,
        "title": title,
        "content": report["markdown"],
        "as_of": report.get("as_of"),
        "hit_count": report.get("hit_count"),
        "refreshed": True,
        "push_ready": push_ready,
    }


def send_daily_signal(cfg: dict | None = None) -> dict:
    """生成并推送当日模拟盘信号；返回发送结果与可读正文。"""
    cfg = cfg or load_config()
    d = collect_daily_signal()
    title, content = build_daily_signal_message(d)
    if cfg["channel"] in PUSHPLUS_CHANNELS:
        _, html_content = build_daily_signal_html(d)
        res = send_message(title, html_content, cfg, template="html")
    else:
        res = send_message(title, content, cfg)
    return {**res, "title": title, "content": content}
