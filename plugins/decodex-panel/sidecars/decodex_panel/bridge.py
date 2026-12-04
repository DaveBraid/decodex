"""复用 DeCodex CLI 的连接和项目发现，向面板提供双向 RPC。"""

from __future__ import annotations

import itertools
import json
import queue
import re
import runpy
import sqlite3
import threading
from contextlib import closing
from pathlib import Path


HERE = Path(__file__).resolve().parent
ENTRY = HERE.parents[1] / "bin" / "decodex"
if not ENTRY.is_file():
    ENTRY = HERE.parents[3] / "bin" / "decodex"
CORE = runpy.run_path(str(ENTRY))
TITLE_PREFIX = CORE["TITLE_PREFIX"]
HOST_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,252}\Z")
PROJECT_KEYS = ("local-projects", "remote-projects", "project-order", "project-appearances",
                "pinned-project-ids", "active-remote-project-id")
WORKSPACE_KEYS = (*PROJECT_KEYS, "codex-managed-remote-connections")


class PanelError(RuntimeError):
    """可安全返回给面板的错误。"""


class RpcError(PanelError):
    """来自 app-server 的 JSON-RPC 错误，保留错误码用于兼容降级。"""

    def __init__(self, error):
        '''
        输入 app-server 错误对象，保留消息与错误码。
        '''
        super().__init__(str(error.get("message") or "Codex 拒绝了请求")[:800])
        self.code = error.get("code")


QUOTA_ACCOUNT_TYPES = {"chatgpt", "apiKey", "amazonBedrock", "agentIdentity", "personalAccessToken"}
QUOTA_PLANS = {
    "free", "go", "plus", "pro", "prolite", "team", "business", "business_prolite", "self_serve_business_usage_based",
    "enterprise", "ent26", "enterprise_cbp_automation", "enterprise_cbp_usage_based",
    "edu", "edu_plus", "edu_pro", "sci", "sci_plus", "unknown",
}
QUOTA_LIMIT_STATES = {
    "rate_limit_reached", "workspace_owner_credits_depleted", "workspace_member_credits_depleted",
    "workspace_owner_usage_limit_reached", "workspace_member_usage_limit_reached",
}


