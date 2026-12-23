"""Unit tests for P0 auto_wake continuation loop and P1 sidecar --as-user IPC proxy."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import AioHTTPTestCase

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_SIDECAR_DIR = _PLUGIN_ROOT / "sidecars" / "qq-bridge"
if str(_SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(_SIDECAR_DIR))

import main as bridge_main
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


class TestAutoWakeContinuation(unittest.IsolatedAsyncioTestCase):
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
            max_auto_wakes=2,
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

    async def test_auto_wake_defaults_off_and_preserves_flag_when_none(self) -> None:
        t1 = self.store.watch_task("task-default-off", qq_key="c2c:u1")
        self.assertEqual(t1["auto_wake"], 0)

        t2 = self.store.watch_task("task-wake-on", qq_key="c2c:u1", auto_wake=True)
        self.assertEqual(t2["auto_wake"], 1)

        t2_re = self.store.watch_task("task-wake-on", qq_key="c2c:u1", auto_wake=None)
        self.assertEqual(t2_re["auto_wake"], 1)

    async def test_silent_auto_wake_idle_master_and_failed_child(self) -> None:
        self.store.watch_task(
            "child-ok",
            qq_key="c2c:u1",
            workspace_name="Backend",
            title="Build API",
            auto_wake=True,
        )
        delivered = await self.coord.handle_hook_stop("child-ok", "API 单元测试全部通过。")
        self.assertTrue(delivered)
        # Option 2A: no separate child push card to QQ
        self.assertEqual(self.replies, [])
        self.assertEqual(len(self.agy.sent), 1)
        self.assertEqual(self.agy.sent[0][0], "primary-conv-1")
        self.assertIn("跨工作区任务自动唤醒", self.agy.sent[0][1])
        self.assertIn("1/2", self.agy.sent[0][1])
        self.assertIn("API 单元测试全部通过", self.agy.sent[0][1])
        self.assertEqual(self.store.get_session("c2c:u1")["auto_wake_streak"], 1)

        # Complete master turn -> child #2 fails -> still wakes master (Option 3A)
        await self.coord.handle_hook_stop("primary-conv-1", "阶段一已完成。")
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(self.replies[0][2], "阶段一已完成。")

        self.store.watch_task(
            "child-fail",
            qq_key="c2c:u1",
            workspace_name="Frontend",
            title="Build UI",
            auto_wake=True,
        )
        delivered_fail = await self.coord.handle_hook_stop("child-fail", "", error="npm build failed")
        self.assertTrue(delivered_fail)
        self.assertEqual(len(self.replies), 1)  # still silent, no extra card
        self.assertEqual(len(self.agy.sent), 2)
        self.assertIn("2/2", self.agy.sent[1][1])
        self.assertIn("异常", self.agy.sent[1][1])
        self.assertIn("npm build failed", self.agy.sent[1][1])
        self.assertEqual(self.store.get_session("c2c:u1")["auto_wake_streak"], 2)

        # Complete master turn -> 3rd task hits circuit breaker (max_auto_wakes=2)
        await self.coord.handle_hook_stop("primary-conv-1", "已记录构建报错。")
        self.store.watch_task(
            "child-breaker",
            qq_key="c2c:u1",
            workspace_name="Docs",
            title="Update README",
            auto_wake=True,
        )
        await self.coord.handle_hook_stop("child-breaker", "README 已更新。")
        self.assertEqual(len(self.agy.sent), 2)  # NOT woken
        self.assertIn("自动续跑已熔断", self.replies[-1][2])
        self.assertEqual(len(self.store.get_handoff_notes("c2c:u1")), 1)

        # Real user message resets streak
        await self.coord.handle_incoming_message("c2c", "u1", "u1", "继续推进", "m-user-reset")
        self.assertEqual(self.store.get_session("c2c:u1")["auto_wake_streak"], 0)

    async def test_auto_wake_queues_when_master_busy(self) -> None:
        self.store.set_busy("c2c:u1", True)
        self.store.watch_task(
            "child-busy",
            qq_key="c2c:u1",
            workspace_name="Worker",
            title="Long Job",
            auto_wake=True,
        )
        await self.coord.handle_hook_stop("child-busy", "后台任务已完毕。")
        self.assertEqual(self.replies, [])
        self.assertEqual(len(self.agy.sent), 0)

        # Finishing current master turn should dequeue and dispatch the auto-wake message
        await self.coord.handle_hook_stop("primary-conv-1", "当前轮次完成。")
        self.assertEqual(len(self.replies), 1)
        self.assertEqual(len(self.agy.sent), 1)
        self.assertEqual(self.agy.sent[0][0], "primary-conv-1")
        self.assertIn("后台任务已完毕", self.agy.sent[0][1])

    async def test_auto_wake_skipped_when_attached_or_unbound(self) -> None:
        # Attached mode skips wake and falls back to QQ push + handoff_notes
        self.store.attach_conversation("c2c:u1", "c2c", "u1", "att-conv", self._tmp.name, "Direct")
        self.store.watch_task(
            "child-while-attached",
            qq_key="c2c:u1",
            workspace_name="OtherWS",
            title="Other Task",
            auto_wake=True,
        )
        await self.coord.handle_hook_stop("child-while-attached", "其他任务完成。")
        self.assertEqual(len(self.agy.sent), 0)
        self.assertEqual(len(self.replies), 1)
        self.assertIn("跨工作区任务完成", self.replies[0][2])
        self.assertEqual(len(self.store.get_handoff_notes("c2c:u1")), 1)

        # Unbound master session also skips wake and falls back
        self.store.clear_conversation("c2c:u1")
        self.store.watch_task(
            "child-unbound",
            qq_key="c2c:u1",
            workspace_name="OtherWS",
            title="Unbound Task",
            auto_wake=True,
        )
        await self.coord.handle_hook_stop("child-unbound", "未绑定兜底。")
        self.assertEqual(len(self.agy.sent), 0)
        self.assertIn("跨工作区任务完成", self.replies[-1][2])


class TestSendConvIpcProxy(AioHTTPTestCase):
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
        return bridge_main.create_ipc_app(self.coord, token="secret-tok", data_dir=Path(self._tmp.name))

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.coord.shutdown()
        self._tmp.cleanup()

    async def test_send_conv_requires_token_and_proxies_successfully(self) -> None:
        unauth = await self.client.post(
            "/api/convs/send",
            json={"conversation_id": "c1", "content": "hi"},
        )
        self.assertEqual(unauth.status, 401)

        ok_resp = await self.client.post(
            "/api/convs/send",
            headers={"X-Bridge-Token": "secret-tok"},
            json={
                "conversation_id": "cross-conv-1",
                "content": "please continue",
                "title": "Cross Task",
                "qq_key": "c2c:u1",
                "auto_wake": True,
            },
        )
        self.assertEqual(ok_resp.status, 200)
        body = await ok_resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["via"], "sidecar_ipc")
        self.assertTrue(body["as_user"])
        self.assertTrue(body["watched"])
        self.assertEqual(self.agy.sent, [("cross-conv-1", "please continue", "")])
        task = self.store.get_watched_task("cross-conv-1")
        self.assertIsNotNone(task)
        self.assertEqual(task["auto_wake"], 1)

    async def test_send_conv_maps_permission_denied_to_403(self) -> None:
        self.agy.send_error = AgyClientError(
            "PermissionDenied: source project_id does not match target project_id"
        )
        resp = await self.client.post(
            "/api/convs/send",
            headers={"X-Bridge-Token": "secret-tok"},
            json={"conversation_id": "cross-conv-2", "content": "hi"},
        )
        self.assertEqual(resp.status, 403)
        body = await resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error_code"], "cross_project_denied")


class TestWorkspaceManagerCrossProjectFallback(unittest.TestCase):
    def test_send_conversation_uses_sidecar_proxy_on_permission_denied(self) -> None:
        perm_err = wm.WorkspaceManagerError(
            "agentapi send-message failed: PermissionDenied: source project_id does not match target project_id"
        )
        with (
            mock.patch.object(wm, "_run_agentapi_sync", side_effect=perm_err),
            mock.patch.object(
                wm,
                "notify_bridge_send_conversation",
                return_value={"ok": True, "via": "sidecar_ipc", "watched": True, "task_id": 12},
            ) as mock_proxy,
        ):
            res = wm.send_conversation_message(
                "cross-cid",
                "continue",
                qq_key="c2c:u1",
                auto_wake=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["via"], "sidecar_ipc")
            self.assertTrue(res["as_user"])
            self.assertEqual(res["task_id"], 12)
            mock_proxy.assert_called_once()

    def test_send_conversation_returns_structured_error_when_proxy_fails(self) -> None:
        perm_err = wm.WorkspaceManagerError(
            "PermissionDenied: source project_id does not match target project_id"
        )
        with (
            mock.patch.object(wm, "_run_agentapi_sync", side_effect=perm_err),
            mock.patch.object(
                wm,
                "notify_bridge_send_conversation",
                return_value={"ok": False, "error_code": "cross_project_denied", "error": "still denied"},
            ),
        ):
            res = wm.send_conversation_message("cross-cid", "continue")
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "cross_project_denied")
            self.assertIn("sidecar_proxy_error", res)


if __name__ == "__main__":
    unittest.main()
