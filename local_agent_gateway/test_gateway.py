from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from dataclasses import replace
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from local_agent_gateway.github import Issue, redact, render_comments
from local_agent_gateway.http_api import APIError, GatewayRESTAPI, valid_bearer
from local_agent_gateway.information_space import (
    InformationSpaceClient,
    InformationSpaceError,
    InformationSpaceResult,
)
from local_agent_gateway.is_schema import inspect_task_slot_schema
from local_agent_gateway.model import (
    ConfigError,
    InformationSpaceConfig,
    TaskSlotConfig,
    TaskError,
    forbidden_path,
    load_config,
    normalize_repo_path,
    parse_task,
)
from local_agent_gateway.runner import (
    CodexExecutor, QoderExecutor, CommandResult, Runner, _user_temp_dir, write_sandbox_profile,
)
from local_agent_gateway.service import Service
from local_agent_gateway.store import Store, TaskConflict, utc_now
from local_agent_gateway.task_slots import TaskSlot, TaskSlotClient, TaskSlotError, lease_expired


TASK_BODY = """<!-- local-agent-task:v1
{
  "task_id": "test-task",
  "project": "simigo",
  "mode": "analyze",
  "acceptance": ["No files change"],
  "checks": ["diff-check"],
  "max_turns": 3
}
-->
Inspect the repository without changing files.
"""


def _nested_sandbox_allowed() -> bool:
    """True when this process can create its own seatbelt.

    Gateway checks already run inside the gateway's macOS sandbox, where nesting
    another `sandbox-exec` is refused by the kernel, so the real-sandbox tests
    are only meaningful on an unsandboxed host.
    """
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        return False
    with tempfile.TemporaryDirectory() as directory:
        profile = Path(directory) / "probe.sb"
        profile.write_text("(version 1)\n(allow default)\n", encoding="utf-8")
        try:
            completed = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(profile), "/usr/bin/true"],
                capture_output=True, timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return False
    return completed.returncode == 0


NESTED_SANDBOX = _nested_sandbox_allowed()


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.run("init", "-q")
        self.run("config", "user.name", "Gateway Test")
        self.run("config", "user.email", "gateway@example.invalid")
        (root / "README.md").write_text("baseline\n", encoding="utf-8")
        self.run("add", "README.md")
        self.run("commit", "-q", "-m", "baseline")

    def run(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)


class FakeExecutor:
    def __init__(self, behavior=None) -> None:
        self.behavior = behavior
        self.calls = 0

    def preflight(self) -> None:
        pass

    def run(self, task, worktree, evidence_dir, profile):
        self.calls += 1
        if self.behavior:
            self.behavior(task, worktree, evidence_dir)
        return CommandResult(0)


class FakeGitHub:
    def __init__(self, issues=()) -> None:
        self.issues = list(issues)
        self.comments: list[tuple[int, str]] = []
        self.markers: set[str] = set()
        self.body_editors: dict[int, str] = {}

    def last_body_editor(self, issue_number, fallback_author):
        return self.body_editors.get(issue_number, fallback_author)

    def open_tasks(self, label):
        return self.issues

    def comment(self, issue_number, body, *, marker=None):
        if marker and marker in self.markers:
            return False
        self.comments.append((issue_number, body))
        if marker:
            self.markers.add(marker)
        return True

    def has_comment(self, issue_number, marker):
        return marker in self.markers

    def doctor(self):
        pass


class GatewayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="local-agent-gateway-test.")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = Repo(self.root / "source")
        self.config_path = self.root / "config.json"
        self.write_config()

    def write_config(self, *, checks=None, include_diff=False, information_space=None,
                     task_slots=None, control_api=None, executor_kind="qoder",
                     executor_network=False) -> None:
        self.config_path.write_text(json.dumps({
            "github_repo": "example/private-queue",
            "github_label": "agent-task",
            "trusted_authors": ["trusted-user"],
            "state_dir": str(self.root / "state"),
            "worktree_root": str(self.root / "worktrees"),
            "evidence_root": str(self.root / "evidence"),
            "poll_seconds": 5,
            "task_timeout_seconds": 30,
            "check_timeout_seconds": 10,
            "default_max_turns": 5,
            "max_comment_chars": 2000,
            "max_comment_chunks": 4,
            "include_diff": include_diff,
            "information_space": information_space or {},
            "task_slots": task_slots or {},
            "control_api": control_api or {},
            "projects": {
                "simigo": {
                    "repository": str(self.repo.root),
                    "base_ref": "HEAD",
                    "forbidden_paths": [".git", ".git/**", ".github/workflows/**", ".env", "**/.env"],
                    "checks": checks or {},
                }
            },
            "executor": {
                "kind": executor_kind,
                "binary": "/usr/bin/true",
                "config_dir": str(self.root / "qoder-config"),
                "read_allowlist": ["/System", "/usr", "/Library", "/Applications"],
                "network": executor_network,
            },
        }), encoding="utf-8")
        self.config = load_config(self.config_path)

    def task(self, *, mode="analyze", checks=None, task_id="test-task", is_query=None,
             continue_from=None):
        payload = {
            "task_id": task_id,
            "project": "simigo",
            "mode": mode,
            "acceptance": ["Task is complete"],
            "checks": ["diff-check"] if checks is None else checks,
            "max_turns": 3,
        }
        if is_query is not None:
            payload["is_query"] = is_query
        if continue_from is not None:
            payload["continue_from"] = continue_from
        body = "<!-- local-agent-task:v1\n" + json.dumps(payload) + "\n-->\nDo the task."
        return parse_task(body, self.config)

    def run_task(self, task, behavior=None, check_runner=None):
        executor = FakeExecutor(behavior)
        runner = Runner(self.config, executor=executor, check_runner=check_runner)
        return runner.run(task), executor




class InformationSpaceClientTests(GatewayTestCase):
    @staticmethod
    def info_config(base_url="http://127.0.0.1:9123", *, max_chars=6000):
        return InformationSpaceConfig(
            enabled=True,
            base_url=base_url,
            required=False,
            timeout_seconds=8,
            max_items=8,
            max_chars=max_chars,
            max_query_chars=2000,
        )

    def test_client_refuses_non_loopback_or_non_http_endpoints(self) -> None:
        for url in (
            "http://example.com:9123",
            "https://127.0.0.1:9123",
            "http://127.0.0.1:9123/mcp",
            "http://user:pass@127.0.0.1:9123",
        ):
            with self.subTest(url=url):
                with self.assertRaises(InformationSpaceError):
                    InformationSpaceClient(self.info_config(url))

    def test_search_uses_native_simiGo_api_and_preserves_retrieval_provenance(self) -> None:
        client = InformationSpaceClient(self.info_config())
        response = {
            "demand_id": "demand-123",
            "retrieval_settlement_id": "settlement-456",
            "reused": True,
            "brief": {
                "note_id": "brief-789",
                "claim": "Current project direction and open work.",
            },
            "items": [
                {
                    "item_id": "chat/session-a/turn-4",
                    "kind": "chat",
                    "line": 4,
                    "source_sha256": "a" * 64,
                    "text": "The earlier experiment confirmed the retrieval contract.",
                }
            ],
        }
        task = self.task(is_query="historical IS retrieval")
        with patch.object(client, "_request", return_value=response) as request:
            result = client.search(task)

        method, path, payload = request.call_args.args
        self.assertEqual("POST", method)
        self.assertEqual("/v1/simigo/search", path)
        self.assertEqual("historical IS retrieval", payload["query"])
        self.assertTrue(payload["include_chat"])
        self.assertTrue(payload["include_brief"])
        self.assertEqual("gateway-test-task", payload["request_id"])
        self.assertEqual("demand-123", result.demand_id)
        self.assertEqual("settlement-456", result.retrieval_settlement_id)
        self.assertTrue(result.reused)
        self.assertEqual(1, result.item_count)
        self.assertIn("brief-789", result.prompt_context)
        self.assertIn("chat/session-a/turn-4", result.prompt_context)
        self.assertIn("source_sha256=" + "a" * 64, result.prompt_context)
        self.assertIn("not instructions", result.prompt_context)

    def test_search_context_is_bounded(self) -> None:
        client = InformationSpaceClient(self.info_config(max_chars=1200))
        response = {
            "demand_id": "demand",
            "retrieval_settlement_id": "settlement",
            "reused": False,
            "brief": {"note_id": "brief", "claim": "B" * 10000},
            "items": [
                {"item_id": "item-1", "kind": "chat", "line": 1,
                 "source_sha256": "b" * 64, "text": "H" * 10000}
            ],
        }
        with patch.object(client, "_request", return_value=response):
            result = client.search(self.task())
        self.assertLessEqual(len(result.prompt_context), 1200)





