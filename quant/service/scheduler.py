"""
scheduler.py - Web 服务内置的每日定时推送调度器

不依赖 WorkBuddy 自动化或系统 crontab：随 web.py 启动一个后台守护线程，按页面配置的
每天固定时间执行三项任务：
  - signal（每日模拟信号）：调用 notify.send_daily_signal() 推送模拟盘信号（默认 18:00）
  - bull（牛市雷达日报）  ：调用 notify.send_bull_report() 刷新观察池与 200 只 ETF 日线，
                            再按设置页微信配置推送牛市雷达日报（默认 18:10）
  - report（每日日报存档）：调用 archive.save_daily_report() 生成以数据日期命名的离线日报 HTML
                            并保存到 output/reports（Docker 下 /app/reports，默认 18:20）

配置保存在 data/scheduler_config.json（权限 0600，不入库）；
默认与 WECHAT_CONFIG_PATH 位于同一目录，因此 Docker Compose 下自动落在
已持久化挂载的 /app/config 卷内。也可用 SCHEDULER_CONFIG_PATH 环境变量覆盖。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path

from quant.core import config
from quant.reports import archive
from quant.service import notify

CONFIG_PATH = Path(
    os.environ.get("SCHEDULER_CONFIG_PATH")
    or (notify.CONFIG_PATH.parent / "scheduler_config.json")
)

# 三个独立定时任务：signal 用无前缀字段（兼容旧配置），bull / report 用各自前缀字段
TASKS = {
    "signal": {"prefix": "", "label": "每日模拟信号推送"},
    "bull": {"prefix": "bull_", "label": "牛市雷达每日更新与日报"},
    "report": {"prefix": "report_", "label": "每日日报自动存档（HTML）"},
}

DEFAULT_CONFIG = {
    # 任务一：每日模拟信号推送
    "enabled": True,
    "hour": 18,
    "minute": 0,
    "catch_up": True,       # 休眠/重启导致错过当日触发时，恢复后当天补发一次（不跨天补发）
    "last_run_at": None,    # 上次由调度器触发的时间
    "last_run_date": None,  # 上次成功推送的日期 YYYY-MM-DD，防同日重复
    "last_error_at": None,  # 上次失败时间，用于失败重试冷却
    "last_success": None,
    "last_status": "",
    "history": [],          # 最近 10 条执行记录
    # 任务二：牛市雷达每日自动更新数据 + 微信日报
    "bull_enabled": True,
    "bull_hour": 18,
    "bull_minute": 10,
    "bull_catch_up": True,
    "bull_last_run_at": None,
    "bull_last_run_date": None,
    "bull_last_error_at": None,
    "bull_last_success": None,
    "bull_last_status": "",
    "bull_history": [],
    # 任务三：每日日报自动存档为离线 HTML（与微信推送无关，无需配置推送通道）
    "report_enabled": True,
    "report_hour": 18,
    "report_minute": 20,
    "report_catch_up": True,
    "report_last_run_at": None,
    "report_last_run_date": None,
    "report_last_error_at": None,
    "report_last_success": None,
    "report_last_status": "",
    "report_history": [],
}

_CHECK_INTERVAL = 60  # 秒（任务按分钟设定，每分钟检查一次即可）
_MISSED_WINDOW = timedelta(minutes=30)  # catch_up=False 时允许的迟到窗口
_RETRY_COOLDOWN = timedelta(minutes=10)  # 失败后重试冷却，避免每分钟重复触发
_HISTORY_LIMIT = 10

_lock = threading.Lock()
_stop_event = threading.Event()
_thread: threading.Thread | None = None


def _now() -> datetime:
    return datetime.now()


def _prefix(task: str) -> str:
    return TASKS.get(task, TASKS["signal"])["prefix"]


def _normalize(cfg: dict) -> None:
    """校验并规整三个任务的开关与时间字段。"""
    for task, meta in TASKS.items():
        p = meta["prefix"]
        for key in ("hour", "minute"):
            limit = 23 if key == "hour" else 59
            try:
                cfg[p + key] = max(0, min(limit, int(cfg[p + key])))
            except (TypeError, ValueError):
                cfg[p + key] = DEFAULT_CONFIG[p + key]
        cfg[p + "enabled"] = bool(cfg[p + "enabled"])
        cfg[p + "catch_up"] = bool(cfg[p + "catch_up"])
        if not isinstance(cfg[p + "history"], list):
            cfg[p + "history"] = []


def load_config() -> dict:
    """读取定时配置；文件缺失或损坏时返回默认值。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg["history"] = []
    cfg["bull_history"] = []
    if CONFIG_PATH.exists():
        try:
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for k in DEFAULT_CONFIG:
                    if k in stored:
                        cfg[k] = stored[k]
        except (OSError, ValueError):
            pass
    _normalize(cfg)
    return cfg


