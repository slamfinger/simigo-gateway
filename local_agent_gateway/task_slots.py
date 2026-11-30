from __future__ import annotations

import os
import re
import sqlite3
import stat
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .github import redact
from .is_schema import inspect_task_slot_schema
from .model import TaskSlotConfig


ACTIVE_STATES = ("queued", "claimed", "running", "blocked", "delivered")
EXECUTABLE_STATES = ("claimed",)
ALLOWED_STATES = frozenset({"queued", "claimed", "running", "blocked", "delivered"})
VERDICT_PREFIXES = frozenset({"DELIVERED", "ABORTED", "HANDBACK", "REJECTED", "SUPERSEDED"})
SAFE_TICKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
SAFE_BASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}\Z")


class TaskSlotError(RuntimeError):
    pass


@dataclass(frozen=True)
class TaskSlot:
    slot_id: str
    ticket: str
    session: str
    state: str
    base: str
    pr: str
    branch: str
    commit_sha: str
    note: str
    claimed_at: str
    lease_until: str
    released_at: str
    verdict: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def lease_expired(value: str) -> bool:
    """Fail closed for missing or unparseable leases; expiry never releases a slot."""
    if not value:
        return True
    try:
        if re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()):
            expiry = datetime.fromtimestamp(float(value), tz=timezone.utc)
            return expiry <= datetime.now(timezone.utc)
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed <= datetime.now()
        return parsed <= datetime.now(parsed.tzinfo)
    except (ValueError, OverflowError, OSError):
        return True


