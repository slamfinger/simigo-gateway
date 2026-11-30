from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from .is_schema import default_simigo_database_path, inspect_task_slot_schema
from .model import load_config
from .service import Service


def default_config_path() -> Path:
    value = os.environ.get("LOCAL_AGENT_GATEWAY_CONFIG")
    return Path(value).expanduser() if value else Path.home() / ".config/local-agent-gateway/config.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="local-agent-gateway")
    parser.add_argument("--config", type=Path, default=default_config_path())
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="verify GitHub, Qoder, Git, and sandbox access")
    commands.add_parser("once", help="poll the queue once and run eligible tasks")
    commands.add_parser("serve", help="poll SimiGo task slots continuously")
    commands.add_parser(
        "api-serve",
        help="serve the authenticated loopback REST API for cloud task control",
    )
    commands.add_parser("status", help="show local run state as JSON")
    commands.add_parser("slot-list", help="list active SimiGo task slots assigned to this session")
    commands.add_parser("slot-status", help="show local slot execution and feedback history")
    publish_command = commands.add_parser(
        "slot-publish", help="publish a validated task note through sgo claim",
    )
    publish_command.add_argument("--ticket", required=True)
    publish_command.add_argument("--base", required=True)
    publish_command.add_argument("--note-file", type=Path, required=True)
    publish_command.add_argument("--exclusive", default="", help="comma-separated exclusive keys")
    publish_command.add_argument("--lease-minutes", type=int)
    dispatch_command = commands.add_parser(
        "slot-dispatch", help="explicitly redispatch an existing active ticket through sgo dispatch",
    )
    dispatch_command.add_argument("--ticket", required=True)
    dispatch_command.add_argument("--note-file", type=Path)
    dispatch_command.add_argument("--lease-minutes", type=int)
    schema_command = commands.add_parser(
        "is-slot-schema",
        help="inspect SimiGo task-slot schema without reading or modifying table rows",
    )
    schema_command.add_argument(
        "--database", type=Path, default=default_simigo_database_path(),
        help="SimiGo simigo.sqlite3 path (default: SIMIGO_HOME or ~/.simigo)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "is-slot-schema":
        try:
            result = inspect_task_slot_schema(args.database)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["complete"] else 3
        except Exception as error:
            print(f"IS schema inspection failed: {type(error).__name__}: {error}", file=sys.stderr)
            return 2
    try:
        config = load_config(args.config)
        if args.command == "api-serve":
            from .http_api import run_http_api
            return run_http_api(config)
        service = Service(config)
    except Exception as error:
        print(f"configuration failed: {error}", file=sys.stderr)
        return 2
    try:
        if args.command == "doctor":
            service.doctor()
            print("gateway checks passed")
            return 0
        if args.command == "slot-list":
            print(json.dumps(service.list_task_slots(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "slot-status":
            print(json.dumps(service.slot_status(), ensure_ascii=False, indent=2))
            return 0
        if args.command in {"slot-publish", "slot-dispatch"}:
            note = None
            if args.note_file is not None:
                note_path = args.note_file.expanduser()
                metadata = note_path.lstat()
                if note_path.is_symlink() or not note_path.is_file():
                    raise ValueError("task note file must be a regular, non-symlink file")
                note = note_path.read_text(encoding="utf-8")
            if args.command == "slot-publish":
                exclusive = tuple(
                    item.strip() for item in args.exclusive.split(",") if item.strip()
                )
                result = service.publish_task_slot(
                    ticket=args.ticket, note=note or "", base=args.base,
                    exclusive_keys=exclusive, lease_minutes=args.lease_minutes,
                )
            else:
                result = service.dispatch_task_slot(
                    ticket=args.ticket, note=note, lease_minutes=args.lease_minutes,
                )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "once":
            return 0 if service.once() else 1
        if args.command == "serve":
            try:
                service.serve()
            except KeyboardInterrupt:
                print("gateway stopped")
            return 0
        if args.command == "status":
            print(json.dumps(service.status(), ensure_ascii=False, indent=2))
            return 0
    except Exception as error:
        print(f"gateway failed: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    finally:
        service.close()
    return 2
