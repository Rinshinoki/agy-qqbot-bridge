"""Unit tests for v0.6.1 attachment handling, model locking, presets, prefs, and single-instance."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO_ROOT / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

from aiohttp import ClientSession  # noqa: E402
from agy_client import (  # noqa: E402
    AgyClient,
    DEFAULT_FLASH_LOW_MODEL,
    MODEL_PRESETS,
    WORKSPACE_CONFIG_FILENAME,
    format_model_display,
    format_model_menu,
    load_workspace_model_config,
    normalize_model_name,
    save_workspace_model_config,
)
from attachments import (  # noqa: E402
    AttachmentMeta,
    AttachmentResult,
    DownloadedAttachment,
    cleanup_old_uploads,
    download_attachments,
    extract_attachments,
    format_attachments_prompt,
    resolve_upload_dir,
    sanitize_filename,
)
from i18n import t  # noqa: E402
from main import (  # noqa: E402
    BRIDGE_VERSION,
    BridgeCoordinator,
    enforce_single_instance,
    load_prefs,
    save_prefs,
    start_ipc_server,
)
from store import BridgeStore  # noqa: E402


class TestAttachmentHelpers(unittest.TestCase):
    def test_extract_attachments(self) -> None:
        self.assertEqual(extract_attachments(None), [])
        self.assertEqual(extract_attachments([]), [])

        obj_att = SimpleNamespace(
            url="//example.com/a.png",
            filename="a.png",
            content_type="image/png",
            size="1024",
            width="800",
            height=600,
        )
        dict_att = {
            "url": "http://example.com/doc.pdf",
            "filename": "doc.pdf",
            "content_type": "application/pdf",
            "size": 2048,
        }
        invalid_items = [
            None,
            {"url": ""},
            {"url": "   "},
            {"url": "ftp://example.com/file.zip"},
            {"url": "javascript:alert(1)"},
            SimpleNamespace(url="file:///etc/passwd"),
        ]

        result = extract_attachments([obj_att, dict_att, *invalid_items])
        self.assertEqual(len(result), 2)
        self.assertEqual(
            result[0],
            AttachmentMeta(
                url="https://example.com/a.png",
                filename="a.png",
                content_type="image/png",
                size=1024,
                width=800,
                height=600,
            ),
        )
        self.assertEqual(
            result[1],
            AttachmentMeta(
                url="http://example.com/doc.pdf",
                filename="doc.pdf",
                content_type="application/pdf",
                size=2048,
                width=0,
                height=0,
            ),
        )

    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("../../evil.png"), "evil.png")
        self.assertEqual(sanitize_filename("a:b*c?.txt"), "a_b_c_.txt")
        self.assertEqual(
            sanitize_filename("photo", content_type="image/jpeg"),
            "photo.jpg",
        )
        long_name = "x" * 120 + ".png"
        sanitized = sanitize_filename(long_name)
        self.assertLessEqual(len(sanitized), 80)
        self.assertTrue(sanitized.endswith(".png"))

    def test_resolve_upload_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            data_dir = root / "data"

            self.assertEqual(resolve_upload_dir(str(ws), data_dir), ws / ".qq_uploads")
            self.assertEqual(
                resolve_upload_dir(str(root / "missing"), data_dir),
                data_dir / "uploads",
            )
            self.assertEqual(resolve_upload_dir("", data_dir), data_dir / "uploads")

    def test_cleanup_old_uploads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upload_dir = Path(tmp)
            now = time.time()

            old_file = upload_dir / "old.png"
            old_file.write_bytes(b"old")
            os.utime(old_file, (now - 1000, now - 1000))

            newer_1 = upload_dir / "n1.png"
            newer_1.write_bytes(b"1")
            os.utime(newer_1, (now - 30, now - 30))

            newer_2 = upload_dir / "n2.png"
            newer_2.write_bytes(b"2")
            os.utime(newer_2, (now - 20, now - 20))

            newer_3 = upload_dir / "n3.png"
            newer_3.write_bytes(b"3")
            os.utime(newer_3, (now - 10, now - 10))

            subdir = upload_dir / "keep_dir"
            subdir.mkdir()

            removed = cleanup_old_uploads(
                upload_dir,
                max_age_seconds=500,
                max_files=2,
                now=now,
            )
            self.assertEqual(removed, 2)
            self.assertFalse(old_file.exists())
            self.assertFalse(newer_1.exists())
            self.assertTrue(newer_2.exists())
            self.assertTrue(newer_3.exists())
            self.assertTrue(subdir.is_dir())

    def test_format_attachments_prompt(self) -> None:
        default_prompt = t("attachment_default_prompt")

        only_att_result = AttachmentResult(
            downloaded=[
                DownloadedAttachment(
                    local_path="C:/ws/.qq_uploads/a.png",
                    original_name="a.png",
                    content_type="image/png",
                    size=2048,
                    width=1024,
                    height=768,
                )
            ],
            errors=[],
        )
        prompt_only_att = format_attachments_prompt("", only_att_result, default_prompt)
        self.assertTrue(prompt_only_att.startswith(default_prompt))
        self.assertIn("C:/ws/.qq_uploads/a.png", prompt_only_att)
        self.assertIn("1024x768", prompt_only_att)
        self.assertIn("2.0 KB", prompt_only_att)

        mixed_result = AttachmentResult(
            downloaded=only_att_result.downloaded,
            errors=["bad.png：network error"],
        )
        prompt_mixed = format_attachments_prompt("帮我看看", mixed_result, default_prompt)
        self.assertTrue(prompt_mixed.startswith("帮我看看"))
        self.assertIn("[部分附件下载失败]", prompt_mixed)
        self.assertIn("bad.png：network error", prompt_mixed)


class TestDownloadAttachments(unittest.IsolatedAsyncioTestCase):
    async def test_download_ok_oversize_and_partial_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            upload_dir = Path(tmp) / ".qq_uploads"
            metas = [
                AttachmentMeta(
                    url="https://example.com/ok.png",
                    filename="ok.png",
                    content_type="image/png",
                    size=10,
                ),
                AttachmentMeta(
                    url="https://example.com/huge.bin",
                    filename="huge.bin",
                    content_type="application/octet-stream",
                    size=2048,
                ),
                AttachmentMeta(
                    url="https://example.com/boom.png",
                    filename="boom.png",
                    content_type="image/png",
                    size=10,
                ),
            ]

            async def fake_fetcher(meta: AttachmentMeta, dest: Path, max_bytes: int) -> int:
                if meta.filename == "boom.png":
                    raise RuntimeError("boom error")
                payload = b"0123456789"
                dest.write_bytes(payload)
                return len(payload)

            res = await download_attachments(
                metas,
                upload_dir,
                max_bytes=1024,
                fetcher=fake_fetcher,
            )
            self.assertEqual(len(res.downloaded), 1)
            self.assertEqual(res.downloaded[0].original_name, "ok.png")
            self.assertEqual(res.downloaded[0].size, 10)
            self.assertTrue(Path(res.downloaded[0].local_path).is_file())

            self.assertEqual(len(res.errors), 2)
            self.assertTrue(any("huge.bin" in e for e in res.errors))
            self.assertTrue(any("boom.png" in e and "boom error" in e for e in res.errors))


class TestAgyClientModelLock(unittest.IsolatedAsyncioTestCase):
    def test_normalize_model_name(self) -> None:
        self.assertEqual(normalize_model_name("Gemini Helium (Low)"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("helium-low"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("氦轻"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("氢低"), "gemini-4-hydrogen-low")
        self.assertEqual(normalize_model_name("flash-low"), "gemini-4-hydrogen-low")
        for raw in ("default", "none", "auto", "", "  DEFAULT  ", None):
            self.assertEqual(normalize_model_name(raw), "")

    async def test_model_flag_passed_only_when_set(self) -> None:
        client = AgyClient(default_model="Gemini Helium (Low)")
        with patch.object(
            client, "_run", new=AsyncMock(return_value=('{"conversation_id":"conv-1"}', ""))
        ) as mock_run:
            await client.new_conversation("hi", "")
            self.assertIn("--model=gemini-helium-low", mock_run.call_args.args[0])

            await client.send_message("conv-1", "follow up")
            self.assertIn("--model=gemini-helium-low", mock_run.call_args.args[0])

        default_client = AgyClient(default_model="")
        with patch.object(
            default_client,
            "_run",
            new=AsyncMock(return_value=('{"conversation_id":"conv-2"}', "")),
        ) as mock_run:
            await default_client.new_conversation("hi", "")
            self.assertFalse(any(a.startswith("--model") for a in mock_run.call_args.args[0]))

            await default_client.send_message("conv-2", "follow up")
            self.assertFalse(any(a.startswith("--model") for a in mock_run.call_args.args[0]))


class TestAttachmentsAndModelCoordinator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.default_ws = self.root / "default_ws"
        self.default_ws.mkdir(parents=True, exist_ok=True)
        self.store = BridgeStore(db_path=self.root / "bridge.db")
        self.agy = MagicMock()
        self.agy.default_model = "Gemini Helium (Low)"
        self.agy.new_conversation = AsyncMock(return_value="conv-att-1")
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
            bridge_logger=logging.getLogger("test_attachments_and_model"),
        )

    async def asyncTearDown(self) -> None:
        self._tmpdir.cleanup()

    async def test_attachment_only_message_downloads_and_dispatches(self) -> None:
        async def fake_fetcher(meta: AttachmentMeta, dest: Path, max_bytes: int) -> int:
            dest.write_bytes(b"png-bytes")
            return 9

        async def wrapped_dl(attachments, upload_dir, **kwargs):
            kwargs["fetcher"] = fake_fetcher
            return await download_attachments(attachments, upload_dir, **kwargs)

        self.coordinator._attachment_downloader = wrapped_dl
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="",
            msg_id="m-att-only",
            attachments=[
                {
                    "url": "https://example.com/pic.png",
                    "filename": "pic.png",
                    "content_type": "image/png",
                    "size": 9,
                }
            ],
        )

        self.agy.new_conversation.assert_awaited_once()
        dispatched_prompt, dispatched_ws = self.agy.new_conversation.call_args.args
        self.assertEqual(dispatched_ws, str(self.default_ws))
        self.assertIn(t("attachment_default_prompt"), dispatched_prompt)
        self.assertIn(str(self.default_ws / ".qq_uploads"), dispatched_prompt)
        self.assertIn("pic.png", dispatched_prompt)

    async def test_text_and_attachment_message_merges_prompt(self) -> None:
        async def wrapped_dl(attachments, upload_dir, **kwargs):
            async def fake_fetcher(meta: AttachmentMeta, dest: Path, max_bytes: int) -> int:
                dest.write_bytes(b"data")
                return 4

            kwargs["fetcher"] = fake_fetcher
            return await download_attachments(attachments, upload_dir, **kwargs)

        self.coordinator._attachment_downloader = wrapped_dl
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="请解释这张图",
            msg_id="m-att-text",
            attachments=[
                {
                    "url": "https://example.com/chart.png",
                    "filename": "chart.png",
                    "content_type": "image/png",
                    "size": 4,
                }
            ],
        )

        dispatched_prompt = self.agy.new_conversation.call_args.args[0]
        self.assertTrue(dispatched_prompt.startswith("请解释这张图"))
        self.assertIn("chart.png", dispatched_prompt)

    async def test_all_attachments_failed_without_text_skips_agy_and_busy(self) -> None:
        failed_result = AttachmentResult(downloaded=[], errors=["a.png：timeout"])
        self.coordinator._attachment_downloader = AsyncMock(return_value=failed_result)
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="",
            msg_id="m-att-fail",
            attachments=[
                {
                    "url": "https://example.com/a.png",
                    "filename": "a.png",
                    "content_type": "image/png",
                }
            ],
        )

        self.agy.new_conversation.assert_not_awaited()
        self.assertEqual(
            self.sent_replies[-1][2],
            t("attachment_all_failed", errors="a.png：timeout"),
        )
        sess = self.store.get_session("c2c:user-ok")
        self.assertIsNone(sess)

    async def test_unauthorized_user_image_only_blocked_and_recorded(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="stranger",
            author_openid="stranger-openid",
            content="",
            msg_id="m-unauth-img",
            attachments=[
                {
                    "url": "https://example.com/pic.png",
                    "filename": "pic.png",
                    "content_type": "image/png",
                }
            ],
        )

        self.agy.new_conversation.assert_not_awaited()
        self.assertEqual(self.sent_replies, [])
        self.assertTrue(
            any(
                item["openid"] == "stranger-openid"
                for item in self.coordinator.recent_unauthorized
            )
        )

    async def test_model_command_and_status_output(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/model",
            msg_id="m-model-get",
        )
        self.assertIn("gemini-helium-low", self.sent_replies[-1][2])

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/model flash",
            msg_id="m-model-flash",
        )
        self.assertEqual(
            self.coordinator.resolve_model_for_workspace(str(self.default_ws)),
            "flash",
        )
        self.assertIn("flash", self.sent_replies[-1][2])

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/status",
            msg_id="m-status-v070",
        )
        status_reply = self.sent_replies[-1][2]
        self.assertIn(BRIDGE_VERSION, status_reply)
        self.assertIn("1.0.0", status_reply)
        self.assertIn("flash", status_reply)

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/model default",
            msg_id="m-model-default",
        )
        self.assertEqual(
            self.coordinator.resolve_model_for_workspace(str(self.default_ws)),
            "",
        )
        self.assertIn("跟随 Antigravity 默认", self.sent_replies[-1][2])

    async def test_workspace_model_isolation_and_config_file(self) -> None:
        ws_qq = self.root / "qq_ws"
        ws_other = self.root / "other_ws"
        ws_qq.mkdir(parents=True, exist_ok=True)
        ws_other.mkdir(parents=True, exist_ok=True)

        # Workspace-local .agy-qqbot.json pins ws_qq to gemini-helium-low, while fallback is flash-low
        save_workspace_model_config(str(ws_qq), "氦轻")
        self.assertEqual(load_workspace_model_config(str(ws_qq)), "gemini-helium-low")
        self.assertIsNone(load_workspace_model_config(str(ws_other)))

        self.agy.default_model = DEFAULT_FLASH_LOW_MODEL
        self.assertEqual(
            self.coordinator.resolve_model_for_workspace(str(ws_qq)),
            "gemini-helium-low",
        )
        self.assertEqual(
            self.coordinator.resolve_model_for_workspace(str(ws_other)),
            "gemini-4-hydrogen-low",
        )

        # Dispatch in ws_qq passes explicit model='gemini-helium-low'
        self.store.upsert_session(
            qq_key="c2c:user-ok",
            chat_type="c2c",
            target_id="user-ok",
            conversation_id="",
            workspace_path=str(ws_qq),
            last_msg_id="m-seed-ws",
            busy=0,
        )
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="测试隔离",
            msg_id="m-iso-1",
        )
        self.agy.new_conversation.assert_awaited_once_with(
            "测试隔离",
            str(ws_qq),
            model="gemini-helium-low",
        )

        # Switching model via /model in ws_qq updates ws_qq and syncs .agy-qqbot.json,
        # without changing ws_other's resolved model!
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="user-ok",
            author_openid="user-ok",
            content="/model 霓虹中",
            msg_id="m-iso-2",
        )
        self.assertEqual(
            self.coordinator.resolve_model_for_workspace(str(ws_qq)),
            "gemini-4-neon-medium",
        )
        self.assertEqual(
            load_workspace_model_config(str(ws_qq)),
            "gemini-4-neon-medium",
        )
        self.assertEqual(
            self.coordinator.resolve_model_for_workspace(str(ws_other)),
            "gemini-4-hydrogen-low",
        )
        self.assertTrue((ws_qq / WORKSPACE_CONFIG_FILENAME).is_file())

    def test_sidecar_json_default_model_has_non_empty_default_value(self) -> None:
        sidecar_path = SIDECAR_DIR / "sidecar.json"
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        args = data.get("arguments", [])
        model_arg = next((a for a in args if a.get("key") == "default_model"), None)
        self.assertIsNotNone(model_arg)
        default_val = model_arg.get("string_arg", {}).get("default_value", "")
        self.assertEqual(default_val, "gemini-4-hydrogen-low")


class TestModelPresetsAndPersistence(unittest.TestCase):
    def test_normalize_model_name_indices_and_sentinels(self) -> None:
        expected_by_index = {str(p["index"]): str(p["model"]) for p in MODEL_PRESETS}
        self.assertEqual(len(expected_by_index), 12)
        for idx in range(1, 13):
            key = str(idx)
            self.assertEqual(normalize_model_name(key), expected_by_index[key])

        for sentinel in ("0", "默认", "跟随默认", "reset", "DEFAULT", "  None  ", ""):
            self.assertEqual(normalize_model_name(sentinel), "")

    def test_normalize_model_name_aliases_and_passthrough(self) -> None:
        self.assertEqual(normalize_model_name("氢低"), "gemini-4-hydrogen-low")
        self.assertEqual(normalize_model_name("FLASH-LOW"), "gemini-4-hydrogen-low")
        self.assertEqual(normalize_model_name("氦低"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("氦轻"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("Gemini Helium (Low)"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("helium-low"), "gemini-helium-low")
        self.assertEqual(normalize_model_name("霓虹中"), "gemini-4-neon-medium")
        self.assertEqual(normalize_model_name("碳高"), "gemini-4-carbon-high")
        self.assertEqual(normalize_model_name("gemini helium (high)"), "gemini-helium-high")
        self.assertEqual(normalize_model_name("custom-model-v9"), "custom-model-v9")

    def test_format_model_menu_contains_presets_and_indicator(self) -> None:
        menu = format_model_menu("gemini-4-neon-medium")
        self.assertIn(f"当前工作区锁定模型：{format_model_display('gemini-4-neon-medium')}", menu)
        self.assertIn("0. 默认 / default / 跟随默认", menu)
        for preset in MODEL_PRESETS:
            self.assertIn(f"{preset['index']}. {preset['label']}", menu)

        default_menu = format_model_menu("")
        self.assertIn("当前工作区锁定模型：跟随 Antigravity 默认", default_menu)

    def test_prefs_persistence_and_set_default_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(load_prefs(data_dir), {})

            save_prefs(data_dir, {"default_model": "gemini-helium-low", "extra": 1})
            self.assertEqual(
                load_prefs(data_dir),
                {"default_model": "gemini-helium-low", "extra": 1},
            )

            store = BridgeStore(data_dir / "bridge.db")
            agy = SimpleNamespace(default_model="")
            coordinator = BridgeCoordinator(
                store=store,
                agy=agy,
                allowed_openids={"user-ok"},
                send_reply_fn=AsyncMock(),
                bridge_logger=logging.getLogger("test_prefs"),
                data_dir=data_dir,
            )
            resolved = coordinator.set_default_model("霓虹中")
            self.assertEqual(resolved, "gemini-4-neon-medium")
            self.assertEqual(agy.default_model, "gemini-4-neon-medium")
            self.assertEqual(
                json.loads((data_dir / "prefs.json").read_text(encoding="utf-8"))[
                    "default_model"
                ],
                "gemini-4-neon-medium",
            )

            cleared = coordinator.set_default_model("0")
            self.assertEqual(cleared, "")
            self.assertEqual(agy.default_model, "")
            saved = json.loads((data_dir / "prefs.json").read_text(encoding="utf-8"))
            self.assertIn("default_model", saved)
            self.assertEqual(saved["default_model"], "")

    def test_enforce_single_instance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "bridge.pid"
            killed: list[int] = []

            # No existing pid file -> writes current pid, returns None
            result = enforce_single_instance(
                pid_file,
                current_pid=1001,
                killer=killed.append,
                process_verifier=lambda _p: True,
            )
            self.assertIsNone(result)
            self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "1001")
            self.assertEqual(killed, [])

            # Existing pid file with same pid -> does not call killer, returns None
            result = enforce_single_instance(
                pid_file,
                current_pid=1001,
                killer=killed.append,
                process_verifier=lambda _p: True,
            )
            self.assertIsNone(result)
            self.assertEqual(killed, [])

            # Existing pid file with different pid -> kills old pid, overwrites, returns old pid
            result = enforce_single_instance(
                pid_file,
                current_pid=2002,
                killer=killed.append,
                process_verifier=lambda _p: True,
            )
            self.assertEqual(result, 1001)
            self.assertEqual(killed, [1001])
            self.assertEqual(pid_file.read_text(encoding="utf-8").strip(), "2002")


class TestModelIpcEndpoint(unittest.IsolatedAsyncioTestCase):
    async def test_post_api_model_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            store = BridgeStore(data_dir / "bridge.db")
            agy = SimpleNamespace(default_model="")
            coordinator = BridgeCoordinator(
                store=store,
                agy=agy,
                allowed_openids={"user-ok"},
                send_reply_fn=AsyncMock(),
                bridge_logger=logging.getLogger("test_api_model"),
                data_dir=data_dir,
            )
            runner, _site, port, token, _ipc_path = await start_ipc_server(
                coordinator, data_dir, preferred_port=0
            )
            auth = {"X-Bridge-Token": token}
            try:
                async with ClientSession() as session:
                    # Valid model update (index 8 -> gemini-4-neon-medium)
                    async with session.post(
                        f"http://127.0.0.1:{port}/api/model",
                        headers=auth,
                        json={"model": "8"},
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        body = await resp.json()
                        self.assertEqual(body["ok"], True)
                        self.assertEqual(body["default_model"], "gemini-4-neon-medium")
                        self.assertIn("gemini-4-neon-medium", body["display"])
                    self.assertEqual(coordinator.agy.default_model, "gemini-4-neon-medium")
                    saved = json.loads((data_dir / "prefs.json").read_text(encoding="utf-8"))
                    self.assertEqual(saved["default_model"], "gemini-4-neon-medium")

                    # Missing model -> 400
                    async with session.post(
                        f"http://127.0.0.1:{port}/api/model",
                        headers=auth,
                        json={},
                    ) as resp:
                        self.assertEqual(resp.status, 400)

                    # Invalid JSON -> 400
                    async with session.post(
                        f"http://127.0.0.1:{port}/api/model",
                        data="{not-json",
                        headers={**auth, "Content-Type": "application/json"},
                    ) as resp:
                        self.assertEqual(resp.status, 400)
            finally:
                await runner.cleanup()
                coordinator.shutdown()


if __name__ == "__main__":
    unittest.main()
