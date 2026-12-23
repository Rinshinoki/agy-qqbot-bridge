"""Unit tests for P1-1 slash commands (/help, /status, /cd, /clear, /unlock)."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO_ROOT / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

from main import BRIDGE_VERSION, BridgeCoordinator  # noqa: E402
from store import BridgeStore  # noqa: E402


class TestSlashCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.default_ws = self.root / "default_ws"
        self.default_ws.mkdir(parents=True, exist_ok=True)
        self.store = BridgeStore(db_path=self.root / "bridge.db")
        self.agy = MagicMock()
        self.agy.new_conversation = AsyncMock(return_value="conv-new-1")
        self.agy.send_message = AsyncMock(return_value=None)
        self.sent_replies: list[tuple[str, str, str, str, int]] = []

        async def record_reply(
            chat_type: str,
            target_id: str,
            content: str,
            msg_id: str,
            msg_seq: int,
        ) -> None:
            self.sent_replies.append((chat_type, target_id, content, msg_id, msg_seq))

        self.coordinator = BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"user-ok"},
            default_workspace=str(self.default_ws),
            send_reply_fn=record_reply,
            bridge_logger=logging.getLogger("test_slash_commands"),
            proxy_url="http://alice:secret@127.0.0.1:7892",
        )

    async def asyncTearDown(self) -> None:
        self._tmpdir.cleanup()

    async def test_help_and_aliases(self) -> None:
        for cmd in ("/help", "/HELP", "/h", "/?"):
            await self.coordinator.handle_incoming_message(
                chat_type="c2c",
                target_id="user-ok",
                author_openid="user-ok",
                content=cmd,
                msg_id=f"m-{cmd}",
            )
            reply = self.sent_replies[-1][2]
            for expected in ("/help", "/ping", "/status", "/cd", "/clear", "/unlock", "/new"):
                self.assertIn(expected, reply)
        self.agy.new_conversation.assert_not_awaited()

    async def test_status_before_and_after_session_and_direct_proxy(self) -> None:
        # Before session exists
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/STATUS",
            msg_id="m-st-1",
        )
        reply_before = self.sent_replies[-1][2]
        self.assertIn(BRIDGE_VERSION, reply_before)
        self.assertIn(str(self.default_ws), reply_before)
        self.assertIn("未绑定", reply_before)
        self.assertIn("空闲", reply_before)
        self.assertIn("0", reply_before)
        self.assertIn("http://***@127.0.0.1:7892", reply_before)
        self.assertNotIn("secret", reply_before)
        self.assertIsNone(self.store.get_session("c2c:user-ok"))

        # Seed active busy session with 2 queued items
        custom_ws = self.root / "proj_a"
        custom_ws.mkdir()
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="conv-abc",
            workspace_path=str(custom_ws),
            last_msg_id="m-0",
            busy=1,
        )
        self.coordinator._get_queue("c2c:user-ok").extend([("q1", "m-q1"), ("q2", "m-q2")])
        self.coordinator.proxy_url = ""

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/status",
            msg_id="m-st-2",
        )
        reply_after = self.sent_replies[-1][2]
        self.assertIn(str(custom_ws), reply_after)
        self.assertIn("conv-abc", reply_after)
        self.assertIn("忙碌", reply_after)
        self.assertIn("2", reply_after)
        self.assertIn("直连", reply_after)

    async def test_cd_usage_and_validation_errors(self) -> None:
        # /cd without argument (no session yet -> shows default_workspace)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/cd",
            msg_id="m-cd-usage",
        )
        usage_reply = self.sent_replies[-1][2]
        self.assertIn(str(self.default_ws), usage_reply)
        self.assertIn("/cd <本地目录路径>", usage_reply)

        # Seed existing session so we can assert errors do NOT mutate workspace or conv_id
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="conv-keep",
            workspace_path=str(self.default_ws),
            last_msg_id="m-init",
            busy=0,
        )

        missing_dir = self.root / "does_not_exist"
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content=f"/cd {missing_dir}",
            msg_id="m-cd-missing",
        )
        self.assertIn("目录不存在", self.sent_replies[-1][2])
        self.assertIn(str(missing_dir), self.sent_replies[-1][2])
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["workspace_path"], str(self.default_ws))
        self.assertEqual(sess["conversation_id"], "conv-keep")

        a_file = self.root / "not_a_dir.txt"
        a_file.write_text("hello", encoding="utf-8")
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content=f'/cd "{a_file}"',
            msg_id="m-cd-file",
        )
        self.assertIn("路径不是目录", self.sent_replies[-1][2])
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["workspace_path"], str(self.default_ws))
        self.assertEqual(sess["conversation_id"], "conv-keep")

    async def test_cd_success_resets_session_and_routes_next_message(self) -> None:
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="conv-old",
            workspace_path=str(self.default_ws),
            last_msg_id="m-old",
            busy=1,
        )
        self.coordinator._get_queue("c2c:user-ok").append(("stale task", "m-stale"))

        target_ws = self.root / "dir with spaces"
        target_ws.mkdir()

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content=f'/CD "{target_ws}"',
            msg_id="m-cd-ok",
        )
        reply = self.sent_replies[-1][2]
        self.assertIn(str(target_ws), reply)
        self.assertEqual(self.sent_replies[-1][4], 1)

        sess = self.store.get_session("c2c:user-ok")
        self.assertIsNotNone(sess)
        self.assertEqual(sess["workspace_path"], str(target_ws))
        self.assertIsNone(sess["conversation_id"])
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(self.coordinator.get_queue_size("c2c:user-ok"), 0)

        # Next normal message must start a new conversation in target_ws
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="inspect new workspace",
            msg_id="m-next",
        )
        self.agy.new_conversation.assert_awaited_once_with(
            "inspect new workspace", str(target_ws)
        )
        self.agy.send_message.assert_not_awaited()

    async def test_cd_expands_env_vars(self) -> None:
        env_ws = self.root / "env_ws"
        env_ws.mkdir()
        env_key = "AGY_TEST_CD_TARGET"
        old_val = os.environ.get(env_key)
        os.environ[env_key] = str(env_ws)
        try:
            expr = f"%{env_key}%" if os.name == "nt" else f"${env_key}"
            await self.coordinator.handle_incoming_message(
                chat_type="c2c",
                target_id="user-ok",
                author_openid="user-ok",
                content=f"/cd {expr}",
                msg_id="m-cd-env",
            )
            sess = self.store.get_session("c2c:user-ok")
            self.assertIsNotNone(sess)
            self.assertEqual(sess["workspace_path"], str(env_ws))
        finally:
            if old_val is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = old_val

    async def test_clear_and_unlock_preserve_conversation_id(self) -> None:
        # When no session exists yet, /clear still succeeds with 0 dropped
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/clear",
            msg_id="m-clear-empty",
        )
        self.assertIn("0", self.sent_replies[-1][2])
        self.assertIsNone(self.store.get_session("c2c:user-ok"))

        # Seed busy session with queued messages and verify /clear
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="conv-preserve",
            workspace_path=str(self.default_ws),
            last_msg_id="m-busy",
            busy=1,
        )
        self.coordinator._get_queue("c2c:user-ok").extend([("p1", "m-1"), ("p2", "m-2")])

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/CLEAR",
            msg_id="m-clear",
        )
        self.assertIn("2", self.sent_replies[-1][2])
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(sess["conversation_id"], "conv-preserve")
        self.assertEqual(self.coordinator.get_queue_size("c2c:user-ok"), 0)

        # Verify /unlock alias works identically
        self.store.set_busy("c2c:user-ok", True)
        self.coordinator._get_queue("c2c:user-ok").append(("p3", "m-3"))
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/Unlock",
            msg_id="m-unlock",
        )
        self.assertIn("1", self.sent_replies[-1][2])
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(sess["conversation_id"], "conv-preserve")
        self.assertEqual(self.coordinator.get_queue_size("c2c:user-ok"), 0)

    async def test_store_update_workspace_keep_conversation_option(self) -> None:
        ws1 = self.root / "ws1"
        ws2 = self.root / "ws2"
        ws1.mkdir()
        ws2.mkdir()
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="conv-keep",
            workspace_path=str(ws1),
            last_msg_id="m-1",
            busy=1,
        )
        updated = self.store.update_workspace(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            workspace_path=str(ws2),
            last_msg_id="m-2",
            reset_conversation=False,
        )
        self.assertEqual(updated["workspace_path"], str(ws2))
        self.assertEqual(updated["conversation_id"], "conv-keep")
        self.assertEqual(updated["busy"], 1)
        self.assertEqual(updated["last_msg_id"], "m-2")


if __name__ == "__main__":
    unittest.main()
