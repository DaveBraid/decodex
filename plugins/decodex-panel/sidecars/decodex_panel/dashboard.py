"""面板快照、Codex 事件归并和每台主机的连接生命周期。"""

from __future__ import annotations

import copy
import json
import re
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

from bridge import CORE, TITLE_PREFIX, PanelError, Rpc, RpcError, discover_hosts, quota_bucket, read_quota
from media import MediaStore
from projects import ProjectStore


APPROVALS = {
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
}
QUESTIONS = {"item/tool/requestUserInput", "mcpServer/elicitation/request"}
EXECUTION_ITEMS = {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall"}
GUARDIAN_REJECTIONS = {"denied", "timedout", "aborted"}
DELTAS = {
    "item/agentMessage/delta": ("agentMessage", "text", None),
    "item/reasoning/summaryTextDelta": ("reasoning", "summary", "summaryIndex"),
    "item/reasoning/textDelta": ("reasoning", "content", "contentIndex"),
    "item/commandExecution/outputDelta": ("commandExecution", "output", None),
    "item/fileChange/outputDelta": ("fileChange", "output", None),
    "item/plan/delta": ("plan", "text", None),
}
SOURCES = ["cli", "vscode", "exec", "appServer", "subAgent", "subAgentReview",
           "subAgentCompact", "subAgentThreadSpawn", "subAgentOther", "unknown"]
TERMINAL = {"completed", "failed", "interrupted", "cancelled", "canceled"}
INACTIVE = {"idle", "notLoaded", "systemError"}
TEXT_LIMIT = 160_000  # 单项内容上限，避免长命令占满事件缓存。
MAX_HISTORY_PAGE = 12  # 每次从 daemon 取的回合数。
QUOTA_TTL = 120  # 额度快照有效期（秒），独立于线程巡检。


def merge_quota_buckets(buckets, incoming):
    '''
    合并按 limitId 索引的额度桶，保留部分通知未提供的窗口字段。
    显式空值表示窗口或余额已移除。
    '''
    merged = dict(buckets)
    for key, value in incoming.items():
        previous = merged.get(key, {})
        merged[key] = {**previous, **value}
        for field in ("primary", "secondary", "credits"):
            if isinstance(previous.get(field), dict) and isinstance(value.get(field), dict):
                merged[key][field] = {**previous[field], **value[field]}
    return merged


def is_guardian_thread(thread, legacy=False):
    '''
    识别 Guardian 内部子线程。旧快照缺协议来源时使用保留模型名和标题。
    '''
    source = thread.get("source")
    subagent = source.get("subAgent", source.get("subagent")) if isinstance(source, dict) else None
    tag = thread.get("threadSource")
    return (
        isinstance(subagent, dict) and subagent.get("other") in ("guardian", "guardian_review")
        or tag in ("guardian_review", "guardianReview")
        or thread.get("model") == "codex-auto-review"
        or (thread.get("name") == "Guardian review" and thread.get("canAcceptDirectInput") is not True
            and (isinstance(subagent, dict) or (legacy and source is None)))
    )


def text(value, limit=TEXT_LIMIT):
    '''
    将协议文本限制在传输预算内，保留可见的截断提示。
    '''
    value = value if isinstance(value, str) else ""
    return value if len(value) <= limit else value[:limit] + "\n…（内容已截断）"


def patches(changes):
    '''
    选取 fileChange 中的路径和统一补丁，输出面板使用的文件列表。
    '''
    return [{"path": text(c.get("path"), 4096), "diff": text(c.get("diff")),
             "kind": (c.get("kind") or {}).get("type")} for c in (changes or [])]


def change_counts(diffs):
    '''
    统计统一补丁中的增删行，跳过文件头。
    '''
    added = removed = 0
    for patch in diffs:
        for line in patch.splitlines():
            if line.startswith("+") and not line.startswith("+++ "):
                added += 1
            elif line.startswith("-") and not line.startswith("--- "):
                removed += 1
    return {"added": added, "removed": removed}


def thread_item(raw, timing=None, previous=None):
    '''
    输入一个 Codex item，输出可展示的文本、状态、工具和文件字段。
    '''
    item = {"id": raw["id"], "type": raw.get("type", "item")}
    for k in ("status", "durationMs", "exitCode", "phase", "delivery", "cwd", "tool", "name", "server"):
        if raw.get(k) is not None:
            item[k] = raw[k]
    kind = item["type"]
    for k in ("text", "command"):
        if k in raw:
            item[k] = text(raw[k])
    if kind == "userMessage" and isinstance(raw.get("content"), list):
        item["text"] = text("\n".join(text(v.get("text")) for v in raw["content"]
                                      if isinstance(v, dict) and v.get("type") == "text"))
    if kind == "reasoning":
        for k in ("summary", "content"):
            parts = raw.get(k)
            parts = parts if isinstance(parts, list) else [parts]
            values = [text(part.get("text") if isinstance(part, dict) else part) for part in parts]
            # 回补或完成事件有时只给空数组，保留已收到的可读增量及索引。
            prior = (previous or {}).get(k, [])
            item[k] = [
                values[i] if i < len(values) and values[i].strip() else prior[i] if i < len(prior) else ""
                for i in range(max(len(values), len(prior)))
            ]
    if kind in {"commandExecution", "fileChange"}:
        if raw.get("aggregatedOutput") is not None:
            item["output"] = text(raw["aggregatedOutput"])
        if "changes" in raw:
            item["changes"] = patches(raw["changes"])
    for k in ("startedAtMs", "completedAtMs"):
        if timing and timing.get(k) is not None:
            item[k] = timing[k]
    return item


def question_summary(value):
    '''
    从结构化问题数组中选取问题正文，选项和回答保留在主对话。
    '''
    if isinstance(value, list):
        return text("\n".join((q.get("question") or q.get("prompt") or q.get("header") or "")
                              for q in value if isinstance(q, dict)), 2400)
    return text(value, 2400)


def is_text_question(item):
    '''
    输入 agentMessage，识别结构化提问、提问标记或带问句的中途消息。
    '''
    message = item.get("text") or ""
    return (bool(item.get("questions")) or "[ASK_USER]" in message
            or CORE["is_mid_turn_question_item"]({**item, "delivery": None})
            or (item.get("phase") == "commentary" or item.get("delivery") == "async")
            and message.rstrip().endswith(("?", "？")))


def answered_items(items):
    '''
    输入按回合顺序排列的 item 字典，输出最后一次用户输入之前的 item ID。
    '''
    last_reply = max((i for i, item in enumerate(items.values()) if item["type"] == "userMessage"), default=0)
    return set(list(items)[:last_reply])


def answered_question(key, card, answered=None):
    '''
    判断非阻塞提问是否位于已回答范围。收到新实时输入时范围为本回合全部旧提问。
    '''
    return (card["kind"] == "question" and not card["blocking"]
            and (answered is None or (card.get("itemId") or key.removeprefix("async:")) in answered))


def new_view():
    '''
    创建某主机上一个线程的空详情，队列未知时使用 null。
    '''
    return {"turns": {}, "notices": {}, "queue": None, "older": None, "loaded": False}


class Dashboard:
    """对面板提供同一份多主机快照和有界事件序列。"""

    def __init__(self, state_dir: Path, local_only=False, project_store=None, media=None):
        '''
        输入存储目录和探测范围，恢复离线快照并启动主机探测。
        '''
        self.cond = threading.Condition()
        self.stopped = threading.Event()
        self.stream = uuid4().hex
        self.cursor = 0
        self.events = deque(maxlen=512)
        self.rows = {}
        self.internal_threads = set()
        self.views = {}
        self.item_revision = {}
        self.status_revision = {}
        self.hosts = {}
        self.workers = {}
        # 同一账号只保留一份额度，由状态锁保护。
        self.quota = {"status": "loading"}
        self.quota_wire = None
        self.quota_job = None
        self.quota_epoch = 0
        self.quota_pushes = {}
        self.quota_due = 0
        self.quota_backoff = 0

        self.state_file = state_dir / "snapshot.json"
        self.local_only = local_only
        self.project_store = project_store or ProjectStore(CORE["GLOBAL_STATE"])
        self.media = media if media is not None else MediaStore()
        self.projects = []
        self.project_refresh = threading.Lock()
        self.restore()
        self.discover()
        self.refresh_projects()
        self.maintenance = threading.Thread(target=self.maintain, name="decodex-snapshot", daemon=True)
        self.maintenance.start()

    def view_item(self, host, raw, timing=None, previous=None):
        '''
        归并历史和实时 item。用户图片保留可读取路径或本地缓存引用。
        '''
        item = thread_item(raw, timing, previous)
        if item["type"] == "userMessage" and isinstance(raw.get("content"), list):
            images = self.media.attachments(raw["content"], host)
            if images:
                item["images"] = images
        return item

    def restore(self):
        '''
        读取服务自己的快照，重启后把实时状态标为未确认。
        '''
        try:
            saved = json.loads(self.state_file.read_text(encoding="utf-8"))
            for thread in saved["threads"]:
                key = thread["host"], thread["id"]
                if is_guardian_thread(thread, legacy=True):
                    self.internal_threads.add(key)
                else:
                    self.rows[key] = thread
            for entry in saved.get("details", []):
                key = entry["host"], entry["id"]
                if key not in self.internal_threads:
                    self.views[key] = entry["view"]
            for key, row in self.rows.items():
                inactive = (row.get("status") or {}).get("type") in INACTIVE
                view = self.views.get(key, {})
                notices = view.get("notices", {})
                if inactive:
                    row.update(waiting=False, guardian=False, turnId=None, startedAt=None)
                for label, card in list(notices.items()):
                    turn_id = card.get("turnId")
                    turn = view.get("turns", {}).get(turn_id, {})
                    if ((inactive and label.startswith(("guardian:", "request:")))
                            or answered_question(label, card) and (
                                inactive or turn.get("status") in TERMINAL
                                or (row.get("turnId") and turn_id != row["turnId"])
                                or answered_question(label, card, answered_items(turn.get("items", {}))))):
                        notices.pop(label)
                row.update(hasQuestion=any(c["kind"] == "question" for c in notices.values()),
                           hasAsync=any(c["kind"] == "async" for c in notices.values()))
            self.saved_hosts = {h["id"]: h for h in saved["hosts"]}
        except (OSError, ValueError, KeyError, TypeError):
            self.saved_hosts = {}

    def discover(self):
        '''
        定期读取本地配置，启动已知主机的独立探测线程。
        '''
        discovered = discover_hosts(self.local_only)
        with self.cond:
            removed = [self.workers.pop(host) for host in self.workers.keys() - discovered.keys()]
            for worker in removed:
                self.hosts.pop(worker.name, None)
                self.emit("hostRemoved", host=worker.name)
            self.internal_threads = {key for key in self.internal_threads if key[0] in discovered}
            # 丢弃旧版本缓存的 SSH 别名，以及用户刚从 Codex 移除的主机。
            for records in (self.rows, self.views, self.status_revision, self.item_revision):
                for key in list(records):
                    if key[0] not in discovered:
                        records.pop(key)
            for host, auto in discovered.items():
                if host not in self.workers:
                    self.workers[host] = Host(self, host)
                    prior = self.saved_hosts.get(host, {})
                    self.update_host(host, state="offline" if prior else "unknown",
                                     lastSeen=prior.get("lastSeen"), gap=bool(prior))
                if auto:
                    self.workers[host].start()
        for worker in removed:
            worker.close()
        if removed:
            self.refresh_quota()

    def refresh_projects(self):
        '''
        刷新原生项目目录，向打开的面板广播变化。
        '''
        with self.project_refresh:
            with self.cond:
                hosts = set(self.hosts)
            try:
                items = self.project_store.read(hosts)
            except PanelError:
                return
            with self.cond:
                if items != self.projects:
                    self.projects = items
                    self.emit("projects", projects=items)

    def change_project(self, body):
        '''
        仅处理项目设置，成功落盘后立即刷新列表。
        '''
        self.project_store.change(body, self.local_only)
        self.refresh_projects()
        with self.cond:
            return {"projects": self.projects}

    def maintain(self):
        '''
        合并频繁变化后保存快照，并在后台更新主机发现。
        '''
        saved_cursor = -1
        next_save = time.monotonic() + 4
        next_scan = time.monotonic() + 30
        while not self.stopped.wait(1):
            with self.cond:
                if self.quota_backoff and time.monotonic() >= self.quota_due:
                    self.refresh_quota()
            self.reconcile_guardian_approvals()
            now = time.monotonic()
            if now < next_save:
                continue
            next_save = now + 4
            if now >= next_scan:
                self.discover()
                next_scan = now + 30
            self.refresh_projects()
            with self.cond:
                current = self.cursor
            if current != saved_cursor:
                self.persist()
                saved_cursor = current

    def persist(self):
        '''
        原子保存列表和最近阅读的历史。保留有限数量的详情以便离线首屏。
        '''
        with self.cond:
            snapshot = self.snapshot(include_quota=False)
            keys = sorted(self.views, key=lambda k: self.rows.get(k, {}).get("updatedAt") or 0)[-16:]
            snapshot["details"] = [
                {"host": k[0], "id": k[1], "view": {
                    **self.views[k],
                    "turns": dict(list(self.views[k]["turns"].items())[-3:]),
                    "older": None, "loaded": False,
                }}
                for k in keys if k[0] in self.hosts
            ]
            payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        tmp = None
        try:
            self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.state_file.parent,
                                             prefix=".snapshot-", delete=False) as out:
                tmp = Path(out.name)
                out.write(payload)
            tmp.replace(self.state_file)
        except OSError:
            if tmp:
                tmp.unlink(missing_ok=True)

    def close(self):
        '''
        停止主机连接与快照循环，保存最后一份快照。
        '''
        self.stopped.set()
        with self.cond:
            self.cond.notify_all()
            workers = list(self.workers.values())
        for worker in workers:
            worker.close()
        self.maintenance.join(timeout=5)
        self.persist()

    def publish_quota(self, quota):
        '''
        调用方持有状态锁。替换内存快照并通过现有事件流通知面板。
        '''
        if quota != self.quota:
            self.quota = quota
            self.emit("quota", quota=quota)

    def quota_notice(self, method, params):
        '''
        处理无线程的账户通知。账号变更后丢弃旧缓存及在途 RPC 的结果。
        '''
        if method == "account/updated":
            self.quota_epoch += 1
            self.quota_pushes = {}
            self.quota_due = self.quota_backoff = 0
            self.publish_quota({"status": "loading"})
            self.refresh_quota()
            return
        bucket = quota_bucket(params.get("rateLimits"))
        if bucket:
            incoming = {bucket["limitId"]: bucket}
            if self.quota_job and self.quota_job == (self.quota_wire, self.quota_epoch):
                self.quota_pushes = merge_quota_buckets(self.quota_pushes, incoming)
            self.publish_quota({**self.quota, "status": "ok", "updatedAt": time.time(),
                               "buckets": merge_quota_buckets(self.quota.get("buckets", {}), incoming)})

    def quota_connection(self):
        '''
        调用方持有状态锁。优先选择本机，只在本机不可用时选择一个在线连接。
        '''
        local = self.workers.get("local")
        for worker in (local, *self.workers.values()):
            if not worker or self.hosts.get(worker.name, {}).get("state") != "online":
                continue
            wire = worker.rpc
            if wire and not wire.closed.is_set():
                return wire
        return None

    def refresh_quota(self, *, force=False):
        '''
        按 TTL、退避和在途状态合并请求。后台独立查询，调用方无需等待 RPC。
        '''
        with self.cond:
            if self.stopped.is_set():
                return
            wire = self.quota_connection()
            if wire is not self.quota_wire:
                self.quota_wire = wire
                self.quota_due = self.quota_backoff = 0
            if wire is None:
                self.publish_quota({**self.quota, "status": "offline", "refreshing": False})
                return
            if self.quota_job:
                return
            if time.monotonic() < self.quota_due and (not force or self.quota_backoff):
                return
            job = (wire, self.quota_epoch)
            self.quota_job = job
            self.quota_pushes = {}
            status = "loading" if self.quota["status"] == "offline" else self.quota["status"]
            self.publish_quota({**self.quota, "status": status, "refreshing": True})
            threading.Thread(target=self.pull_quota, args=(job,), name="decodex-quota", daemon=True).start()

    def pull_quota(self, job):
        '''
        查询当前连接的额度。只发布安全状态码，并保留 RPC 开始后收到的额度推送。
        '''
        wire, epoch = job
        try:
            result = read_quota(wire)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as error:
            status = "error"
            if isinstance(error, RpcError):
                if error.code == -32601:
                    status = "unsupported"
                elif error.code == 401 or re.search(r"\b401\b|not (?:logged in|authenticated)", str(error), re.I):
                    status = "signedOut"
            result = {"status": status}
        with self.cond:
            self.quota_job = None
            if self.stopped.is_set():
                return
            if wire is not self.quota_connection() or self.quota_epoch != epoch:
                # 首选连接或账号已变化，释放旧请求后重新选择当前连接。
                self.refresh_quota()
                return
            now = time.time()
            if result["status"] == "error":
                self.quota_backoff = min(120, max(15, self.quota_backoff * 2))
                self.quota_due = time.monotonic() + self.quota_backoff
                self.publish_quota({**self.quota, "status": "error", "refreshing": False})
            else:
                self.quota_backoff = 0
                self.quota_due = time.monotonic() + QUOTA_TTL
                if result["status"] == "ok":
                    result["buckets"] = merge_quota_buckets(result["buckets"], self.quota_pushes)
                    result["updatedAt"] = now
                self.publish_quota({**result, "pulledAt": now, "refreshing": False})

    def emit(self, kind, **payload):
        '''
        调用方持有状态锁，将快照变更写入可按游标回放的缓冲区。
        '''
        self.cursor += 1
        self.events.append({"seq": self.cursor, "kind": kind, **copy.deepcopy(payload)})
        self.cond.notify_all()
        return self.cursor

    def snapshot(self, *, include_quota=True):
        '''
        输出主机、线程列表和与快照对应的事件游标。
        '''
        with self.cond:
            snapshot = {"stream": self.stream, "cursor": self.cursor, "prefix": TITLE_PREFIX,
                    "hosts": list(self.hosts.values()),
                    "projects": self.projects,
                    "threads": [v for (host, _), v in self.rows.items() if host in self.hosts]}
            if include_quota:
                snapshot["quota"] = self.quota
            return snapshot

    def since(self, stream, after, timeout):
        '''
        返回连续增量或要求重读快照。等待期间释放状态锁。
        '''
        with self.cond:
            if stream == self.stream and after == self.cursor and not self.stopped.is_set():
                self.cond.wait_for(lambda: self.cursor != after or self.stopped.is_set(), timeout)
            first = self.events[0]["seq"] if self.events else self.cursor + 1
            reset = stream != self.stream or after < first - 1 or after > self.cursor
            events = [] if reset else [entry for entry in self.events if entry["seq"] > after][:128]
            return {"reset": reset, "events": events}

    def update_host(self, host, **changes):
        '''
        更新主机探测状态，通知客户端更新对应状态灯。
        '''
        with self.cond:
            if host not in self.workers:
                return
            row = {"id": host, **self.hosts.get(host, {}), **changes}
            if row != self.hosts.get(host):
                self.hosts[host] = row
                self.emit("host", host=row)

    def row(self, host, thread_id, **changes):
        '''
        更新一行线程摘要，只广播真实变化。
        '''
        with self.cond:
            if host not in self.workers:
                return
            key = host, thread_id
            if key in self.internal_threads:
                return
            row = {"host": host, "id": thread_id, **self.rows.get(key, {}), **changes}
            if is_guardian_thread(row):
                self.hide_internal_thread(key)
                return
            if row != self.rows.get(key):
                self.rows[key] = row
                self.emit("thread", thread=row)
            return row

    def hide_internal_thread(self, key):
        '''
        登记内部子线程并从快照移除，阻止后续事件重新加入列表。
        '''
        self.internal_threads.add(key)
        self.views.pop(key, None)
        self.status_revision.pop(key, None)
        if self.rows.pop(key, None) is not None:
            self.emit("remove", host=key[0], threadId=key[1])

    def metadata(self, host, thread, revision=None, archived=None):
        '''
        从列表、resume 或 read 归并元数据。较新的实时状态优先。
        '''
        thread_id = thread.get("id")
        if not thread_id:
            return
        keys = ("name", "preview", "cwd", "source", "createdAt", "updatedAt", "recencyAt",
                "canAcceptDirectInput", "model", "reasoningEffort")
        change = {k: thread[k] for k in keys if thread.get(k) is not None}
        with self.cond:
            if is_guardian_thread(thread):
                self.hide_internal_thread((host, thread_id))
                return
            live = self.status_revision.get((host, thread_id), 0)
            if thread.get("status") and (revision is None or live <= revision):
                change["status"] = thread["status"]
            if archived is not None:
                change["archived"] = archived
            self.update_status(host, thread_id, change)

    def update_status(self, host, thread_id, change):
        '''
        daemon 确认线程空闲时，清除会话列表和详情中已失效的待审批状态。
        '''
        if (change.get("status") or {}).get("type") in INACTIVE:
            self.clear_pending_notices(host, thread_id)
            change.update(turnId=None, startedAt=None)
        self.row(host, thread_id, **change)

    def detail(self, host, thread_id):
        '''
        输出详情快照与游标，使客户端可以接续正在到达的事件。
        '''
        with self.cond:
            key = host, thread_id
            return {"stream": self.stream, "cursor": self.cursor, "thread": self.rows[key],
                    "view": copy.deepcopy(self.views.get(key) or new_view())}

    def active_threads(self, host):
        '''
        输出正在执行的线程标识，供主机连接自动挂载增量订阅。
        '''
        with self.cond:
            return {i for (h, i), t in self.rows.items()
                    if h == host and (t.get("status") or {}).get("type") == "active"}

    def resuming_host(self, host):
        '''
        连接恢复后使旧档位和请求失效，等待 daemon 回读及重发。
        '''
        with self.cond:
            for (h, i), row in list(self.rows.items()):
                if h != host:
                    continue
                if row.get("tierConfirmed"):
                    self.row(h, i, tierConfirmed=False)
                for key in list(self.views.get((h, i), {}).get("notices", {})):
                    if key.startswith("request:"):
                        self.notice(h, i, key, None)

    def replace_history(self, host, thread_id, turns, cursor, revision, older):
        '''
        归并历史分页，保留 RPC 发出后新到的实时 item。
        '''
        with self.cond:
            if host not in self.workers or (host, thread_id) in self.internal_threads:
                return
            key = host, thread_id
            view = self.views.setdefault(key, new_view())
            merged = {}
            for value in turns:
                turn_id = value["id"]
                present = view["turns"].get(turn_id, {})
                previous = present.get("items", {})
                items = {}
                # 快照提供已回读项的顺序，保留还未出现在快照里的实时尾部。
                for raw in value.get("items") or []:
                    item_id = raw["id"]
                    prior = previous.get(item_id, {})
                    items[item_id] = prior
                    if self.item_revision.get((host, thread_id, turn_id, item_id), 0) <= revision:
                        items[item_id] = {**prior, **self.view_item(host, raw, previous=prior)}
                for item_id, item in previous.items():
                    items.setdefault(item_id, item)
                current = {k: v for k, v in value.items() if k != "items"}
                merged[turn_id] = {**present, **current, "items": items}
            remaining = {i: t for i, t in view["turns"].items() if i not in merged}
            view["turns"] = {**merged, **remaining} if older or not view["loaded"] else {**view["turns"], **merged}
            view["older"] = cursor if older or not view["loaded"] else view["older"]
            view["loaded"] = True
            if older:
                return
            active = next((t for t in reversed(turns) if t.get("status") == "inProgress"), None)
            active_id = active["id"] if active else None
            live = self.status_revision.get(key, 0)
            if live <= revision:
                latest = turns[-1] if turns else {}
                row = self.rows.get(key, {})
                stamp = latest.get("completedAt") or latest.get("startedAt") or 0
                if active or latest.get("status") in TERMINAL:
                    for label, card in list(view["notices"].items()):
                        if card.get("turnId") != active_id and answered_question(label, card):
                            self.notice(host, thread_id, label, None)
                if active:
                    self.reconcile_guardian_history(host, thread_id, active)
                if not active and latest.get("status") in TERMINAL:
                    self.clear_pending_notices(host, thread_id, latest["id"])
                    self.row(host, thread_id, lastTurnStatus=latest["status"])
                self.row(host, thread_id, turnId=active_id,
                         startedAt=(active or {}).get("startedAt"), activityAt=max(row.get("activityAt") or 0, stamp))
            if active and self.accepts_pending_notice(host, thread_id, active_id):
                answered = answered_items(merged[active_id]["items"])
                for label, card in list(view["notices"].items()):
                    if card.get("turnId") == active_id and answered_question(label, card, answered):
                        self.notice(host, thread_id, label, None)
                for raw in active.get("items") or []:
                    if raw.get("type") == "agentMessage":
                        self.async_notice(host, thread_id, active_id, raw, answered, history=True)

    def queue(self, host, thread_id, items, available=True):
        '''
        缓存 app-server 原生队列，保留服务器给出的顺序。
        '''
        with self.cond:
            if host not in self.workers:
                return
            queue = [{"id": q["id"], "text": text("\n".join(
                x.get("text", "") for x in q.get("input", []) if x.get("type") == "text"), 8000)}
                     for q in items] if available else None
            view = self.views.setdefault((host, thread_id), new_view())
            if queue != view["queue"] or not available:
                view["queue"] = queue
                self.row(host, thread_id, queueCount=len(queue) if queue is not None else None)
                self.emit("queue", host=host, threadId=thread_id, queue=queue)

    def notice(self, host, thread_id, key, card):
        '''
        更新只读提示卡和线程优先级，无审批应答路径。
        '''
        view = self.views.setdefault((host, thread_id), new_view())
        if card:
            view["notices"][key] = card
        else:
            view["notices"].pop(key, None)
        self.emit("notice", host=host, threadId=thread_id, key=key, notice=card)
        self.update_notice_flags(host, thread_id)

    def update_notice_flags(self, host, thread_id):
        '''
        根据当前提示重算列表状态，包括没有详情页的旧快照。
        '''
        notices = self.views.get((host, thread_id), {}).get("notices", {}).values()
        self.row(host, thread_id, waiting=any(c["kind"] in {"approval", "guardian"} or c["blocking"] for c in notices),
                 guardian=any(c["kind"] == "guardian" for c in notices),
                 hasQuestion=any(c["kind"] == "question" for c in notices),
                 hasAsync=any(c["kind"] == "async" for c in notices))

    def clear_pending_notices(self, host, thread_id, turn_id=None):
        '''
        清掉已结束回合的审批和提问，保留其他正在运行的回合。
        '''
        cards = self.views.get((host, thread_id), {}).get("notices", {})
        row = self.rows.get((host, thread_id), {})
        for key, card in list(cards.items()):
            target = card.get("turnId") or row.get("turnId")
            if (not turn_id or target in {None, turn_id}) and (
                    key.startswith(("request:", "guardian:")) or answered_question(key, card)):
                self.notice(host, thread_id, key, None)
        if row.get("waiting") or row.get("guardian"):
            self.update_notice_flags(host, thread_id)

    def cli_cache(self, thread_id, name):
        '''
        只读单个会话的 CLI 缓存。区分已确认不存在和暂时无法读取。
        '''
        if not thread_id or thread_id in {".", ".."} or Path(thread_id).name != thread_id:
            return False
        path = CORE["DECODEX_HOME"] / "threads" / thread_id / name
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            return value if value is not None else False
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return False

    def sync_cli_turn_tier(self, host, thread_id):
        '''
        读取 CLI 的单回合覆盖，只将与当前主机、线程和活动回合匹配的档位写入摘要。
        输入主机和线程 ID，无返回值。
        '''
        meta = self.cli_cache(thread_id, "meta.json")
        if not isinstance(meta, dict) or meta.get("host") != host or meta.get("threadId") != thread_id:
            return
        tier = meta.get("turnServiceTier")
        turn_id = meta.get("turnServiceTierTurnId")
        if tier not in ("priority", "default") or not turn_id:
            return
        with self.cond:
            row = self.rows.get((host, thread_id), {})
            if row.get("turnId") == turn_id:
                self.row(host, thread_id, onceTurn=turn_id, onceTier=tier)

    def guardian_receipts(self, host, thread_id):
        '''
        返回 CLI 已确认放行的回合和审查 ID。
        '''
        entries = self.cli_cache(thread_id, "guardian_approvals.json")
        if not isinstance(entries, list):
            return set()
        return {(entry.get("turnId"), entry["reviewId"]) for entry in entries if isinstance(entry, dict)
                and entry.get("host") == host and isinstance(entry.get("reviewId"), str)
                and (entry.get("turnId") is None or isinstance(entry["turnId"], str))}

    def guardian_pending(self, host, thread_id):
        '''
        返回 CLI 缓存是否确认不存在，以及可与当前提示精确比对的回合、审查键。
        '''
        pending = self.cli_cache(thread_id, "pending_guardian.json")
        if isinstance(pending, dict) and pending.get("host") == host and pending.get("method") in {
            "item/autoApprovalReview/completed", "autoApprovalReview/strictReviewRequired",
        }:
            params = pending.get("params")
            if isinstance(params, dict):
                return False, (params.get("turnId"), str(params.get("reviewId") or params.get("turnId")))
        return pending is None, None

    def guardian_cards(self, host, thread_id, turn_id):
        '''
        只选择同回合的 Guardian 卡，保留独立的人工审批和提问。
        '''
        cards = self.views.get((host, thread_id), {}).get("notices", {})
        return [(key, card) for key, card in cards.items() if key.startswith("guardian:")
                and card.get("turnId") == turn_id]

    def dismiss_guardian(self, host, thread_id, key, card):
        '''
        消退单条 Guardian 卡，记住已处理的 reviewId，并移除属于旧卡的等待标记。
        '''
        view = self.views[(host, thread_id)]
        review_id = key[9:]
        if review_id in {"None", card.get("turnId")}:
            review_id = card.get("reviewId")
        if review_id:
            resolved = view.setdefault("guardianResolved", [])
            marker = [card.get("turnId"), review_id]
            if marker not in resolved:
                resolved.append(marker)
                del resolved[:-32]
        self.notice(host, thread_id, key, None)
        row = self.rows.get((host, thread_id), {})
        status = row.get("status") or {}
        flags = status.get("activeFlags") or []
        if (not row.get("guardian") and "waitingOnApproval" in flags
                and not any(n["kind"] == "approval" for n in view["notices"].values())):
            self.row(host, thread_id, status={**status, "activeFlags": [f for f in flags if f != "waitingOnApproval"]})
            self.status_revision[(host, thread_id)] = self.cursor

    def reconcile_guardian_history(self, host, thread_id, turn):
        '''
        重连补历史时只使用被拦项之后的实际执行或用户消息，避免误用回合旧消息。
        '''
        items = turn.get("items") or []
        indices = {item["id"]: pos for pos, item in enumerate(items)}
        for key, card in self.guardian_cards(host, thread_id, turn["id"]):
            pos = indices.get(card.get("targetItemId"))
            if pos is not None and any(
                item.get("type") == "userMessage" or item.get("type") in EXECUTION_ITEMS
                and item.get("status") in {"inProgress", "completed"} for item in items[pos + 1:]
            ):
                self.dismiss_guardian(host, thread_id, key, card)

    def reconcile_guardian_approvals(self):
        '''
        消费 CLI 的成功回执。仅当曾观察到同一条缓存且该回合仍在运行时，使用缓存删除作为恢复信号。
        '''
        with self.cond:
            candidates = [(h, t) for (h, t), row in self.rows.items() if row.get("guardian")]
        for host, thread_id in candidates:
            with self.cond:
                cards = self.views.get((host, thread_id), {}).get("notices", {})
                receipts = self.guardian_receipts(host, thread_id)
                missing, pending = self.guardian_pending(host, thread_id)
                row = self.rows.get((host, thread_id), {})
                active = (row.get("status") or {}).get("type") == "active" and self.hosts.get(host, {}).get("state") == "online"
                for key, card in list(cards.items()):
                    if not key.startswith("guardian:"):
                        continue
                    turn_id, review_id = card.get("turnId"), key[9:]
                    if (turn_id, review_id) in receipts or (
                        missing and card.get("cliPending") and active and turn_id and turn_id == row.get("turnId")
                    ):
                        self.dismiss_guardian(host, thread_id, key, card)
                    elif not card.get("cliPending") and pending == (turn_id, review_id):
                        self.notice(host, thread_id, key, {**card, "cliPending": True})

    def record_guardian(self, host, thread_id, p, strict):
        '''
        记录被拦审查，或用同回合的获批通知消退对应的旧卡。
        '''
        row = self.rows.get((host, thread_id), {})
        turn_id = p.get("turnId") or row.get("turnId")
        review_id = p.get("reviewId")
        key = "guardian:" + str(review_id or turn_id)
        target = p.get("targetItemId") or p.get("itemId")
        review = p.get("review") or {}
        status = str(review.get("status") or "").lower()
        action = p.get("action") or {}
        command = action.get("command") or action.get("cmd") or action.get("argv")
        command = text(" ".join(map(str, command)) if isinstance(command, list) else command, 2400)
        if strict or status in GUARDIAN_REJECTIONS:
            if not self.accepts_pending_notice(host, thread_id, turn_id):
                return
            view = self.views.setdefault((host, thread_id), new_view())
            if review_id and ([turn_id, review_id] in view.get("guardianResolved", [])
                              or (turn_id, review_id) in self.guardian_receipts(host, thread_id)):
                return
            prior = view["notices"].get(key, {})
            if not review_id and target and prior.get("targetItemId") not in {None, target}:
                prior = {}
            _, pending = self.guardian_pending(host, thread_id)
            self.notice(host, thread_id, key, {
                **prior, "kind": "guardian", "title": "Guardian 拦截", "blocking": True, "turnId": turn_id,
                "reviewId": review_id, "targetItemId": target or prior.get("targetItemId"),
                "cliPending": prior.get("cliPending", False) or pending == (turn_id, key[9:]),
                "risk": review.get("riskLevel"), "text": text(review.get("rationale"), 2400), "command": command,
            })
        elif status == "approved" and turn_id:
            cards = self.guardian_cards(host, thread_id, turn_id)
            matches = [(k, card) for k, card in cards if k == key or
                       target and target == card.get("targetItemId") or command and command == card.get("command")]
            # 旧协议可能不带目标项。只在同回合仅有一张候选卡时按审批推进归并。
            if not matches and len(cards) == 1 and (not target or not cards[0][1].get("targetItemId")):
                matches = cards
            for k, card in matches:
                self.dismiss_guardian(host, thread_id, k, card)

    def accepts_pending_notice(self, host, thread_id, turn_id):
        '''
        只接受尚未确认结束的回合，防止迟到通知重置红点。
        '''
        key = host, thread_id
        row = self.rows.get(key, {})
        turn = self.views.get(key, {}).get("turns", {}).get(turn_id, {})
        return ((row.get("status") or {}).get("type") not in INACTIVE
                and (not turn_id or not row.get("turnId") or row["turnId"] == turn_id)
                and turn.get("status") not in TERMINAL)

    def receive(self, host, message):
        '''
        消费 daemon 的通知或服务端请求，并发出面板最小增量。
        '''
        method = message["method"]
        p = message.get("params") or {}
        if method in {"account/rateLimits/updated", "account/updated"}:
            with self.cond:
                worker = self.workers.get(host)
                if worker and "id" not in message and isinstance(p, dict) and not self.stopped.is_set():
                    self.quota_notice(method, p)
            return
        thread_id = p.get("threadId") or (p.get("thread") or {}).get("id")
        if not thread_id:
            return
        event_key = host, thread_id
        data = {"host": host, "threadId": thread_id}
        with self.cond:
            if host not in self.workers or event_key in self.internal_threads:
                return
            if method in {"thread/started", "thread/restored"}:
                self.metadata(host, p["thread"], archived=False)
            elif method in {"thread/archived", "thread/unarchived"}:
                self.row(host, thread_id, archived=method == "thread/archived")
            elif method == "thread/deleted":
                self.rows.pop(event_key, None)
                self.views.pop(event_key, None)
                self.status_revision.pop(event_key, None)
                self.emit("remove", **data)
            elif method == "thread/name/updated":
                self.row(host, thread_id, name=p.get("threadName") or p.get("name"))
            elif method == "thread/status/changed":
                self.status_revision[event_key] = self.cursor + 1
                changes = {"status": p["status"]}
                if p["status"].get("type") != "active":
                    changes.update(turnId=None, startedAt=None)
                self.update_status(host, thread_id, changes)
            elif method == "thread/settings/updated":
                settings = p.get("threadSettings") or {}
                changes = {name: settings[key] for key, name in (("model", "model"), ("effort", "reasoningEffort"))
                           if key in settings}
                if "serviceTier" in settings:
                    changes.update(tier=CORE["normalize_service_tier"](settings["serviceTier"]), tierConfirmed=True)
                if changes:
                    self.row(host, thread_id, **changes)
            elif method in APPROVALS | QUESTIONS and "id" in message:
                if not self.accepts_pending_notice(host, thread_id, p.get("turnId")):
                    return
                approval = method in APPROVALS
                self.notice(host, thread_id, "request:" + str(message["id"]), {
                    "kind": "approval" if approval else "question",
                    "turnId": p.get("turnId") or self.rows.get(event_key, {}).get("turnId"),
                    "itemId": p.get("itemId"),
                    "blocking": approval or p.get("isBlocking", True),
                    "text": question_summary(p.get("questions")) or text(p.get("message") or p.get("reason"), 2400),
                    "command": text(p.get("command") or p.get("grantRoot"), 2400),
                    "title": {"item/commandExecution/requestApproval": "命令审批",
                              "item/fileChange/requestApproval": "文件审批",
                              "item/permissions/requestApproval": "权限审批"}.get(method, "Codex 提问"),
                })
            elif method == "serverRequest/resolved":
                self.notice(host, thread_id, "request:" + str(p["requestId"]), None)
            elif method in {"item/autoApprovalReview/completed", "autoApprovalReview/strictReviewRequired"}:
                self.record_guardian(host, thread_id, p, method.endswith("strictReviewRequired"))
            elif method in {"turn/started", "turn/completed"}:
                self.record_turn(host, thread_id, p["turn"], method)
            elif method in DELTAS or method in {"item/started", "item/completed", "item/fileChange/patchUpdated", "turn/diff/updated"}:
                self.record_item(host, thread_id, p, method)

    def record_turn(self, host, thread_id, incoming, method):
        '''
        应用回合边界。下一回合开始时，清理上一回合的已失效提示。
        '''
        view = self.views.setdefault((host, thread_id), new_view())
        turn_id = incoming["id"]
        old = view["turns"].get(turn_id, {})
        turn = {**old, **{k: v for k, v in incoming.items() if k != "items"}}
        turn.setdefault("items", {})
        for raw in incoming.get("items") or []:
            item_id = raw["id"]
            prior = turn["items"].get(item_id, {})
            turn["items"][item_id] = {**prior, **self.view_item(host, raw, previous=prior)}
        view["turns"][turn_id] = turn
        running = method == "turn/started"
        if running:
            replay = incoming.get("startedAt") is not None and incoming["startedAt"] == old.get("startedAt")
            for key, card in list(view["notices"].items()):
                if key.startswith("guardian:"):
                    if not replay or card.get("turnId") != turn_id:
                        self.dismiss_guardian(host, thread_id, key, card)
                elif card.get("turnId") != turn_id:
                    self.notice(host, thread_id, key, None)
            self.update_notice_flags(host, thread_id)
        else:
            self.clear_pending_notices(host, thread_id, turn_id)
        row = self.rows.get((host, thread_id), {})
        if running or row.get("turnId") in {turn_id, None}:
            self.status_revision[(host, thread_id)] = self.cursor + 1
            status = {"type": "active" if running else "idle"}
            if running and row.get("turnId") == turn_id and (row.get("status") or {}).get("type") == "active":
                status = row["status"]
            occurred = turn.get("startedAt" if running else "completedAt") or time.time()
            self.row(host, thread_id, turnId=turn_id if running else None, status=status,
                     startedAt=turn.get("startedAt") if running else None, lastTurnStatus=turn.get("status"),
                     activityAt=max(row.get("activityAt") or 0, occurred))
            if running:
                self.row(host, thread_id, changes=None)
        self.emit("turn", host=host, threadId=thread_id, turn=turn)

    def record_item(self, host, thread_id, p, method):
        '''
        将文字、工具和补丁增量合并到同一项，再广播可重放的变化。
        '''
        turn_id = p.get("turnId")
        if not turn_id:
            return
        view = self.views.setdefault((host, thread_id), new_view())
        turn = view["turns"].setdefault(turn_id, {"id": turn_id, "items": {}, "status": "inProgress"})
        data = {"host": host, "threadId": thread_id, "turnId": turn_id}
        if method == "turn/diff/updated":
            turn["diff"] = text(p.get("diff"), 320_000)
            self.row(host, thread_id, changes=change_counts([turn["diff"]]))
            self.emit("diff", **data, diff=turn["diff"])
            return
        raw = p.get("item") or {}
        item_id = raw.get("id") or p.get("itemId")
        if not item_id:
            return
        items = turn["items"]
        fresh_item = item_id not in items and method in {"item/started", "item/completed"}
        new_input = fresh_item and raw.get("type") == "userMessage"
        executable = (method == "item/started" and raw.get("type") in EXECUTION_ITEMS
                      and raw.get("status") not in TERMINAL | {"declined", "denied"})
        if (new_input or fresh_item and executable) and self.accepts_pending_notice(host, thread_id, turn_id):
            if new_input:
                for key, card in list(view["notices"].items()):
                    if card.get("turnId") == turn_id and answered_question(key, card):
                        self.notice(host, thread_id, key, None)
            for key, card in self.guardian_cards(host, thread_id, turn_id):
                if not executable or item_id != card.get("targetItemId"):
                    self.dismiss_guardian(host, thread_id, key, card)
        if method in DELTAS:
            kind, field, index_key = DELTAS[method]
            item = items.setdefault(item_id, {"id": item_id, "type": kind})
            index = min(500, max(0, p.get(index_key, 0))) if index_key else None
            if index is None:
                old = item.get(field, "")
            else:
                parts = item.setdefault(field, [])
                parts.extend([""] * max(0, index + 1 - len(parts)))
                old = parts[index]
            current = text(old + (p.get("delta") or ""))
            if current == old:
                return
            if index is None:
                item[field] = current
            else:
                parts[index] = current
            seq = self.emit("delta", **data, itemId=item_id, type=kind, field=field, index=index,
                            suffix=current[len(old):])
        else:
            item = dict(items.get(item_id, {}))
            if method == "item/fileChange/patchUpdated":
                item.update(id=item_id, type="fileChange", changes=patches(p.get("changes")))
            else:
                item.update(self.view_item(host, raw, p, previous=item))
            items[item_id] = item
            seq = self.emit("item", **data, item=item)
            if item["type"] == "fileChange" and item.get("changes") and not turn.get("diff"):
                by_path = {file["path"]: file["diff"] for entry in items.values() for file in entry.get("changes", [])}
                self.row(host, thread_id, changes=change_counts(by_path.values()))
            if method == "item/completed" and item["type"] == "agentMessage":
                self.row(host, thread_id, last=text(item.get("text"), 220))
                if self.accepts_pending_notice(host, thread_id, turn_id):
                    self.async_notice(host, thread_id, turn_id, {**item, **raw}, answered_items(items))
        self.item_revision[(host, thread_id, turn_id, item_id)] = seq

    def async_notice(self, host, thread_id, turn_id, raw, answered, *, history=False):
        '''
        输入一条已收到的 agentMessage，展示未回答提问或普通异步消息。
        '''
        question = is_text_question(raw)
        if not question and raw.get("delivery") != "async":
            return
        key = "async:" + raw["id"]
        previous = self.views[(host, thread_id)]["notices"].get(key)
        kind = "question" if question else "async"
        if question and raw["id"] in answered:
            if previous:
                self.notice(host, thread_id, key, None)
        elif not (history and previous and (previous["kind"] == kind or not question)):
            card = {"kind": kind, "blocking": False, "turnId": turn_id,
                    "title": "Codex 提问" if question else "Codex 异步消息",
                    "text": question_summary(raw.get("questions")) or text(raw.get("text"), 2400)}
            if card != previous:
                self.notice(host, thread_id, key, card)


