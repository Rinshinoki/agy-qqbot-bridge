"""Security unit tests for P0 local IPC authentication, Host/Origin guards, and ipc.json ACL."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SIDECAR_DIR = Path(__file__).resolve().parents[1] / "sidecars" / "qq-bridge"
if str(SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(SIDECAR_DIR))

from aiohttp.test_utils import AioHTTPTestCase
from agy_client import AgyClient
import main as bridge_main
from store import BridgeStore
from web_ui import render_dashboard_html


class TestIpcSecurityHelpers(unittest.TestCase):
    def test_loopback_host_whitelist(self) -> None:
        self.assertTrue(bridge_main._is_allowed_loopback_host("127.0.0.1"))
        self.assertTrue(bridge_main._is_allowed_loopback_host("127.0.0.1:18765"))
        self.assertTrue(bridge_main._is_allowed_loopback_host("localhost:18765"))
        self.assertTrue(bridge_main._is_allowed_loopback_host("LOCALHOST"))
        self.assertTrue(bridge_main._is_allowed_loopback_host("[::1]:18765"))
        self.assertTrue(bridge_main._is_allowed_loopback_host("[::1]"))

        self.assertFalse(bridge_main._is_allowed_loopback_host(""))
        self.assertFalse(bridge_main._is_allowed_loopback_host("evil.com:18765"))
        self.assertFalse(bridge_main._is_allowed_loopback_host("127.0.0.1.evil.com:18765"))
        self.assertFalse(bridge_main._is_allowed_loopback_host("127.0.0.1:abc"))
        self.assertFalse(bridge_main._is_allowed_loopback_host("192.168.1.5:18765"))
        self.assertFalse(bridge_main._is_allowed_loopback_host("127.0.0.1:18765/foo"))

    def test_origin_matching(self) -> None:
        self.assertTrue(bridge_main._is_allowed_origin("http://127.0.0.1:18765", "127.0.0.1:18765"))
        self.assertTrue(bridge_main._is_allowed_origin("http://localhost:18765", "localhost:18765"))
        self.assertFalse(bridge_main._is_allowed_origin("null", "127.0.0.1:18765"))
        self.assertFalse(bridge_main._is_allowed_origin("https://evil.com", "127.0.0.1:18765"))
        self.assertFalse(bridge_main._is_allowed_origin("http://127.0.0.1:9999", "127.0.0.1:18765"))
        self.assertFalse(
            bridge_main._is_allowed_origin("http://127.0.0.1:18765/path", "127.0.0.1:18765")
        )

    def test_dashboard_html_escapes_script_tag_in_token(self) -> None:
        html = render_dashboard_html('abc</script><script>alert(1)</script>')
        self.assertNotIn("</script><script>alert(1)", html)
        self.assertIn(r"<\/script>", html)
        self.assertIn("X-Bridge-Token", html)

    def test_write_ipc_file_uses_random_tmp_and_restricts_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ipc_path = Path(tmp) / "ipc.json"
            with mock.patch.object(bridge_main, "_restrict_file_to_current_user") as mock_acl:
                bridge_main._write_ipc_file(ipc_path, "127.0.0.1", 18765, "tok-xyz")
                self.assertEqual(mock_acl.call_count, 2)
                self.assertEqual(mock_acl.call_args_list[-1].args[0], ipc_path)
            data = json.loads(ipc_path.read_text(encoding="utf-8"))
            self.assertEqual(data, {"host": "127.0.0.1", "port": 18765, "token": "tok-xyz"})
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name != "ipc.json"]
            self.assertEqual(leftovers, [])


class TestIpcSecurityMiddleware(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.store = BridgeStore(db_path=self.data_dir / "bridge.db")
        self.coord = bridge_main.BridgeCoordinator(
            store=self.store,
            agy=AgyClient(),
            allowed_openids={"u1"},
            data_dir=self.data_dir,
        )
        self.token = "super-secret-token-123"
        return bridge_main.create_ipc_app(self.coord, token=self.token, data_dir=self.data_dir)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        self.coord.shutdown()
        self._tmp.cleanup()

    async def test_all_api_and_hook_routes_require_token(self) -> None:
        routes = [
            ("GET", "/api/status"),
            ("GET", "/api/workspaces"),
            ("GET", "/api/tasks"),
            ("GET", "/api/logs"),
            ("POST", "/api/projects"),
            ("POST", "/api/convs/send"),
            ("POST", "/api/send-file"),
            ("POST", "/api/tasks/watch"),
            ("POST", "/api/tasks/unwatch"),
            ("POST", "/api/model"),
            ("POST", "/api/sessions/unlock"),
            ("POST", "/api/sessions/reset"),
            ("POST", "/api/sessions/detach"),
            ("POST", "/hook/stop"),
        ]
        for method, path in routes:
            resp = await self.client.request(method, path, json={})
            self.assertEqual(resp.status, 401, f"{method} {path} should reject missing token")
            body = await resp.json()
            self.assertEqual(body["error_code"], "unauthorized")

            bad = await self.client.request(
                method, path, headers={"X-Bridge-Token": "wrong-token"}, json={}
            )
            self.assertEqual(bad.status, 401, f"{method} {path} should reject wrong token")

    async def test_health_and_dashboard_accessible_on_loopback(self) -> None:
        health = await self.client.get("/health")
        self.assertEqual(health.status, 200)

        dash = await self.client.get("/")
        self.assertEqual(dash.status, 200)
        self.assertEqual(dash.headers.get("Cache-Control"), "no-store")
        html = await dash.text()
        self.assertIn(self.token, html)

    async def test_host_header_rebinding_blocked(self) -> None:
        resp = await self.client.get(
            "/api/status",
            headers={"Host": "evil.example:18765", "X-Bridge-Token": self.token},
        )
        self.assertEqual(resp.status, 403)
        body = await resp.json()
        self.assertEqual(body["error_code"], "forbidden_host")

        dash = await self.client.get("/", headers={"Host": "evil.example:18765"})
        self.assertEqual(dash.status, 403)

    async def test_cross_origin_and_sec_fetch_site_blocked(self) -> None:
        resp_origin = await self.client.post(
            "/api/projects",
            headers={
                "Origin": "https://evil.example",
                "X-Bridge-Token": self.token,
            },
            json={"name": "pwn"},
        )
        self.assertEqual(resp_origin.status, 403)
        body = await resp_origin.json()
        self.assertEqual(body["error_code"], "forbidden_origin")

        resp_null = await self.client.post(
            "/api/tasks/watch",
            headers={"Origin": "null", "X-Bridge-Token": self.token},
            json={"conversation_id": "c1"},
        )
        self.assertEqual(resp_null.status, 403)

        resp_sfs = await self.client.get(
            "/api/status",
            headers={"Sec-Fetch-Site": "cross-site", "X-Bridge-Token": self.token},
        )
        self.assertEqual(resp_sfs.status, 403)

        # Same-origin request with valid token succeeds
        same_origin = f"http://127.0.0.1:{self.server.port}"
        ok = await self.client.get(
            "/api/status",
            headers={
                "Origin": same_origin,
                "Sec-Fetch-Site": "same-origin",
                "X-Bridge-Token": self.token,
            },
        )
        self.assertEqual(ok.status, 200)


if __name__ == "__main__":
    unittest.main()
