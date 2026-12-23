"""Antigravity Stop hook forwarding tracked conversation replies to the bridge."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

_ASSISTANT_ROLES = frozenset({"assistant", "model"})
_NON_ASSISTANT_ROLES = frozenset({"user", "system", "tool", "function"})
_ASSISTANT_TYPES = frozenset({"assistant", "model", "model_response", "assistant_message"})
_SKIP_PART_TYPES = frozenset({"tool_use", "tool_call", "function_call", "thinking", "thought"})


def resolve_data_dir() -> Path:
    """Resolve the bridge data directory without creating unnecessary state."""
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "antigravity" / "qqbot-bridge-data"


def _is_conversation_tracked(db_path: Path, conversation_id: str) -> bool:
    if not db_path.is_file():
        return False
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            row = conn.execute(
                "SELECT 1 FROM sessions WHERE conversation_id = ? LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if row is not None:
                return True
            try:
                row = conn.execute(
                    "SELECT 1 FROM sessions WHERE attached_conversation_id = ? LIMIT 1",
                    (conversation_id,),
                ).fetchone()
                if row is not None:
                    return True
            except sqlite3.OperationalError:
                pass
            try:
                row = conn.execute(
                    "SELECT 1 FROM watched_tasks WHERE conversation_id = ? AND status = 'running' LIMIT 1",
                    (conversation_id,),
                ).fetchone()
                if row is not None:
                    return True
            except sqlite3.OperationalError:
                pass
            return False
    except sqlite3.Error:
        return False


def _extract_text_from_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        chunks: list[str] = []
        for part in value:
            if isinstance(part, str):
                text = part.strip()
                if text:
                    chunks.append(text)
            elif isinstance(part, dict):
                part_type = str(part.get("type", "")).lower()
                if part_type in _SKIP_PART_TYPES:
                    continue
                if "tool_call" in part or "function_call" in part:
                    continue
                text_val = part.get("text")
                if isinstance(text_val, str) and text_val.strip():
                    chunks.append(text_val.strip())
        return "\n".join(chunks).strip()
    if isinstance(value, dict):
        if "text" in value:
            return _extract_text_from_value(value.get("text"))
        if "content" in value:
            return _extract_text_from_value(value.get("content"))
    return ""


def _extract_entry_text(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""

    role = str(entry.get("role", "")).lower()
    source = str(entry.get("source", "")).lower()
    entry_type = str(entry.get("type", "")).lower()
    message = entry.get("message")
    msg_role = str(message.get("role", "")).lower() if isinstance(message, dict) else ""

    if (
        role in _NON_ASSISTANT_ROLES
        or msg_role in _NON_ASSISTANT_ROLES
        or source in ("user", "user_explicit", "system", "system_sdk", "tool")
    ):
        return ""

    is_assistant = (
        role in _ASSISTANT_ROLES
        or msg_role in _ASSISTANT_ROLES
        or source == "model"
        or entry_type in _ASSISTANT_TYPES
        or entry_type == "planner_response"
    )

    if is_assistant:
        if "content" in entry:
            text = _extract_text_from_value(entry.get("content"))
            if text:
                return text
        if isinstance(message, dict):
            for key in ("content", "text", "parts"):
                if key in message:
                    text = _extract_text_from_value(message.get(key))
                    if text:
                        return text
        for key in ("text", "response", "output", "parts"):
            if key in entry:
                text = _extract_text_from_value(entry.get(key))
                if text:
                    return text
        return ""

    for key in ("response", "output"):
        if key in entry:
            text = _extract_text_from_value(entry.get(key))
            if text:
                return text
    if not role and not msg_role and entry_type in ("", "message"):
        if "text" in entry and isinstance(entry.get("text"), str):
            return entry["text"].strip()
    return ""


def _read_jsonl_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def extract_latest_assistant_reply(transcript_path: str) -> str:
    """Return the latest non-empty human-readable assistant text from a transcript."""
    if not transcript_path:
        return ""
    path = Path(transcript_path)
    lines = _read_jsonl_lines(path)
    if not lines:
        return ""

    full_lines: list[str] | None = None
    full_path = path.with_name("transcript_full.jsonl")

    for idx in range(len(lines) - 1, -1, -1):
        raw_line = lines[idx].strip()
        if not raw_line:
            continue
        try:
            entry = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        if entry.get("truncated_fields"):
            if full_lines is None:
                full_lines = _read_jsonl_lines(full_path) if full_path.is_file() else []
            if idx < len(full_lines):
                try:
                    full_entry = json.loads(full_lines[idx])
                    if isinstance(full_entry, dict):
                        entry = full_entry
                except json.JSONDecodeError:
                    pass

        text = _extract_entry_text(entry)
        if text:
            return text

    return ""


def _post_stop_event(ipc_path: Path, payload: dict[str, Any]) -> None:
    if not ipc_path.is_file():
        return
    ipc = json.loads(ipc_path.read_text(encoding="utf-8"))
    host = ipc["host"]
    port = ipc["port"]
    token = ipc["token"]

    url = f"http://{host}:{port}/hook/stop"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Bridge-Token": str(token),
        },
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=3.0):
        pass


def main() -> int:
    """Hook entry point; always fails open with `{}` on stdout."""
    try:
        raw_input = sys.stdin.read()
        if raw_input.strip():
            event = json.loads(raw_input)
            if isinstance(event, dict) and event.get("fullyIdle") is not False:
                conv_id = event.get("conversationId")
                if isinstance(conv_id, str) and conv_id.strip():
                    conv_id = conv_id.strip()
                    data_dir = resolve_data_dir()
                    if _is_conversation_tracked(data_dir / "bridge.db", conv_id):
                        reply_text = extract_latest_assistant_reply(
                            str(event.get("transcriptPath") or "")
                        )
                        _post_stop_event(
                            data_dir / "ipc.json",
                            {
                                "conversation_id": conv_id,
                                "reply_text": reply_text,
                                "termination_reason": event.get("terminationReason"),
                                "error": event.get("error"),
                            },
                        )
    except Exception:
        pass

    sys.stdout.write("{}\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
