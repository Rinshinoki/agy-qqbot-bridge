"""Unit tests for Sidecar Chinese Web UI and status/logs/session endpoints."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SIDECAR_DIR = Path(__file__).resolve().parents[1] / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

import aiohttp
from agy_client import AgyClient
from main import BridgeCoordinator, start_ipc_server
from store import BridgeStore


class TestWebUiAndEndpoints(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_status_logs_and_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            store = BridgeStore(db_path=data_dir / "bridge.db")
            coordinator = BridgeCoordinator(
                store=store,
                agy=AgyClient(),
                allowed_openids={"ok-user"},
                proxy_url="http://alice:secret@127.0.0.1:7892",
            )
            runner, _site, port, token, _ipc_path = await start_ipc_server(
                coordinator, data_dir, preferred_port=0
            )
            auth = {"X-Bridge-Token": token}
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://127.0.0.1:{port}/") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                        html = await resp.text()
                        self.assertNotIn("btn-lang-toggle", html)
                        self.assertNotIn("btn-lang-auto", html)
                        self.assertIn("val-proxy", html)
                        self.assertIn("val-version", html)
                        self.assertIn("log-preview", html)
                        self.assertIn("btn-logs-copy", html)
                        self.assertIn("btn-logs-refresh", html)
                        self.assertIn("运行状态", html)
                        self.assertIn("最近日志", html)
                        self.assertIn(token, html)

                    async with session.get(
                        f"http://127.0.0.1:{port}/api/status", headers=auth
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        data = await resp.json()
                        self.assertEqual(data["status"], "ok")
                        self.assertEqual(data["version"], "1.0.0")
                        self.assertEqual(data["allowed_count"], 1)
                        self.assertEqual(data["proxy_url"], "http://***@127.0.0.1:7892")

                    # Write 40 lines to bridge.log and verify /api/logs?lines=30 returns last 30 lines
                    log_file = data_dir / "bridge.log"
                    log_file.write_text(
                        "\n".join(f"2026-12-23 [INFO] line-{i}" for i in range(1, 41)) + "\n",
                        encoding="utf-8",
                    )
                    async with session.get(
                        f"http://127.0.0.1:{port}/api/logs?lines=30", headers=auth
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        log_data = await resp.json()
                        self.assertEqual(log_data["count"], 30)
                        self.assertEqual(log_data["lines"][0], "2026-12-23 [INFO] line-11")
                        self.assertEqual(log_data["lines"][-1], "2026-12-23 [INFO] line-40")

                    # Seed a busy session with queued items and verify unlock & reset endpoints
                    store.upsert_session(
                        qq_key="c2c:stuck-user",
                        chat_type="c2c",
                        target_id="stuck-user",
                        conversation_id="conv-stuck",
                        workspace_path="/workspace/demo",
                        last_msg_id="m-1",
                        busy=1,
                    )
                    coordinator._get_queue("c2c:stuck-user").append(("queued prompt", "m-2"))

                    async with session.get(
                        f"http://127.0.0.1:{port}/api/status", headers=auth
                    ) as resp:
                        st_data = await resp.json()
                        self.assertEqual(st_data["sessions"][0]["queue_size"], 1)

                    async with session.post(
                        f"http://127.0.0.1:{port}/api/sessions/unlock",
                        json={"qq_key": "c2c:stuck-user"},
                        headers=auth,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        unlock_data = await resp.json()
                        self.assertTrue(unlock_data["unlocked"])
                    sess_after_unlock = store.get_session("c2c:stuck-user")
                    self.assertEqual(sess_after_unlock["busy"], 0)
                    self.assertEqual(sess_after_unlock["conversation_id"], "conv-stuck")
                    self.assertEqual(coordinator.get_queue_size("c2c:stuck-user"), 0)

                    async with session.post(
                        f"http://127.0.0.1:{port}/api/sessions/reset",
                        json={"qq_key": "c2c:stuck-user"},
                        headers=auth,
                    ) as resp:
                        self.assertEqual(resp.status, 200)
                        reset_data = await resp.json()
                        self.assertTrue(reset_data["reset"])
                    sess_after_reset = store.get_session("c2c:stuck-user")
                    self.assertIsNone(sess_after_reset["conversation_id"])
                    self.assertEqual(sess_after_reset["busy"], 0)

                    async with session.post(
                        f"http://127.0.0.1:{port}/api/sessions/unlock",
                        json={"qq_key": "c2c:does-not-exist"},
                        headers=auth,
                    ) as resp:
                        self.assertEqual(resp.status, 404)
            finally:
                await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
