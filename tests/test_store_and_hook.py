"""Unit tests for BridgeStore, agy_client helpers, and Stop hook."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "sidecars" / "qq-bridge"))
sys.path.insert(0, str(_ROOT / "hooks"))

import agy_client  # noqa: E402
import on_stop  # noqa: E402
from store import BridgeStore  # noqa: E402


class TestBridgeStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "bridge.db"
        self.store = BridgeStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_crud_and_tracking(self) -> None:
        session = self.store.upsert_session(
            qq_key="c2c:user1",
            chat_type="c2c",
            target_id="user1",
            conversation_id="conv-aaa",
            workspace_path="e:/proj",
            last_msg_id="m1",
            busy=1,
        )
        self.assertEqual(session["conversation_id"], "conv-aaa")
        self.assertEqual(session["busy"], 1)
        self.assertTrue(self.store.is_conversation_tracked("conv-aaa"))
        self.assertFalse(self.store.is_conversation_tracked("conv-missing"))

        fetched = self.store.get_session("c2c:user1")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["target_id"], "user1")

        by_conv = self.store.get_session_by_conversation("conv-aaa")
        self.assertIsNotNone(by_conv)
        self.assertEqual(by_conv["qq_key"], "c2c:user1")

        self.store.set_busy("c2c:user1", False)
        self.assertEqual(self.store.get_session("c2c:user1")["busy"], 0)

        self.store.clear_conversation("c2c:user1")
        cleared = self.store.get_session("c2c:user1")
        self.assertIsNone(cleared["conversation_id"])
        self.assertEqual(cleared["busy"], 0)
        self.assertFalse(self.store.is_conversation_tracked("conv-aaa"))

    def test_msg_seq_increment_and_reset(self) -> None:
        self.store.upsert_session(
            qq_key="group:g1",
            chat_type="group",
            target_id="g1",
            conversation_id="conv-bbb",
            last_msg_id="msg-1",
        )
        self.assertEqual(self.store.next_msg_seq("group:g1"), 2)
        self.assertEqual(self.store.next_msg_seq("group:g1", "msg-1"), 3)
        self.assertEqual(self.store.next_msg_seq("group:g1", "msg-2"), 1)
        self.assertEqual(self.store.next_msg_seq("group:g1", "msg-2"), 2)

        self.store.update_last_msg("group:g1", "msg-3")
        self.assertEqual(self.store.next_msg_seq("group:g1"), 1)


class TestAgyClientHelpers(unittest.TestCase):
    def test_normalize_workspace_path(self) -> None:
        expected = os.path.normpath("e:/my proj")
        self.assertEqual(agy_client.normalize_workspace_path("file:///e:/my%20proj"), expected)
        self.assertEqual(agy_client.normalize_workspace_path("file:///C:/foo"), os.path.normpath("C:/foo"))
        self.assertEqual(agy_client.normalize_workspace_path(""), "")
        self.assertEqual(agy_client.normalize_workspace_path("  D:\\work  "), "D:\\work")

    def test_parse_conversation_id(self) -> None:
        uuid_val = "123e4567-e89b-12d3-a456-426614174000"
        self.assertEqual(
            agy_client.parse_conversation_id(json.dumps({"conversationId": uuid_val})),
            uuid_val,
        )
        self.assertEqual(
            agy_client.parse_conversation_id(json.dumps({"conversation_id": "conv_abc"})),
            "conv_abc",
        )
        self.assertEqual(
            agy_client.parse_conversation_id(f"Created conversation {uuid_val}\n"),
            uuid_val,
        )
        self.assertEqual(
            agy_client.parse_conversation_id("ready\nconv_123\n"),
            "conv_123",
        )
        self.assertEqual(
            agy_client.parse_conversation_id("Conversation ID: session-42\n"),
            "session-42",
        )
        self.assertEqual(
            agy_client.parse_conversation_id("single_token_id"),
            "single_token_id",
        )
        self.assertIsNone(agy_client.parse_conversation_id(""))


class TestOnStopHook(unittest.TestCase):
    def test_extract_latest_assistant_reply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "transcript.jsonl"
            transcript_full = Path(tmp) / "transcript_full.jsonl"

            lines = [
                json.dumps({"role": "user", "content": "Hello"}),
                json.dumps(
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Part one."},
                            {"type": "text", "text": "Part two."},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "name": "run_command"}],
                    }
                ),
            ]
            transcript.write_text("\n".join(lines), encoding="utf-8")
            self.assertEqual(
                on_stop.extract_latest_assistant_reply(str(transcript)),
                "Part one.\nPart two.",
            )

            truncated = list(lines)
            truncated.append(
                json.dumps(
                    {
                        "role": "assistant",
                        "content": "Short...",
                        "truncated_fields": ["content"],
                    }
                )
            )
            full = list(lines)
            full.append(
                json.dumps(
                    {
                        "role": "assistant",
                        "content": "Full recovered reply.",
                    }
                )
            )
            transcript.write_text("\n".join(truncated), encoding="utf-8")
            transcript_full.write_text("\n".join(full), encoding="utf-8")
            self.assertEqual(
                on_stop.extract_latest_assistant_reply(str(transcript)),
                "Full recovered reply.",
            )

    def test_main_fast_path_and_post_delivery(self) -> None:
        received: list[tuple[str, str, dict]] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                received.append(
                    (self.path, self.headers.get("X-Bridge-Token", ""), json.loads(body))
                )
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                data_dir = Path(tmp)
                store = BridgeStore(data_dir / "bridge.db")
                store.upsert_session(
                    qq_key="c2c:u1",
                    chat_type="c2c",
                    target_id="u1",
                    conversation_id="conv-tracked",
                )
                (data_dir / "ipc.json").write_text(
                    json.dumps({"host": "127.0.0.1", "port": port, "token": "secret-tok"}),
                    encoding="utf-8",
                )
                transcript = data_dir / "transcript.jsonl"
                transcript.write_text(
                    json.dumps({"role": "assistant", "content": "Done!"}),
                    encoding="utf-8",
                )

                env = {"PLUGIN_DATA": str(data_dir)}

                # Untracked conversation should skip HTTP delivery
                untracked_event = json.dumps(
                    {
                        "conversationId": "conv-untracked",
                        "transcriptPath": str(transcript),
                        "fullyIdle": True,
                    }
                )
                out_buf = io.StringIO()
                with patch.dict(os.environ, env), patch.object(
                    sys, "stdin", io.StringIO(untracked_event)
                ), redirect_stdout(out_buf):
                    rc = on_stop.main()
                self.assertEqual(rc, 0)
                self.assertEqual(out_buf.getvalue().strip(), "{}")
                self.assertEqual(received, [])

                # Tracked conversation should POST reply and still emit {}
                tracked_event = json.dumps(
                    {
                        "conversationId": "conv-tracked",
                        "transcriptPath": str(transcript),
                        "terminationReason": "completed",
                        "error": None,
                        "fullyIdle": True,
                    }
                )
                out_buf = io.StringIO()
                with patch.dict(os.environ, env), patch.object(
                    sys, "stdin", io.StringIO(tracked_event)
                ), redirect_stdout(out_buf):
                    rc = on_stop.main()
                self.assertEqual(rc, 0)
                self.assertEqual(out_buf.getvalue().strip(), "{}")
                self.assertEqual(len(received), 1)
                path, token, payload = received[0]
                self.assertEqual(path, "/hook/stop")
                self.assertEqual(token, "secret-tok")
                self.assertEqual(payload["conversation_id"], "conv-tracked")
                self.assertEqual(payload["reply_text"], "Done!")
                self.assertEqual(payload["termination_reason"], "completed")
                self.assertIsNone(payload["error"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
