from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


TERMINAL_STATUSES = frozenset({"succeeded", "failed", "blocked"})
UPDATE_FIELDS = frozenset({
    "status", "base_commit", "worktree_path", "evidence_dir", "archive_path",
    "archive_sha256", "error", "comment_count", "started_at", "finished_at", "reported_at",
    "codex_session_id", "worktree_key", "continued_from", "issue_author",
})


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskConflict(RuntimeError):
    pass


class Store:
    def __init__(self, state_dir: Path) -> None:
        state_dir.mkdir(parents=True, exist_ok=True)
        self.path = state_dir / "gateway.sqlite3"
        self.connection = sqlite3.connect(self.path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                task_id TEXT PRIMARY KEY,
                issue_number INTEGER NOT NULL UNIQUE,
                issue_author TEXT NOT NULL DEFAULT '',
                payload_sha256 TEXT NOT NULL,
                project TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                base_commit TEXT,
                worktree_path TEXT,
                evidence_dir TEXT,
                archive_path TEXT,
                archive_sha256 TEXT,
                codex_session_id TEXT,
                worktree_key TEXT,
                continued_from TEXT,
                error TEXT,
                comment_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                reported_at TEXT
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS slot_runs (
                slot_id TEXT PRIMARY KEY,
                ticket TEXT NOT NULL,
                session TEXT NOT NULL,
                claimed_at TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1,
                task_id TEXT,
                started_at TEXT,
                finished_at TEXT,
                evidence_dir TEXT,
                archive_path TEXT,
                archive_sha256 TEXT,
                error TEXT,
                verdict TEXT,
                result_json TEXT,
                target_state TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS api_operations (
                idempotency_key TEXT PRIMARY KEY,
                request_sha256 TEXT NOT NULL,
                status TEXT NOT NULL,
                response_json TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS rejections (
                issue_number INTEGER PRIMARY KEY,
                body_sha256 TEXT NOT NULL,
                reason TEXT NOT NULL,
                reported_at TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS comment_outbox (
                task_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                marker TEXT NOT NULL UNIQUE,
                body TEXT NOT NULL,
                posted_at TEXT,
                PRIMARY KEY (task_id, chunk_index)
            )
            """
        )
        existing_slot_columns = {
            row["name"] for row in self.connection.execute("PRAGMA table_info(slot_runs)")
        }
        if "target_state" not in existing_slot_columns:
            self.connection.execute("ALTER TABLE slot_runs ADD COLUMN target_state TEXT")
        existing_columns = {
            row["name"] for row in self.connection.execute("PRAGMA table_info(runs)")
        }
        migrations = {
            "codex_session_id": "TEXT",
            "worktree_key": "TEXT",
            "continued_from": "TEXT",
            "issue_author": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in migrations.items():
            if name not in existing_columns:
                self.connection.execute(f"ALTER TABLE runs ADD COLUMN {name} {definition}")
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def claim(self, issue_number: int, task_id: str, payload_sha256: str,
              project: str, mode: str, issue_author: str = "") -> bool:
        issue_author = issue_author.strip().lower()
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            existing = self.connection.execute(
                "SELECT * FROM runs WHERE task_id = ? OR issue_number = ?",
                (task_id, issue_number),
            ).fetchone()
            if existing is not None:
                if existing["task_id"] != task_id or existing["issue_number"] != issue_number:
                    raise TaskConflict(
                        f"issue {issue_number} and task {task_id} do not identify the same existing claim"
                    )
                existing_author = (existing["issue_author"] or "").lower()
                if existing_author and existing_author != issue_author:
                    raise TaskConflict(
                        f"issue {issue_number} and task {task_id} are already owned by another author"
                    )
                if not existing_author and issue_author:
                    # Backfill ownership for task rows created before this migration.
                    self.connection.execute(
                        "UPDATE runs SET issue_author = ? WHERE task_id = ?",
                        (issue_author, task_id),
                    )
                if existing["payload_sha256"] != payload_sha256:
                    raise TaskConflict(
                        f"issue {issue_number} or task {task_id} was already claimed with different content"
                    )
                return False
            self.connection.execute(
                """
                INSERT INTO runs (
                    task_id, issue_number, issue_author, payload_sha256, project, mode, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                """,
                (task_id, issue_number, issue_author, payload_sha256, project, mode, utc_now()),
            )
            return True


    def begin_api_operation(self, idempotency_key: str, request_sha256: str) -> tuple[str, dict[str, Any] | None]:
        """Persist a dispatch intent before calling sgo; an in-flight retry never repeats it."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            existing = self.connection.execute(
                "SELECT request_sha256, status, response_json FROM api_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["request_sha256"] != request_sha256:
                    raise TaskConflict("Idempotency-Key was already used for a different request")
                if existing["status"] == "completed" and existing["response_json"]:
                    return "completed", json.loads(existing["response_json"])
                return "in_progress", None
            self.connection.execute(
                """
                INSERT INTO api_operations (
                    idempotency_key, request_sha256, status, response_json, created_at
                ) VALUES (?, ?, 'in_progress', NULL, ?)
                """,
                (idempotency_key, request_sha256, utc_now()),
            )
            return "new", None

    def complete_api_operation(
        self, idempotency_key: str, response: dict[str, Any],
    ) -> None:
        encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":"), default=str)
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE api_operations
                   SET status = 'completed', response_json = ?
                 WHERE idempotency_key = ? AND status = 'in_progress'
                """,
                (encoded, idempotency_key),
            )
            if cursor.rowcount != 1:
                raise KeyError(idempotency_key)

    def claim_slot(self, slot_id: str, ticket: str, session: str, claimed_at: str,
                   payload_sha256: str) -> bool:
        """Atomically mirror one authoritative IS claim; this table is not a queue."""
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            existing = self.connection.execute(
                "SELECT * FROM slot_runs WHERE slot_id = ?", (slot_id,)
            ).fetchone()
            if existing is None:
                self.connection.execute(
                    """
                    INSERT INTO slot_runs (
                        slot_id, ticket, session, claimed_at, payload_sha256,
                        status, attempts, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'claimed', 1, ?)
                    """,
                    (slot_id, ticket, session, claimed_at, payload_sha256, utc_now()),
                )
                return True
            if (
                existing["claimed_at"] == claimed_at
                and existing["session"] == session
                and existing["payload_sha256"] == payload_sha256
            ):
                # A same-generation claim is never executed twice. Only a failed
                # transition to IS running may be retried without a new dispatch.
                if existing["status"] != "handoff_failed":
                    return False
                self.connection.execute(
                    "UPDATE slot_runs SET status = 'claimed', error = NULL WHERE slot_id = ?",
                    (slot_id,),
                )
                return True
            self.connection.execute(
                """
                UPDATE slot_runs
                   SET ticket = ?, session = ?, claimed_at = ?, payload_sha256 = ?,
                       status = 'claimed', attempts = attempts + 1, task_id = NULL,
                       started_at = NULL, finished_at = NULL, evidence_dir = NULL,
                       archive_path = NULL, archive_sha256 = NULL, error = NULL,
                       verdict = NULL, result_json = NULL, target_state = NULL
                 WHERE slot_id = ?
                """,
                (ticket, session, claimed_at, payload_sha256, slot_id),
            )
            return True

    def get_slot_run_by_ticket(self, ticket: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT * FROM slot_runs
             WHERE ticket = ?
             ORDER BY created_at DESC, rowid DESC
             LIMIT 1
            """,
            (ticket,),
        ).fetchone()
        return None if row is None else dict(row)

    def update_slot_run(self, slot_id: str, **fields: Any) -> None:
        allowed = {
            "status", "task_id", "started_at", "finished_at", "evidence_dir",
            "archive_path", "archive_sha256", "error", "verdict", "result_json", "target_state",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown slot run fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{key} = ?" for key in sorted(fields))
        values = [fields[key] for key in sorted(fields)]
        with self.connection:
            cursor = self.connection.execute(
                f"UPDATE slot_runs SET {assignments} WHERE slot_id = ?",
                (*values, slot_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(slot_id)

    def get_slot_run(self, slot_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM slot_runs WHERE slot_id = ?", (slot_id,)
        ).fetchone()
        return None if row is None else dict(row)

    def list_slot_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM slot_runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def claim_rejection(self, issue_number: int, body_sha256: str, reason: str) -> bool:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            existing = self.connection.execute(
                "SELECT body_sha256 FROM rejections WHERE issue_number = ?", (issue_number,)
            ).fetchone()
            if existing is not None:
                if existing["body_sha256"] == body_sha256:
                    return False
                self.connection.execute(
                    "UPDATE rejections SET body_sha256 = ?, reason = ?, reported_at = '' WHERE issue_number = ?",
                    (body_sha256, reason, issue_number),
                )
                return True
            self.connection.execute(
                "INSERT INTO rejections (issue_number, body_sha256, reason, reported_at) VALUES (?, ?, ?, '')",
                (issue_number, body_sha256, reason),
            )
            return True

    def get_rejection(self, issue_number: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM rejections WHERE issue_number = ?", (issue_number,)
        ).fetchone()
        return None if row is None else dict(row)

    def mark_rejection_reported(self, issue_number: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE rejections SET reported_at = ? WHERE issue_number = ?",
                (utc_now(), issue_number),
            )

    def queue_comments(self, task_id: str, comments: list[tuple[int, str, str]]) -> None:
        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            for index, marker, body in comments:
                existing = self.connection.execute(
                    "SELECT marker, body FROM comment_outbox WHERE task_id = ? AND chunk_index = ?",
                    (task_id, index),
                ).fetchone()
                if existing is not None:
                    if existing["marker"] != marker or existing["body"] != body:
                        raise TaskConflict(f"comment outbox changed for {task_id} chunk {index}")
                    continue
                self.connection.execute(
                    "INSERT INTO comment_outbox (task_id, chunk_index, marker, body) VALUES (?, ?, ?, ?)",
                    (task_id, index, marker, body),
                )

    def pending_comments(self, task_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM comment_outbox WHERE task_id = ? AND posted_at IS NULL ORDER BY chunk_index",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def posted_comment_count(self, task_id: str) -> int:
        row = self.connection.execute(
            "SELECT count(*) AS count FROM comment_outbox WHERE task_id = ? AND posted_at IS NOT NULL",
            (task_id,),
        ).fetchone()
        return int(row["count"])

    def mark_comment_posted(self, task_id: str, chunk_index: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE comment_outbox SET posted_at = ? WHERE task_id = ? AND chunk_index = ?",
                (utc_now(), task_id, chunk_index),
            )

    def set_running(self, task_id: str) -> None:
        self.update(task_id, status="running", started_at=utc_now())

    def finish(self, task_id: str, status: str, **fields: Any) -> None:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"invalid terminal status: {status}")
        unknown = set(fields) - UPDATE_FIELDS
        if unknown:
            raise ValueError(f"unknown update fields: {sorted(unknown)}")
        self.update(task_id, status=status, finished_at=utc_now(), **fields)

    def mark_reported(self, task_id: str, comment_count: int) -> None:
        self.update(task_id, reported_at=utc_now(), comment_count=comment_count)

    def update(self, task_id: str, **fields: Any) -> None:
        unknown = set(fields) - UPDATE_FIELDS
        if unknown:
            raise ValueError(f"unknown update fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{key} = ?" for key in sorted(fields))
        values = [fields[key] for key in sorted(fields)]
        with self.connection:
            cursor = self.connection.execute(
                f"UPDATE runs SET {assignments} WHERE task_id = ?", (*values, task_id)
            )
            if cursor.rowcount != 1:
                raise KeyError(task_id)

    def get(self, task_id: str) -> dict[str, Any] | None:
        row = self.connection.execute("SELECT * FROM runs WHERE task_id = ?", (task_id,)).fetchone()
        return None if row is None else dict(row)

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]