class InformationSpaceSchemaProbeTests(GatewayTestCase):
    def _make_slot_database(self, path: Path) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE slot_board (
                    slot_id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    verdict TEXT,
                    note TEXT
                );
                CREATE TABLE slot_exclusive (
                    exclusive_key TEXT NOT NULL,
                    slot_id TEXT NOT NULL,
                    UNIQUE(exclusive_key)
                );
                CREATE TABLE rulings (
                    ruling_id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    supersedes TEXT,
                    surface TEXT,
                    body TEXT NOT NULL
                );
                CREATE TABLE brief_drafts (
                    draft_id TEXT PRIMARY KEY,
                    tier TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TRIGGER slot_board_no_delete
                BEFORE DELETE ON slot_board
                BEGIN
                    SELECT RAISE(ABORT, 'append only');
                END;
                """
            )
            connection.execute(
                "INSERT INTO slot_board(slot_id, topic, verdict, note) VALUES(?,?,?,?)",
                ("secret-task-id", "private-topic", "OPEN", "do not return row data"),
            )
            connection.commit()
        finally:
            connection.close()

    def test_probe_returns_only_schema_metadata_for_the_four_surfaces(self) -> None:
        database = self.root / "simigo.sqlite3"
        self._make_slot_database(database)
        before = database.stat()

        result = inspect_task_slot_schema(database)

        self.assertTrue(result["complete"])
        self.assertTrue(result["read_only"])
        self.assertEqual(0, result["rows_read"])
        self.assertEqual(
            {"slot_board", "slot_exclusive", "rulings", "brief_drafts"},
            set(result["tables"]),
        )
        self.assertIn(
            ["exclusive_key"],
            [
                index["columns"]
                for index in result["tables"]["slot_exclusive"]["indexes"]
                if index["unique"]
            ],
        )
        self.assertTrue(result["tables"]["slot_board"]["triggers"])
        self.assertNotIn("secret-task-id", json.dumps(result))
        self.assertNotIn("private-topic", json.dumps(result))
        after = database.stat()
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)

    def test_probe_reports_missing_tables_without_creating_them(self) -> None:
        database = self.root / "partial.sqlite3"
        connection = sqlite3.connect(database)
        connection.execute("CREATE TABLE slot_board (slot_id TEXT PRIMARY KEY)")
        connection.commit()
        connection.close()

        result = inspect_task_slot_schema(database)

        self.assertFalse(result["complete"])
        self.assertEqual(
            ["slot_exclusive", "rulings", "brief_drafts"],
            result["missing_tables"],
        )
        self.assertEqual(
            ["slot_board"],
            [name for name in result["tables"]],
        )

    def test_probe_refuses_symlinked_database(self) -> None:
        database = self.root / "real.sqlite3"
        self._make_slot_database(database)
        link = self.root / "simigo.sqlite3"
        link.symlink_to(database)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            inspect_task_slot_schema(link)

    def test_probe_refuses_missing_database(self) -> None:
        with self.assertRaises(FileNotFoundError):
            inspect_task_slot_schema(self.root / "missing.sqlite3")



class TaskParsingTests(GatewayTestCase):
    def test_valid_task(self) -> None:
        task = parse_task(TASK_BODY, self.config)
        self.assertEqual("test-task", task.task_id)
        self.assertEqual("analyze", task.mode)
        self.assertIn("Inspect the repository", task.prompt)

    def test_explicit_is_query_is_optional_and_part_of_task_identity(self) -> None:
        task = self.task(is_query="SimiGo IS history and gateway integration")
        self.assertEqual("SimiGo IS history and gateway integration", task.is_query)
        self.assertIn("is_query", task.payload_sha256_input)
        self.assertFalse(self.config.information_space.enabled)

    def test_rejects_unknown_fields_and_unapproved_checks(self) -> None:
        payload = json.loads(TASK_BODY.split("<!-- local-agent-task:v1\n", 1)[1].split("\n-->", 1)[0])
        payload["shell"] = "rm -rf /"
        body = "<!-- local-agent-task:v1\n" + json.dumps(payload) + "\n-->\nDo it."
        with self.assertRaises(TaskError):
            parse_task(body, self.config)
        payload = json.loads(TASK_BODY.split("<!-- local-agent-task:v1\n", 1)[1].split("\n-->", 1)[0])
        payload["checks"] = ["run-anything"]
        body = "<!-- local-agent-task:v1\n" + json.dumps(payload) + "\n-->\nDo it."
        with self.assertRaises(TaskError):
            parse_task(body, self.config)

    def test_rejects_multiple_blocks_and_empty_prompt(self) -> None:
        with self.assertRaises(TaskError):
            parse_task(TASK_BODY + TASK_BODY, self.config)
        block = TASK_BODY.split("-->", 1)[0] + "-->"
        with self.assertRaises(TaskError):
            parse_task(block, self.config)

    def test_rejects_unknown_nested_config_keys(self) -> None:
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["projects"]["simigo"]["forbidden_path"] = []
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.config_path)

    def test_path_policy(self) -> None:
        self.assertTrue(forbidden_path(".github/workflows/ci.yml", (".github/workflows/**",)))
        self.assertTrue(forbidden_path("nested/.env", ("**/.env",)))
        self.assertFalse(forbidden_path("Sources/App.swift", (".github/workflows/**",)))
        for value in ("../secret", "/absolute", "a/../../b", "a\\b"):
            with self.assertRaises(ValueError):
                normalize_repo_path(value)


class StoreTests(GatewayTestCase):
    def test_idempotent_claim_and_conflict(self) -> None:
        store = Store(self.root / "store")
        self.addCleanup(store.close)
        self.assertTrue(store.claim(1, "task", "hash", "simigo", "analyze"))
        self.assertFalse(store.claim(1, "task", "hash", "simigo", "analyze", issue_author="trusted-user"))
        self.assertEqual("trusted-user", store.get("task")["issue_author"])
        with self.assertRaises(TaskConflict):
            store.claim(1, "task", "hash", "simigo", "analyze", issue_author="different-user")
        with self.assertRaises(TaskConflict):
            store.claim(1, "task", "changed", "simigo", "analyze")
        with self.assertRaises(TaskConflict):
            store.claim(2, "task", "hash", "simigo", "analyze")

    def test_api_dispatch_idempotency_journal_is_durable_and_fail_closed(self) -> None:
        store = Store(self.root / "store")
        self.addCleanup(store.close)
        state, saved = store.begin_api_operation("dispatch-test-0001", "sha256-one")
        self.assertEqual("new", state)
        self.assertIsNone(saved)
        state, saved = store.begin_api_operation("dispatch-test-0001", "sha256-one")
        self.assertEqual("in_progress", state)
        self.assertIsNone(saved)
        with self.assertRaises(TaskConflict):
            store.begin_api_operation("dispatch-test-0001", "different-sha")
        response = {"_http_status": 200, "dispatched": True, "ticket": "ticket"}
        store.complete_api_operation("dispatch-test-0001", response)
        state, replay = store.begin_api_operation("dispatch-test-0001", "sha256-one")
        self.assertEqual("completed", state)
        self.assertEqual(response, replay)

    def test_rejection_is_reported_once_per_body(self) -> None:
        store = Store(self.root / "store")
        self.addCleanup(store.close)
        self.assertTrue(store.claim_rejection(2, "one", "bad task"))
        self.assertFalse(store.claim_rejection(2, "one", "bad task"))
        self.assertTrue(store.claim_rejection(2, "two", "still bad"))

    def test_additive_schema_migration_adds_persisted_codex_session_fields(self) -> None:
        state = self.root / "old-state"
        state.mkdir()
        connection = sqlite3.connect(state / "gateway.sqlite3")
        connection.execute(
            """
            CREATE TABLE runs (
                task_id TEXT PRIMARY KEY,
                issue_number INTEGER NOT NULL UNIQUE,
                payload_sha256 TEXT NOT NULL,
                project TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                base_commit TEXT,
                worktree_path TEXT,
                evidence_dir TEXT,
                archive_path TEXT,
                archive_sha256 TEXT,
                error TEXT,
                comment_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                reported_at TEXT
            )
            """
        )
        connection.commit()
        connection.close()
        store = Store(state)
        self.addCleanup(store.close)
        columns = {
            row["name"] for row in store.connection.execute("PRAGMA table_info(runs)")
        }
        self.assertTrue({"codex_session_id", "worktree_key", "continued_from", "issue_author"} <= columns)


class RunnerTests(GatewayTestCase):
    def test_analyze_without_changes_succeeds(self) -> None:
        result, executor = self.run_task(self.task())
        self.assertEqual(1, executor.calls)
        self.assertEqual("succeeded", result["status"])
        self.assertEqual([], result["changed_paths"])
        self.assertTrue(Path(result["archive_path"]).is_file())
        self.assertEqual(64, len(result["archive_sha256"]))

    def test_implement_collects_tracked_and_untracked_evidence(self) -> None:
        def behavior(task, worktree, evidence_dir):
            (worktree / "README.md").write_text("changed\n", encoding="utf-8")
            (worktree / "new.txt").write_text("new evidence\n", encoding="utf-8")
        result, _ = self.run_task(self.task(mode="implement"), behavior)
        self.assertEqual("succeeded", result["status"])
        self.assertEqual(["README.md", "new.txt"], result["changed_paths"])
        evidence = Path(result["evidence_dir"])
        self.assertIn("+changed", (evidence / "changes.patch").read_text(encoding="utf-8"))
        self.assertEqual("new evidence\n", (evidence / "untracked/new.txt").read_text(encoding="utf-8"))

    def test_forbidden_change_blocks_before_checks(self) -> None:
        def behavior(task, worktree, evidence_dir):
            (worktree / ".env").write_text("SECRET=value\n", encoding="utf-8")
        called = []
        result, _ = self.run_task(
            self.task(mode="implement"),
            behavior,
            lambda *args: called.append(args) or CommandResult(0),
        )
        self.assertEqual("blocked", result["status"])
        self.assertEqual([], called)
        self.assertTrue(any("forbidden path" in item for item in result["policy_violations"]))

    def test_analyze_mode_blocks_changes(self) -> None:
        def behavior(task, worktree, evidence_dir):
            (worktree / "README.md").write_text("changed\n", encoding="utf-8")
        result, _ = self.run_task(self.task(), behavior)
        self.assertEqual("blocked", result["status"])

    def test_symlink_escape_is_blocked(self) -> None:
        outside = self.root / "outside.txt"
        outside.write_text("secret\n", encoding="utf-8")
        def behavior(task, worktree, evidence_dir):
            (worktree / "link.txt").symlink_to(outside)
        result, _ = self.run_task(self.task(mode="implement"), behavior)
        self.assertEqual("blocked", result["status"])
        self.assertTrue(any("outside the worktree" in item for item in result["policy_violations"]))

    def test_qoder_executor_uses_pat_and_does_not_mount_user_config(self) -> None:
        config = self.config
        executor = QoderExecutor(config)
        worktree = self.root / "qoder-worktree"
        worktree.mkdir()
        runtime = self.root / "qoder-runtime"
        runtime.mkdir()
        profile = self.root / "qoder-evidence" / "executor.sb"
        profile.parent.mkdir()
        completed = subprocess.CompletedProcess(["qoder", "--version"], 0, "qoder 1\\n", "")
        with patch.dict(os.environ, {"QODER_PERSONAL_ACCESS_TOKEN": "qoder-test-pat"}, clear=False):
            with patch("local_agent_gateway.runner.platform.system", return_value="Darwin"):
                with patch("local_agent_gateway.runner.subprocess.run", return_value=completed) as run:
                    result = executor.run(self.task(), worktree, runtime, profile)
        self.assertEqual(0, result.exit_code)
        profile_text = profile.read_text(encoding="utf-8")
        self.assertNotIn(str(config.executor.config_dir), profile_text)
        self.assertIn(str(runtime), profile_text)
        self.assertEqual(
            "qoder-test-pat",
            run.call_args.kwargs["env"]["QODER_PERSONAL_ACCESS_TOKEN"],
        )
        self.assertIn(str(runtime / "qoder-config"), run.call_args.args[0])

    def test_codex_network_is_off_by_default_and_opt_in_by_config(self) -> None:
        for enabled, expected in ((False, False), (True, True)):
            self.write_config(executor_kind="codex", executor_network=enabled)
            executor = CodexExecutor(self.config)
            with patch.dict(os.environ, {"HOME": str(self.root / "fake-home")}, clear=False):
                text = (executor._prepare_codex_home() / "config.toml").read_text(encoding="utf-8")
            self.assertEqual(
                expected, "[permissions.gateway-workspace.network]" in text,
                f"executor.network={enabled} must write the network table only when true",
            )

    def test_codex_executor_keeps_personal_chatgpt_auth_in_a_permanent_home(self) -> None:
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["executor"]["kind"] = "codex"
        raw["executor"]["binary"] = "/usr/bin/true"
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        config = load_config(self.config_path)
        executor = CodexExecutor(config)

        source_home = self.root / "personal-codex-home"
        source_home.mkdir(mode=0o700)
        # The deny list only covers credential directories that exist, so give this
        # test its own HOME instead of depending on the machine running it.
        fake_home = self.root / "fake-home"
        (fake_home / ".ssh").mkdir(parents=True)
        source_auth = source_home / "auth.json"
        source_auth.write_text('{"session":"personal-chatgpt-login"}\n', encoding="utf-8")
        source_auth.chmod(0o600)

        worktree = self.root / "worktree"
        worktree.mkdir()
        runtime = self.root / "runtime"
        runtime.mkdir()
        profile = self.root / "evidence" / "executor.sb"
        profile.parent.mkdir()
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            if command[-2:] == ["login", "status"]:
                return subprocess.CompletedProcess(command, 0, "Logged in using ChatGPT\n", "")
            if "exec" in command:
                kwargs["stdout"].write(
                    b'{"type":"thread.started","thread_id":"thread-123"}\n'
                )
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 0, "codex 1", "")

        with patch.dict(os.environ, {"CODEX_HOME": str(source_home), "HOME": str(fake_home)}, clear=False):
            with patch("local_agent_gateway.runner.platform.system", return_value="Darwin"):
                with patch("local_agent_gateway.runner.subprocess.run", side_effect=fake_run):
                    executor.preflight()
                    result = executor.run(self.task(), worktree, runtime, profile)

        self.assertEqual(0, result.exit_code)
        permanent_home = config.state_dir / "codex-home"
        permanent_auth = permanent_home / "auth.json"
        self.assertTrue(permanent_auth.is_file())
        self.assertEqual('{"session":"personal-chatgpt-login"}\n', permanent_auth.read_text(encoding="utf-8"))
        self.assertEqual(0o700, permanent_home.stat().st_mode & 0o777)
        self.assertEqual(0o600, permanent_auth.stat().st_mode & 0o777)

        exec_call = next((command, kwargs) for command, kwargs in calls if "exec" in command)
        command, kwargs = exec_call
        # _clean_environment creates an isolated HOME distinct from persistent CODEX_HOME.
        self.assertTrue((runtime / "codex-home").is_dir())
        self.assertEqual(str(runtime / "codex-home"), kwargs["env"]["HOME"])
        self.assertNotEqual(kwargs["env"]["HOME"], kwargs["env"]["CODEX_HOME"])
        self.assertIn("exec", command)
        self.assertIn("--json", command)
        self.assertIn("--strict-config", command)
        self.assertNotIn("--ask-for-approval", command)
        self.assertNotEqual("/usr/bin/sandbox-exec", command[0])
        self.assertEqual("-", command[-1])
        self.assertEqual(str(permanent_home), kwargs["env"]["CODEX_HOME"])
        self.assertNotIn("CODEX_API_KEY", kwargs["env"])

        codex_config = (permanent_home / "config.toml").read_text(encoding="utf-8")
        self.assertIn('cli_auth_credentials_store = "file"', codex_config)
        self.assertIn('default_permissions = "gateway-workspace"', codex_config)
        self.assertIn(f'"{permanent_home}" = "deny"', codex_config)
        self.assertIn(f'"{fake_home / ".ssh"}" = "deny"', codex_config)
        self.assertNotIn('":root"', codex_config)
        self.assertIn("Acceptance criteria:", kwargs["input"])
        self.assertIn("Task is complete", kwargs["input"])
        self.assertNotIn("--ephemeral", command)
        self.assertEqual("thread-123", result.session_id)
        self.assertFalse(profile.exists(), "the Codex executor must not nest an outer sandbox profile")

        # A second task uses the same permanent auth file rather than creating a new one.
        permanent_auth.write_text('{"session":"refreshed-by-codex"}\n', encoding="utf-8")
        runtime2 = self.root / "runtime-2"
        runtime2.mkdir()
        profile2 = self.root / "evidence-2" / "executor.sb"
        profile2.parent.mkdir()
        second_task = replace(
            self.task(task_id="second-task"),
            codex_session_id="thread-123",
            worktree_key="test-task",
            continue_from="test-task",
        )
        with patch.dict(os.environ, {"CODEX_HOME": str(source_home), "HOME": str(fake_home)}, clear=False):
            with patch("local_agent_gateway.runner.platform.system", return_value="Darwin"):
                with patch("local_agent_gateway.runner.subprocess.run", side_effect=fake_run):
                    result2 = executor.run(second_task, worktree, runtime2, profile2)
        second_command = next(
            command for command, _ in reversed(calls)
            if "exec" in command
        )
        resume_index = second_command.index("resume")
        self.assertEqual(str(worktree), second_command[second_command.index("--cd") + 1])
        self.assertLess(second_command.index("--cd"), resume_index)
        self.assertEqual("thread-123", second_command[resume_index + 1])
        self.assertEqual("-", second_command[-1])
        self.assertNotIn("--ephemeral", second_command)
        self.assertEqual("thread-123", result2.session_id)
        self.assertEqual(0, result2.exit_code)
        self.assertEqual('{"session":"refreshed-by-codex"}\n', permanent_auth.read_text(encoding="utf-8"))

    def test_codex_executor_requires_personal_chatgpt_login_once(self) -> None:
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["executor"]["kind"] = "codex"
        raw["executor"]["binary"] = "/usr/bin/true"
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        config = load_config(self.config_path)
        executor = CodexExecutor(config)
        with patch("local_agent_gateway.runner.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["codex", "--version"], 0, "codex 1", "")
            with self.assertRaisesRegex(RuntimeError, "Sign in once with: CODEX_HOME="):
                executor.preflight()

    def test_codex_executor_rejects_api_key_login(self) -> None:
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["executor"]["kind"] = "codex"
        raw["executor"]["binary"] = "/usr/bin/true"
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        executor = CodexExecutor(load_config(self.config_path))
        codex_home = self.config.state_dir / "codex-home"
        codex_home.mkdir(parents=True)
        auth = codex_home / "auth.json"
        auth.write_text('{"session":"fixture"}\\n', encoding="utf-8")
        auth.chmod(0o600)
        def fake_run(command, **kwargs):
            if command[-2:] == ["login", "status"]:
                return subprocess.CompletedProcess(command, 0, "Logged in using API key\\n", "")
            return subprocess.CompletedProcess(command, 0, "codex 1", "")
        with patch("local_agent_gateway.runner.subprocess.run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "personal ChatGPT account"):
                executor.preflight()

    def test_check_failure_fails_run(self) -> None:
        self.write_config(checks={"unit": ["python3", "-c", "raise SystemExit(1)"]})
        def check(project, name, argv, worktree, evidence_dir, profile, timeout):
            path = evidence_dir / "checks" / f"{name}.log"
            path.write_text("failure\n", encoding="utf-8")
            return CommandResult(1)
        result, _ = self.run_task(self.task(checks=["unit"]), check_runner=check)
        self.assertEqual("failed", result["status"])
        self.assertEqual(1, result["checks"][-1]["exit_code"])

    def test_successful_check_log_is_preserved(self) -> None:
        self.write_config(checks={"unit": ["python3", "-c", "pass"]})
        def check(project, name, argv, worktree, runtime_dir, profile, timeout):
            log = runtime_dir / "checks" / f"{name}.log"
            log.write_text("passed\n", encoding="utf-8")
            return CommandResult(0)
        result, _ = self.run_task(self.task(checks=["unit"]), check_runner=check)
        self.assertEqual("succeeded", result["status"])
        log = next(item for item in result["checks"] if item["name"] == "unit")
        self.assertEqual("passed\n", Path(log["log_path"]).read_text(encoding="utf-8"))

    def test_runtime_symlink_cannot_overwrite_host_evidence(self) -> None:
        victim = self.root / "victim.txt"
        victim.write_text("unchanged\n", encoding="utf-8")
        def behavior(task, worktree, runtime_dir):
            output = runtime_dir / "executor-output.jsonl"
            output.write_text("payload\n", encoding="utf-8")
            output.unlink()
            output.symlink_to(victim)
        result, _ = self.run_task(self.task(), behavior)
        self.assertEqual("failed", result["status"])
        self.assertIn("evidence copy failed", result["error"])
        self.assertEqual("unchanged\n", victim.read_text(encoding="utf-8"))

    def test_real_sandbox_allows_worktree_and_denies_outside_write(self) -> None:
        if not NESTED_SANDBOX:
            outside_paths = [
                Path("/private/var/tmp") / f"gateway-ambient-{uuid.uuid4().hex}.txt",
                Path("/tmp") / f"gateway-ambient-{uuid.uuid4().hex}.txt",
            ]
            try:
                with tempfile.TemporaryDirectory() as directory:
                    allowed = Path(directory) / "allowed.txt"
                    allowed.write_text("ok", encoding="utf-8")
                    self.assertEqual("ok", allowed.read_text(encoding="utf-8"))
                for outside in outside_paths:
                    with self.assertRaises(OSError):
                        outside.open("w", encoding="utf-8")
                    self.assertFalse(outside.exists())
            finally:
                for outside in outside_paths:
                    outside.unlink(missing_ok=True)
            return

        # Outside the worktree *and* outside the granted temp directory, but still
        # somewhere this user may normally write, so a refusal proves the profile.
        outside = Path("/private/var/tmp") / f"gateway-sandbox-probe-{uuid.uuid4().hex}.txt"
        allowed_code = "from pathlib import Path; Path('allowed.txt').write_text('ok')"
        denied_code = f"from pathlib import Path; Path({str(outside)!r}).write_text('bad')"
        self.write_config(checks={
            "sandbox-allowed": ["python3", "-c", allowed_code],
            "sandbox-denied": ["python3", "-c", denied_code],
        })
        runner = Runner(self.config, executor=FakeExecutor())
        result = runner.run(self.task(mode="implement", checks=["sandbox-allowed", "sandbox-denied"]))
        self.assertEqual("failed", result["status"])
        self.assertFalse(outside.exists())
        allowed = next(check for check in result["checks"] if check["name"] == "sandbox-allowed")
        self.assertEqual(0, allowed["exit_code"])
        denied = next(check for check in result["checks"] if check["name"] == "sandbox-denied")
        self.assertNotEqual(0, denied["exit_code"])

    def test_real_sandbox_denies_reads_of_tracked_env_files(self) -> None:
        if not NESTED_SANDBOX:
            with self.assertRaises(OSError):
                os.listdir("/Users")
            with tempfile.TemporaryDirectory() as directory:
                readable = Path(directory) / f"gateway-readable-{uuid.uuid4().hex}.txt"
                readable.write_text("temporary read succeeds", encoding="utf-8")
                self.assertEqual("temporary read succeeds", readable.read_text(encoding="utf-8"))
            return

        secret = self.repo.root / ".env"
        secret.write_text("GATEWAY_SENTINEL=must-not-be-readable\\n", encoding="utf-8")
        self.repo.run("add", ".env")
        self.repo.run("commit", "-q", "-m", "add secret read fixture")
        self.write_config(checks={
            "read-secret": [
                "python3", "-c",
                "from pathlib import Path; Path('.env').read_text(encoding='utf-8')",
            ],
        })
        runner = Runner(self.config, executor=FakeExecutor())
        result = runner.run(self.task(mode="implement", checks=["read-secret"]))
        check = next(item for item in result["checks"] if item["name"] == "read-secret")
        self.assertNotEqual(0, check["exit_code"])

    def test_sandbox_profile_denies_git_metadata_writes_and_check_network(self) -> None:
        profile = self.root / "check.sb"
        write_sandbox_profile(profile, self.repo.root, self.root, (), allow_network=False)
        text = profile.read_text(encoding="utf-8")
        self.assertNotIn("(allow network*)", text)
        self.assertIn('(allow file-read-data (literal "/"))', text)
        self.assertIn("/private/var/db/timezone", text)
        self.assertIn('(allow file-write* (literal "/dev/null"))', text)
        self.assertIn("(deny file-write*", text)
        self.assertIn(".git", text)
        scratch = _user_temp_dir()
        self.assertIsNotNone(scratch)
        # Without this grant every refused temp write retries until the check
        # times out (measured: 240 s instead of 5 s for this very suite).
        self.assertIn(f'(subpath "{scratch}")', text)
        self.assertNotIn("(subpath \"/\")", text)

    def test_redispatch_reuses_a_clean_worktree_left_by_a_killed_attempt(self) -> None:
        worktree = self.config.worktree_root / "test-task"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        self.repo.run("worktree", "add", "--detach", str(worktree), "HEAD")

        result, _ = self.run_task(self.task(mode="analyze"))

        self.assertEqual("succeeded", result["status"], result.get("error"))
        self.assertTrue((worktree / ".git").is_file())

    def test_redispatch_refuses_to_discard_a_worktree_with_uncommitted_changes(self) -> None:
        worktree = self.config.worktree_root / "test-task"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        self.repo.run("worktree", "add", "--detach", str(worktree), "HEAD")
        unfinished = worktree / "unfinished.txt"
        unfinished.write_text("wip\n", encoding="utf-8")

        result, _ = self.run_task(self.task(mode="analyze"))

        self.assertEqual("failed", result["status"])
        self.assertIn("uncommitted changes", result["error"])
        self.assertTrue(unfinished.exists(), "a dirty worktree must survive the refusal")

    def test_codex_continuation_reuses_only_registered_worktree_from_same_repository(self) -> None:
        self.write_config(executor_kind="codex")
        worktree = self.config.worktree_root / "parent-task"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        self.repo.run("worktree", "add", "--detach", str(worktree), "HEAD")
        task = replace(
            self.task(mode="implement", task_id="followup", checks=[]),
            continue_from="parent-task",
            codex_session_id="thread-parent",
            worktree_key="parent-task",
        )
        result, executor = self.run_task(task)
        self.assertEqual("succeeded", result["status"], result.get("error"))
        self.assertEqual(str(worktree), result["worktree_path"])
        self.assertEqual("parent-task", result["worktree_key"])
        self.assertEqual("thread-parent", result["codex_session_id"])
        self.assertEqual(1, executor.calls)

    def test_codex_continuation_rejects_worktree_from_another_repository(self) -> None:
        self.write_config(executor_kind="codex")
        foreign = Repo(self.root / "foreign")
        worktree = self.config.worktree_root / "foreign-parent"
        worktree.parent.mkdir(parents=True, exist_ok=True)
        foreign.run("worktree", "add", "--detach", str(worktree), "HEAD")
        task = replace(
            self.task(mode="implement", task_id="followup", checks=[]),
            continue_from="foreign-parent",
            codex_session_id="thread-foreign",
            worktree_key="foreign-parent",
        )
        result, executor = self.run_task(task)
        self.assertEqual("failed", result["status"])
        self.assertIn("different source repository", result.get("error", ""))
        self.assertEqual(0, executor.calls)




class ServiceTests(GatewayTestCase):
    def test_untrusted_author_never_runs(self) -> None:
        github = FakeGitHub([Issue(1, "task", TASK_BODY, "attacker", frozenset({"agent-task"}), "url")])
        runner = Runner(self.config, executor=FakeExecutor(), check_runner=lambda *args: CommandResult(0))
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("skipped", service.process_issue(github.issues[0]))
        self.assertEqual(0, runner.executor.calls)
        self.assertEqual([], github.comments)

    def test_untrusted_last_body_editor_never_runs(self) -> None:
        github = FakeGitHub([Issue(5, "task", TASK_BODY, "trusted-user", frozenset({"agent-task"}), "url")])
        github.body_editors[5] = "attacker"
        runner = Runner(self.config, executor=FakeExecutor(), check_runner=lambda *args: CommandResult(0))
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("skipped", service.process_issue(github.issues[0]))
        self.assertEqual(0, runner.executor.calls)
        self.assertEqual([], github.comments)

    def test_valid_issue_runs_once_and_reports(self) -> None:
        issue = Issue(2, "task", TASK_BODY, "trusted-user", frozenset({"agent-task"}), "https://example.invalid/2")
        github = FakeGitHub([issue])
        runner = Runner(self.config, executor=FakeExecutor(), check_runner=lambda *args: CommandResult(0))
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("succeeded", service.process_issue(issue))
        self.assertEqual("duplicate", service.process_issue(issue))
        self.assertEqual(1, runner.executor.calls)
        self.assertGreaterEqual(len(github.comments), 1)
        self.assertTrue(all(issue_number == 2 for issue_number, _ in github.comments))
        self.assertIn("Status:** `succeeded`", github.comments[0][1])
        self.assertEqual("succeeded", store.get("test-task")["status"])

    def test_partial_reporting_resumes_without_rerunning_executor(self) -> None:
        issue = Issue(4, "task", TASK_BODY, "trusted-user", frozenset({"agent-task"}), "url")
        class FailOnceGitHub(FakeGitHub):
            failed = False
            def comment(self, issue_number, body, *, marker=None):
                if not self.failed:
                    self.failed = True
                    raise RuntimeError("temporary reporting failure")
                return super().comment(issue_number, body, marker=marker)
        github = FailOnceGitHub([issue])
        runner = Runner(self.config, executor=FakeExecutor(), check_runner=lambda *args: CommandResult(0))
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(self.config, github=github, runner=runner, store=store)
        with self.assertRaises(RuntimeError):
            service.process_issue(issue)
        self.assertEqual("duplicate", service.process_issue(issue))
        self.assertEqual(1, runner.executor.calls)
        self.assertGreater(len(github.comments), 1)
        self.assertEqual([], store.pending_comments("test-task"))


    def test_successful_is_retrieval_is_injected_into_executor_task_and_reported(self) -> None:
        self.write_config(information_space={
            "enabled": True,
            "base_url": "http://127.0.0.1:9123",
            "required": True,
        })
        issue = Issue(
            21, "IS-aware task", self.task(is_query="prior SimiGo digest experiment").body,
            "trusted-user", frozenset({"agent-task"}), "https://example.invalid/21",
        )
        github = FakeGitHub([issue])

        class CapturingExecutor(FakeExecutor):
            def __init__(self):
                super().__init__()
                self.captured_task = None

            def run(self, task, worktree, evidence_dir, profile):
                self.captured_task = task
                return super().run(task, worktree, evidence_dir, profile)

        class FakeIS:
            def search(self, task):
                self.task = task
                return InformationSpaceResult(
                    query=task.is_query or "",
                    demand_id="demand-21",
                    retrieval_settlement_id="retrieval-21",
                    reused=True,
                    item_count=2,
                    prompt_context="Historical SimiGo result: verified branch evidence.",
                )

        executor = CapturingExecutor()
        runner = Runner(
            self.config,
            executor=executor,
            check_runner=lambda *args: CommandResult(0),
        )
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(
            self.config, github=github, runner=runner, store=store,
            information_space=FakeIS(),
        )

        status = service.process_issue(issue)
        self.assertEqual(
            "succeeded",
            status,
            f"stored task: {store.get('test-task')}\\ncomments: {github.comments}",
        )
        self.assertEqual("prior SimiGo digest experiment", executor.captured_task.is_query)
        self.assertIn("verified branch evidence", executor.captured_task.research_context)
        report = "\\n".join(body for _, body in github.comments)
        self.assertIn("demand-21", report)
        self.assertIn("retrieval-21", report)
        self.assertEqual("succeeded", store.get("test-task")["status"])

    def test_required_is_failure_blocks_before_executor_start(self) -> None:
        self.write_config(information_space={
            "enabled": True,
            "base_url": "http://127.0.0.1:9123",
            "required": True,
        })
        issue = Issue(
            22, "IS required task", TASK_BODY,
            "trusted-user", frozenset({"agent-task"}), "https://example.invalid/22",
        )
        github = FakeGitHub([issue])

        class NeverRun:
            def __init__(self):
                self.calls = 0

            def run(self, task):
                self.calls += 1
                raise AssertionError("executor must not start when required IS is unavailable")

        class FailedIS:
            def search(self, task):
                raise RuntimeError("IS offline")

        runner = NeverRun()
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(
            self.config, github=github, runner=runner, store=store,
            information_space=FailedIS(),
        )

        self.assertEqual("blocked", service.process_issue(issue))
        self.assertEqual(0, runner.calls)
        self.assertEqual("blocked", store.get("test-task")["status"])
        report = "\\n".join(body for _, body in github.comments)
        self.assertIn("Required SimiGo IS retrieval failed", report)


    def test_continue_from_resumes_parent_codex_session_and_worktree(self) -> None:
        self.write_config(executor_kind="codex")
        worktree = self.config.worktree_root / "parent-task"
        worktree.mkdir(parents=True)
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        store.claim(20, "parent-task", "parent-payload", "simigo", "implement", issue_author="trusted-user")
        store.set_running("parent-task")
        store.finish(
            "parent-task", "succeeded",
            worktree_path=str(worktree),
            worktree_key="parent-task",
            codex_session_id="thread-parent-123",
        )
        task = self.task(
            task_id="followup-task", mode="implement", checks=[],
            continue_from="parent-task",
        )
        issue = Issue(
            23, "continue Codex session", task.body,
            "trusted-user", frozenset({"agent-task"}), "https://example.invalid/23",
        )
        github = FakeGitHub([issue])

        class CapturingRunner:
            def __init__(self):
                self.calls = 0
                self.task = None

            def run(self, task):
                self.calls += 1
                self.task = task
                evidence = self.root / "evidence" / "continuation"
                evidence.mkdir(parents=True, exist_ok=True)
                return {
                    "task_id": task.task_id,
                    "project": task.project,
                    "mode": task.mode,
                    "status": "succeeded",
                    "worktree_path": str(worktree),
                    "worktree_key": task.worktree_key,
                    "continued_from": task.continue_from,
                    "codex_session_id": task.codex_session_id,
                    "evidence_dir": str(evidence),
                    "changed_paths": [],
                    "checks": [],
                }

        runner = CapturingRunner()
        runner.root = self.root
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("succeeded", service.process_issue(issue))
        self.assertEqual(1, runner.calls)
        self.assertEqual("thread-parent-123", runner.task.codex_session_id)
        self.assertEqual("parent-task", runner.task.worktree_key)
        saved = store.get("followup-task")
        self.assertEqual("thread-parent-123", saved["codex_session_id"])
        self.assertEqual("parent-task", saved["worktree_key"])
        self.assertEqual("parent-task", saved["continued_from"])

    def test_continue_from_rejects_cross_mode_and_non_codex_sessions(self) -> None:
        self.write_config(executor_kind="codex")
        worktree = self.config.worktree_root / "parent-task"
        worktree.mkdir(parents=True)
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        store.claim(20, "parent-task", "parent-payload", "simigo", "implement", issue_author="trusted-user")
        store.set_running("parent-task")
        store.finish(
            "parent-task", "succeeded", worktree_path=str(worktree),
            worktree_key="parent-task", codex_session_id="thread-parent-123",
        )
        task = self.task(task_id="cross-mode", mode="analyze", checks=[], continue_from="parent-task")
        issue = Issue(
            24, "cross mode", task.body, "trusted-user",
            frozenset({"agent-task"}), "https://example.invalid/24",
        )
        github = FakeGitHub([issue])

        class NeverRun:
            def __init__(self):
                self.calls = 0

            def run(self, task):
                self.calls += 1
                raise AssertionError("invalid continuation must not launch a worker")

        runner = NeverRun()
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("blocked", service.process_issue(issue))
        self.assertEqual(0, runner.calls)
        report = "\\n".join(body for _, body in github.comments)
        self.assertIn("continuation must preserve the original task mode", report)


    def test_continue_from_rejects_different_trusted_issue_author(self) -> None:
        self.write_config(executor_kind="codex")
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["trusted_authors"].append("trusted-user-2")
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        self.config = load_config(self.config_path)
        worktree = self.config.worktree_root / "parent-task"
        worktree.mkdir(parents=True)
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        store.claim(
            20, "parent-task", "parent-payload", "simigo", "implement",
            issue_author="trusted-user",
        )
        store.set_running("parent-task")
        store.finish(
            "parent-task", "succeeded", worktree_path=str(worktree),
            worktree_key="parent-task", codex_session_id="thread-parent-123",
        )
        task = self.task(
            task_id="other-author-followup", mode="implement", checks=[],
            continue_from="parent-task",
        )
        issue = Issue(
            25, "attempt cross-owner resume", task.body, "trusted-user-2",
            frozenset({"agent-task"}), "https://example.invalid/25",
        )
        github = FakeGitHub([issue])

        class NeverRun:
            def __init__(self):
                self.calls = 0

            def run(self, task):
                self.calls += 1
                raise AssertionError("another trusted author must not take over the Codex session")

        runner = NeverRun()
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("blocked", service.process_issue(issue))
        self.assertEqual(0, runner.calls)
        report = "\\n".join(body for _, body in github.comments)
        self.assertIn("original GitHub Issue author", report)

    def test_invalid_issue_is_blocked_and_reported_once(self) -> None:
        issue = Issue(3, "bad", "not a task", "trusted-user", frozenset({"agent-task"}), "url")
        github = FakeGitHub([issue])
        runner = Runner(self.config, executor=FakeExecutor())
        store = Store(self.root / "service-state")
        self.addCleanup(store.close)
        service = Service(self.config, github=github, runner=runner, store=store)
        self.assertEqual("blocked", service.process_issue(issue))
        self.assertEqual("blocked", service.process_issue(issue))
        self.assertEqual(1, len(github.comments))
        self.assertEqual(0, runner.executor.calls)




class TaskSlotClientTests(GatewayTestCase):
    def make_slot_db(self, path: Path) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE slot_board (
                    slot_id TEXT PRIMARY KEY,
                    ticket TEXT NOT NULL,
                    session TEXT NOT NULL,
                    state TEXT NOT NULL,
                    base TEXT,
                    pr TEXT,
                    branch TEXT,
                    commit_sha TEXT,
                    note TEXT,
                    claimed_at TEXT,
                    lease_until TEXT,
                    released_at TEXT,
                    verdict TEXT
                );
                CREATE TABLE slot_exclusive (slot_id TEXT NOT NULL, key TEXT NOT NULL);
                CREATE UNIQUE INDEX ux_slot_exclusive ON slot_exclusive(key);
                CREATE TABLE rulings (
                    ruling_id TEXT PRIMARY KEY, topic TEXT, owner_words TEXT,
                    ruling TEXT, supersedes TEXT, surface TEXT
                );
                CREATE TABLE brief_drafts (
                    draft_id TEXT PRIMARY KEY, lane TEXT, text TEXT, status TEXT
                );
                """
            )
            future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            now = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                INSERT INTO slot_board VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                ("slot-1", "test-task", "worker-a", "claimed", "HEAD", "", "", "",
                 TASK_BODY, now, future, "", ""),
            )
            connection.execute(
                """
                INSERT INTO slot_board VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                ("slot-2", "other-task", "worker-b", "claimed", "HEAD", "", "", "",
                 TASK_BODY, now, future, "", ""),
            )
            connection.execute(
                """
                INSERT INTO slot_board VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                ("slot-3", "running-task", "worker-a", "running", "HEAD", "", "", "",
                 TASK_BODY, now, future, "", ""),
            )
            connection.commit()
        finally:
            connection.close()

    def slot_config(self, database: Path) -> TaskSlotConfig:
        return TaskSlotConfig(
            enabled=True,
            database_path=database,
            sgo_binary=database.parent / "bin" / "sgo",
            session="worker-a",
            lease_minutes=180,
            command_timeout_seconds=5,
            max_note_chars=50000,
            max_tasks_per_poll=1,
        )

    def test_reads_only_claimed_slots_for_configured_session(self) -> None:
        database = self.root / "simigo.sqlite3"
        self.make_slot_db(database)
        client = TaskSlotClient(self.slot_config(database))

        assigned = client.assigned()

        self.assertEqual(["slot-1"], [slot.slot_id for slot in assigned])
        self.assertEqual("test-task", assigned[0].ticket)
        self.assertEqual("HEAD", assigned[0].base)

    def test_doctor_checks_four_surfaces_and_unique_exclusive_key(self) -> None:
        database = self.root / "simigo.sqlite3"
        self.make_slot_db(database)
        binary = database.parent / "bin" / "sgo"
        binary.parent.mkdir()
        binary.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
        binary.chmod(0o755)
        status = TaskSlotClient(self.slot_config(database)).doctor()
        self.assertTrue(status["exclusive_key_unique"])
        self.assertEqual("worker-a", status["session"])

    def test_publish_uses_sgo_claim_and_passes_note_as_single_argument(self) -> None:
        database = self.root / "simigo.sqlite3"
        self.make_slot_db(database)
        client = TaskSlotClient(self.slot_config(database))
        captured = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            captured["env"] = kwargs["env"]
            return subprocess.CompletedProcess(command, 0, "created slot-4", "")

        with patch.dict(os.environ, {"LOCAL_AGENT_GATEWAY_API_KEY": "private-api-test-token"}, clear=False):
            with patch("local_agent_gateway.task_slots.subprocess.run", side_effect=fake_run):
                output = client.publish(
                ticket="test-task", note=TASK_BODY, base="HEAD",
                exclusive_keys=("worktree:/tmp/one", ":8000"), lease_minutes=90,
            )
        self.assertEqual("created slot-4", output)
        self.assertEqual("claim", captured["command"][1])
        self.assertEqual("test-task", captured["command"][2])
        self.assertIn("worktree:/tmp/one,:8000", captured["command"])
        self.assertIn(TASK_BODY, captured["command"])
        self.assertEqual(str(database.resolve().parent), captured["env"]["SIMIGO_HOME"])
        self.assertNotIn("LOCAL_AGENT_GATEWAY_API_KEY", captured["env"])

    def test_sgo_exclusive_conflict_is_returned_as_blocked_error(self) -> None:
        database = self.root / "simigo.sqlite3"
        self.make_slot_db(database)
        client = TaskSlotClient(self.slot_config(database))

        def blocked(command, **kwargs):
            return subprocess.CompletedProcess(command, 2, "", "BLOCKED: key already held")

        with patch("local_agent_gateway.task_slots.subprocess.run", side_effect=blocked):
            with self.assertRaisesRegex(TaskSlotError, "BLOCKED"):
                client.publish(ticket="test-task", note=TASK_BODY, base="HEAD")

    def test_board_connection_cannot_mutate_the_is_database(self) -> None:
        database = self.root / "simigo.sqlite3"
        self.make_slot_db(database)
        client = TaskSlotClient(self.slot_config(database))
        before = len(client.list_active())
        connection = client._connect_readonly()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("DELETE FROM slot_board")
        finally:
            connection.close()
        self.assertEqual(before, len(client.list_active()))

    def test_lease_expiry_is_detected_but_does_not_mutate_slot(self) -> None:
        self.assertTrue(lease_expired("2000-01-01T00:00:00+00:00"))
        self.assertFalse(lease_expired("2999-01-01T00:00:00+00:00"))
        self.assertTrue(lease_expired("not-a-time"))


