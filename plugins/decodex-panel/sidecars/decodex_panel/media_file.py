"""本机及 SSH 共用的只读文件边界与媒体识别。"""

from __future__ import annotations

import errno
import json
import os
import posixpath
import re
import shutil
import stat
import sys
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urlsplit


MIB = 1024 * 1024
LIMITS = {"image": 20 * MIB, "video": 200 * MIB, "file": 200 * MIB}
IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".gif": "image/gif", ".svg": "image/svg+xml", ".bmp": "image/bmp", ".avif": "image/avif",
}
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}
LINE = re.compile(r"#L[0-9]+(?:-L?[0-9]+)?\Z", re.IGNORECASE)
MIME_ERRORS = {
    403: "文件不在此会话的读取范围内",
    404: "文件不存在或已移动",
    409: "文件已变更，请重新加载",
    413: "文件超过面板的大小限制",
    415: "文件内容与媒体格式不符",
    503: "SSH 主机离线或读取超时，且没有可用缓存",
}


class MediaError(Exception):
    """返回给面板的有限状态及短提示。"""

    def __init__(self, status, message=None):
        '''
        保留 HTTP 状态，屏蔽操作系统错误里的私有路径。
        '''
        self.status = status
        super().__init__(message or MIME_ERRORS[status])


def resolve_target(raw, cwd):
    '''
    解析本机或远端路径，返回 POSIX 绝对路径；仅识别 file URI 和相对路径。
    '''
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        raise MediaError(403)
    if raw.lower().startswith("file:"):
        try:
            url = urlsplit(raw)
        except ValueError:
            raise MediaError(403) from None
        if url.netloc.casefold() not in {"", "localhost"} or url.query or not url.path.startswith("/"):
            raise MediaError(403)
        raw = url.path
    elif re.match(r"^[a-z][a-z0-9+.-]*:", raw, re.IGNORECASE) or raw.startswith("//"):
        raise MediaError(403)
    raw = unquote(LINE.sub("", raw), errors="strict")
    if (not raw or "\\" in raw or raw.startswith("//") or ".." in raw.split("/")
            or any(ord(char) < 32 or ord(char) == 127 for char in raw)):
        raise MediaError(403)
    if not raw.startswith("/") and not cwd:
        raise MediaError(403)
    return posixpath.normpath(posixpath.join(cwd or "/", raw))


def beneath(path, root):
    '''
    判断路径是否处于有效工作目录内，文件系统根目录不能作为放行范围。
    '''
    return bool(root and root != "/" and (path == root or path.startswith(root + "/")))


def sensitive(path):
    '''
    同时检查请求路径及真实路径，屏蔽常见凭据和宿主私有状态。
    '''
    p = path.casefold()
    if any(p == root or p.startswith(root + "/") for root in
           ("/dev", "/etc", "/private/etc", "/proc", "/sys", "/run", "/private/var/db", "/var/db")):
        return True
    parts = p.split("/")
    if set(parts) & {
        ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".git", ".gemini", ".decodex",
        "keychains", "keyrings", ".password-store", ".docker", ".secrets",
    }:
        return True
    if any((part == ".codex" and next_part not in {"visualizations", "attachments", "tmp"})
           or (part == ".config" and next_part in {"gh", "gcloud", "op", "1password", "rclone"})
           for part, next_part in zip(parts, parts[1:])):
        return True
    name = parts[-1]
    return (name in {"auth.json", "auth.toml", "credentials", "secrets", ".netrc", ".npmrc", ".pypirc",
                    ".git-credentials", ".htpasswd", "shadow", "passwd", "kubeconfig", "cookies", "login data",
                    ".bash_history", ".zsh_history", "cookies.sqlite"}
            or name.startswith((".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials.", "secrets."))
            or name.endswith((".pem", ".key", ".p12", ".pfx", ".kdbx", ".keychain", ".keychain-db")))


