"""测试面板事件归并、只读边界、主机发现及界面状态。"""

import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from io import BytesIO
from pathlib import Path
from threading import BoundedSemaphore, Event
from types import SimpleNamespace
from unittest.mock import Mock, patch


PANEL = Path(__file__).resolve().parents[1] / "plugins" / "decodex-panel" / "sidecars" / "decodex_panel"
sys.path.insert(0, str(PANEL))
from bridge import CORE, PanelError, RpcError, discover_hosts, read_quota
from dashboard import Dashboard, is_guardian_thread
from main import Handler, SSE_MAX_SECONDS, SSE_SLOTS
from media import MediaError, MediaStore, referenced_paths
from projects import ProjectStore


class SidecarTests(unittest.TestCase):
    def setUp(self):
        '''
        使用隔离的状态目录。测试只注入协议消息。
        '''
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        cache = patch.dict(CORE, {"DECODEX_HOME": root / "decodex"})
        cache.start()
        self.addCleanup(cache.stop)
        with patch("dashboard.discover_hosts", return_value={"local": False}):
            self.board = Dashboard(root, local_only=True, project_store=ProjectStore(root / ".codex-global-state.json"),
                                   media=MediaStore(root / "media"))
        self.addCleanup(self.board.close)

    def event(self, method, params, request_id=None):
        '''
        向指定线程注入通知，必要时附上服务端请求 ID。
        '''
        message = {"method": method, "params": {"threadId": "thread", "turnId": "turn", **params}}
        if request_id is not None:
            message["id"] = request_id
        self.board.receive("local", message)

    def quota_worker(self, call, host="local"):
        '''
        装入只消费测试响应的现有连接，并标记为在线。
        '''
        worker = self.board.workers[host]
        worker.rpc = SimpleNamespace(closed=Event(), close=Mock(), call=Mock(side_effect=call))
        self.board.update_host(host, state="online")
        return worker

    def wait_quota(self, status):
        '''
        等待后台额度任务发布指定结果。
        '''
        with self.board.cond:
            ready = self.board.cond.wait_for(
                lambda: self.board.quota["status"] == status and not self.board.quota.get("refreshing") and not self.board.quota_job, 2
            )
        self.assertTrue(ready, self.board.quota)

    def test_quota_allowlist_multiple_windows_and_buckets(self):
        '''
        保留有效额度维度。账户身份、服务端附加字段和重置券明细均不能进入面板。
        '''
        private = "private@example.invalid"
        first = {"usedPercent": 8, "windowDurationMins": 300, "resetsAt": 1_796_888_291, "token": private}
        week = {"usedPercent": 16, "windowDurationMins": 10080}
        wire = SimpleNamespace(call=Mock(side_effect=[
            {"account": {"type": "chatgpt", "planType": "prolite", "email": private, "accountId": private}},
            {"rateLimits": {"primary": first, "secondary": week, "cookie": private},
             "rateLimitsByLimitId": {"codex_other": {"limitName": private, "primary": week,
                                                  "credits": {"hasCredits": True, "unlimited": False,
                                                              "balance": "3.5", "token": private}},
                                     private: {"primary": week}},
             "rateLimitResetCredits": {"availableCount": 2, "credits": [{"id": private}]}},
        ]))
        result = read_quota(wire)
        self.assertEqual(result["buckets"]["codex"]["primary"],
                         {"usedPercent": 8, "remainingPercent": 92, "windowDurationMins": 300, "resetsAt": 1_796_888_291})
        self.assertEqual(result["buckets"]["codex"]["secondary"]["remainingPercent"], 84)
        self.assertEqual(set(result["buckets"]), {"codex", "codex_other"})
        self.assertEqual(result["planType"], "prolite")
        self.assertEqual(result["rateLimitResetCredits"], {"availableCount": 2})
        self.assertIsNone(result["buckets"]["codex_other"]["limitName"])
        self.assertEqual(result["buckets"]["codex_other"]["credits"],
                         {"hasCredits": True, "unlimited": False, "balance": "3.5"})
        for forbidden in (private, "token", "accountId", "email", "cookie"):
            self.assertNotIn(forbidden, json.dumps(result))
        self.assertEqual(wire.call.call_args_list[0].args, ("account/read", {"refreshToken": False}))
        self.assertTrue(wire.call.call_args.kwargs["omit_params"])

    def test_quota_ttl_concurrent_requests_and_push_during_fetch(self):
        '''
        共享同一后台查询。迟到的全量响应不能覆盖查询期间的新推送。
        '''
        started, release = Event(), Event()
        self.addCleanup(release.set)

        def call(method, *args, **kwargs):
            '''
            返回模拟账户及延迟额度响应，供测试插入并发请求和实时通知。
            '''
            if method == "account/read":
                return {"account": {"type": "chatgpt"}}
            started.set()
            release.wait(2)
            return {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 8, "windowDurationMins": 300},
                                   "secondary": {"usedPercent": 16, "windowDurationMins": 10080}}}

        worker = self.quota_worker(call)
        self.board.refresh_quota()
        self.assertTrue(started.wait(1))
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: self.board.refresh_quota(force=True), range(12)))
        self.board.receive("local", {"method": "account/rateLimits/updated", "params": {
            "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 25}}}})
        self.board.receive("local", {"method": "account/rateLimits/updated", "params": {
            "rateLimits": {"limitId": "codex_other", "primary": {"usedPercent": 43}}}})
        release.set()
        self.wait_quota("ok")
        self.assertEqual(worker.rpc.call.call_count, 2)
        buckets = self.board.snapshot()["quota"]["buckets"]
        self.assertEqual(buckets["codex"]["primary"]["remainingPercent"], 75)
        self.assertEqual(buckets["codex"]["primary"]["windowDurationMins"], 300)
        self.assertEqual(buckets["codex"]["secondary"]["remainingPercent"], 84)
        self.assertEqual(buckets["codex_other"]["primary"]["remainingPercent"], 57)
        self.assertTrue(any(e["kind"] == "quota" for e in self.board.since(self.board.stream, 0, 0)["events"]))
        self.assertNotIn("quota", self.board.snapshot(include_quota=False))
        self.board.refresh_quota()
        self.assertEqual(worker.rpc.call.call_count, 2)
        with self.board.cond:
            self.board.quota_due = 0
            self.board.refresh_quota()
        self.wait_quota("ok")
        self.assertEqual(worker.rpc.call.call_count, 4)

    def test_quota_account_change_invalidates_inflight_snapshot(self):
        '''
        账号通知清掉旧额度，旧查询结束后自动读取新账号。
        '''
        started, release = Event(), Event()
        self.addCleanup(release.set)
        results = iter([{"account": {"type": "chatgpt"}}, {"account": None, "requiresOpenaiAuth": True}])

        def call(method, *args, **kwargs):
            '''
            延迟旧账号的额度查询，下一次登录检查返回已退出。
            '''
            if method == "account/read":
                return next(results)
            started.set()
            release.wait(2)
            return {"rateLimits": {"primary": {"usedPercent": 12}}}

        worker = self.quota_worker(call)
        self.board.receive("local", {"method": "account/rateLimits/updated", "params": {
            "rateLimits": {"primary": {"usedPercent": 11}}}})
        self.board.refresh_quota()
        self.assertTrue(started.wait(1))
        with patch("dashboard.discover_hosts", return_value={"local": False, "remote": False}):
            self.board.discover()
        revision = self.board.cursor
        self.board.receive("remote", {"method": "account/updated", "params": {"email": "private@example.invalid"}})
        self.assertNotIn("buckets", self.board.quota)
        release.set()
        self.wait_quota("signedOut")
        updates = self.board.since(self.board.stream, revision, 0)["events"]
        self.assertFalse(any("buckets" in event["quota"] for event in updates))
        self.assertEqual(worker.rpc.call.call_count, 3)

    def test_quota_degraded_status_preserves_thread_and_cache(self):
        '''
        验证未登录、API Key、方法缺失和临时错误不修改线程。
        断线与暂时错误保留上一份额度，并限制重试频率。
        '''
        self.board.row("local", "thread", name="Visible thread")
        cases = [
            ({"account": None, "requiresOpenaiAuth": True}, "signedOut"),
            ({"account": {"type": "apiKey", "token": "discard"}}, "noSubscription"),
            (RpcError({"code": -32601, "message": "private RPC detail"}), "unsupported"),
            (TimeoutError("private RPC detail"), "error"),
        ]
        for outcome, status in cases:
            with self.subTest(status=status):
                worker = self.quota_worker([outcome])
                with self.board.cond:
                    self.board.quota_due = 0
                self.board.receive("local", {"method": "account/rateLimits/updated", "params": {
                    "rateLimits": {"primary": {"usedPercent": 16}}}})
                self.board.refresh_quota(force=True)
                self.wait_quota(status)
                self.assertNotIn("private RPC detail", json.dumps(self.board.snapshot()))
                if status == "error":
                    self.board.refresh_quota(force=True)
                    self.assertEqual(worker.rpc.call.call_count, 1)
                    self.board.update_host("local", state="offline")
                    worker.rpc.closed.set()
                    self.board.refresh_quota()
                    self.assertEqual(self.board.quota["status"], "offline")
                    self.assertEqual(self.board.quota["buckets"]["codex"]["primary"]["remainingPercent"], 84)
                else:
                    self.assertNotIn("buckets", self.board.quota)
                self.assertEqual(self.board.snapshot()["threads"][0]["name"], "Visible thread")

    def test_unified_quota_prefers_local_then_one_connected_remote(self):
        '''
        本机优先，断线只选一台远端。非查询来源的推送也更新同一份额度。
        '''
        with patch("dashboard.discover_hosts", return_value={"local": False, "remote-a": False, "remote-b": False}):
            self.board.discover()

        def response(used):
            '''
            模拟登录和额度两次 RPC，每台连接返回不同用量以识别查询来源。
            '''
            return [{"account": {"type": "chatgpt"}},
                    {"rateLimits": {"primary": {"windowDurationMins": 10080, "usedPercent": used}}}]

        local = self.quota_worker(response(16))
        first = self.quota_worker(response(20), "remote-a")
        second = self.quota_worker(response(23), "remote-b")
        self.board.refresh_quota()
        self.wait_quota("ok")
        self.assertEqual(local.rpc.call.call_count, 2)
        first.rpc.call.assert_not_called()
        second.rpc.call.assert_not_called()
        local.rpc.closed.set()
        self.board.refresh_quota()
        self.wait_quota("ok")
        self.assertEqual(first.rpc.call.call_count + second.rpc.call.call_count, 2)
        revision = self.board.cursor
        self.board.receive("remote-b", {"method": "account/rateLimits/updated", "params": {
            "rateLimits": {"primary": {"usedPercent": 33}},
        }})
        snapshot = self.board.snapshot()
        self.assertNotIn("quotas", snapshot)
        self.assertEqual(snapshot["quota"]["buckets"]["codex"]["primary"]["remainingPercent"], 67)
        event, = self.board.since(self.board.stream, revision, 0)["events"]
        self.assertEqual(event["kind"], "quota")
        self.assertNotIn("host", event)
        self.assertEqual(event["quota"], snapshot["quota"])

    def test_approvals_and_questions_are_read_only(self):
        '''
        两版旧新字段都保留阻塞语义，应用没有审批动作。
        '''
        self.event("item/commandExecution/requestApproval", {"command": "inspect"}, 1)
        self.event("item/tool/requestUserInput", {"questions": [{"question": "Check?"}]}, 2)
        self.event("item/tool/requestUserInput", {"isBlocking": False}, 3)
        self.event("item/autoApprovalReview/completed", {
            "reviewId": "g", "action": {"command": ["inspect", "file"]},
            "review": {"status": "denied", "riskLevel": "high", "rationale": "Scope"},
        })
        snapshot = self.board.detail("local", "thread")
        notices = snapshot["view"]["notices"]
        self.assertTrue(snapshot["thread"]["waiting"])
        self.assertEqual(notices["guardian:g"]["command"], "inspect file")
        self.assertTrue(notices["request:2"]["blocking"])
        self.assertFalse(notices["request:3"]["blocking"])
        self.event("serverRequest/resolved", {"requestId": 1})
        self.assertNotIn("request:1", self.board.detail("local", "thread")["view"]["notices"])
        for action in ("approve", "respond", "approveGuardianDeniedAction", "serverRequest/resolved"):
            with self.assertRaisesRegex(PanelError, "未知"):
                self.board.workers["local"].control("thread", {"action": action})

    def test_final_item_replaces_deltas_and_late_history(self):
        '''
        回补历史时保留新到的流式状态，结束后使用服务端成稿。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        revision = self.board.cursor
        self.event("item/agentMessage/delta", {"itemId": "item", "delta": "新进展"})
        self.board.replace_history("local", "thread", [{
            "id": "turn", "status": "inProgress", "items": [
                {"id": "item", "type": "agentMessage", "text": "尚未回补"},
            ],
        }], None, revision, False)
        view = self.board.detail("local", "thread")["view"]
        self.assertEqual(view["turns"]["turn"]["items"]["item"]["text"], "新进展")
        self.event("item/completed", {"item": {"id": "item", "type": "agentMessage", "text": "成稿",
                                                "phase": "final_answer", "delivery": "async"}})
        view = self.board.detail("local", "thread")["view"]
        self.assertEqual(view["turns"]["turn"]["items"]["item"]["text"], "成稿")
        self.assertEqual(view["notices"]["async:item"]["kind"], "async")
        self.assertEqual(self.board.detail("local", "thread")["thread"]["turnId"], "turn")
        events = self.board.since(self.board.stream, revision, 0)["events"]
        self.assertTrue(any(e["kind"] == "delta" for e in events))
        self.assertTrue(self.board.since("previous-server", revision, 0)["reset"])

    def test_same_turn_questions_follow_user_messages_in_live_events(self):
        '''
        验证两次提问的卡片和列表状态，以新用户消息为界广播清理事件。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        initial = {"id": "initial", "type": "userMessage", "content": []}
        self.event("item/started", {"item": initial})
        questions = (
            {"id": "first", "type": "agentMessage", "questions": [{"question": "Choose A?"}]},
            {"id": "second", "type": "agentMessage", "phase": "commentary", "text": "Choose B?"},
        )
        for question, reply_event in zip(questions, ("item/started", "item/completed")):
            key = "async:" + question["id"]
            self.event("item/completed", {"item": question})
            self.event("item/completed", {"item": initial})  # 旧输入的重放不是回复。
            self.event("item/started", {"item": {"id": key, "type": "commandExecution"}})
            detail = self.board.detail("local", "thread")
            self.assertEqual(detail["view"]["notices"][key]["title"], "Codex 提问")
            self.assertTrue(detail["thread"]["hasQuestion"])
            self.assertTrue(self.board.snapshot()["threads"][0]["hasQuestion"])
            revision = self.board.cursor
            self.event(reply_event, {"item": {**initial, "id": key + "-reply"}})
            detail = self.board.detail("local", "thread")
            self.assertFalse(detail["view"]["notices"])
            self.assertFalse(detail["thread"]["hasQuestion"])
            self.assertEqual(detail["thread"]["status"]["type"], "active")
            self.assertEqual(detail["thread"]["turnId"], "turn")
            events = self.board.since(self.board.stream, revision, 0)["events"]
            self.assertTrue(any(e["kind"] == "notice" and e["key"] == key and e["notice"] is None for e in events))
            self.assertTrue(any(e["kind"] == "thread" and not e["thread"]["hasQuestion"] for e in events))
            self.event("item/completed", {"item": question})  # 迟到的完成通知不得恢复旧卡。
            self.assertFalse(self.board.detail("local", "thread")["view"]["notices"])

    def test_active_history_shows_only_questions_after_the_last_user_message(self):
        '''
        模拟刷新和断线回补，保留最新未回答提问，并防止在途快照覆盖实时回复。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        initial = {"id": "initial", "type": "userMessage", "content": []}
        first = {"id": "first", "type": "agentMessage", "delivery": "async", "text": "Choose A?"}
        second = {"id": "second", "type": "agentMessage", "text": "[ASK_USER] Choose B?"}
        reply = {**initial, "id": "reply"}
        items = [initial, first]
        self.board.replace_history("local", "thread", [{"id": "turn", "status": "inProgress", "items": items}],
                                   None, self.board.cursor, False)
        detail = self.board.detail("local", "thread")
        self.assertTrue(detail["thread"]["hasQuestion"])
        stale_card = detail["view"]["notices"]["async:first"]
        items.extend([reply, second])
        self.board.replace_history("local", "thread", [{"id": "turn", "status": "inProgress", "items": items}],
                                   None, self.board.cursor, False)
        detail = self.board.detail("local", "thread")
        self.assertEqual(set(detail["view"]["notices"]), {"async:second"})
        revision = self.board.cursor
        self.event("item/completed", {"item": {**reply, "id": "second-reply"}})
        self.board.replace_history("local", "thread", [{"id": "turn", "status": "inProgress", "items": items}],
                                   None, revision, False)
        detail = self.board.detail("local", "thread")
        self.assertFalse(detail["view"]["notices"])
        self.assertFalse(detail["thread"]["hasQuestion"])
        # 模拟旧版本写盘时保留了已回答的卡片和列表标记。
        with self.board.cond:
            self.board.notice("local", "thread", "async:first", stale_card)
        self.board.persist()
        self.board.restore()
        detail = self.board.detail("local", "thread")
        self.assertFalse(detail["view"]["notices"])
        self.assertFalse(detail["thread"]["hasQuestion"])
        self.assertEqual(detail["thread"]["status"]["type"], "active")

    def test_question_cleanup_preserves_blocking_requests(self):
        '''
        同回合输入只清理非阻塞提问。阻塞请求随 resolved 或回合结束清理。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        question = {"id": "question", "type": "agentMessage", "text": "Continue?", "phase": "commentary"}
        self.event("item/started", {"item": {**question, "text": ""}})
        self.event("item/tool/requestUserInput", {"questions": [{"question": "Blocking?"}]}, 1)
        self.event("item/tool/requestUserInput", {"questions": [{"question": "Nonblocking?"}], "isBlocking": False}, 2)
        self.event("item/completed", {"item": {"id": "reply", "type": "userMessage", "content": []}})
        self.event("item/completed", {"item": question})
        detail = self.board.detail("local", "thread")
        self.assertEqual(set(detail["view"]["notices"]), {"request:1"})
        self.assertTrue(detail["thread"]["waiting"])
        self.event("serverRequest/resolved", {"requestId": 1})
        self.assertFalse(self.board.detail("local", "thread")["thread"]["hasQuestion"])
        self.event("item/tool/requestUserInput", {"questions": [{"question": "Another?"}]}, 3)
        question = {**question, "id": "final-question"}
        self.event("item/completed", {"item": question})
        self.event("turn/completed", {"turn": {"id": "turn", "status": "completed"}})
        self.event("item/completed", {"item": question})
        self.assertFalse(self.board.detail("local", "thread")["view"]["notices"])

    def test_new_turn_clears_previous_questions_in_events_and_history(self):
        '''
        新回合开始或重连发现回合已切换时，旧卡片不再展示。
        '''
        for source in ("events", "history"):
            turn_id = source + "-original"
            next_turn = {"id": source + "-next", "status": "inProgress", "items": []}
            self.event("turn/started", {"turn": {"id": turn_id, "status": "inProgress"}})
            question = {"id": source + "-question", "type": "agentMessage", "questions": [{"question": "Continue?"}]}
            self.event("item/completed", {"turnId": turn_id, "item": question})
            self.assertTrue(self.board.detail("local", "thread")["thread"]["hasQuestion"])
            if source == "events":
                self.event("turn/started", {"turn": next_turn})
            else:
                self.board.replace_history("local", "thread", [next_turn], None, self.board.cursor, False)
            self.event("item/completed", {"turnId": turn_id, "item": question})
            detail = self.board.detail("local", "thread")
            self.assertFalse(detail["thread"]["hasQuestion"])
            self.assertFalse(detail["view"]["notices"])
            self.assertEqual(detail["thread"]["turnId"], next_turn["id"])

    def test_removed_codex_host_drops_cached_threads(self):
        '''
        下次发现移除已取消登记的主机、旧快照和连接。
        '''
        with patch("dashboard.discover_hosts", return_value={"local": False, "known-remote": False}):
            self.board.discover()
        worker = self.board.workers["known-remote"]
        self.board.row("known-remote", "task", name="Archived snapshot")
        self.board.views[("known-remote", "task")] = {}
        self.board.rows[("legacy-alias", "legacy-task")] = {}
        revision = self.board.cursor
        with patch.object(worker, "close", wraps=worker.close) as close:
            with patch("dashboard.discover_hosts", return_value={"local": False}):
                self.board.discover()
            close.assert_called_once()
        self.assertEqual(set(self.board.workers), {"local"})
        self.assertFalse(self.board.rows)
        self.assertFalse(self.board.views)
        self.assertEqual(self.board.since(self.board.stream, revision, 0)["events"][0]["kind"], "hostRemoved")

    def test_send_only_sets_fast_when_explicitly_selected(self):
        '''
        普通发送沿用线程默认，单回合覆盖只随明确选择提交。
        '''
        worker = self.board.workers["local"]
        worker.rpc = SimpleNamespace(
            closed=Event(), call=Mock(return_value={"turn": {"id": "turn"}}), close=Mock(),
        )
        self.board.row("local", "thread", status={"type": "idle"}, fastAvailable=True)
        with patch.object(worker, "resume"):
            worker.control("thread", {"action": "send", "text": "Review the report"})
            method, params = worker.rpc.call.call_args.args
            self.assertEqual(method, "turn/start")
            self.assertNotIn("serviceTierForTurn", params)
            worker.control("thread", {"action": "send", "text": "Review the report", "once": "priority"})
        self.assertEqual(worker.rpc.call.call_args.args[1]["serviceTierForTurn"], "priority")
        self.assertEqual(self.board.rows[("local", "thread")]["onceTurn"], "turn")

    def test_cli_turn_override_syncs_only_to_matching_active_turn(self):
        '''
        覆盖 CLI 在回合开始通知之后写缓存的情况，并拒绝其他主机和旧回合。
        '''
        worker = self.board.workers["local"]
        worker.subscribed.add("thread")
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        path = CORE["DECODEX_HOME"] / "threads" / "thread" / "meta.json"
        path.parent.mkdir(parents=True)
        meta = {"host": "local", "threadId": "thread", "turnServiceTier": "priority",
                "turnServiceTierTurnId": "turn"}
        for mismatch in ({"host": "other"}, {"threadId": "other"}, {"turnServiceTierTurnId": "old"}):
            path.write_text(json.dumps({**meta, **mismatch}), encoding="utf-8")
            worker.sync_active(None)
            self.assertNotIn("onceTier", self.board.rows[("local", "thread")])
        path.write_text(json.dumps(meta), encoding="utf-8")
        worker.sync_active(None)
        row = self.board.rows[("local", "thread")]
        self.assertEqual((row["onceTurn"], row["onceTier"]), ("turn", "priority"))

    def test_partial_settings_notification_does_not_confirm_fast(self):
        '''
        只更新模型的通知不会给旧快照中的加速状态补确认。
        '''
        self.board.row("local", "thread", tier="priority", tierConfirmed=False)
        self.event("thread/settings/updated", {"threadSettings": {"model": "sample-model"}})
        self.assertFalse(self.board.rows[("local", "thread")]["tierConfirmed"])
        self.event("thread/settings/updated", {"threadSettings": {"serviceTier": "default"}})
        row = self.board.rows[("local", "thread")]
        self.assertEqual(row["model"], "sample-model")
        self.assertEqual(row["tier"], "default")
        self.assertTrue(row["tierConfirmed"])

    def test_guardian_threads_are_hidden_from_snapshot_and_events(self):
        '''
        内部子线程从实时和回补路径过滤，父线程上的 Guardian 提示保持可见。
        '''
        review = {"id": "internal", "source": {"subAgent": {"other": "guardian"}}, "ephemeral": False}
        self.assertTrue(is_guardian_thread(review))
        self.assertTrue(is_guardian_thread({"model": "codex-auto-review"}))
        self.assertTrue(is_guardian_thread({"threadSource": "guardian_review"}))
        self.assertFalse(is_guardian_thread({"name": "Guardian review", "source": "vscode"}))
        self.assertFalse(is_guardian_thread({"source": {"subAgent": "review"}}))
        self.board.metadata("local", {"id": "user-named", "name": "Guardian review", "source": "vscode"})
        self.board.metadata("local", review)
        revision = self.board.cursor
        self.board.receive("local", {"method": "thread/status/changed", "params": {
            "threadId": "internal", "status": {"type": "active"},
        }})
        self.assertEqual(self.board.cursor, revision)
        self.assertEqual([t["id"] for t in self.board.snapshot()["threads"]], ["user-named"])
        self.assertFalse(self.board.active_threads("local"))

    def test_guardian_rows_removed_from_old_snapshots(self):
        '''
        旧快照重启时过滤 Guardian，且后续不复活已经移除的 ID。
        '''
        rows = [
            {"id": "review", "host": "local", "model": "codex-auto-review"},
            {"id": "parent", "host": "local", "name": "Project check"},
        ]
        self.board.state_file.write_text(json.dumps({"threads": rows, "hosts": []}), encoding="utf-8")
        self.board.restore()
        self.board.row("local", "review", status={"type": "active"})
        self.assertEqual(list(self.board.rows), [("local", "parent")])

    def test_guardian_acknowledgement_only_removes_the_approved_review(self):
        '''
        放行后即使回合仍活跃，也只移除对应的 Guardian 提示。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        for review in ("approved", "unrelated"):
            self.event("item/autoApprovalReview/completed", {"reviewId": review, "review": {"status": "denied"}})
        self.event("item/commandExecution/requestApproval", {"command": "inspect"}, 7)
        with patch.object(self.board, "guardian_receipts", return_value={("turn", "approved"), ("older", "unrelated")}):
            self.board.reconcile_guardian_approvals()
            self.event("item/autoApprovalReview/completed", {"reviewId": "approved", "review": {"status": "denied"}})
        row = self.board.detail("local", "thread")
        self.assertEqual(set(row["view"]["notices"]), {"guardian:unrelated", "request:7"})
        self.assertTrue(row["thread"]["waiting"])
        with patch.object(self.board, "guardian_receipts", return_value={("turn", "unrelated")}):
            self.board.reconcile_guardian_approvals()
        self.assertFalse(self.board.rows[("local", "thread")]["guardian"])
        self.assertTrue(self.board.rows[("local", "thread")]["waiting"])
        self.event("serverRequest/resolved", {"requestId": 7})
        self.assertFalse(self.board.rows[("local", "thread")]["waiting"])

    def test_guardian_completion_idle_and_activity_time(self):
        '''
        回合结束、断线后的 idle 回读和迟到审批通知都维持正确列表状态。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress", "startedAt": 100}})
        denial = {"reviewId": "review", "review": {"status": "denied"}}
        self.event("item/autoApprovalReview/completed", denial)
        self.assertTrue(self.board.rows[("local", "thread")]["guardian"])
        self.event("turn/completed", {"turn": {"id": "turn", "status": "completed", "completedAt": 200}})
        self.event("item/autoApprovalReview/completed", denial)
        self.board.metadata("local", {"id": "thread", "status": {"type": "idle"}, "recencyAt": 100, "updatedAt": 180})
        row = self.board.detail("local", "thread")
        self.assertFalse(row["thread"]["waiting"])
        self.assertFalse(row["thread"]["guardian"])
        self.assertEqual(row["thread"]["activityAt"], 200)
        self.assertFalse(row["view"]["notices"])
        self.board.row("local", "thread", guardian=True, waiting=True)
        self.event("thread/status/changed", {"status": {"type": "idle"}})
        self.assertFalse(self.board.rows[("local", "thread")]["waiting"])

    def test_guardian_dismisses_on_same_turn_progress(self):
        '''
        实时推进后立即清除拦截和旧等待标记，重放旧拒绝不会再挂红点。
        '''
        review = "item/autoApprovalReview/completed"
        cases = (
            ("item/started", {"item": {"id": "steered", "type": "userMessage", "content": []}}),
            ("item/completed", {"item": {"id": "steered", "type": "userMessage", "content": []}}),
            ("item/started", {"item": {"id": "new-command", "type": "commandExecution", "status": "inProgress"}}),
            (review, {"reviewId": "retry", "targetItemId": "blocked-command", "review": {"status": "approved"}}),
            (review, {"reviewId": "retry", "review": {"status": "approved"}}),
            ("turn/started", {"turn": {"id": "turn", "status": "inProgress"}}),
        )
        for index, (method, params) in enumerate(cases):
            with self.subTest(method=method, approval=params.get("review")):
                tid = f"thread-{index}"
                self.event("turn/started", {"threadId": tid, "turn": {"id": "turn", "status": "inProgress"}})
                self.event("thread/status/changed", {"threadId": tid, "status": {"type": "active", "activeFlags": ["waitingOnApproval"]}})
                denial = {"threadId": tid, "reviewId": "review", "targetItemId": "blocked-command", "review": {"status": "denied"}}
                self.event(review, denial)
                before = self.board.cursor
                self.event(method, {"threadId": tid, **params})
                detail = self.board.detail("local", tid)
                self.assertFalse(detail["thread"]["guardian"])
                self.assertFalse(detail["thread"]["waiting"])
                self.assertEqual(detail["thread"]["status"], {"type": "active", "activeFlags": []})
                self.assertEqual(detail["thread"]["turnId"], "turn")
                self.assertNotIn("guardian:review", detail["view"]["notices"])
                events = self.board.since(self.board.stream, before, 0)["events"]
                self.assertTrue(any(row["kind"] == "notice" and row["notice"] is None for row in events))
                self.event(review, denial)
                self.assertFalse(self.board.detail("local", tid)["thread"]["guardian"])
                self.event(review, {**denial, "reviewId": "new-denial"})
                self.assertTrue(self.board.detail("local", tid)["thread"]["guardian"])

    def test_waiting_guardian_ignores_old_items_and_preserves_manual_requests(self):
        '''
        被拦项本身、旧回合、解释文本及无关审批都不解除真实阻塞。
        '''
        review = "item/autoApprovalReview/completed"
        started = {"turn": {"id": "turn", "status": "inProgress", "startedAt": 100}}
        self.event("turn/started", started)
        initial = {"item": {"id": "original-input", "type": "userMessage", "content": []}}
        self.event("item/started", initial)
        self.event("thread/status/changed", {"status": {"type": "active", "activeFlags": ["waitingOnApproval", "waitingOnUserInput"]}})
        self.event(review, {"reviewId": "review", "targetItemId": "blocked", "review": {"status": "denied"}})
        self.event("item/completed", initial)
        self.event("turn/started", started)
        self.event("item/started", {"item": {"id": "blocked", "type": "commandExecution", "status": "inProgress"}})
        self.event("item/started", {"turnId": "old", "item": {"id": "old-command", "type": "commandExecution"}})
        self.event("item/completed", {"item": {"id": "explanation", "type": "agentMessage", "text": "Action blocked"}})
        self.event(review, {"reviewId": "unrelated", "targetItemId": "other", "review": {"status": "approved"}})
        self.board.reconcile_guardian_approvals()
        self.assertTrue(self.board.detail("local", "thread")["thread"]["guardian"])
        self.event("item/commandExecution/requestApproval", {"command": "inspect"}, 7)
        self.event("item/tool/requestUserInput", {"questions": [{"question": "Proceed?"}]}, 8)
        self.event("item/completed", {"item": {"id": "follow-up", "type": "userMessage", "content": []}})
        detail = self.board.detail("local", "thread")
        self.assertFalse(detail["thread"]["guardian"])
        self.assertTrue(detail["thread"]["waiting"])
        self.assertEqual(set(detail["view"]["notices"]), {"request:7", "request:8"})

    def test_guardian_cache_disappearance_requires_matching_pending_and_active_turn(self):
        '''
        仅曾匹配的缓存确认删除后，活跃回合才能依靠 CLI 缓存消退拦截。
        '''
        self.board.update_host("local", state="online")
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        method = "item/autoApprovalReview/completed"
        denial = {"reviewId": "review", "review": {"status": "denied"}}
        self.event(method, denial)
        self.board.reconcile_guardian_approvals()
        self.assertTrue(self.board.detail("local", "thread")["thread"]["guardian"])
        directory = CORE["DECODEX_HOME"] / "threads" / "thread"
        directory.mkdir(parents=True)
        pending = directory / "pending_guardian.json"
        pending.write_text(json.dumps({"host": "local", "method": method, "params": {"turnId": "turn", **denial}}))
        self.board.reconcile_guardian_approvals()
        self.assertTrue(self.board.detail("local", "thread")["view"]["notices"]["guardian:review"]["cliPending"])
        pending.write_text("null")
        self.board.reconcile_guardian_approvals()
        self.assertTrue(self.board.detail("local", "thread")["thread"]["guardian"])
        pending.unlink()
        self.board.update_host("local", state="offline")
        self.board.reconcile_guardian_approvals()
        self.assertTrue(self.board.detail("local", "thread")["thread"]["guardian"])
        self.board.update_host("local", state="online")
        self.board.reconcile_guardian_approvals()
        detail = self.board.detail("local", "thread")
        self.assertEqual(detail["thread"]["status"]["type"], "active")
        self.assertFalse(detail["thread"]["waiting"])
        self.assertFalse(detail["view"]["notices"])

    def test_active_history_requires_progress_after_the_guardian_target(self):
        '''
        重连时不能用回合开头的输入或拒绝项的退出结果清理提示。
        '''
        self.event("turn/started", {"turn": {"id": "turn", "status": "inProgress"}})
        self.event("item/autoApprovalReview/completed", {"reviewId": "review", "targetItemId": "blocked",
                                                        "review": {"status": "denied"}})
        items = [{"id": "initial", "type": "userMessage", "content": []},
                 {"id": "blocked", "type": "commandExecution", "status": "declined"}]
        self.board.replace_history("local", "thread", [{"id": "turn", "status": "inProgress", "items": items}],
                                   None, self.board.cursor, False)
        self.assertTrue(self.board.detail("local", "thread")["thread"]["guardian"])
        items.append({"id": "later", "type": "commandExecution", "status": "completed"})
        self.board.replace_history("local", "thread", [{"id": "turn", "status": "inProgress", "items": items}],
                                   None, self.board.cursor, False)
        self.assertFalse(self.board.detail("local", "thread")["thread"]["guardian"])

    def test_reasoning_history_and_live_deltas_keep_readable_text(self):
        '''
        回读兼容字符串和文本对象，空完成事件保留已收到的增量。
        '''
        reason = {"id": "reason", "type": "reasoning", "summary": [{"text": "History"}],
                  "content": ["Content"], "encryptedContent": "opaque"}
        self.board.replace_history("local", "thread", [{"id": "turn", "status": "inProgress", "items": [reason]}],
                                   None, self.board.cursor, False)
        self.event("item/reasoning/summaryTextDelta", {"itemId": "reason", "summaryIndex": 1, "delta": "Live"})
        self.event("item/reasoning/summaryTextDelta", {"itemId": "reason", "summaryIndex": 1, "delta": " update"})
        self.event("item/reasoning/textDelta", {"itemId": "reason", "contentIndex": 0, "delta": " fallback"})
        self.event("item/completed", {"item": {**reason, "summary": [], "content": []}})
        item = self.board.detail("local", "thread")["view"]["turns"]["turn"]["items"]["reason"]
        self.assertEqual(item["summary"], ["History", "Live update"])
        self.assertEqual(item["content"], ["Content fallback"])
        self.assertNotIn("encryptedContent", item)
        self.event("item/completed", {"item": {**reason, "summary": ["Final"]}})
        self.assertEqual(self.board.detail("local", "thread")["view"]["turns"]["turn"]["items"]["reason"]["summary"][0],
                         "Final")


class GuardianCliTests(unittest.TestCase):
    def setUp(self):
        '''
        使用独立线程缓存，不执行真实审批或写入用户目录。
        '''
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.file = self.directory / "pending_guardian.json"
        self.pending = {"method": "item/autoApprovalReview/completed",
                        "params": {"turnId": "turn", "reviewId": "review"}}
        self.file.write_text(json.dumps(self.pending), encoding="utf-8")

    def test_approve_removes_only_the_approved_pending_file_on_success(self):
        '''
        RPC 成功后清缓存和写回执，失败或并发出现下一条拦截时保留待处理记录。
        '''
        approve = CORE["cmd_approve"]
        args = SimpleNamespace(thread="thread", event_file=None, host="local", no_continue=True, watch=False)
        fake = Mock()
        fake.request.side_effect = [{}, RuntimeError("denied")]
        with patch.dict(approve.__globals__, thread_cache_dir=lambda _: self.directory,
                        AppServerClient=lambda _: fake, _build_guardian_assessment_event=lambda _: {},
                        emit_json=Mock()):
            with self.assertRaises(RuntimeError):
                approve(args)
            self.assertTrue(self.file.is_file())
            fake.request.side_effect = None
            fake.request.return_value = {}
            approve(args)
        self.assertFalse(self.file.exists())
        receipt = json.loads((self.directory / "guardian_approvals.json").read_text())
        self.assertEqual(receipt, [{"host": "local", "turnId": "turn", "reviewId": "review"}])
        newer = {"params": {"turnId": "new", "reviewId": "other"}}
        self.file.write_text(json.dumps(newer))
        CORE["clear_guardian_pending"](self.directory, "local", approved=self.pending)
        self.assertEqual(json.loads(self.file.read_text()), newer)

    def test_watch_cleans_a_completed_pending_turn(self):
        '''
        实时结束、空闲通知与历史回补都能清除相同回合的缓存。
        '''
        watch = CORE["watch_thread"]
        turn = {"id": "turn", "status": "completed", "items": [{
            "id": "item", "type": "agentMessage", "text": "Done",
        }]}
        with patch.dict(watch.__globals__, thread_cache_dir=lambda _: self.directory,
                        get_git_status_summary=lambda *_: None):
            for mode in ("live", "idle", "catchup"):
                with self.subTest(mode=mode):
                    self.file.write_text(json.dumps(self.pending))
                    wire = Mock(host="local")
                    done = {"method": "turn/completed", "params": {"threadId": "thread", "turn": turn}}
                    if mode == "catchup":
                        wire.request.side_effect = [{}, {"thread": {"turns": [turn]}}]
                    elif mode == "idle":
                        wire.recv_json.side_effect = [
                            {"method": "thread/status/changed", "params": {"threadId": "thread", "status": {"type": "idle"}}},
                            done,
                        ]
                    else:
                        wire.recv_json.return_value = done
                    self.assertEqual(watch(wire, "thread", expected_turn_id="turn",
                                           already_subscribed=mode != "catchup")["event"], "TURN_DONE")
                    self.assertFalse(self.file.exists())

    def test_steer_only_retires_the_previous_auto_review_cache(self):
        '''
        同回合引导成功后清理旧缓存。人工请求、其他主机和并发的新拦截仍保留。
        '''
        steer = CORE["cmd_steer"]
        args = SimpleNamespace(thread="thread", host="local", prompt="Continue", prompt_file=None,
                               model=None, effort=None, service_tier=None, turn_service_tier=None, watch=False)
        directory = self.directory / "threads" / "thread"
        directory.mkdir(parents=True)
        path = directory / "pending_guardian.json"
        pending = {**self.pending, "host": "local"}
        active = {"thread": {"turns": [{"id": "turn", "status": "inProgress", "items": []}]}}
        for label, current in (("cleared", pending),
                               ("manual", {**pending, "method": "item/commandExecution/requestApproval"}),
                               ("different-host", {**pending, "host": "other"}), ("race", pending)):
            with self.subTest(label=label):
                path.write_text(json.dumps(current))
                fresh = {**pending, "params": {"turnId": "turn", "reviewId": "new"}}

                def accepted(method, data):
                    '''
                    模拟 daemon 接收引导前后的缓存竞争，不创建真实会话。
                    '''
                    if method == "thread/resume":
                        return {}
                    if method == "thread/read":
                        return active
                    self.assertEqual(method, "turn/steer")
                    if label == "race":
                        path.write_text(json.dumps(fresh))
                    return {"turnId": "turn"}

                fake = Mock()
                fake.request.side_effect = accepted
                with patch.dict(steer.__globals__, DECODEX_HOME=self.directory, AppServerClient=lambda _: fake,
                                record_service_tiers=Mock(return_value={}), emit_json=Mock()):
                    steer(args)
                if label == "cleared":
                    self.assertFalse(path.exists())
                else:
                    self.assertEqual(json.loads(path.read_text()), fresh if label == "race" else current)
                self.assertFalse((directory / "guardian_approvals.json").exists())


class HostDiscoveryTests(unittest.TestCase):
    def test_discovery_reads_only_codex_state(self):
        '''
        包含 Codex SSH 连接和项目。普通 SSH 别名、通配符和云主机都不进入列表。
        '''
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ssh = root / ".ssh"
            ssh.mkdir()
            (ssh / "config").write_text("Host unrelated\nInclude included.conf\n", encoding="utf-8")
            (ssh / "included.conf").write_text("Host unrelated-child\n", encoding="utf-8")
            state_file = root / ".codex-global-state.json"
            state_file.write_text(json.dumps({
                "codex-managed-remote-connections": [
                    {"hostId": "remote-ssh-discovered:configured", "alias": "configured"},
                    {"hostId": "remote-ssh-manual:record", "hostname": "manual.example"},
                    {"hostId": "remote-hosted:workspace", "alias": "not-ssh"},
                ],
                "remote-projects": [
                    {"hostId": "remote-ssh-manual:record", "remotePath": "/example/project"},
                    {"hostId": "remote-ssh-discovered:project-host", "remotePath": "/example/project"},
                    {"hostId": "ssh:legacy-host", "remotePath": "/example/project"},
                    {"hostId": "remote-hosted:workspace"},
                    {"hostId": "remote-ssh-discovered:-bad"},
                    {"hostId": 42},
                ],
            }), encoding="utf-8")
            read = Path.read_text
            with patch.dict(CORE, GLOBAL_STATE=state_file), patch.object(Path, "home", return_value=root), \
                    patch.object(Path, "read_text", autospec=True, side_effect=read) as observed:
                self.assertEqual(discover_hosts(False), dict.fromkeys(
                    ("local", "configured", "manual.example", "project-host", "legacy-host"), True))
                self.assertEqual(discover_hosts(True), {"local": True})
                observed.assert_called_once_with(state_file, encoding="utf-8")

    def test_invalid_global_state_still_allows_local(self):
        '''
        旧版本或损坏的本地配置不会拖住本机首屏。
        '''
        with tempfile.TemporaryDirectory() as path:
            state_file = Path(path) / ".codex-global-state.json"
            state_file.write_text("[]", encoding="utf-8")
            with patch.dict(CORE, GLOBAL_STATE=state_file):
                self.assertEqual(discover_hosts(False), {"local": True})


class ProjectStoreTests(unittest.TestCase):
    def setUp(self):
        '''
        构造完全隔离的 Codex 设置目录和一个项目目录。
        '''
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "workspace"
        self.project.mkdir()
        self.marker_file = self.project / "thread-fixture.json"
        self.marker_file.write_text("preserve", encoding="utf-8")
        self.state = self.root / ".codex-global-state.json"
        self.original = {
            "unrelated": {"preserve": [3, 2, 1]},
            "thread-project-assignments": {"historical-thread": {"projectId": "existing", "projectKind": "local"}},
            "local-projects": {"existing": {"id": "existing", "name": "Existing", "rootPaths": ["/already"],
                                             "createdAt": 100, "updatedAt": 100, "customNative": {"keep": True}}},
            "codex-managed-remote-connections": [{"hostId": "remote-ssh-manual:opaque", "alias": "registered"}],
            "project-order": ["existing"],
            "project-appearances": {"existing": {"color": "purple", "marker": {"kind": "emoji", "emoji": "★"}}},
        }
        self.state.write_text(json.dumps(self.original), encoding="utf-8")
        self.store = ProjectStore(self.state)

    def load(self):
        '''
        读取隔离临时目录内的 JSON，绝不访问个人配置。
        '''
        return json.loads(self.state.read_text(encoding="utf-8"))

    def test_local_and_remote_project_crud_atomic(self):
        '''
        创建、重命名、自定义图标和移除都更新原生键，保留目录、线程和未知字段。
        '''
        with patch("projects.os.replace", wraps=os.replace) as replace:
            self.store.change({"action": "create", "host": "local", "path": str(self.project) + "/",
                               "title": "Local fixture", "marker": {"kind": "icon", "icon": "flask"}})
            self.assertEqual(replace.call_count, 1)
            temp, dest = map(Path, replace.call_args.args)
            self.assertEqual(temp.parent, self.state.parent)
            self.assertEqual(dest, self.state)
            self.assertFalse(temp.exists())
        stored = self.load()
        local_id = stored["project-order"][0]
        self.assertEqual(stored["local-projects"][local_id]["rootPaths"], [str(self.project)])
        self.assertEqual(stored["project-appearances"][local_id]["marker"]["icon"], "flask")
        with self.assertRaisesRegex(PanelError, "已添加"):
            self.store.change({"action": "create", "host": "local", "path": str(self.project / "dir" / ".."),
                               "title": "Duplicate"})
        self.store.change({"action": "update", "host": "local", "id": "existing", "title": "Renamed",
                           "marker": {"kind": "emoji", "emoji": "🧪β"}})
        self.assertEqual(self.load()["project-appearances"]["existing"],
                         {"color": "purple", "marker": {"kind": "emoji", "emoji": "🧪β"}})
        self.store.change({"action": "create", "host": "registered", "path": "/workspace/repo/",
                           "title": "Remote", "marker": None})
        stored = self.load()
        remote = stored["remote-projects"][0]
        self.assertEqual(remote["hostId"], "remote-ssh-manual:opaque")
        self.assertEqual(remote["remotePath"], "/workspace/repo")
        self.store.change({"action": "update", "host": "registered", "id": remote["id"], "title": "Remote renamed"})
        self.assertEqual(self.load()["remote-projects"][0]["label"], "Remote renamed")
        self.store.change({"action": "delete", "host": "registered", "id": remote["id"]})
        self.store.change({"action": "delete", "host": "local", "id": local_id})
        restored = self.load()
        self.assertEqual(restored["remote-projects"], [])
        self.assertEqual(restored["project-order"], ["existing"])
        self.assertEqual(restored["local-projects"]["existing"]["customNative"], {"keep": True})
        for key in ("unrelated", "thread-project-assignments"):
            self.assertEqual(restored[key], self.original[key])
        self.assertEqual(self.marker_file.read_text(encoding="utf-8"), "preserve")

    def test_native_sqlite_is_authoritative_and_mirrored(self):
        '''
        当前 Desktop 读 SQLite。事务更新对应全局键，保留别的作用域和未知键。
        '''
        with closing(sqlite3.connect(self.store.database)) as db, db:
            db.execute("CREATE TABLE settings(scope TEXT, key TEXT, value TEXT, PRIMARY KEY(scope,key))")
            db.executemany("INSERT INTO settings VALUES(?,?,?)", [
                ("global", key, json.dumps(value)) for key, value in self.original.items()
            ])
            db.execute("INSERT INTO settings VALUES('account:test','project-order','[\"untouched\"]')")
            db.execute("UPDATE settings SET value=? WHERE scope='global' AND key='project-order'", ('["native-first"]',))
        self.store.change({"action": "create", "host": "local", "path": "/sqlite/project", "title": "Native"})
        with closing(sqlite3.connect(self.store.database)) as db:
            self.assertEqual(db.execute("SELECT value FROM settings WHERE scope='account:test'").fetchone()[0], '["untouched"]')
            order = json.loads(db.execute(
                "SELECT value FROM settings WHERE scope='global' AND key='project-order'").fetchone()[0])
            self.assertEqual(order[1:], ["native-first"])
            self.assertEqual(order, self.load()["project-order"])
            original = db.execute("SELECT value FROM settings WHERE scope='global' AND key='local-projects'").fetchone()
            with patch("projects.os.replace", side_effect=OSError("simulated I/O failure")):
                with self.assertRaises(PanelError):
                    self.store.change({"action": "create", "host": "local", "path": "/interrupted", "title": "Interrupted"})
            self.assertEqual(db.execute(
                "SELECT value FROM settings WHERE scope='global' AND key='local-projects'").fetchone(), original)
            self.assertFalse(list(self.root.glob(".decodex-projects-*")))
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE settings SET value='{}' WHERE key='local-projects' AND scope='global'")
            db.commit()
        self.assertEqual(self.store.read({"local"}), [])

    def test_invalid_or_changed_json_is_preserved(self):
        '''
        遇到损坏或并发替换的 JSON 时终止，而不是用半成品覆盖。
        '''
        request = {"action": "create", "host": "local", "path": "/new", "title": "new"}
        for invalid in ('{"broken":', '{"duplicate":1,"duplicate":2}', '[]'):
            self.state.write_text(invalid, encoding="utf-8")
            with self.assertRaises(PanelError):
                self.store.change(request)
            self.assertEqual(self.state.read_text(encoding="utf-8"), invalid)
        self.state.write_text(json.dumps(self.original), encoding="utf-8")
        changed = b'{"external":true}'
        previous = self.store.original_bytes
        calls = 0

        def external_write():
            '''
            在临时文件写好后模拟另一个写入者替换配置。
            '''
            nonlocal calls
            calls += 1
            if calls == 2:
                self.state.write_bytes(changed)
            return previous()

        with patch.object(self.store, "original_bytes", side_effect=external_write):
            with self.assertRaisesRegex(PanelError, "刚刚变化"):
                self.store.change(request)
        self.assertEqual(self.state.read_bytes(), changed)
        self.assertFalse(list(self.root.glob(".decodex-projects-*")))

    def test_concurrent_creates_preserve_all_entries(self):
        '''
        多个面板并发新增时，文件锁保护每次读取、合并和落盘。
        '''
        requests = [{"action": "create", "host": "local", "path": f"/new/{index}", "title": str(index)}
                    for index in range(6)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.store.change, requests))
        self.assertEqual(len(self.load()["local-projects"]), 7)
        with self.assertRaisesRegex(PanelError, "未在 Codex"):
            self.store.change({"action": "create", "host": "ssh-only", "path": "/unsafe", "title": "Invalid"})
        self.assertEqual(self.load()["unrelated"], self.original["unrelated"])


class SidecarSourceTests(unittest.TestCase):
    def handler(self, path="/", *, native=True, headers=None):
        '''
        构造回环请求处理器，记录 HTTP 响应而无需开启测试端口。
        '''
        handler = Handler.__new__(Handler)
        handler.path = path
        handler.headers = Message()
        for key, value in (headers or {}).items():
            handler.headers[key] = value
        handler.server = SimpleNamespace(
            server_port=4000, native=native, token=b"test-sidecar-token",
            board=SimpleNamespace(snapshot=lambda: {"stream": "test-stream"}),
            event_slots=BoundedSemaphore(SSE_SLOTS),
        )
        handler.reply = Mock()
        handler.write_json = Mock()
        handler.send_events = Mock()
        return handler

    def test_quota_refresh_requires_origin_and_token_without_host(self):
        '''
        统一刷新接口无需主机字段，仍校验同源和令牌。
        '''
        path = "/api/quota/refresh"
        headers = {"Host": "127.0.0.1:4000", "X-Sidecar-Token": "test-sidecar-token"}
        refresh = Mock()
        for changes, status in (
            ({"Origin": "https://evil.example"}, 403),
            ({"X-Sidecar-Token": "wrong"}, 401),
            ({}, 200),
        ):
            with self.subTest(status=status):
                handler = self.handler(path, native=False, headers={**headers, **changes})
                handler.server.board.refresh_quota = refresh
                handler.read_body = Mock(return_value={"force": False})
                handler.do_POST()
                arguments = handler.write_json.call_args.args
                self.assertEqual(arguments[1] if len(arguments) > 1 else 200, status)
        refresh.assert_called_once_with(force=False)

    def test_host_proxy_routes_share_the_token(self):
        '''
        重放 AGY 2.37 的网关请求，允许不同回环端口承载页面、资源与 SSE。
        '''
        headers = {"Host": "localhost:4001", "X-Sidecar-Token": "test-sidecar-token",
                   "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "empty"}
        for path in ("/?token=test-sidecar-token", "/overview", "/style.css", "/app.js", "/preload.js",
                     "/markdown-it.min.js", "/highlight.min.js", "/webui-view.js", "/media-view.js", "/assets/logo.svg"):
            with self.subTest(path=path):
                handler = self.handler(path, headers=headers)
                handler.do_GET()
                self.assertEqual(handler.reply.call_args.args[0], 200)
                handler.write_json.assert_not_called()
        handler = self.handler("/api/events?stream=test-stream&after=12", headers=headers)
        handler.do_GET()
        handler.send_events.assert_called_once_with("test-stream", 12)
        handler = self.handler("/_sidecar/get-conversation-metadata", headers=headers)
        handler.do_POST()
        handler.write_json.assert_called_once_with({})

    def test_plugin_origin_and_referer(self):
        '''
        宿主转发自定义协议来源时，仅信任当前视图和已验证令牌。
        '''
        origin = "plugin://decodex-panel--decodex_panel-4000"
        headers = {"Host": "localhost:4001", "Origin": origin, "Referer": origin + "/overview",
                   "X-Sidecar-Token": "test-sidecar-token", "Sec-Fetch-Site": "same-origin"}
        handler = self.handler("/api/state", headers=headers)
        handler.do_GET()
        handler.write_json.assert_called_once_with({"stream": "test-stream"})
        for bad_origin in (origin + "1", "null", "plugin://other-panel"):
            handler = self.handler("/api/state", headers={**headers, "Origin": bad_origin})
            self.assertFalse(handler.allowed_source())

    def test_untrusted_web_sources_are_rejected(self):
        '''
        即使传入有效令牌，外部来源、重绑定 Host 和跨站请求也不能进入业务路由。
        '''
        base = {"Host": "localhost:4001", "X-Sidecar-Token": "test-sidecar-token"}
        for rejected in ({"Origin": "https://evil.example"}, {"Referer": "https://evil.example/"},
                         {"Host": "evil.example:4000"}, {"Sec-Fetch-Site": "cross-site"}):
            for method in ("do_GET", "do_POST"):
                with self.subTest(rejected=rejected, method=method):
                    handler = self.handler("/api/state", headers={**base, **rejected})
                    getattr(handler, method)()
                    handler.write_json.assert_called_once_with({"error": "无效的访问来源"}, 403)
        self.assertFalse(self.handler(headers={"Host": "localhost:4001"}).allowed_source())

    def test_standalone_preview_and_token_boundary(self):
        '''
        保留本机同源预览，且静态页的开放不影响数据 API 鉴权。
        '''
        headers = {"Host": "127.0.0.1:4000", "Referer": "http://127.0.0.1:4000/overview"}
        handler = self.handler(native=False, headers=headers)
        handler.do_GET()
        self.assertEqual(handler.reply.call_args.args[0], 200)
        handler = self.handler("/api/state", native=False, headers=headers)
        handler.do_GET()
        handler.write_json.assert_called_once_with({"error": "面板令牌无效"}, 401)
        handler = self.handler(native=False, headers={**headers, "Host": "localhost:4001",
                                                      "X-Sidecar-Token": "test-sidecar-token"})
        self.assertFalse(handler.allowed_source())

    def test_sse_saturation_preserves_api_capacity(self):
        '''
        流连接满时立即回退，普通请求仍可用，流结束时归还名额。
        '''
        headers = {"Host": "localhost:4001", "X-Sidecar-Token": "test-sidecar-token"}
        handler = self.handler("/api/events", headers=headers)
        slots = handler.server.event_slots
        for _ in range(SSE_SLOTS):
            self.assertTrue(slots.acquire(blocking=False))
        handler.do_GET()
        self.assertEqual(handler.write_json.call_args.args[1], 503)
        handler.send_events.assert_not_called()
        handler.path = "/api/state"
        handler.do_GET()
        handler.write_json.assert_called_with({"stream": "test-stream"})
        handler.path = "/api/events"
        slots.release()
        handler.do_GET()
        handler.send_events.assert_called_once()
        self.assertTrue(slots.acquire(blocking=False))

    def test_sse_expires_even_when_the_proxy_stays_connected(self):
        '''
        流到期便关闭，客户端可用上一游标重新订阅。
        '''
        handler = self.handler()
        handler.server.board.stopped = Event()
        handler.server.board.since = Mock(return_value={"reset": False, "events": []})
        handler.send_response = handler.send_header = handler.end_headers = Mock()
        handler.wfile = handler.connection = Mock()
        with patch("main.time.monotonic", side_effect=[0, SSE_MAX_SECONDS - 1, SSE_MAX_SECONDS]):
            Handler.send_events(handler, "test-stream", 12)
        handler.server.board.since.assert_called_once_with("test-stream", 12, 1)
        self.assertEqual(handler.wfile.write.call_args.args[0], b": keepalive\n\n")

    def test_no_approval_write_routes(self):
        '''
        带宿主令牌的审批应答也不会进入可写路由。
        '''
        for path in ("/api/approve", "/api/approveGuardianDeniedAction", "/api/serverRequest/respond"):
            handler = self.handler(path, headers={"Host": "localhost:4001", "X-Sidecar-Token": "test-sidecar-token"})
            handler.do_POST()
            handler.write_json.assert_called_once_with({"error": "未找到此端点"}, 404)

    def test_project_write_uses_the_same_auth_boundary(self):
        '''
        项目变更遵循宿主来源与令牌检查。
        '''
        base = {"Host": "localhost:4001", "X-Sidecar-Token": "test-sidecar-token"}
        handler = self.handler("/api/projects", headers=base)
        handler.read_body = Mock(return_value={"action": "delete", "host": "local", "id": "project"})
        handler.server.board.change_project = Mock(return_value={"projects": []})
        handler.do_POST()
        handler.server.board.change_project.assert_called_once_with(handler.read_body.return_value)
        handler.write_json.assert_called_once_with({"projects": []})
        denied = self.handler("/api/projects", headers={**base, "Origin": "https://outside.example"})
        denied.do_POST()
        denied.write_json.assert_called_once_with({"error": "无效的访问来源"}, 403)


class MediaTests(unittest.TestCase):
    PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aQZkAAAAASUVORK5CYII=")
    MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42" + bytes(range(30))

    def setUp(self):
        '''
        隔离项目、历史、媒体缓存和全部文件操作。SSH 由各用例分别注入。
        '''
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        self.media = MediaStore(self.root / "media")
        with patch("dashboard.discover_hosts", return_value={"local": False, "known-remote": False}):
            self.board = Dashboard(self.root / "state", project_store=ProjectStore(self.root / "codex.json"), media=self.media)
        self.addCleanup(self.board.close)
        self.board.row("local", "thread", cwd=str(self.cwd))
        self.board.row("known-remote", "thread", cwd="/work")
        self.board.update_host("known-remote", state="online")

    def prepare(self, path, *, host="local", download=False):
        '''
        通过测试线程取得媒体票据。
        '''
        return self.media.prepare(self.board, host, "thread", path, download)

    def request(self, url, *, headers=None, body=None, method="GET"):
        '''
        通过真实 HTTP 处理器编码本地测试响应，无需监听端口。
        '''
        instance = Handler.__new__(Handler)
        instance.path, instance.command, instance.request_version = url, method, "HTTP/1.1"
        instance.requestline = f"{method} {url} HTTP/1.1"
        instance.headers, instance.wfile, instance.connection = Message(), BytesIO(), Mock()
        instance.headers["Host"] = (headers or {}).get("Host", "127.0.0.1:4000")
        for key, value in (headers or {}).items():
            if key != "Host":
                instance.headers[key] = value
        if body is not None:
            raw = json.dumps(body).encode()
            instance.rfile = BytesIO(raw)
            instance.headers["Content-Type"] = "application/json"
            instance.headers["Content-Length"] = str(len(raw))
        instance.server = SimpleNamespace(board=self.board, server_port=4000, native=True, token=b"test-token")
        getattr(instance, "do_" + method)()
        head, _, content = instance.wfile.getvalue().partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        return int(lines[0].split()[1]), dict(line.split(": ", 1) for line in lines[1:]), content

    def test_range_suffix_head_and_download_headers(self):
        '''
        原生播放器可读取正常、后缀和无效范围，下载以不可执行的附加文件响应。
        '''
        (self.cwd / "demo.mp4").write_bytes(self.MP4)
        video = self.prepare("demo.mp4")["url"]
        status, headers, raw = self.request(video, headers={"Host": "localhost:4001", "Range": "bytes=8-14"})
        self.assertEqual((status, raw), (206, self.MP4[8:15]))
        self.assertEqual(headers["Content-Range"], f"bytes 8-14/{len(self.MP4)}")
        self.assertEqual(headers["Accept-Ranges"], "bytes")
        self.assertEqual(headers["Content-Type"], "video/mp4")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(self.request(video, headers={"Range": "bytes=-5"})[2], self.MP4[-5:])
        self.assertEqual(self.request(video, headers={"Range": "bytes=2-4"}, method="HEAD")[2], b"")
        for invalid in ("bytes=9-1", "bytes=1000-", "bytes=-0", "bytes=1-3,7-9"):
            status, headers, raw = self.request(video, headers={"Range": invalid})
            self.assertEqual((status, headers["Content-Range"], raw), (416, f"bytes */{len(self.MP4)}", b""))
        (self.cwd / "样本.3mf").write_bytes(b"3mf")
        status, headers, raw = self.request(self.prepare("样本.3mf#L10-L20", download=True)["url"])
        self.assertEqual((status, raw, headers["Content-Type"]), (200, b"3mf", "application/octet-stream"))
        self.assertIn('attachment; filename="__.3mf"', headers["Content-Disposition"])
        self.assertIn("filename*=UTF-8''%E6%A0%B7%E6%9C%AC.3mf", headers["Content-Disposition"])

    def test_path_scope_reference_traversal_and_secret_denial(self):
        '''
        拒绝未引用的外部文件、相邻前缀、编码穿越、符号链接及已引用凭据。
        '''
        outside = self.root / "work-elsewhere"
        outside.mkdir()
        public = outside / "A (1).csv"
        public.write_bytes(b"header,value\n")
        sibling = outside / "other.csv"
        sibling.write_bytes(b"other")
        secret = self.cwd / ".env.local"
        secret.write_text("LOCAL_TEST_SECRET", encoding="utf-8")
        key = self.cwd / "private.key"
        key.write_text("LOCAL_TEST_KEY", encoding="utf-8")
        (self.cwd / "symlink.csv").symlink_to(public)
        (self.cwd / "innocent.txt").symlink_to(secret)
        with self.assertRaises(MediaError) as denied:
            self.prepare(str(public))
        self.assertEqual(denied.exception.status, 403)
        message = f"[public](<{public.as_uri()}#L10-L20>) [secret]({secret})"
        self.board.replace_history("local", "thread", [{"id": "turn", "items": [
            {"id": "a", "type": "agentMessage", "text": message},
        ]}], None, self.board.cursor, False)
        self.assertEqual(self.request(self.prepare(public.as_uri())["url"])[2], b"header,value\n")
        for forbidden in (str(sibling), "../work-elsewhere/other.csv", "x/%2e%2e/other.csv",
                          ".env.local", "innocent.txt", "private.key", "symlink.csv", ".ssh/id_rsa",
                          "file://external.example/work/demo.mp4", ".codex/auth.json", "/etc/hosts"):
            with self.subTest(path=forbidden), self.assertRaises(MediaError) as failure:
                self.prepare(forbidden)
            self.assertEqual(failure.exception.status, 403)
        self.assertEqual(set(referenced_paths("![a](<file:///tmp/example image.png>)")),
                         {"file:///tmp/example image.png"})
        self.assertEqual(list(referenced_paths("Image at `/tmp/example.png with space.png`.")),
                         ["/tmp/example.png with space.png"])

    def test_live_and_historical_images_are_lightweight_and_scoped(self):
        '''
        历史 localImage 和实时 image 走同一安全入口，快照和事件流不携带 Base64。
        '''
        filename = self.root / "source.png"
        filename.write_bytes(self.PNG)
        raw = {"type": "userMessage", "id": "user", "content": [
            {"type": "text", "text": "See attachments"}, {"type": "localImage", "path": str(filename)},
            {"type": "image", "url": "data:image/png;base64," + base64.b64encode(self.PNG).decode()},
            {"type": "image", "fileId": "opaque-id"},
        ]}
        self.board.replace_history("local", "thread", [{"id": "turn", "items": [raw]}], None, self.board.cursor, False)
        self.board.receive("local", {"method": "item/completed", "params": {
            "threadId": "thread", "turnId": "turn", "item": dict(raw, id="user-streamed"),
        }})
        detail = self.board.detail("local", "thread")["view"]["turns"]["turn"]["items"]
        images = detail["user"]["images"]
        self.assertEqual(images, detail["user-streamed"]["images"])
        self.assertNotIn("base64,", json.dumps(detail))
        self.assertNotIn("base64,", json.dumps(list(self.board.events)))
        for item in images[:2]:
            self.assertEqual(self.request(self.prepare(item["path"])["url"])[2], self.PNG)
        self.assertIn("error", images[2])
        self.board.row("local", "other-thread", cwd=str(self.cwd))
        with self.assertRaises(MediaError):
            self.media.prepare(self.board, "local", "other-thread", images[1]["path"])

    def test_mime_validation_private_ticket_and_native_download_handoff(self):
        '''
        SVG 与 HTML 无网页执行入口。宿主外发短地址只允许读取签发文件。
        '''
        (self.cwd / "fake.png").write_bytes(b"<html>Wrong format</html>")
        with self.assertRaises(MediaError) as failure:
            self.prepare("fake.png")
        self.assertEqual(failure.exception.status, 415)
        (self.cwd / "graph.svg").write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>')
        url = self.prepare("graph.svg")["url"]
        status, headers, _ = self.request(url)
        self.assertEqual((status, headers["Content-Type"]), (200, "image/svg+xml"))
        self.assertTrue(headers["Content-Disposition"].startswith("attachment"))
        self.assertIn("sandbox", headers["Content-Security-Policy"])
        self.assertEqual(self.request(url, headers={"Origin": "https://outside.example"})[0], 403)
        self.assertEqual(self.request(url, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("/api/media/content?t=not-a-ticket")[0], 403)
        body = {"host": "local", "id": "thread", "path": "fake.png", "download": True}
        endpoint = "/api/media/prepare"
        self.assertEqual(self.request(endpoint, method="POST", body=body)[0], 401)
        native = {"Host": "localhost:4001", "X-Sidecar-Token": "test-token",
                  "Origin": "plugin://decodex-panel--decodex_panel-4000"}
        status, _, raw = self.request(endpoint, headers=native, method="POST", body=body)
        data = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(data["downloadUrl"], "http://127.0.0.1:4000" + data["url"])
        self.assertNotIn("test-token", data["downloadUrl"])
        self.assertEqual(self.request(data["url"])[1]["Content-Type"], "application/octet-stream")
        self.assertEqual(self.request("/api/state?" + data["url"].split("?")[1])[0], 401)

    def test_remote_cache_hit_revalidation_size_and_offline(self):
        '''
        新鲜副本零 SSH，旧副本按指纹回补。离线副本仍可读取，未命中返回 503。
        '''
        reads = []
        version = [1, 2, len(self.PNG), 10]

        @contextmanager
        def remote(host, request):
            '''
            模拟远端只在指纹改变时发送文件，记录传入的旧指纹。
            '''
            reads.append((host, request["have"]))
            yield tuple(version), BytesIO(self.PNG if version != request["have"] else b"").read, lambda: None

        with patch("media.ssh_file", side_effect=remote):
            for _ in range(2):
                url = self.prepare("still.png", host="known-remote")["url"]
                self.assertEqual(self.request(url)[2], self.PNG)
            self.assertEqual(reads, [("known-remote", None)])
            self.media.validated.clear()
            self.prepare("still.png", host="known-remote")
            self.assertEqual(reads[-1][1], version)
            self.media.validated.clear()
            version[3] += 1
            self.prepare("still.png", host="known-remote")
            self.assertEqual(len(list(self.media.root.glob("*/*.blob"))), 1)
            version[2] = 21 * 1024 * 1024
            with self.assertRaises(MediaError) as failure:
                self.prepare("too-large.png", host="known-remote")
            self.assertEqual(failure.exception.status, 413)
            self.assertEqual(len(list(self.media.root.glob("*/*.blob"))), 1)
            self.board.update_host("known-remote", state="offline")
            self.media.validated.clear()
            self.assertEqual(self.request(self.prepare("still.png", host="known-remote")["url"])[2], self.PNG)
            with self.assertRaises(MediaError) as failure:
                self.prepare("missing.mp4", host="known-remote")
            self.assertEqual(failure.exception.status, 503)
            self.assertEqual(len(reads), 4)
        self.assertFalse(list(self.media.root.glob("*/.media-*.part")))

    def test_bounded_cache_eviction_and_aborted_transfer(self):
        '''
        缓存按访问时间淘汰，大文件截断或传输中止不发布部分内容。
        '''
        self.media.budget = 9
        directory = self.media.root / "known-remote"
        one, two, three = [directory / (name + ".blob") for name in ("a", "b", "c")]
        mime = "application/octet-stream"
        self.media.cache_copy(one, 4, mime, BytesIO(b"aaaa").read)
        self.media.cache_copy(two, 4, mime, BytesIO(b"bbbb").read)
        os.utime(two, ns=(1, 1))
        self.media.cache_copy(three, 4, mime, BytesIO(b"cccc").read)
        self.assertEqual(set(directory.glob("*.blob")), {one, three})
        with self.assertRaises(MediaError):
            self.media.cache_copy(two, 5, mime, BytesIO(b"xx").read)
        self.assertEqual(set(directory.iterdir()), {one, three})

    def test_parallel_views_share_the_same_ssh_transfer(self):
        '''
        两个视图同时打开相同远端文件只传输一次，两个票据读取同一缓存版本。
        '''
        started, release = Event(), Event()
        calls = []

        @contextmanager
        def remote(host, request):
            '''
            模拟未完成的 SSH 传输，直到两个请求已并发提交。
            '''
            calls.append(request["path"])
            started.set()
            if not release.wait(3):
                raise MediaError(503)
            yield (1, 2, len(self.PNG), 3), BytesIO(self.PNG).read, lambda: None

        with patch("media.ssh_file", side_effect=remote), ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.prepare, "shared.png", host="known-remote")
            self.assertTrue(started.wait(2))
            second = pool.submit(self.prepare, "shared.png", host="known-remote")
            try:
                with self.assertRaises(TimeoutError):
                    second.result(timeout=0.05)
            finally:
                release.set()
            for operation in (first, second):
                self.assertEqual(self.request(operation.result(timeout=2)["url"])[2], self.PNG)
        self.assertEqual(calls, ["/work/shared.png"])


class ViewTests(unittest.TestCase):
    def test_notice_layout_keeps_long_commands_inside_their_own_scroller(self):
        '''
        提示区占据独立的 flex 高度，命令块的长行与多行内容留在卡内。
        '''
        css = (PANEL / "style.css").read_text(encoding="utf-8")
        group = re.search(r"#notices\s*\{([^}]+)\}", css)[1]
        block = re.search(r"^\.callout pre\s*\{([^}]+)\}", css, re.M)[1]
        self.assertRegex(group, r"flex-shrink:\s*0\b")
        self.assertIn("max-height:", group)
        self.assertIn("max-height:", block)
        self.assertIn("overflow-y: auto", block)
        self.assertIn("overflow-wrap: anywhere", block)

    def run_view(self, checks):
        '''
        在 Node 中运行实际前端工具函数，避免复制业务逻辑到测试。
        '''
        script = """
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const view = vm.createContext({ assert });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), view);
vm.runInContext(process.argv[2], view);
"""
        subprocess.run(["node", "-e", script, str(PANEL / "webui-view.js"), checks], check=True)

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行额度界面测试")
    def test_quota_window_labels_and_multiple_bucket_markup(self):
        '''
        运行实际额度渲染函数，覆盖动态窗口命名、边界颜色和多桶详情。
        '''
        app = (PANEL / "app.js").read_text(encoding="utf-8")
        functions = app[app.index("let quotaRequest"):app.index("function renderQuota(")]
        self.run_view("const escape = value => String(value).replaceAll('<', '&lt;');\n" + functions + r"""
const five = { windowDurationMins: 300, remainingPercent: 92, resetsAt: 1796888291 };
const week = { windowDurationMins: 10080, remainingPercent: 84 };
assert.equal(quotaWindowName(300), "5 小时额度");
assert.equal(quotaWindowName(10080), "周额度");
assert.equal(quotaWindowName(300, true), "5h");
assert.equal(quotaWindowName(4320), "3 天额度");
assert.equal(quotaWindowName(45), "45 分钟额度");
assert.deepEqual(quotaWindows({ primary: week, secondary: five }), [five, week]);
assert.deepEqual(quotaWindows({ primary: week, secondary: null }), [week]);
assert.equal(quotaLevel(20), "low");
assert.equal(quotaLevel(0), "empty");
const html = quotaDetails({ buckets: {
  codex: { limitId: "codex", primary: week, secondary: five, credits: { balance: "0" } },
  other: { limitId: "other", limitName: "Other", primary: week, credits: { unlimited: true } },
}, planType: "plus", rateLimitResetCredits: { availableCount: 2 } }, "offline");
for (const text of ["离线 · 上次数据", "5 小时额度", "周额度", "Other", "92%", "84%",
                    "重置", "套餐 Plus", "Credits 0", "Credits 无限", "重置券 2 张"])
  assert.ok(html.includes(text), text);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行 Markdown 和媒体界面测试")
    def test_media_rendering_uses_thread_paths_and_loads_only_local_video_automatically(self):
        '''
        运行实际 Markdown 渲染器与媒体控制器，检查文件语义和远端视频惰性加载。
        '''
        script = r'''
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const markdown = require(process.argv[2])({html:false, linkify:false});
const escape = value => String(value).replaceAll("<", "&lt;").replaceAll('"', "&quot;");
const glyph = name => "<svg>" + name + "</svg>";
const view = vm.createContext({ assert, markdown, escape, glyph, AbortController });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), view);
vm.runInContext(`
useThreadMedia(markdown);
const text = "![map](figures/map.png) [Show](clip.mov) [CAD](<file:///tmp/test item.3mf>) [script](./bot.py#L10-L20) file:///tmp/data.csv";
const html = markdown.render(text);
assert.match(html, /data-media="figures\\/map.png" data-kind="image"/);
assert.match(html, /data-media="clip.mov" data-kind="video"/);
assert.match(html, /data-media="file:\\/\\/\\/tmp\\/test%20item.3mf" data-kind="file"/);
assert.match(html, /data-media="bot.py#L10-L20"|data-media=".\\/bot.py#L10-L20"/);
assert.match(html, /data-media="file:\\/\\/\\/tmp\\/data.csv"/);
assert.match(html, /aria-label="下载 CAD"/);
assert.match(markdown.render("Bare /work/model.3mf or " + String.fromCharCode(96) + "/work/sample image.png" + String.fromCharCode(96)), /data-media="\\/work\\/model.3mf"[\\s\\S]*data-media="\\/work\\/sample image.png"/);
assert.doesNotMatch(markdown.render("![alt](https://outside.example/test.png) [nope](file://outside.example/test.png)"), /src=|data-media/);
assert.doesNotMatch(markdown.render("<script>bad</script> [nope](javascript:bad)"), /<script>|href="javascript/);
assert.match(mediaMarkup("attachment.webp", "", true), /data-kind="image"/);
assert.match(mediaMarkup(undefined, "", true, "unavailable"), /media-unavailable/);
const video = { dataset: { media: "clip.webm", label: "Demo", kind: "video" } };
const v = Object.create(ThreadMediaView.prototype);
const observed = [], cards = [];
Object.assign(v, {
  root: { contains: () => true, querySelectorAll: () => [video] },
  slots: new Map(), pending: new Set(),
  visible: { observe: node => observed.push(node), unobserve: () => {} },
  card: (entry, label) => cards.push([entry.host,label]),
});
v.hydrate({host:"known-remote",id:"thread"});
assert.deepEqual(cards, [["known-remote","点击加载播放"]]);
assert.equal(observed.length, 0);
v.hydrate({host:"local",id:"thread"});
assert.equal(observed[0], video);
`, view);
'''
        subprocess.run(["node", "-e", script, str(PANEL / "media-view.js"),
                        str(PANEL / "vendor" / "markdown-it.min.js")], check=True)

    def test_composer_icon_buttons_have_accessible_labels(self):
        '''
        闪电按钮初始禁用，闪电和停止按钮均有可访问标签。
        '''
        markup = (PANEL / "index.html").read_text(encoding="utf-8")
        button = re.search(r'<button id="fast"([^>]*)>(.*?)</button>', markup, re.S)
        self.assertIsNotNone(button)
        self.assertIn('aria-pressed="false"', button[1])
        self.assertIn('data-mode="unavailable"', button[1])
        self.assertIn('aria-label="速度档位尚未确认，暂不可切换"', button[1])
        self.assertIn("disabled", button[1])
        self.assertIn('href="#icon-bolt"', button[2])
        stop = re.search(r'<button id="stop"([^>]*)>(.*?)</button>', markup, re.S)
        self.assertIsNotNone(stop)
        self.assertIn('title="停止当前回合"', stop[1])
        self.assertIn('aria-label="停止"', stop[1])
        self.assertIn('href="#icon-stop"', stop[2])
        self.assertEqual(re.sub("<[^>]+>", "", stop[2]).strip(), "")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行纯前端测试")
    def test_composer_running_label_and_stop_availability(self):
        '''
        运行实际渲染函数，核对空闲与运行态文案，以及停止按钮在拿到回合 ID 后才可用。
        '''
        app = (PANEL / "app.js").read_text(encoding="utf-8")
        self.run_view('''
const state = { connected: true, view: { queue: [] }, fastQueued: new Set() };
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {
    value: "", dataset: {}, setAttribute() {}, querySelector: () => ({}), classList: { toggle() {} },
  });
  return elements.get(id);
};
''' + app[app.index("const FAST_TITLES"):app.index("const MESSAGE_TYPES")]
            + app[app.index("function renderComposer("):app.index("function setTab(")] + '''
const online = { state: "online" };
$("prompt").value = "示例";
renderComposer({}, online);
assert.equal($("sendLabel").textContent, "发送");
assert.equal($("stop").hidden, true);
renderComposer({ status: { type: "active" } }, online);
assert.equal($("sendLabel").textContent, "引导");
assert.equal($("stop").hidden, false);
assert.equal($("stop").disabled, true);
renderComposer({ turnId: "turn" }, online);
assert.equal($("sendLabel").textContent, "引导");
assert.equal($("stop").disabled, false);
const standard = { tierConfirmed: true, tier: "default", fastAvailable: true };
renderComposer(standard, online);
assert.equal($("fast").dataset.mode, "off");
assert.equal($("fast").title, "标准速度 · 点击选择 Fast");
assert.equal($("fast").disabled, false);
renderComposer({ ...standard, tier: "priority" }, online);
assert.equal($("fast").dataset.mode, "thread");
assert.equal($("fast").title, "Fast 已开启 · 点击关闭");
renderComposer({ ...standard, turnId: "a", onceTurn: "a", onceTier: "priority" }, online);
assert.equal($("fast").dataset.mode, "turn");
assert.match($("fast").title, /结束后恢复标准/);
renderComposer(standard, { state: "offline" });
assert.equal($("fast").dataset.mode, "unavailable");
assert.equal($("fast").disabled, true);
assert.equal($("fastControl").title, "主机离线，暂不可切换");
renderComposer({ ...standard, tierConfirmed: false }, online);
assert.equal($("fast").title, "速度档位尚未确认，暂不可切换");
renderComposer({ ...standard, fastAvailable: false }, online);
assert.equal($("fast").disabled, true);
assert.equal($("fast").title, "当前模型暂不支持 Fast");
state.action = "fast";
renderComposer(standard, online);
assert.equal($("fast").dataset.switching, "true");
assert.equal($("fast").disabled, true);
assert.equal($("fast").title, "正在切换速度档位…");
''')

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行纯前端测试")
    def test_fast_menu_toggle_send_and_error(self):
        '''
        执行实际菜单事件、渲染和请求逻辑，核对一次性档位的完整生命周期。
        '''
        markup, app, css = ((PANEL / name).read_text(encoding="utf-8")
                            for name in ("index.html", "app.js", "style.css"))
        menu = markup.split('id="fastOptions"', 1)[1].split('</div>', 1)[0]
        self.assertEqual(re.findall(r'<button[^>]*>([^<]+)</button>', menu), ["常开", "仅一次"])
        self.assertNotIn("<select", menu)
        self.assertIn('<span class="speed-once" aria-hidden="true">1</span>', markup)
        self.assertIn('.speed-button[data-mode="turn"] .speed-once', css)
        self.assertIn('.speed-button[data-switching="true"]', css)
        self.run_view(r"""
const online = {state: "online"};
const standard = {host: "local", id: "a", tier: "default", tierConfirmed: true, fastAvailable: true};
const state = {connected: true, selected: "a", rows: new Map([["a", standard]]),
  hosts: new Map([["local", online]]), drafts: new Map(), fastQueued: new Set(), view: {queue: []}};
const calls = [], elements = new Map();
let resolve, reject;
const $ = id => {
  if (!elements.has(id)) elements.set(id, {
    value: "", dataset: {}, setAttribute() {}, classList: {toggle() {}}, focus() {},
    addEventListener(event, handler) { assert.equal(event, "click"); this.click = handler; },
  });
  return elements.get(id);
};
$("fastOptions").hidden = true;
const render = () => renderComposer(state.rows.get("a"), online);
const paint = () => render();
const json = (path, body) => {
  calls.push({path, body});
  return new Promise((ok, fail) => { resolve = ok; reject = fail; });
};
""" + app[app.index("const FAST_TITLES"):app.index("const MESSAGE_TYPES")]
            + app[app.index("function renderComposer("):app.index("function setTab(")]
            + app[app.index("async function control("):app.index("function resetSidebarPages(")]
            + app[app.index('$("fast").addEventListener'):app.index("wide.addEventListener")] + r"""
(async () => {
  render();
  $("fast").click();
  assert.equal($("fastOptions").hidden, false);
  assert.equal(calls.length, 0);
  $("fast").click();
  assert.equal($("fastOptions").hidden, true);
  $("fast").click();
  $("fastOnce").click();
  assert.equal($("fastOptions").hidden, true);
  assert.equal($("fast").dataset.mode, "turn");
  assert.equal(calls.length, 0);
  $("fast").click();
  assert.equal($("fast").dataset.mode, "off");
  assert.equal($("fastOptions").hidden, true);
  assert.equal(calls.length, 0);

  $("fast").click();
  $("fastOnce").click();
  $("prompt").value = "测试";
  const send = control("send");
  assert.equal(calls.at(-1).body.once, "priority");
  reject(new Error("发送失败"));
  await send;
  assert.equal($("fast").dataset.mode, "turn");
  const retry = control("send");
  assert.equal(calls.at(-1).body.once, "priority");
  state.rows.set("a", {...standard, turnId:"one", onceTurn:"one", onceTier:"priority"});
  resolve({turnId:"one"});
  await retry;
  assert.equal(state.fastQueued.has("a"), false);
  assert.equal($("fast").dataset.mode, "turn");
  $("fast").click();
  assert.equal($("fastOptions").hidden, true);
  assert.equal(calls.length, 2);
  state.rows.set("a", standard);
  render();
  assert.equal($("fast").dataset.mode, "off");

  state.rows.set("a", {...standard, turnId: "two"});
  render();
  $("fast").click();
  assert.equal($("fastOnce").disabled, true);
  assert.equal($("fastOnceOption").title, "空闲发送时可用");
  $("fastOnce").click();
  assert.equal(state.fastQueued.has("a"), false);
  $("fastAlways").click();
  assert.equal($("fastOptions").hidden, true);
  assert.equal(calls.at(-1).path, "/api/control");
  assert.equal(calls.at(-1).body.action, "fast");
  assert.equal(calls.at(-1).body.enabled, true);
  assert.equal($("fast").dataset.switching, "true");
  $("fast").click();
  assert.equal(calls.length, 3);
  resolve({tier:"priority"});
  await Promise.resolve();
  assert.equal(state.notice, "");
  assert.equal($("fast").dataset.mode, "thread");
  $("fast").click();
  assert.equal($("fastOptions").hidden, true);
  assert.equal(calls.at(-1).body.enabled, false);
  reject(new Error("档位更新失败"));
  await Promise.resolve();
  assert.equal($("fast").dataset.mode, "thread");
  assert.equal(state.notice, "档位更新失败");
  assert.equal(state.noticeError, true);
  $("fast").click();
  resolve({tier:"default"});
  await Promise.resolve();
  assert.equal(state.notice, "");
  assert.equal($("fast").dataset.mode, "off");
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行纯前端测试")
    def test_fast_confirmation_and_unified_diff(self):
        '''
        校验真实前端函数的缓存、单回合覆盖、删除文件和 Diff 行号。
        '''
        script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const view = vm.createContext({ assert });
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), view);
vm.runInContext(`
  const online = { state: "online" };
  const confirmed = { tierConfirmed: true, tier: "priority" };
  assert.equal(fastMode({}, online), "off");
  assert.equal(fastMode({ tier: "priority" }, online), "off");
  assert.equal(fastMode(confirmed, { state: "offline" }), "off");
  assert.equal(fastMode(confirmed, online), "thread");
  assert.equal(fastMode({ ...confirmed, turnId: "a", onceTurn: "a", onceTier: "default" }, online), "thread");
  assert.equal(fastMode({ ...confirmed, tier: "default", turnId: "a", onceTurn: "a", onceTier: "priority" }, online), "turn");
  assert.equal(fastMode({ ...confirmed, tier: "default", turnId: "b", onceTurn: "a", onceTier: "priority" }, online), "off");
  const [file] = parseUnifiedDiff(["diff --git a/src/a.js b/src/a.js", "--- a/src/a.js", "+++ b/src/a.js",
     "@@ -8,2 +10,2 @@", "--- content", "+++ content", " same"].join("\\n"));
  assert.equal(file.path, "src/a.js");
  assert.equal(file.added, 1);
  assert.equal(file.removed, 1);
  assert.equal(file.hunks[0].lines[0].old, 8);
  assert.equal(file.hunks[0].lines[2].next, 11);
  const [deleted] = parseUnifiedDiff(["--- a/old.js", "+++ /dev/null", "@@ -1 +0,0 @@", "-old"].join("\\n"));
  assert.equal(deleted.path, "old.js");
`, view);
"""
        subprocess.run(["node", "-e", script, str(PANEL / "webui-view.js")], check=True)

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行纯前端测试")
    def test_sidebar_order_folding_paths_and_duration(self):
        '''
        路径按主机及最长前缀归属，折叠后始终保留运行中线程。
        '''
        self.run_view("""
const rowA = { id:"early", cwd:"/work/repo/sub/src/", host:"local", updatedAt:9, startedAt:2, status:{type:"active"} };
const rowB = { id:"late", cwd:"/work/repo2", host:"local", updatedAt:8, startedAt:4, turnId:"turn" };
const idle = Array.from({length:7}, (_,idx)=>({id:"idle"+idx, updatedAt:30+idx}));
const sorted = sortSidebarThreads([rowB, ...idle, rowA]);
const state = sidebarDefaults();
assert.equal(state.recentLimit, 4);
assert.equal(state.projectLimit, 7);
assert.equal(state.projectOpen.size, 0);
assert.equal(threadPage(sorted,state.recentLimit).visible.map(r=>r.id).join(","), "early,late,idle6,idle5,idle4,idle3");
changeSidebarList(state,"fold-recent");
assert.equal(threadPage(sorted,state.recentCollapsed?0:state.recentLimit).visible.map(r=>r.id).join(","), "early,late");
changeSidebarList(state,"more","recent");
assert.equal(threadPage(sorted,state.recentLimit).remaining,0);
changeSidebarList(state,"more","projects");
assert.equal(state.projectLimit,19);
changeSidebarList(state,"less","projects");
assert.equal(state.projectLimit,7);
changeSidebarList(state,"toggle-project","project");
assert.equal(state.projectOpen.has("project"),true);
changeSidebarList(state,"toggle-project","project");
assert.equal(state.projectOpen.has("project"),false);
const remote = {...rowA,host:"ssh-configured"};
const projects = [
 { id:"broad",host:"local",roots:["/work/repo"],order:0 },
 { id:"narrow",host:"local",roots:["/work/repo/sub//"],order:1 },
 { id:"remote",host:"ssh-configured",roots:["/work/repo/"],order:2 }
];
const assigned = projectAssignments(projects,[rowA,rowB,remote]);
assert.equal(assigned.get(rowA).id,"narrow");
assert.equal(assigned.get(rowB),null);
assert.equal(assigned.get(remote).id,"remote");
assert.equal(duration(null),"");
assert.equal(duration(0),"");
assert.equal(duration(-4),"");
assert.equal(duration(0.2),"1 ms");
assert.equal(duration(998.6),"999 ms");
assert.equal(duration(1000),"1 s");
assert.equal(duration(1499),"1 s");
assert.equal(duration(1500),"2 s");
assert.equal(duration(59_499),"59 s");
assert.equal(duration(59_500),"1m 00s");
assert.equal(duration(61_500),"1m 02s");
assert.equal(duration(119_500),"2m 00s");
assert.equal(threadTime({recencyAt:100,updatedAt:180,activityAt:200}),200);
assert.equal(threadTime({recencyAt:100,updatedAt:180}),180);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行前端渲染测试")
    def test_thread_rows_render_recent_project_labels_and_active_sweep(self):
        '''
        核对项目标签仅出现在最近分区，标题扫光仅用于仍可推进的回合。
        '''
        app = (PANEL / "app.js").read_text(encoding="utf-8")
        prelude = """
const state = {hosts:new Map([["local", {state:"online"}]])};
const keyOf = (host,id)=>host+id;
const titleOf = row=>row.name;
const formatClock = ()=>"01:18";
const escape = value=>String(value);
const indicator = ()=>"";
const projectIcon = marker=>"<svg>"+marker.icon+"</svg>";
"""
        self.run_view(prelude + app[app.index("function threadStatus("):app.index("function labelModel(")]
                      + app[app.index("function threadRow("):app.index("function pager(")] + r"""
const row = {host:"local",id:"thread",name:"Demo"};
const project = {title:"Project Name",marker:{icon:"flask"}};
assert.match(threadRow(row,"recent",project), /<svg>flask<\/svg>[\s\S]*Project Name/);
assert.doesNotMatch(threadRow(row,"project",project), /thread-project/);
assert.doesNotMatch(threadRow(row,"recent",null), /thread-project/);
const active = {...row, status:{type:"active"}};
for (const scope of ["recent", "project"]) {
  assert.match(threadRow(active, scope), /thread-title title-sweep/);
  assert.match(threadRow(active, scope), /data-thread-id="thread"/);
  assert.doesNotMatch(threadRow(active, scope), /class="thread-row"[^>]*\btitle=/);
  assert.match(threadRow({...row, turnId:"turn"}, scope), /thread-title title-sweep/);
  assert.match(threadRow({...active, hasAsync:true}, scope), /thread-title title-sweep/);
  for (const inactive of [row, {...active, archived:true}, {...active, waiting:true},
    {...active, guardian:true}, {...row, lastTurnStatus:"failed"}, {...row, lastTurnStatus:"completed"},
    {...active, status:{type:"active", activeFlags:["waitingOnUserInput"]}}, {...active, host:"remote"}]) {
    assert.doesNotMatch(threadRow(inactive, scope), /title-sweep/);
  }
}
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行标题悬停测试")
    def test_thread_tooltip_uses_raw_id_and_cancels_pending_hover(self):
        '''
        用可控时钟测试真实悬停逻辑，核对 ID、截断标题、边缘定位和离场清理。
        '''
        app = (PANEL / "app.js").read_text(encoding="utf-8")
        self.run_view(r"""
const handlers = new Map(), timers = new Map();
const doc = { addEventListener: (name, callback) => handlers.set(name, callback) };
const document = { ...doc, documentElement: { clientWidth: 360, clientHeight: 400 } };
const window = { addEventListener: (name, callback) => handlers.set(name, callback) };
let serial = 0;
const setTimeout = (callback, delay) => { assert.equal(delay, 600); timers.set(++serial, callback); return serial; };
const clearTimeout = id => timers.delete(id);
const advance = () => { for (const [id, callback] of timers) { timers.delete(id); callback(); } };
const title = {}, code = {};
const tip = { hidden: true, offsetWidth: 190, offsetHeight: 48, clientHeight: 46, scrollHeight: 46, style: {},
  classList: { toggle: (name, on) => { tip.above = on; } },
  querySelector: selector => selector === "code" ? code : title };
const $ = id => { assert.equal(id, "threadTooltip"); return tip; };
const anchor = { dataset: {threadId: 'opaque<&"id'}, textContent: "完整标题", isConnected: true,
  matches: selector => selector === ":hover", closest: selector => selector === "[data-thread-id]" ? anchor : null,
  contains: node => node === anchor, clientWidth: 75, scrollWidth: 180 };
const mouse = { pointerType: "mouse", target: anchor, relatedTarget: null, clientX: 55, clientY: 80 };
""" + app[app.index("let threadTooltipAnchor"):app.index("function updateHTML(")] + r"""
handlers.get("pointerover")(mouse);
handlers.get("pointerover")(mouse);
assert.equal(timers.size, 1);
assert.equal(tip.hidden, true);
handlers.get("pointerout")(mouse);
advance();
assert.equal(tip.hidden, true);
handlers.get("pointerover")(mouse);
handlers.get("pointermove")({ ...mouse, clientX: 346, clientY: 382 });
assert.equal(timers.size, 1);
advance();
assert.equal(tip.hidden, false);
assert.equal(code.textContent, anchor.dataset.threadId);
assert.equal(title.textContent, anchor.textContent);
assert.equal(title.hidden, false);
assert.equal(tip.above, true);
assert.equal(tip.style.left, "143px");
assert.equal(tip.style.top, "321px");
handlers.get("pointermove")(mouse);
assert.equal(tip.above, false);
assert.equal(tip.style.left, "68px");
assert.equal(tip.style.top, "93px");
tip.offsetWidth = 340;
handlers.get("pointermove")({ ...mouse, clientX: 175 });
assert.equal(tip.style.left, "10px");
tip.offsetWidth = 190;
handlers.get("scroll")();
assert.equal(tip.hidden, true);
handlers.get("pointerover")(mouse);
handlers.get("scroll")();
advance();
assert.equal(tip.hidden, true);
tip.scrollHeight = 700;
handlers.get("pointerover")(mouse);
advance();
assert.equal(title.hidden, true);
assert.equal(code.textContent, anchor.dataset.threadId);
handlers.get("click")();
tip.scrollHeight = tip.clientHeight;
anchor.scrollWidth = anchor.clientWidth;
handlers.get("pointerover")(mouse);
advance();
assert.equal(title.hidden, true);
assert.equal(code.textContent, anchor.dataset.threadId);
handlers.get("click")();
handlers.get("pointerover")(mouse);
anchor.isConnected = false;
advance();
assert.equal(tip.hidden, true);
handlers.get("pointerover")({ ...mouse, pointerType: "touch" });
assert.equal(timers.size, 0);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行前端渲染测试")
    def test_stream_scroll_retargets_and_releases_for_manual_scroll(self):
        '''
        用可控帧时钟验证连续追底保留速度，用户滚动后只收掉视觉位移。
        '''
        self.run_view(r"""
let pending, clock = 0;
const requestAnimationFrame = callback => { assert.equal(pending, undefined); pending = callback; return 1; };
const cancelAnimationFrame = () => { pending = undefined; };
const advance = () => { const step = pending; pending = undefined; step(clock += 16); };
const style = { removeProperty(name) { delete this[name]; } };
const content = { scrollTop: 500, scrollHeight: 1000, clientHeight: 500,
  querySelector: () => ({style}) };
const manual = [];
const scroll = new StreamScroll(content, upward => { manual.push(upward); scroll.stop(); });
content.scrollHeight += 26;
scroll.keepFollowing();
advance();
const speed = scroll.velocity;
assert(content.scrollTop > 500 && content.scrollTop < 526);
content.scrollHeight += 30;
scroll.keepFollowing();
assert.equal(scroll.velocity, speed);
let peak = 0, previous = content.scrollTop;
for (let i = 0; i < 60 && pending; i++) {
  advance();
  assert(content.scrollTop >= previous && content.scrollTop <= 556);
  previous = content.scrollTop;
  peak = Math.max(peak, -scroll.offset);
}
assert(peak > 4 && peak <= 7);
assert.equal(content.scrollTop, 556);
assert.equal(style.transform, undefined);
assert.deepEqual(manual, []);
content.scrollHeight += 60;
scroll.keepFollowing();
for (let i = 0; i < 28 && scroll.offset > -2; i++) advance();
assert(scroll.offset < -2);
content.scrollTop -= 80;
scroll.observeScroll();
const manualTop = content.scrollTop;
assert.deepEqual(manual, [true]);
assert.equal(scroll.target, null);
while (pending) advance();
assert.equal(content.scrollTop, manualTop);
assert.equal(style.transform, undefined);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行前端渲染测试")
    def test_stream_offsets_skip_existing_text_and_mark_only_rendered_suffix(self):
        '''
        验证文本跨 Markdown 节点时的后缀位置，以及语法重解析时的安全退化。
        '''
        self.run_view("""
const NodeFilter = {SHOW_TEXT: 4};
const document = {createTreeWalker(source) {
  const iterator = source.nodes.values();
  return {nextNode() { this.currentNode = iterator.next().value; return this.currentNode; }};
}};
const block = (...values) => ({textContent: values.join(""), nodes: values.map(data => ({length:data.length}))});
const desired = block("Stable", " text more", "\\nNew paragraph");
const offsets = streamOffsets(desired, "Stable text\\n");
assert.equal(offsets.has(desired.nodes[0]), false);
assert.equal(offsets.get(desired.nodes[1]), 5);
assert.equal(offsets.get(desired.nodes[2]), 0);
const changed = streamOffsets(desired, "**Stable text\\n");
assert.equal(desired.nodes.some(node => changed.has(node)), false);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行前端渲染测试")
    def test_current_turn_bar_lives_outside_the_scroller(self):
        '''
        活跃回合使用独立固定栏，文本增量不重复写时间，回合结束恢复历史分割线。
        '''
        html = (PANEL / "index.html").read_text(encoding="utf-8")
        self.assertRegex(html, r'id="content"[^>]*></div>\s*<button id="jump"[\s\S]*?</button>\s*</div>\s*<div id="currentTurn" hidden>')
        app = (PANEL / "app.js").read_text(encoding="utf-8")
        self.run_view("""
const bar = {hidden: true};
let stampWrites = 0, stampText = "";
const stamp = {get textContent() { return stampText; }, set textContent(value) { stampWrites++; stampText = value; }};
const $ = id => ({currentTurn: bar, currentTurnTime: stamp})[id];
const escape = String, formatClock = value => value === 1 ? "13:37" : "";
const MESSAGE_TYPES = new Set(["agentMessage"]);
const liveItems = new WeakSet();
const renderMessage = item => item.text;
""" + app[app.index("function isLiveItem("):app.index("function renderStream(")] + """
const message = {type: "agentMessage", text: "连续输出"};
const active = {status: "inProgress", startedAt: 1, items: [message]};
assert.equal(renderCurrentTurn(active), true);
assert.equal(bar.hidden, false);
assert.equal(stampText, "13:37");
assert.equal(turnHTML(active), "连续输出");
message.text += "更多";
assert.equal(renderCurrentTurn(active), false);
assert.equal(stampWrites, 1);
assert.equal(turnHTML(active), "连续输出更多");
assert.equal(renderCurrentTurn(), true);
assert.equal(bar.hidden, true);
assert.match(turnHTML({...active, status: "completed", durationMs: 4000}), /turn-meta.*已完成.*13:37 · 4 s/);
assert.equal(renderCurrentTurn({status: "inProgress"}), true);
assert.equal(stampText, "");
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js 用于执行前端渲染测试")
    def test_encrypted_reasoning_is_omitted_from_activity_groups(self):
        '''
        加密或空摘要不产生可展开项，工具、可读思考和回合用时统一取整。
        '''
        app = (PANEL / "app.js").read_text(encoding="utf-8")
        self.run_view("""
const state = {open:new Set()};
const escape = String, safeMarkdown = String, glyph = ()=>"", formatClock = ()=>"";
const MESSAGE_TYPES = new Set();
const liveItems = new WeakSet();
""" + app[app.index("function renderActivity("):app.index("function renderStream(")] + """
const empty = {id:"a",type:"reasoning",summary:["  "],content:[],encryptedContent:"secret"};
const tool = {id:"b",type:"commandExecution",command:"check",output:"ok",durationMs:1500};
const history = {id:"c",type:"reasoning",summary:[],content:["readable"],startedAtMs:4000,completedAtMs:7499};
const html = items => turnHTML({id:"turn",items,durationMs:59_500});
assert.doesNotMatch(html([empty]), /details|secret|没有可显示的输出/);
assert.doesNotMatch(html([empty,tool]), /activity-group|思考摘要/);
assert.match(html([empty,tool]), /check/);
assert.match(html([history]), /readable/);
assert.match(html([tool]), /item-stat numeric">2 s</);
assert.match(html([history]), /item-stat numeric">3 s</);
assert.match(html([]), /numeric">1m 00s</);
liveItems.add(history);
const active = {id:"turn", status:"inProgress", items:[history]};
assert.match(turnHTML(active), /data-stream-text/);
assert.doesNotMatch(turnHTML({...active, status:"completed"}), /data-stream-text/);
assert.doesNotMatch(turnHTML({...active, items:[{...history}]}), /data-stream-text/);
""")


if __name__ == "__main__":
    unittest.main()
