"""读写 Codex Desktop 的本地与 SSH 项目目录。"""

from __future__ import annotations

import fcntl
import json
import os
import posixpath
import sqlite3
import tempfile
import time
import unicodedata
from contextlib import closing, nullcontext
from uuid import uuid4

from bridge import PROJECT_KEYS, PanelError, read_workspace_state, ssh_host_id, ssh_host_ids, workspace_settings


NATIVE_ICONS = frozenset("""
folder currency-dollar book graduation-cap edit writing function terminal music popcorn customize
palette stethoscope health lotus suitcase bar-chart kettlebell dumbbell logs scale desk-globe
plane globe wrench paw flask brain heart plant
""".split())


def unique_object(pairs):
    '''
    将 JSON 对象转换为字典，遇到重复键时拒绝覆盖原始文件。
    '''
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate state key")
    return obj


def absolute_root(value):
    '''
    校验本地或 SSH 的 POSIX 目录输入，仅规范路径，避免在文件系统上执行操作。
    '''
    if (not isinstance(value, str) or not value.startswith("/") or len(value) > 4096
            or any(ord(char) < 32 for char in value)):
        raise PanelError("请输入绝对目录路径，例如 /workspace/project")
    return posixpath.normpath("/" + value.lstrip("/"))


def validated_marker(value):
    '''
    校验 Desktop 的 icon 或 emoji 标记。自定义字符也用原生 emoji 标记保存。
    '''
    if value is None:
        return None
    if isinstance(value, dict):
        kind = value.get("kind")
        icon, custom = value.get("icon"), value.get("emoji")
        if kind == "icon" and isinstance(icon, str) and icon in NATIVE_ICONS:
            return {"kind": kind, "icon": icon}
        if (kind == "emoji" and isinstance(custom, str) and 1 <= len(custom.strip()) <= 24
                and not any(unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in custom)):
            return {"kind": kind, "emoji": custom.strip()}
    raise PanelError("请选择原生图标，或输入 1–24 个字符")


def catalog(state, hosts):
    '''
    将原生项目转为面板列表，保留原生 ID、项目顺序及所有根目录。
    '''
    local = state.get("local-projects")
    remote = state.get("remote-projects")
    appearances = state.get("project-appearances")
    order = state.get("project-order")
    rank = {pid: i for i, pid in enumerate(order) if isinstance(pid, str)} if isinstance(order, list) else {}
    by_id = {native: alias for alias, native in ssh_host_ids(state).items()}
    items = []
    for pid, row in local.items() if isinstance(local, dict) else ():
        if isinstance(row, dict):
            roots = row.get("rootPaths") or []
            if isinstance(roots, list):
                items.append((pid, "local", row.get("name"), roots, row.get("updatedAt")))
    for row in remote if isinstance(remote, list) else ():
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            native = row.get("hostId")
            host = by_id.get(native, ssh_host_id(native)) if isinstance(native, str) else ""
            items.append((row["id"], host, row.get("label"), [row.get("remotePath")], None))
    result = []
    for pid, host, name, roots, updated in items:
        if host not in hosts:
            continue
        paths = [p for p in roots if isinstance(p, str) and p.startswith("/")]
        style = appearances.get(pid) if isinstance(appearances, dict) else None
        title = name if isinstance(name, str) and name else (posixpath.basename(paths[0].rstrip("/")) if paths else "")
        result.append({"id": pid, "host": host, "title": title or "未命名项目",
                       "roots": paths, "order": rank.get(pid, len(rank)), "updatedAt": updated,
                       "marker": style.get("marker") if isinstance(style, dict) else None})
    return result


