"""Unit tests for P0 outbound file sending (POST /api/send-file, QQ v2 Base64, CLI)."""

from __future__ import annotations

import base64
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
from store import BridgeStore


class _FakeAgy:
    def __init__(self) -> None:
        self.default_model = "gemini-4-hydrogen-low"


class _FakeHttp:
    def __init__(self, response: dict | Exception) -> None:
        self._response = response
        self.calls: list[tuple[object, dict]] = []

    async def request(self, route, json=None, **kwargs):  # noqa: A002
        self.calls.append((route, json or {}))
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


class _FakeApi:
    def __init__(self, upload_resp: dict | Exception) -> None:
        self._http = _FakeHttp(upload_resp)
        self.c2c_calls: list[dict] = []
        self.group_calls: list[dict] = []
        self.c2c_side_effects: list[Exception | None] = []
        self.group_side_effects: list[Exception | None] = []

    async def post_c2c_message(self, **kwargs):
        self.c2c_calls.append(kwargs)
        if self.c2c_side_effects:
            eff = self.c2c_side_effects.pop(0)
            if eff is not None:
                raise eff
        return {"id": "sent-c2c-1"}

    async def post_group_message(self, **kwargs):
        self.group_calls.append(kwargs)
        if self.group_side_effects:
            eff = self.group_side_effects.pop(0)
            if eff is not None:
                raise eff
        return {"id": "sent-group-1"}


