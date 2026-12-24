"""Sidecar QQ Bot WebSocket gateway and local HTTP IPC server."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

_PROXY_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"
_ACTIVE_PROXY_URL = ""


def normalize_proxy_url(raw: str | None) -> str:
    """Normalize an optional proxy URL; returns empty string for direct mode."""
    val = (raw or "").strip()
    if not val or val.lower() in {"none", "null", "direct", "off", "false", "-"}:
        return ""
    if "://" not in val:
        val = f"http://{val}"
    parsed = urlsplit(val)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https", "socks5", "socks5h"} or not parsed.hostname:
        raise ValueError(f"Unsupported or invalid proxy_url: {raw!r}")
    return val


def mask_proxy_url(proxy_url: str | None) -> str:
    """Mask embedded credentials in a proxy URL before logging or UI display."""
    val = (proxy_url or "").strip()
    if not val:
        return ""
    try:
        parsed = urlsplit(val)
        if parsed.username is None and parsed.password is None:
            return val
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"***@{host}"
        if parsed.port is not None:
            netloc = f"{netloc}:{parsed.port}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    except Exception:
        return "***"


def configure_proxy(raw_proxy_url: str | None) -> str:
    """Configure process-scoped proxy behavior for aiohttp/botpy without affecting loopback."""
    global _ACTIVE_PROXY_URL
    normalized = normalize_proxy_url(raw_proxy_url)
    _ACTIVE_PROXY_URL = normalized

    for var in _PROXY_ENV_VARS:
        os.environ.pop(var, None)

    if not normalized:
        os.environ["NO_PROXY"] = "*"
        os.environ["no_proxy"] = "*"
        return ""

    scheme = urlsplit(normalized).scheme.lower()
    if scheme in {"http", "https"}:
        os.environ["HTTP_PROXY"] = normalized
        os.environ["HTTPS_PROXY"] = normalized
        os.environ["http_proxy"] = normalized
        os.environ["https_proxy"] = normalized
        os.environ["NO_PROXY"] = _LOOPBACK_NO_PROXY
        os.environ["no_proxy"] = _LOOPBACK_NO_PROXY
    else:
        os.environ["NO_PROXY"] = "*"
        os.environ["no_proxy"] = "*"

    return normalized


# Default to direct connections before importing aiohttp/botpy; main() applies QQ_PROXY_URL.
configure_proxy("")

try:
    import aiohttp
    from aiohttp import web

    if not getattr(aiohttp.ClientSession.__init__, "_agy_proxy_patched", False):
        _orig_client_session_init = aiohttp.ClientSession.__init__

        def _agy_client_session_init(self, *args, **kwargs):
            active = _ACTIVE_PROXY_URL
            if active:
                scheme = urlsplit(active).scheme.lower()
                if scheme in {"http", "https"}:
                    kwargs.setdefault("trust_env", True)
                elif scheme in {"socks5", "socks5h"}:
                    kwargs.setdefault("trust_env", False)
                    try:
                        from aiohttp_socks import ProxyConnector  # type: ignore[import-not-found]

                        kwargs["connector"] = ProxyConnector.from_url(active)
                    except ImportError:
                        logger.warning(
                            "SOCKS5 proxy configured (%s) but aiohttp-socks is not installed; "
                            "falling back to direct connection or use an http:// proxy URL.",
                            mask_proxy_url(active),
                        )
            else:
                kwargs.setdefault("trust_env", False)
            return _orig_client_session_init(self, *args, **kwargs)

        _agy_client_session_init._agy_proxy_patched = True  # type: ignore[attr-defined]
        aiohttp.ClientSession.__init__ = _agy_client_session_init  # type: ignore[method-assign]
except ImportError:
    aiohttp = None  # type: ignore[assignment]
    web = None  # type: ignore[assignment]

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from agy_client import (
    AgyClient,
    AgyClientError,
    DEFAULT_FLASH_LOW_MODEL,
    WORKSPACE_CONFIG_FILENAME,
    format_model_display,
    format_model_menu,
    load_workspace_model_config,
    normalize_model_name,
    normalize_workspace_key,
    normalize_workspace_path,
    save_workspace_model_config,
)
from attachments import (
    AttachmentResult,
    DEFAULT_MAX_ATTACHMENT_BYTES,
    _validate_download_url,
    download_attachments,
    extract_attachments,
    format_attachments_prompt,
    resolve_upload_dir,
)
from i18n import t
from store import BridgeStore, resolve_data_dir
from text_utils import (
    chunk_message,
    parse_allowed_openids,
    sanitize_for_qq,
    strip_qq_mention,
)
from web_ui import render_dashboard_html
from workspace_manager import (
    WorkspaceManagerError,
    create_project as create_agy_project,
    find_workspace,
    format_create_project_reply,
    format_workspaces_summary,
    is_path_within_roots,
    list_conversations as list_agy_conversations,
    list_workspaces as list_agy_workspaces,
    parse_allowed_roots,
    read_conversation_transcript,
    resolve_allowed_roots,
    resolve_projects_root,
)

SendReplyFn = Callable[[str, str, str, str, int], Awaitable[None]]
SendFileFn = Callable[[str, str, Path, int, str, str, int], Awaitable[dict[str, object]]]

DEFAULT_IPC_PORT = 18765
MAX_QUEUE_SIZE = 5
MISSING_CREDS_SLEEP_SECONDS = 15
BRIDGE_VERSION = "1.0.0"
DEFAULT_MODEL = DEFAULT_FLASH_LOW_MODEL
DEFAULT_MAX_ATTACHMENT_MB = 20.0
MAX_OUTBOUND_FILE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_OUTBOUND_FILE_MB = 100.0
MAX_CHUNKED_UPLOAD_BYTES = int(DEFAULT_MAX_OUTBOUND_FILE_MB * 1024 * 1024)
UPLOAD_MD5_10M_BYTES = 10002432
DEFAULT_CHUNK_SIZE_BYTES = 5 * 1024 * 1024
UPLOAD_PART_FINISH_RETRY_CODES = ("40093001",)
DEFAULT_LOG_TAIL_LINES = 30
MAX_LOG_TAIL_LINES = 200
DEFAULT_PROGRESS_HINT_SECONDS = 30.0
DEFAULT_TASK_TIMEOUT_SECONDS = 300.0
DEFAULT_TASK_INSPECT_INTERVAL_SECONDS = 60.0
DEFAULT_TASK_STALE_SECONDS = 300.0
DEFAULT_MAX_AUTO_WAKES = 5
MAX_TASK_SUMMARY_CHARS = 600

_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_SENSITIVE_EXACT_NAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials.json",
        "secrets.json",
        "ipc.json",
        "bridge.db",
    }
)
_SENSITIVE_EXTENSIONS = frozenset({".pem", ".key", ".pfx", ".p12"})
_SAFE_ENV_SUFFIXES = (".example", ".sample", ".template")


class OutboundFileError(RuntimeError):
    """Structured error raised during QQ v2 rich-media upload or send."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def is_sensitive_file_path(path: Path) -> bool:
    """Return True if the filename looks like credentials, private keys, or bridge secrets."""
    name = path.name.lower()
    if name in _SENSITIVE_EXACT_NAMES:
        return True
    if name.startswith(".env.") and not name.endswith(_SAFE_ENV_SUFFIXES):
        return True
    if path.suffix.lower() in _SENSITIVE_EXTENSIONS:
        return True
    return False


def resolve_outbound_file_type(file_path: Path, requested_type: str = "auto") -> int:
    """Map requested file type (auto|image|file) to QQ v2 file_type integer (1=image, 4=file)."""
    req = (requested_type or "auto").strip().lower()
    if req in {"image", "img", "1"}:
        return 1
    if req in {"file", "4"}:
        return 4
    return 1 if file_path.suffix.lower() in _IMAGE_EXTENSIONS else 4


def _is_msg_id_invalid_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "msg_id",
            "expired",
            "22009",
            "304045",
            "304046",
            "40034101",
            "40054005",
            "过期",
            "无效",
        )
    )


def _parse_newproject_args(raw: str) -> tuple[str, str]:
    """Parse ``<project_name> [initial_prompt]`` supporting optional quotes around project_name."""
    text = (raw or "").strip()
    if not text:
        return "", ""
    if text[0] in {'"', "'"}:
        quote = text[0]
        end = text.find(quote, 1)
        if end != -1:
            return text[1:end].strip(), text[end + 1 :].strip()
    parts = text.split(None, 1)
    name = parts[0].strip()
    prompt = parts[1].strip() if len(parts) > 1 else ""
    return name, prompt


def _split_newproject_command(cleaned: str) -> tuple[bool, str]:
    low = cleaned.lower()
    if low == "/newproject":
        return True, ""
    if low.startswith("/newproject "):
        return True, cleaned[11:].strip()
    if low == "/np":
        return True, ""
    if low.startswith("/np "):
        return True, cleaned[3:].strip()
    return False, ""


def _compute_file_hashes(file_path: Path) -> tuple[str, str, str]:
    """Compute (md5_hex, sha1_hex, md5_10m_hex) in streaming fashion."""
    md5_all = hashlib.md5()
    sha1_all = hashlib.sha1()
    md5_10m = hashlib.md5()
    remaining_10m = UPLOAD_MD5_10M_BYTES
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            md5_all.update(chunk)
            sha1_all.update(chunk)
            if remaining_10m > 0:
                head = chunk[:remaining_10m]
                md5_10m.update(head)
                remaining_10m -= len(head)
    return md5_all.hexdigest(), sha1_all.hexdigest(), md5_10m.hexdigest()


def _read_file_slice(file_path: Path, offset: int, size: int) -> bytes:
    with file_path.open("rb") as fh:
        fh.seek(offset)
        return fh.read(size)


def _is_retryable_part_finish_error(exc: Exception) -> bool:
    text = str(exc)
    return any(code in text for code in UPLOAD_PART_FINISH_RETRY_CODES)


def parse_non_negative_float(raw: str | None, default: float) -> float:
    """Parse an optional non-negative float env value (0 disables the feature)."""
    val = (raw or "").strip()
    if not val:
        return default
    try:
        parsed = float(val)
    except ValueError:
        return default
    if parsed < 0:
        return default
    return parsed

logger = logging.getLogger("qq_bridge")


