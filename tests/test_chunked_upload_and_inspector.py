"""Unit tests for >5MB chunked file upload and periodic stale watched_task inspection."""

from __future__ import annotations

import hashlib
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_SIDECAR_DIR = _PLUGIN_ROOT / "sidecars" / "qq-bridge"
if str(_SIDECAR_DIR) not in sys.path:
    sys.path.insert(0, str(_SIDECAR_DIR))

import main as bridge_main
from store import BridgeStore


class _FakePutResp:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeClientSession:
    def __init__(self, status: int = 200, puts: list[tuple[str, bytes, dict]] | None = None, **_kwargs) -> None:
        self._status = status
        self._puts = puts if puts is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def put(self, url: str, data=None, **kwargs):
        self._puts.append((url, bytes(data or b""), kwargs))
        return _FakePutResp(self._status)


class _ChunkedHttp:
    def __init__(self, responses: list[dict | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict]] = []

    async def request(self, route, json=None, **kwargs):  # noqa: A002
        self.calls.append((route.path, dict(json or {})))
        if not self._responses:
            raise AssertionError(f"Unexpected HTTP call: {route.path}")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _ChunkedApi:
    def __init__(self, responses: list[dict | Exception]) -> None:
        self._http = _ChunkedHttp(responses)
        self.c2c_calls: list[dict] = []

    async def post_c2c_message(self, **kwargs):
        self.c2c_calls.append(kwargs)
        return {"id": "sent-chunked-1"}


class TestChunkedUpload(unittest.IsolatedAsyncioTestCase):
    def test_compute_file_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "sample.bin"
            data = b"abcd" * 1024
            fp.write_bytes(data)
            md5_hex, sha1_hex, md5_10m_hex = bridge_main._compute_file_hashes(fp)
            self.assertEqual(md5_hex, hashlib.md5(data).hexdigest())
            self.assertEqual(sha1_hex, hashlib.sha1(data).hexdigest())
            self.assertEqual(md5_10m_hex, hashlib.md5(data).hexdigest())

    async def test_chunked_upload_happy_path_and_40093001_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "archive.zip"
            block_size = 3 * 1024 * 1024
            part0 = b"A" * block_size
            part1 = b"B" * (block_size - 100)
            raw = part0 + part1
            fp.write_bytes(raw)
            self.assertGreater(len(raw), bridge_main.MAX_OUTBOUND_FILE_BYTES)

            bot_cls = bridge_main._build_bot_class()
            bot = bot_cls.__new__(bot_cls)
            bot.api = _ChunkedApi(
                [
                    {
                        "upload_id": "up-123",
                        "block_size": str(block_size),
                        "parts": [
                            {"index": 1, "presigned_url": "https://example.com/part1"},
                            {"index": 0, "presigned_url": "https://example.com/part0"},
                        ],
                    },
                    RuntimeError("temporary error 40093001"),
                    {"ok": True},
                    {"ok": True},
                    {"file_info": "FI-CHUNKED"},
                ]
            )
            puts: list[tuple[str, bytes, dict]] = []

            with (
                mock.patch.object(bridge_main, "_validate_download_url", new=mock.AsyncMock(return_value=None)),
                mock.patch.object(
                    bridge_main.aiohttp,
                    "ClientSession",
                    side_effect=lambda **kw: _FakeClientSession(status=200, puts=puts, **kw),
                ),
                mock.patch.object(bridge_main.asyncio, "sleep", new=mock.AsyncMock(return_value=None)),
            ):
                res = await bot.send_file("c2c", "u1", fp, 4, "archive.zip", "msg-1", 2)

            self.assertEqual(res["via"], "qq_v2_chunked")
            self.assertEqual(res["mode"], "passive")
            self.assertEqual([u for u, _b, _kw in puts], ["https://example.com/part0", "https://example.com/part1"])
            self.assertEqual(puts[0][1], part0)
            self.assertEqual(puts[1][1], part1)
            self.assertFalse(puts[0][2]["allow_redirects"])
            paths = [p for p, _ in bot.api._http.calls]
            self.assertEqual(
                paths,
                [
                    "/v2/users/{openid}/upload_prepare",
                    "/v2/users/{openid}/upload_part_finish",
                    "/v2/users/{openid}/upload_part_finish",
                    "/v2/users/{openid}/upload_part_finish",
                    "/v2/users/{openid}/files",
                ],
            )
            self.assertEqual(bot.api._http.calls[-1][1], {"upload_id": "up-123", "srv_send_msg": False})
            self.assertEqual(bot.api.c2c_calls[0]["media"], {"file_info": "FI-CHUNKED"})

    async def test_chunked_upload_rejects_unsafe_presigned_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "big.bin"
            fp.write_bytes(b"Z" * (bridge_main.MAX_OUTBOUND_FILE_BYTES + 1024))
            bot_cls = bridge_main._build_bot_class()
            bot = bot_cls.__new__(bot_cls)
            bot.api = _ChunkedApi(
                [
                    {
                        "upload_id": "up-bad",
                        "block_size": str(bridge_main.MAX_OUTBOUND_FILE_BYTES),
                        "parts": [{"index": 0, "presigned_url": "http://127.0.0.1/evil"}],
                    }
                ]
            )
            with mock.patch.object(
                bridge_main,
                "_validate_download_url",
                new=mock.AsyncMock(side_effect=ValueError("non-public host")),
            ):
                with self.assertRaises(bridge_main.OutboundFileError) as ctx:
                    await bot.send_file("c2c", "u1", fp, 4, "big.bin")
            self.assertEqual(ctx.exception.error_code, "upload_failed")


