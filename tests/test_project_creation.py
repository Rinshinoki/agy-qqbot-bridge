"""Unit tests for P2 (v1.0.0) project creation, workspace registration, and /newproject command."""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO_ROOT / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

import aiohttp  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from main import BridgeCoordinator, create_ipc_app  # noqa: E402
from store import BridgeStore  # noqa: E402
import workspace_manager as wm  # noqa: E402


class TestProjectNameAndRegistration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.projects_root = self.root / "demo_workspaces"
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self.default_ws = self.projects_root / "QQbot"
        self.default_ws.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_sanitize_project_name_valid_and_invalid(self) -> None:
        self.assertEqual(wm.sanitize_project_name("my-app_01"), "my-app_01")
        self.assertEqual(wm.sanitize_project_name("我的新项目"), "我的新项目")
        self.assertEqual(wm.sanitize_project_name("demo:app*"), "demoapp")
        for bad in ("", "   ", "../escape", "a/b", "a\\b", "CON", "nul", "???"):
            with self.assertRaises(wm.WorkspaceManagerError):
                wm.sanitize_project_name(bad)

    def test_register_workspace_fallback_to_project_json_and_idempotent(self) -> None:
        folder = self.projects_root / "fresh-project"
        folder.mkdir()
        with patch.object(wm, "_try_official_create_project", return_value=None):
            res1 = wm.register_workspace_project(
                folder,
                name="fresh-project",
                projects_dir=self.projects_dir,
            )
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["already_registered"])
        self.assertEqual(res1["registration_method"], "project_json")
        self.assertTrue(res1["verified"])

        # Project JSON exists and is discoverable via list_workspaces / find_workspace
        ws = wm.find_workspace(res1["project_id"], projects_dir=self.projects_dir)
        self.assertIsNotNone(ws)
        assert ws is not None
        self.assertEqual(ws["name"], "fresh-project")
        self.assertEqual(Path(ws["primary_folder"]).resolve(), folder.resolve())

        # Second call on the same folder must reuse existing registration idempotently
        res2 = wm.register_workspace_project(
            folder,
            name="fresh-project",
            projects_dir=self.projects_dir,
        )
        self.assertTrue(res2["already_registered"])
        self.assertEqual(res2["registration_method"], "existing")
        self.assertEqual(res2["project_id"], res1["project_id"])
        self.assertEqual(len(list(self.projects_dir.glob("*.json"))), 1)

    def test_register_workspace_prefers_official_rpc_when_available(self) -> None:
        folder = self.projects_root / "rpc-project"
        folder.mkdir()
        with patch.object(
            wm,
            "_try_official_create_project",
            return_value={"project_id": "proj-official-1", "name": "rpc-project"},
        ):
            res = wm.register_workspace_project(
                folder,
                name="rpc-project",
                projects_dir=self.projects_dir,
            )
        self.assertEqual(res["project_id"], "proj-official-1")
        self.assertEqual(res["registration_method"], "official_rpc")
        self.assertEqual(len(list(self.projects_dir.glob("*.json"))), 0)

    def test_create_project_creates_pure_empty_dir_by_default(self) -> None:
        with patch.object(wm, "_try_official_create_project", return_value=None):
            res = wm.create_project(
                "clean-app",
                default_workspace=str(self.default_ws),
                projects_dir=self.projects_dir,
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["folder_created"])
        proj_dir = Path(res["workspace_folder"])
        self.assertTrue(proj_dir.is_dir())
        # Pure empty directory: no template files generated
        self.assertEqual(list(proj_dir.iterdir()), [])
        self.assertNotIn("conversation", res)

    def test_create_project_with_pin_model_and_initial_prompt(self) -> None:
        fake_conv = {
            "ok": True,
            "conversation_id": "conv-init-9999",
            "project_id": "pid-mock",
            "workspace_name": "ai-tool",
            "workspace_folder": str((self.projects_root / "ai-tool").resolve()),
            "model": "gemini-helium-medium",
            "model_display": "Gemini Helium (Medium)",
            "title": "ai-tool 初始化",
            "via": "conversation_service",
            "watched": True,
            "task_id": 7,
        }
        with (
            patch.object(wm, "_try_official_create_project", return_value=None),
            patch.object(wm, "create_conversation", return_value=fake_conv) as mock_cc,
        ):
            res = wm.create_project(
                "ai-tool",
                default_workspace=str(self.default_ws),
                prompt="搭建 CLI 脚手架",
                complexity="medium",
                pin_model="氦轻",
                projects_dir=self.projects_dir,
            )
        proj_dir = Path(res["workspace_folder"])
        self.assertTrue((proj_dir / ".agy-qqbot.json").is_file())
        self.assertEqual(res["pinned_model"], "gemini-helium-low")
        self.assertIn("conversation", res)
        self.assertEqual(res["conversation"]["conversation_id"], "conv-init-9999")
        mock_cc.assert_called_once()

        reply = wm.format_create_project_reply(res)
        self.assertIn("ai-tool", reply)
        self.assertIn("conv-ini", reply)
        self.assertIn("/attach 7", reply)


class TestNewProjectCommandAndApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.projects_root = self.root / "demo_workspaces"
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self.ws = self.projects_root / "QQbot"
        self.ws.mkdir(parents=True, exist_ok=True)

        self.store = BridgeStore(db_path=self.root / "bridge.db")
        self.agy = MagicMock()
        self.agy.default_model = "gemini-4-hydrogen-low"
        self.agy.new_conversation = AsyncMock(return_value="conv-main-1")
        self.agy.send_message = AsyncMock(return_value=None)
        self.sent: list[tuple[str, str, str, str, int]] = []

        async def record(chat_type: str, target_id: str, content: str, msg_id: str, msg_seq: int) -> None:
            self.sent.append((chat_type, target_id, content, msg_id, msg_seq))

        self.coordinator = BridgeCoordinator(
            store=self.store,
            agy=self.agy,
            allowed_openids={"u1"},
            default_workspace=str(self.ws),
            send_reply_fn=record,
            bridge_logger=logging.getLogger("test_newproject"),
            data_dir=self.root,
            progress_hint_seconds=0,
            task_timeout_seconds=0,
        )

    async def asyncTearDown(self) -> None:
        self.coordinator.shutdown()
        self._tmpdir.cleanup()

    async def test_newproject_usage_when_no_args(self) -> None:
        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="u1",
            author_openid="u1",
            content="/newproject",
            msg_id="m1",
        )
        self.assertEqual(len(self.sent), 1)
        self.assertIn("用法：/newproject", self.sent[0][2])
        self.assertIn(str(self.projects_root), self.sent[0][2])

    async def test_newproject_command_with_prompt_registers_watched_task(self) -> None:
        def fake_create_project(name: str, **kwargs):
            return wm.create_project(
                name,
                projects_dir=self.projects_dir,
                prefer_official=False,
                **kwargs,
            )

        fake_conv = {
            "ok": True,
            "conversation_id": "conv-np-12345678",
            "project_id": "proj-x",
            "workspace_name": "我的 新项目",
            "workspace_folder": str((self.projects_root / "我的 新项目").resolve()),
            "model": "gemini-4-hydrogen-low",
            "model_display": "Gemini 4 Hydrogen (Low)",
            "title": "我的 新项目 初始化",
            "via": "conversation_service",
            "watched": False,
        }

        with (
            patch("main.create_agy_project", side_effect=fake_create_project),
            patch.object(wm, "create_conversation", return_value=fake_conv),
        ):
            await self.coordinator.handle_incoming_message(
                chat_type="c2c",
                target_id="u1",
                author_openid="u1",
                content='/np "我的 新项目" 帮我规划目录并写 README',
                msg_id="m2",
            )

        self.assertEqual(len(self.sent), 1)
        reply = self.sent[0][2]
        self.assertIn("我的 新项目", reply)
        self.assertIn("conv-np-", reply)
        self.assertIn("/attach 1", reply)

        tasks = self.store.list_watched_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["conversation_id"], "conv-np-12345678")
        self.assertEqual(tasks[0]["qq_key"], "c2c:u1")

    async def test_api_projects_endpoint_creates_project_and_watches_task(self) -> None:
        token = "test-tok"
        app = create_ipc_app(self.coordinator, token=token, data_dir=self.root)
        async with TestClient(TestServer(app)) as client:
            def fake_create_project(name: str, **kwargs):
                return wm.create_project(
                    name,
                    projects_dir=self.projects_dir,
                    prefer_official=False,
                    **kwargs,
                )

            fake_conv = {
                "ok": True,
                "conversation_id": "conv-api-87654321",
                "project_id": "proj-api",
                "workspace_name": "api-proj",
                "workspace_folder": str((self.projects_root / "api-proj").resolve()),
                "model": "default",
                "model_display": "跟随 Antigravity 默认",
                "title": "api-proj 初始化",
                "via": "conversation_service",
                "watched": False,
            }

            # Missing name -> 400
            resp = await client.post(
                "/api/projects",
                json={},
                headers={"X-Bridge-Token": token},
            )
            self.assertEqual(resp.status, 400)

            with (
                patch("main.create_agy_project", side_effect=fake_create_project),
                patch.object(wm, "create_conversation", return_value=fake_conv),
            ):
                resp = await client.post(
                    "/api/projects",
                    json={
                        "name": "api-proj",
                        "prompt": "开始初始化",
                        "qq_key": "c2c:u1",
                    },
                    headers={"X-Bridge-Token": token},
                )
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                self.assertTrue(data["ok"])
                self.assertTrue(data["folder_created"])
                self.assertTrue(data["conversation"]["watched"])
                self.assertEqual(data["conversation"]["task_id"], 1)

        self.assertTrue((self.projects_root / "api-proj").is_dir())
        self.assertEqual(list((self.projects_root / "api-proj").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
