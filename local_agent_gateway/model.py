from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any


class ConfigError(ValueError):
    pass


class TaskError(ValueError):
    pass


TASK_MARKER = re.compile(
    r"<!--\s*local-agent-task:v1\s*\n(.*?)\n-->", re.DOTALL
)
TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}\Z")
CHECK_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}\Z")
GITHUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?\Z")
MANDATORY_FORBIDDEN = (
    ".git", ".git/**", ".github/workflows/**", ".env", ".env.*", "**/.env", "**/.env.*",
    "**/*.pem", "**/*.key", "**/.ssh/**",
)
TASK_REQUIRED_KEYS = frozenset({"task_id", "project", "mode", "acceptance", "checks", "max_turns"})
TASK_OPTIONAL_KEYS = frozenset({"is_query", "continue_from"})


def expanded_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def absolute_path(value: str) -> Path:
    return Path(value).expanduser().absolute()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _paths_overlap(left: Path, right: Path) -> bool:
    return _is_within(left, right) or _is_within(right, left)


@dataclass(frozen=True)
class ProjectConfig:
    repository: Path
    base_ref: str
    fetch_remote: str | None
    fetch_ref: str | None
    forbidden_paths: tuple[str, ...]
    checks: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class ExecutorConfig:
    kind: str
    binary: Path
    config_dir: Path
    read_allowlist: tuple[Path, ...]
    network: bool = False


@dataclass(frozen=True)
class InformationSpaceConfig:
    enabled: bool
    base_url: str | None
    required: bool
    timeout_seconds: int
    max_items: int
    max_chars: int
    max_query_chars: int


@dataclass(frozen=True)
class TaskSlotConfig:
    enabled: bool
    database_path: Path
    sgo_binary: Path
    session: str
    lease_minutes: int
    command_timeout_seconds: int
    max_note_chars: int
    max_tasks_per_poll: int


@dataclass(frozen=True)
class ControlAPIConfig:
    enabled: bool
    port: int
    max_request_bytes: int


@dataclass(frozen=True)
class GatewayConfig:
    github_repo: str
    github_label: str
    trusted_authors: frozenset[str]
    state_dir: Path
    worktree_root: Path
    evidence_root: Path
    poll_seconds: int
    task_timeout_seconds: int
    check_timeout_seconds: int
    default_max_turns: int
    max_comment_chars: int
    max_comment_chunks: int
    include_diff: bool
    projects: dict[str, ProjectConfig]
    executor: ExecutorConfig
    information_space: InformationSpaceConfig
    task_slots: TaskSlotConfig
    control_api: ControlAPIConfig


