"""
archive.py - 每日日报自动存档（生成自包含离线 HTML 文件）

复用 web/pages/report.html 的样式与前端渲染逻辑：把当日 /api/report 的数据内联进页面，
去掉 PWA 外链与交互按钮，产出无需联网、无需访问内网服务即可打开的完整日报 HTML。

存档目录默认为 output/reports（Docker 下由 REPORT_ARCHIVE_DIR 指向持久化卷 /app/reports）；
文件名按运行当天日期命名：ETF区间报告-日报-YYYY-MM-DD.html，当天重复运行覆盖同一文件。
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
        "\n#status,.hd-tabs,.share-mask,.poster-lb,.save-toast,.nav-group,"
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


def archive_path(day: str | None = None) -> Path:
    """返回指定日期（默认今天）的日报存档路径。"""
    day = day or datetime.now().strftime("%Y-%m-%d")
    return ARCHIVE_DIR / f"ETF区间报告-日报-{day}.html"


def list_archives(limit: int = 60) -> list[dict]:
    """按修改时间倒序返回已存档的日报文件信息。"""
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for p in ARCHIVE_DIR.glob("*.html"):
        if not SAFE_NAME.match(p.name):
            continue
        st = p.stat()
        files.append({
            "name": p.name,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return files[:limit]


def get_archive_path(filename: str) -> Path | None:
    """安全解析存档文件名，防止目录穿越。"""
    if not SAFE_NAME.match(filename or ""):
        return None
    p = ARCHIVE_DIR / filename
    return p if p.is_file() else None


def save_daily_report(force: bool = False, day: str | None = None) -> dict:
    """生成并保存当天的日报 HTML 存档（原子替换，避免半写入文件）。"""
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    path = archive_path(day)
    if path.exists() and not force:
        return {
            "success": True,
            "skipped": True,
            "filename": path.name,
            "path": str(path),
            "size": path.stat().st_size,
            "message": f"当天日报已存档：{path.name}",
        }
    d = market_report.build_report(period="daily", refresh=force)
    content = build_offline_html(d, "daily")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)
    return {
        "success": True,
        "skipped": False,
        "filename": path.name,
        "path": str(path),
        "as_of": d.get("as_of"),
        "size": path.stat().st_size,
        "message": f"已保存日报存档：{path.name}（数据截至 {d.get('as_of') or '—'}）",
    }
