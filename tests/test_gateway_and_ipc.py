"""Unit tests for QQ text utilities, BridgeCoordinator, and local IPC HTTP server."""

from __future__ import annotations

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

from text_utils import (  # noqa: E402
    chunk_message,
    parse_allowed_openids,
    sanitize_for_qq,
    strip_qq_mention,
)
from main import (  # noqa: E402
    BridgeCoordinator,
    configure_proxy,
    create_ipc_app,
    mask_proxy_url,
    normalize_proxy_url,
)
from store import BridgeStore  # noqa: E402

try:
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


class TestTextUtils(unittest.TestCase):
    def test_parse_allowed_openids(self) -> None:
        raw = "  openid_1, openid_2;openid_3\nopenid_4\t , ; "
        self.assertEqual(
            parse_allowed_openids(raw),
            {"openid_1", "openid_2", "openid_3", "openid_4"},
        )
        self.assertEqual(parse_allowed_openids(""), set())

    def test_strip_qq_mention(self) -> None:
        self.assertEqual(strip_qq_mention("<@!123456>  hello world "), "hello world")
        self.assertEqual(strip_qq_mention("hi <@999> there"), "hi  there")
        self.assertEqual(strip_qq_mention("<@!abc>"), "")

    def test_sanitize_for_qq(self) -> None:
        raw = "Visit https://example.com and http://test.org/a\n\n\n\n\nend"
        sanitized = sanitize_for_qq(raw)
        self.assertIn("https[:]//example.com", sanitized)
        self.assertIn("http[:]//test.org/a", sanitized)
        self.assertNotIn("https://", sanitized)
        self.assertNotIn("http://", sanitized)
        self.assertNotIn("\n\n\n\n", sanitized)
        self.assertTrue(sanitized.endswith("end"))

    def test_chunk_message(self) -> None:
        self.assertEqual(chunk_message(""), ["(空回复)"])
        self.assertEqual(chunk_message("   \n\t  "), ["(空回复)"])
        self.assertEqual(chunk_message("short reply", max_len=20), ["short reply"])

        multi = "para1\n\npara2\n\npara3"
        self.assertEqual(chunk_message(multi, max_len=12), ["para1\n\npara2", "para3"])

        long_line = "a" * 25
        chunks = chunk_message(long_line, max_len=10)
        self.assertEqual(chunks, ["a" * 10, "a" * 10, "a" * 5])
        self.assertTrue(all(0 < len(c) <= 10 for c in chunks))

    def test_proxy_url_normalization_masking_and_env(self) -> None:
        self.assertEqual(normalize_proxy_url(""), "")
        self.assertEqual(normalize_proxy_url("none"), "")
        self.assertEqual(normalize_proxy_url("direct"), "")
        self.assertEqual(normalize_proxy_url("127.0.0.1:7892"), "http://127.0.0.1:7892")
        self.assertEqual(
            normalize_proxy_url("http://127.0.0.1:7892"), "http://127.0.0.1:7892"
        )
        self.assertEqual(
            normalize_proxy_url("socks5://127.0.0.1:1080"), "socks5://127.0.0.1:1080"
        )
        with self.assertRaises(ValueError):
            normalize_proxy_url("ftp://127.0.0.1:21")

        self.assertEqual(mask_proxy_url(""), "")
        self.assertEqual(
            mask_proxy_url("http://127.0.0.1:7892"), "http://127.0.0.1:7892"
        )
        self.assertEqual(
            mask_proxy_url("http://alice:s3cr3t@1.2.3.4:8080"),
            "http://***@1.2.3.4:8080",
        )

        try:
            active = configure_proxy("http://127.0.0.1:7892")
            self.assertEqual(active, "http://127.0.0.1:7892")
            import os

            self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://127.0.0.1:7892")
            self.assertIn("127.0.0.1", os.environ.get("NO_PROXY", ""))
        finally:
            configure_proxy("")
            import os

            self.assertIsNone(os.environ.get("HTTPS_PROXY"))
            self.assertEqual(os.environ.get("NO_PROXY"), "*")