class TestTaskInspector(unittest.IsolatedAsyncioTestCase):
    async def test_inspect_stale_watched_tasks_recovers_and_skips_fresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = BridgeStore(tmp_dir / "bridge.db")
            sent: list[str] = []

            async def _send_reply(_chat_type: str, _target_id: str, content: str, _msg_id: str, _msg_seq: int) -> None:
                sent.append(content)

            coord = bridge_main.BridgeCoordinator(
                store=store,
                agy=mock.Mock(default_model="gemini-4-hydrogen-low"),
                allowed_openids={"u1"},
                default_workspace=str(tmp_dir),
                send_reply_fn=_send_reply,
                data_dir=tmp_dir,
                progress_hint_seconds=0,
                task_timeout_seconds=0,
                task_inspect_interval_seconds=60.0,
                task_stale_seconds=120.0,
                transcript_reader=lambda cid, **_kw: (
                    {"ok": True, "found": True, "latest_reply": "任务已完成并生成报告。"}
                    if cid == "conv-stale"
                    else {"ok": True, "found": True, "latest_reply": ""}
                ),
            )
            store.upsert_session(
                qq_key="c2c:u1",
                chat_type="c2c",
                target_id="u1",
                conversation_id="conv-master",
                workspace_path=str(tmp_dir),
                last_msg_id="m1",
                busy=0,
            )
            store.watch_task("conv-stale", qq_key="c2c:u1", workspace_name="demo", title="Stale Task")
            store.watch_task("conv-fresh", qq_key="c2c:u1", workspace_name="demo", title="Fresh Task")
            store.watch_task("conv-empty", qq_key="c2c:u1", workspace_name="demo", title="Empty Task")

            now = time.time() + 500
            with closing(store._connect()) as conn:  # noqa: SLF001
                conn.execute(
                    "UPDATE watched_tasks SET updated_at = ? WHERE conversation_id = 'conv-fresh'",
                    (now - 10,),
                )
                conn.commit()

            recovered = await coord.inspect_stale_watched_tasks(now=now)
            self.assertEqual(recovered, 1)

            stale_row = store.get_watched_task_by_ref("conv-stale")
            fresh_row = store.get_watched_task_by_ref("conv-fresh")
            empty_row = store.get_watched_task_by_ref("conv-empty")
            self.assertEqual(stale_row["status"], "completed")
            self.assertEqual(stale_row["last_summary"], "任务已完成并生成报告。")
            self.assertEqual(fresh_row["status"], "running")
            self.assertEqual(empty_row["status"], "running")

            self.assertEqual(len(sent), 1)
            self.assertIn("兜底汇报", sent[0])
            self.assertIn("任务已完成并生成报告。", sent[0])

            notes = store.get_handoff_notes("c2c:u1")
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0]["conversation_id"], "conv-stale")


if __name__ == "__main__":
    unittest.main()