def _write_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def _apply_task_patch(cfg: dict, name: str, patch: dict) -> None:
    """将单个任务的可写字段（enabled/hour/minute/catch_up）应用到配置。"""
    if name not in TASKS or not isinstance(patch, dict):
        return
    p = _prefix(name)
    if "enabled" in patch:
        cfg[p + "enabled"] = bool(patch["enabled"])
    if "catch_up" in patch:
        cfg[p + "catch_up"] = bool(patch["catch_up"])
    for key in ("hour", "minute"):
        if key in patch:
            try:
                cfg[p + key] = int(patch[key])
            except (TypeError, ValueError):
                continue


def save_config(patch: dict, task: str | None = None) -> dict:
    """更新定时设置并落盘（仅允许改 enabled/hour/minute/catch_up）。

    task 指定任务（'signal' 默认 / 'bull' / 'report'）；也可在 patch 里传 {"task": "report"}。
    传 {"tasks": {"signal": {...}, "bull": {...}, "report": {...}}} 可一次批量保存多个任务。
    """
    cfg = load_config()
    if isinstance(patch.get("tasks"), dict):
        for name, item in patch["tasks"].items():
            _apply_task_patch(cfg, str(name), item)
    else:
        name = str(task or patch.get("task") or "signal")
        _apply_task_patch(cfg, name, patch)
    _normalize(cfg)
    _write_config(cfg)
    return cfg


def target_time(cfg: dict, task: str = "signal", now: datetime | None = None) -> datetime:
    """返回给定日期的每日触发时刻（本地时间）。"""
    now = now or _now()
    p = _prefix(task)
    return now.replace(hour=cfg[p + "hour"], minute=cfg[p + "minute"], second=0, microsecond=0)


def next_run_at(cfg: dict, task: str = "signal", now: datetime | None = None) -> datetime | None:
    """计算下一次自动触发时间；未启用或当日已触发则顺延到明天。"""
    p = _prefix(task)
    if not cfg[p + "enabled"]:
        return None
    now = now or _now()
    t = target_time(cfg, task, now)
    if now >= t or cfg[p + "last_run_date"] == now.strftime("%Y-%m-%d"):
        t += timedelta(days=1)
    return t


def should_run(cfg: dict, task: str = "signal", now: datetime | None = None) -> bool:
    """判断当前是否应触发一次自动任务。"""
    p = _prefix(task)
    if not cfg[p + "enabled"]:
        return False
    now = now or _now()
    today = now.strftime("%Y-%m-%d")
    if cfg[p + "last_run_date"] == today:
        return False
    t = target_time(cfg, task, now)
    if now < t:
        return False
    if cfg.get(p + "last_error_at"):
        try:
            if now - datetime.strptime(cfg[p + "last_error_at"], "%Y-%m-%d %H:%M:%S") < _RETRY_COOLDOWN:
                return False
        except ValueError:
            pass
    return bool(cfg[p + "catch_up"]) or (now - t) <= _MISSED_WINDOW


