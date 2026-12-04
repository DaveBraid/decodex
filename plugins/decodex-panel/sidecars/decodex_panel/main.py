"""Antigravity Sidecar 的本地 HTTP 服务。"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from bridge import HERE, PanelError
from dashboard import Dashboard
from media import CHUNK, MediaError, byte_range


ASSETS = {
    "/": ("index.html", "text/html"),
    "/overview": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/webui-view.js": ("webui-view.js", "text/javascript"),
    "/media-view.js": ("media-view.js", "text/javascript"),
    "/highlight.min.js": ("vendor/highlight.min.js", "text/javascript"),
    "/markdown-it.min.js": ("vendor/markdown-it.min.js", "text/javascript"),
    "/assets/logo.svg": ("../../assets/logo.svg", "image/svg+xml"),
}
SDK = Path.home() / ".gemini" / "antigravity" / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"
MAX_BODY = 512 * 1024
SSE_MAX_SECONDS = 30
SSE_SLOTS = 3  # 给 AGY 的 HTTP/1.1 网关留下静态资源与控制请求的连接。
LOOPBACK_HOST = re.compile(r"(?:127\.0\.0\.1|localhost):([0-9]{1,5})", re.IGNORECASE)


class Handler(BaseHTTPRequestHandler):
    """仅为可信同源面板服务，并以固定路由处理动作。"""

    def log_message(self, *args):
        '''
        禁用逐请求日志，避免令牌、会话标识和内容进入宿主日志。
        '''

    def write_json(self, data, status=200):
        '''
        将响应编码为无缓存 JSON。
        '''
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.reply(status, "application/json", raw)

    def end_headers(self):
        '''
        为资源、事件流、媒体和错误统一禁用 MIME 嗅探与来源泄露。
        '''
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def reply(self, status, content_type, raw):
        '''
        返回前端资源或 API 响应。
        '''
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        if content_type == "text/html":
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "connect-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; "
                             "base-uri 'none'; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def allowed_source(self, *, media_ticket=False):
        '''
        允许独立预览和携带有效令牌的 AGY 回环网关，拒绝外部网页源。
        '''
        port = self.server.server_port
        host = self.headers.get("Host", "").lower()
        loopback = LOOPBACK_HOST.fullmatch(host)
        if not loopback or not 0 < int(loopback[1]) <= 65_535:
            return False
        origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        origin = "http://" + host
        # AGY 转发保留网关的 Host，端口与 Python 监听端口不同。
        if self.server.native and (media_ticket or self.authorized()):
            origins.add(origin)
            origins.add(f"plugin://decodex-panel--decodex_panel-{port}")
        if origin not in origins or self.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        request_origin = self.headers.get("Origin")
        if request_origin is not None and request_origin not in origins:
            return False
        try:
            referer = urlsplit(self.headers.get("Referer", ""))
        except ValueError:
            return False
        return not referer.geturl() or f"{referer.scheme}://{referer.netloc}" in origins

    def authorized(self):
        '''
        校验宿主注入的令牌，所有数据端点都要鉴权。
        '''
        token = self.headers.get("X-Sidecar-Token", "").encode()
        return hmac.compare_digest(token, self.server.token)

    def read_body(self):
        '''
        读取并验证有限大小的 JSON 对象。
        '''
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= MAX_BODY or self.headers.get_content_type() != "application/json":
            raise ValueError("无效的请求体")
        value = json.loads(self.rfile.read(length))
        if not isinstance(value, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return value

    def worker(self, host):
        '''
        只允许访问已发现的主机，拒绝将任意用户输入传给 SSH。
        '''
        worker = self.server.board.workers.get(host)
        if not worker:
            raise KeyError
        return worker

    def thread(self, host, thread_id):
        '''
        核对目标线程属于请求指定的已发现主机。
        '''
        worker = self.worker(host)
        if not isinstance(thread_id, str) or (host, thread_id) not in self.server.board.rows:
            raise KeyError
        return worker

    def do_GET(self):
        '''
        分发资源、快照、历史分页、SSE 和长轮询。
        '''
        try:
            url = urlsplit(self.path)
            if url.path == "/api/media/content":
                self.media_content(url)
                return
            if not self.allowed_source():
                self.write_json({"error": "无效的访问来源"}, 403)
                return
            if url.path == "/preload.js":
                raw = SDK.read_bytes() if self.server.native and SDK.is_file() else b""
                self.reply(200, "text/javascript", raw)
                return
            if url.path in ASSETS:
                name, mime = ASSETS[url.path]
                self.reply(200, mime, (HERE / name).read_bytes())
                return
            if not self.authorized():
                self.write_json({"error": "面板令牌无效"}, 401)
                return
            board = self.server.board
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if url.path == "/api/state":
                self.write_json(board.snapshot())
            elif url.path in {"/api/events", "/api/poll"}:
                stream, cursor = query.get("stream"), int(query.get("after", "0"))
                if url.path == "/api/events":
                    if not self.server.event_slots.acquire(blocking=False):
                        self.write_json({"error": "实时连接已满，请使用长轮询"}, 503)
                        return
                    try:
                        self.send_events(stream, cursor)
                    finally:
                        self.server.event_slots.release()
                else:
                    self.write_json(board.since(stream, cursor, 18))
            elif url.path == "/api/thread":
                host, thread_id = query.get("host"), query.get("id")
                worker = self.thread(host, thread_id)
                error = None
                if query.get("load") in {"latest", "older"}:
                    try:
                        worker.load_detail(thread_id, older=query["load"] == "older")
                    except PanelError as failure:
                        error = str(failure)
                detail = board.detail(host, thread_id)
                self.write_json({**detail, "loadError": error})
            else:
                self.write_json({"error": "未找到此端点"}, 404)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except (TypeError, ValueError):
            self.write_json({"error": "无效的查询参数"}, 400)
        except (FileNotFoundError, KeyError):
            self.write_json({"error": "未找到此资源"}, 404)

    def do_POST(self):
        '''
        处理连接、轻控制和项目设置。审批与提问没有对应写路由。
        '''
        try:
            if not self.allowed_source():
                self.write_json({"error": "无效的访问来源"}, 403)
                return
            if not self.authorized():
                self.write_json({"error": "面板令牌无效"}, 401)
                return
            path = urlsplit(self.path).path
            if path == "/_sidecar/get-conversation-metadata":
                self.write_json({})
                return
            if path not in {"/api/control", "/api/connect", "/api/reconnect", "/api/projects", "/api/media/prepare",
                            "/api/quota/refresh"}:
                self.write_json({"error": "未找到此端点"}, 404)
                return
            body = self.read_body()
            if path == "/api/media/prepare":
                board = self.server.board
                download = body.get("download") is True
                prepared = board.media.prepare(board, body.get("host"), body.get("id"), body.get("path"), download)
                if download and self.server.native:
                    # 宿主 iframe 禁止保存，但允许在系统浏览器打开 HTTP 下载。
                    prepared["downloadUrl"] = f"http://127.0.0.1:{self.server.server_port}" + prepared["url"]
                self.write_json(prepared)
                return
            if path == "/api/projects":
                self.write_json(self.server.board.change_project(body))
                return
            if path == "/api/quota/refresh":
                self.server.board.refresh_quota(force=body.get("force", True) is True)
                self.write_json({"ok": True})
                return
            host = body.get("host")
            if path == "/api/control":
                self.write_json(self.thread(host, body.get("id")).control(body["id"], body))
                return
            worker = self.worker(host)
            if path == "/api/reconnect":
                worker.reconnect()
            else:
                worker.start()
            self.write_json({"ok": True})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except (ValueError, TypeError):
            self.write_json({"error": "无效的请求参数"}, 400)
        except KeyError:
            self.write_json({"error": "未找到此主机或线程"}, 404)
        except MediaError as error:
            self.write_json({"error": str(error)}, error.status)
        except PanelError as error:
            self.write_json({"error": str(error)}, 409)

    def do_HEAD(self):
        '''
        视频和下载客户端可在同一票据下读取不含正文的媒体响应头。
        '''
        try:
            url = urlsplit(self.path)
            if url.path == "/api/media/content":
                self.media_content(url)
            else:
                self.write_json({"error": "未找到此端点"}, 404)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except ValueError:
            self.write_json({"error": "无效的查询参数"}, 400)

    def media_content(self, url):
        '''
        使用单文件票据服务浏览器原生媒体读取。仅签发接口使用面板令牌。
        '''
        board = self.server.board
        ticket = parse_qs(url.query).get("t", [""])[0]
        source = board.media.ticket(ticket)
        if not source or not self.allowed_source(media_ticket=True):
            self.write_json({"error": "媒体读取地址无效或已过期"}, 403)
            return
        try:
            with board.media.read_ticket(board, source) as stream:
                self.send_media(stream, source)
        except MediaError as error:
            self.write_json({"error": str(error)}, error.status)

    def send_media(self, stream, source):
        '''
        发送单个字节范围或整个文件，文件只以固定 MIME 和安全附加文件名返回。
        '''
        size = source.info[2]
        try:
            offset, remaining, code = byte_range(self.headers.get("Range"), size)
        except ValueError:
            self.send_response(416)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(code)
        self.send_header("Content-Type", source.mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(remaining))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        if code == 206:
            self.send_header("Content-Range", f"bytes {offset}-{offset + remaining - 1}/{size}")
        if source.mime in {"application/octet-stream", "image/svg+xml"}:
            fallback = re.sub(r"[^a-zA-Z0-9_. -]", "_", source.name) or "download"
            self.send_header("Content-Disposition", f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{quote(source.name, safe="")}')
        self.end_headers()
        if self.command == "HEAD":
            return
        self.connection.settimeout(15)
        stream.seek(offset)
        while remaining:
            chunk = stream.read(min(remaining, CHUNK))
            if not chunk:
                return
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def send_events(self, stream, cursor):
        '''
        发送 SSE 事件和保活注释。旧游标通知客户端重读快照。
        '''
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.end_headers()
        self.connection.settimeout(15)
        self.wfile.write(b": decodex\n\n")
        self.wfile.flush()
        board = self.server.board
        # AGY 可能延迟关闭已取消的流，到期释放连接并由前端按游标续接。
        deadline = time.monotonic() + SSE_MAX_SECONDS
        while not board.stopped.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            batch = board.since(stream, cursor, min(7, remaining))
            if batch["reset"]:
                self.wfile.write(b"event: reset\ndata: {}\n\n")
                self.wfile.flush()
                return
            chunks = []
            for row in batch["events"]:
                cursor = row["seq"]
                payload = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                chunks.append(f"id: {cursor}\ndata: {payload}\n\n")
            self.wfile.write(("".join(chunks) or ": keepalive\n\n").encode("utf-8"))
            self.wfile.flush()


def main():
    '''
    在 AGY 提供的端口上启动 Sidecar，或在回环口启动独立预览。
    '''
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="启动可独立访问的本地预览")
    parser.add_argument("--port", type=int, default=0, help="预览端口，默认自动分配")
    parser.add_argument("--state-dir", type=Path, help="覆盖快照目录")
    parser.add_argument("--local-only", action="store_true", help="只发现本机，便于离线预览和测试")
    args = parser.parse_args()
    native = not args.preview
    if native:
        token = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
        port = int(os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "0"))
        if not token or not 0 < port <= 65_535:
            parser.error("AGY 未注入 Sidecar 端口或令牌。独立打开请使用 --preview")
    else:
        token = secrets.token_urlsafe(32)
        port = args.port
    injected = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR") if native else None
    path = args.state_dir or (Path(injected) if injected else Path.home() / ".cache" / "decodex-panel")
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.token = token.encode()
        server.native = native
        server.event_slots = threading.BoundedSemaphore(SSE_SLOTS)
        server.board = Dashboard(path, args.local_only)
        if native:
            print(f"DeCodex Sidecar listening on port {server.server_port}", flush=True)
        else:
            print(f"http://127.0.0.1:{server.server_port}/#token={token}", flush=True)

        def shutdown(signum, frame):
            '''
            从工作线程请求停止，避免在 serve_forever 中等待自身。
            '''
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        try:
            server.serve_forever()
        finally:
            server.board.close()


if __name__ == "__main__":
    main()