class ProjectStore:
    """项目设置只写本机，目录与线程数据库保持独立。"""

    def __init__(self, state_path):
        '''
        指定 Codex 的 JSON 文件。新版本的 SQLite 与之位于同一目录。
        '''
        self.path = state_path.absolute()
        self.database = self.path.with_suffix(".sqlite")

    def read(self, hosts):
        '''
        从当前原生设置读取项目，不改动任何文件。
        '''
        try:
            return catalog(read_workspace_state(self.path), hosts)
        except (OSError, ValueError, sqlite3.Error) as error:
            raise PanelError("Codex 项目设置暂不可读") from error

    def change(self, body, local_only=False):
        '''
        在文件锁及可用的原生事务中执行项目变更，原子更新 JSON 镜像。
        '''
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_name(".decodex-projects.lock")
            lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.write_locked(body, local_only)
            finally:
                os.close(lock)
        except (OSError, sqlite3.Error, ValueError) as error:
            raise PanelError("Codex 项目设置无法安全写入，请检查文件完整性或重试") from error

    def original_bytes(self):
        '''
        读取当前镜像的原始字节，拒绝覆盖符号链接。
        '''
        if self.path.is_symlink():
            raise PanelError("Codex 项目 JSON 为符号链接，操作未写入")
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def write_locked(self, body, local_only):
        '''
        用最新设置计算差异；SQLite 事务仅更新项目关联键。
        '''
        if self.database.is_symlink():
            raise PanelError("Codex 设置数据库为符号链接，操作未写入")
        use_db = self.database.is_file()
        storage = (closing(sqlite3.connect(self.database.as_uri() + "?mode=rw", uri=True, timeout=3))
                   if use_db else nullcontext(None))
        with storage as connection:
            if connection is not None:
                connection.execute("BEGIN IMMEDIATE")
            before = self.original_bytes()
            mirror = {} if before is None else json.loads(before, object_pairs_hook=unique_object)
            if not isinstance(mirror, dict):
                raise ValueError("Invalid state JSON")
            native = workspace_settings(connection) if connection is not None else {}
            state = native or mirror.copy()
            prior = {k: json.dumps(state.get(k), allow_nan=False) for k in PROJECT_KEYS}
            self.apply(state, body, local_only)
            changes = {k: state[k] for k in PROJECT_KEYS if json.dumps(state.get(k), allow_nan=False) != prior[k]}
            if not changes:
                return
            updated = json.dumps({**mirror, **changes}, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            if connection is not None:
                connection.executemany(
                    "INSERT INTO settings(scope,key,value) VALUES('global',?,?) "
                    "ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value",
                    [(key, json.dumps(value, ensure_ascii=False, allow_nan=False)) for key, value in changes.items()])
            self.replace_bytes(updated, before)
            if connection is not None:
                try:
                    connection.commit()
                except sqlite3.Error:
                    # 数据库未提交时回退镜像，避免覆盖其他进程更新的 JSON。
                    if before is None:
                        if self.original_bytes() == updated:
                            self.path.unlink()
                    else:
                        self.replace_bytes(before, updated)
                    raise

    def replace_bytes(self, payload, expected):
        '''
        在同一目录写临时文件并原子替换；检测写入期间的外部变更。
        '''
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".decodex-projects-", delete=False) as stream:
                temp = stream.name
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if self.original_bytes() != expected:
                raise PanelError("Codex 项目设置刚刚变化，请重试")
            os.replace(temp, self.path)
        finally:
            if temp:
                try:
                    os.unlink(temp)
                except FileNotFoundError:
                    pass

    def apply(self, state, body, local_only):
        '''
        只变更被选中的原生项目和直接关联的顺序、外观字段。
        '''
        action, host, pid = body.get("action"), body.get("host"), body.get("id")
        if action not in {"create", "update", "delete"} or not isinstance(host, str):
            raise PanelError("无效的项目操作")
        remotes = {} if local_only else ssh_host_ids(state)
        if host != "local" and host not in remotes:
            raise PanelError("此主机未在 Codex 中登记")
        for key, shape in (("local-projects", dict), ("remote-projects", list), ("project-order", list),
                           ("project-appearances", dict), ("pinned-project-ids", list)):
            if key in state and not isinstance(state[key], shape):
                raise PanelError("Codex 项目设置格式不完整，操作未写入")
        local = state.get("local-projects", {})
        remote = state.get("remote-projects", [])
        order = state.get("project-order", [])
        appearances = state.get("project-appearances", {}).copy()
        native_host = remotes.get(host)
        row = None
        if action != "create":
            if not isinstance(pid, str):
                raise PanelError("请选择一个项目")
            row = (local.get(pid) if host == "local" else next(
                (r for r in remote if isinstance(r, dict) and r.get("id") == pid
                 and (r.get("hostId") == native_host or ssh_host_id(r.get("hostId")) == host)), None))
            if not isinstance(row, dict):
                raise PanelError("项目已变更，请刷新后重试")
        if action == "delete":
            if host == "local":
                state["local-projects"] = {key: value for key, value in local.items() if key != pid}
            else:
                state["remote-projects"] = [item for item in remote if item is not row]
            for key in ("project-order", "pinned-project-ids"):
                if key in state:
                    state[key] = [value for value in state[key] if value != pid]
            if state.get("active-remote-project-id") == pid:
                state["active-remote-project-id"] = None
            if pid in appearances:
                appearances.pop(pid)
                state["project-appearances"] = appearances
            return
        marker = validated_marker(body.get("marker"))
        name = body.get("title")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 160 or any(ord(c) < 32 for c in name):
            raise PanelError("请输入有效的项目标题")
        name = name.strip()
        now = int(time.time() * 1000)
        if action == "create":
            root = absolute_root(body.get("path"))
            for existing in catalog(state, {host}):
                if any(posixpath.normpath("/" + path.lstrip("/")) == root for path in existing["roots"]):
                    raise PanelError("此目录已添加到项目")
            pid = str(uuid4())
            if host == "local":
                state["local-projects"] = {**local, pid: {"id": pid, "name": name, "rootPaths": [root],
                                                         "createdAt": now, "updatedAt": now}}
            else:
                state["remote-projects"] = [{"id": pid, "hostId": native_host, "label": name, "remotePath": root}, *remote]
            state["project-order"] = [pid, *order]
        elif host == "local":
            state["local-projects"] = {**local, pid: {**row, "name": name, "updatedAt": now}}
        else:
            state["remote-projects"] = [{**item, "label": name} if item is row else item for item in remote]
        if marker is not None:
            existing = appearances.get(pid)
            existing = existing if isinstance(existing, dict) else {}
            appearances[pid] = {**existing, "color": existing.get("color") or "black", "marker": marker}
            state["project-appearances"] = appearances
        elif pid in appearances:
            appearances.pop(pid)
            state["project-appearances"] = appearances