class TestSendFileIpcEndpoint(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = BridgeStore(self.tmp_dir / "bridge.db")
        self.agy = _FakeAgy()
        self.sent_replies: list[tuple[str, str, str, str, int]] = []
        self.sent_files: list[tuple[str, str, Path, int, str, str, int]] = []
        self.send_file_result: dict[str, object] = {"mode": "passive", "via": "qq_v2_base64"}
        self.send_file_exc: Exception | None = None

        async def _send_reply(chat_type: str, target_id: str, content: str, msg_id: str, msg_seq: int) -> None:
            self.sent_replies.append((chat_type, target_id, content, msg_id, msg_seq))

        async def _send_file(
            chat_type: str,
            target_id: str,
            file_path: Path,
            file_type: int,
            file_name: str,
            msg_id: str,
            msg_seq: int,
        ) -> dict[str, object]:
            if self.send_file_exc is not None:
                raise self.send_file_exc
            self.sent_files.append((chat_type, target_id, file_path, file_type, file_name, msg_id, msg_seq))
            return self.send_file_result

        self.coord = bridge_main.BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"u1"},
            default_workspace=str(self.tmp_dir),
            send_reply_fn=_send_reply,
            send_file_fn=_send_file,
            data_dir=self.tmp_dir,
            progress_hint_seconds=0,
            task_timeout_seconds=0,
        )
        self.store.upsert_session(
            qq_key="c2c:u1",
            chat_type="c2c",
            target_id="u1",
            conversation_id="conv-1",
            workspace_path=str(self.tmp_dir),
            last_msg_id="m-c2c",
            busy=0,
        )
        self.store.upsert_session(
            qq_key="group:g1",
            chat_type="group",
            target_id="g1",
            conversation_id="conv-g",
            workspace_path=str(self.tmp_dir),
            last_msg_id="m-grp",
            busy=0,
        )
        return bridge_main.create_ipc_app(self.coord, token="tok-123", data_dir=self.tmp_dir)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.coord.shutdown()
        self._tmp.cleanup()

    async def test_requires_bridge_token(self) -> None:
        sample = self.tmp_dir / "note.txt"
        sample.write_text("hello", encoding="utf-8")
        resp = await self.client.post("/api/send-file", json={"file_path": str(sample)})
        self.assertEqual(resp.status, 401)
        body = await resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["error_code"], "unauthorized")

    async def test_send_image_auto_detect_defaults_to_c2c_and_caption(self) -> None:
        img = self.tmp_dir / "preview.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n1234")
        resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(img), "caption": "这是最新截图"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["file_type"], "image")
        self.assertEqual(body["file_name"], "preview.png")
        self.assertEqual(body["qq_key"], "c2c:u1")
        self.assertEqual(body["mode"], "passive")
        self.assertEqual(body["via"], "qq_v2_base64")
        self.assertTrue(body["caption_sent"])
        self.assertEqual(len(self.sent_files), 1)
        self.assertEqual(self.sent_files[0][0], "c2c")
        self.assertEqual(self.sent_files[0][1], "u1")
        self.assertEqual(self.sent_files[0][3], 1)
        self.assertEqual(self.sent_files[0][5], "m-c2c")
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][2], "这是最新截图")

    async def test_explicit_file_type_and_file_name_and_group_override(self) -> None:
        img = self.tmp_dir / "raw.png"
        img.write_bytes(b"PNGDATA")
        resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={
                "file_path": str(img),
                "qq_key": "group:g1",
                "file_type": "file",
                "file_name": "renamed.bin",
            },
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["file_type"], "file")
        self.assertEqual(body["file_name"], "renamed.bin")
        self.assertEqual(body["qq_key"], "group:g1")
        self.assertEqual(self.sent_files[0][3], 4)

    async def test_file_not_found_dir_and_empty(self) -> None:
        missing = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(self.tmp_dir / "nope.txt")},
        )
        self.assertEqual(missing.status, 404)
        self.assertEqual((await missing.json())["error_code"], "file_not_found")

        dir_resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(self.tmp_dir)},
        )
        self.assertEqual(dir_resp.status, 404)
        self.assertEqual((await dir_resp.json())["error_code"], "file_not_found")

        empty = self.tmp_dir / "empty.txt"
        empty.write_bytes(b"")
        empty_resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(empty)},
        )
        self.assertEqual(empty_resp.status, 400)
        self.assertEqual((await empty_resp.json())["error_code"], "file_not_found")

    async def test_sensitive_files_blocked(self) -> None:
        secret_dir = self.tmp_dir / "fake_secrets"
        secret_dir.mkdir()
        for name in (".env", ".env.local", "id_rsa", "server.pem", "priv.key", "ipc.json", "bridge.db"):
            p = secret_dir / name
            p.write_text("secret", encoding="utf-8")
            resp = await self.client.post(
                "/api/send-file",
                headers={"X-Bridge-Token": "tok-123"},
                json={"file_path": str(p)},
            )
            self.assertEqual(resp.status, 403, f"Expected 403 for {name}")
            self.assertEqual((await resp.json())["error_code"], "sensitive_file_blocked")

        # .env.example should be allowed
        env_example = secret_dir / ".env.example"
        env_example.write_text("FOO=bar\n", encoding="utf-8")
        ok_resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(env_example)},
        )
        self.assertEqual(ok_resp.status, 200)

    async def test_file_too_large_rejected(self) -> None:
        self.coord.max_outbound_file_bytes = bridge_main.MAX_OUTBOUND_FILE_BYTES
        big = self.tmp_dir / "big.bin"
        big.write_bytes(b"x" * (bridge_main.MAX_OUTBOUND_FILE_BYTES + 1))
        resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(big)},
        )
        self.assertEqual(resp.status, 413)
        body = await resp.json()
        self.assertEqual(body["error_code"], "file_too_large")
        self.assertIn("hint", body)

    async def test_target_not_allowed_rejected(self) -> None:
        note = self.tmp_dir / "a.txt"
        note.write_text("hi", encoding="utf-8")
        resp = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(note), "qq_key": "c2c:stranger"},
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual((await resp.json())["error_code"], "not_allowed")

    async def test_upload_and_send_error_mapping(self) -> None:
        note = self.tmp_dir / "report.txt"
        note.write_text("report", encoding="utf-8")

        self.send_file_exc = bridge_main.OutboundFileError("upload_failed", "boom upload")
        r1 = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(note)},
        )
        self.assertEqual(r1.status, 502)
        self.assertEqual((await r1.json())["error_code"], "upload_failed")

        self.send_file_exc = bridge_main.OutboundFileError("send_failed", "boom send")
        r2 = await self.client.post(
            "/api/send-file",
            headers={"X-Bridge-Token": "tok-123"},
            json={"file_path": str(note)},
        )
        self.assertEqual(r2.status, 502)
        self.assertEqual((await r2.json())["error_code"], "send_failed")