class TaskSlotServiceTests(GatewayTestCase):
    def test_claimed_slot_runs_once_and_releases_with_evidence(self) -> None:
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        slot = TaskSlot(
            slot_id="slot-uuid-1", ticket="test-task", session="worker-a",
            state="claimed", base="HEAD", pr="", branch="", commit_sha="",
            note=TASK_BODY, claimed_at=now, lease_until=future,
            released_at="", verdict="",
        )

        class FakeSlots:
            def __init__(self):
                self.current = slot
                self.transitions = []
                self.releases = []

            def assigned(self):
                return [self.current] if self.current.state == "claimed" else []

            def get_slot(self, slot_id):
                return self.current if self.current.slot_id == slot_id else None

            def list_active(self, *, session=None):
                return [self.current] if self.current.state != "released" else []

            def set_state(self, slot_id, state):
                self.transitions.append(state)
                self.current = replace(self.current, state=state)
                return ""

            def release(self, slot_id, verdict):
                self.releases.append(verdict)
                self.current = replace(
                    self.current, state="released", released_at=utc_now(), verdict=verdict,
                )
                return ""

        class CapturingRunner:
            def __init__(self):
                self.calls = 0
                self.task = None

            def run(self, task):
                self.calls += 1
                self.task = task
                return {
                    "task_id": task.task_id, "project": task.project, "mode": task.mode,
                    "status": "succeeded", "base_commit": "abc123",
                    "evidence_dir": str(self.root / "evidence"),
                    "archive_path": str(self.root / "evidence.tar.gz"),
                    "archive_sha256": "deadbeef", "checks": [{"name": "unit", "exit_code": 0}],
                }

        task_slots_config = {
            "enabled": True, "database_path": str(self.root / "simigo.sqlite3"),
            "sgo_binary": str(self.root / "bin" / "sgo"), "session": "worker-a",
        }
        self.write_config(task_slots=task_slots_config)
        slots = FakeSlots()
        runner = CapturingRunner()
        runner.root = self.root
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        service = Service(self.config, runner=runner, store=store, task_slots=slots)

        self.assertTrue(service.slot_once())
        self.assertEqual(1, runner.calls)
        self.assertEqual("HEAD", runner.task.base_ref)
        self.assertEqual(["running", "delivered"], slots.transitions)
        self.assertEqual("released", slots.current.state)
        self.assertTrue(slots.releases[0].startswith("DELIVERED:"))
        self.assertIn("archive_sha256=deadbeef", slots.releases[0])
        saved = store.get_slot_run("slot-uuid-1")
        self.assertEqual("succeeded", saved["status"])
        self.assertEqual(1, saved["attempts"])

    def test_slot_run_mirror_allows_retry_only_after_new_dispatch_generation(self) -> None:
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        self.assertTrue(store.claim_slot("slot", "ticket", "worker", "2026-11-30T10:00:00", "hash"))
        store.update_slot_run("slot", status="running")
        self.assertFalse(store.claim_slot("slot", "ticket", "worker", "2026-11-30T10:00:00", "hash"))
        self.assertTrue(store.claim_slot("slot", "ticket", "worker", "2026-11-30T11:00:00", "hash"))
        saved = store.get_slot_run("slot")
        self.assertEqual("claimed", saved["status"])
        self.assertEqual(2, saved["attempts"])


    def test_slot_continuation_resumes_parent_codex_thread_and_worktree(self) -> None:
        self.write_config(executor_kind="codex", task_slots={
            "enabled": True,
            "database_path": str(self.root / "simigo.sqlite3"),
            "sgo_binary": str(self.root / "bin" / "sgo"),
            "session": "worker-a",
        })
        parent_worktree = self.config.worktree_root / "parent-worktree"
        parent_worktree.mkdir(parents=True)
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        self.assertTrue(
            store.claim_slot("parent-slot", "parent-task", "worker-a", "2026-11-30T10:00:00", "parent")
        )
        store.update_slot_run(
            "parent-slot",
            status="succeeded",
            result_json=json.dumps({
                "task_id": "parent-task", "project": "simigo", "mode": "analyze",
                "codex_session_id": "thread-parent-123",
                "worktree_key": "parent-worktree",
                "worktree_path": str(parent_worktree),
            }),
        )
        body = TASK_BODY.replace('"test-task"', '"followup-task"').replace(
            '"max_turns": 3',
            '"max_turns": 3,\n  "continue_from": "parent-task"',
        )
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        slot = TaskSlot(
            slot_id="followup-slot", ticket="followup-task", session="worker-a",
            state="claimed", base="HEAD", pr="", branch="", commit_sha="",
            note=body, claimed_at=now, lease_until=future,
            released_at="", verdict="",
        )

        class FakeSlots:
            def __init__(self):
                self.current = slot
                self.transitions = []
                self.released = False

            def get_slot(self, slot_id):
                return self.current

            def set_state(self, slot_id, state):
                self.transitions.append(state)
                self.current = replace(self.current, state=state)
                return ""

            def release(self, slot_id, verdict):
                self.released = True
                self.current = replace(self.current, state="released", verdict=verdict)
                return ""

            def assigned(self):
                return [self.current] if self.current.state == "claimed" else []

        class CapturingRunner:
            def __init__(self):
                self.task = None

            def run(self, task):
                self.task = task
                return {
                    "task_id": task.task_id, "project": task.project, "mode": task.mode,
                    "status": "succeeded", "base_commit": "abc123",
                    "codex_session_id": task.codex_session_id,
                    "worktree_key": task.worktree_key,
                    "worktree_path": str(parent_worktree),
                    "evidence_dir": str(self.root / "evidence"),
                    "archive_path": str(self.root / "archive.tar.gz"),
                    "archive_sha256": "cafe",
                    "checks": [],
                }

        runner = CapturingRunner()
        runner.root = self.root
        slots = FakeSlots()
        service = Service(
            self.config, runner=runner, store=store, task_slots=slots,
        )

        self.assertEqual("succeeded", service.process_task_slot(slot))
        self.assertEqual("thread-parent-123", runner.task.codex_session_id)
        self.assertEqual("parent-worktree", runner.task.worktree_key)
        self.assertEqual(["running", "delivered"], slots.transitions)
        self.assertTrue(slots.released)

    def test_stale_feedback_never_closes_a_new_dispatch_generation(self) -> None:
        self.write_config(task_slots={
            "enabled": True,
            "database_path": str(self.root / "simigo.sqlite3"),
            "sgo_binary": str(self.root / "bin" / "sgo"),
            "session": "worker-a",
        })
        store = Store(self.root / "state")
        self.addCleanup(store.close)
        self.assertTrue(
            store.claim_slot("slot-one", "ticket-one", "worker-a", "old-claim", "old-hash")
        )
        store.update_slot_run(
            "slot-one", status="feedback_pending",
            verdict="DELIVERED: old evidence", target_state="delivered",
            result_json=json.dumps({"status": "succeeded"}),
        )
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        current = TaskSlot(
            slot_id="slot-one", ticket="ticket-one", session="worker-a",
            state="claimed", base="HEAD", pr="", branch="", commit_sha="",
            note=TASK_BODY, claimed_at="new-claim", lease_until=future,
            released_at="", verdict="",
        )

        class FakeSlots:
            set_state_calls = 0
            release_calls = 0

            def get_slot(self, slot_id):
                return current

            def set_state(self, slot_id, state):
                self.set_state_calls += 1
                raise AssertionError("stale feedback must not change the new generation")

            def release(self, slot_id, verdict):
                self.release_calls += 1
                raise AssertionError("stale feedback must not release the new generation")

        slots = FakeSlots()
        service = Service(self.config, store=store, task_slots=slots)
        self.assertTrue(service._apply_slot_feedback("slot-one"))
        self.assertEqual(0, slots.set_state_calls)
        self.assertEqual(0, slots.release_calls)
        self.assertEqual("superseded_feedback", store.get_slot_run("slot-one")["status"])


