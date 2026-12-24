"""SQLite state store for QQ-to-Antigravity bridge sessions."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    qq_key TEXT PRIMARY KEY,
    chat_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    conversation_id TEXT,
    workspace_path TEXT NOT NULL DEFAULT '',
    last_msg_id TEXT,
    msg_seq INTEGER NOT NULL DEFAULT 1,
    busy INTEGER NOT NULL DEFAULT 0,
    pending_context TEXT NOT NULL DEFAULT '',
    handoff_notes TEXT NOT NULL DEFAULT '',
    attached_conversation_id TEXT,
    attached_workspace_path TEXT NOT NULL DEFAULT '',
    attached_title TEXT NOT NULL DEFAULT '',
    auto_wake_streak INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_conversation_id
    ON sessions(conversation_id)
    WHERE conversation_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS watched_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL UNIQUE,
    qq_key TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    workspace_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    auto_relay INTEGER NOT NULL DEFAULT 1,
    auto_wake INTEGER NOT NULL DEFAULT 0,
    last_summary TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);

CREATE INDEX IF NOT EXISTS idx_watched_tasks_status_updated
    ON watched_tasks(status, updated_at DESC);
"""


def resolve_data_dir() -> Path:
    """Resolve and ensure the bridge data directory exists."""
    env_dir = os.environ.get("PLUGIN_DATA", "").strip()
    data_dir = (
        Path(env_dir)
        if env_dir
        else Path.home() / ".gemini" / "antigravity" / "qqbot-bridge-data"
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


class BridgeStore:
    """WAL-mode SQLite store mapping QQ chats to Antigravity conversations."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else resolve_data_dir() / "bridge.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA_SQL)
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
            }
            migrations = (
                ("pending_context", "TEXT NOT NULL DEFAULT ''"),
                ("handoff_notes", "TEXT NOT NULL DEFAULT ''"),
                ("attached_conversation_id", "TEXT"),
                ("attached_workspace_path", "TEXT NOT NULL DEFAULT ''"),
                ("attached_title", "TEXT NOT NULL DEFAULT ''"),
                ("auto_wake_streak", "INTEGER NOT NULL DEFAULT 0"),
            )
            for col_name, col_def in migrations:
                if col_name not in columns:
                    conn.execute(
                        f"ALTER TABLE sessions ADD COLUMN {col_name} {col_def}"
                    )
            task_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(watched_tasks)").fetchall()
            }
            if "auto_wake" not in task_columns:
                conn.execute(
                    "ALTER TABLE watched_tasks ADD COLUMN auto_wake INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_sessions_attached_conv_id
                    ON sessions(attached_conversation_id)
                    WHERE attached_conversation_id IS NOT NULL
                """
            )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def get_session(self, qq_key: str) -> dict[str, Any] | None:
        """Fetch a session record by QQ chat key."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE qq_key = ?",
                (qq_key,),
            ).fetchone()
            return self._row_to_dict(row)

    def get_session_by_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        """Fetch a session record by Antigravity conversation ID."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return self._row_to_dict(row)

    def get_session_by_attached_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        """Fetch a session record currently attached to ``conversation_id``."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE attached_conversation_id = ? ORDER BY updated_at DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            return self._row_to_dict(row)

    def get_most_recent_session(self) -> dict[str, Any] | None:
        """Return the most recently updated QQ session, if any."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            return self._row_to_dict(row)

    def upsert_session(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        conversation_id: str | None,
        workspace_path: str = "",
        last_msg_id: str | None = None,
        busy: int = 0,
    ) -> dict[str, Any]:
        """Insert or update a session record and return the persisted row."""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        qq_key, chat_type, target_id, conversation_id,
                        workspace_path, last_msg_id, msg_seq, busy, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(qq_key) DO UPDATE SET
                        chat_type = excluded.chat_type,
                        target_id = excluded.target_id,
                        conversation_id = excluded.conversation_id,
                        workspace_path = excluded.workspace_path,
                        last_msg_id = COALESCE(excluded.last_msg_id, sessions.last_msg_id),
                        msg_seq = CASE
                            WHEN excluded.last_msg_id IS NOT NULL
                                 AND excluded.last_msg_id IS NOT sessions.last_msg_id
                            THEN 1
                            ELSE sessions.msg_seq
                        END,
                        busy = excluded.busy,
                        updated_at = excluded.updated_at
                    """,
                    (
                        qq_key,
                        chat_type,
                        target_id,
                        conversation_id,
                        workspace_path,
                        last_msg_id,
                        int(bool(busy)),
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return dict(row)

    def set_busy(self, qq_key: str, busy: bool) -> None:
        """Update the busy flag for a session."""
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE sessions SET busy = ?, updated_at = ? WHERE qq_key = ?",
                (int(bool(busy)), time.time(), qq_key),
            )

    def set_pending_context(self, qq_key: str, context: str) -> None:
        """Persist or clear the pending compact summary context for a session."""
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE sessions SET pending_context = ?, updated_at = ? WHERE qq_key = ?",
                (context, time.time(), qq_key),
            )

    def complete_compact(self, qq_key: str, summary: str) -> None:
        """Detach conversation_id and store the compact summary in a single transaction."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE sessions
                    SET conversation_id = NULL, pending_context = ?, updated_at = ?
                    WHERE qq_key = ?
                    """,
                    (summary, time.time(), qq_key),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def update_last_msg(self, qq_key: str, msg_id: str) -> None:
        """Update last_msg_id, resetting msg_seq to 0 when the message ID changes."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE sessions
                    SET msg_seq = CASE
                            WHEN last_msg_id IS NOT ? THEN 0
                            ELSE msg_seq
                        END,
                        last_msg_id = ?,
                        updated_at = ?
                    WHERE qq_key = ?
                    """,
                    (msg_id, msg_id, time.time(), qq_key),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def next_msg_seq(self, qq_key: str, msg_id: str | None = None) -> int:
        """Atomically increment msg_seq, resetting to 1 when msg_id changes."""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT last_msg_id, msg_seq FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Unknown session: {qq_key}")

                stored_msg_id = row["last_msg_id"]
                stored_seq = int(row["msg_seq"])

                if msg_id is not None and msg_id != stored_msg_id:
                    new_seq = 1
                    new_msg_id = msg_id
                else:
                    new_seq = max(stored_seq, 0) + 1
                    new_msg_id = stored_msg_id if msg_id is None else msg_id

                conn.execute(
                    """
                    UPDATE sessions
                    SET last_msg_id = ?, msg_seq = ?, updated_at = ?
                    WHERE qq_key = ?
                    """,
                    (new_msg_id, new_seq, now, qq_key),
                )
                conn.execute("COMMIT")
                return new_seq
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def clear_conversation(self, qq_key: str) -> None:
        """Detach the conversation binding, clear pending/attached/handoff state, and reset busy."""
        with closing(self._connect()) as conn:
            conn.execute(
                """
                UPDATE sessions
                SET conversation_id = NULL,
                    pending_context = '',
                    handoff_notes = '',
                    attached_conversation_id = NULL,
                    attached_workspace_path = '',
                    attached_title = '',
                    auto_wake_streak = 0,
                    busy = 0,
                    updated_at = ?
                WHERE qq_key = ?
                """,
                (time.time(), qq_key),
            )

    def increment_auto_wake_streak(self, qq_key: str) -> int:
        """Atomically increment and return the consecutive auto-wake counter for a session."""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE sessions
                    SET auto_wake_streak = COALESCE(auto_wake_streak, 0) + 1,
                        updated_at = ?
                    WHERE qq_key = ?
                    """,
                    (now, qq_key),
                )
                row = conn.execute(
                    "SELECT auto_wake_streak FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                conn.execute("COMMIT")
                return int(row["auto_wake_streak"]) if row is not None else 0
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def reset_auto_wake_streak(self, qq_key: str) -> None:
        """Reset the consecutive auto-wake counter back to zero."""
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE sessions SET auto_wake_streak = 0, updated_at = ? WHERE qq_key = ?",
                (time.time(), qq_key),
            )

    def attach_conversation(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        conversation_id: str,
        workspace_path: str = "",
        title: str = "",
        last_msg_id: str | None = None,
    ) -> dict[str, Any]:
        """Temporarily attach a QQ session to an external task conversation."""
        now = time.time()
        initial_seq = 0 if last_msg_id is not None else 1
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        qq_key, chat_type, target_id, conversation_id,
                        workspace_path, last_msg_id, msg_seq, busy,
                        attached_conversation_id, attached_workspace_path, attached_title,
                        updated_at
                    )
                    VALUES (?, ?, ?, NULL, '', ?, ?, 0, ?, ?, ?, ?)
                    ON CONFLICT(qq_key) DO UPDATE SET
                        chat_type = excluded.chat_type,
                        target_id = excluded.target_id,
                        attached_conversation_id = excluded.attached_conversation_id,
                        attached_workspace_path = excluded.attached_workspace_path,
                        attached_title = excluded.attached_title,
                        busy = 0,
                        last_msg_id = COALESCE(excluded.last_msg_id, sessions.last_msg_id),
                        msg_seq = CASE
                            WHEN excluded.last_msg_id IS NOT NULL
                                 AND excluded.last_msg_id IS NOT sessions.last_msg_id
                            THEN 0
                            ELSE sessions.msg_seq
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        qq_key,
                        chat_type,
                        target_id,
                        last_msg_id,
                        initial_seq,
                        conversation_id,
                        workspace_path,
                        title,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return dict(row)

    def detach_conversation(self, qq_key: str) -> dict[str, Any] | None:
        """Clear attached task conversation binding while preserving the primary session."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE sessions
                    SET attached_conversation_id = NULL,
                        attached_workspace_path = '',
                        attached_title = '',
                        busy = 0,
                        updated_at = ?
                    WHERE qq_key = ?
                    """,
                    (time.time(), qq_key),
                )
                row = conn.execute(
                    "SELECT * FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return self._row_to_dict(row)

    @staticmethod
    def _decode_handoff_notes(raw: str | None) -> list[dict[str, Any]]:
        if not raw or not str(raw).strip():
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def get_handoff_notes(self, qq_key: str) -> list[dict[str, Any]]:
        """Return unconsumed cross-workspace task handoff notes for ``qq_key``."""
        session = self.get_session(qq_key)
        if session is None:
            return []
        return self._decode_handoff_notes(session.get("handoff_notes"))

    def append_handoff_note(
        self,
        qq_key: str,
        note: dict[str, Any],
        *,
        max_notes: int = 10,
    ) -> list[dict[str, Any]]:
        """Append a completed-task handoff note to a session's buffer."""
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT handoff_notes FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return []
                notes = self._decode_handoff_notes(row["handoff_notes"])
                notes.append(dict(note))
                if max_notes > 0 and len(notes) > max_notes:
                    notes = notes[-max_notes:]
                encoded = json.dumps(notes, ensure_ascii=False)
                conn.execute(
                    "UPDATE sessions SET handoff_notes = ?, updated_at = ? WHERE qq_key = ?",
                    (encoded, now, qq_key),
                )
                conn.execute("COMMIT")
                return notes
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def clear_handoff_notes(self, qq_key: str) -> None:
        """Clear buffered task handoff notes after injecting them into the primary session."""
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE sessions SET handoff_notes = '', updated_at = ? WHERE qq_key = ?",
                (time.time(), qq_key),
            )

    def update_workspace(
        self,
        qq_key: str,
        chat_type: str,
        target_id: str,
        workspace_path: str,
        last_msg_id: str | None = None,
        reset_conversation: bool = True,
    ) -> dict[str, Any]:
        """Update workspace_path for a session (creating it if absent) and return the row."""
        now = time.time()
        initial_seq = 0 if last_msg_id is not None else 1
        reset_flag = 1 if reset_conversation else 0
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO sessions (
                        qq_key, chat_type, target_id, conversation_id,
                        workspace_path, last_msg_id, msg_seq, busy, updated_at
                    )
                    VALUES (?, ?, ?, NULL, ?, ?, ?, 0, ?)
                    ON CONFLICT(qq_key) DO UPDATE SET
                        chat_type = excluded.chat_type,
                        target_id = excluded.target_id,
                        workspace_path = excluded.workspace_path,
                        conversation_id = CASE
                            WHEN ? THEN NULL
                            ELSE sessions.conversation_id
                        END,
                        busy = CASE
                            WHEN ? THEN 0
                            ELSE sessions.busy
                        END,
                        pending_context = CASE
                            WHEN ? THEN ''
                            ELSE sessions.pending_context
                        END,
                        attached_conversation_id = CASE
                            WHEN ? THEN NULL
                            ELSE sessions.attached_conversation_id
                        END,
                        attached_workspace_path = CASE
                            WHEN ? THEN ''
                            ELSE sessions.attached_workspace_path
                        END,
                        attached_title = CASE
                            WHEN ? THEN ''
                            ELSE sessions.attached_title
                        END,
                        last_msg_id = COALESCE(excluded.last_msg_id, sessions.last_msg_id),
                        msg_seq = CASE
                            WHEN excluded.last_msg_id IS NOT NULL
                                 AND excluded.last_msg_id IS NOT sessions.last_msg_id
                            THEN 0
                            ELSE sessions.msg_seq
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        qq_key,
                        chat_type,
                        target_id,
                        workspace_path,
                        last_msg_id,
                        initial_seq,
                        now,
                        reset_flag,
                        reset_flag,
                        reset_flag,
                        reset_flag,
                        reset_flag,
                        reset_flag,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM sessions WHERE qq_key = ?",
                    (qq_key,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return dict(row)

    def watch_task(
        self,
        conversation_id: str,
        *,
        qq_key: str = "",
        workspace_path: str = "",
        workspace_name: str = "",
        title: str = "",
        status: str = "running",
        auto_relay: bool = True,
        auto_wake: bool | None = None,
    ) -> dict[str, Any]:
        """Register or reactivate a cross-workspace task conversation for stop-hook tracking."""
        cid = (conversation_id or "").strip()
        if not cid:
            raise ValueError("conversation_id is required")
        now = time.time()
        clean_status = (status or "running").strip().lower() or "running"
        completed_at = None if clean_status == "running" else now
        insert_wake = int(bool(auto_wake)) if auto_wake is not None else 0
        update_wake = None if auto_wake is None else int(bool(auto_wake))
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO watched_tasks (
                        conversation_id, qq_key, workspace_path, workspace_name,
                        title, status, auto_relay, auto_wake, last_summary,
                        created_at, updated_at, completed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        qq_key = CASE
                            WHEN excluded.qq_key != '' THEN excluded.qq_key
                            ELSE watched_tasks.qq_key
                        END,
                        workspace_path = CASE
                            WHEN excluded.workspace_path != '' THEN excluded.workspace_path
                            ELSE watched_tasks.workspace_path
                        END,
                        workspace_name = CASE
                            WHEN excluded.workspace_name != '' THEN excluded.workspace_name
                            ELSE watched_tasks.workspace_name
                        END,
                        title = CASE
                            WHEN excluded.title != '' THEN excluded.title
                            ELSE watched_tasks.title
                        END,
                        status = excluded.status,
                        auto_relay = excluded.auto_relay,
                        auto_wake = CASE
                            WHEN ? IS NOT NULL THEN ?
                            ELSE watched_tasks.auto_wake
                        END,
                        updated_at = excluded.updated_at,
                        completed_at = CASE
                            WHEN excluded.status = 'running' THEN NULL
                            ELSE COALESCE(excluded.completed_at, watched_tasks.completed_at)
                        END
                    """,
                    (
                        cid,
                        (qq_key or "").strip(),
                        (workspace_path or "").strip(),
                        (workspace_name or "").strip(),
                        (title or "").strip(),
                        clean_status,
                        int(bool(auto_relay)),
                        insert_wake,
                        now,
                        now,
                        completed_at,
                        update_wake,
                        update_wake,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM watched_tasks WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return dict(row)

    def get_watched_task(self, conversation_id: str) -> dict[str, Any] | None:
        """Fetch a watched task by exact conversation ID."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM watched_tasks WHERE conversation_id = ?",
                ((conversation_id or "").strip(),),
            ).fetchone()
            return self._row_to_dict(row)

    def get_watched_task_by_ref(self, ref: str) -> dict[str, Any] | None:
        """Resolve a watched task by numeric ID (e.g. ``1`` or ``#1``), full ID, or prefix."""
        token = (ref or "").strip()
        if not token:
            return None
        clean_num = token[1:] if token.startswith("#") else token
        with closing(self._connect()) as conn:
            if clean_num.isdigit():
                row = conn.execute(
                    "SELECT * FROM watched_tasks WHERE id = ?",
                    (int(clean_num),),
                ).fetchone()
                if row is not None:
                    return dict(row)
            row = conn.execute(
                "SELECT * FROM watched_tasks WHERE conversation_id = ?",
                (token,),
            ).fetchone()
            if row is not None:
                return dict(row)
            if len(token) >= 4:
                escaped = (
                    token.lower()
                    .replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                row = conn.execute(
                    """
                    SELECT * FROM watched_tasks
                    WHERE lower(conversation_id) LIKE ? ESCAPE '\\'
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (f"{escaped}%",),
                ).fetchone()
                if row is not None:
                    return dict(row)
        return None

    def list_watched_tasks(
        self,
        *,
        status: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """List watched tasks with running tasks prioritized first."""
        with closing(self._connect()) as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM watched_tasks
                    WHERE status = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (status.strip().lower(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM watched_tasks
                    ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def complete_watched_task(
        self,
        conversation_id: str,
        *,
        status: str = "completed",
        summary: str = "",
    ) -> dict[str, Any] | None:
        """Mark a watched task as completed/failed and persist its latest summary."""
        cid = (conversation_id or "").strip()
        now = time.time()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE watched_tasks
                    SET status = ?, last_summary = ?, updated_at = ?, completed_at = ?
                    WHERE conversation_id = ?
                    """,
                    (
                        (status or "completed").strip().lower(),
                        summary,
                        now,
                        now,
                        cid,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM watched_tasks WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return self._row_to_dict(row)

    def unwatch_task(self, ref: str) -> dict[str, Any] | None:
        """Remove a watched task by ID, conversation ID, or prefix."""
        task = self.get_watched_task_by_ref(ref)
        if task is None:
            return None
        with closing(self._connect()) as conn:
            conn.execute(
                "DELETE FROM watched_tasks WHERE id = ?",
                (task["id"],),
            )
        return task

    def is_conversation_tracked(self, conversation_id: str) -> bool:
        """Return True if a session (primary/attached) or running watched task tracks ``conversation_id``."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM sessions
                WHERE conversation_id = ? OR attached_conversation_id = ?
                LIMIT 1
                """,
                (conversation_id, conversation_id),
            ).fetchone()
            if row is not None:
                return True
            row = conn.execute(
                """
                SELECT 1 FROM watched_tasks
                WHERE conversation_id = ? AND status = 'running'
                LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
            return row is not None

    def list_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return most recently updated sessions."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