class TestBridgeCoordinator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "bridge.db"
        self.store = BridgeStore(db_path=self.db_path)
        self.agy = MagicMock()
        self.agy.new_conversation = AsyncMock(return_value="conv-1")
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

        self.logger = logging.getLogger("test_qq_bridge")
        self.coordinator = BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"user-ok"},
            default_workspace="/workspace/demo",
            send_reply_fn=record_reply,
            bridge_logger=self.logger,
        )

    async def asyncTearDown(self) -> None:
        self._tmpdir.cleanup()

    async def test_unauthorized_openid_is_blocked_and_logged(self) -> None:
        with self.assertLogs("test_qq_bridge", level="WARNING") as logs:
            await self.coordinator.handle_incoming_message(
                chat_type="c2c",
                target_id="user-bad",
                author_openid="user-bad",
                content="secret task",
                msg_id="m1",
            )

        self.agy.new_conversation.assert_not_awaited()
        self.agy.send_message.assert_not_awaited()
        self.assertEqual(len(self.sent_replies), 1)
        self.assertIn("allowed_openids", self.sent_replies[0][2])
        self.assertTrue(
            any("[UNAUTHORIZED] openid=user-bad" in entry for entry in logs.output)
        )

    async def test_builtin_commands_ping_and_new(self) -> None:
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="conv-existing",
            workspace_path="/workspace/demo",
            last_msg_id="m0",
            busy=0,
        )

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/ping",
            msg_id="m1",
        )
        self.assertTrue(self.sent_replies[-1][2].startswith("pong!"))

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/new",
            msg_id="m2",
        )
        self.assertTrue(
            "已重置当前会话" in self.sent_replies[-1][2]
            or "Session reset" in self.sent_replies[-1][2]
        )
        session = self.store.get_session("c2c:user-ok")
        self.assertTrue(session is None or not session.get("conversation_id"))

    async def test_c2c_flow_queueing_and_hook_stop(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="<@!bot> first prompt",
            msg_id="m1",
        )
        self.agy.new_conversation.assert_awaited_once_with(
            "first prompt", "/workspace/demo"
        )
        session = self.store.get_session("c2c:user-ok")
        self.assertIsNotNone(session)
        self.assertEqual(session["conversation_id"], "conv-1")
        self.assertTrue(bool(session["busy"]))

        # Second message arrives while busy -> queued.
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="second prompt",
            msg_id="m2",
        )
        self.agy.send_message.assert_not_awaited()
        self.assertIn("已加入排队", self.sent_replies[-1][2])

        # First task completes with a multi-chunk reply -> delivers chunks with
        # incrementing msg_seq and dispatches queued second prompt.
        long_reply = ("A" * 1400) + "\n\n" + ("B" * 300) + " https://example.com"
        self.sent_replies.clear()

        delivered = await self.coordinator.handle_hook_stop(
            conversation_id="conv-1",
            reply_text=long_reply,
        )
        self.assertTrue(delivered)
        self.assertEqual(len(self.sent_replies), 2)
        self.assertLess(self.sent_replies[0][4], self.sent_replies[1][4])
        self.assertIn("https[:]//example.com", self.sent_replies[1][2])
        self.agy.send_message.assert_awaited_once_with("conv-1", "second prompt")

        # Second task completes -> clears busy flag.
        delivered_second = await self.coordinator.handle_hook_stop(
            conversation_id="conv-1",
            reply_text="done second",
        )
        self.assertTrue(delivered_second)
        session_after = self.store.get_session("c2c:user-ok")
        self.assertFalse(bool(session_after["busy"]))

        # Untracked conversation returns False.
        self.assertFalse(
            await self.coordinator.handle_hook_stop("unknown-conv", "ignored")
        )


@unittest.skipUnless(HAS_AIOHTTP, "aiohttp is not installed")
class TestIpcServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.store = BridgeStore(db_path=Path(self._tmpdir.name) / "bridge.db")
        self.store.upsert_session(
            qq_key="c2c:user-1",
            chat_type="c2c",
            target_id="user-1",
            conversation_id="conv-ipc",
            workspace_path="/workspace/demo",
            last_msg_id="m-ipc",
            busy=1,
        )
        self.delivered_messages: list[str] = []

        async def record_reply(
            _chat_type: str,
            _target_id: str,
            content: str,
            _msg_id: str,
            _msg_seq: int,
        ) -> None:
            self.delivered_messages.append(content)

        agy = MagicMock()
        agy.new_conversation = AsyncMock(return_value="conv-ipc")
        agy.send_message = AsyncMock(return_value=None)
        self.coordinator = BridgeCoordinator(
            store=self.store,
            agy=agy,
            allowed_openids={"user-1"},
            send_reply_fn=record_reply,
        )
        self.token = "secret-token-123"
        app: web.Application = create_ipc_app(self.coordinator, self.token)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmpdir.cleanup()

    async def test_health_and_hook_stop_auth(self) -> None:
        health_resp = await self.client.get("/health")
        self.assertEqual(health_resp.status, 200)
        self.assertEqual(await health_resp.json(), {"status": "ok"})

        unauth_resp = await self.client.post(
            "/hook/stop",
            json={"conversation_id": "conv-ipc", "reply_text": "nope"},
        )
        self.assertEqual(unauth_resp.status, 401)
        self.assertEqual(self.delivered_messages, [])

        ok_resp = await self.client.post(
            "/hook/stop",
            headers={"X-Bridge-Token": self.token},
            json={"conversation_id": "conv-ipc", "reply_text": "hello from hook"},
        )
        self.assertEqual(ok_resp.status, 200)
        self.assertEqual(await ok_resp.json(), {"delivered": True})
        self.assertEqual(self.delivered_messages, ["hello from hook"])


if __name__ == "__main__":
    unittest.main()