def load_prefs(data_dir: Path | None) -> dict:
    """Load persisted bridge preferences from ``prefs.json``."""
    if data_dir is None:
        return {}
    prefs_path = Path(data_dir) / "prefs.json"
    if not prefs_path.is_file():
        return {}
    try:
        data = json.loads(prefs_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def save_prefs(data_dir: Path | None, prefs: dict) -> None:
    """Persist bridge preferences atomically to ``prefs.json``."""
    if data_dir is None:
        return
    prefs_path = Path(data_dir) / "prefs.json"
    prefs_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = prefs_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(prefs, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(prefs_path)


def _default_kill_pid(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        os.kill(pid, signal.SIGTERM)


def _is_bridge_python_process(pid: int) -> bool:
    """Best-effort verification that ``pid`` belongs to a Python process before terminating it."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped.startswith('"'):
                continue
            image_name = stripped.split('"', 2)[1].lower()
            return "python" in image_name
        return False

    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            cmdline = cmdline_path.read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").lower()
        except OSError:
            return False
        return "python" in cmdline

    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return "python" in proc.stdout.strip().lower()


def enforce_single_instance(
    pid_file: Path,
    current_pid: int | None = None,
    killer: Callable[[int], None] | None = None,
    process_verifier: Callable[[int], bool] | None = None,
) -> int | None:
    """Terminate a previous bridge instance recorded in ``pid_file`` and write ``current_pid``."""
    pid = os.getpid() if current_pid is None else int(current_pid)
    terminated_pid: int | None = None
    if pid_file.is_file():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            old_pid = 0
        if old_pid > 0 and old_pid != pid:
            verify_fn = process_verifier or _is_bridge_python_process
            if verify_fn(old_pid):
                kill_fn = killer or _default_kill_pid
                try:
                    kill_fn(old_pid)
                    terminated_pid = old_pid
                except (ProcessLookupError, OSError):
                    pass
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(pid), encoding="utf-8")
    return terminated_pid


def read_log_tail(log_path: Path | None, lines: int = DEFAULT_LOG_TAIL_LINES) -> list[str]:
    """Read the last ``lines`` lines from ``bridge.log`` safely."""
    if log_path is None or not log_path.exists():
        return []
    clamped = max(1, min(int(lines), MAX_LOG_TAIL_LINES))
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as fh:
            tail = deque(fh, maxlen=clamped)
        return [line.rstrip("\r\n") for line in tail]
    except OSError:
        return []


def setup_logging(data_dir: Path) -> logging.Logger:
    """Configure stderr and rotating file logging inside ``data_dir``."""
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "bridge.log"

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    bridge_logger = logging.getLogger("qq_bridge")
    bridge_logger.setLevel(logging.INFO)
    bridge_logger.handlers.clear()
    bridge_logger.propagate = False

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    bridge_logger.addHandler(stderr_handler)

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    bridge_logger.addHandler(file_handler)

    return bridge_logger


def make_qq_key(chat_type: str, target_id: str) -> str:
    """Build a canonical session key for a QQ C2C or group chat."""
    return f"{chat_type}:{target_id}"


class BridgeCoordinator:
    """Coordinates QQ message routing, allowlisting, queueing, and stop hooks."""

    def __init__(
        self,
        store: BridgeStore,
        agy: AgyClient,
        allowed_openids: set[str],
        default_workspace: str = "",
        send_reply_fn: SendReplyFn | None = None,
        send_file_fn: SendFileFn | None = None,
        max_queue_size: int = MAX_QUEUE_SIZE,
        bridge_logger: logging.Logger | None = None,
        proxy_url: str = "",
        data_dir: Path | None = None,
        progress_hint_seconds: float = DEFAULT_PROGRESS_HINT_SECONDS,
        task_timeout_seconds: float = DEFAULT_TASK_TIMEOUT_SECONDS,
        attachment_downloader: Callable[..., Awaitable[AttachmentResult]] | None = None,
        max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
        max_outbound_file_bytes: int = MAX_CHUNKED_UPLOAD_BYTES,
        max_auto_wakes: int = DEFAULT_MAX_AUTO_WAKES,
        allowed_roots: list[str] | list[Path] | None = None,
        task_inspect_interval_seconds: float = DEFAULT_TASK_INSPECT_INTERVAL_SECONDS,
        task_stale_seconds: float = DEFAULT_TASK_STALE_SECONDS,
        transcript_reader: Callable[..., dict[str, object]] | None = None,
    ) -> None:
        self.store = store
        self.agy = agy
        self.allowed_openids = set(allowed_openids)
        self.default_workspace = (
            normalize_workspace_path(default_workspace) if default_workspace else ""
        )
        self._explicit_allowed_roots: list[Path] = [
            Path(normalize_workspace_path(os.path.expandvars(os.path.expanduser(str(p))))).resolve()
            for p in (allowed_roots or [])
            if str(p).strip()
        ]
        self.send_reply_fn = send_reply_fn
        self.send_file_fn = send_file_fn
        self.max_queue_size = max_queue_size
        self._logger = bridge_logger or logger
        self.proxy_url = proxy_url
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.progress_hint_seconds = max(0.0, float(progress_hint_seconds))
        self.task_timeout_seconds = max(0.0, float(task_timeout_seconds))
        self._attachment_downloader = attachment_downloader or download_attachments
        self.max_attachment_bytes = int(max_attachment_bytes)
        self.max_outbound_file_bytes = max(MAX_OUTBOUND_FILE_BYTES, int(max_outbound_file_bytes))
        self.max_auto_wakes = max(0, int(max_auto_wakes))
        self.task_inspect_interval_seconds = max(0.0, float(task_inspect_interval_seconds))
        self.task_stale_seconds = max(0.0, float(task_stale_seconds))
        self._transcript_reader = transcript_reader or read_conversation_transcript
        self._task_inspector: asyncio.Task[None] | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._queues: dict[str, deque[tuple[str, str]]] = {}
        self._watchdogs: dict[str, asyncio.Task[None]] = {}
        self._dispatch_tokens: dict[str, int] = {}
        self._compacting_keys: set[str] = set()
        self.workspace_models: dict[str, str] = {}
        prefs = load_prefs(self.data_dir)
        raw_ws_models = prefs.get("workspace_models")
        if isinstance(raw_ws_models, dict):
            for ws_k, ws_m in raw_ws_models.items():
                norm_k = normalize_workspace_key(str(ws_k))
                if norm_k:
                    self.workspace_models[norm_k] = normalize_model_name(str(ws_m or ""))
        self.recent_unauthorized: deque[dict[str, str | float]] = deque(maxlen=10)
        self.bot_ready: bool = False
        self.robot_name: str = ""
        self.last_error: str = ""
        self.credentials_configured: bool = True

    def _next_dispatch_token(self, qq_key: str) -> int:
        token = self._dispatch_tokens.get(qq_key, 0) + 1
        self._dispatch_tokens[qq_key] = token
        return token

    def get_allowed_roots(self, *, include_data_dir: bool = False) -> list[Path]:
        """Return effective allowed root directories for /cd and outbound file sending."""
        if self._explicit_allowed_roots:
            return list(self._explicit_allowed_roots)
        env_roots = parse_allowed_roots(os.environ.get("QQ_ALLOWED_ROOTS"))
        if env_roots:
            return env_roots
        extras: list[str | Path] = []
        for sess in self.store.list_sessions(limit=50):
            ws = str(sess.get("workspace_path") or "").strip()
            if ws:
                extras.append(ws)
        if include_data_dir and self.data_dir is not None:
            extras.append(self.data_dir)
        return resolve_allowed_roots(
            default_workspace=self.default_workspace,
            extra_roots=extras,
        )

    def _cancel_watchdog(self, qq_key: str, *, invalidate_token: bool = True) -> None:
        if invalidate_token:
            self._next_dispatch_token(qq_key)
        task = self._watchdogs.pop(qq_key, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def shutdown(self) -> None:
        """Cancel all active watchdog and task inspector tasks."""
        current = asyncio.current_task()
        if self._task_inspector is not None and not self._task_inspector.done() and self._task_inspector is not current:
            self._task_inspector.cancel()
        self._task_inspector = None
        for task in list(self._watchdogs.values()):
            if not task.done() and task is not current:
                task.cancel()
        self._watchdogs.clear()

    def start_task_inspector(self) -> None:
        """Start periodic inspection for stale running watched_tasks."""
        if self.task_inspect_interval_seconds <= 0 or self.task_stale_seconds <= 0:
            return
        if self._task_inspector is not None and not self._task_inspector.done():
            return
        self._task_inspector = asyncio.create_task(self._task_inspector_loop())

    async def _task_inspector_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.task_inspect_interval_seconds)
                try:
                    await self.inspect_stale_watched_tasks()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self._logger.warning("Periodic watched_task inspection error: %s", exc)
        except asyncio.CancelledError:
            return

    async def inspect_stale_watched_tasks(self, now: float | None = None) -> int:
        """Recover stale running watched_tasks by reading their transcript.jsonl."""
        if self.task_stale_seconds <= 0:
            return 0
        current_ts = time.time() if now is None else float(now)
        running_tasks = self.store.list_watched_tasks(status="running", limit=50)
        recovered = 0
        for task in running_tasks:
            conv_id = str(task.get("conversation_id") or "").strip()
            if not conv_id:
                continue
            ref_ts = float(task.get("updated_at") or task.get("created_at") or 0.0)
            if ref_ts <= 0 or (current_ts - ref_ts) < self.task_stale_seconds:
                continue
            try:
                transcript = await asyncio.to_thread(
                    self._transcript_reader,
                    conv_id,
                    turns=4,
                    max_chars=MAX_TASK_SUMMARY_CHARS,
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "Failed to inspect transcript for stale task #%s (%s): %s",
                    task.get("id"),
                    conv_id[:8],
                    exc,
                )
                continue
            if not isinstance(transcript, dict) or not transcript.get("found"):
                continue
            latest_reply = str(transcript.get("latest_reply") or "").strip()
            if not latest_reply:
                continue
            summary = latest_reply
            if len(summary) > MAX_TASK_SUMMARY_CHARS:
                summary = summary[:MAX_TASK_SUMMARY_CHARS] + "\n...[已截断]"

            updated_task = self.store.complete_watched_task(
                conv_id,
                status="completed",
                summary=summary,
            )
            if updated_task is None:
                continue
            recovered += 1
            self._logger.info(
                "Recovered stale watched_task #%s (%s) from transcript.jsonl",
                updated_task["id"],
                conv_id[:8],
            )
            t_qq_key = str(updated_task.get("qq_key") or "").strip()
            target_session = self.store.get_session(t_qq_key) if t_qq_key else None
            if target_session is None:
                continue
            t_chat_type = str(target_session["chat_type"])
            t_target_id = str(target_session["target_id"])
            t_last_msg_id = str(target_session.get("last_msg_id") or "")
            ws_label = (
                str(updated_task.get("workspace_name") or "").strip()
                or str(updated_task.get("workspace_path") or "").strip()
                or "(未指定工作区)"
            )
            title_label = str(updated_task.get("title") or "").strip() or conv_id[:8]
            push_text = t(
                "task_recovered_push",
                task_id=updated_task["id"],
                workspace=ws_label,
                title=title_label,
                short_id=conv_id[:8],
                summary=summary,
            )
            try:
                for chunk in chunk_message(sanitize_for_qq(push_text)):
                    await self._send(t_qq_key, t_chat_type, t_target_id, chunk, t_last_msg_id)
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "Failed to send recovered task push for #%s: %s",
                    updated_task["id"],
                    exc,
                )
            if bool(updated_task.get("auto_relay", 1)):
                self.store.append_handoff_note(
                    t_qq_key,
                    {
                        "task_id": updated_task["id"],
                        "conversation_id": conv_id,
                        "workspace": ws_label,
                        "title": title_label,
                        "status": "completed",
                        "summary": summary,
                        "completed_at": current_ts,
                    },
                )
        return recovered

    def _start_watchdog(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        msg_id: str,
        token: int,
    ) -> None:
        if self.progress_hint_seconds <= 0 and self.task_timeout_seconds <= 0:
            return
        self._cancel_watchdog(qq_key, invalidate_token=False)
        task = asyncio.create_task(
            self._watchdog_loop(qq_key, chat_type, target_id, msg_id, token)
        )
        self._watchdogs[qq_key] = task

    async def _watchdog_loop(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        msg_id: str,
        token: int,
    ) -> None:
        try:
            hint = self.progress_hint_seconds
            timeout = self.task_timeout_seconds
            if hint > 0 and (timeout <= 0 or hint < timeout):
                await asyncio.sleep(hint)
                session = self.store.get_session(qq_key)
                if (
                    self._dispatch_tokens.get(qq_key) != token
                    or session is None
                    or not bool(session.get("busy"))
                ):
                    return
                try:
                    await self._send(
                        qq_key,
                        chat_type,
                        target_id,
                        t("progress_hint", seconds=max(1, int(round(hint)))),
                        msg_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._logger.warning(
                        "Failed to send progress hint for %s: %s",
                        qq_key,
                        exc,
                    )
                remaining = (timeout - hint) if timeout > 0 else 0.0
            else:
                remaining = timeout if timeout > 0 else 0.0

            if timeout > 0 and remaining > 0:
                await asyncio.sleep(remaining)
                await self._handle_task_timeout(qq_key, chat_type, target_id, msg_id, token)
        except asyncio.CancelledError:
            return
        finally:
            if self._watchdogs.get(qq_key) is asyncio.current_task():
                self._watchdogs.pop(qq_key, None)

    async def _handle_task_timeout(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        msg_id: str,
        token: int,
    ) -> None:
        next_item: tuple[str, str] | None = None
        async with self._get_lock(qq_key):
            session = self.store.get_session(qq_key)
            if (
                self._dispatch_tokens.get(qq_key) != token
                or session is None
                or not bool(session.get("busy"))
            ):
                return
            self._next_dispatch_token(qq_key)
            self._compacting_keys.discard(qq_key)
            queue = self._get_queue(qq_key)
            if queue:
                next_item = queue.popleft()
                self.store.update_last_msg(qq_key, next_item[1])
            else:
                self.store.set_busy(qq_key, False)

        timeout_seconds = max(1, int(round(self.task_timeout_seconds)))
        self._logger.warning(
            "Task timeout for %s after %ss (dispatch_next=%s)",
            qq_key,
            self.task_timeout_seconds,
            next_item is not None,
        )
        template_key = "task_timeout_next" if next_item is not None else "task_timeout"
        try:
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t(template_key, seconds=timeout_seconds),
                msg_id,
            )
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "Failed to send timeout notice for %s: %s",
                qq_key,
                exc,
            )

        if next_item is not None:
            next_content, next_msg_id = next_item
            # Ensure last_msg_id points to the queued message after sending the timeout notice for msg_id.
            self.store.update_last_msg(qq_key, next_msg_id)
            await self._dispatch_to_agy(
                qq_key,
                chat_type,
                target_id,
                next_content,
                next_msg_id,
            )

    def _record_unauthorized(self, openid: str, chat_type: str) -> None:
        self.recent_unauthorized = deque(
            [item for item in self.recent_unauthorized if item.get("openid") != openid],
            maxlen=10,
        )
        self.recent_unauthorized.appendleft(
            {"openid": openid, "chat_type": chat_type, "ts": time.time()}
        )

    def _get_lock(self, qq_key: str) -> asyncio.Lock:
        lock = self._locks.get(qq_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[qq_key] = lock
        return lock

    def _get_queue(self, qq_key: str) -> deque[tuple[str, str]]:
        queue = self._queues.get(qq_key)
        if queue is None:
            queue = deque()
            self._queues[qq_key] = queue
        return queue

    def get_queue_size(self, qq_key: str) -> int:
        """Return the number of queued messages waiting for ``qq_key``."""
        queue = self._queues.get(qq_key)
        return len(queue) if queue is not None else 0

    def resolve_model_for_workspace(self, workspace_path: str = "") -> str:
        """Resolve the effective canonical model ID for ``workspace_path``.

        Precedence:
        1. Persisted per-workspace override in ``prefs.json["workspace_models"]``
        2. Declarative workspace config ``<workspace>/.agy-qqbot.json``
        3. Bridge fallback default model (``agy.default_model``)
        """
        effective_ws = workspace_path or self.default_workspace
        ws_key = normalize_workspace_key(effective_ws)
        if ws_key and ws_key in self.workspace_models:
            return self.workspace_models[ws_key]
        if effective_ws:
            ws_cfg = load_workspace_model_config(effective_ws)
            if ws_cfg is not None:
                return ws_cfg
        raw_default = getattr(self.agy, "default_model", "")
        if isinstance(raw_default, str):
            return normalize_model_name(raw_default)
        return ""

    def set_workspace_model(self, workspace_path: str, raw_model: str) -> str:
        """Bind a model preference specifically to ``workspace_path`` without affecting other workspaces."""
        normalized = normalize_model_name(raw_model)
        ws_key = normalize_workspace_key(workspace_path)
        if not ws_key:
            return self.set_default_model(raw_model)
        self.workspace_models[ws_key] = normalized
        prefs = load_prefs(self.data_dir)
        ws_map = prefs.get("workspace_models")
        if not isinstance(ws_map, dict):
            ws_map = {}
        ws_map[ws_key] = normalized
        prefs["workspace_models"] = ws_map
        save_prefs(self.data_dir, prefs)
        norm_ws = normalize_workspace_path(workspace_path)
        if norm_ws and (Path(norm_ws) / WORKSPACE_CONFIG_FILENAME).is_file():
            save_workspace_model_config(norm_ws, normalized)
        return normalized

    def set_default_model(self, raw_model: str) -> str:
        """Normalize, apply, and persist the global fallback model preference."""
        normalized = normalize_model_name(raw_model)
        self.agy.default_model = normalized
        prefs = load_prefs(self.data_dir)
        prefs["default_model"] = normalized
        save_prefs(self.data_dir, prefs)
        return normalized

    async def force_unlock_session(self, qq_key: str) -> bool:
        """Clear busy flag and pending queue for ``qq_key`` without dropping conversation binding."""
        async with self._get_lock(qq_key):
            session = self.store.get_session(qq_key)
            if session is None:
                return False
            self._cancel_watchdog(qq_key)
            self._compacting_keys.discard(qq_key)
            dropped = len(self._get_queue(qq_key))
            self._get_queue(qq_key).clear()
            self.store.set_busy(qq_key, False)
        self._logger.info(
            "Force-unlocked session %s via Web UI (dropped_queued=%d)",
            qq_key,
            dropped,
        )
        return True

    async def reset_session(self, qq_key: str) -> bool:
        """Clear conversation binding, busy flag, and pending queue for ``qq_key``."""
        async with self._get_lock(qq_key):
            session = self.store.get_session(qq_key)
            if session is None:
                return False
            self._cancel_watchdog(qq_key)
            self._compacting_keys.discard(qq_key)
            dropped = len(self._get_queue(qq_key))
            self._get_queue(qq_key).clear()
            self.store.clear_conversation(qq_key)
        self._logger.info(
            "Reset session %s via Web UI (dropped_queued=%d)",
            qq_key,
            dropped,
        )
        return True

    async def detach_session(self, qq_key: str) -> bool:
        """Detach an attached cross-workspace task conversation for ``qq_key``."""
        async with self._get_lock(qq_key):
            session = self.store.get_session(qq_key)
            if session is None or not str(session.get("attached_conversation_id") or "").strip():
                return False
            self._cancel_watchdog(qq_key)
            self._compacting_keys.discard(qq_key)
            self._get_queue(qq_key).clear()
            self.store.detach_conversation(qq_key)
        self._logger.info("Detached attached task session for %s via Web UI", qq_key)
        return True

    @staticmethod
    def _summarize_task_reply(text: str, max_chars: int = MAX_TASK_SUMMARY_CHARS) -> str:
        cleaned = (text or "").strip()
        if not cleaned:
            return t("done_no_text")
        if len(cleaned) <= max_chars:
            return cleaned
        return cleaned[:max_chars].rstrip() + "\n...[已截断，发 /attach 可直连查看完整进展]"

    @staticmethod
    def _format_handoff_notes(notes: list[dict]) -> str:
        blocks: list[str] = []
        for idx, item in enumerate(notes, start=1):
            task_id = item.get("task_id", "")
            ws = item.get("workspace") or "(未指定工作区)"
            title = item.get("title") or "(未命名任务)"
            short_id = str(item.get("conversation_id") or "")[:8]
            status_text = "失败" if item.get("status") == "failed" else "已完成"
            summary = str(item.get("summary") or "").strip()
            prefix = f"{idx}. [#{task_id} {status_text}] {ws} / {title} ({short_id})"
            blocks.append(f"{prefix}\n   摘要：{summary}")
        return "\n".join(blocks)

    @staticmethod
    def _format_tasks_list(tasks: list[dict], attached_conv_id: str = "") -> str:
        if not tasks:
            return t("tasks_empty")
        lines = [f"跨工作区跟进任务（共 {len(tasks)} 条）："]
        for task in tasks[:15]:
            tid = task.get("id")
            cid = str(task.get("conversation_id") or "")
            short_id = cid[:8]
            ws = task.get("workspace_name") or task.get("workspace_path") or "(未知工作区)"
            title = task.get("title") or "(未命名任务)"
            status = str(task.get("status") or "running")
            status_label = {
                "running": "运行中",
                "completed": "已完成",
                "failed": "异常",
            }.get(status, status)
            attached_tag = " [当前直连]" if attached_conv_id and cid == attached_conv_id else ""
            lines.append(f"#{tid} [{status_label}]{attached_tag} {ws} | {title} ({short_id})")
            summary = str(task.get("last_summary") or "").strip()
            if summary:
                preview = summary.splitlines()[0][:80]
                lines.append(f"   摘要：{preview}")
        lines.append("\n用法：/attach <编号或会话ID> 直连跟进 | /detach 切回主控 | /unwatch <编号> 移除")
        return "\n".join(lines)

    def _resolve_attach_target(self, ref: str) -> dict[str, str] | None:
        token = (ref or "").strip()
        if not token:
            return None
        task = self.store.get_watched_task_by_ref(token)
        if task is not None:
            return {
                "conversation_id": str(task["conversation_id"]),
                "workspace_path": str(task.get("workspace_path") or ""),
                "workspace_name": str(task.get("workspace_name") or ""),
                "title": str(task.get("title") or task["conversation_id"][:8]),
            }
        try:
            convs = list_agy_conversations(limit=50, include_archived=True)
        except Exception:  # noqa: BLE001
            convs = []
        tok_low = token.lower()
        for conv in convs:
            cid = str(conv.get("conversation_id") or "")
            if cid.lower() == tok_low or (len(tok_low) >= 4 and cid.lower().startswith(tok_low)):
                ws_folder = ""
                ws_name = ""
                pid = str(conv.get("project_id") or "").strip()
                if pid:
                    ws_info = find_workspace(pid)
                    if ws_info is not None:
                        ws_folder = str(ws_info.get("primary_folder") or "")
                        ws_name = str(ws_info.get("name") or "")
                return {
                    "conversation_id": cid,
                    "workspace_path": ws_folder,
                    "workspace_name": ws_name,
                    "title": str(conv.get("title") or cid[:8]),
                }
        if len(token) >= 16 and "-" in token and " " not in token:
            return {
                "conversation_id": token,
                "workspace_path": "",
                "workspace_name": "",
                "title": token[:8],
            }
        return None

    async def _send(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        content: str,
        msg_id: str,
    ) -> None:
        if self.send_reply_fn is None:
            return
        try:
            msg_seq = self.store.next_msg_seq(qq_key, msg_id)
        except KeyError:
            msg_seq = 1
        await self.send_reply_fn(chat_type, target_id, content, msg_id, msg_seq)

    async def handle_incoming_message(
        self,
        chat_type: str,
        target_id: str,
        author_openid: str,
        content: str,
        msg_id: str,
        attachments=None,
    ) -> None:
        """Process an incoming C2C or group mention message from QQ."""
        cleaned = strip_qq_mention(content)
        parsed_attachments = extract_attachments(attachments)
        if not cleaned and not parsed_attachments:
            return

        qq_key = make_qq_key(chat_type, target_id)

        if author_openid not in self.allowed_openids:
            self._record_unauthorized(author_openid, chat_type)
            self._logger.warning(
                "[UNAUTHORIZED] openid=%s chat_type=%s target_id=%s - "
                "add this openid to allowed_openids in plugin settings",
                author_openid,
                chat_type,
                target_id,
            )
            return

        cmd = cleaned.lower() if cleaned else ""
        if cmd in {"/help", "/h", "/?"}:
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("help_reply"),
                msg_id,
            )
            return

        if cmd == "/ping":
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("ping_reply"),
                msg_id,
            )
            return

        if cmd == "/status":
            session = self.store.get_session(qq_key)
            workspace = (
                str(session.get("workspace_path") or "") if session is not None else ""
            ) or self.default_workspace or "未设置"
            effective_ws = "" if workspace == "未设置" else workspace
            model_display = format_model_display(
                self.resolve_model_for_workspace(effective_ws)
            )
            conv_id = (
                str(session.get("conversation_id") or "") if session is not None else ""
            ) or "未绑定"
            is_busy = bool(session.get("busy")) if session is not None else False
            has_pending = bool(
                session is not None and str(session.get("pending_context") or "").strip()
            )
            if is_busy:
                state = "忙碌（执行中）"
            elif has_pending:
                state = "空闲（已就绪压缩摘要，下条消息自动注入新对话）"
            else:
                state = "空闲"
            queue_size = self.get_queue_size(qq_key)
            proxy = mask_proxy_url(self.proxy_url) or "直连"
            status_text = t(
                "status_reply",
                version=BRIDGE_VERSION,
                workspace=workspace,
                model=model_display,
                conversation_id=conv_id,
                state=state,
                queue_size=queue_size,
                proxy=proxy,
            )
            attached_cid = (
                str(session.get("attached_conversation_id") or "").strip()
                if session is not None
                else ""
            )
            if attached_cid:
                attached_title = str(session.get("attached_title") or attached_cid[:8])
                attached_ws = str(session.get("attached_workspace_path") or "(沿用原工作区)")
                status_text += (
                    f"\n当前模式：直连跟进 → {attached_title} ({attached_cid[:8]})"
                    f"\n直连工作区：{attached_ws}（发 /detach 切回主控）"
                )
            handoff_count = len(self.store.get_handoff_notes(qq_key)) if session is not None else 0
            running_tasks = len(self.store.list_watched_tasks(status="running", limit=50))
            if handoff_count > 0 or running_tasks > 0:
                status_text += f"\n跨区跟进：运行中 {running_tasks} 个，待注入交接 {handoff_count} 条"
            await self._send(
                qq_key,
                chat_type,
                target_id,
                status_text,
                msg_id,
            )
            return

        if cmd in {"/tasks", "/t"}:
            session = self.store.get_session(qq_key)
            attached_cid = (
                str(session.get("attached_conversation_id") or "").strip()
                if session is not None
                else ""
            )
            tasks = self.store.list_watched_tasks(limit=20)
            summary = self._format_tasks_list(tasks, attached_conv_id=attached_cid)
            for chunk in chunk_message(sanitize_for_qq(summary)):
                await self._send(qq_key, chat_type, target_id, chunk, msg_id)
            return

        if cmd == "/attach" or cmd.startswith("/attach "):
            raw_ref = cleaned[7:].strip() if len(cleaned) > 7 else ""
            if len(raw_ref) >= 2 and (
                (raw_ref.startswith('"') and raw_ref.endswith('"'))
                or (raw_ref.startswith("'") and raw_ref.endswith("'"))
            ):
                raw_ref = raw_ref[1:-1].strip()
            if not raw_ref:
                await self._send(qq_key, chat_type, target_id, t("attach_usage"), msg_id)
                return

            session = self.store.get_session(qq_key)
            if session is not None and bool(session.get("busy")):
                await self._send(qq_key, chat_type, target_id, t("attach_busy"), msg_id)
                return

            target = self._resolve_attach_target(raw_ref)
            if target is None:
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("attach_not_found", ref=raw_ref),
                    msg_id,
                )
                return

            async with self._get_lock(qq_key):
                self._cancel_watchdog(qq_key)
                self._compacting_keys.discard(qq_key)
                self._get_queue(qq_key).clear()
                self.store.attach_conversation(
                    qq_key=qq_key,
                    chat_type=chat_type,
                    target_id=target_id,
                    conversation_id=target["conversation_id"],
                    workspace_path=target["workspace_path"],
                    title=target["title"],
                    last_msg_id=msg_id,
                )
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t(
                    "attach_success",
                    title=target["title"],
                    short_id=target["conversation_id"][:8],
                    workspace=target["workspace_path"] or target["workspace_name"] or "(默认)",
                ),
                msg_id,
            )
            return

        if cmd == "/detach":
            session = self.store.get_session(qq_key)
            if session is None or not str(session.get("attached_conversation_id") or "").strip():
                await self._send(qq_key, chat_type, target_id, t("detach_not_attached"), msg_id)
                return
            async with self._get_lock(qq_key):
                self._cancel_watchdog(qq_key)
                self._compacting_keys.discard(qq_key)
                self._get_queue(qq_key).clear()
                updated = self.store.detach_conversation(qq_key) or session
            ws_display = str(updated.get("workspace_path") or self.default_workspace or "未设置")
            conv_display = str(updated.get("conversation_id") or "未绑定（下条消息开启新对话）")
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("detach_success", workspace=ws_display, conversation_id=conv_display),
                msg_id,
            )
            return

        if cmd == "/unwatch" or cmd.startswith("/unwatch "):
            raw_ref = cleaned[8:].strip() if len(cleaned) > 8 else ""
            if not raw_ref:
                await self._send(qq_key, chat_type, target_id, t("unwatch_usage"), msg_id)
                return
            removed = self.store.unwatch_task(raw_ref)
            if removed is None:
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("unwatch_not_found", ref=raw_ref),
                    msg_id,
                )
                return
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t(
                    "unwatch_success",
                    task_id=removed["id"],
                    title=removed.get("title") or "(未命名任务)",
                    short_id=str(removed["conversation_id"])[:8],
                ),
                msg_id,
            )
            return

        is_newproj, raw_newproj_args = _split_newproject_command(cleaned)
        if is_newproj:
            session = self.store.get_session(qq_key)
            current_ws = (
                str(session.get("workspace_path") or "") if session is not None else ""
            ) or self.default_workspace
            proj_name, init_prompt = _parse_newproject_args(raw_newproj_args)
            if not proj_name:
                proj_root = resolve_projects_root(current_ws) or "(未设置，请配置 QQ_PROJECTS_ROOT)"
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("newproject_usage", projects_root=proj_root),
                    msg_id,
                )
                return

            try:
                res = await asyncio.to_thread(
                    create_agy_project,
                    proj_name,
                    default_workspace=current_ws,
                    prompt=init_prompt,
                    watch=False,
                    qq_key=qq_key,
                )
            except WorkspaceManagerError as exc:
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("newproject_failed", error=str(exc)),
                    msg_id,
                )
                return

            conv = res.get("conversation")
            if isinstance(conv, dict) and conv.get("conversation_id"):
                task = self.store.watch_task(
                    conversation_id=str(conv["conversation_id"]),
                    qq_key=qq_key,
                    workspace_path=str(res.get("workspace_folder") or ""),
                    workspace_name=str(res.get("workspace_name") or ""),
                    title=str(conv.get("title") or str(conv["conversation_id"])[:8]),
                    status="running",
                    auto_relay=True,
                )
                conv["watched"] = True
                conv["task_id"] = task["id"]

            reply_text = format_create_project_reply(res)
            for chunk in chunk_message(sanitize_for_qq(reply_text)):
                await self._send(qq_key, chat_type, target_id, chunk, msg_id)
            return

        if cmd == "/ws" or cmd.startswith("/ws ") or cmd == "/workspaces" or cmd.startswith("/workspaces "):
            if cmd.startswith("/workspaces"):
                raw_query = cleaned[11:].strip() if len(cleaned) > 11 else ""
            else:
                raw_query = cleaned[3:].strip() if len(cleaned) > 3 else ""
            if len(raw_query) >= 2 and (
                (raw_query.startswith('"') and raw_query.endswith('"'))
                or (raw_query.startswith("'") and raw_query.endswith("'"))
            ):
                raw_query = raw_query[1:-1].strip()

            if raw_query:
                ws = find_workspace(raw_query)
                if ws is None:
                    summary = format_workspaces_summary([], query=raw_query)
                else:
                    convs = list_agy_conversations(
                        project_id=ws["project_id"],
                        workspace=ws["primary_folder"],
                        limit=8,
                    )
                    summary = format_workspaces_summary([ws], convs, query=raw_query)
            else:
                workspaces = list_agy_workspaces()
                summary = format_workspaces_summary(workspaces)

            for chunk in chunk_message(sanitize_for_qq(summary)):
                await self._send(qq_key, chat_type, target_id, chunk, msg_id)
            return

        if cmd == "/model" or cmd.startswith("/model "):
            raw_arg = cleaned[6:].strip() if len(cleaned) > 6 else ""
            if len(raw_arg) >= 2 and (
                (raw_arg.startswith('"') and raw_arg.endswith('"'))
                or (raw_arg.startswith("'") and raw_arg.endswith("'"))
            ):
                raw_arg = raw_arg[1:-1].strip()

            session = self.store.get_session(qq_key)
            workspace = (
                str(session.get("workspace_path") or "") if session is not None else ""
            ) or self.default_workspace

            if not raw_arg:
                current_model = self.resolve_model_for_workspace(workspace)
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    format_model_menu(current_model),
                    msg_id,
                )
                return

            if workspace:
                normalized_model = self.set_workspace_model(workspace, raw_arg)
            else:
                normalized_model = self.set_default_model(raw_arg)
            model_display = format_model_display(normalized_model)
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("model_updated", model=model_display),
                msg_id,
            )
            return

        if cmd in {"/clear", "/unlock"}:
            async with self._get_lock(qq_key):
                self._cancel_watchdog(qq_key)
                self._compacting_keys.discard(qq_key)
                queue = self._get_queue(qq_key)
                dropped = len(queue)
                queue.clear()
                if self.store.get_session(qq_key) is not None:
                    self.store.set_busy(qq_key, False)
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("clear_reply", dropped=dropped),
                msg_id,
            )
            return

        if cmd == "/cd" or cmd.startswith("/cd "):
            raw_arg = cleaned[3:].strip() if len(cleaned) > 3 else ""
            if len(raw_arg) >= 2 and (
                (raw_arg.startswith('"') and raw_arg.endswith('"'))
                or (raw_arg.startswith("'") and raw_arg.endswith("'"))
            ):
                raw_arg = raw_arg[1:-1].strip()

            if not raw_arg:
                session = self.store.get_session(qq_key)
                current_workspace = (
                    str(session.get("workspace_path") or "") if session is not None else ""
                ) or self.default_workspace or "未设置"
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("cd_usage", workspace=current_workspace),
                    msg_id,
                )
                return

            expanded = os.path.expandvars(os.path.expanduser(raw_arg))
            normalized = normalize_workspace_path(expanded)
            target_path = Path(normalized)
            if not target_path.exists():
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("cd_not_found", path=normalized),
                    msg_id,
                )
                return
            if not target_path.is_dir():
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("cd_not_dir", path=normalized),
                    msg_id,
                )
                return

            allowed_roots = self.get_allowed_roots(include_data_dir=False)
            if not allowed_roots or not is_path_within_roots(target_path, allowed_roots):
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("cd_not_allowed", path=normalized),
                    msg_id,
                )
                return

            async with self._get_lock(qq_key):
                self._cancel_watchdog(qq_key)
                self._compacting_keys.discard(qq_key)
                self._get_queue(qq_key).clear()
                self.store.update_workspace(
                    qq_key=qq_key,
                    chat_type=chat_type,
                    target_id=target_id,
                    workspace_path=normalized,
                    last_msg_id=msg_id,
                    reset_conversation=True,
                )
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("cd_success", path=normalized),
                msg_id,
            )
            return

        if cmd == "/new":
            async with self._get_lock(qq_key):
                self._cancel_watchdog(qq_key)
                self._compacting_keys.discard(qq_key)
                self.store.clear_conversation(qq_key)
                self._get_queue(qq_key).clear()
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("new_reply"),
                msg_id,
            )
            return

        if cmd == "/compact" or cmd.startswith("/compact "):
            focus = cleaned[8:].strip() if len(cleaned) > 8 else ""
            compact_reject = ""
            async with self._get_lock(qq_key):
                session = self.store.get_session(qq_key)
                if session is not None and str(session.get("attached_conversation_id") or "").strip():
                    compact_reject = "compact_attached_blocked"
                elif session is None or not str(session.get("conversation_id") or "").strip():
                    compact_reject = "compact_no_session"
                elif bool(session.get("busy")):
                    compact_reject = "compact_busy"
                else:
                    self.store.update_last_msg(qq_key, msg_id)
                    self.store.set_busy(qq_key, True)
                    self._compacting_keys.add(qq_key)

            if compact_reject:
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t(compact_reject),
                    msg_id,
                )
                return

            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("compact_started"),
                msg_id,
            )
            focus_section = t("compact_focus_section", focus=focus) if focus else ""
            prompt = t("compact_prompt", focus_section=focus_section)
            await self._dispatch_to_agy(qq_key, chat_type, target_id, prompt, msg_id)
            return

        if parsed_attachments:
            current_session = self.store.get_session(qq_key)
            workspace = (
                str(current_session.get("workspace_path") or "")
                if current_session is not None
                else ""
            ) or self.default_workspace
            upload_dir = resolve_upload_dir(workspace, self.data_dir)
            att_result = await self._attachment_downloader(
                parsed_attachments,
                upload_dir,
                max_bytes=self.max_attachment_bytes,
            )
            if not att_result.downloaded and not cleaned:
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    t("attachment_all_failed", errors="\n".join(att_result.errors)),
                    msg_id,
                )
                return
            dispatch_text = format_attachments_prompt(
                cleaned,
                att_result,
                default_prompt=t("attachment_default_prompt"),
            )
        else:
            dispatch_text = cleaned

        queued = False
        queue_full = False
        async with self._get_lock(qq_key):
            session = self.store.get_session(qq_key)
            if session is None:
                self.store.upsert_session(
                    qq_key=qq_key,
                    chat_type=chat_type,
                    target_id=target_id,
                    conversation_id="",
                    workspace_path=self.default_workspace,
                    last_msg_id=msg_id,
                    busy=0,
                )
            else:
                self.store.update_last_msg(qq_key, msg_id)
                self.store.reset_auto_wake_streak(qq_key)

            if session is not None and bool(session.get("busy")):
                queue = self._get_queue(qq_key)
                if len(queue) < self.max_queue_size:
                    queue.append((dispatch_text, msg_id))
                    queued = True
                else:
                    queue_full = True
            else:
                self.store.set_busy(qq_key, True)

        if queue_full:
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("queue_full"),
                msg_id,
            )
            return

        if queued:
            await self._send(
                qq_key,
                chat_type,
                target_id,
                t("queued"),
                msg_id,
            )
            return

        await self._dispatch_to_agy(qq_key, chat_type, target_id, dispatch_text, msg_id)

    @staticmethod
    def _is_permission_denied_error(exc: Exception) -> bool:
        """Detect cross-project PermissionDenied errors returned by agentapi."""
        text = str(exc).lower()
        return any(
            marker in text
            for marker in (
                "permissiondenied",
                "permission_denied",
                "source project_id does not match target project_id",
                "cross_project_denied",
            )
        )

    @staticmethod
    def _is_conversation_not_found_error(exc: Exception) -> bool:
        """Detect stale/deleted Antigravity conversations returned by agentapi."""
        text = str(exc).lower()
        return any(
            marker in text
            for marker in (
                "trajectory not found",
                "code = notfound",
                "not_found",
                "conversation not found",
            )
        )

    async def _create_and_bind_conversation(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        workspace: str,
        content: str,
        msg_id: str,
        pending_context: str,
        target_model: str,
        use_explicit_model: bool,
    ) -> str:
        if pending_context:
            dispatch_content = t(
                "compact_context_prefix",
                summary=pending_context,
                message=content,
            )
        else:
            dispatch_content = content
        self._logger.info(
            "Creating new Antigravity conversation for %s (workspace=%s, model=%s)",
            qq_key,
            workspace or "(none)",
            target_model or "default",
        )
        if use_explicit_model:
            new_conv_id = await self.agy.new_conversation(
                dispatch_content,
                workspace,
                model=target_model,
            )
        else:
            new_conv_id = await self.agy.new_conversation(
                dispatch_content,
                workspace,
            )
        self.store.upsert_session(
            qq_key=qq_key,
            chat_type=chat_type,
            target_id=target_id,
            conversation_id=new_conv_id,
            workspace_path=workspace,
            last_msg_id=msg_id,
            busy=1,
        )
        if pending_context:
            self.store.set_pending_context(qq_key, "")
        return new_conv_id

    async def _dispatch_to_agy(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        content: str,
        msg_id: str,
    ) -> None:
        session = self.store.get_session(qq_key) or {}
        attached_conv_id = str(session.get("attached_conversation_id") or "").strip()
        attached_workspace = str(session.get("attached_workspace_path") or "").strip()
        conv_id = str(session.get("conversation_id") or "")
        workspace = str(session.get("workspace_path") or self.default_workspace)
        pending_context = str(session.get("pending_context") or "").strip()

        self._cancel_watchdog(qq_key, invalidate_token=False)
        token = self._next_dispatch_token(qq_key)
        effective_ws = attached_workspace if attached_conv_id else workspace
        target_model = self.resolve_model_for_workspace(effective_ws)
        raw_agy_default = getattr(self.agy, "default_model", "")
        agy_default = (
            normalize_model_name(raw_agy_default)
            if isinstance(raw_agy_default, str)
            else ""
        )
        use_explicit_model = target_model != agy_default

        if attached_conv_id:
            try:
                if use_explicit_model:
                    await self.agy.send_message(attached_conv_id, content, model=target_model)
                else:
                    await self.agy.send_message(attached_conv_id, content)
                if self.store.get_watched_task(attached_conv_id) is not None:
                    self.store.watch_task(
                        attached_conv_id,
                        qq_key=qq_key,
                        workspace_path=attached_workspace,
                        status="running",
                    )
            except Exception as send_exc:  # noqa: BLE001
                self._cancel_watchdog(qq_key)
                if self._is_conversation_not_found_error(send_exc):
                    self._logger.warning(
                        "Attached conversation %s for %s no longer exists; detaching to primary session.",
                        attached_conv_id,
                        qq_key,
                    )
                    self.store.detach_conversation(qq_key)
                    await self._send(
                        qq_key,
                        chat_type,
                        target_id,
                        t("attach_missing_detached"),
                        msg_id,
                    )
                    return
                self.store.set_busy(qq_key, False)
                self._logger.error(
                    "Failed to dispatch attached message to Antigravity for %s: %s",
                    qq_key,
                    send_exc,
                    exc_info=not isinstance(send_exc, AgyClientError),
                )
                await self._send(
                    qq_key,
                    chat_type,
                    target_id,
                    sanitize_for_qq(f"调用 Antigravity 失败：{send_exc}"),
                    msg_id,
                )
                return

            if self._dispatch_tokens.get(qq_key) == token:
                self._start_watchdog(qq_key, chat_type, target_id, msg_id, token)
            return

        handoff_notes = (
            [] if qq_key in self._compacting_keys else self.store.get_handoff_notes(qq_key)
        )
        dispatch_content = (
            t(
                "handoff_context_prefix",
                notes=self._format_handoff_notes(handoff_notes),
                message=content,
            )
            if handoff_notes
            else content
        )
        try:
            if conv_id:
                try:
                    if use_explicit_model:
                        await self.agy.send_message(conv_id, dispatch_content, model=target_model)
                    else:
                        await self.agy.send_message(conv_id, dispatch_content)
                except Exception as send_exc:  # noqa: BLE001
                    if not self._is_conversation_not_found_error(send_exc):
                        raise
                    self._logger.warning(
                        "Bound conversation %s for %s no longer exists; clearing stale binding (compacting=%s).",
                        conv_id,
                        qq_key,
                        qq_key in self._compacting_keys,
                    )
                    if qq_key in self._compacting_keys:
                        self._cancel_watchdog(qq_key)
                        self._compacting_keys.discard(qq_key)
                        self.store.clear_conversation(qq_key)
                        await self._send(
                            qq_key,
                            chat_type,
                            target_id,
                            t("compact_session_missing"),
                            msg_id,
                        )
                        return
                    self.store.clear_conversation(qq_key)
                    await self._create_and_bind_conversation(
                        qq_key=qq_key,
                        chat_type=chat_type,
                        target_id=target_id,
                        workspace=workspace,
                        content=dispatch_content,
                        msg_id=msg_id,
                        pending_context="",
                        target_model=target_model,
                        use_explicit_model=use_explicit_model,
                    )
            else:
                await self._create_and_bind_conversation(
                    qq_key=qq_key,
                    chat_type=chat_type,
                    target_id=target_id,
                    workspace=workspace,
                    content=dispatch_content,
                    msg_id=msg_id,
                    pending_context=pending_context,
                    target_model=target_model,
                    use_explicit_model=use_explicit_model,
                )
            if handoff_notes:
                self.store.clear_handoff_notes(qq_key)
        except Exception as exc:  # noqa: BLE001 - report AgyClientError and unexpected errors
            self._cancel_watchdog(qq_key)
            self._compacting_keys.discard(qq_key)
            self.store.set_busy(qq_key, False)
            self._logger.error(
                "Failed to dispatch message to Antigravity for %s: %s",
                qq_key,
                exc,
                exc_info=not isinstance(exc, AgyClientError),
            )
            await self._send(
                qq_key,
                chat_type,
                target_id,
                sanitize_for_qq(f"调用 Antigravity 失败：{exc}"),
                msg_id,
            )
            return

        if self._dispatch_tokens.get(qq_key) == token:
            self._start_watchdog(qq_key, chat_type, target_id, msg_id, token)

    async def handle_hook_stop(
        self,
        conversation_id: str,
        reply_text: str,
        error: str = "",
    ) -> bool:
        """Deliver a completed Antigravity reply back to QQ and advance the queue."""
        attached_session = self.store.get_session_by_attached_conversation(conversation_id)
        if attached_session is not None:
            qq_key = str(attached_session["qq_key"])
            self._cancel_watchdog(qq_key)
            chat_type = str(attached_session["chat_type"])
            target_id = str(attached_session["target_id"])
            last_msg_id = str(attached_session.get("last_msg_id") or "")

            cleaned_reply = (reply_text or "").strip()
            cleaned_error = (error or "").strip()
            if cleaned_reply:
                final_text = cleaned_reply
                task_status = "completed"
                summary = self._summarize_task_reply(cleaned_reply)
            elif cleaned_error:
                final_text = f"{t('error_prefix')}{cleaned_error}"
                task_status = "failed"
                summary = self._summarize_task_reply(cleaned_error)
            else:
                final_text = t("done_no_text")
                task_status = "completed"
                summary = final_text

            if self.store.get_watched_task(conversation_id) is not None:
                self.store.complete_watched_task(
                    conversation_id,
                    status=task_status,
                    summary=summary,
                )

            for chunk in chunk_message(sanitize_for_qq(final_text)):
                await self._send(qq_key, chat_type, target_id, chunk, last_msg_id)

            next_item: tuple[str, str] | None = None
            async with self._get_lock(qq_key):
                queue = self._get_queue(qq_key)
                if queue:
                    next_item = queue.popleft()
                    self.store.update_last_msg(qq_key, next_item[1])
                else:
                    self.store.set_busy(qq_key, False)

            if next_item is not None:
                next_content, next_msg_id = next_item
                self.store.update_last_msg(qq_key, next_msg_id)
                await self._dispatch_to_agy(
                    qq_key,
                    chat_type,
                    target_id,
                    next_content,
                    next_msg_id,
                )
            return True

        session = self.store.get_session_by_conversation(conversation_id)
        if session is None:
            task = self.store.get_watched_task(conversation_id)
            if task is None or str(task.get("status") or "") != "running":
                return False

            cleaned_reply = (reply_text or "").strip()
            cleaned_error = (error or "").strip()
            is_failed = bool(cleaned_error and not cleaned_reply)
            task_status = "failed" if is_failed else "completed"
            summary = self._summarize_task_reply(cleaned_error if is_failed else cleaned_reply)

            updated_task = (
                self.store.complete_watched_task(
                    conversation_id,
                    status=task_status,
                    summary=summary,
                )
                or task
            )

            target_session = None
            preferred_qq_key = str(updated_task.get("qq_key") or "").strip()
            if preferred_qq_key:
                target_session = self.store.get_session(preferred_qq_key)
            if target_session is None:
                target_session = self.store.get_most_recent_session()

            if target_session is not None:
                t_qq_key = str(target_session["qq_key"])
                t_chat_type = str(target_session["chat_type"])
                t_target_id = str(target_session["target_id"])
                t_last_msg_id = str(target_session.get("last_msg_id") or "")
                ws_label = (
                    str(updated_task.get("workspace_name") or "").strip()
                    or str(updated_task.get("workspace_path") or "").strip()
                    or "(未指定工作区)"
                )
                title_label = str(updated_task.get("title") or "").strip() or conversation_id[:8]
                auto_relay = bool(updated_task.get("auto_relay", 1))
                auto_wake = bool(updated_task.get("auto_wake", 0))
                status_label = "异常" if is_failed else "完成"

                def _buffer_handoff_note() -> None:
                    if auto_relay:
                        self.store.append_handoff_note(
                            t_qq_key,
                            {
                                "task_id": updated_task["id"],
                                "conversation_id": conversation_id,
                                "workspace": ws_label,
                                "title": title_label,
                                "status": task_status,
                                "summary": summary,
                                "completed_at": time.time(),
                            },
                        )

                async def _push_task_fallback(tpl_key: str, **extra_kwargs: object) -> None:
                    push_text = t(
                        tpl_key,
                        task_id=updated_task["id"],
                        workspace=ws_label,
                        title=title_label,
                        short_id=conversation_id[:8],
                        summary=summary,
                        **extra_kwargs,
                    )
                    for chunk in chunk_message(sanitize_for_qq(push_text)):
                        await self._send(t_qq_key, t_chat_type, t_target_id, chunk, t_last_msg_id)

                if auto_wake:
                    wake_queued = False
                    wake_dispatch_now = False
                    fallback_tpl = ""
                    fallback_kwargs: dict[str, object] = {}
                    wake_prompt = ""

                    async with self._get_lock(t_qq_key):
                        fresh = self.store.get_session(t_qq_key) or target_session
                        is_attached = bool(str(fresh.get("attached_conversation_id") or "").strip())
                        has_master_conv = bool(str(fresh.get("conversation_id") or "").strip())
                        streak = int(fresh.get("auto_wake_streak") or 0)

                        if is_attached or not has_master_conv:
                            fallback_tpl = "task_failed_push" if is_failed else "task_completed_push"
                        elif self.max_auto_wakes <= 0 or streak >= self.max_auto_wakes:
                            fallback_tpl = "auto_wake_circuit_open"
                            fallback_kwargs = {
                                "status_label": status_label,
                                "max_streak": self.max_auto_wakes,
                            }
                        else:
                            new_streak = streak + 1
                            wake_prompt = t(
                                "auto_wake_prompt",
                                task_id=updated_task["id"],
                                streak=new_streak,
                                max_streak=self.max_auto_wakes,
                                workspace=ws_label,
                                title=title_label,
                                short_id=conversation_id[:8],
                                status_label=status_label,
                                summary=summary,
                            )
                            if bool(fresh.get("busy")):
                                queue = self._get_queue(t_qq_key)
                                if len(queue) < self.max_queue_size:
                                    self.store.increment_auto_wake_streak(t_qq_key)
                                    queue.append((wake_prompt, t_last_msg_id))
                                    wake_queued = True
                                else:
                                    fallback_tpl = "task_failed_push" if is_failed else "task_completed_push"
                            else:
                                self.store.increment_auto_wake_streak(t_qq_key)
                                self.store.set_busy(t_qq_key, True)
                                wake_dispatch_now = True

                    if fallback_tpl:
                        await _push_task_fallback(fallback_tpl, **fallback_kwargs)
                        _buffer_handoff_note()
                        return True

                    if wake_queued:
                        self._logger.info(
                            "Queued silent auto-wake for %s from task #%s (%s)",
                            t_qq_key,
                            updated_task["id"],
                            conversation_id[:8],
                        )
                        return True

                    if wake_dispatch_now:
                        self._logger.info(
                            "Dispatching silent auto-wake for %s from task #%s (%s)",
                            t_qq_key,
                            updated_task["id"],
                            conversation_id[:8],
                        )
                        await self._dispatch_to_agy(
                            t_qq_key,
                            t_chat_type,
                            t_target_id,
                            wake_prompt,
                            t_last_msg_id,
                        )
                        return True

                tpl_key = "task_failed_push" if is_failed else "task_completed_push"
                await _push_task_fallback(tpl_key)
                _buffer_handoff_note()
            return True

        qq_key = str(session["qq_key"])
        self._cancel_watchdog(qq_key)
        is_compacting = qq_key in self._compacting_keys
        self._compacting_keys.discard(qq_key)
        chat_type = str(session["chat_type"])
        target_id = str(session["target_id"])
        last_msg_id = str(session.get("last_msg_id") or "")

        cleaned_reply = (reply_text or "").strip()
        cleaned_error = (error or "").strip()
        if is_compacting:
            if cleaned_reply:
                self.store.complete_compact(qq_key, cleaned_reply)
                final_text = t("compact_done", summary=cleaned_reply)
            elif cleaned_error:
                final_text = t("compact_failed", error=cleaned_error)
            else:
                final_text = t("compact_empty_reply")
        elif cleaned_reply:
            final_text = cleaned_reply
        elif cleaned_error:
            final_text = f"{t('error_prefix')}{cleaned_error}"
        else:
            final_text = t("done_no_text")

        chunks = chunk_message(sanitize_for_qq(final_text))
        for chunk in chunks:
            await self._send(qq_key, chat_type, target_id, chunk, last_msg_id)

        next_item: tuple[str, str] | None = None
        async with self._get_lock(qq_key):
            queue = self._get_queue(qq_key)
            if queue:
                next_item = queue.popleft()
                self.store.update_last_msg(qq_key, next_item[1])
            else:
                self.store.set_busy(qq_key, False)

        if next_item is not None:
            next_content, next_msg_id = next_item
            # Ensure last_msg_id points to the queued message after sending the timeout notice for msg_id.
            self.store.update_last_msg(qq_key, next_msg_id)
            await self._dispatch_to_agy(
                qq_key,
                chat_type,
                target_id,
                next_content,
                next_msg_id,
            )

        return True

    async def send_file_to_qq(
        self,
        file_path: str,
        *,
        qq_key: str = "",
        file_type: str = "auto",
        caption: str = "",
        file_name: str = "",
    ) -> tuple[int, dict[str, object]]:
        """Validate, upload (Base64 <=5MB or chunked >5MB), and send a local file to an allowlisted QQ target."""
        raw_path = (file_path or "").strip()
        if not raw_path:
            return 400, {
                "ok": False,
                "error_code": "file_not_found",
                "error": "file_path is required.",
            }
        resolved_path = Path(os.path.expandvars(os.path.expanduser(raw_path))).resolve()
        if not resolved_path.exists() or not resolved_path.is_file():
            return 404, {
                "ok": False,
                "error_code": "file_not_found",
                "error": f"File not found or not a regular file: {resolved_path}",
            }
        if is_sensitive_file_path(resolved_path):
            return 403, {
                "ok": False,
                "error_code": "sensitive_file_blocked",
                "error": f"Blocked sensitive filename: {resolved_path.name}",
            }
        allowed_roots = self.get_allowed_roots(include_data_dir=True)
        if not allowed_roots or not is_path_within_roots(resolved_path, allowed_roots):
            return 403, {
                "ok": False,
                "error_code": "path_not_allowed",
                "error": f"File path is outside allowed roots: {resolved_path}",
            }
        size_bytes = resolved_path.stat().st_size
        if size_bytes <= 0:
            return 400, {
                "ok": False,
                "error_code": "file_not_found",
                "error": f"Cannot send an empty file: {resolved_path}",
            }
        if size_bytes > self.max_outbound_file_bytes:
            max_mb = round(self.max_outbound_file_bytes / (1024 * 1024), 1)
            return 413, {
                "ok": False,
                "error_code": "file_too_large",
                "size_bytes": size_bytes,
                "max_bytes": self.max_outbound_file_bytes,
                "error": (
                    f"File size ({size_bytes} bytes) exceeds the {max_mb}MB outbound upload limit."
                ),
                "hint": f"请先将文件压缩（zip/7z）或缩小体积至 {max_mb}MB 以内后再发送。",
            }

        target_qq_key = (qq_key or "").strip()
        session = None
        chat_type = ""
        target_id = ""

        if target_qq_key:
            session = self.store.get_session(target_qq_key)
            if session is not None:
                chat_type = str(session["chat_type"])
                target_id = str(session["target_id"])
            elif ":" in target_qq_key:
                chat_type, target_id = target_qq_key.split(":", 1)
                chat_type = chat_type.strip().lower()
                target_id = target_id.strip()
            else:
                return 400, {
                    "ok": False,
                    "error_code": "not_allowed",
                    "error": f"Invalid qq_key format: {target_qq_key}",
                }
        else:
            sessions = self.store.list_sessions(limit=20)
            c2c_session = next(
                (s for s in sessions if str(s.get("chat_type") or "") == "c2c"),
                None,
            )
            session = c2c_session or self.store.get_most_recent_session()
            if session is None:
                return 404, {
                    "ok": False,
                    "error_code": "not_allowed",
                    "error": "No active QQ session found to send the file to.",
                }
            target_qq_key = str(session["qq_key"])
            chat_type = str(session["chat_type"])
            target_id = str(session["target_id"])

        if chat_type == "c2c":
            if target_id not in self.allowed_openids:
                return 403, {
                    "ok": False,
                    "error_code": "not_allowed",
                    "error": f"Target openid is not in allowed_openids: {target_id}",
                }
        elif chat_type == "group":
            if session is None and target_id not in self.allowed_openids and target_qq_key not in self.allowed_openids:
                return 403, {
                    "ok": False,
                    "error_code": "not_allowed",
                    "error": f"Target group is not authorized: {target_qq_key}",
                }
        else:
            return 400, {
                "ok": False,
                "error_code": "not_allowed",
                "error": f"Unsupported chat_type: {chat_type}",
            }

        if self.send_file_fn is None:
            return 503, {
                "ok": False,
                "error_code": "send_failed",
                "error": "QQ bot is not connected yet.",
            }

        qq_file_type = resolve_outbound_file_type(resolved_path, file_type)
        final_name = Path(file_name).name.strip() if (file_name or "").strip() else resolved_path.name
        if not final_name:
            final_name = resolved_path.name

        last_msg_id = str(session.get("last_msg_id") or "") if session is not None else ""
        msg_seq = 1
        if last_msg_id and session is not None:
            try:
                msg_seq = self.store.next_msg_seq(target_qq_key, last_msg_id)
            except KeyError:
                msg_seq = 1

        try:
            send_res = await self.send_file_fn(
                chat_type,
                target_id,
                resolved_path,
                qq_file_type,
                final_name,
                last_msg_id,
                msg_seq,
            )
        except OutboundFileError as exc:
            return 502, {
                "ok": False,
                "error_code": exc.error_code,
                "error": str(exc),
            }
        except Exception as exc:  # noqa: BLE001
            return 502, {
                "ok": False,
                "error_code": "send_failed",
                "error": str(exc),
            }

        caption_text = (caption or "").strip()
        caption_sent = False
        if caption_text and self.send_reply_fn is not None:
            try:
                await self._send(
                    target_qq_key,
                    chat_type,
                    target_id,
                    sanitize_for_qq(caption_text),
                    last_msg_id,
                )
                caption_sent = True
            except Exception as exc:  # noqa: BLE001
                self._logger.warning(
                    "Failed to send file caption for %s: %s",
                    target_qq_key,
                    exc,
                )

        result: dict[str, object] = {
            "ok": True,
            "file_type": "image" if qq_file_type == 1 else "file",
            "file_name": final_name,
            "size_bytes": size_bytes,
            "qq_key": target_qq_key,
            "mode": str(send_res.get("mode") or ("passive" if last_msg_id else "active")),
            "via": str(send_res.get("via") or "qq_v2_base64"),
        }
        if caption_text:
            result["caption_sent"] = caption_sent
        return 200, result


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_allowed_loopback_host(host_header: str) -> bool:
    """Return True if an HTTP Host header targets loopback only (anti-DNS-rebinding)."""
    raw = (host_header or "").strip().lower()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ", "\t", "\r", "\n")):
        return False
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return False
        hostname = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return False
        return hostname == "::1"
    if ":" in raw:
        hostname, port_str = raw.rsplit(":", 1)
        if not port_str.isdigit():
            return False
    else:
        hostname = raw
    return hostname in _LOOPBACK_HOSTS


def _is_allowed_origin(origin_header: str, request_host: str) -> bool:
    """Return True only when an Origin header strictly matches the loopback request Host."""
    raw = (origin_header or "").strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname not in _LOOPBACK_HOSTS:
        return False
    return parsed.netloc.lower() == (request_host or "").strip().lower()


def _restrict_file_to_current_user(path: Path) -> None:
    """Best-effort restriction of a sensitive local file (e.g. ipc.json) to the current user."""
    try:
        if os.name == "nt":
            username = (os.environ.get("USERNAME") or "").strip()
            domain = (os.environ.get("USERDOMAIN") or "").strip()
            principal = f"{domain}\\{username}" if (domain and username) else username
            if not principal:
                return
            kwargs: dict[str, object] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "timeout": 5,
                "check": False,
            }
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window:
                kwargs["creationflags"] = create_no_window
            subprocess.run(
                [
                    "icacls",
                    str(path),
                    "/inheritance:r",
                    "/grant:r",
                    f"{principal}:(R,W)",
                ],
                **kwargs,
            )
        else:
            os.chmod(path, 0o600)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to restrict permissions on %s: %s", path, exc)


def create_ipc_app(
    coordinator: BridgeCoordinator,
    token: str,
    data_dir: Path | None = None,
):
    """Create the local aiohttp application serving dashboard, status, logs, and hook endpoints."""
    if web is None:
        raise RuntimeError("aiohttp is required to run the local IPC HTTP server")

    @web.middleware
    async def ipc_security_middleware(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        host_header = request.headers.get("Host", "").strip()
        if not _is_allowed_loopback_host(host_header):
            return web.json_response(
                {"ok": False, "error_code": "forbidden_host", "error": "forbidden_host"},
                status=403,
            )

        path = request.path or ""
        if path.startswith("/api/") or path.startswith("/hook/"):
            origin = request.headers.get("Origin")
            if origin is not None and not _is_allowed_origin(origin, host_header):
                return web.json_response(
                    {"ok": False, "error_code": "forbidden_origin", "error": "forbidden_origin"},
                    status=403,
                )
            sec_fetch_site = request.headers.get("Sec-Fetch-Site")
            if sec_fetch_site is not None and sec_fetch_site.strip().lower() not in {
                "same-origin",
                "none",
            }:
                return web.json_response(
                    {"ok": False, "error_code": "forbidden_origin", "error": "forbidden_origin"},
                    status=403,
                )
            provided = request.headers.get("X-Bridge-Token", "")
            if not provided or not secrets.compare_digest(provided, token):
                return web.json_response(
                    {"ok": False, "error_code": "unauthorized", "error": "unauthorized"},
                    status=401,
                )

        return await handler(request)

    app = web.Application(middlewares=[ipc_security_middleware])
    resolved_data_dir = Path(data_dir) if data_dir is not None else coordinator.data_dir

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def hook_stop_handler(request: web.Request) -> web.Response:
        provided = request.headers.get("X-Bridge-Token", "")
        if not provided or not secrets.compare_digest(provided, token):
            return web.json_response({"error": "unauthorized"}, status=401)

        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)

        if not isinstance(payload, dict):
            return web.json_response({"error": "invalid_payload"}, status=400)

        conversation_id = str(payload.get("conversation_id") or "")
        reply_text = str(payload.get("reply_text") or "")
        error = str(payload.get("error") or "")

        if not conversation_id:
            return web.json_response({"error": "missing_conversation_id"}, status=400)

        delivered = await coordinator.handle_hook_stop(
            conversation_id=conversation_id,
            reply_text=reply_text,
            error=error,
        )
        return web.json_response({"delivered": delivered})

    async def dashboard_handler(_request: web.Request) -> web.Response:
        return web.Response(
            text=render_dashboard_html(bridge_token=token),
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    async def status_handler(_request: web.Request) -> web.Response:
        sessions = coordinator.store.list_sessions(limit=20)
        for sess in sessions:
            sess["queue_size"] = coordinator.get_queue_size(str(sess.get("qq_key") or ""))
            sess["handoff_count"] = len(
                coordinator.store.get_handoff_notes(str(sess.get("qq_key") or ""))
            )
        watched_tasks = coordinator.store.list_watched_tasks(limit=30)
        effective_model = coordinator.resolve_model_for_workspace(
            coordinator.default_workspace
        )
        return web.json_response(
            {
                "status": "ok",
                "version": BRIDGE_VERSION,
                "credentials_configured": coordinator.credentials_configured,
                "bot_ready": coordinator.bot_ready,
                "robot_name": coordinator.robot_name,
                "last_error": coordinator.last_error,
                "allowed_count": len(coordinator.allowed_openids),
                "default_model": effective_model or "default",
                "default_model_display": format_model_display(effective_model),
                "proxy_url": mask_proxy_url(coordinator.proxy_url),
                "recent_unauthorized": list(coordinator.recent_unauthorized),
                "sessions": sessions,
                "watched_tasks": watched_tasks,
            }
        )

    async def logs_handler(request: web.Request) -> web.Response:
        raw_lines = request.query.get("lines", str(DEFAULT_LOG_TAIL_LINES))
        try:
            limit = int(raw_lines)
        except ValueError:
            limit = DEFAULT_LOG_TAIL_LINES
        log_path = (resolved_data_dir / "bridge.log") if resolved_data_dir is not None else None
        lines = read_log_tail(log_path, lines=limit)
        return web.json_response(
            {
                "lines": lines,
                "text": "\n".join(lines),
                "count": len(lines),
            }
        )

    async def unlock_session_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict) or not str(payload.get("qq_key") or "").strip():
            return web.json_response({"error": "missing_qq_key"}, status=400)
        qq_key = str(payload["qq_key"]).strip()
        unlocked = await coordinator.force_unlock_session(qq_key)
        if not unlocked:
            return web.json_response({"error": "session_not_found", "qq_key": qq_key}, status=404)
        return web.json_response({"ok": True, "qq_key": qq_key, "unlocked": True})

    async def reset_session_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict) or not str(payload.get("qq_key") or "").strip():
            return web.json_response({"error": "missing_qq_key"}, status=400)
        qq_key = str(payload["qq_key"]).strip()
        reset_ok = await coordinator.reset_session(qq_key)
        if not reset_ok:
            return web.json_response({"error": "session_not_found", "qq_key": qq_key}, status=404)
        return web.json_response({"ok": True, "qq_key": qq_key, "reset": True})

    async def set_model_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict) or "model" not in payload or payload["model"] is None:
            return web.json_response({"error": "missing_model"}, status=400)
        raw_model = str(payload["model"])
        raw_workspace = str(payload.get("workspace") or "").strip()
        if raw_workspace:
            resolved = coordinator.set_workspace_model(raw_workspace, raw_model)
        else:
            resolved = coordinator.set_default_model(raw_model)
        display = format_model_display(resolved)
        return web.json_response({"ok": True, "default_model": resolved, "display": display})

    async def workspaces_handler(request: web.Request) -> web.Response:
        query = request.query.get("q", "").strip()
        if query:
            ws = find_workspace(query)
            if ws is None:
                return web.json_response({"ok": True, "workspaces": [], "conversations": []})
            convs = list_agy_conversations(
                project_id=ws["project_id"],
                workspace=ws["primary_folder"],
                limit=15,
            )
            return web.json_response({"ok": True, "workspaces": [ws], "conversations": convs})
        return web.json_response({"ok": True, "workspaces": list_agy_workspaces()})

    async def detach_session_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict) or not str(payload.get("qq_key") or "").strip():
            return web.json_response({"error": "missing_qq_key"}, status=400)
        qq_key = str(payload["qq_key"]).strip()
        detached = await coordinator.detach_session(qq_key)
        if not detached:
            return web.json_response({"error": "not_attached", "qq_key": qq_key}, status=404)
        return web.json_response({"ok": True, "qq_key": qq_key, "detached": True})

    async def tasks_handler(request: web.Request) -> web.Response:
        status_filter = request.query.get("status", "").strip() or None
        tasks = coordinator.store.list_watched_tasks(status=status_filter, limit=50)
        return web.json_response({"ok": True, "tasks": tasks})

    async def watch_task_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "invalid_payload"}, status=400)
        conversation_id = str(payload.get("conversation_id") or "").strip()
        if not conversation_id:
            return web.json_response({"error": "missing_conversation_id"}, status=400)
        raw_auto_wake = payload.get("auto_wake")
        auto_wake_val = None if raw_auto_wake is None else bool(raw_auto_wake)
        task = coordinator.store.watch_task(
            conversation_id=conversation_id,
            qq_key=str(payload.get("qq_key") or ""),
            workspace_path=str(payload.get("workspace_path") or ""),
            workspace_name=str(payload.get("workspace_name") or ""),
            title=str(payload.get("title") or ""),
            status=str(payload.get("status") or "running"),
            auto_relay=bool(payload.get("auto_relay", True)),
            auto_wake=auto_wake_val,
        )
        return web.json_response({"ok": True, "task": task})

    async def send_conv_handler(request: web.Request) -> web.Response:
        provided = request.headers.get("X-Bridge-Token", "")
        if not provided or not secrets.compare_digest(provided, token):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)

        conversation_id = str(payload.get("conversation_id") or "").strip()
        content = str(payload.get("content") or "").strip()
        if not conversation_id:
            return web.json_response({"ok": False, "error": "missing_conversation_id"}, status=400)
        if not content:
            return web.json_response({"ok": False, "error": "missing_content"}, status=400)

        raw_model = str(payload.get("model") or "").strip()
        try:
            if raw_model:
                await coordinator.agy.send_message(conversation_id, content, model=raw_model)
            else:
                await coordinator.agy.send_message(conversation_id, content)
        except Exception as exc:  # noqa: BLE001
            if coordinator._is_permission_denied_error(exc):
                return web.json_response(
                    {
                        "ok": False,
                        "error_code": "cross_project_denied",
                        "error": str(exc),
                    },
                    status=403,
                )
            if coordinator._is_conversation_not_found_error(exc):
                return web.json_response(
                    {
                        "ok": False,
                        "error_code": "conversation_not_found",
                        "error": str(exc),
                    },
                    status=404,
                )
            return web.json_response(
                {
                    "ok": False,
                    "error_code": "dispatch_failed",
                    "error": str(exc),
                },
                status=502,
            )

        res: dict[str, object] = {
            "ok": True,
            "conversation_id": conversation_id,
            "as_user": True,
            "via": "sidecar_ipc",
        }
        watch = bool(payload.get("watch", True))
        if watch:
            raw_auto_wake = payload.get("auto_wake")
            auto_wake_val = None if raw_auto_wake is None else bool(raw_auto_wake)
            task = coordinator.store.watch_task(
                conversation_id=conversation_id,
                qq_key=str(payload.get("qq_key") or ""),
                workspace_path=str(payload.get("workspace_path") or ""),
                workspace_name=str(payload.get("workspace_name") or ""),
                title=str(payload.get("title") or ""),
                status="running",
                auto_relay=bool(payload.get("auto_relay", True)),
                auto_wake=auto_wake_val,
            )
            res["watched"] = True
            res["task_id"] = task["id"]
        else:
            res["watched"] = False
        return web.json_response(res)

    async def unwatch_task_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "invalid_payload"}, status=400)
        ref = str(payload.get("ref") or payload.get("conversation_id") or payload.get("id") or "").strip()
        if not ref:
            return web.json_response({"error": "missing_ref"}, status=400)
        removed = coordinator.store.unwatch_task(ref)
        if removed is None:
            return web.json_response({"error": "task_not_found", "ref": ref}, status=404)
        return web.json_response({"ok": True, "removed": removed})

    async def create_project_handler(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(payload, dict) or not str(payload.get("name") or "").strip():
            return web.json_response({"error": "missing_name"}, status=400)
        name = str(payload["name"]).strip()
        parent_dir = str(payload.get("parent_dir") or "").strip()
        prompt = str(payload.get("prompt") or "").strip()
        title = str(payload.get("title") or "").strip()
        model = str(payload.get("model") or "").strip()
        complexity = str(payload.get("complexity") or "").strip()
        pin_model = str(payload.get("pin_model") or "").strip()
        watch = bool(payload.get("watch", True))
        auto_relay = bool(payload.get("auto_relay", True))
        auto_wake = bool(payload.get("auto_wake", False))
        qq_key = str(payload.get("qq_key") or "").strip()
        try:
            res = await asyncio.to_thread(
                create_agy_project,
                name,
                parent_dir=parent_dir,
                default_workspace=coordinator.default_workspace,
                prompt=prompt,
                title=title,
                model=model,
                complexity=complexity,
                pin_model=pin_model,
                watch=False,
                qq_key=qq_key,
                auto_relay=auto_relay,
                auto_wake=auto_wake,
            )
        except WorkspaceManagerError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        conv = res.get("conversation")
        if watch and isinstance(conv, dict) and conv.get("conversation_id"):
            task = coordinator.store.watch_task(
                conversation_id=str(conv["conversation_id"]),
                qq_key=qq_key,
                workspace_path=str(res.get("workspace_folder") or ""),
                workspace_name=str(res.get("workspace_name") or ""),
                title=str(conv.get("title") or str(conv["conversation_id"])[:8]),
                status="running",
                auto_relay=auto_relay,
                auto_wake=auto_wake,
            )
            conv["watched"] = True
            conv["task_id"] = task["id"]
        return web.json_response(res)

    async def send_file_handler(request: web.Request) -> web.Response:
        provided = request.headers.get("X-Bridge-Token", "")
        if not provided or not secrets.compare_digest(provided, token):
            return web.json_response(
                {"ok": False, "error_code": "unauthorized", "error": "unauthorized"},
                status=401,
            )
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return web.json_response(
                {"ok": False, "error_code": "invalid_json", "error": "invalid_json"},
                status=400,
            )
        if not isinstance(payload, dict):
            return web.json_response(
                {"ok": False, "error_code": "invalid_payload", "error": "invalid_payload"},
                status=400,
            )
        status_code, body = await coordinator.send_file_to_qq(
            str(payload.get("file_path") or ""),
            qq_key=str(payload.get("qq_key") or ""),
            file_type=str(payload.get("file_type") or "auto"),
            caption=str(payload.get("caption") or ""),
            file_name=str(payload.get("file_name") or ""),
        )
        return web.json_response(body, status=status_code)

    app.router.add_get("/", dashboard_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/api/status", status_handler)
    app.router.add_get("/api/workspaces", workspaces_handler)
    app.router.add_post("/api/projects", create_project_handler)
    app.router.add_post("/api/convs/send", send_conv_handler)
    app.router.add_post("/api/send-file", send_file_handler)
    app.router.add_get("/api/tasks", tasks_handler)
    app.router.add_post("/api/tasks/watch", watch_task_handler)
    app.router.add_post("/api/tasks/unwatch", unwatch_task_handler)
    app.router.add_get("/api/logs", logs_handler)
    app.router.add_post("/api/model", set_model_handler)
    app.router.add_post("/api/sessions/unlock", unlock_session_handler)
    app.router.add_post("/api/sessions/reset", reset_session_handler)
    app.router.add_post("/api/sessions/detach", detach_session_handler)
    app.router.add_post("/hook/stop", hook_stop_handler)
    return app


def _write_ipc_file(ipc_path: Path, host: str, port: int, token: str) -> None:
    ipc_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = ipc_path.with_name(f".{ipc_path.name}.{secrets.token_hex(8)}.tmp")
    tmp_path.write_text(
        json.dumps({"host": host, "port": port, "token": token}, ensure_ascii=False),
        encoding="utf-8",
    )
    _restrict_file_to_current_user(tmp_path)
    tmp_path.replace(ipc_path)
    _restrict_file_to_current_user(ipc_path)


async def start_ipc_server(
    coordinator: BridgeCoordinator,
    data_dir: Path,
    preferred_port: int = DEFAULT_IPC_PORT,
):
    """Start the loopback HTTP IPC server and persist connection info to ``ipc.json``."""
    token = secrets.token_hex(16)
    app = create_ipc_app(coordinator, token, data_dir=data_dir)
    runner = web.AppRunner(app)
    await runner.setup()

    host = "127.0.0.1"
    site: web.TCPSite
    try:
        site = web.TCPSite(runner, host, preferred_port)
        await site.start()
    except OSError:
        site = web.TCPSite(runner, host, 0)
        await site.start()

    sockets = site._server.sockets if site._server is not None else []  # noqa: SLF001
    actual_port = int(sockets[0].getsockname()[1]) if sockets else preferred_port

    ipc_path = data_dir / "ipc.json"
    _write_ipc_file(ipc_path, host, actual_port, token)
    logger.info("Local IPC server listening on http://%s:%d", host, actual_port)
    return runner, site, actual_port, token, ipc_path


def _build_bot_class():
    import botpy

    class QQBridgeBot(botpy.Client):
        """Tencent QQ Bot WebSocket client forwarding messages to BridgeCoordinator."""

        def __init__(self, coordinator: BridgeCoordinator, *args, **kwargs) -> None:
            intents = kwargs.pop("intents", None)
            if intents is None:
                intents = botpy.Intents(public_messages=True)
            super().__init__(intents=intents, *args, **kwargs)
            self.coordinator = coordinator
            self.coordinator.send_reply_fn = self.send_reply
            self.coordinator.send_file_fn = self.send_file

        async def on_ready(self) -> None:
            robot_name = getattr(getattr(self, "robot", None), "name", "unknown")
            self.coordinator.bot_ready = True
            self.coordinator.robot_name = str(robot_name)
            logger.info("QQ Bot ready: %s", robot_name)

        async def on_c2c_message_create(self, message) -> None:
            author_openid = str(message.author.user_openid)
            target_id = author_openid
            content = str(message.content or "")
            msg_id = str(message.id or "")
            await self.coordinator.handle_incoming_message(
                chat_type="c2c",
                target_id=target_id,
                author_openid=author_openid,
                content=content,
                msg_id=msg_id,
                attachments=getattr(message, "attachments", None),
            )

        async def on_group_at_message_create(self, message) -> None:
            author_openid = str(message.author.member_openid)
            target_id = str(message.group_openid)
            content = str(message.content or "")
            msg_id = str(message.id or "")
            await self.coordinator.handle_incoming_message(
                chat_type="group",
                target_id=target_id,
                author_openid=author_openid,
                content=content,
                msg_id=msg_id,
                attachments=getattr(message, "attachments", None),
            )

        async def send_reply(
            self,
            chat_type: str,
            target_id: str,
            content: str,
            msg_id: str,
            msg_seq: int,
        ) -> None:
            if chat_type == "c2c":
                await self.api.post_c2c_message(
                    openid=target_id,
                    msg_type=0,
                    content=content,
                    msg_id=msg_id,
                    msg_seq=msg_seq,
                )
            elif chat_type == "group":
                await self.api.post_group_message(
                    group_openid=target_id,
                    msg_type=0,
                    content=content,
                    msg_id=msg_id,
                    msg_seq=msg_seq,
                )
            else:
                raise ValueError(f"Unsupported chat_type: {chat_type}")

        async def send_file(
            self,
            chat_type: str,
            target_id: str,
            file_path: Path,
            file_type: int,
            file_name: str,
            msg_id: str = "",
            msg_seq: int = 1,
        ) -> dict[str, object]:
            from botpy.http import Route

            size_bytes = file_path.stat().st_size
            if chat_type == "c2c":
                upload_route = Route("POST", "/v2/users/{openid}/files", openid=target_id)
                prepare_route = Route("POST", "/v2/users/{openid}/upload_prepare", openid=target_id)
                part_finish_route = Route("POST", "/v2/users/{openid}/upload_part_finish", openid=target_id)
            elif chat_type == "group":
                upload_route = Route(
                    "POST",
                    "/v2/groups/{group_openid}/files",
                    group_openid=target_id,
                )
                prepare_route = Route(
                    "POST",
                    "/v2/groups/{group_openid}/upload_prepare",
                    group_openid=target_id,
                )
                part_finish_route = Route(
                    "POST",
                    "/v2/groups/{group_openid}/upload_part_finish",
                    group_openid=target_id,
                )
            else:
                raise OutboundFileError("not_allowed", f"Unsupported chat_type: {chat_type}")

            if size_bytes <= MAX_OUTBOUND_FILE_BYTES:
                raw_bytes = await asyncio.to_thread(file_path.read_bytes)
                file_data_b64 = base64.b64encode(raw_bytes).decode("ascii")
                upload_payload = {
                    "file_type": int(file_type),
                    "file_name": file_name,
                    "file_data": file_data_b64,
                    "srv_send_msg": False,
                }
                try:
                    upload_resp = await self.api._http.request(upload_route, json=upload_payload)  # noqa: SLF001
                except Exception as exc:  # noqa: BLE001
                    raise OutboundFileError("upload_failed", f"QQ v2 file upload failed: {exc}") from exc
                via = "qq_v2_base64"
            else:
                md5_hex, sha1_hex, md5_10m_hex = await asyncio.to_thread(_compute_file_hashes, file_path)
                prepare_payload = {
                    "file_type": int(file_type),
                    "file_size": str(size_bytes),
                    "file_name": file_name,
                    "md5": md5_hex,
                    "sha1": sha1_hex,
                    "md5_10m": md5_10m_hex,
                }
                try:
                    prep_resp = await self.api._http.request(prepare_route, json=prepare_payload)  # noqa: SLF001
                except Exception as exc:  # noqa: BLE001
                    raise OutboundFileError("upload_failed", f"QQ v2 upload_prepare failed: {exc}") from exc

                upload_id = str(prep_resp.get("upload_id") or "").strip() if isinstance(prep_resp, dict) else ""
                raw_block_size = prep_resp.get("block_size") if isinstance(prep_resp, dict) else None
                try:
                    block_size = int(raw_block_size) if raw_block_size else DEFAULT_CHUNK_SIZE_BYTES
                except (TypeError, ValueError):
                    block_size = DEFAULT_CHUNK_SIZE_BYTES
                if block_size <= 0:
                    block_size = DEFAULT_CHUNK_SIZE_BYTES
                parts = prep_resp.get("parts") if isinstance(prep_resp, dict) else None
                if not upload_id or not isinstance(parts, list) or not parts:
                    raise OutboundFileError(
                        "upload_failed",
                        f"QQ v2 upload_prepare response missing upload_id or parts: {prep_resp!r}",
                    )

                sorted_parts = sorted(
                    parts,
                    key=lambda p: int(p.get("index", 0)) if isinstance(p, dict) else 0,
                )
                put_timeout = aiohttp.ClientTimeout(total=120)
                async with aiohttp.ClientSession(timeout=put_timeout) as session:
                    for fallback_idx, part in enumerate(sorted_parts):
                        if not isinstance(part, dict):
                            raise OutboundFileError("upload_failed", f"Invalid upload part entry: {part!r}")
                        part_index = int(part.get("index", fallback_idx))
                        presigned_url = str(part.get("presigned_url") or "").strip()
                        if not presigned_url:
                            raise OutboundFileError(
                                "upload_failed",
                                f"Upload part {part_index} missing presigned_url",
                            )
                        try:
                            await _validate_download_url(presigned_url)
                        except ValueError as exc:
                            raise OutboundFileError(
                                "upload_failed",
                                f"Rejected unsafe presigned_url for part {part_index}: {exc}",
                            ) from exc

                        offset = fallback_idx * block_size
                        chunk_bytes = await asyncio.to_thread(_read_file_slice, file_path, offset, block_size)
                        if not chunk_bytes:
                            raise OutboundFileError(
                                "upload_failed",
                                f"Empty chunk read for part {part_index} at offset {offset}",
                            )
                        chunk_md5 = hashlib.md5(chunk_bytes).hexdigest()
                        try:
                            async with session.put(
                                presigned_url,
                                data=chunk_bytes,
                                allow_redirects=False,
                            ) as put_resp:
                                if put_resp.status < 200 or put_resp.status >= 300:
                                    raise OutboundFileError(
                                        "upload_failed",
                                        f"COS PUT failed for part {part_index}: HTTP {put_resp.status}",
                                    )
                        except OutboundFileError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            raise OutboundFileError(
                                "upload_failed",
                                f"COS PUT error for part {part_index}: {exc}",
                            ) from exc

                        finish_payload = {
                            "upload_id": upload_id,
                            "part_index": part_index,
                            "block_size": str(len(chunk_bytes)),
                            "md5": chunk_md5,
                        }
                        last_finish_exc: Exception | None = None
                        for attempt in range(3):
                            try:
                                await self.api._http.request(part_finish_route, json=finish_payload)  # noqa: SLF001
                                last_finish_exc = None
                                break
                            except Exception as exc:  # noqa: BLE001
                                last_finish_exc = exc
                                if attempt < 2 and _is_retryable_part_finish_error(exc):
                                    await asyncio.sleep(0.5 * (attempt + 1))
                                    continue
                                break
                        if last_finish_exc is not None:
                            raise OutboundFileError(
                                "upload_failed",
                                f"QQ v2 upload_part_finish failed for part {part_index}: {last_finish_exc}",
                            ) from last_finish_exc

                try:
                    upload_resp = await self.api._http.request(  # noqa: SLF001
                        upload_route,
                        json={"upload_id": upload_id, "srv_send_msg": False},
                    )
                except Exception as exc:  # noqa: BLE001
                    raise OutboundFileError("upload_failed", f"QQ v2 chunked merge failed: {exc}") from exc
                via = "qq_v2_chunked"

            file_info = ""
            if isinstance(upload_resp, dict):
                file_info = str(upload_resp.get("file_info") or "").strip()
            if not file_info:
                raise OutboundFileError(
                    "upload_failed",
                    f"QQ v2 file upload response missing file_info: {upload_resp!r}",
                )

            media = {"file_info": file_info}

            async def _dispatch_msg(use_msg_id: str) -> None:
                kwargs: dict[str, object] = {
                    "msg_type": 7,
                    "media": media,
                }
                if use_msg_id:
                    kwargs["msg_id"] = use_msg_id
                    kwargs["msg_seq"] = msg_seq
                if chat_type == "c2c":
                    await self.api.post_c2c_message(openid=target_id, **kwargs)
                else:
                    await self.api.post_group_message(group_openid=target_id, **kwargs)

            mode = "active"
            if msg_id:
                try:
                    await _dispatch_msg(msg_id)
                    mode = "passive"
                except Exception as exc:  # noqa: BLE001
                    if not _is_msg_id_invalid_error(exc):
                        raise OutboundFileError("send_failed", f"QQ v2 file send failed: {exc}") from exc
                    logger.warning(
                        "Passive msg_id send failed for %s:%s (%s); retrying active send",
                        chat_type,
                        target_id,
                        exc,
                    )
                    try:
                        await _dispatch_msg("")
                        mode = "active_fallback"
                    except Exception as retry_exc:  # noqa: BLE001
                        raise OutboundFileError(
                            "send_failed",
                            f"QQ v2 active fallback file send failed: {retry_exc}",
                        ) from retry_exc
            else:
                try:
                    await _dispatch_msg("")
                except Exception as exc:  # noqa: BLE001
                    raise OutboundFileError("send_failed", f"QQ v2 file send failed: {exc}") from exc

            return {
                "mode": mode,
                "via": via,
            }

    return QQBridgeBot


async def _run_gateway(
    app_id: str,
    app_secret: str,
    coordinator: BridgeCoordinator,
    data_dir: Path,
    preferred_port: int,
) -> None:
    runner, _site, _port, _token, ipc_path = await start_ipc_server(
        coordinator,
        data_dir,
        preferred_port=preferred_port,
    )
    coordinator.start_task_inspector()
    try:
        if not app_id or not app_secret:
            coordinator.credentials_configured = False
            logger.warning(
                "QQ_APP_ID or QQ_APP_SECRET is not configured. "
                "Web UI console remains available; configure credentials in plugin settings to connect."
            )
            await asyncio.Event().wait()
        else:
            coordinator.credentials_configured = True
            backoff = 3
            while True:
                try:
                    coordinator.last_error = ""
                    bot_cls = _build_bot_class()
                    bot = bot_cls(coordinator)
                    await bot.start(appid=app_id, secret=app_secret)
                    logger.warning("QQ Gateway exited cleanly; reconnecting in %ds...", backoff)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    coordinator.bot_ready = False
                    coordinator.last_error = f"{type(exc).__name__}: {exc}"
                    logger.exception("QQ Gateway error (retrying in %ds): %s", backoff, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
    finally:
        coordinator.shutdown()
        try:
            if ipc_path.exists():
                ipc_path.unlink()
        except OSError:
            pass
        await runner.cleanup()


def main() -> None:
    """Entrypoint for the QQ Bridge sidecar process."""
    data_dir = resolve_data_dir()
    setup_logging(data_dir)
    old_pid = enforce_single_instance(data_dir / "bridge.pid")
    if old_pid is not None:
        logger.info("Terminated previous bridge instance (pid=%d).", old_pid)

    app_id = os.environ.get("QQ_APP_ID", "").strip()
    app_secret = os.environ.get("QQ_APP_SECRET", "").strip()

    raw_allowed = os.environ.get("QQ_ALLOWED_OPENIDS", "") or os.environ.get(
        "ALLOWED_OPENIDS", ""
    )
    allowed_openids = parse_allowed_openids(raw_allowed)
    default_workspace = os.environ.get("QQ_DEFAULT_WORKSPACE", "").strip()
    allowed_roots = parse_allowed_roots(os.environ.get("QQ_ALLOWED_ROOTS"))
    agentapi_bin = os.environ.get("AGENTAPI_BIN", "agentapi").strip() or "agentapi"
    raw_proxy = os.environ.get("QQ_PROXY_URL", "").strip()
    try:
        active_proxy = configure_proxy(raw_proxy)
    except ValueError as exc:
        logger.warning("Invalid QQ_PROXY_URL (%s); falling back to direct connection.", exc)
        active_proxy = configure_proxy("")

    raw_port = (
        os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
        or os.environ.get("QQ_IPC_PORT", str(DEFAULT_IPC_PORT)).strip()
    )
    try:
        preferred_port = int(raw_port)
    except ValueError:
        preferred_port = DEFAULT_IPC_PORT

    progress_hint_seconds = parse_non_negative_float(
        os.environ.get("QQ_PROGRESS_HINT_SECONDS"),
        DEFAULT_PROGRESS_HINT_SECONDS,
    )
    task_timeout_seconds = parse_non_negative_float(
        os.environ.get("QQ_TASK_TIMEOUT_SECONDS"),
        DEFAULT_TASK_TIMEOUT_SECONDS,
    )

    prefs = load_prefs(data_dir)
    if "default_model" in prefs:
        default_model = normalize_model_name(str(prefs["default_model"] or ""))
    else:
        raw_default_model = os.environ.get("QQ_DEFAULT_MODEL")
        if raw_default_model is None or not raw_default_model.strip():
            default_model = DEFAULT_MODEL
        else:
            default_model = normalize_model_name(raw_default_model)

    raw_max_attachment_mb = (os.environ.get("QQ_MAX_ATTACHMENT_MB") or "").strip()
    try:
        max_attachment_mb = float(raw_max_attachment_mb) if raw_max_attachment_mb else DEFAULT_MAX_ATTACHMENT_MB
    except ValueError:
        max_attachment_mb = DEFAULT_MAX_ATTACHMENT_MB
    if max_attachment_mb <= 0:
        max_attachment_mb = DEFAULT_MAX_ATTACHMENT_MB
    max_attachment_bytes = int(max_attachment_mb * 1024 * 1024)

    raw_max_auto_wakes = (os.environ.get("QQ_MAX_AUTO_WAKES") or "").strip()
    try:
        max_auto_wakes = int(raw_max_auto_wakes) if raw_max_auto_wakes else DEFAULT_MAX_AUTO_WAKES
    except ValueError:
        max_auto_wakes = DEFAULT_MAX_AUTO_WAKES
    if max_auto_wakes < 0:
        max_auto_wakes = 0

    raw_max_outbound_mb = (os.environ.get("QQ_MAX_OUTBOUND_FILE_MB") or "").strip()
    try:
        max_outbound_mb = float(raw_max_outbound_mb) if raw_max_outbound_mb else DEFAULT_MAX_OUTBOUND_FILE_MB
    except ValueError:
        max_outbound_mb = DEFAULT_MAX_OUTBOUND_FILE_MB
    if max_outbound_mb <= 0:
        max_outbound_mb = DEFAULT_MAX_OUTBOUND_FILE_MB
    max_outbound_file_bytes = max(MAX_OUTBOUND_FILE_BYTES, int(max_outbound_mb * 1024 * 1024))

    task_inspect_interval_seconds = parse_non_negative_float(
        os.environ.get("QQ_TASK_INSPECT_INTERVAL_SECONDS"),
        DEFAULT_TASK_INSPECT_INTERVAL_SECONDS,
    )
    task_stale_seconds = parse_non_negative_float(
        os.environ.get("QQ_TASK_STALE_SECONDS"),
        DEFAULT_TASK_STALE_SECONDS,
    )

    store = BridgeStore()
    agy = AgyClient(agentapi_bin=agentapi_bin, default_model=default_model)
    coordinator = BridgeCoordinator(
        store=store,
        agy=agy,
        allowed_openids=allowed_openids,
        default_workspace=default_workspace,
        bridge_logger=logger,
        proxy_url=active_proxy,
        data_dir=data_dir,
        progress_hint_seconds=progress_hint_seconds,
        task_timeout_seconds=task_timeout_seconds,
        max_attachment_bytes=max_attachment_bytes,
        max_outbound_file_bytes=max_outbound_file_bytes,
        max_auto_wakes=max_auto_wakes,
        allowed_roots=allowed_roots,
        task_inspect_interval_seconds=task_inspect_interval_seconds,
        task_stale_seconds=task_stale_seconds,
    )

    effective_ws_model = coordinator.resolve_model_for_workspace(default_workspace)
    logger.info(
        "Starting QQ Bridge sidecar (app_id=%s, allowed_openids=%d, fallback_model=%s, workspace_model=%s, proxy=%s, data_dir=%s)",
        app_id,
        len(allowed_openids),
        agy.default_model or "default",
        effective_ws_model or "default",
        mask_proxy_url(active_proxy) or "direct",
        data_dir,
    )
    try:
        asyncio.run(
            _run_gateway(
                app_id=app_id,
                app_secret=app_secret,
                coordinator=coordinator,
                data_dir=data_dir,
                preferred_port=preferred_port,
            )
        )
    except KeyboardInterrupt:
        logger.info("QQ Bridge sidecar stopped by user.")
    except Exception:  # noqa: BLE001
        logger.exception("Fatal error in QQ Bridge sidecar.")
        raise


if __name__ == "__main__":
    main()
