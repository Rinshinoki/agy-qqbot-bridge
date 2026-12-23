"""Unit tests for P1-2 long-task progress hint and timeout watchdog."""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO_ROOT / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

from i18n import t  # noqa: E402
from main import (  # noqa: E402
    BRIDGE_VERSION,
    BridgeCoordinator,
    parse_non_negative_float,
)
from store import BridgeStore  # noqa: E402


class TestParseNonNegativeFloat(unittest.TestCase):
    def test_edge_cases(self) -> None:
        self.assertEqual(parse_non_negative_float(None, 30.0), 30.0)
        self.assertEqual(parse_non_negative_float("", 30.0), 30.0)
        self.assertEqual(parse_non_negative_float("   ", 30.0), 30.0)
        self.assertEqual(parse_non_negative_float("12.5", 30.0), 12.5)
        self.assertEqual(parse_non_negative_float("0", 30.0), 0.0)
        self.assertEqual(parse_non_negative_float("0.0", 30.0), 0.0)
        self.assertEqual(parse_non_negative_float("-5", 30.0), 30.0)
        self.assertEqual(parse_non_negative_float("not-a-number", 30.0), 30.0)


class TestWatchdog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.default_ws = self.root / "ws"
        self.default_ws.mkdir(parents=True, exist_ok=True)
        self.store = BridgeStore(db_path=self.root / "bridge.db")
        self.agy = MagicMock()
        self.agy.new_conversation = AsyncMock(return_value="conv-w-1")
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

        self.record_reply = record_reply
        self.coordinator = self._make_coordinator(hint=0.04, timeout=0.10)

    def _make_coordinator(self, hint: float, timeout: float) -> BridgeCoordinator:
        return BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"user-ok"},
            default_workspace=str(self.default_ws),
            send_reply_fn=self.record_reply,
            bridge_logger=logging.getLogger("test_watchdog"),
            progress_hint_seconds=hint,
            task_timeout_seconds=timeout,
        )

    async def asyncTearDown(self) -> None:
        self.coordinator.shutdown()
        await asyncio.sleep(0)
        self._tmpdir.cleanup()

    async def test_version_is_0_5_0(self) -> None:
        self.assertEqual(BRIDGE_VERSION, "1.0.0")

    async def test_fast_completion_before_hint(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="quick task",
            msg_id="m-fast",
        )
        self.assertIn("c2c:user-ok", self.coordinator._watchdogs)

        delivered = await self.coordinator.handle_hook_stop("conv-w-1", "done fast")
        self.assertTrue(delivered)
        self.assertNotIn("c2c:user-ok", self.coordinator._watchdogs)

        await asyncio.sleep(0.14)
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], "done fast")
        self.assertEqual(self.sent_replies[0][4], 2)

    async def test_slow_task_sends_hint_then_final_reply(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="slow task",
            msg_id="m-slow",
        )
        await asyncio.sleep(0.065)
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], t("progress_hint", seconds=1))
        self.assertEqual(self.sent_replies[0][3], "m-slow")
        hint_seq = self.sent_replies[0][4]

        delivered = await self.coordinator.handle_hook_stop("conv-w-1", "final reply")
        self.assertTrue(delivered)
        self.assertEqual(len(self.sent_replies), 2)
        self.assertEqual(self.sent_replies[1][2], "final reply")
        self.assertEqual(self.sent_replies[1][3], "m-slow")
        self.assertEqual(self.sent_replies[1][4], hint_seq + 1)

        await asyncio.sleep(0.08)
        self.assertEqual(len(self.sent_replies), 2)

    async def test_timeout_empty_queue_unlocks_session(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="hanging task",
            msg_id="m-hang",
        )
        await asyncio.sleep(0.16)
        self.assertEqual(len(self.sent_replies), 2)
        self.assertEqual(self.sent_replies[0][2], t("progress_hint", seconds=1))
        self.assertEqual(self.sent_replies[1][2], t("task_timeout", seconds=1))

        sess = self.store.get_session("c2c:user-ok")
        self.assertIsNotNone(sess)
        self.assertEqual(sess["busy"], 0)

        # Next incoming message should dispatch normally.
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="next after timeout",
            msg_id="m-next",
        )
        self.agy.send_message.assert_awaited_once_with("conv-w-1", "next after timeout")

    async def test_timeout_with_queued_message_dispatches_next(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="first hanging",
            msg_id="m-1",
        )
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="second queued",
            msg_id="m-2",
        )
        self.assertEqual(self.coordinator.get_queue_size("c2c:user-ok"), 1)
        # Replies so far: queued ack
        self.assertEqual(self.sent_replies[0][2], t("queued"))

        await asyncio.sleep(0.14)
        self.agy.send_message.assert_awaited_once_with("conv-w-1", "second queued")
        texts = [r[2] for r in self.sent_replies]
        self.assertIn(t("progress_hint", seconds=1), texts)
        self.assertIn(t("task_timeout_next", seconds=1), texts)

        # Subsequent Stop Hook delivers reply for the queued message.
        delivered = await self.coordinator.handle_hook_stop("conv-w-1", "second done")
        self.assertTrue(delivered)
        self.assertEqual(self.sent_replies[-1][2], "second done")
        self.assertEqual(self.sent_replies[-1][3], "m-2")
        sess = self.store.get_session("c2c:user-ok")
        self.assertEqual(sess["busy"], 0)

    async def test_cancel_via_clear_and_force_unlock(self) -> None:
        # Cancel via /clear
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="task to clear",
            msg_id="m-c1",
        )
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/clear",
            msg_id="m-c2",
        )
        await asyncio.sleep(0.15)
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], t("clear_reply", dropped=0))

        # Cancel via force_unlock_session
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="task to unlock",
            msg_id="m-u1",
        )
        unlocked = await self.coordinator.force_unlock_session("c2c:user-ok")
        self.assertTrue(unlocked)
        await asyncio.sleep(0.15)
        self.assertEqual(len(self.sent_replies), 1)

    async def test_disabled_mode_starts_no_watchdog(self) -> None:
        self.coordinator.shutdown()
        self.coordinator = self._make_coordinator(hint=0.0, timeout=0.0)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="no watchdog",
            msg_id="m-off",
        )
        self.assertEqual(self.coordinator._watchdogs, {})
        await asyncio.sleep(0.08)
        self.assertEqual(self.sent_replies, [])


if __name__ == "__main__":
    unittest.main()