def quota_bucket(raw, fallback="codex"):
    '''
    从 RPC 桶或单桶通知中提取展示字段。输入额度对象和旧协议的桶名，返回净化后的字段。
    保留显式空值，供通知合并时区分空窗口与未发送的窗口。
    '''
    if not isinstance(raw, dict):
        return {}
    limit_id = raw.get("limitId") or fallback
    if not isinstance(limit_id, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", limit_id):
        return {}
    if re.search(r"(?:token|cookie|secret|acct[_-]|org[_-]|sk[_-]|[a-f0-9]{16})", limit_id, re.I):
        return {}
    bucket = {"limitId": limit_id}
    label = raw.get("limitName")
    if "limitName" in raw:
        # 仅接收简短可读标签，过滤疑似凭证、ID 和联系方式。
        safe_label = isinstance(label, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 _().-]{0,47}", label)
        bucket["limitName"] = label if safe_label and not re.search(
            r"(?:token|cookie|secret|acct[_-]|org[_-]|sk[_-]|[a-f0-9]{16}|[a-z0-9]{24})", label, re.I
        ) else None
    for key in ("primary", "secondary"):
        if key not in raw:
            continue
        window = raw[key]
        if not isinstance(window, dict):
            bucket[key] = None
            continue
        clean = {}
        used = window.get("usedPercent")
        if type(used) in (int, float) and 0 <= used < float("inf"):
            clean.update(usedPercent=used, remainingPercent=max(0, 100 - used))  # 超出额度时停在 0%。
        for field, maximum in (("windowDurationMins", 52_596_000), ("resetsAt", 253_402_300_799)):
            value = window.get(field)
            if type(value) is int and 0 < value <= maximum:
                clean[field] = value
        bucket[key] = clean or None
    for key, options in (("planType", QUOTA_PLANS), ("rateLimitReachedType", QUOTA_LIMIT_STATES)):
        if key in raw:
            value = raw[key]
            bucket[key] = value if isinstance(value, str) and value in options else None
    if "credits" in raw:
        credits = raw["credits"]
        clean = {}
        if isinstance(credits, dict):
            clean.update({key: credits[key] for key in ("hasCredits", "unlimited") if type(credits.get(key)) is bool})
            balance = credits.get("balance")
            if balance is None or (type(balance) in (str, int, float) and re.fullmatch(r"\d{1,18}(?:\.\d{1,8})?", str(balance))):
                clean["balance"] = balance
        bucket["credits"] = clean or None
    return bucket


def read_quota(wire):
    '''
    在已有 RPC 连接上查询登录类型和额度，返回可对外发布的结果。
    '''
    account_result = wire.call("account/read", {"refreshToken": False}, timeout=8)
    account = account_result.get("account")
    if account is None:
        status = "noSubscription" if account_result.get("requiresOpenaiAuth") is False else "signedOut"
        return {"status": status}
    login = account.get("type") if isinstance(account, dict) else None
    info = {"loginType": login if isinstance(login, str) and login in QUOTA_ACCOUNT_TYPES else "unknown"}
    if login in ("apiKey", "amazonBedrock"):
        return {**info, "status": "noSubscription"}
    plan = account.get("planType") if isinstance(account, dict) else None
    if isinstance(plan, str) and plan in QUOTA_PLANS:
        info["planType"] = plan
    raw = wire.call("account/rateLimits/read", timeout=8, omit_params=True)
    buckets = {}
    bucket = quota_bucket(raw.get("rateLimits"))
    if bucket:
        buckets[bucket["limitId"]] = bucket
    multiple = raw.get("rateLimitsByLimitId")
    if isinstance(multiple, dict):
        for key, value in multiple.items():
            bucket = quota_bucket(value, key)
            if bucket:
                buckets[bucket["limitId"]] = {**buckets.get(bucket["limitId"], {}), **bucket}
    resets = raw.get("rateLimitResetCredits")
    count = resets.get("availableCount") if isinstance(resets, dict) else None
    if type(count) is int and 0 <= count <= 1_000_000:
        info["rateLimitResetCredits"] = {"availableCount": count}
    return {**info, "status": "ok", "buckets": buckets}


def ssh_host_id(value):
    '''
    从 Codex 已登记的 SSH 项目标识中取出目标；其他远端类型没有 SSH 目标。
    '''
    if not isinstance(value, str):
        return ""
    kind, _, target = value.partition(":")
    return target if kind in {"ssh", "remote-ssh"} or kind.startswith("remote-ssh-") else ""


def workspace_settings(connection):
    '''
    读取 Desktop 原生 settings 数据库中面板需要的全局键。
    '''
    placeholders = ",".join("?" for _ in WORKSPACE_KEYS)
    return {key: json.loads(value) for key, value in connection.execute(
        f"SELECT key, value FROM settings WHERE scope = 'global' AND key IN ({placeholders})", WORKSPACE_KEYS)}


def read_workspace_state(path):
    '''
    读取当前 Desktop 的原生设置；旧版本只有 JSON。
    '''
    database = path.with_suffix(".sqlite")
    if database.is_file():
        with closing(sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            state = workspace_settings(connection)
        if state:
            return state
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("Invalid Codex state")
    return state


def ssh_host_ids(state):
    '''
    输出 SSH 主机名到原生 hostId 的映射，不扫描用户 SSH 配置。
    '''
    hosts = {}
    configured = {}
    connections = state.get("codex-managed-remote-connections")
    for connection in connections if isinstance(connections, list) else ():
        if not isinstance(connection, dict):
            continue
        identifier = connection.get("hostId")
        target = ssh_host_id(identifier)
        if not target:
            continue
        # 已配置的 alias 优先，避免把内部连接 ID 当作 SSH 地址。
        host = connection.get("alias") or connection.get("hostname") or target
        if isinstance(host, str) and HOST_NAME.fullmatch(host):
            configured[identifier] = host
            if host != "local":
                hosts.setdefault(host, identifier)
    projects = state.get("remote-projects")
    for project in projects if isinstance(projects, list) else ():
        if not isinstance(project, dict):
            continue
        identifier = project.get("hostId")
        host = configured.get(identifier, ssh_host_id(identifier)) if isinstance(identifier, str) else ""
        if HOST_NAME.fullmatch(host) and host != "local":
            hosts.setdefault(host, identifier)
    return hosts


def discover_hosts(local_only: bool) -> dict[str, bool]:
    '''
    发现本机和 Codex 登记的 SSH 主机，分别发起后台探测。
    '''
    if local_only:
        return {"local": True}
    try:
        state = read_workspace_state(CORE["GLOBAL_STATE"])
    except (OSError, ValueError, sqlite3.Error):
        return {"local": True}
    return dict.fromkeys(("local", *ssh_host_ids(state)), True)


class Rpc:
    """一个接收线程负责读帧，HTTP 与巡检线程只提交请求。"""

    def __init__(self, host, receive, disconnected):
        '''
        输入主机和事件回调，连接已有 daemon 并启动接收循环。
        '''
        self.client = CORE["AppServerClient"](host, start_daemon=False)
        self.info = self.client.info
        self.pending = {}
        self.ids = itertools.count(100)
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.receive = receive
        self.disconnected = disconnected
        self.reader = threading.Thread(target=self.read, name="decodex-rpc", daemon=True)
        self.reader.start()

    def call(self, method, params=None, *, timeout=12, omit_params=False):
        '''
        发送一条 RPC 并等待其响应。通知由接收线程独立分发。
        '''
        result = queue.Queue(maxsize=1)
        with self.lock:
            if self.closed.is_set():
                raise PanelError("Codex 连接已断开")
            number = next(self.ids)
            self.pending[number] = result
        try:
            message = {"jsonrpc": "2.0", "id": number, "method": method}
            if not omit_params:
                message["params"] = params or {}
            self.client.send_json(message)
        except (OSError, RuntimeError) as error:
            with self.lock:
                self.pending.pop(number, None)
            raise PanelError("写入 Codex 连接失败，操作状态待确认") from error
        try:
            value = result.get(timeout=timeout)
        except queue.Empty as error:
            raise PanelError("Codex 响应超时，操作状态待确认") from error
        finally:
            with self.lock:
                self.pending.pop(number, None)
        if isinstance(value, Exception):
            raise value
        if "error" in value:
            raise RpcError(value["error"])
        return value.get("result") or {}

    def read(self):
        '''
        接收响应、通知及服务端请求。服务端请求只交给只读事件解析器。
        '''
        try:
            while not self.closed.is_set():
                message = self.client.recv_json()
                if "method" in message:
                    self.receive(message)
                else:
                    with self.lock:
                        recipient = self.pending.pop(message.get("id"), None)
                    if recipient:
                        recipient.put_nowait(message)
        except (OSError, ValueError, RuntimeError):
            pass
        finally:
            self.close()
            self.disconnected()

    def close(self):
        '''
        关闭底层连接，并结束正在等待的 RPC。
        '''
        with self.lock:
            if self.closed.is_set():
                return
            self.closed.set()
            waiters, self.pending = self.pending, {}
        self.client.close()
        for waiter in waiters.values():
            waiter.put_nowait(PanelError("Codex 连接已断开，操作状态待确认"))
