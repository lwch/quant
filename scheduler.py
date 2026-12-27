"""
scheduler.py - Web 服务内置的每日模拟信号定时推送调度器

不依赖 WorkBuddy 自动化或系统 crontab：随 web.py 启动一个后台守护线程，
按页面配置的每天固定时间（默认 21:00）调用 notify.send_daily_signal() 推送。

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

import config
import notify

CONFIG_PATH = Path(
    os.environ.get("SCHEDULER_CONFIG_PATH")
    or (notify.CONFIG_PATH.parent / "scheduler_config.json")
)

DEFAULT_CONFIG = {
    "enabled": True,
    "hour": 21,
    "minute": 0,
    "catch_up": True,       # 休眠/重启导致错过当日触发时，恢复后当天补发一次（不跨天补发）
    "last_run_at": None,    # 上次由调度器触发的时间
    "last_run_date": None,  # 上次成功推送的日期 YYYY-MM-DD，防同日重复
    "last_error_at": None,  # 上次失败时间，用于失败重试冷却
    "last_success": None,
    "last_status": "",
    "history": [],          # 最近 10 条执行记录
}

_CHECK_INTERVAL = 15  # 秒
_MISSED_WINDOW = timedelta(minutes=30)  # catch_up=False 时允许的迟到窗口
_RETRY_COOLDOWN = timedelta(minutes=10)  # 失败后重试冷却，避免每 15 秒刷屏
_HISTORY_LIMIT = 10

_lock = threading.Lock()
_stop_event = threading.Event()
_thread: threading.Thread | None = None


def _now() -> datetime:
    return datetime.now()


def load_config() -> dict:
    """读取定时配置；文件缺失或损坏时返回默认值。"""
    cfg = dict(DEFAULT_CONFIG)
    cfg["history"] = []
    if CONFIG_PATH.exists():
        try:
            stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for k in DEFAULT_CONFIG:
                    if k in stored:
                        cfg[k] = stored[k]
        except (OSError, ValueError):
            pass
    try:
        cfg["hour"] = max(0, min(23, int(cfg["hour"])))
        cfg["minute"] = max(0, min(59, int(cfg["minute"])))
    except (TypeError, ValueError):
        cfg["hour"], cfg["minute"] = 21, 0
    cfg["enabled"] = bool(cfg["enabled"])
    cfg["catch_up"] = bool(cfg["catch_up"])
    if not isinstance(cfg["history"], list):
        cfg["history"] = []
    return cfg


def _write_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def save_config(patch: dict) -> dict:
    """更新定时设置并落盘（仅允许改 enabled/hour/minute/catch_up）。"""
    cfg = load_config()
    if "enabled" in patch:
        cfg["enabled"] = bool(patch["enabled"])
    if "catch_up" in patch:
        cfg["catch_up"] = bool(patch["catch_up"])
    for key in ("hour", "minute"):
        if key in patch:
            try:
                cfg[key] = int(patch[key])
            except (TypeError, ValueError):
                continue
    cfg["hour"] = max(0, min(23, cfg["hour"]))
    cfg["minute"] = max(0, min(59, cfg["minute"]))
    _write_config(cfg)
    return cfg


def target_time(cfg: dict, now: datetime | None = None) -> datetime:
    """返回给定日期的每日触发时刻（本地时间）。"""
    now = now or _now()
    return now.replace(hour=cfg["hour"], minute=cfg["minute"], second=0, microsecond=0)


def next_run_at(cfg: dict, now: datetime | None = None) -> datetime | None:
    """计算下一次自动触发时间；未启用或当日已触发则顺延到明天。"""
    if not cfg["enabled"]:
        return None
    now = now or _now()
    t = target_time(cfg, now)
    if now >= t or cfg["last_run_date"] == now.strftime("%Y-%m-%d"):
        t += timedelta(days=1)
    return t


def should_run(cfg: dict, now: datetime | None = None) -> bool:
    """判断当前是否应触发一次自动推送。"""
    if not cfg["enabled"]:
        return False
    now = now or _now()
    today = now.strftime("%Y-%m-%d")
    if cfg["last_run_date"] == today:
        return False
    t = target_time(cfg, now)
    if now < t:
        return False
    if cfg.get("last_error_at"):
        try:
            if now - datetime.strptime(cfg["last_error_at"], "%Y-%m-%d %H:%M:%S") < _RETRY_COOLDOWN:
                return False
        except ValueError:
            pass
    return bool(cfg["catch_up"]) or (now - t) <= _MISSED_WINDOW


def run_once(trigger: str = "manual") -> dict:
    """执行一次模拟信号推送并记入执行历史。

    trigger='scheduled' 才更新 last_run_date（防止同日重复）；
    trigger='manual' 用于页面「立即执行一次」，不影响当天 21:00 的自动触发。
    """
    with _lock:
        now = _now()
        try:
            res = notify.send_daily_signal()
            ok, msg = bool(res.get("success")), str(res.get("message") or "")
        except Exception as exc:  # noqa: BLE001 - 调度线程不得因发送异常退出
            ok, msg, res = False, f"{type(exc).__name__}: {exc}", {"success": False, "message": ""}

        cfg = load_config()
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        if trigger == "scheduled":
            if ok:
                cfg["last_run_date"] = now.strftime("%Y-%m-%d")
                cfg["last_error_at"] = None
            else:
                cfg["last_error_at"] = stamp
        cfg["last_run_at"] = stamp
        cfg["last_success"] = ok
        cfg["last_status"] = msg
        entry = {
            "at": stamp,
            "trigger": "定时" if trigger == "scheduled" else "手动",
            "success": ok,
            "status": msg,
        }
        cfg["history"] = [entry] + list(cfg["history"] or [])[: _HISTORY_LIMIT - 1]
        _write_config(cfg)
        return {**res, "trigger": trigger, "at": stamp, "success": ok, "message": msg}


def _loop() -> None:
    while not _stop_event.is_set():
        try:
            if should_run(load_config()):
                run_once("scheduled")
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


def public_config() -> dict:
    """返回给前端的调度器状态（含下次执行时间、运行标志与最近记录）。"""
    cfg = load_config()
    now = _now()
    nxt = next_run_at(cfg, now)
    wx = notify.load_config()
    return {
        "enabled": cfg["enabled"],
        "hour": cfg["hour"],
        "minute": cfg["minute"],
        "time": f"{cfg['hour']:02d}:{cfg['minute']:02d}",
        "catch_up": cfg["catch_up"],
        "running": bool(_thread is not None and _thread.is_alive()),
        "server_time": now.strftime("%Y-%m-%d %H:%M:%S"),
        "next_run_at": nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else None,
        "last_run_at": cfg["last_run_at"],
        "last_success": cfg["last_success"],
        "last_status": cfg["last_status"],
        "history": cfg["history"][:_HISTORY_LIMIT],
        "notify_ready": bool(wx["enabled"] and notify._target_of(wx)),
        "config_file": (
            str(CONFIG_PATH.relative_to(config.BASE_DIR))
            if CONFIG_PATH.is_relative_to(config.BASE_DIR) else str(CONFIG_PATH)
        ),
    }