class Host:
    """连接一台主机。离线和慢连接只影响这台主机。"""

    def __init__(self, dashboard, name):
        '''
        保存主机配置，首次按需启动连接。
        '''
        self.dashboard = dashboard
        self.name = name
        self.rpc = None
        self.worker = None
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.resume_lock = threading.Lock()
        self.models_lock = threading.Lock()
        self.controls = threading.Lock()
        self.subscribed = set()
        self.dirty_queue = set()
        self.models = {}
        self.catalog_wire = None

    def start(self):
        '''
        只启动一个主机工作线程。
        '''
        with self.lock:
            if self.worker is None:
                self.worker = threading.Thread(target=self.run, name="decodex-host", daemon=True)
                self.worker.start()

    def reconnect(self):
        '''
        关闭本次连接并唤醒退避等待，保留最后一次成功的快照。
        '''
        self.close()
        self.start()

    def close(self):
        '''
        关闭当前 SSH 或本机连接，并唤醒退避中的工作线程。
        '''
        if wire := self.rpc:
            wire.close()
        self.wake.set()

    def stopped(self):
        '''
        面板关闭或此主机已从 Codex 配置移除后退出探测。
        '''
        return self.dashboard.stopped.is_set() or self.dashboard.workers.get(self.name) is not self

    def receive(self, message):
        '''
        路由事件，待获取的队列与线程订阅交给工作线程。
        '''
        method = message["method"]
        p = message.get("params") or {}
        self.dashboard.receive(self.name, message)
        if method == "thread/queue/changed":
            with self.lock:
                self.dirty_queue.add(p["threadId"])
            self.wake.set()
        elif method in {"thread/status/changed", "thread/started", "turn/completed"}:
            self.wake.set()

    def run(self):
        '''
        连接并巡检一台主机。失败后独立退避，重连从 daemon 回补。
        '''
        board = self.dashboard
        delay = 1
        while not self.stopped():
            wire = None
            board.update_host(self.name, state="connecting")
            try:
                wire = Rpc(self.name, self.receive, self.wake.set)
                with board.cond:
                    self.rpc = wire
                if self.stopped():
                    return
                with self.resume_lock:
                    self.subscribed.clear()
                board.resuming_host(self.name)
                board.update_host(self.name, state="online", version=wire.info.get("userAgent", ""),
                                  lastSeen=time.time(), gap=bool(board.hosts.get(self.name, {}).get("gap")))
                board.refresh_quota()
                self.refresh(wire)
                delay = 1
                refreshed = time.monotonic()
                while not self.stopped() and not wire.closed.is_set():
                    if time.monotonic() - refreshed >= 30:
                        self.refresh(wire)
                        refreshed = time.monotonic()
                    self.sync_active(wire)
                    now = time.time()
                    changes = {"gap": False, "lastSeen": now}
                    if board.hosts.get(self.name, {}).get("gap"):
                        changes["recoveredAt"] = now
                    board.update_host(self.name, **changes)
                    self.wake.wait(4)
                    self.wake.clear()
            except (OSError, RuntimeError, TimeoutError):
                pass
            finally:
                with board.cond:
                    self.rpc = None
                if wire:
                    wire.close()
                if not self.stopped():
                    board.update_host(self.name, state="offline",
                                      gap=bool(wire) or board.hosts.get(self.name, {}).get("gap", False))
                    board.refresh_quota()
            if self.stopped():
                return
            self.wake.wait(delay)
            self.wake.clear()
            delay = min(delay * 2, 40)

    def refresh(self, wire):
        '''
        分页同步与该 daemon 对应的所有线程。每页可独立显示。
        '''
        board = self.dashboard
        seen = set()
        scan_revision = board.cursor
        for archived in (False, True):
            cursor = None
            while not self.stopped():
                revision = board.cursor
                result = wire.call("thread/list", {"limit": 100, "cursor": cursor, "archived": archived,
                                                    "sortKey": "updated_at", "sourceKinds": SOURCES})
                for thread in result.get("data", []):
                    seen.add(thread["id"])
                    board.metadata(self.name, thread, revision, archived)
                next_cursor = result.get("nextCursor")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        if self.stopped():
            return
        try:
            loaded = wire.call("thread/loaded/list").get("data", [])
            for thread_id in set(loaded) - seen:
                result = wire.call("thread/read", {"threadId": thread_id})
                board.metadata(self.name, result.get("thread") or {})
                seen.add(thread_id)
        except RpcError:
            pass
        with board.cond:
            for key in list(board.rows):
                if key[0] == self.name and key[1] not in seen and board.status_revision.get(key, 0) <= scan_revision:
                    board.rows.pop(key)
                    board.views.pop(key, None)
                    board.emit("remove", host=self.name, threadId=key[1])

    def sync_active(self, wire):
        '''
        监控活动线程，对首次订阅和重连线程恢复近期历史及队列。
        '''
        board = self.dashboard
        active = board.active_threads(self.name)
        for thread_id in active - self.subscribed:
            try:
                self.resume(wire, thread_id)
                self.history(wire, thread_id)
                self.read_queue(wire, thread_id)
                with board.cond:
                    board.emit("refresh", host=self.name, threadId=thread_id)
            except RpcError:
                continue
        # CLI 在 turn/start 返回后才写覆盖值，每次轮询补读活动回合。
        for thread_id in active:
            board.sync_cli_turn_tier(self.name, thread_id)
        with self.lock:
            queue_ids, self.dirty_queue = self.dirty_queue, set()
        for thread_id in queue_ids:
            if (self.name, thread_id) in board.rows:
                self.read_queue(wire, thread_id)

    def resume(self, wire, thread_id, *, force=False):
        '''
        订阅已运行线程并读取模型、思考档和服务档位。
        '''
        with self.resume_lock:
            if thread_id in self.subscribed and not force:
                return
            p = wire.call("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            self.subscribed.add(thread_id)
            model = p.get("model")
            allowed = self.model_info(wire, model)
            supports_fast = any(t.get("id") == "priority" for t in allowed.get("serviceTiers", []))
            supports_fast = supports_fast or bool(set(allowed.get("additionalSpeedTiers", [])) & {"fast", "priority"})
            tier = CORE["normalize_service_tier"](p.get("serviceTier"))
            self.dashboard.metadata(self.name, p.get("thread") or {})
            self.dashboard.row(self.name, thread_id, model=model, reasoningEffort=p.get("reasoningEffort"),
                               tier=tier, tierConfirmed=True, fastAvailable=supports_fast or tier == "priority")
            return p

    def model_info(self, wire, name):
        '''
        按连接获取一次可用模型及档位，避免冷启动时错误判定 Fast。
        '''
        with self.models_lock:
            if self.catalog_wire is not wire:
                try:
                    response = wire.call("model/list", {"limit": 100})
                    self.models = {m["model"]: m for m in response.get("data") or []}
                    self.catalog_wire = wire
                except RpcError:
                    return {}
            return self.models.get(name, {})

    def history(self, wire, thread_id, cursor=None):
        '''
        拉取一页历史。兼容较早 daemon 的 history RPC。
        '''
        board = self.dashboard
        revision = board.cursor
        try:
            result = wire.call("thread/turns/list", {"threadId": thread_id, "cursor": cursor, "limit": MAX_HISTORY_PAGE,
                                                     "itemsView": "full", "sortDirection": "desc"})
            turns = list(reversed(result.get("data", [])))
            next_cursor = result.get("nextCursor")
        except RpcError as error:
            if error.code != -32601 or cursor:
                raise
            result = wire.call("thread/read", {"threadId": thread_id, "includeTurns": True})
            turns = (result.get("thread") or {}).get("turns", [])
            next_cursor = None
        board.replace_history(self.name, thread_id, turns, next_cursor, revision, bool(cursor))

    def read_queue(self, wire, thread_id):
        '''
        查询该线程的原生待执行消息，按服务端游标完整读取。
        '''
        try:
            cursor, items = None, []
            while True:
                response = wire.call("thread/queue/list", {"threadId": thread_id, "cursor": cursor})
                items.extend(response.get("data") or [])
                next_cursor = response.get("nextCursor")
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            self.dashboard.queue(self.name, thread_id, items)
        except RpcError:
            self.dashboard.queue(self.name, thread_id, [], available=False)

    def load_detail(self, thread_id, older=False):
        '''
        在线时按需回补历史。离线时由调用方直接使用已有快照。
        '''
        wire = self.rpc
        if not wire or wire.closed.is_set():
            return
        view = self.dashboard.detail(self.name, thread_id)["view"]
        if older and not view.get("older"):
            return
        self.history(wire, thread_id, view.get("older") if older else None)
        if not older:
            self.read_queue(wire, thread_id)
            row = self.dashboard.rows.get((self.name, thread_id), {})
            if (row.get("status") or {}).get("type") in {"active", "idle"} and not row.get("archived"):
                self.resume(wire, thread_id)

    def control(self, thread_id, body):
        '''
        只处理发送、插队、排队、停止和档位，绝不转发任意 RPC。
        '''
        action = body.get("action")
        if action not in {"send", "steer", "queue", "interrupt", "fast"}:
            raise PanelError("未知的面板操作")
        prompt = body.get("text") or ""
        if action in {"send", "steer", "queue"} and (not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 65_536):
            raise PanelError("请输入有效的消息")
        with self.controls:
            wire = self.rpc
            if not wire or wire.closed.is_set():
                raise PanelError("主机离线，操作未发送")
            row = self.dashboard.rows.get((self.name, thread_id), {})
            if row.get("archived") or row.get("canAcceptDirectInput") is False:
                raise PanelError("此线程可浏览历史")
            self.resume(wire, thread_id)
            row = self.dashboard.rows.get((self.name, thread_id), {})
            params = {"threadId": thread_id}
            if action in {"send", "steer"} and (row.get("waiting") or self.is_blocking(row)):
                raise PanelError("请在主对话中与 Gemini 确认处理")
            if action == "fast":
                if type(body.get("enabled")) is not bool:
                    raise PanelError("请选择线程默认档位")
                if body["enabled"] and not row.get("fastAvailable"):
                    raise PanelError("当前模型未确认支持 Fast")
                tier = "priority" if body["enabled"] else "default"
                wire.call("thread/settings/update", {**params, "serviceTier": tier})
                actual = self.resume(wire, thread_id, force=True).get("serviceTier")
                if actual != tier:
                    raise PanelError("daemon 未确认新档位")
                return {"tier": actual}
            turn_id = row.get("turnId")
            if action in {"steer", "interrupt"}:
                if not turn_id or turn_id != body.get("turnId"):
                    raise PanelError("活动回合已变化，请核对后再操作")
                if action == "interrupt":
                    return wire.call("turn/interrupt", {**params, "turnId": turn_id})
                return wire.call("turn/steer", {**params, "expectedTurnId": turn_id,
                                                "input": [{"type": "text", "text": prompt}]})
            params.update(input=[{"type": "text", "text": prompt}], clientUserMessageId=str(uuid4()))
            if action == "queue":
                result = wire.call("thread/queue/add", params)
                self.read_queue(wire, thread_id)
                return {"queuedId": (result.get("queuedSubmission") or {}).get("id")}
            if turn_id or (row.get("status") or {}).get("type") == "active":
                raise PanelError("线程正运行，请选择插队或排队")
            tier = body.get("once")
            if tier in {"priority", "default"}:
                if tier == "priority" and not row.get("fastAvailable"):
                    raise PanelError("当前模型未确认支持 Fast")
                params["serviceTierForTurn"] = tier
            result = wire.call("turn/start", params)
            turn = result.get("turn") or {}
            if turn.get("id") and tier in {"priority", "default"}:
                self.dashboard.row(self.name, thread_id, onceTurn=turn["id"], onceTier=tier)
            return {"turnId": turn.get("id")}

    def is_blocking(self, row):
        '''
        检查旧事件或限流下只能从状态字段得知的阻塞请求。
        '''
        flags = (row.get("status") or {}).get("activeFlags") or []
        return bool({"waitingOnApproval", "waitingOnUserInput"} & set(flags))
