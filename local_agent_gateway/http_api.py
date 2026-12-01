from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import sys
import fcntl
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .github import redact
from .model import GatewayConfig, TASK_MARKER, TaskError, parse_task
from .store import Store
from .task_slots import TaskSlot, TaskSlotClient, TaskSlotError


API_KEY_ENV = "LOCAL_AGENT_GATEWAY_API_KEY"
API_KEY_MIN_CHARS = 43
MAX_LIST_LIMIT = 100
SLOT_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
TICKET_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")


class APIError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@contextmanager
def _exclusive_publish_lock(state_dir: Path):
    """Serialize REST check-and-claim across gateway processes sharing state_dir."""
    lock_path = state_dir / "publish.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def _json_object(value: Any, label: str = "request body") -> dict[str, Any]:
    if not isinstance(value, dict):
        raise APIError(400, f"{label} must be a JSON object")
    return value


def _strict_fields(
    value: dict[str, Any],
    *,
    required: set[str],
    optional: set[str] = frozenset(),
) -> None:
    missing = required - set(value)
    unknown = set(value) - required - optional
    if missing or unknown:
        raise APIError(
            400,
            f"invalid fields; missing={sorted(missing)}, unknown={sorted(unknown)}",
        )


def _string(value: Any, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise APIError(400, f"{label} must be a non-empty string")
    if "\x00" in value or len(value) > maximum:
        raise APIError(400, f"{label} must be at most {maximum} characters and contain no NUL")
    return value


def _integer(value: Any, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise APIError(400, f"{label} must be an integer from {low} to {high}")
    return value


class GatewayRESTAPI:
    """Narrow REST facade over the existing IS slot board and SimiGo sgo CLI."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        task_slots: TaskSlotClient | Any | None = None,
        store_factory=None,
    ) -> None:
        if not config.task_slots.enabled:
            raise APIError(503, "task_slots.enabled must be true")
        self.config = config
        self.task_slots = task_slots or TaskSlotClient(config.task_slots)
        self.store_factory = store_factory or (lambda: Store(config.state_dir))

    def _slot_public(self, slot: TaskSlot, *, include_note: bool) -> dict[str, Any]:
        result = {
            "slot_id": slot.slot_id,
            "ticket": slot.ticket,
            "session": slot.session,
            "state": slot.state,
            "base": slot.base,
            "pr": slot.pr,
            "branch": slot.branch,
            "commit_sha": slot.commit_sha,
            "claimed_at": slot.claimed_at,
            "lease_until": slot.lease_until,
            "released_at": slot.released_at,
            "verdict": redact(slot.verdict)[:4000],
        }
        if include_note:
            result["note"] = redact(slot.note)[: self.config.task_slots.max_note_chars]
        else:
            preview = TASK_MARKER.sub("[task metadata omitted from list preview]", slot.note)
            result["note_preview"] = redact(" ".join(preview.split()))[:240]
        return result

    def _execution_public(self, row: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        raw = row.get("result_json")
        if isinstance(raw, str) and raw:
            try:
                decoded = json.loads(raw)
            except json.JSONDecodeError:
                decoded = {}
            if isinstance(decoded, dict):
                for key in (
                    "task_id", "project", "mode", "status", "base_commit",
                    "changed_paths", "policy_violations", "untracked_omissions",
                    "executor_exit_code", "archive_sha256", "information_space",
                ):
                    if key in decoded:
                        result[key] = decoded[key]
                checks = decoded.get("checks")
                if isinstance(checks, list):
                    result["checks"] = [
                        {
                            key: item[key]
                            for key in ("name", "exit_code", "status")
                            if key in item
                        }
                        for item in checks if isinstance(item, dict)
                    ]
        return {
            "slot_id": row.get("slot_id"),
            "ticket": row.get("ticket"),
            "session": row.get("session"),
            "claimed_at": row.get("claimed_at"),
            "status": row.get("status"),
            "attempts": row.get("attempts"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "archive_sha256": row.get("archive_sha256"),
            "verdict": redact(str(row.get("verdict") or ""))[:4000],
            "target_state": row.get("target_state"),
            "error": redact(str(row.get("error") or ""))[:1000],
            "result": result,
        }

    def _get_execution(self, slot_id: str) -> dict[str, Any]:
        store = self.store_factory()
        try:
            row = store.get_slot_run(slot_id)
            return {"found": False, "slot_id": slot_id} if row is None else {
                "found": True,
                **self._execution_public(row),
            }
        finally:
            store.close()

    @staticmethod
    def _query(raw_query: str) -> dict[str, str]:
        if raw_query == "":
            return {}
        try:
            pairs = parse_qs(raw_query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise APIError(400, "invalid query string") from None
        if set(pairs) - {"limit"} or any(len(values) != 1 for values in pairs.values()):
            raise APIError(400, "only one limit query parameter is supported")
        return {key: values[0] for key, values in pairs.items()}

    def handle(
        self, method: str, raw_path: str, body: Any = None, *,
        idempotency_key: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        parsed = urlsplit(raw_path)
        path = parsed.path
        if parsed.fragment:
            raise APIError(400, "URL fragments are not accepted")

        if method == "GET" and path == "/healthz":
            try:
                status = self.task_slots.doctor()
            except Exception:
                raise APIError(503, "SimiGo task-slot backend is not ready") from None
            return 200, {
                "status": "ready",
                "service": "simigo-local-agent-gateway",
                "session": self.config.task_slots.session,
                "schema_version": status.get("schema_version"),
                "exclusive_key_unique": status.get("exclusive_key_unique"),
            }

        if method == "GET" and path == "/v1/tasks":
            query = self._query(parsed.query)
            try:
                requested_limit = int(query.get("limit", "50"))
            except ValueError:
                raise APIError(400, "limit must be an integer") from None
            limit = _integer(requested_limit, "limit", 1, MAX_LIST_LIMIT)
            rows = self.task_slots.list_active(session=self.config.task_slots.session)
            summaries = [self._slot_public(row, include_note=False) for row in rows[:limit]]
            return 200, {
                "session": self.config.task_slots.session,
                "count": len(rows),
                "returned": len(summaries),
                "truncated": len(rows) > len(summaries),
                "tasks": summaries,
            }

        match = re.fullmatch(r"/v1/tasks/([^/]+)(/execution)?", path)
        if method == "GET" and match:
            slot_id = unquote(match.group(1))
            if not SLOT_ID_PATTERN.fullmatch(slot_id):
                raise APIError(400, "invalid slot_id")
            slot = self.task_slots.get_slot(slot_id)
            if slot is None or slot.session != self.config.task_slots.session:
                raise APIError(404, "task not found")
            if match.group(2):
                return 200, self._get_execution(slot_id)
            store = self.store_factory()
            try:
                execution = store.get_slot_run(slot_id)
            finally:
                store.close()
            return 200, {
                **self._slot_public(slot, include_note=True),
                "execution": None if execution is None else self._execution_public(execution),
            }

        if method == "POST" and path == "/v1/tasks":
            value = _json_object(body)
            _strict_fields(
                value,
                required={"ticket", "base", "note"},
                optional={"exclusive_keys", "lease_minutes"},
            )
            ticket = _string(value["ticket"], "ticket", 80)
            if not TICKET_PATTERN.fullmatch(ticket):
                raise APIError(400, "ticket must contain only letters, digits, dot, underscore, or hyphen")
            base = _string(value["base"], "base", 200)
            note = _string(value["note"], "note", self.config.task_slots.max_note_chars)
            try:
                task = parse_task(note, self.config)
            except (TaskError, ValueError) as error:
                raise APIError(422, str(error)) from None
            if task.task_id != ticket:
                raise APIError(422, "ticket must equal task_id in local-agent-task:v1")
            keys = value.get("exclusive_keys", [])
            if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
                raise APIError(400, "exclusive_keys must be an array of strings")
            if len(set(keys)) != len(keys):
                raise APIError(400, "exclusive_keys must not contain duplicates")
            for key in keys:
                _string(key, "exclusive key", 200)
            lease = (
                _integer(value["lease_minutes"], "lease_minutes", 1, 10080)
                if "lease_minutes" in value else None
            )
            # The lock spans the board check and sgo claim across all API processes
            # sharing this local state directory.
            with _exclusive_publish_lock(self.config.state_dir):
                existing = [
                    row for row in self.task_slots.list_active()
                    if row.ticket == ticket
                ]
                if existing:
                    if (
                        len(existing) == 1
                        and existing[0].session == self.config.task_slots.session
                        and existing[0].note == note
                        and existing[0].base == base
                    ):
                        return 200, {
                            "created": False,
                            "idempotent_replay": True,
                            "task": self._slot_public(existing[0], include_note=False),
                        }
                    raise APIError(409, "ticket already exists with different content or ownership")
                try:
                    output = self.task_slots.publish(
                        ticket=ticket,
                        note=note,
                        base=base,
                        exclusive_keys=keys,
                        lease_minutes=lease,
                    )
                except TaskSlotError as error:
                    message = str(error)
                    status = 409 if "BLOCKED" in message.upper() else 502
                    raise APIError(status, message[:1000]) from None
                created = [
                    row for row in self.task_slots.list_active(session=self.config.task_slots.session)
                    if row.ticket == ticket and row.state == "claimed"
                ]
                if len(created) != 1:
                    raise APIError(502, "sgo claim completed but the new task could not be verified")
                return 201, {
                    "created": True,
                    "idempotent_replay": False,
                    "task": self._slot_public(created[0], include_note=False),
                    "sgo_output": redact(output)[:1000],
                }

        dispatch_match = re.fullmatch(r"/v1/tasks/([^/]+)/dispatch", path)
        if method == "POST" and dispatch_match:
            ticket = unquote(dispatch_match.group(1))
            if not TICKET_PATTERN.fullmatch(ticket):
                raise APIError(400, "invalid ticket")
            value = _json_object(body or {})
            _strict_fields(value, required=set(), optional={"note", "lease_minutes"})
            note = None
            if "note" in value:
                note = _string(value["note"], "note", self.config.task_slots.max_note_chars)
                try:
                    task = parse_task(note, self.config)
                except (TaskError, ValueError) as error:
                    raise APIError(422, str(error)) from None
                if task.task_id != ticket:
                    raise APIError(422, "ticket must equal task_id in local-agent-task:v1")
            lease = (
                _integer(value["lease_minutes"], "lease_minutes", 1, 10080)
                if "lease_minutes" in value else None
            )
            if (
                not isinstance(idempotency_key, str)
                or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key)
            ):
                raise APIError(400, "Idempotency-Key header is required (8-128 safe characters)")
            request_sha256 = hashlib.sha256(
                json.dumps(
                    {"ticket": ticket, "note": note, "lease_minutes": lease},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            store = self.store_factory()
            try:
                try:
                    operation_state, saved_response = store.begin_api_operation(
                        idempotency_key, request_sha256,
                    )
                except Exception as error:
                    if "Idempotency-Key" in str(error):
                        raise APIError(409, str(error)) from None
                    raise
                if operation_state == "completed" and isinstance(saved_response, dict):
                    replay = dict(saved_response)
                    replay["idempotent_replay"] = True
                    return int(replay.pop("_http_status", 200)), replay
                if operation_state == "in_progress":
                    raise APIError(
                        409,
                        "this dispatch request is already in progress or has an uncertain outcome; "
                        "inspect the task slot before creating a new request",
                    )

                response_status = 200
                all_matches = [
                    row for row in self.task_slots.list_active()
                    if row.ticket == ticket
                ]
                if len(all_matches) != 1:
                    response_status = 404
                    response = {"error": "ticket must identify exactly one active slot"}
                else:
                    try:
                        output = self.task_slots.dispatch(
                            ticket=ticket,
                            note=note,
                            lease_minutes=lease,
                        )
                        matches = [
                            row for row in self.task_slots.list_active(
                                session=self.config.task_slots.session
                            )
                            if row.ticket == ticket and row.state == "claimed"
                        ]
                        if len(matches) != 1:
                            response_status = 502
                            response = {"error": "sgo dispatch completed but the new claim could not be verified"}
                        else:
                            response = {
                                "dispatched": True,
                                "task": self._slot_public(matches[0], include_note=False),
                                "sgo_output": redact(output)[:1000],
                            }
                    except TaskSlotError as error:
                        response_status = 409 if "BLOCKED" in str(error).upper() else 502
                        response = {"error": str(error)[:1000]}
                saved = dict(response)
                saved["_http_status"] = response_status
                store.complete_api_operation(idempotency_key, saved)
                if response_status >= 400:
                    return response_status, response
                return response_status, response
            finally:
                store.close()

        if method not in {"GET", "POST"}:
            raise APIError(405, "method not allowed")
        raise APIError(404, "route not found")


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def valid_bearer(values: list[str], token: str) -> bool:
    if len(values) != 1 or len(values[0]) > 4096:
        return False
    value = values[0]
    if not value.startswith("Bearer "):
        return False
    supplied = value[7:].strip()
    return hmac.compare_digest(token, supplied)


def run_http_api(config: GatewayConfig) -> int:
    if not config.control_api.enabled:
        raise RuntimeError("control_api.enabled must be true")
    if not config.task_slots.enabled:
        raise RuntimeError("task_slots.enabled must be true")

    token = os.environ.pop(API_KEY_ENV, "").strip()
    if len(token) < API_KEY_MIN_CHARS:
        raise RuntimeError(
            f"{API_KEY_ENV} must be set to a randomly generated token of at least "
            f"{API_KEY_MIN_CHARS} characters"
        )
    host = "127.0.0.1"
    if not ipaddress.ip_address(host).is_loopback:
        raise RuntimeError("REST API must bind only to a loopback address")

    api = GatewayRESTAPI(config)
    api_key = token

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(15)

        def handle_expect_100(self) -> bool:
            self.send_error(417, "Expect: 100-continue is not supported")
            return False
        server_version = "SimiGoGateway/0.2"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:
            # Never log request bodies, Authorization headers, or query strings.
            sys.stderr.write(
                f"{self.client_address[0]} {self.command} {self.path.split('?', 1)[0]} "
                f"{args[1] if len(args) > 1 else ''}\n"
            )

        def _send(self, status: int, value: dict[str, Any]) -> None:
            payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True

        def _authorized(self) -> bool:
            return valid_bearer(self.headers.get_all("Authorization", []), api_key)

        def _body(self) -> Any:
            if self.headers.get("Transfer-Encoding"):
                raise APIError(400, "Transfer-Encoding is not supported")
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise APIError(415, "Content-Type must be application/json")
            raw_length = self.headers.get("Content-Length")
            if raw_length is None or not raw_length.isdigit():
                raise APIError(411, "Content-Length is required")
            length = int(raw_length)
            if length > config.control_api.max_request_bytes:
                raise APIError(413, "request body is too large")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise APIError(400, "incomplete request body")
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise APIError(400, "request body must be valid UTF-8 JSON") from None

        def _handle(self) -> None:
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            try:
                body = self._body() if self.command == "POST" else None
                status, response = api.handle(
                    self.command,
                    self.path,
                    body,
                    idempotency_key=self.headers.get("Idempotency-Key"),
                )
                self._send(status, response)
            except APIError as error:
                self._send(error.status, {"error": str(error)})
            except Exception as error:
                # Keep internal paths, SQL, stderr and traceback out of remote replies.
                self._send(500, {"error": f"internal error: {type(error).__name__}"})

        do_GET = _handle
        do_POST = _handle

        def do_PUT(self) -> None:
            self._send(405, {"error": "method not allowed"})

        do_PATCH = do_PUT
        do_DELETE = do_PUT
        do_OPTIONS = do_PUT

    server = _HTTPServer((host, config.control_api.port), Handler)
    print(
        f"SimiGo Gateway REST API listening on http://{host}:{config.control_api.port}",
        file=sys.stderr,
        flush=True,
    )
    print(
        "Public access must use an authenticated HTTPS tunnel; this server is not bound to a LAN interface.",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("REST API stopped", file=sys.stderr)
    finally:
        server.shutdown()
        server.server_close()
    return 0