class TestQQBridgeBotSendFile(unittest.IsolatedAsyncioTestCase):
    async def test_c2c_upload_base64_and_passive_msg_type_7(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "hello.txt"
            raw = b"hello qq v2"
            fp.write_bytes(raw)

            bot_cls = bridge_main._build_bot_class()
            bot = bot_cls.__new__(bot_cls)
            bot.api = _FakeApi({"file_info": "FI-123"})

            res = await bot.send_file("c2c", "u1", fp, 4, "hello.txt", "msg-99", 3)
            self.assertEqual(res["mode"], "passive")
            self.assertEqual(res["via"], "qq_v2_base64")

            route, payload = bot.api._http.calls[0]
            self.assertEqual(route.method, "POST")
            self.assertEqual(route.path, "/v2/users/{openid}/files")
            self.assertEqual(payload["file_type"], 4)
            self.assertEqual(payload["file_name"], "hello.txt")
            self.assertEqual(payload["file_data"], base64.b64encode(raw).decode("ascii"))
            self.assertFalse(payload["srv_send_msg"])

            self.assertEqual(len(bot.api.c2c_calls), 1)
            sent = bot.api.c2c_calls[0]
            self.assertEqual(sent["openid"], "u1")
            self.assertEqual(sent["msg_type"], 7)
            self.assertEqual(sent["media"], {"file_info": "FI-123"})
            self.assertEqual(sent["msg_id"], "msg-99")
            self.assertEqual(sent["msg_seq"], 3)

    async def test_group_passive_expired_falls_back_to_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "pic.png"
            fp.write_bytes(b"PNG")

            bot_cls = bridge_main._build_bot_class()
            bot = bot_cls.__new__(bot_cls)
            bot.api = _FakeApi({"file_info": "FI-GRP"})
            bot.api.group_side_effects = [RuntimeError("msg_id expired (304045)"), None]

            res = await bot.send_file("group", "g1", fp, 1, "pic.png", "old-msg", 2)
            self.assertEqual(res["mode"], "active_fallback")

            route, _payload = bot.api._http.calls[0]
            self.assertEqual(route.path, "/v2/groups/{group_openid}/files")
            self.assertEqual(len(bot.api.group_calls), 2)
            self.assertEqual(bot.api.group_calls[0]["msg_id"], "old-msg")
            self.assertNotIn("msg_id", bot.api.group_calls[1])


class TestWorkspaceManagerSendFileCli(unittest.TestCase):
    def test_send_file_cli_calls_ipc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "out.zip"
            fp.write_bytes(b"PK\x03\x04")
            with mock.patch.object(
                wm,
                "_call_bridge_ipc",
                return_value={"ok": True, "file_type": "file", "file_name": "out.zip"},
            ) as mock_ipc:
                rc = wm.main(
                    [
                        "send-file",
                        str(fp),
                        "--qq-key",
                        "c2c:u1",
                        "--type",
                        "file",
                        "--caption",
                        "打包完成",
                        "--file-name",
                        "build.zip",
                    ]
                )
                self.assertEqual(rc, 0)
                mock_ipc.assert_called_once()
                args, kwargs = mock_ipc.call_args
                self.assertEqual(args[0], "POST")
                self.assertEqual(args[1], "/api/send-file")
                self.assertEqual(args[2]["file_path"], str(fp.resolve()))
                self.assertEqual(args[2]["qq_key"], "c2c:u1")
                self.assertEqual(args[2]["file_type"], "file")
                self.assertEqual(args[2]["caption"], "打包完成")
                self.assertEqual(args[2]["file_name"], "build.zip")
                self.assertEqual(kwargs["timeout"], 60.0)


if __name__ == "__main__":
    unittest.main()