def run_once(trigger: str = "manual", task: str = "signal") -> dict:
    """执行一次定时任务并记入执行历史。

    trigger='scheduled' 才更新 last_run_date（防止同日重复）；
    trigger='manual' 用于页面「立即执行一次」，不影响当天自动触发。
    牛市雷达任务手动执行时会强制重新拉取行情，定时执行则同日复用已生成的报告缓存。
    """
    if task not in TASKS:
        task = "signal"
    p = _prefix(task)
    with _lock:
        now = _now()
        try:
            if task == "bull":
                res = notify.send_bull_report(force=(trigger == "manual"))
            elif task == "report":
                res = archive.save_daily_report(force=(trigger == "manual"))
            else:
                res = notify.send_daily_signal()
            ok, msg = bool(res.get("success")), str(res.get("message") or "")
        except Exception as exc:  # noqa: BLE001 - 调度线程不得因发送异常退出
            ok, msg, res = False, f"{type(exc).__name__}: {exc}", {"success": False, "message": ""}

        cfg = load_config()
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        if trigger == "scheduled":
            if ok:
                cfg[p + "last_run_date"] = now.strftime("%Y-%m-%d")
                cfg[p + "last_error_at"] = None
            elif task == "bull" and res.get("push_ready") is False:
                # 行情已刷新但微信通道未配置/未启用：记为当日已执行，避免每 10 分钟反复刷新行情
                cfg[p + "last_run_date"] = now.strftime("%Y-%m-%d")
                cfg[p + "last_error_at"] = None
                msg = f"{msg}（数据已更新，命中 {res.get('hit_count', '—')} 只；请到定时任务设置页配置并启用微信推送）"
            else:
                cfg[p + "last_error_at"] = stamp
        cfg[p + "last_run_at"] = stamp
        cfg[p + "last_success"] = ok
        cfg[p + "last_status"] = msg
        entry = {
            "at": stamp,
            "trigger": "定时" if trigger == "scheduled" else "手动",
            "task": task,
            "success": ok,
            "status": msg,
        }
        cfg[p + "history"] = [entry] + list(cfg[p + "history"] or [])[: _HISTORY_LIMIT - 1]
        _write_config(cfg)
        return {**res, "trigger": trigger, "task": task, "at": stamp, "success": ok, "message": msg}


def _loop() -> None:
    while not _stop_event.is_set():
        try:
            cfg = load_config()
            for task in TASKS:
                if should_run(cfg, task):
                    run_once("scheduled", task)
        except Exception:  # noqa: BLE001 - 保底，后台线程永不静默死亡
            pass
        _stop_event.wait(_CHECK_INTERVAL)


def start() -> bool:
    """启动后台调度线程（幂等）；返回是否由本次调用启动。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return False
    _stop_event.clear()
    _thread = threading.Thread(target=_loop, name="quant-daily-scheduler", daemon=True)
    _thread.start()
    return True


def stop() -> None:
    """停止后台调度线程。"""
    _stop_event.set()
    if _thread is not None and _thread.is_alive():
        _thread.join(timeout=3)


def _public_task(cfg: dict, task: str, now: datetime) -> dict:
    p = _prefix(task)
    nxt = next_run_at(cfg, task, now)
    return {
        "key": task,
        "label": TASKS[task]["label"],
        "enabled": cfg[p + "enabled"],
        "hour": cfg[p + "hour"],
        "minute": cfg[p + "minute"],
        "time": f"{cfg[p + 'hour']:02d}:{cfg[p + 'minute']:02d}",
        "catch_up": cfg[p + "catch_up"],
        "running": bool(_thread is not None and _thread.is_alive()),
        "next_run_at": nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else None,
        "last_run_at": cfg[p + "last_run_at"],
        "last_success": cfg[p + "last_success"],
        "last_status": cfg[p + "last_status"],
        "history": cfg[p + "history"][:_HISTORY_LIMIT],
    }


def public_config() -> dict:
    """返回给前端的调度器状态（含下次执行时间、运行标志、最近记录与三个任务状态）。"""
    cfg = load_config()
    now = _now()
    sig = _public_task(cfg, "signal", now)
    wx = notify.load_config()
    return {
        "enabled": sig["enabled"],
        "hour": sig["hour"],
        "minute": sig["minute"],
        "time": sig["time"],
        "catch_up": sig["catch_up"],
        "running": sig["running"],
        "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "next_run_at": sig["next_run_at"],
        "last_run_at": sig["last_run_at"],
        "last_success": sig["last_success"],
        "last_status": sig["last_status"],
        "history": sig["history"],
        "notify_ready": bool(wx["enabled"] and notify._target_of(wx)),
        "config_file": (
            str(CONFIG_PATH.relative_to(config.BASE_DIR))
            if CONFIG_PATH.is_relative_to(config.BASE_DIR) else str(CONFIG_PATH)
        ),
        "signal": sig,
        "bull": _public_task(cfg, "bull", now),
        "report": _public_task(cfg, "report", now),
        "archive_dir": (
            str(archive.ARCHIVE_DIR.relative_to(config.BASE_DIR))
            if archive.ARCHIVE_DIR.is_relative_to(config.BASE_DIR) else str(archive.ARCHIVE_DIR)
        ),
    }
