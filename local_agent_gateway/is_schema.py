from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path
from typing import Any


TASK_SLOT_TABLES = ("slot_board", "slot_exclusive", "rulings", "brief_drafts")


def default_simigo_database_path() -> Path:
    """Resolve the same default database location used by SimiGo ManagedPaths."""
    override = os.environ.get("SIMIGO_HOME")
    root = Path(override).expanduser() if override else Path.home() / ".simigo"
    return root / "simigo.sqlite3"


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def inspect_task_slot_schema(database_path: Path) -> dict[str, Any]:
    """Read only the schema metadata for the four task-slot surfaces.

    No table rows are selected. The connection uses SQLite's read-only URI mode
    and query_only guard so this probe cannot publish, claim, reopen, or mutate
    any Information Space record.
    """
    path = Path(database_path).expanduser()
    try:
        link_info = path.lstat()
    except FileNotFoundError as error:
        raise FileNotFoundError(f"SimiGo database does not exist: {path}") from error
    if stat.S_ISLNK(link_info.st_mode):
        raise ValueError("refusing to inspect a symlinked SimiGo database")
    if not stat.S_ISREG(link_info.st_mode):
        raise ValueError("SimiGo database path must be a regular file")

    resolved = path.resolve(strict=True)
    file_uri = resolved.as_uri() + "?mode=ro"
    connection = sqlite3.connect(file_uri, uri=True, timeout=8.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 8000")

        schema_version = int(connection.execute("PRAGMA schema_version").fetchone()[0])
        user_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])

        placeholders = ",".join("?" for _ in TASK_SLOT_TABLES)
        objects = connection.execute(
            f"""
            SELECT type, name, tbl_name, sql
              FROM sqlite_master
             WHERE (type = 'table' AND name IN ({placeholders}))
                OR (type IN ('index', 'trigger') AND tbl_name IN ({placeholders}))
             ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END,
                      tbl_name, name
            """,
            (*TASK_SLOT_TABLES, *TASK_SLOT_TABLES),
        ).fetchall()

        tables: dict[str, Any] = {}
        for name in TASK_SLOT_TABLES:
            table_row = next(
                (row for row in objects if row["type"] == "table" and row["name"] == name),
                None,
            )
            if table_row is None:
                continue

            identifier = _quote_identifier(name)
            columns = [
                {
                    "cid": int(row["cid"]),
                    "name": str(row["name"]),
                    "type": str(row["type"] or ""),
                    "not_null": bool(row["notnull"]),
                    "default": row["dflt_value"],
                    "primary_key_position": int(row["pk"]),
                }
                for row in connection.execute(f"PRAGMA table_info({identifier})")
            ]

            indexes = []
            for index in connection.execute(f"PRAGMA index_list({identifier})"):
                index_name = str(index["name"])
                index_identifier = _quote_identifier(index_name)
                index_columns = [
                    str(column["name"])
                    for column in connection.execute(f"PRAGMA index_info({index_identifier})")
                    if column["name"] is not None
                ]
                ddl = next(
                    (
                        row["sql"]
                        for row in objects
                        if row["type"] == "index" and row["name"] == index_name
                    ),
                    None,
                )
                indexes.append(
                    {
                        "name": index_name,
                        "unique": bool(index["unique"]),
                        "origin": str(index["origin"]),
                        "partial": bool(index["partial"]),
                        "columns": index_columns,
                        "sql": ddl,
                    }
                )

            foreign_keys = [
                {
                    "id": int(row["id"]),
                    "sequence": int(row["seq"]),
                    "table": str(row["table"]),
                    "from": str(row["from"]),
                    "to": str(row["to"]),
                    "on_update": str(row["on_update"]),
                    "on_delete": str(row["on_delete"]),
                    "match": str(row["match"]),
                }
                for row in connection.execute(f"PRAGMA foreign_key_list({identifier})")
            ]

            triggers = [
                {"name": str(row["name"]), "sql": row["sql"]}
                for row in objects
                if row["type"] == "trigger" and row["tbl_name"] == name
            ]
            tables[name] = {
                "create_sql": table_row["sql"],
                "columns": columns,
                "indexes": indexes,
                "foreign_keys": foreign_keys,
                "triggers": triggers,
            }

        missing = [name for name in TASK_SLOT_TABLES if name not in tables]
        return {
            "database": resolved.name,
            "database_size_bytes": int(link_info.st_size),
            "read_only": True,
            "rows_read": 0,
            "schema_version": schema_version,
            "user_version": user_version,
            "journal_mode": journal_mode,
            "tables": tables,
            "missing_tables": missing,
            "complete": not missing,
        }
    except sqlite3.Error as error:
        raise RuntimeError(
            f"read-only SQLite schema inspection failed: {type(error).__name__}: {error}"
        ) from error
    finally:
        connection.close()
