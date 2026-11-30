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
    commands.add_parser("serve", help="poll continuously")
    commands.add_parser("status", help="show local run state as JSON")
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
        service = Service(config)
    except Exception as error:
        print(f"configuration failed: {error}", file=sys.stderr)
        return 2
    try:
        if args.command == "doctor":
            service.doctor()
            print("gateway checks passed")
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
