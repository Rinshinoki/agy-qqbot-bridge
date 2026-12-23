"""Unit tests for P1-2.5 (/compact context compression command)."""

from __future__ import annotations

import logging
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO_ROOT / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

from i18n import t  # noqa: E402
from main import BRIDGE_VERSION, BridgeCoordinator  # noqa: E402
from store import BridgeStore  # noqa: E402


class TestCompactMigration(unittest.TestCase):
    def test_legacy_db_auto_migrates_pending_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.executescript(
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
                    );
                    INSERT INTO sessions (
                        qq_key, chat_type, target_id, conversation_id,
                        workspace_path, last_msg_id, msg_seq, busy, updated_at
                    ) VALUES (
                        'c2c:legacy', 'c2c', 'legacy', 'conv-legacy',
                        '/ws', 'm-0', 1, 0, 100.0
                    );
                    """
                )
                conn.commit()

            store = BridgeStore(db_path=db_path)
            sess = store.get_session("c2c:legacy")
            self.assertIsNotNone(sess)
            self.assertEqual(sess["conversation_id"], "conv-legacy")
            self.assertEqual(sess["pending_context"], "")

            store.complete_compact("c2c:legacy", "legacy summary")
            reopened = BridgeStore(db_path=db_path)
            migrated = reopened.get_session("c2c:legacy")
            self.assertIsNotNone(migrated)
            self.assertIsNone(migrated["conversation_id"])
            self.assertEqual(migrated["pending_context"], "legacy summary")


class TestCompactCommand(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.ws1 = self.root / "ws1"
        self.ws2 = self.root / "ws2"
        self.ws1.mkdir(parents=True, exist_ok=True)
        self.ws2.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "bridge.db"
        self.store = BridgeStore(db_path=self.db_path)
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
            default_workspace=str(self.ws1),
            send_reply_fn=record_reply,
            bridge_logger=logging.getLogger("test_compact"),
            progress_hint_seconds=0.0,
            task_timeout_seconds=0.0,
        )

    async def asyncTearDown(self) -> None:
        self.coordinator.shutdown()
        self._tmpdir.cleanup()

    def _seed_session(self, conv_id: str | None = "conv-old-1", busy: int = 0) -> None:
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id=conv_id,
            workspace_path=str(self.ws1),
            last_msg_id="m-seed",
            busy=busy,
        )

    async def test_compact_no_session(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-1",
        )
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], t("compact_no_session"))
        self.agy.send_message.assert_not_awaited()
        self.agy.new_conversation.assert_not_awaited()

        # Session row with empty conversation_id should also be rejected
        self._seed_session(conv_id="")
        self.sent_replies.clear()
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-2",
        )
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], t("compact_no_session"))

    async def test_compact_while_busy(self) -> None:
        self._seed_session(conv_id="conv-old-1", busy=1)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-busy",
        )
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], t("compact_busy"))
        self.assertNotIn("c2c:user-ok", self.coordinator._compacting_keys)
        self.agy.send_message.assert_not_awaited()

    async def test_compact_full_lifecycle_with_focus_and_persistence(self) -> None:
        self.assertEqual(BRIDGE_VERSION, "1.0.0")
        self._seed_session(conv_id="conv-old-1", busy=0)

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact 保留接口契约",
            msg_id="m-c1",
        )
        self.assertEqual(self.sent_replies[0][2], t("compact_started"))
        expected_prompt = t(
            "compact_prompt",
            focus_section=t("compact_focus_section", focus="保留接口契约"),
        )
        self.agy.send_message.assert_awaited_once_with("conv-old-1", expected_prompt)
        self.assertIn("c2c:user-ok", self.coordinator._compacting_keys)
        self.assertEqual(self.store.get_session("c2c:user-ok")["busy"], 1)

        summary = "1. 目标：完成 P1-2.5\n2. 结论：已设计 SQLite 自动迁移"
        delivered = await self.coordinator.handle_hook_stop("conv-old-1", summary)
        self.assertTrue(delivered)
        self.assertNotIn("c2c:user-ok", self.coordinator._compacting_keys)
        self.assertEqual(self.sent_replies[-1][2], t("compact_done", summary=summary))

        # Verify persistence across a brand new BridgeStore instance
        fresh_store = BridgeStore(db_path=self.db_path)
        sess = fresh_store.get_session("c2c:user-ok")
        self.assertIsNotNone(sess)
        self.assertIsNone(sess["conversation_id"])
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(sess["pending_context"], summary)

        # /status should reflect ready compact summary state
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/status",
            msg_id="m-status",
        )
        self.assertIn(
            "空闲（已就绪压缩摘要，下条消息自动注入新对话）",
            self.sent_replies[-1][2],
        )

        # Next user message opens a new conversation with injected summary prefix
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="继续写单元测试",
            msg_id="m-next",
        )
        expected_injected = t(
            "compact_context_prefix",
            summary=summary,
            message="继续写单元测试",
        )
        self.agy.new_conversation.assert_awaited_once_with(expected_injected, str(self.ws1))

        # pending_context must be cleared once consumed
        sess_after_new = fresh_store.get_session("c2c:user-ok")
        self.assertEqual(sess_after_new["conversation_id"], "conv-new-1")
        self.assertEqual(sess_after_new["pending_context"], "")

        # Finish turn and send follow-up message -> uses send_message without prefix
        await self.coordinator.handle_hook_stop("conv-new-1", "已开始写测试")
        self.agy.send_message.reset_mock()
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="再补充边界用例",
            msg_id="m-follow",
        )
        self.agy.send_message.assert_awaited_once_with("conv-new-1", "再补充边界用例")

    async def test_compact_without_focus_omits_focus_section(self) -> None:
        self._seed_session(conv_id="conv-old-2", busy=0)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-nofocus",
        )
        expected_prompt = t("compact_prompt", focus_section="")
        self.agy.send_message.assert_awaited_once_with("conv-old-2", expected_prompt)
        self.assertNotIn("请特别重点保留", expected_prompt)

    async def test_queued_message_during_compact_inherits_summary(self) -> None:
        self._seed_session(conv_id="conv-old-q", busy=0)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-cq",
        )
        # Send message while compacting -> queued
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="压缩完成后继续修 bug",
            msg_id="m-queued",
        )
        self.assertEqual(self.coordinator.get_queue_size("c2c:user-ok"), 1)
        self.assertEqual(self.sent_replies[-1][2], t("queued"))

        summary = "已完成上下文精简"
        await self.coordinator.handle_hook_stop("conv-old-q", summary)

        expected_injected = t(
            "compact_context_prefix",
            summary=summary,
            message="压缩完成后继续修 bug",
        )
        self.agy.new_conversation.assert_awaited_once_with(expected_injected, str(self.ws1))
        self.assertEqual(self.coordinator.get_queue_size("c2c:user-ok"), 0)
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["conversation_id"], "conv-new-1")
        self.assertEqual(sess["pending_context"], "")

    async def test_compact_failures_preserve_conversation_and_reset_state(self) -> None:
        # 1. Stop Hook returns error
        self._seed_session(conv_id="conv-err", busy=0)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-e1",
        )
        await self.coordinator.handle_hook_stop("conv-err", "", error="model error")
        self.assertEqual(self.sent_replies[-1][2], t("compact_failed", error="model error"))
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["conversation_id"], "conv-err")
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(sess["pending_context"], "")
        self.assertNotIn("c2c:user-ok", self.coordinator._compacting_keys)

        # 2. Stop Hook returns empty reply
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-e2",
        )
        await self.coordinator.handle_hook_stop("conv-err", "   ", error="")
        self.assertEqual(self.sent_replies[-1][2], t("compact_empty_reply"))
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["conversation_id"], "conv-err")
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(sess["pending_context"], "")
        self.assertNotIn("c2c:user-ok", self.coordinator._compacting_keys)

        # 3. Dispatch error during /compact
        self.agy.send_message = AsyncMock(side_effect=RuntimeError("ipc down"))
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/compact",
            msg_id="m-e3",
        )
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["conversation_id"], "conv-err")
        self.assertEqual(sess["busy"], 0)
        self.assertNotIn("c2c:user-ok", self.coordinator._compacting_keys)
        self.assertIn("ipc down", self.sent_replies[-1][2])

    async def test_new_conversation_failure_preserves_pending_context(self) -> None:
        self._seed_session(conv_id=None, busy=0)
        self.store.set_pending_context("c2c:user-ok", "must keep summary")
        self.agy.new_conversation = AsyncMock(side_effect=RuntimeError("boom"))

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="try dispatch",
            msg_id="m-fail-new",
        )
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["busy"], 0)
        self.assertEqual(sess["pending_context"], "must keep summary")

    async def test_new_and_cd_clear_unconsumed_pending_context(self) -> None:
        # /new clears pending_context
        self._seed_session(conv_id=None, busy=0)
        self.store.set_pending_context("c2c:user-ok", "stale summary 1")
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/new",
            msg_id="m-new",
        )
        self.assertEqual(self.store.get_session("c2c:user-ok")["pending_context"], "")

        # /cd clears pending_context
        self.store.set_pending_context("c2c:user-ok", "stale summary 2")
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content=f'/cd "{self.ws2}"',
            msg_id="m-cd",
        )
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["pending_context"], "")
        self.assertIsNone(sess["conversation_id"])


if __name__ == "__main__":
    unittest.main()
