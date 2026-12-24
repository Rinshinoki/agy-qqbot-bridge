"""Unit tests for stale-conversation auto-recovery and P0 cross-workspace manager."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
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
from agy_client import AgyClient, AgyClientError  # noqa: E402
from main import BridgeCoordinator, start_ipc_server  # noqa: E402
from store import BridgeStore  # noqa: E402
import workspace_manager as wm  # noqa: E402


class TestStaleConversationRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.ws = self.root / "QQbot"
        self.ws.mkdir(parents=True, exist_ok=True)
        (self.ws / ".agy-qqbot.json").write_text(
            json.dumps({"model": "gemini-helium-low"}),
            encoding="utf-8",
        )
        self.store = BridgeStore(db_path=self.root / "bridge.db")
        self.agy = MagicMock()
        self.agy.default_model = "gemini-4-hydrogen-low"
        self.agy.new_conversation = AsyncMock(return_value="conv-recovered-1")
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
            bridge_logger=logging.getLogger("test_recovery"),
            data_dir=self.root,
            progress_hint_seconds=0,
            task_timeout_seconds=0,
        )

    async def asyncTearDown(self) -> None:
        self.coordinator.shutdown()
        self._tmpdir.cleanup()

    async def test_auto_recreates_conversation_on_trajectory_not_found(self) -> None:
        self.store.upsert_session(
            qq_key="c2c:u1",
            chat_type="c2c",
            target_id="u1",
            conversation_id="conv-deleted-in-ui",
            workspace_path=str(self.ws),
            last_msg_id="m0",
            busy=0,
        )
        self.agy.send_message = AsyncMock(
            side_effect=AgyClientError(
                'agentapi send-message failed (exit 1): rpc error: code = NotFound desc = not_found: trajectory not found: conv-deleted-in-ui'
            )
        )

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="u1",
            author_openid="u1",
            content="你好还在吗",
            msg_id="m1",
        )

        self.agy.new_conversation.assert_awaited_once_with(
            "你好还在吗",
            str(self.ws),
            model="gemini-helium-low",
        )
        sess = self.store.get_session("c2c:u1")
        self.assertIsNotNone(sess)
        self.assertEqual(sess["conversation_id"], "conv-recovered-1")
        self.assertEqual(sess["busy"], 1)
        self.assertEqual(self.sent, [])

    async def test_compact_on_deleted_conversation_clears_binding_and_notifies(self) -> None:
        self.store.upsert_session(
            qq_key="c2c:u1",
            chat_type="c2c",
            target_id="u1",
            conversation_id="conv-deleted-in-ui",
            workspace_path=str(self.ws),
            last_msg_id="m0",
            busy=0,
        )
        self.agy.send_message = AsyncMock(
            side_effect=AgyClientError("rpc error: code = NotFound desc = trajectory not found")
        )

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="u1",
            author_openid="u1",
            content="/compact",
            msg_id="m2",
        )

        self.agy.new_conversation.assert_not_awaited()
        sess = self.store.get_session("c2c:u1")
        self.assertIsNone(sess["conversation_id"])
        self.assertEqual(sess["busy"], 0)
        self.assertIn("删除", self.sent[-1][2])

    async def test_non_notfound_error_preserves_conversation_binding(self) -> None:
        self.store.upsert_session(
            qq_key="c2c:u1",
            chat_type="c2c",
            target_id="u1",
            conversation_id="conv-live",
            workspace_path=str(self.ws),
            last_msg_id="m0",
            busy=0,
        )
        self.agy.send_message = AsyncMock(
            side_effect=AgyClientError("connection refused")
        )

        await self.coordinator.handle_incoming_message(
            chat_type="c2c",
            target_id="u1",
            author_openid="u1",
            content="ping",
            msg_id="m3",
        )

        self.agy.new_conversation.assert_not_awaited()
        sess = self.store.get_session("c2c:u1")
        self.assertEqual(sess["conversation_id"], "conv-live")
        self.assertEqual(sess["busy"], 0)
        self.assertIn("调用 Antigravity 失败", self.sent[-1][2])


class TestWorkspaceManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()
        self.app_data_dir = self.root / "app_data"
        self.app_data_dir.mkdir()

        self.ws_a = self.root / "workspaces" / "AlphaProj"
        self.ws_b = self.root / "workspaces" / "BetaProj"
        self.ws_a.mkdir(parents=True)
        self.ws_b.mkdir(parents=True)
        (self.ws_a / ".agy-qqbot.json").write_text(
            json.dumps({"model": "gemini-helium-low", "projects_root": str(self.root / "workspaces")}),
            encoding="utf-8",
        )

        (self.projects_dir / "proj-a.json").write_text(
            json.dumps(
                {
                    "id": "proj-a",
                    "name": "AlphaProj",
                    "projectResources": {"resources": [{"folderUri": self.ws_a.as_uri()}]},
                }
            ),
            encoding="utf-8",
        )
        (self.projects_dir / "proj-b.json").write_text(
            json.dumps(
                {
                    "id": "proj-b",
                    "name": "BetaProj",
                    "projectResources": {"resources": [{"folderUri": self.ws_b.as_uri()}]},
                }
            ),
            encoding="utf-8",
        )
        (self.projects_dir / "default-cli-project.json").write_text(
            json.dumps({"id": "default-cli", "name": "Default CLI"}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_discover_and_find_workspaces(self) -> None:
        listed = wm.list_workspaces(projects_dir=self.projects_dir)
        self.assertEqual([w["name"] for w in listed], ["AlphaProj", "BetaProj"])
        self.assertEqual(listed[0]["pinned_model"], "gemini-helium-low")
        self.assertTrue(listed[0]["exists"])

        self.assertEqual(wm.find_workspace("proj-b", projects_dir=self.projects_dir)["name"], "BetaProj")
        self.assertEqual(wm.find_workspace("alpha", projects_dir=self.projects_dir)["project_id"], "proj-a")
        self.assertEqual(wm.find_workspace(str(self.ws_b), projects_dir=self.projects_dir)["project_id"], "proj-b")
        self.assertEqual(
            Path(wm.resolve_projects_root(str(self.ws_a))).resolve(),
            (self.root / "workspaces").resolve(),
        )

    def test_recommend_model_for_task(self) -> None:
        self.assertEqual(wm.recommend_model_for_task(explicit_model="霓虹高"), "gemini-4-neon-high")
        self.assertEqual(wm.recommend_model_for_task(explicit_model="auto", complexity="low"), "gemini-4-hydrogen-low")
        self.assertEqual(wm.recommend_model_for_task(complexity="medium"), "gemini-helium-medium")
        self.assertEqual(wm.recommend_model_for_task(complexity="复杂"), "gemini-4-neon-high")
        self.assertEqual(wm.recommend_model_for_task(workspace_path=str(self.ws_a)), "gemini-helium-low")
        self.assertEqual(wm.recommend_model_for_task(workspace_path=str(self.ws_b)), "")

    def test_safe_file_operations_and_confirmation_guards(self) -> None:
        mk = wm.make_workspace_dir("AlphaProj", "docs/specs", projects_dir=self.projects_dir)
        self.assertTrue(mk["ok"])

        # New file writes directly
        w1 = wm.write_workspace_file("AlphaProj", "docs/specs/note.txt", "v1", projects_dir=self.projects_dir)
        self.assertTrue(w1["ok"])

        # Overwriting non-empty file requires confirmation
        w2 = wm.write_workspace_file("AlphaProj", "docs/specs/note.txt", "v2", projects_dir=self.projects_dir)
        self.assertFalse(w2["ok"])
        self.assertTrue(w2["requires_confirmation"])
        self.assertEqual(wm.read_workspace_file("AlphaProj", "docs/specs/note.txt", projects_dir=self.projects_dir)["content"], "v1")

        # Confirmed overwrite succeeds
        w3 = wm.write_workspace_file(
            "AlphaProj", "docs/specs/note.txt", "v2", confirm_overwrite=True, projects_dir=self.projects_dir
        )
        self.assertTrue(w3["ok"])
        self.assertEqual(wm.read_workspace_file("AlphaProj", "docs/specs/note.txt", projects_dir=self.projects_dir)["content"], "v2")

        # Cross-workspace move
        mv = wm.move_workspace_path(
            "AlphaProj", "docs/specs/note.txt", "BetaProj", "imported/note.txt", projects_dir=self.projects_dir
        )
        self.assertTrue(mv["ok"])
        self.assertTrue((self.ws_b / "imported" / "note.txt").is_file())
        self.assertFalse((self.ws_a / "docs" / "specs" / "note.txt").exists())

        # List files
        ls = wm.list_workspace_files("BetaProj", projects_dir=self.projects_dir)
        self.assertIn("imported/note.txt", [e["path"] for e in ls["entries"]])

        # Delete requires confirmation
        d1 = wm.delete_workspace_path("BetaProj", "imported/note.txt", confirm=False, projects_dir=self.projects_dir)
        self.assertFalse(d1["ok"])
        self.assertTrue(d1["requires_confirmation"])
        self.assertTrue((self.ws_b / "imported" / "note.txt").is_file())

        d2 = wm.delete_workspace_path("BetaProj", "imported/note.txt", confirm=True, projects_dir=self.projects_dir)
        self.assertTrue(d2["ok"])
        self.assertFalse((self.ws_b / "imported" / "note.txt").exists())

        # Path traversal blocked
        with self.assertRaises(wm.WorkspaceManagerError):
            wm.read_workspace_file("AlphaProj", "../../outside.txt", projects_dir=self.projects_dir)

    def test_list_conversations_db_fallback_and_transcript_reader(self) -> None:
        db_path = self.app_data_dir / "conversation_summaries.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id text PRIMARY KEY,
                title text,
                preview text,
                last_modified_time text,
                workspace_uris text,
                status text,
                project_id text,
                parent_conversation_id text,
                not_fully_idle integer
            )
            """
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("conv-1", "实现功能A", "", "2026-12-23 12:00:00", json.dumps([self.ws_a.as_uri()]), "IDLE", "proj-a", "", 0),
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("conv-child", "子代理任务", "", "2026-12-23 12:01:00", json.dumps([self.ws_a.as_uri()]), "IDLE", "proj-a", "conv-1", 0),
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("conv-2", "排查Beta问题", "", "2026-12-23 12:05:00", json.dumps([self.ws_b.as_uri()]), "RUNNING", "proj-b", "", 1),
        )
        conn.commit()
        conn.close()

        with patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}):
            all_convs = wm.list_conversations(
                projects_dir=self.projects_dir,
                app_data_dir=self.app_data_dir,
            )
            self.assertEqual([c["conversation_id"] for c in all_convs], ["conv-2", "conv-1"])
            self.assertEqual(all_convs[0]["run_state"], "RUN_STATE_RUNNING")

            alpha_convs = wm.list_conversations(
                workspace="AlphaProj",
                projects_dir=self.projects_dir,
                app_data_dir=self.app_data_dir,
            )
            self.assertEqual([c["conversation_id"] for c in alpha_convs], ["conv-1"])

        # Transcript with truncated_fields expanded from transcript_full.jsonl
        log_dir = self.app_data_dir / "brain" / "conv-1" / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        (log_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"role": "user", "content": "请帮我写测试"}),
                    json.dumps({"role": "assistant", "content": "已...", "truncated_fields": ["content"]}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (log_dir / "transcript_full.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"role": "user", "content": "请帮我写测试"}),
                    json.dumps({"role": "assistant", "content": "已完成全部 60 个单元测试且全部通过。"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tx = wm.read_conversation_transcript("conv-1", turns=4, app_data_dir=self.app_data_dir)
        self.assertTrue(tx["found"])
        self.assertEqual(len(tx["messages"]), 2)
        self.assertIn("60 个单元测试", tx["latest_reply"])

    def test_delete_conversation_guard_and_create_update_send(self) -> None:
        # Delete without confirm is blocked
        blocked = wm.delete_conversation("conv-x", confirm=False)
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["requires_confirmation"])

        with patch.object(wm, "_call_conversation_service", return_value={}) as mock_rpc:
            deleted = wm.delete_conversation(
                "conv-x", confirm=True, ls_address="127.0.0.1:9999", csrf_token="tok"
            )
            self.assertTrue(deleted["ok"])
            mock_rpc.assert_called_once_with(
                "DeleteConversation",
                {"conversationId": "conv-x"},
                ls_address="127.0.0.1:9999",
                csrf_token="tok",
            )

        with patch.object(
            wm,
            "_call_conversation_service",
            return_value={"conversation": {"id": "conv-created-99"}},
        ) as mock_create:
            created = wm.create_conversation(
                "BetaProj",
                prompt="搭建骨架",
                title="新项目启动",
                complexity="medium",
                projects_dir=self.projects_dir,
                ls_address="127.0.0.1:9999",
                csrf_token="tok",
            )
            self.assertTrue(created["ok"])
            self.assertEqual(created["conversation_id"], "conv-created-99")
            self.assertEqual(created["model"], "gemini-helium-medium")
            mock_create.assert_called_once()

        with patch.object(wm, "_run_agentapi_sync", return_value=("ok", "")) as mock_send:
            sent = wm.send_conversation_message("conv-created-99", "继续第二步")
            self.assertTrue(sent["ok"])
            mock_send.assert_called_once_with(["send-message", "--", "conv-created-99", "继续第二步"])


class TestWsCommandAndEndpoint(unittest.IsolatedAsyncioTestCase):
    async def test_ws_slash_command_and_api_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            store = BridgeStore(db_path=data_dir / "bridge.db")
            sent: list[str] = []

            async def record(_ct, _tid, content, _mid, _seq) -> None:
                sent.append(content)

            coordinator = BridgeCoordinator(
                store=store,
                agy=AgyClient(),
                allowed_openids={"u1"},
                send_reply_fn=record,
                data_dir=data_dir,
            )

            sample_ws = [
                {
                    "project_id": "p1",
                    "name": "DemoApp",
                    "primary_folder": r"E:\work\DemoApp",
                    "folders": [r"E:\work\DemoApp"],
                    "exists": True,
                    "sidecar_id": "",
                    "pinned_model": "gemini-helium-low",
                    "pinned_model_display": "氦轻 / 氦低 (gemini-helium-low)",
                }
            ]
            sample_convs = [
                {
                    "conversation_id": "12345678-abcd-ef00-1111-222233334444",
                    "project_id": "p1",
                    "workspace_name": "DemoApp",
                    "workspace_folder": r"E:\work\DemoApp",
                    "title": "开发登录页",
                    "run_state": "RUN_STATE_IDLE",
                    "update_time": "2026-12-23",
                }
            ]

            with (
                patch("main.list_agy_workspaces", return_value=sample_ws),
                patch("main.find_workspace", return_value=sample_ws[0]),
                patch("main.list_agy_conversations", return_value=sample_convs),
            ):
                await coordinator.handle_incoming_message("c2c", "u1", "u1", "/ws", "m1")
                self.assertIn("DemoApp", sent[-1])

                await coordinator.handle_incoming_message("c2c", "u1", "u1", "/ws DemoApp", "m2")
                self.assertIn("开发登录页", sent[-1])
                self.assertIn("12345678", sent[-1])

                runner, _site, port, token, _ipc = await start_ipc_server(
                    coordinator, data_dir, preferred_port=0
                )
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(
                            f"http://127.0.0.1:{port}/api/workspaces",
                            headers={"X-Bridge-Token": token},
                        ) as resp:
                            self.assertEqual(resp.status, 200)
                            body = await resp.json()
                            self.assertTrue(body["ok"])
                            self.assertEqual(body["workspaces"][0]["name"], "DemoApp")
                finally:
                    await runner.cleanup()

    def test_bundled_skill_file_exists(self) -> None:
        skill_path = REPO_ROOT / "skills" / "qqbot-workspace-ops" / "SKILL.md"
        self.assertTrue(skill_path.is_file())
        content = skill_path.read_text(encoding="utf-8")
        self.assertIn("name: qqbot-workspace-ops", content)
        self.assertIn("workspace_manager.py", content)
        self.assertIn("--confirm", content)


if __name__ == "__main__":
    unittest.main()
