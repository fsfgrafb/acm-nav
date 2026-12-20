"""文件快照 + SSE；访客权限在服务端过滤。"""

import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse

from .config import (
    Server, ensure_config, frontend_root, load_site, local_path, read_config, static_root,
    collect_icon_updates, apply_icon_updates,
)

ROOT = Path(__file__).resolve().parents[1]
log = logging.getLogger("uvicorn.error")
NO_CACHE = {"Cache-Control": "no-store"}


def seconds_until_icon_refresh(now: datetime | None = None) -> float:
    # 校园部署固定用北京时间，不依赖服务器的系统时区，也不额外依赖 tzdata。
    now = now or datetime.now(timezone(timedelta(hours=8)))
    now = now.astimezone(timezone(timedelta(hours=8)))
    target = now.replace(hour=1, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def initial_sections(site: dict, revision: str) -> str:
    """脚本尚未启动或加载失败时，导航链接也能直接使用。"""
    colors = ("#4f96ff", "#9b71ff", "#ff8f5a", "#3dd5a0", "#ef6f9a")
    groups = []
    color_index = 0
    sections = site.get("sections", [])
    ordered = [section for section in sections if section.get("visibility") == "public"]
    ordered += [section for section in sections if section.get("visibility") == "admin"]
    for index, section in enumerate(ordered):
        cards = []
        for item_index, item in enumerate(section.get("items", [])):
            name = html.escape(item["name"], quote=True)
            description = html.escape(item.get("description", ""), quote=True)
            info = item.get("type") == "info"
            filename = item.get("icon") or ("info.svg" if info else "link.svg")
            filename = filename if filename.startswith("/icons/services/") else "/icons/services/" + filename
            icon = quote(filename, safe="/") + "?v=" + revision
            color = colors[color_index % len(colors)]
            color_index += 1
            attributes = f'class="nav-card {"has-description" if description else ""}" style="--accent:{color};--card-delay:{item_index * 80}ms"'
            body = f'<span class="card-icon"><img src="{icon}" alt=""></span><span class="card-text"><span class="card-name">{name}</span><span class="card-description">{description}</span></span>'
            url = item.get("url", "")
            if url and not urlsplit(url).scheme and not url.startswith("/resources/"):
                url = "/resources/" + url
            href = html.escape(url, quote=True)
            if info:
                content = html.escape(item.get("content", ""))
                detail = f'<a href="{href}" target="_blank" rel="noopener noreferrer">打开公告文件</a>' if url else f'<pre>{content}</pre>'
                cards.append(f'<details class="fallback-announcement"><summary {attributes}>{body}</summary><div class="fallback-content">{detail}</div></details>')
            else:
                action = 'download' if item.get("type") == "resource" else 'target="_blank" rel="noopener noreferrer"'
                cards.append(f'<a {attributes} href="{href}" {action}>{body}</a>')
        width, columns = section.get("width", 2), section.get("columns", 1)
        title = html.escape(section["title"], quote=True)
        groups.append(f'<section class="service-section" style="--width:{width};--columns:{columns};--enter-delay:{index * 120}ms" aria-labelledby="section-{index}"><div class="section-heading"><h2 id="section-{index}" title="{title}">{title}</h2></div><div class="card-list">{"".join(cards)}</div></section>')
    return '<main class="page-shell"><div class="section-grid">' + "".join(groups) + '</div></main>'


def initial_document(template: str, data: dict) -> str:
    """首屏标题直接随 HTML 返回，React 接管后继续使用同一份请求快照。"""
    site = data.get("site")
    header = ""
    sections = ""
    if site:
        appearance = {key: html.escape(value, quote=True) for key, value in site["appearance"].items()}
        revision = html.escape(data["revision"], quote=True)
        sections = initial_sections(site, revision)
        ip = html.escape(data.get("current_ip") or "", quote=True)
        header = f'''<header class="site-header page-shell">
          <div class="brand">
            <span class="brand-mark"><img src="/icons/site/logo.svg?v={revision}" alt="" decoding="async"></span>
            <div class="brand-copy"><span class="brand-kicker">{appearance["kicker"]}</span><h1>{appearance["title"]}</h1>
              <span class="site-meta"><span class="visit-count">访问量：{data["visit_count"]}</span>{f'<span class="current-ip">{ip}</span>' if ip else ''}</span>
            </div>
          </div>
          <button class="theme-toggle" aria-label="切换为深色模式" title="切换为深色模式">
            <img src="/icons/site/sun.svg?v={revision}" alt="" decoding="async">
          </button>
        </header>'''
        template = template.replace('<title></title>', f'<title>{appearance["title"]}</title>')
        template = template.replace('name="description" content=""', f'name="description" content="{appearance["description"]}"')
        template = template.replace('<link rel="icon" />', f'<link rel="icon" href="/icons/site/favicon.svg?v={revision}" />')
    # script 元素内的 JSON 必须转义 <，防止公告中的 </script> 提前结束标签。
    snapshot = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    initial = f'''<div id="root"><div class="ambient ambient-one" aria-hidden="true"></div><div class="ambient ambient-two" aria-hidden="true"></div>{header}{sections}</div>
    <script id="site-snapshot" type="application/json">{snapshot}</script>
    <script>requestAnimationFrame(function() {{ window.navEntranceStartedAt = performance.now(); }});
    if (document.documentElement.dataset.theme === 'dark') {{
      var button = document.querySelector('.theme-toggle');
      if (button) {{ button.title = '切换为浅色模式'; button.setAttribute('aria-label', '切换为浅色模式'); button.querySelector('img').src = '/icons/site/moon.svg?v={data['revision']}'; }}
    }}</script>'''
    return template.replace('<div id="root"></div>', initial)


def fingerprint(paths: list[Path]) -> tuple:
    # 只读取元数据，大型下载文件也不会反复读入内存。
    entries = []
    for root in paths:
        for path in [root] if not root.is_dir() else root.rglob("*"):
            try:
                if path.is_file():
                    stat = path.stat()
                    entries.append(
                        (str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
                    )
            except OSError:
                pass  # 上传或替换中的文件留待下一轮。
    return tuple(sorted(entries))


class LiveSite:
    def __init__(self, root: Path, config: Path):
        self.root, self.config = root, config
        self.site = None
        self.error = None
        self.revision = 0
        self.build = ""
        self.changed = asyncio.Condition()
        self.stopping = False
        self.icon_download = None
        self.icon_download_pending = False
        self.known_config_fingerprint = None

    def refresh(self):
        try:
            self.site = load_site(self.config, self.root)
            self.error = None
        except (ValueError, OSError) as exc:
            # 错误配置不会替换上一份有效内容。
            self.error = str(exc)
            log.warning("配置更新未应用：%s", exc)
        self.revision = time.time_ns()
        output = frontend_root(self.root)
        files = [output / "index.html", *(output / "assets").rglob("*.js")]
        self.build = hashlib.sha256(repr(fingerprint(files)).encode()).hexdigest()[:16]

    def remember_config(self):
        self.known_config_fingerprint = fingerprint([self.config])

    def queue_icon_download(self):
        self.icon_download_pending = True
        if self.icon_download and not self.icon_download.done():
            return

        async def download():
            while self.icon_download_pending:
                self.icon_download_pending = False
                try:
                    original, updates = await asyncio.to_thread(collect_icon_updates, self.config, self.root)
                    content = apply_icon_updates(self.config, original, updates)
                    if content is None:
                        self.icon_download_pending = True
                        continue
                    # 自己写回 icon 不算新的用户编辑，防止无限重抓。
                    self.remember_config()
                    self.refresh()
                    async with self.changed:
                        self.changed.notify_all()
                except (ValueError, OSError) as exc:
                    log.warning("图标下载未完成：%s", exc)

        self.icon_download = asyncio.create_task(download())

    async def daily_icons(self):
        while True:
            await asyncio.sleep(seconds_until_icon_refresh())
            self.queue_icon_download()

    def payload(self, admin=False, current_ip=None):
        # 只构造响应外层；不修改配置，也不复制只读的卡片内容。
        site = None if self.site is None else {
            "appearance": self.site["appearance"],
            "sections": [
                section for section in self.site["sections"]
                if admin or section["visibility"] == "public"
            ],
        }
        return {
            "revision": str(self.revision),
            "site": site,
            "stale": bool(self.error),
            "build": self.build,
            # 只返回当前请求的连接 IP，管理员名单本身不下发。
            "current_ip": current_ip,
        }

    async def watch(self):
        output = frontend_root(self.root)
        paths = [self.config, output / "index.html", output / "site.css", output / "assets",
                 output / "icons", output / "resources", self.root / "static"]
        previous = ()  # 首轮也扫描，捕获启动任务期间发生的文件变化。
        while True:
            await asyncio.sleep(0.5)
            current = await asyncio.to_thread(fingerprint, paths)
            if current == previous:
                continue
            # 等到文件连续两次稳定，再发布；兼容编辑器原子保存。
            await asyncio.sleep(0.2)
            stable = await asyncio.to_thread(fingerprint, paths)
            if current != stable:
                continue
            previous = stable
            config_changed = fingerprint([self.config]) != self.known_config_fingerprint
            self.refresh()
            if self.error is None and config_changed:
                self.remember_config()
                self.queue_icon_download()
            async with self.changed:
                self.changed.notify_all()


class VisitCounter:
    """Keep the page-view count in memory and periodically checkpoint it."""

    def __init__(self, path: Path):
        self.path = path
        self.count = 0

    def restore(self):
        try:
            value = int(self.path.read_text(encoding="utf-8").strip())
            if value < 0:
                raise ValueError("访问量不能为负数")
            self.count = value
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log.warning("访问量文件读取失败，将从 0 开始：%s", exc)

    def visit(self):
        self.count += 1

    def save(self):
        """Atomically replace the checkpoint so an interrupted write keeps the old one."""
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as output:
                output.write(f"{self.count}\n")
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)
        except OSError as exc:
            log.warning("访问量保存失败：%s", exc)
            with suppress(OSError):
                temporary.unlink()

    async def checkpoint(self):
        while True:
            await asyncio.sleep(60)
            await asyncio.to_thread(self.save)


def create_app(root: Path = ROOT, config: Path | None = None) -> FastAPI:
    config = (
        config
        or Path(os.environ.get("NAVIGATOR_CONFIG", root / "config.toml")).resolve()
    )
    live = LiveSite(root, config)
    visits = VisitCounter(root / "visit_count.txt")

    @asynccontextmanager
    async def lifespan(app):
        ensure_config(config)
        await asyncio.to_thread(visits.restore)
        live.refresh()
        if live.error is None:
            live.remember_config()
        live.queue_icon_download()
        watcher = asyncio.create_task(live.watch())
        checkpoint = asyncio.create_task(visits.checkpoint())
        daily_icons = asyncio.create_task(live.daily_icons())
        try:
            yield
        finally:
            tasks = [watcher, checkpoint, daily_icons]
            if live.icon_download:
                tasks.append(live.icon_download)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.to_thread(visits.save)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.live = live
    app.state.visits = visits

    def request_ip(request: Request):
        if not request.client:
            return None
        # proxy_headers=False，始终使用与后端直接建连的对端 IP。
        try:
            return str(ipaddress.ip_address(request.client.host))
        except ValueError:
            return None

    def payload(request: Request):
        ip = request_ip(request)
        admin = bool(ip and live.site and ip in live.site["admin"]["ips"])
        data = live.payload(admin, ip)
        data["visit_count"] = visits.count
        return data

    @app.get("/api/site")
    async def site(request: Request):
        return JSONResponse(payload(request), headers=NO_CACHE)

    @app.get("/api/events")
    async def events(request: Request):
        async def stream():
            revision = count = None
            while True:
                # 先检查版本再等待，避免检查和订阅之间漏掉更新。
                async with live.changed:
                    if not live.stopping and revision == live.revision:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(live.changed.wait(), 15)
                    if live.stopping:
                        return
                # 空闲时只发送 SSE 注释，配置或计数变化时才发送完整快照。
                if revision == live.revision and count == visits.count:
                    yield ": keepalive\n\n"
                    continue
                revision, count = live.revision, visits.count
                yield (
                    "data: "
                    + json.dumps(payload(request), ensure_ascii=False)
                    + "\n\n"
                )

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={**NO_CACHE, "X-Accel-Buffering": "no"},
        )

    def file(directory: Path, name: str):
        try:
            path = local_path(directory, name)
        except ValueError:
            raise HTTPException(404) from None
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(
            path, headers={**NO_CACHE, "X-Content-Type-Options": "nosniff"}
        )

    @app.get("/icons/{name:path}")
    async def icon(name: str):
        return file(static_root(root) / "icons", name)

    @app.get("/resources/{name:path}")
    async def resource(name: str):
        return file(static_root(root) / "resources", name)

    @app.get("/site.css")
    async def stylesheet():
        return file(frontend_root(root), "site.css")

    @app.get("/assets/{name:path}")
    async def asset(name: str):
        return file(frontend_root(root) / "assets", name)

    @app.get("/")
    async def index(request: Request):
        path = frontend_root(root) / "index.html"
        if not path.is_file():
            raise HTTPException(404)
        template = await asyncio.to_thread(path.read_text, encoding="utf-8")
        visits.visit()
        return HTMLResponse(initial_document(template, payload(request)), headers=NO_CACHE)

    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    config_path = Path(os.environ.get("NAVIGATOR_CONFIG", ROOT / "config.toml"))
    ensure_config(config_path)
    try:
        settings = read_config(config_path).server
    except (ValueError, OSError):
        # 首次配置损坏时仍启动，修正后自动恢复。
        settings = Server()
    class NavServer(uvicorn.Server):
        async def shutdown(self, sockets=None):
            # Uvicorn 等待连接结束后才退出 lifespan，需提前唤醒 SSE。
            live = app.state.live
            async with live.changed:
                live.stopping = True
                live.changed.notify_all()
            await super().shutdown(sockets)

    NavServer(uvicorn.Config(
        app, host=settings.host, port=settings.port, proxy_headers=False
    )).run()