class TaskSlotClient:
    """Read slot_board directly in SQLite read-only mode; delegate every write to sgo."""

    REQUIRED_BOARD_COLUMNS = frozenset({
        "slot_id", "ticket", "session", "state", "base", "pr", "branch",
        "commit_sha", "note", "claimed_at", "lease_until", "released_at", "verdict",
    })

    def __init__(self, config: TaskSlotConfig) -> None:
        if config.database_path.name != "simigo.sqlite3":
            raise TaskSlotError("task_slots.database_path must point to a file named simigo.sqlite3")
        self.config = config

    def _check_database_path(self) -> Path:
        path = self.config.database_path.expanduser()
        try:
            info = path.lstat()
        except FileNotFoundError as error:
            raise TaskSlotError(f"SimiGo database does not exist: {path}") from error
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise TaskSlotError("SimiGo database must be a regular, non-symlink file")
        return path.resolve(strict=True)

    def _connect_readonly(self) -> sqlite3.Connection:
        path = self._check_database_path()
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=8.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 8000")
        return connection

    def doctor(self) -> dict[str, Any]:
        database = self._check_database_path()
        binary = self.config.sgo_binary.expanduser()
        try:
            binary_info = binary.lstat()
        except FileNotFoundError as error:
            raise TaskSlotError(f"sgo executable does not exist: {binary}") from error
        if stat.S_ISLNK(binary_info.st_mode) or not stat.S_ISREG(binary_info.st_mode):
            raise TaskSlotError("sgo executable must be a regular, non-symlink file")
        if not os.access(binary, os.X_OK):
            raise TaskSlotError("sgo executable is not executable")
        try:
            schema = inspect_task_slot_schema(database)
        except Exception as error:
            raise TaskSlotError(f"cannot inspect SimiGo task-slot schema: {error}") from error
        if not schema["complete"]:
            raise TaskSlotError(
                "SimiGo task-slot schema is incomplete: " + ", ".join(schema["missing_tables"])
            )
        board_columns = {item["name"] for item in schema["tables"]["slot_board"]["columns"]}
        missing = self.REQUIRED_BOARD_COLUMNS - board_columns
        if missing:
            raise TaskSlotError("slot_board is missing columns: " + ", ".join(sorted(missing)))
        unique_key = False
        connection = self._connect_readonly()
        try:
            for index in connection.execute('PRAGMA index_list("slot_exclusive")'):
                index_name = str(index["name"]).replace('"', '""')
                columns = [
                    row["name"]
                    for row in connection.execute(f'PRAGMA index_info("{index_name}")')
                ]
                if bool(index["unique"]) and columns == ["key"]:
                    unique_key = True
                    break
        finally:
            connection.close()
        if not unique_key:
            raise TaskSlotError("slot_exclusive is missing a UNIQUE index on key")
        return {
            "database": str(database),
            "sgo_binary": str(binary),
            "session": self.config.session,
            "schema_version": schema["schema_version"],
            "slot_board_columns": sorted(board_columns),
            "exclusive_key_unique": unique_key,
        }

    @staticmethod
    def _decode_row(row: sqlite3.Row) -> TaskSlot:
        return TaskSlot(**{key: "" if row[key] is None else str(row[key]) for key in (
            "slot_id", "ticket", "session", "state", "base", "pr", "branch",
            "commit_sha", "note", "claimed_at", "lease_until", "released_at", "verdict",
        )})

    def list_active(self, *, session: str | None = None) -> list[TaskSlot]:
        states = ",".join("?" for _ in ACTIVE_STATES)
        query = (
            "SELECT slot_id, ticket, session, state, base, pr, branch, commit_sha, "
            "note, claimed_at, lease_until, released_at, verdict "
            f"FROM slot_board WHERE state IN ({states})"
        )
        params: list[str] = list(ACTIVE_STATES)
        if session is not None:
            query += " AND session = ?"
            params.append(session)
        query += " ORDER BY claimed_at, slot_id"
        connection = self._connect_readonly()
        try:
            rows = connection.execute(query, params).fetchall()
        finally:
            connection.close()
        return [self._decode_row(row) for row in rows]

    def get_slot(self, slot_id: str) -> TaskSlot | None:
        connection = self._connect_readonly()
        try:
            row = connection.execute(
                """
                SELECT slot_id, ticket, session, state, base, pr, branch, commit_sha,
                       note, claimed_at, lease_until, released_at, verdict
                  FROM slot_board
                 WHERE slot_id = ?
                """,
                (slot_id,),
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else self._decode_row(row)

    def assigned(self) -> list[TaskSlot]:
        rows = self.list_active(session=self.config.session)
        return [row for row in rows if row.state in EXECUTABLE_STATES]

    def _run_sgo(self, args: list[str]) -> str:
        binary = self.config.sgo_binary.expanduser()
        if not binary.is_absolute():
            raise TaskSlotError("sgo binary path must be absolute")
        environment = os.environ.copy()
        environment.pop("LOCAL_AGENT_GATEWAY_API_KEY", None)
        environment["SIMIGO_HOME"] = str(self._check_database_path().parent)
        try:
            completed = subprocess.run(
                [str(binary), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.config.command_timeout_seconds,
                env=environment,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise TaskSlotError(f"sgo command could not complete: {type(error).__name__}") from error
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            detail = redact(detail)[:1200]
            raise TaskSlotError(
                f"sgo {' '.join(args[:2])} failed with exit {completed.returncode}: {detail}"
            )
        return completed.stdout.strip()

    def publish(
        self, *, ticket: str, note: str, base: str,
        exclusive_keys: Iterable[str] = (), lease_minutes: int | None = None,
    ) -> str:
        if not SAFE_TICKET.fullmatch(ticket):
            raise TaskSlotError("ticket must be 1-80 safe characters")
        if not note.strip() or "\x00" in note or len(note) > self.config.max_note_chars:
            raise TaskSlotError(
                f"note must contain 1-{self.config.max_note_chars} characters"
            )
        if not SAFE_BASE.fullmatch(base) or ".." in base or "@{" in base:
            raise TaskSlotError("base must be a safe Git ref or commit identifier")
        lease = lease_minutes or self.config.lease_minutes
        if not 1 <= lease <= 10080:
            raise TaskSlotError("lease_minutes must be from 1 to 10080")
        keys = list(exclusive_keys)
        if len(set(keys)) != len(keys) or any(
            not key or len(key) > 200 or any(char in key for char in ",\n\r\x00")
            for key in keys
        ):
            raise TaskSlotError("exclusive keys must be unique, non-empty, and comma/newline-free")
        args = [
            "claim", ticket, "--session", self.config.session,
            "--base", base, "--note", note, "--lease", str(lease),
        ]
        if keys:
            args.extend(["--ex", ",".join(keys)])
        output = self._run_sgo(args)
        if "BLOCKED" in output.upper():
            raise TaskSlotError(output[:1200] or "BLOCKED")
        matches = [
            row for row in self.list_active(session=self.config.session)
            if row.ticket == ticket and row.state == "claimed"
        ]
        if len(matches) != 1:
            raise TaskSlotError(
                f"sgo claim returned success but exactly one claimed slot for ticket {ticket} "
                f"and session {self.config.session} could not be verified (found {len(matches)})"
            )
        return output

    def dispatch(
        self, *, ticket: str, note: str | None = None,
        lease_minutes: int | None = None,
    ) -> str:
        if not SAFE_TICKET.fullmatch(ticket):
            raise TaskSlotError("ticket must be 1-80 safe characters")
        lease = lease_minutes or self.config.lease_minutes
        if not 1 <= lease <= 10080:
            raise TaskSlotError("lease_minutes must be from 1 to 10080")
        args = ["dispatch", ticket, "--session", self.config.session, "--lease", str(lease)]
        if note is not None:
            if not note.strip() or "\x00" in note or len(note) > self.config.max_note_chars:
                raise TaskSlotError(
                    f"note must contain 1-{self.config.max_note_chars} characters"
                )
            args.extend(["--note", note])
        output = self._run_sgo(args)
        if "BLOCKED" in output.upper():
            raise TaskSlotError(output[:1200] or "BLOCKED")
        matches = [
            row for row in self.list_active(session=self.config.session)
            if row.ticket == ticket and row.state == "claimed"
        ]
        if len(matches) != 1:
            raise TaskSlotError(
                f"sgo dispatch returned success but exactly one claimed slot for ticket {ticket} "
                f"and session {self.config.session} could not be verified (found {len(matches)})"
            )
        return output

    def set_state(self, slot_id: str, state: str) -> str:
        if state not in ALLOWED_STATES:
            raise TaskSlotError(f"unsupported slot state: {state}")
        if not slot_id or len(slot_id) > 128 or any(c in slot_id for c in "\n\r\x00"):
            raise TaskSlotError("invalid slot_id")
        return self._run_sgo(["state", slot_id, "--state", state])

    def release(self, slot_id: str, verdict: str) -> str:
        if not slot_id or len(slot_id) > 128 or any(c in slot_id for c in "\n\r\x00"):
            raise TaskSlotError("invalid slot_id")
        prefix = verdict.split(":", 1)[0].strip()
        if prefix not in VERDICT_PREFIXES:
            raise TaskSlotError("verdict must start with DELIVERED, ABORTED, HANDBACK, REJECTED, or SUPERSEDED")
        if prefix != "SUPERSEDED" and ":" not in verdict:
            raise TaskSlotError("non-superseded verdicts must include evidence after a colon")
        if len(verdict) > 4000 or "\x00" in verdict:
            raise TaskSlotError("verdict must be at most 4000 characters and contain no NUL")
        return self._run_sgo(["release", slot_id, "--verdict", verdict])