@dataclass(frozen=True)
class Task:
    task_id: str
    project: str
    mode: str
    acceptance: tuple[str, ...]
    checks: tuple[str, ...]
    max_turns: int
    prompt: str
    body: str
    is_query: str | None = None
    continue_from: str | None = None
    research_context: str = ""
    codex_session_id: str | None = None
    worktree_key: str | None = None
    base_ref: str | None = None

    @property
    def payload_sha256_input(self) -> str:
        return json.dumps(
            {
                "task_id": self.task_id,
                "project": self.project,
                "mode": self.mode,
                "acceptance": self.acceptance,
                "checks": self.checks,
                "max_turns": self.max_turns,
                "prompt": self.prompt,
                "is_query": self.is_query,
                "continue_from": self.continue_from,
                "base_ref": self.base_ref,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be an object")
    return value


def _string(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ConfigError(f"{label} must be a non-empty string")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ConfigError(f"{label} contains an invalid control character")
    return value


def _integer(value: Any, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{label} must be an integer from {low} to {high}")
    return value


def _boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{label} must be a boolean")
    return value


def _string_list(value: Any, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ConfigError(f"{label} must be a {'possibly empty' if allow_empty else 'non-empty'} list")
    items = tuple(_string(item, f"{label}[{index}]") for index, item in enumerate(value))
    if len(set(items)) != len(items):
        raise ConfigError(f"{label} contains duplicates")
    return items


def load_config(path: Path) -> GatewayConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigError(f"cannot read config {path}: {error}") from error
    root = _object(raw, "config")
    allowed = {
        "github_repo", "github_label", "trusted_authors", "state_dir", "worktree_root",
        "evidence_root", "poll_seconds", "task_timeout_seconds", "check_timeout_seconds",
        "default_max_turns", "max_comment_chars", "max_comment_chunks", "include_diff",
        "projects", "executor", "information_space", "task_slots", "control_api",
    }
    unknown = set(root) - allowed
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")

    projects_raw = _object(root.get("projects"), "projects")
    if not projects_raw:
        raise ConfigError("projects must not be empty")
    projects: dict[str, ProjectConfig] = {}
    for name, value in projects_raw.items():
        if not CHECK_NAME.fullmatch(name):
            raise ConfigError(f"invalid project name: {name}")
        item = _object(value, f"projects.{name}")
        project_keys = {
            "repository", "base_ref", "fetch_remote", "fetch_ref", "forbidden_paths", "checks",
        }
        unknown_project = set(item) - project_keys
        if unknown_project:
            raise ConfigError(f"unknown projects.{name} keys: {sorted(unknown_project)}")
        checks_raw = _object(item.get("checks", {}), f"projects.{name}.checks")
        checks: dict[str, tuple[str, ...]] = {}
        for check_name, argv in checks_raw.items():
            if not CHECK_NAME.fullmatch(check_name):
                raise ConfigError(f"invalid check name: {check_name}")
            if not isinstance(argv, list) or not argv:
                raise ConfigError(f"check {check_name} must be a non-empty argv array")
            checks[check_name] = tuple(_string(arg, f"check {check_name} argv") for arg in argv)
        fetch_remote = item.get("fetch_remote")
        fetch_ref = item.get("fetch_ref")
        if (fetch_remote is None) != (fetch_ref is None):
            raise ConfigError(f"projects.{name} fetch_remote and fetch_ref must be set together")
        configured_forbidden = _string_list(
            item.get("forbidden_paths", []),
            f"projects.{name}.forbidden_paths", allow_empty=True,
        )
        if any(pattern.startswith("/") or ".." in PurePosixPath(pattern).parts
               for pattern in configured_forbidden):
            raise ConfigError(f"projects.{name}.forbidden_paths contains an unsafe pattern")
        projects[name] = ProjectConfig(
            repository=expanded_path(_string(item.get("repository"), f"projects.{name}.repository")),
            base_ref=_string(item.get("base_ref"), f"projects.{name}.base_ref"),
            fetch_remote=None if fetch_remote is None else _string(fetch_remote, "fetch_remote"),
            fetch_ref=None if fetch_ref is None else _string(fetch_ref, "fetch_ref"),
            forbidden_paths=tuple(dict.fromkeys((*MANDATORY_FORBIDDEN, *configured_forbidden))),
            checks=checks,
        )

    executor_raw = _object(root.get("executor"), "executor")
    executor_keys = {"kind", "binary", "config_dir", "read_allowlist", "network"}
    unknown_executor = set(executor_raw) - executor_keys
    if unknown_executor:
        raise ConfigError(f"unknown executor keys: {sorted(unknown_executor)}")
    executor = ExecutorConfig(
        kind=_string(executor_raw.get("kind"), "executor.kind"),
        binary=absolute_path(_string(executor_raw.get("binary"), "executor.binary")),
        config_dir=expanded_path(_string(executor_raw.get("config_dir"), "executor.config_dir")),
        read_allowlist=tuple(
            expanded_path(value)
            for value in _string_list(
                executor_raw.get("read_allowlist", ["/System", "/usr", "/Library", "/private/etc", "/dev"]),
                "executor.read_allowlist",
            )
        ),
        network=_boolean(executor_raw.get("network", False), "executor.network"),
    )
    if executor.kind not in {"qoder", "codex"}:
        raise ConfigError("executor.kind must be qoder or codex")

    information_space_raw = _object(root.get("information_space", {}), "information_space")
    information_space_keys = {
        "enabled", "base_url", "required", "timeout_seconds",
        "max_items", "max_chars", "max_query_chars",
    }
    unknown_information_space = set(information_space_raw) - information_space_keys
    if unknown_information_space:
        raise ConfigError(
            f"unknown information_space keys: {', '.join(sorted(unknown_information_space))}"
        )
    is_enabled = information_space_raw.get("enabled", False)
    is_required = information_space_raw.get("required", False)
    if not isinstance(is_enabled, bool) or not isinstance(is_required, bool):
        raise ConfigError("information_space.enabled and required must be booleans")
    is_base_url = information_space_raw.get("base_url")
    if is_base_url is not None:
        is_base_url = _string(is_base_url, "information_space.base_url")
    if is_enabled and is_base_url is None:
        raise ConfigError("information_space.base_url is required when enabled")
    information_space = InformationSpaceConfig(
        enabled=is_enabled,
        base_url=is_base_url,
        required=is_required,
        timeout_seconds=_integer(
            information_space_raw.get("timeout_seconds", 8),
            "information_space.timeout_seconds", 1, 60,
        ),
        max_items=_integer(
            information_space_raw.get("max_items", 8),
            "information_space.max_items", 1, 25,
        ),
        max_chars=_integer(
            information_space_raw.get("max_chars", 12000),
            "information_space.max_chars", 1000, 30000,
        ),
        max_query_chars=_integer(
            information_space_raw.get("max_query_chars", 2000),
            "information_space.max_query_chars", 64, 4000,
        ),
    )


    task_slots_raw = _object(root.get("task_slots", {}), "task_slots")
    task_slot_keys = {
        "enabled", "database_path", "sgo_binary", "session", "lease_minutes",
        "command_timeout_seconds", "max_note_chars", "max_tasks_per_poll",
    }
    unknown_task_slots = set(task_slots_raw) - task_slot_keys
    if unknown_task_slots:
        raise ConfigError(f"unknown task_slots keys: {', '.join(sorted(unknown_task_slots))}")
    slots_enabled = task_slots_raw.get("enabled", False)
    if not isinstance(slots_enabled, bool):
        raise ConfigError("task_slots.enabled must be a boolean")
    database_path = absolute_path(_string(
        task_slots_raw.get("database_path", str(Path.home() / ".simigo" / "simigo.sqlite3")),
        "task_slots.database_path",
    ))
    sgo_binary = absolute_path(_string(
        task_slots_raw.get("sgo_binary", str(database_path.parent / "bin" / "sgo")),
        "task_slots.sgo_binary",
    ))
    task_slots = TaskSlotConfig(
        enabled=slots_enabled,
        database_path=database_path,
        sgo_binary=sgo_binary,
        session=_string(task_slots_raw.get("session", "local-agent-gateway"), "task_slots.session"),
        lease_minutes=_integer(task_slots_raw.get("lease_minutes", 180), "task_slots.lease_minutes", 1, 10080),
        command_timeout_seconds=_integer(
            task_slots_raw.get("command_timeout_seconds", 30),
            "task_slots.command_timeout_seconds", 1, 300,
        ),
        max_note_chars=_integer(
            task_slots_raw.get("max_note_chars", 50000),
            "task_slots.max_note_chars", 1000, 50000,
        ),
        max_tasks_per_poll=_integer(
            task_slots_raw.get("max_tasks_per_poll", 1),
            "task_slots.max_tasks_per_poll", 1, 20,
        ),
    )

    control_api_raw = _object(root.get("control_api", {}), "control_api")
    control_api_keys = {"enabled", "port", "max_request_bytes"}
    unknown_control_api = set(control_api_raw) - control_api_keys
    if unknown_control_api:
        raise ConfigError(f"unknown control_api keys: {', '.join(sorted(unknown_control_api))}")
    control_api_enabled = control_api_raw.get("enabled", False)
    if not isinstance(control_api_enabled, bool):
        raise ConfigError("control_api.enabled must be a boolean")
    control_api = ControlAPIConfig(
        enabled=control_api_enabled,
        port=_integer(control_api_raw.get("port", 8765), "control_api.port", 1024, 65535),
        max_request_bytes=_integer(
            control_api_raw.get("max_request_bytes", 1_000_000),
            "control_api.max_request_bytes", 1024, 2_000_000,
        ),
    )
    if control_api.enabled and not task_slots.enabled:
        raise ConfigError("control_api.enabled requires task_slots.enabled=true")

    include_diff = root.get("include_diff", False)
    if not isinstance(include_diff, bool):
        raise ConfigError("include_diff must be a boolean")
    authors = _string_list(root.get("trusted_authors"), "trusted_authors")
    if any(not GITHUB_LOGIN.fullmatch(author) for author in authors):
        raise ConfigError("trusted_authors contains an invalid GitHub login")
    github_repo = _string(root.get("github_repo"), "github_repo")
    if not GITHUB_REPO.fullmatch(github_repo):
        raise ConfigError("github_repo must have the form owner/repository")
    state_dir = expanded_path(_string(root.get("state_dir"), "state_dir"))
    worktree_root = expanded_path(_string(root.get("worktree_root"), "worktree_root"))
    evidence_root = expanded_path(_string(root.get("evidence_root"), "evidence_root"))
    if _paths_overlap(worktree_root, evidence_root):
        raise ConfigError("worktree_root and evidence_root must not overlap")
    for project in projects.values():
        for managed in (state_dir, worktree_root, evidence_root):
            if _paths_overlap(project.repository, managed):
                raise ConfigError("managed gateway directories must be outside project repositories")
        for allowed in executor.read_allowlist:
            if _is_within(project.repository, allowed) or _is_within(executor.config_dir, allowed):
                raise ConfigError("executor.read_allowlist exposes a project or credential directory")
    return GatewayConfig(
        github_repo=github_repo,
        github_label=_string(root.get("github_label"), "github_label"),
        trusted_authors=frozenset(author.lower() for author in authors),
        state_dir=state_dir,
        worktree_root=worktree_root,
        evidence_root=evidence_root,
        poll_seconds=_integer(root.get("poll_seconds", 30), "poll_seconds", 5, 3600),
        task_timeout_seconds=_integer(root.get("task_timeout_seconds", 1800), "task_timeout_seconds", 30, 21600),
        check_timeout_seconds=_integer(root.get("check_timeout_seconds", 600), "check_timeout_seconds", 1, 7200),
        default_max_turns=_integer(root.get("default_max_turns", 20), "default_max_turns", 1, 50),
        max_comment_chars=_integer(root.get("max_comment_chars", 50000), "max_comment_chars", 1000, 60000),
        max_comment_chunks=_integer(root.get("max_comment_chunks", 3), "max_comment_chunks", 1, 10),
        include_diff=include_diff,
        projects=projects,
        executor=executor,
        information_space=information_space,
        task_slots=task_slots,
        control_api=control_api,
    )


def parse_task(body: str, config: GatewayConfig) -> Task:
    try:
        return _parse_task(body, config)
    except ConfigError as error:
        raise TaskError(str(error)) from error


def _parse_task(body: str, config: GatewayConfig) -> Task:
    if not isinstance(body, str) or len(body) > 100_000:
        raise TaskError("issue body must be text of at most 100000 characters")
    matches = list(TASK_MARKER.finditer(body))
    if len(matches) != 1:
        raise TaskError("issue body must contain exactly one local-agent-task:v1 block")
    match = matches[0]
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as error:
        raise TaskError(f"task block is not valid JSON: {error.msg}") from error
    payload = _object(payload, "task")
    unknown = set(payload) - TASK_REQUIRED_KEYS - TASK_OPTIONAL_KEYS
    missing = TASK_REQUIRED_KEYS - set(payload)
    if unknown or missing:
        raise TaskError(f"task keys invalid; missing={sorted(missing)}, unknown={sorted(unknown)}")

    task_id = _string(payload["task_id"], "task_id")
    if not TASK_ID.fullmatch(task_id):
        raise TaskError("task_id must be 1-80 safe characters: letters, digits, dot, underscore, hyphen")
    project = _string(payload["project"], "project")
    if project not in config.projects:
        raise TaskError(f"project is not authorized: {project}")
    mode = _string(payload["mode"], "mode")
    if mode not in {"analyze", "implement"}:
        raise TaskError("mode must be analyze or implement")

    acceptance_raw = payload["acceptance"]
    if not isinstance(acceptance_raw, list) or not 1 <= len(acceptance_raw) <= 10:
        raise TaskError("acceptance must contain 1-10 items")
    acceptance = tuple(
        _string(item, f"acceptance[{index}]") for index, item in enumerate(acceptance_raw)
    )
    if any(len(item) > 2000 for item in acceptance):
        raise TaskError("acceptance items must be at most 2000 characters")
    if len(set(acceptance)) != len(acceptance):
        raise TaskError("acceptance contains duplicates")

    checks_raw = payload["checks"]
    if not isinstance(checks_raw, list) or len(checks_raw) > 10:
        raise TaskError("checks must be a list of at most 10 items")
    checks = tuple(_string(item, "check") for item in checks_raw)
    if len(set(checks)) != len(checks):
        raise TaskError("checks contains duplicates")
    allowed_checks = set(config.projects[project].checks) | {"diff-check"}
    for check in checks:
        if not CHECK_NAME.fullmatch(check) or check not in allowed_checks:
            raise TaskError(f"check is not predefined for {project}: {check}")

    max_turns = payload["max_turns"]
    if isinstance(max_turns, bool) or not isinstance(max_turns, int) or not 1 <= max_turns <= 50:
        raise TaskError("max_turns must be an integer from 1 to 50")
    prompt = (body[:match.start()] + body[match.end():]).strip()
    if not prompt or len(prompt) > 50_000:
        raise TaskError("task instructions must be 1-50000 characters")
    is_query = payload.get("is_query")
    if is_query is not None:
        is_query = _string(is_query, "is_query")
        if len(is_query) > 4_000:
            raise TaskError("is_query must be at most 4000 characters")
    continue_from = payload.get("continue_from")
    if continue_from is not None:
        continue_from = _string(continue_from, "continue_from")
        if not TASK_ID.fullmatch(continue_from) or continue_from == task_id:
            raise TaskError("continue_from must identify a different valid task_id")
    return Task(
        task_id=task_id,
        project=project,
        mode=mode,
        acceptance=acceptance,
        checks=checks,
        max_turns=max_turns,
        prompt=prompt,
        body=body,
        is_query=is_query,
        continue_from=continue_from,
    )


def normalize_repo_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value:
        raise TaskError("repository path is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise TaskError(f"repository path escapes the worktree: {value}")
    return value


def forbidden_path(path: str, patterns: tuple[str, ...]) -> bool:
    normalized = normalize_repo_path(path)
    return any(fnmatch.fnmatchcase(normalized, pattern) for pattern in patterns)