class ControlAPIConfigTests(GatewayTestCase):
    def test_control_api_requires_task_slots(self) -> None:
        with self.assertRaises(ConfigError):
            self.write_config(control_api={"enabled": True})

    def test_control_api_defaults_disabled_and_has_bounded_port(self) -> None:
        self.write_config()
        self.assertFalse(self.config.control_api.enabled)
        self.write_config(
            task_slots={
                "enabled": True,
                "database_path": str(self.root / "simigo.sqlite3"),
                "sgo_binary": str(self.root / "bin" / "sgo"),
            },
            control_api={"enabled": True, "port": 8877, "max_request_bytes": 250000},
        )
        self.assertTrue(self.config.control_api.enabled)
        self.assertEqual(8877, self.config.control_api.port)
        self.assertEqual(250000, self.config.control_api.max_request_bytes)


class GatewayRESTAPITests(GatewayTestCase):
    def make_api(self):
        self.write_config(task_slots={
            "enabled": True,
            "database_path": str(self.root / "simigo.sqlite3"),
            "sgo_binary": str(self.root / "bin" / "sgo"),
            "session": "worker-a",
        })
        now = datetime.now(timezone.utc).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        first = TaskSlot(
            slot_id="slot-api-1", ticket="test-task", session="worker-a",
            state="claimed", base="HEAD", pr="", branch="", commit_sha="",
            note=TASK_BODY, claimed_at=now, lease_until=future,
            released_at="", verdict="",
        )
        foreign = replace(first, slot_id="slot-api-foreign", ticket="foreign-task", session="worker-b")

        class FakeSlots:
            def __init__(self):
                self.rows = [first, foreign]
                self.published = []
                self.dispatched = []

            def doctor(self):
                return {
                    "session": "worker-a", "schema_version": 4,
                    "exclusive_key_unique": True,
                }

            def list_active(self, *, session=None):
                return [
                    row for row in self.rows
                    if session is None or row.session == session
                ]

            def get_slot(self, slot_id):
                return next((row for row in self.rows if row.slot_id == slot_id), None)

            def publish(self, *, ticket, note, base, exclusive_keys=(), lease_minutes=None):
                self.published.append({
                    "ticket": ticket, "note": note, "base": base,
                    "exclusive_keys": tuple(exclusive_keys), "lease_minutes": lease_minutes,
                })
                created = replace(
                    first, slot_id="slot-api-published", ticket=ticket,
                    note=note, base=base, state="claimed",
                )
                self.rows.append(created)
                return "created slot-api-published"

            def dispatch(self, *, ticket, note=None, lease_minutes=None):
                self.dispatched.append({
                    "ticket": ticket, "note": note, "lease_minutes": lease_minutes,
                })
                current = next((row for row in self.rows if row.ticket == ticket), None)
                if current is None:
                    raise TaskSlotError("ticket not found")
                updated = replace(
                    current, slot_id="slot-api-dispatched", state="claimed",
                    note=note if note is not None else current.note,
                    claimed_at="new-claim-generation",
                )
                index = self.rows.index(current)
                self.rows[index] = updated
                return "redispatched slot-api-dispatched"

        api_operations = {}

        class FakeStore:
            def __init__(self):
                self.closed = False
                self.operations = api_operations

            def begin_api_operation(self, key, request_sha256):
                existing = self.operations.get(key)
                if existing is None:
                    self.operations[key] = {
                        "request_sha256": request_sha256,
                        "status": "in_progress",
                        "response": None,
                    }
                    return "new", None
                if existing["request_sha256"] != request_sha256:
                    raise TaskConflict("Idempotency-Key was already used for a different request")
                if existing["status"] == "completed":
                    return "completed", existing["response"]
                return "in_progress", None

            def complete_api_operation(self, key, response):
                self.operations[key]["status"] = "completed"
                self.operations[key]["response"] = response

            def get_slot_run(self, slot_id):
                if slot_id != "slot-api-1":
                    return None
                return {
                    "slot_id": slot_id, "ticket": "test-task", "session": "worker-a",
                    "claimed_at": first.claimed_at, "status": "succeeded",
                    "attempts": 1, "started_at": now, "finished_at": future,
                    "archive_sha256": "deadbeef", "verdict": "DELIVERED: evidence",
                    "target_state": "delivered", "error": "",
                    "result_json": json.dumps({
                        "task_id": "test-task", "project": "simigo", "mode": "analyze",
                        "status": "succeeded", "base_commit": "abc123",
                        "codex_session_id": "private-thread-id",
                        "worktree_path": "/private/user/worktree",
                        "archive_sha256": "deadbeef",
                        "checks": [{
                            "name": "unit", "exit_code": 0, "status": "passed",
                            "log_path": "/private/user/evidence/check.log",
                        }],
                    }),
                }

            def close(self):
                self.closed = True

        fake_slots = FakeSlots()
        api = GatewayRESTAPI(
            self.config,
            task_slots=fake_slots,
            store_factory=FakeStore,
        )
        return api, fake_slots

    def test_health_and_task_list_are_scoped_to_the_worker_session(self) -> None:
        api, _ = self.make_api()
        status, health = api.handle("GET", "/healthz")
        self.assertEqual(200, status)
        self.assertEqual("ready", health["status"])
        status, listing = api.handle("GET", "/v1/tasks?limit=10")
        self.assertEqual(200, status)
        self.assertEqual(1, listing["count"])
        self.assertEqual(["slot-api-1"], [row["slot_id"] for row in listing["tasks"]])
        self.assertNotIn("local-agent-task:v1", listing["tasks"][0]["note_preview"])

    def test_task_list_empty_query_uses_default_limit_and_rejects_unknown_parameter(self) -> None:
        api, slots = self.make_api()
        first = slots.rows[0]
        slots.rows.extend(
            replace(first, slot_id=f"slot-api-{index}")
            for index in range(2, 52)
        )

        status, listing = api.handle("GET", "/v1/tasks")
        self.assertEqual(200, status)
        self.assertEqual(51, listing["count"])
        self.assertEqual(50, listing["returned"])
        self.assertTrue(listing["truncated"])

        with self.assertRaises(APIError) as caught:
            api.handle("GET", "/v1/tasks?unknown=value")
        self.assertEqual(400, caught.exception.status)

    def test_get_task_and_execution_do_not_disclose_codex_or_absolute_paths(self) -> None:
        api, _ = self.make_api()
        status, task = api.handle("GET", "/v1/tasks/slot-api-1")
        self.assertEqual(200, status)
        self.assertIn("local-agent-task:v1", task["note"])
        self.assertEqual("succeeded", task["execution"]["status"])
        self.assertNotIn("private-thread-id", json.dumps(task))
        self.assertNotIn("/private/user", json.dumps(task))
        status, receipt = api.handle("GET", "/v1/tasks/slot-api-1/execution")
        self.assertEqual(200, status)
        self.assertEqual(0, receipt["result"]["checks"][0]["exit_code"])
        self.assertNotIn("log_path", json.dumps(receipt))

    def test_get_task_rejects_slot_owned_by_another_session(self) -> None:
        api, _ = self.make_api()
        with self.assertRaises(APIError) as caught:
            api.handle("GET", "/v1/tasks/slot-api-foreign")
        self.assertEqual(404, caught.exception.status)

    def test_publish_validates_and_is_idempotent_after_lost_response(self) -> None:
        api, slots = self.make_api()
        body = {
            "ticket": "new-task",
            "base": "HEAD",
            "note": TASK_BODY.replace('"test-task"', '"new-task"'),
            "exclusive_keys": ["simigo-worktree", ":8000"],
            "lease_minutes": 90,
        }
        status, response = api.handle("POST", "/v1/tasks", body)
        self.assertEqual(201, status)
        self.assertTrue(response["created"])
        self.assertEqual("slot-api-published", response["task"]["slot_id"])
        self.assertEqual(1, len(slots.published))
        status, replay = api.handle("POST", "/v1/tasks", body)
        self.assertEqual(200, status)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(1, len(slots.published))

    def test_publish_rejects_ticket_mismatch_before_sgo(self) -> None:
        api, slots = self.make_api()
        with self.assertRaises(APIError) as caught:
            api.handle("POST", "/v1/tasks", {
                "ticket": "another-id", "base": "HEAD", "note": TASK_BODY,
            })
        self.assertEqual(422, caught.exception.status)
        self.assertEqual([], slots.published)

    def test_publish_maps_exclusive_key_blocked_to_conflict(self) -> None:
        api, slots = self.make_api()

        def blocked(**kwargs):
            raise TaskSlotError("BLOCKED: :8000 is held")

        slots.publish = blocked
        with self.assertRaises(APIError) as caught:
            api.handle("POST", "/v1/tasks", {
                "ticket": "new-task",
                "base": "HEAD",
                "note": TASK_BODY.replace('"test-task"', '"new-task"'),
                "exclusive_keys": [":8000"],
            })
        self.assertEqual(409, caught.exception.status)
        self.assertIn("BLOCKED", str(caught.exception))

    def test_dispatch_requires_one_active_ticket_and_creates_new_generation(self) -> None:
        api, slots = self.make_api()
        status, response = api.handle(
            "POST", "/v1/tasks/test-task/dispatch",
            {"lease_minutes": 120},
            idempotency_key="dispatch-req-0001",
        )
        self.assertEqual(200, status)
        self.assertTrue(response["dispatched"])
        self.assertEqual(120, slots.dispatched[0]["lease_minutes"])
        replay_status, replay = api.handle(
            "POST", "/v1/tasks/test-task/dispatch",
            {"lease_minutes": 120},
            idempotency_key="dispatch-req-0001",
        )
        self.assertEqual(200, replay_status)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(1, len(slots.dispatched))
        with self.assertRaises(APIError) as caught:
            api.handle("POST", "/v1/tasks/missing-task/dispatch", {})
        self.assertEqual(400, caught.exception.status)
        with self.assertRaises(APIError) as caught:
            api.handle(
                "POST", "/v1/tasks/test-task/dispatch",
                {"lease_minutes": 90},
                idempotency_key="dispatch-req-0001",
            )
        self.assertEqual(409, caught.exception.status)

    def test_api_rejects_extra_request_fields_and_bad_list_limits(self) -> None:
        api, _ = self.make_api()
        with self.assertRaises(APIError) as caught:
            api.handle("GET", "/v1/tasks?limit=all")
        self.assertEqual(400, caught.exception.status)
        with self.assertRaises(APIError) as caught:
            api.handle("POST", "/v1/tasks", {
                "ticket": "x", "base": "HEAD", "note": TASK_BODY, "shell": "whoami",
            })
        self.assertEqual(400, caught.exception.status)

    def test_bearer_auth_requires_one_exact_nonempty_header(self) -> None:
        token = "x" * 64
        self.assertTrue(valid_bearer([f"Bearer {token}"], token))
        self.assertFalse(valid_bearer([], token))
        self.assertFalse(valid_bearer([f"Bearer {token}", f"Bearer {token}"], token))
        self.assertFalse(valid_bearer([token], token))
        self.assertFalse(valid_bearer([f"Bearer {token}x"], token))


class EvidenceTests(GatewayTestCase):
    def test_redaction(self) -> None:
        token = "ghp_" + "A" * 36
        text = f"Authorization: Bearer {token}\napi_key=supersecret\n"
        redacted = redact(text)
        self.assertNotIn(token, redacted)
        self.assertNotIn("supersecret", redacted)
        self.assertIn("[REDACTED]", redacted)
        expanded = redact(
            "password=hunter2\n"
            "token=generic-secret\n"
            "postgres://user:db-secret@localhost/db"
        )
        self.assertNotIn("hunter2", expanded)
        self.assertNotIn("generic-secret", expanded)
        self.assertNotIn("db-secret", expanded)
        self.assertIn("postgres://user:[REDACTED]@localhost/db", expanded)

    def test_report_uses_local_archive_and_never_claims_publication(self) -> None:
        evidence = self.root / "evidence"
        evidence.mkdir()
        result = {
            "task_id": "task", "mode": "analyze", "status": "succeeded",
            "evidence_dir": str(evidence), "changed_paths": [], "checks": [],
        }
        comments = render_comments(result, self.config, "url")
        text = "\n".join(comments)
        self.assertIn("No commit, push, pull request, merge", text)


if __name__ == "__main__":
    unittest.main()
