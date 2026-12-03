"""会话文件授权、SSH 缓存与只读传输票据。"""

from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import json
import os
import posixpath
import re
import secrets
import select
import shlex
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from bridge import CORE, HOST_NAME
from media_file import (IMAGE_TYPES, LIMITS, MIB, MediaError, beneath, check_media, file_kind,
                        fingerprint, open_authorized, open_nofollow, resolve_target, sensitive)


CACHE_BYTES = 500 * MIB
CACHE_FILES = 1024
REVALIDATE = 30
SSH_TIMEOUT = 65
TICKET_TTL = 4 * 60 * 60
DOWNLOAD_TTL = 5 * 60
LINK = re.compile(r'\]\([ \t\n]*|^ {0,3}\[[^\]\r\n]+\]:[ \t]*|(?=<file:/)', re.M | re.I)
PATH_MENTION = re.compile(r'''(?<![\w(<])file:/[^\s<>"'`]+|(?<![\w(<:/%?=&])/(?!/)[\w./%+@~,-]+(?:#L\d+(?:-L?\d+)?)?''', re.I)
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`)([^`\r\n]+)\1(?!`)")
PATH_PREFIX = re.compile(r"(?:file:|\.?/)", re.I)
BARE_FILE = re.compile(r"\.(?:3mf|pdf|py|csv|zip|txt|json|md|stl|tsv|tar|gz|ipynb)\Z", re.I)
INLINE = re.compile(r"inline:([0-9a-f]{64})(\.[a-z]+)\Z")
DATA_IMAGE = re.compile(r"data:([a-z0-9/+.-]+);base64,", re.IGNORECASE)
DATA_EXT = {mime: ext for ext, mime in IMAGE_TYPES.items()}
CHUNK = 256 * 1024


def referenced_paths(message):
    '''
    提取 Markdown 链接目的地，支持尖括号、转义括号、链接定义和 file URI。
    '''
    inline = (match[2].strip() for match in INLINE_CODE.finditer(message) if PATH_PREFIX.match(match[2].strip()))
    prose = INLINE_CODE.sub(" ", message)
    paths = (match[0].rstrip(".,;!?)。，；！）") for match in PATH_MENTION.finditer(prose))
    for path in chain(inline, paths):
        if path.lower().startswith("file:"):
            yield path
            continue
        try:
            file = resolve_target(path, "/")
        except (MediaError, ValueError):
            continue
        if file_kind(file)[0] != "file" or BARE_FILE.search(file):
            yield path
    for start in LINK.finditer(message):
        start_index = start.end()
        if message[start_index:start_index + 1] == "<":
            stop = message.find(">", start_index + 1, start_index + 4098)
            if stop != -1 and "\n" not in message[start_index:stop]:
                yield message[start_index + 1:stop]
            continue
        depth = 0
        index = start_index
        while index < len(message) and index - start_index <= 4096:
            char = message[index]
            if char == "\\" and index + 1 < len(message) and message[index + 1] in "()":
                index += 2
                continue
            if char.isspace() or char == ")" and not depth:
                break
            if char in "()":
                depth += 1 if char == "(" else -1
            index += 1
        if index > start_index and not depth and (
                start.group().lstrip().startswith("[") or index < len(message) and (
                    message[index] == ")" or re.match(r'''\s+["'(]''', message[index:]))):
            yield re.sub(r"\\([()])", r"\1", message[start_index:index])


def same_target(raw, cwd, path):
    '''
    按编码、换行号和 cwd 归一化，仅比对完整路径。
    '''
    try:
        return resolve_target(raw, cwd) == path
    except (MediaError, ValueError):
        return False


def byte_range(header, size):
    '''
    输出 HTTP 响应的首字节、长度和状态。无效或多段范围由调用方返回 416。
    '''
    if header is None:
        return 0, size, 200
    match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", header.strip(), re.ASCII | re.IGNORECASE)
    if not match or not size or not any(match.groups()):
        raise ValueError("invalid range")
    begin, end = match.groups()
    start, stop = ((int(begin), min(size - 1, int(end)) if end else size - 1)
                   if begin else (max(0, size - int(end)), size - 1))
    if start > stop or start >= size:
        raise ValueError("invalid range")
    return start, stop - start + 1, 206


@dataclass(frozen=True)
class MediaSource:
    """票据只能打开这一个准备好的文件版本。"""

    host: str
    thread_id: str
    path: str
    cwd: str
    referenced: bool
    cached: Path | None
    info: tuple
    mime: str
    kind: str
    name: str


@contextmanager
def ssh_file(host, request):
    '''
    启动独立的只读 SSH。首行是文件指纹，此后为原始字节。stderr 不参与数据流。
    '''
    command = shlex.join(("python3", "-I", "-B", "-c", Path(__file__).with_name("media_file.py").read_text(encoding="utf-8")))
    process = subprocess.Popen([
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2", "-o", "StrictHostKeyChecking=yes", "-o", "ControlPath=none",
        "--", host, command,
    ], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + SSH_TIMEOUT
    carried = bytearray()

    def read(size):
        '''
        取出最多 size 字节。读取受独立截止时刻限制，避免卡住面板其他请求。
        '''
        if carried:
            result = bytes(carried[:size])
            del carried[:size]
            return result
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
            raise MediaError(503)
        return os.read(process.stdout.fileno(), size)

    def finish():
        '''
        只有远端全程读到同一版本并正常退出，字节才可进入正式缓存。
        '''
        try:
            if process.wait(timeout=max(0, deadline - time.monotonic())):
                raise MediaError(503)
        except subprocess.TimeoutExpired:
            raise MediaError(503) from None

    try:
        process.stdin.write(json.dumps(request).encode() + b"\n")
        process.stdin.close()
        header = b""
        while b"\n" not in header and len(header) <= 8192:
            chunk = read(4096)
            if not chunk:
                raise MediaError(503)
            header += chunk
        line, sep, extra = header.partition(b"\n")
        if not sep:
            raise MediaError(503)
        carried.extend(extra)
        try:
            result = json.loads(line)
            if not isinstance(result, dict):
                raise ValueError
        except ValueError:
            raise MediaError(503) from None
        error = result.get("error")
        if error in (403, 404, 413):
            raise MediaError(error)
        info = result.get("fingerprint")
        if not isinstance(info, list) or len(info) != 4 or any(type(n) is not int for n in info) or info[2] < 0:
            raise MediaError(503)
        yield tuple(info), read, finish
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        process.stdin.close()
        process.stdout.close()


class MediaStore:
    """500 MiB LRU 磁盘缓存。线程目录和消息是签发票据的唯一授权来源。"""

    def __init__(self, root=None, *, budget=CACHE_BYTES):
        '''
        初始化限流与票据容器，首次使用前不触碰磁盘。
        '''
        self.root = (Path(root) if root is not None else CORE["DECODEX_HOME"] / "cache" / "media").resolve()
        self.budget = budget
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(2)
        self.tickets = OrderedDict()
        self.validated = OrderedDict()
        self.transferring = {}

    def matching_cache(self, folder, key):
        '''
        返回该授权范围最近使用的远端副本及其原始文件指纹。
        '''
        for path in folder.glob(key + ".*.blob"):
            try:
                marks = path.name.split(".")[1]
                info = tuple(map(int, marks.split("_")))
                if len(info) == 4 and path.stat().st_size == info[2]:
                    return path, info
            except (OSError, ValueError, IndexError):
                continue
        return None

    def prune(self, keep):
        '''
        以最后访问时刻淘汰整机缓存，保留正在提交的文件。
        '''
        entries = []
        for path in self.root.glob("*/*.blob"):
            try:
                st = path.stat()
                entries.append((st.st_mtime_ns, st.st_size, path))
            except OSError:
                continue
        total = sum(size for _, size, _ in entries)
        count = len(entries)
        for stamp, size, path in sorted(entries):
            if total <= self.budget and count <= CACHE_FILES:
                break
            if path != keep:
                path.unlink(missing_ok=True)
                total -= size
                count -= 1
        for path in self.root.glob("*/.media-*.part"):
            try:
                if time.time() - path.stat().st_mtime > 600:
                    path.unlink(missing_ok=True)
            except OSError:
                continue

    def cache_copy(self, final, size, mime, read, finish=lambda: None, replace_key=None):
        '''
        分块写入临时文件，通过格式和长度校验后原子发布，失败时清理分片。
        '''
        if size > self.budget:
            raise MediaError(413)
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        final.parent.mkdir(mode=0o700, exist_ok=True)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w+b", dir=final.parent, prefix=".media-", suffix=".part", delete=False) as out:
                tmp = Path(out.name)
                remaining = size
                while remaining:
                    chunk = read(min(remaining, CHUNK))
                    if not chunk or len(chunk) > remaining:
                        raise MediaError(503)
                    out.write(chunk)
                    remaining -= len(chunk)
                finish()
                out.flush()
                out.seek(0)
                check_media(out, mime, size)
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                tmp.replace(final)
                if replace_key:
                    for old in final.parent.glob(replace_key + ".*.blob"):
                        if old != final:
                            old.unlink(missing_ok=True)
                self.prune(final)
            finally:
                os.close(fd)
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def attachments(self, raw, host):
        '''
        保留用户图片的路径或小型缓存引用，不把大块 Base64 放进 SSE 与线程快照。
        '''
        images = []
        for item in raw:
            if not isinstance(item, dict) or item.get("type") not in {"localImage", "image"}:
                continue
            source = item.get("path") or item.get("url") or item.get("imageUrl") or item.get("image_url")
            if isinstance(source, str) and source.startswith("data:"):
                try:
                    images.append({"path": self.cache_inline(source, host)})
                except (MediaError, ValueError, OSError):
                    images.append({"error": "附件图像不可预览"})
            elif isinstance(source, str) and len(source) <= 4096 and not source.lower().startswith(("http:", "https:")):
                images.append({"path": source})
            else:
                images.append({"error": "此图片附件仅在 Codex 中可用"})
            if len(images) >= 20:
                break
        return images

    def cache_inline(self, source, host):
        '''
        对 daemon 保存的 data URL 校验并缓存，返回可核对的内容哈希引用。
        '''
        match = DATA_IMAGE.match(source)
        ext = DATA_EXT.get(match[1].lower()) if match else None
        if not ext or len(source) - match.end() > ((LIMITS["image"] + 2) // 3) * 4:
            raise MediaError(415)
        digest = hashlib.sha256(source.encode()).hexdigest()
        key = f"{digest}.inline.blob"
        final = self.root / host / key
        if not final.is_file():
            try:
                data = base64.b64decode(source[match.end():], validate=True)
            except (ValueError, binascii.Error):
                raise MediaError(415) from None
            if len(data) > LIMITS["image"]:
                raise MediaError(413)
            with memory_reader(data) as read:
                self.cache_copy(final, len(data), match[1].lower(), read)
        return f"inline:{digest}{ext}"

    def remote_path(self, host, path, cwd, referenced, online, mime):
        '''
        命中新鲜缓存时不连 SSH。超过校验窗读取指纹，离线时保留已授权旧副本。
        '''
        key = hashlib.sha256(json.dumps([path, cwd, referenced]).encode()).hexdigest()
        folder = self.root / host
        job = host, key
        with self.lock:
            cache = self.matching_cache(folder, key)
            fresh = cache and time.monotonic() - self.validated.get(cache[0], -REVALIDATE) < REVALIDATE
            if cache and (fresh or not online):
                return cache[0]
            if not online:
                raise MediaError(503)
            pending = self.transferring.get(job)
            owner = pending is None
            if owner:
                if not self.slots.acquire(blocking=False):
                    if cache:
                        return cache[0]
                    raise MediaError(503, "媒体读取繁忙，请稍后重试")
                pending = self.transferring[job] = Future()
        if not owner:
            try:
                return pending.result(timeout=SSH_TIMEOUT + 5)
            except FutureTimeout:
                raise MediaError(503) from None
        try:
            final = self.pull_remote(host, path, cwd, referenced, mime, cache, key)
            pending.set_result(final)
            return final
        except Exception as error:
            pending.set_exception(error)
            raise
        finally:
            with self.lock:
                self.transferring.pop(job, None)
                self.slots.release()

    def pull_remote(self, host, path, cwd, referenced, mime, cache, key):
        '''
        对一个远端文件执行唯一的在途读取。传输失败时使用仍受授权的旧副本。
        '''
        try:
            have = list(cache[1]) if cache else None
            with ssh_file(host, {"path": path, "cwd": cwd, "referenced": referenced, "have": have}) as (info, read, finish):
                if info[2] > LIMITS[file_kind(path)[0]]:
                    raise MediaError(413)
                if cache and info == cache[1] and cache[0].is_file():
                    final = cache[0]
                    finish()
                else:
                    final = self.root / host / (key + "." + "_".join(map(str, info)) + ".blob")
                    self.cache_copy(final, info[2], mime, read, finish, key)
            with self.lock:
                self.validated[final] = time.monotonic()
                self.validated.move_to_end(final)
                if len(self.validated) > CACHE_FILES:
                    self.validated.popitem(last=False)
            return final
        except MediaError as error:
            if error.status == 503 and cache:
                return cache[0]
            if error.status in {403, 404, 413, 415} and cache:
                cache[0].unlink(missing_ok=True)
            raise
        except OSError:
            if cache:
                return cache[0]
            raise MediaError(503) from None

    def prepare(self, board, host, thread_id, target, download=False):
        '''
        核对 host 与会话，匹配 cwd 或真实消息中的文件引用后签发限范围票据。
        '''
        if not isinstance(host, str) or not HOST_NAME.fullmatch(host) or not isinstance(thread_id, str):
            raise MediaError(403)
        if not isinstance(target, str) or len(target) > 4096:
            raise MediaError(403)
        with board.cond:
            row = board.rows.get((host, thread_id))
            if not row or host not in board.workers:
                raise MediaError(403)
            cwd = row.get("cwd")
            cwd = posixpath.normpath(cwd) if isinstance(cwd, str) and cwd.startswith("/") else ""
            online = board.hosts.get(host, {}).get("state") == "online"
            path = "" if INLINE.fullmatch(target) else resolve_target(target, cwd)
            inside = bool(path and beneath(path, cwd))
            # cwd 内不扫描消息，外部文件必须有加载过的真实消息引用。
            items = [] if inside else [
                (item.get("text"), tuple(image.get("path") for image in item.get("images", [])))
                for turn in board.views.get((host, thread_id), {}).get("turns", {}).values()
                for item in turn.get("items", {}).values() if item.get("type") in {"userMessage", "agentMessage", "plan"}
            ]
        inline = INLINE.fullmatch(target)
        cached = None
        referenced = False
        if inline:
            if not any(target in images for _, images in items):
                raise MediaError(403)
            path = "附件" + inline[2]
            cached = self.root / host / (inline[1] + ".inline.blob")
        elif not inside:
            if sensitive(path):
                raise MediaError(403)
            referenced = any(
                any(same_target(raw, cwd, path) for raw in images)
                or isinstance(text, str) and any(same_target(raw, cwd, path) for raw in referenced_paths(text))
                for text, images in items
            )
            if not referenced:
                raise MediaError(403)
        if not inline and sensitive(path):
            raise MediaError(403)
        kind, mime = file_kind(path)
        response_mime = "application/octet-stream" if download else mime
        if not inline and host != "local":
            cached = self.remote_path(host, path, cwd, referenced, online, response_mime)
        with self.open_source(path, cwd, referenced, cached) as stream:
            info = fingerprint(stream)
            if info[2] > LIMITS[kind]:
                raise MediaError(413)
            check_media(stream, response_mime, info[2])
        name = posixpath.basename(path)
        source = MediaSource(host, thread_id, path, cwd, referenced, cached, info, response_mime, kind, name)
        ticket = secrets.token_urlsafe(24)
        with self.lock:
            self.tickets[ticket] = (time.monotonic() + (DOWNLOAD_TTL if download else TICKET_TTL), source)
            if len(self.tickets) > 4096:
                self.tickets.popitem(last=False)
        return {"url": "/api/media/content?t=" + ticket, "name": name, "kind": kind, "size": info[2]}

    def ticket(self, key):
        '''
        查找尚未过期的随机票据，原始路径从不进入媒体 URL。
        '''
        with self.lock:
            deadline, source = self.tickets.get(key, (0, None))
            return source if deadline > time.monotonic() else None

    @contextmanager
    def open_source(self, path, cwd, referenced, cached):
        '''
        打开经过路径校验的本地文件或普通缓存文件，成功访问更新 LRU。
        '''
        if cached is None:
            with open_authorized(path, cwd, referenced) as stream:
                yield stream
            return
        try:
            stream = open_nofollow(str(cached))
        except OSError:
            raise MediaError(404, "可用缓存已过期，请重新加载") from None
        with stream:
            try:
                os.utime(stream.fileno(), None)
            except OSError:
                pass
            yield stream

    @contextmanager
    def read_ticket(self, board, source):
        '''
        在线程仍存在时提供同一文件版本。每次读取本地文件重新验证真实路径。
        '''
        with board.cond:
            row = board.rows.get((source.host, source.thread_id))
            cwd = (row or {}).get("cwd")
            cwd = posixpath.normpath(cwd) if isinstance(cwd, str) and cwd.startswith("/") else ""
            if not row or source.host not in board.workers or cwd != source.cwd:
                raise MediaError(403)
        with self.open_source(source.path, source.cwd, source.referenced, source.cached) as stream:
            info = fingerprint(stream)
            # 缓存文件的本地 mtime 用于 LRU。已固定 inode 与长度的版本不受访问时间影响。
            if (source.cached and info[:3] != source.info[:3]) or (not source.cached and info != source.info):
                raise MediaError(409)
            yield stream


@contextmanager
def memory_reader(data):
    '''
    把已解码的图片字节接入与 SSH 相同的分块缓存路径。
    '''
    from io import BytesIO

    with BytesIO(data) as stream:
        yield stream.read