def file_kind(path):
    '''
    返回扩展名对应的媒体类别及预览 MIME，普通文件使用下载类型。
    '''
    ext = posixpath.splitext(path)[1].lower()
    if ext in IMAGE_TYPES:
        return "image", IMAGE_TYPES[ext]
    if ext in VIDEO_TYPES:
        return "video", VIDEO_TYPES[ext]
    return "file", "application/octet-stream"


def open_nofollow(path):
    '''
    从根逐级用目录描述符打开，拒绝解析路径后出现的符号链接及非普通文件。
    '''
    parts = path.split("/")[1:]
    folder = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            next_folder = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = next_folder
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise MediaError(403)
        return os.fdopen(fd, "rb")
    finally:
        os.close(folder)


def fingerprint(stream):
    '''
    获得已打开文件的设备、inode、大小与修改时刻，供缓存与 Range 使用。
    '''
    st = os.fstat(stream.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def open_authorized(path, cwd, referenced):
    '''
    授权 cwd 内文件及消息明确引用的文件。显式引用也不可借符号链接越界。
    '''
    if sensitive(path) or not (referenced or beneath(path, cwd)):
        raise MediaError(403)
    try:
        real = os.path.realpath(path)
        root = os.path.realpath(cwd) if cwd else None
        # macOS 的 /tmp 和 /var 是系统别名，保留明确引用这些路径的附件。
        alias = sys.platform == "darwin" and path.startswith(("/tmp/", "/var/")) and real == "/private" + path
        if sensitive(real) or not (beneath(path, cwd) and beneath(real, root)
                                  or referenced and (real == path or alias)):
            raise MediaError(403)
        stream = open_nofollow(real)
    except FileNotFoundError:
        raise MediaError(404) from None
    except (PermissionError, NotADirectoryError):
        raise MediaError(403) from None
    except OSError as error:
        raise MediaError(403 if error.errno == errno.ELOOP else 404) from None
    if fingerprint(stream)[2] > LIMITS[file_kind(path)[0]]:
        stream.close()
        raise MediaError(413)
    return stream


def check_media(stream, mime, size):
    '''
    仅对匹配格式的真实图片和视频发预览 MIME，SVG 只接受无 DTD 的 XML 图像。
    '''
    if mime == "application/octet-stream":
        return
    data = stream.read(min(4096, size))
    signature = {
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/gif": data.startswith((b"GIF87a", b"GIF89a")),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
        "image/bmp": data.startswith(b"BM"),
        "image/avif": data[4:8] == b"ftyp" and data[8:12] in {b"avif", b"avis"},
        "video/mp4": data[4:8] == b"ftyp" and len(data) >= 16,
        "video/quicktime": data[4:8] in {b"ftyp", b"moov", b"mdat", b"wide", b"free"} and len(data) >= 16,
        "video/webm": data.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in data[:128],
    }
    if mime == "image/svg+xml":
        try:
            stream.seek(0)
            xml = stream.read(size).decode("utf-8-sig")
            lower = xml.lower()
            valid = "<!doctype" not in lower and "<!entity" not in lower and ET.fromstring(xml).tag == "{http://www.w3.org/2000/svg}svg"
        except (UnicodeError, ET.ParseError, ValueError):
            valid = False
    else:
        valid = signature.get(mime, False)
    stream.seek(0)
    if not valid:
        raise MediaError(415)


def serve_ssh():
    '''
    远端只读入口。返回文件指纹和必要的字节，无文件写入或 shell 路径插值。
    '''
    try:
        request = json.loads(sys.stdin.buffer.readline(64 * 1024))
        try:
            stream = open_authorized(request["path"], request["cwd"], request["referenced"])
        except MediaError as error:
            print(json.dumps({"error": error.status}), flush=True)
            return
        with stream:
            info = fingerprint(stream)
            print(json.dumps({"fingerprint": info}), flush=True)
            if list(info) != request["have"]:
                shutil.copyfileobj(stream, sys.stdout.buffer, 256 * 1024)
                sys.stdout.buffer.flush()
                if fingerprint(stream) != info:
                    raise SystemExit(2)
    except (KeyError, ValueError, OSError):
        raise SystemExit(2) from None


if __name__ == "__main__":
    serve_ssh()
