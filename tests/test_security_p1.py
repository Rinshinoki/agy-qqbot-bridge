"""Unit tests for Security Hardening P1:
- H3 / M1: workspace, /cd, and outbound send-file root whitelist
- H4: removal of cmd.exe fallback in AgyClient / workspace_manager
- M5: '--' option terminator before agentapi positional arguments
- M6: randomized temp filename in save_workspace_model_config
"""

from __future__ import annotations

import json
import os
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

import agy_client
import main as bridge_main
import workspace_manager as wm
from store import BridgeStore


class TestAllowedRootsHelpersAndWorkspaceGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_allowed = tempfile.TemporaryDirectory()
        self._tmp_outside = tempfile.TemporaryDirectory()
        self.allowed_parent = Path(self._tmp_allowed.name)
        self.projects_dir = self.allowed_parent / "projects_meta"
        self.projects_dir.mkdir()
        self.ws_root = self.allowed_parent / "work" / "ProjA"
        self.ws_sibling = self.allowed_parent / "work" / "ProjB"
        self.ws_root.mkdir(parents=True)
        self.ws_sibling.mkdir(parents=True)
        self.outside_dir = Path(self._tmp_outside.name) / "secret_dir"
        self.outside_dir.mkdir(parents=True)

        (self.projects_dir / "proj-a.json").write_text(
            json.dumps(
                {
                    "id": "proj-a",
                    "name": "ProjA",
                    "projectResources": {"resources": [{"folderUri": self.ws_root.as_uri()}]},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp_allowed.cleanup()
        self._tmp_outside.cleanup()

    def test_parse_allowed_roots_handles_unset_and_separators(self) -> None:
        self.assertEqual(wm.parse_allowed_roots(""), [])
        self.assertEqual(wm.parse_allowed_roots("none"), [])
        self.assertEqual(wm.parse_allowed_roots("DEFAULT"), [])
        parsed = wm.parse_allowed_roots(f"{self.ws_root}; {self.ws_sibling},{self.ws_root}")
        self.assertEqual(parsed, [self.ws_root.resolve(), self.ws_sibling.resolve()])

    def test_resolve_workspace_directory_allows_registered_and_sibling_but_blocks_outside(self) -> None:
        with mock.patch.dict(os.environ, {"QQ_ALLOWED_ROOTS": "none", "QQ_DEFAULT_WORKSPACE": ""}, clear=False):
            # Registered workspace succeeds
            p_reg, meta = wm.resolve_workspace_directory("ProjA", projects_dir=self.projects_dir)
            self.assertEqual(p_reg, self.ws_root.resolve())
            self.assertIsNotNone(meta)

            # Sibling directory inside parent succeeds (supports /newproject)
            p_sib, _ = wm.resolve_workspace_directory(str(self.ws_sibling), projects_dir=self.projects_dir)
            self.assertEqual(p_sib, self.ws_sibling.resolve())

            # Unrelated directory outside allowed roots is blocked
            with self.assertRaises(wm.WorkspaceManagerError) as ctx:
                wm.resolve_workspace_directory(str(self.outside_dir), projects_dir=self.projects_dir)
            self.assertIn("outside allowed", str(ctx.exception).lower())

    def test_explicit_allowed_roots_overrides_default_and_blocks_registered_outside(self) -> None:
        with mock.patch.dict(os.environ, {"QQ_ALLOWED_ROOTS": str(self.ws_sibling)}, clear=False):
            # Explicitly allowed directory works
            p_ok, _ = wm.resolve_workspace_directory(str(self.ws_sibling), projects_dir=self.projects_dir)
            self.assertEqual(p_ok, self.ws_sibling.resolve())

            # Even a registered workspace outside explicit QQ_ALLOWED_ROOTS is blocked
            with self.assertRaises(wm.WorkspaceManagerError):
                wm.resolve_workspace_directory("ProjA", projects_dir=self.projects_dir)


class TestCdAndSendFileRootWhitelist(AioHTTPTestCase):
    async def get_application(self):
        self._tmp_base = tempfile.TemporaryDirectory()
        self._tmp_outside = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp_base.name)
        self.ws_main = self.base_dir / "work" / "MainWS"
        self.ws_sibling = self.base_dir / "work" / "SiblingWS"
        self.data_dir = self.base_dir / "plugin_data"
        self.ws_main.mkdir(parents=True)
        self.ws_sibling.mkdir(parents=True)
        self.data_dir.mkdir(parents=True)

        self.outside_dir = Path(self._tmp_outside.name) / "outside"
        self.outside_dir.mkdir(parents=True)

        self.store = BridgeStore(self.data_dir / "bridge.db")
        self.sent_replies: list[tuple[str, str, str, str, int]] = []
        self.sent_files: list[Path] = []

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
            self.sent_files.append(file_path)
            return {"mode": "passive", "via": "qq_v2_base64"}

        class _FakeAgy:
            default_model = "gemini-4-hydrogen-low"

        self.coord = bridge_main.BridgeCoordinator(
            store=self.store,
            agy=_FakeAgy(),
            allowed_openids={"u1"},
            default_workspace=str(self.ws_main),
            send_reply_fn=_send_reply,
            send_file_fn=_send_file,
            data_dir=self.data_dir,
            progress_hint_seconds=0,
            task_timeout_seconds=0,
        )
        self.store.upsert_session(
            qq_key="c2c:u1",
            chat_type="c2c",
            target_id="u1",
            conversation_id="conv-1",
            workspace_path=str(self.ws_main),
            last_msg_id="m0",
            busy=0,
        )
        return bridge_main.create_ipc_app(self.coord, token="tok-p1", data_dir=self.data_dir)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.coord.shutdown()
        self._tmp_base.cleanup()
        self._tmp_outside.cleanup()

    async def test_cd_blocks_outside_root_and_allows_sibling(self) -> None:
        with mock.patch.dict(os.environ, {"QQ_ALLOWED_ROOTS": "none"}, clear=False):
            # Blocked outside root
            await self.coord.handle_incoming_message(
                chat_type="c2c",
                target_id="u1",
                author_openid="u1",
                content=f"/cd {self.outside_dir}",
                msg_id="m1",
            )
            self.assertIn("拒绝切换工作目录", self.sent_replies[-1][2])
            sess = self.store.get_session("c2c:u1")
            self.assertEqual(Path(sess["workspace_path"]).resolve(), self.ws_main.resolve())

            # Allowed sibling directory under default_workspace.parent
            await self.coord.handle_incoming_message(
                chat_type="c2c",
                target_id="u1",
                author_openid="u1",
                content=f"/cd {self.ws_sibling}",
                msg_id="m2",
            )
            self.assertIn("已切换工作目录", self.sent_replies[-1][2])
            sess = self.store.get_session("c2c:u1")
            self.assertEqual(Path(sess["workspace_path"]).resolve(), self.ws_sibling.resolve())

    async def test_send_file_blocks_outside_allowed_roots(self) -> None:
        outside_file = self.outside_dir / "leak.txt"
        outside_file.write_text("secret", encoding="utf-8")
        inside_file = self.ws_main / "report.txt"
        inside_file.write_text("ok", encoding="utf-8")

        with mock.patch.dict(os.environ, {"QQ_ALLOWED_ROOTS": "none"}, clear=False):
            resp_bad = await self.client.post(
                "/api/send-file",
                headers={"X-Bridge-Token": "tok-p1"},
                json={"file_path": str(outside_file)},
            )
            self.assertEqual(resp_bad.status, 403)
            body_bad = await resp_bad.json()
            self.assertFalse(body_bad["ok"])
            self.assertEqual(body_bad["error_code"], "path_not_allowed")

            resp_ok = await self.client.post(
                "/api/send-file",
                headers={"X-Bridge-Token": "tok-p1"},
                json={"file_path": str(inside_file)},
            )
            self.assertEqual(resp_ok.status, 200)
            self.assertTrue((await resp_ok.json())["ok"])


class TestSubprocessAndTempFileHardening(unittest.IsolatedAsyncioTestCase):
    def test_no_cmd_exe_fallback_when_bat_unwrap_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_bat = Path(tmp) / "fake_agentapi.bat"
            bad_bat.write_text("@echo off\necho hello\n", encoding="utf-8")
            client = agy_client.AgyClient(agentapi_bin=str(bad_bat))
            with mock.patch.object(agy_client.os, "name", "nt"):
                with self.assertRaises(agy_client.AgyClientError) as ctx:
                    client._resolve_command(["send-message", "--", "cid", "hi"])
            self.assertIn("cmd.exe", str(ctx.exception).lower())

            # workspace_manager._run_agentapi_sync also raises WorkspaceManagerError without spawning cmd.exe
            with mock.patch.dict(os.environ, {"AGENTAPI_BIN": str(bad_bat)}, clear=False):
                with mock.patch.object(agy_client.os, "name", "nt"):
                    with self.assertRaises(wm.WorkspaceManagerError) as wm_ctx:
                        wm._run_agentapi_sync(["send-message", "--", "cid", "hi"])
            self.assertIn("cmd.exe", str(wm_ctx.exception).lower())

    async def test_agentapi_inserts_double_dash_before_positional_args(self) -> None:
        client = agy_client.AgyClient(agentapi_bin="agentapi", default_model="gemini-helium-low")
        recorded: list[list[str]] = []

        async def _fake_run(args: list[str], cwd: str | None = None):
            recorded.append(list(args))
            return '{"conversation_id": "conv-123"}', ""

        client._run = _fake_run  # type: ignore[method-assign]

        cid = await client.new_conversation("--dangerous-flag prompt")
        self.assertEqual(cid, "conv-123")
        self.assertEqual(
            recorded[0],
            ["new-conversation", "--model=gemini-helium-low", "--", "--dangerous-flag prompt"],
        )

        await client.send_message("conv-123", "--another-flag body")
        self.assertEqual(
            recorded[1],
            ["send-message", "--as-user", "--model=gemini-helium-low", "--", "conv-123", "--another-flag body"],
        )

    def test_save_workspace_model_config_uses_randomized_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Pre-create the old predictable temp filename to prove it is never touched
            legacy_tmp = ws / ".agy-qqbot.json.tmp"
            legacy_tmp.write_text("legacy-sentinel", encoding="utf-8")

            ok = agy_client.save_workspace_model_config(str(ws), "gemini-helium-low")
            self.assertTrue(ok)
            self.assertEqual(legacy_tmp.read_text(encoding="utf-8"), "legacy-sentinel")
            cfg = json.loads((ws / ".agy-qqbot.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["model"], "gemini-helium-low")
            # No new stray .tmp files left behind
            leftover = [p.name for p in ws.iterdir() if p.name.endswith(".tmp") and p.name != ".agy-qqbot.json.tmp"]
            self.assertEqual(leftover, [])


if __name__ == "__main__":
    unittest.main()
