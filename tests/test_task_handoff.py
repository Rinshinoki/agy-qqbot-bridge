"""Unit tests for v0.9.0 cross-workspace task handoff, watched_tasks, and /attach-/detach."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_SIDECAR_DIR = _PLUGIN_ROOT / "sidecars" / "qq-bridge"
_HOOKS_DIR = _PLUGIN_ROOT / "hooks"
for _p in (str(_SIDECAR_DIR), str(_HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import main as bridge_main
import on_stop
import workspace_manager as wm
from agy_client import AgyClientError
from store import BridgeStore


class _FakeAgy:
    def __init__(self, *, default_model: str = "gemini-4-hydrogen-low") -> None:
        self.default_model = default_model
        self.created: list[tuple[str, str, str]] = []
        self.sent: list[tuple[str, str, str]] = []
        self.send_error: Exception | None = None
        self._counter = 0

    async def new_conversation(self, content: str, workspace: str = "", model: str = "") -> str:
        self._counter += 1
        cid = f"conv-new-{self._counter}"
        self.created.append((content, workspace, model))
        return cid

    async def send_message(self, conv_id: str, content: str, model: str = "") -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((conv_id, content, model))


class TestStoreAndStopHookWatchedTasks(unittest.TestCase):
    def test_legacy_db_migration_and_watched_task_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "bridge.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE sessions (
                    qq_key TEXT PRIMARY KEY,
                    chat_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    conversation_id TEXT,
                    workspace_path TEXT NOT NULL DEFAULT '',
                    last_msg_id TEXT,
                    msg_seq INTEGER NOT NULL DEFAULT 1,
                    busy INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

            store = BridgeStore(db_path)
            store.upsert_session(
                qq_key="c2c:u1",
                chat_type="c2c",
                target_id="u1",
                conversation_id="primary-conv-1",
                workspace_path=tmp,
                last_msg_id="m1",
            )
            task = store.watch_task(
                "task-conv-abcd1234",
                qq_key="c2c:u1",
                workspace_path=tmp,
                workspace_name="DemoProj",
                title="Refactor API",
            )
            self.assertEqual(task["status"], "running")
            self.assertTrue(store.is_conversation_tracked("primary-conv-1"))
            self.assertTrue(store.is_conversation_tracked("task-conv-abcd1234"))
            self.assertTrue(on_stop._is_conversation_tracked(db_path, "task-conv-abcd1234"))

            by_num = store.get_watched_task_by_ref(f"#{task['id']}")
            self.assertIsNotNone(by_num)
            self.assertEqual(by_num["conversation_id"], "task-conv-abcd1234")
            by_prefix = store.get_watched_task_by_ref("task-conv")
            self.assertIsNotNone(by_prefix)
            self.assertEqual(by_prefix["id"], task["id"])

            store.complete_watched_task("task-conv-abcd1234", status="completed", summary="Done!")
            self.assertFalse(store.is_conversation_tracked("task-conv-abcd1234"))
            self.assertFalse(on_stop._is_conversation_tracked(db_path, "task-conv-abcd1234"))

            store.attach_conversation(
                "c2c:u1",
                "c2c",
                "u1",
                "attached-conv-9999",
                workspace_path=tmp,
                title="Attached Task",
            )
            self.assertTrue(on_stop._is_conversation_tracked(db_path, "attached-conv-9999"))
            sess = store.get_session("c2c:u1")
            self.assertEqual(sess["conversation_id"], "primary-conv-1")
            self.assertEqual(sess["attached_conversation_id"], "attached-conv-9999")

            store.detach_conversation("c2c:u1")
            sess_after = store.get_session("c2c:u1")
            self.assertIsNone(sess_after["attached_conversation_id"])
            self.assertEqual(sess_after["conversation_id"], "primary-conv-1")


class TestTaskHandoffAndAttachFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "bridge.db"
        self.store = BridgeStore(self.db_path)
        self.agy = _FakeAgy()
        self.replies: list[tuple[str, str, str, str, int]] = []

        async def _send(chat_type: str, target_id: str, content: str, msg_id: str, msg_seq: int) -> None:
            self.replies.append((chat_type, target_id, content, msg_id, msg_seq))

        self.coord = bridge_main.BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"u1"},
            default_workspace=self._tmp.name,
            send_reply_fn=_send,
            data_dir=Path(self._tmp.name),
            progress_hint_seconds=0,
            task_timeout_seconds=0,
        )
        self.store.upsert_session(
            qq_key="c2c:u1",
            chat_type="c2c",
            target_id="u1",
            conversation_id="primary-conv-1",
            workspace_path=self._tmp.name,
            last_msg_id="m-init",
            busy=0,
        )

    async def asyncTearDown(self) -> None:
        self.coord.shutdown()
        self._tmp.cleanup()

    async def test_watched_task_dual_handoff_and_lazy_injection(self) -> None:
        task = self.store.watch_task(
            "ext-task-11112222",
            qq_key="",
            workspace_path=self._tmp.name,
            workspace_name="BackendApp",
            title="Implement OAuth",
            auto_relay=True,
        )

        delivered = await self.coord.handle_hook_stop(
            "ext-task-11112222",
            "OAuth 登录与单测已全部通过。",
        )
        self.assertTrue(delivered)
        self.assertEqual(len(self.replies), 1)
        self.assertIn(f"#{task['id']}", self.replies[0][2])
        self.assertIn("BackendApp", self.replies[0][2])
        self.assertIn("OAuth 登录与单测已全部通过", self.replies[0][2])

        notes = self.store.get_handoff_notes("c2c:u1")
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["conversation_id"], "ext-task-11112222")
        self.assertEqual(self.store.get_session("c2c:u1")["busy"], 0)

        await self.coord.handle_incoming_message("c2c", "u1", "u1", "下一步做什么？", "m2")
        self.assertEqual(len(self.agy.sent), 1)
        sent_cid, sent_content, _ = self.agy.sent[0]
        self.assertEqual(sent_cid, "primary-conv-1")
        self.assertIn("跨工作区任务自动交接记录", sent_content)
        self.assertIn("Implement OAuth", sent_content)
        self.assertIn("下一步做什么？", sent_content)
        self.assertEqual(self.store.get_handoff_notes("c2c:u1"), [])

    async def test_tasks_attach_direct_chat_and_detach_commands(self) -> None:
        task = self.store.watch_task(
            "ext-task-aaaa9999",
            qq_key="c2c:u1",
            workspace_path=self._tmp.name,
            workspace_name="WebApp",
            title="Fix CSS",
            status="completed",
        )

        await self.coord.handle_incoming_message("c2c", "u1", "u1", "/tasks", "m10")
        self.assertIn("Fix CSS", self.replies[-1][2])
        self.assertIn(f"#{task['id']}", self.replies[-1][2])

        await self.coord.handle_incoming_message("c2c", "u1", "u1", f"/attach {task['id']}", "m11")
        self.assertIn("已切入直连跟进模式", self.replies[-1][2])

        # /compact is blocked while attached
        await self.coord.handle_incoming_message("c2c", "u1", "u1", "/compact", "m12")
        self.assertIn("请先发送 /detach", self.replies[-1][2])

        # Message routes directly to attached task conversation
        await self.coord.handle_incoming_message("c2c", "u1", "u1", "再微调一下边距", "m13")
        self.assertEqual(self.agy.sent[-1][0], "ext-task-aaaa9999")
        self.assertEqual(self.agy.sent[-1][1], "再微调一下边距")

        # Stop hook for attached conversation replies directly without duplicating handoff notes
        delivered = await self.coord.handle_hook_stop("ext-task-aaaa9999", "已把边距改成 12px。")
        self.assertTrue(delivered)
        self.assertEqual(self.replies[-1][2], "已把边距改成 12px。")
        self.assertEqual(self.store.get_handoff_notes("c2c:u1"), [])

        # Detach restores primary session
        await self.coord.handle_incoming_message("c2c", "u1", "u1", "/detach", "m14")
        self.assertIn("已退出直连跟进", self.replies[-1][2])
        self.assertIn("primary-conv-1", self.replies[-1][2])

        # Unwatch removes task
        await self.coord.handle_incoming_message("c2c", "u1", "u1", f"/unwatch {task['id']}", "m15")
        self.assertIn("已取消跟进任务", self.replies[-1][2])
        self.assertEqual(self.store.list_watched_tasks(), [])

    async def test_attached_not_found_auto_detaches(self) -> None:
        self.store.attach_conversation(
            "c2c:u1",
            "c2c",
            "u1",
            "deleted-task-conv",
            workspace_path=self._tmp.name,
            title="Deleted Task",
        )
        self.agy.send_error = AgyClientError("rpc error: code = NotFound desc = trajectory not found")
        await self.coord.handle_incoming_message("c2c", "u1", "u1", "还在吗？", "m20")
        self.assertIn("已自动为你切回原 QQbot 主控会话", self.replies[-1][2])
        sess = self.store.get_session("c2c:u1")
        self.assertIsNone(sess["attached_conversation_id"])
        self.assertEqual(sess["conversation_id"], "primary-conv-1")


class TestTaskIpcEndpoints(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BridgeStore(Path(self._tmp.name) / "bridge.db")
        self.agy = _FakeAgy()
        self.coord = bridge_main.BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"u1"},
            default_workspace=self._tmp.name,
            data_dir=Path(self._tmp.name),
            progress_hint_seconds=0,
            task_timeout_seconds=0,
        )
        self.store.upsert_session("c2c:u1", "c2c", "u1", "primary-1", self._tmp.name, "m1")
        self.store.attach_conversation("c2c:u1", "c2c", "u1", "att-1", self._tmp.name, "Task A")
        return bridge_main.create_ipc_app(self.coord, token="secret-tok", data_dir=Path(self._tmp.name))

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.coord.shutdown()
        self._tmp.cleanup()

    async def test_tasks_watch_list_unwatch_and_detach_endpoints(self) -> None:
        auth = {"X-Bridge-Token": "secret-tok"}
        resp = await self.client.post(
            "/api/tasks/watch",
            headers=auth,
            json={
                "conversation_id": "conv-ipc-1",
                "workspace_name": "ProjX",
                "title": "Build CLI",
                "qq_key": "c2c:u1",
            },
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        tid = body["task"]["id"]

        list_resp = await self.client.get("/api/tasks", headers=auth)
        self.assertEqual(list_resp.status, 200)
        list_body = await list_resp.json()
        self.assertEqual(len(list_body["tasks"]), 1)

        status_resp = await self.client.get("/api/status", headers=auth)
        status_body = await status_resp.json()
        self.assertEqual(status_body["version"], "1.0.0")
        self.assertEqual(len(status_body["watched_tasks"]), 1)

        detach_resp = await self.client.post(
            "/api/sessions/detach", headers=auth, json={"qq_key": "c2c:u1"}
        )
        self.assertEqual(detach_resp.status, 200)
        self.assertIsNone(self.store.get_session("c2c:u1")["attached_conversation_id"])

        unwatch_resp = await self.client.post(
            "/api/tasks/unwatch", headers=auth, json={"ref": str(tid)}
        )
        self.assertEqual(unwatch_resp.status, 200)
        self.assertEqual(self.store.list_watched_tasks(), [])


class TestWorkspaceManagerAutoWatch(unittest.TestCase):
    def test_create_and_send_call_watch_hook_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(wm, "_ls_connection_info", return_value=("", "")),
                mock.patch.object(
                    wm,
                    "_run_agentapi_sync",
                    return_value=("Conversation ID: conv-auto-watch-1\n", ""),
                ),
                mock.patch.object(
                    wm,
                    "notify_bridge_watch_task",
                    return_value={"ok": True, "task": {"id": 7}},
                ) as mock_watch,
            ):
                res = wm.create_conversation(tmp, prompt="Run checks", title="Checks")
                self.assertTrue(res["ok"])
                self.assertTrue(res["watched"])
                self.assertEqual(res["task_id"], 7)
                mock_watch.assert_called_once()

            with (
                mock.patch.object(wm, "_run_agentapi_sync", return_value=("ok", "")),
                mock.patch.object(
                    wm,
                    "notify_bridge_watch_task",
                    return_value={"ok": True, "task": {"id": 7}},
                ) as mock_watch_send,
            ):
                res2 = wm.send_conversation_message("conv-auto-watch-1", "Continue")
                self.assertTrue(res2["watched"])
                mock_watch_send.assert_called_once()

                res3 = wm.send_conversation_message("conv-auto-watch-1", "Quiet", watch=False)
                self.assertFalse(res3["watched"])
                self.assertEqual(mock_watch_send.call_count, 1)


if __name__ == "__main__":
    unittest.main()
