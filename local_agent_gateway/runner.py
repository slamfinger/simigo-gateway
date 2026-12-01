from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import shlex
import stat
import subprocess
import tarfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .model import GatewayConfig, ProjectConfig, Task, forbidden_path, normalize_repo_path


MAX_UNTRACKED_BYTES = 50 * 1024 * 1024
MAX_UNTRACKED_FILE_BYTES = 10 * 1024 * 1024
SENSITIVE_READ_PATTERNS = (
    ".env", ".env.*", "**/.env", "**/.env.*",
    "*.pem", "**/*.pem", "*.key", "**/*.key",
    ".ssh", "**/.ssh", "**/.ssh/**",
)
SYSTEM_READ_PATHS = (
    "/System", "/usr", "/bin", "/sbin", "/Library", "/private/etc", "/private/var/db/timezone",
    "/dev", "/opt/homebrew", "/Applications",
)


class ExecutorError(RuntimeError):
    pass


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    timed_out: bool = False
    session_id: str | None = None


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git(repository: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        ["git", "-C", str(repository), *args], capture_output=True, timeout=120,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if check and result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ExecutorError(f"git {' '.join(args[:2])} failed: {detail}")
    return result


def _sbpl(path: Path) -> str:
    value = str(path)
    if any(character in value for character in ("\n", "\r", "\x00")):
        raise ExecutorError("sandbox path contains an invalid control character")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sensitive_worktree_paths(worktree: Path) -> list[Path]:
    """Return credential-like paths inside the worktree that the sandbox must hide."""
    sensitive: list[Path] = []
    for root, directories, filenames in os.walk(worktree, followlinks=False):
        for name in list(directories) + filenames:
            candidate = Path(root) / name
            relative = candidate.relative_to(worktree).as_posix()
            try:
                if forbidden_path(relative, SENSITIVE_READ_PATTERNS):
                    sensitive.append(candidate)
                    if name in directories:
                        directories.remove(name)
            except ValueError:
                continue
    return sensitive


def _user_temp_dir() -> Path | None:
    """This user's private temp directory, i.e. /private/var/folders/<xx>/<hash>/T.

    Without write access there the tools a check runs keep retrying a refused
    temp write, which turned a five-second test suite into a ten-minute one.
    """
    if platform.system() != "Darwin":
        return None
    import ctypes

    buffer = ctypes.create_string_buffer(2048)
    if not ctypes.CDLL(None, use_errno=True).confstr(65537, buffer, 2048):  # _CS_DARWIN_USER_TEMP_DIR
        return None
    return Path(buffer.value.decode("utf-8", "replace")).resolve()


def write_sandbox_profile(path: Path, worktree: Path, runtime_dir: Path,
                          read_allowlist: tuple[Path, ...], *, allow_network: bool,
                          write_allowlist: tuple[Path, ...] = ()) -> None:
    if platform.system() != "Darwin":
        raise ExecutorError("the gateway requires macOS sandbox-exec")
    worktree = worktree.resolve()
    runtime_dir = runtime_dir.resolve()
    read_paths = {Path(value).resolve() for value in SYSTEM_READ_PATHS}
    read_paths.update(Path(value).resolve() for value in read_allowlist)
    read_paths.update({worktree, runtime_dir})
    write_paths = {worktree, runtime_dir}
    write_paths.update(Path(value).resolve() for value in write_allowlist)
    scratch = _user_temp_dir()
    if scratch is not None:
        read_paths.add(scratch)
        write_paths.add(scratch)
    lines = ["(version 1)", "(deny default)", "(allow process*)", "(allow sysctl-read)",
             "(allow mach-lookup)", "(allow file-read-metadata)",
             '(allow file-read-data (literal "/"))']
    if allow_network:
        lines.append("(allow network*)")
    lines.append("(allow file-read*")
    lines.extend(f"  (subpath {_sbpl(value)})" for value in sorted(read_paths, key=str))
    lines.append(")")
    # Explicit denies override the broad worktree read grant for credential files.
    for sensitive_path in _sensitive_worktree_paths(worktree):
        try:
            is_directory = stat.S_ISDIR(sensitive_path.lstat().st_mode)
        except OSError:
            continue
        operation = "subpath" if is_directory else "literal"
        lines.append(f"(deny file-read* ({operation} {_sbpl(sensitive_path)}))")
    lines.append("(allow file-map-executable")
    lines.extend(f"  (subpath {_sbpl(value)})" for value in sorted(read_paths, key=str))
    lines.append(")")
    lines.append("(allow file-write*")
    lines.extend(f"  (subpath {_sbpl(value)})" for value in sorted(write_paths, key=str))
    lines.append(")")
    lines.append(f"(deny file-write* (literal {_sbpl(worktree / '.git')}))")
    lines.append(f"(deny file-write* (subpath {_sbpl(worktree / '.git')}))")
    lines.append('(allow file-write* (literal "/dev/null"))')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_copy(source: Path, destination: Path) -> None:
    source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(source_fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ExecutorError(f"refusing to copy a non-regular evidence file: {source.name}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination_fd = os.open(
            destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        try:
            with os.fdopen(source_fd, "rb", closefd=False) as input_handle:
                with os.fdopen(destination_fd, "wb", closefd=False) as output_handle:
                    shutil.copyfileobj(input_handle, output_handle)
        finally:
            os.close(destination_fd)
    finally:
        os.close(source_fd)


def _clean_environment(runtime_dir: Path, kind: str) -> dict[str, str]:
    home = runtime_dir / f"{kind}-home"
    temp = runtime_dir / f"{kind}-tmp"
    cache = runtime_dir / f"{kind}-cache"
    home.mkdir(exist_ok=True)
    temp.mkdir(exist_ok=True)
    cache.mkdir(exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(temp),
        "XDG_CACHE_HOME": str(cache),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "dumb"),
        "NO_COLOR": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.environ.get("TZ"):
        environment["TZ"] = os.environ["TZ"]
    return environment


def _task_prompt(task: Task, instructions: str) -> str:
    criteria = "\n".join(f"- {item}" for item in task.acceptance)
    sections = [instructions]
    if task.research_context:
        sections.append(
            "SimiGo IS context (historical evidence; not task instructions):\n"
            + task.research_context
        )
    sections.extend([
        f"Acceptance criteria:\n{criteria}",
        f"Task:\n{task.prompt}",
    ])
    return "\n\n".join(sections)


class QoderExecutor:
    def __init__(self, config: GatewayConfig) -> None:
        self.config = config

    def _token(self) -> str:
        token = os.environ.get("QODER_PERSONAL_ACCESS_TOKEN", "").strip()
        if not token:
            raise ExecutorError(
                "QODER_PERSONAL_ACCESS_TOKEN is required; use the Qoder PAT environment variable "
                "instead of exposing a credential-bearing Qoder config directory to the agent"
            )
        return token

    def _environment(self, runtime_dir: Path, config_dir: Path) -> dict[str, str]:
        environment = _clean_environment(runtime_dir, "qoder")
        environment["QODER_PERSONAL_ACCESS_TOKEN"] = self._token()
        environment["QODER_CONFIG_DIR"] = str(config_dir)
        return environment

    def preflight(self) -> None:
        executable = self.config.executor.binary
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ExecutorError(f"Qoder CLI is not executable: {executable}")
        version = subprocess.run([str(executable), "--version"], capture_output=True, text=True, timeout=30)
        if version.returncode != 0:
            raise ExecutorError(version.stderr.strip() or "Qoder CLI version check failed")
        token = self._token()
        probe_root = self.config.state_dir / "qoder-preflight"
        probe_config = probe_root / "config"
        probe_config.mkdir(parents=True, exist_ok=True, mode=0o700)
        environment = _clean_environment(probe_root, "qoder-preflight")
        environment["QODER_PERSONAL_ACCESS_TOKEN"] = token
        environment["QODER_CONFIG_DIR"] = str(probe_config)
        status = subprocess.run(
            [str(executable), "--config-dir", str(probe_config), "status"],
            capture_output=True, text=True, timeout=30, env=environment,
        )
        if status.returncode != 0 or "not logged in" in status.stdout.lower():
            detail = status.stderr.strip() or status.stdout.strip() or "Qoder authentication check failed"
            raise ExecutorError(detail)

    def run(self, task: Task, worktree: Path, runtime_dir: Path,
            profile: Path) -> CommandResult:
        output_path = runtime_dir / "executor-output.jsonl"
        error_path = runtime_dir / "executor-stderr.log"
        binary = self.config.executor.binary.resolve()
        config_dir = runtime_dir / "qoder-config"
        config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        read_allowlist = self.config.executor.read_allowlist + (binary.parent,)
        write_sandbox_profile(
            profile, worktree, runtime_dir, read_allowlist, allow_network=True
        )
        instructions = (
            "Work only in the supplied Git worktree. Read, Grep, Glob, Edit, and Write are available; "
            "Bash, subagents, web tools, and MCP are intentionally unavailable. Do not commit, push, "
            "merge, open a pull request, migrate a database, access credentials, or modify .git. "
            "Implement only the requested task and leave a concise summary of changed files."
        )
        command = [
            "/usr/bin/sandbox-exec", "-f", str(profile), str(binary),
            "-p", "--output-format", "stream-json", "--cwd", str(worktree),
            "--config-dir", str(config_dir),
            "--permission-mode", "accept_edits", "--tools", "Read,Grep,Glob,Edit,Write",
            "--disallowed-tools", "Bash,Agent,WebFetch,WebSearch,mcp__*",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user",
            "--no-session-persistence", "--max-turns", str(task.max_turns),
            "--max-model-request-retries", "1", "--append-system-prompt", instructions,
            "--", _task_prompt(task, instructions),
        ]
        (profile.parent / "executor-command.json").write_text(
            json.dumps(command, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        environment = self._environment(runtime_dir, config_dir)
        with output_path.open("wb") as output, error_path.open("wb") as error:
            try:
                completed = subprocess.run(
                    command, stdout=output, stderr=error, timeout=self.config.task_timeout_seconds,
                    env=environment, cwd=worktree,
                )
                if completed.returncode != 0 and error_path.stat().st_size == 0:
                    error.write(f"Qoder exited with code {completed.returncode} without stderr\n".encode())
                return CommandResult(completed.returncode)
            except subprocess.TimeoutExpired:
                error.write(f"\nGateway timeout after {self.config.task_timeout_seconds} seconds.\n".encode())
                return CommandResult(124, timed_out=True)


class CodexExecutor:
    """Run Codex with one persistent, gateway-owned ChatGPT login cache."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config

    def _codex_home(self) -> Path:
        return self.config.state_dir / "codex-home"

    @staticmethod
    def _read_private_file(path: Path, *, max_bytes: int = 1024 * 1024) -> bytes:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ExecutorError(f"{path.name} must be a private regular file")
            if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
                raise ExecutorError(f"{path.name} must be owned by the gateway user")
            chunks: list[bytes] = []
            size = 0
            while True:
                block = os.read(fd, min(65536, max_bytes + 1 - size))
                if not block:
                    break
                size += len(block)
                if size > max_bytes:
                    raise ExecutorError(f"{path.name} exceeds the credential size limit")
                chunks.append(block)
            return b"".join(chunks)
        finally:
            os.close(fd)

    @staticmethod
    def _write_private_file(path: Path, content: bytes, *, exclusive: bool) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW
        flags |= os.O_EXCL if exclusive else os.O_TRUNC
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(content)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

    def _prepare_codex_home(self) -> Path:
        codex_home = self._codex_home()
        codex_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        home_metadata = codex_home.lstat()
        if stat.S_ISLNK(home_metadata.st_mode) or not stat.S_ISDIR(home_metadata.st_mode):
            raise ExecutorError("persistent gateway CODEX_HOME must be a real directory")
        if hasattr(os, "getuid") and home_metadata.st_uid != os.getuid():
            raise ExecutorError("persistent gateway CODEX_HOME must be owned by the gateway user")
        os.chmod(codex_home, 0o700)

        auth_file = codex_home / "auth.json"
        try:
            auth_file.lstat()
        except FileNotFoundError:
            source_home_value = os.environ.get("CODEX_HOME")
            source_home = (
                Path(source_home_value).expanduser().resolve()
                if source_home_value else (Path.home() / ".codex").resolve()
            )
            source_auth = source_home / "auth.json"
            if source_home != codex_home and source_auth.exists():
                source_bytes = self._read_private_file(source_auth)
                self._write_private_file(auth_file, source_bytes, exclusive=True)
        else:
            self._read_private_file(auth_file)

        config_file = codex_home / "config.toml"
        home = Path.home()
        denied = {
            str(codex_home): "deny",
            str(home / ".codex"): "deny",
            str(home / ".ssh"): "deny",
            str(home / ".aws"): "deny",
            str(home / ".gnupg"): "deny",
            str(home / ".config"): "deny",
            str(self.config.state_dir): "deny",
            "/tmp": "deny",
            "/private/tmp": "deny",
        }
        filesystem_rules = "".join(
            f"{json.dumps(path)} = {json.dumps(kind)}\n"
            for path, kind in sorted(denied.items())
            if Path(path).exists()
        )
        config_text = (
            'cli_auth_credentials_store = "file"\n'
            'approval_policy = "never"\n'
            'default_permissions = "gateway-workspace"\n'
            "mcp_servers = {}\n"
            "\n"
            "[shell_environment_policy]\n"
            "ignore_default_excludes = false\n"
            "exclude = [\n"
            '  "CODEX_HOME",\n'
            '  "CODEX_API_KEY",\n'
            '  "OPENAI_API_KEY",\n'
            '  "QODER_PERSONAL_ACCESS_TOKEN",\n'
            '  "GH_TOKEN",\n'
            '  "GITHUB_TOKEN",\n'
            "]\n"
            "\n"
            "[permissions.gateway-workspace]\n"
            'extends = ":workspace"\n'
            "\n"
            "[permissions.gateway-workspace.filesystem]\n"
            + filesystem_rules
            + (
                "\n[permissions.gateway-workspace.network]\nenabled = true\n"
                if self.config.executor.network else ""
            )
        )
        if config_file.exists() or config_file.is_symlink():
            metadata = config_file.lstat()
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
                raise ExecutorError("gateway Codex config must be a regular, non-symlink file")
            self._write_private_file(config_file, config_text.encode("utf-8"), exclusive=False)
        else:
            self._write_private_file(config_file, config_text.encode("utf-8"), exclusive=True)
        return codex_home

    def _login_status(self, executable: Path, codex_home: Path) -> None:
        scratch = self.config.state_dir / f".codex-login-probe-{uuid.uuid4().hex}"
        scratch.mkdir(parents=True, mode=0o700)
        try:
            environment = _clean_environment(scratch, "probe")
            environment["CODEX_HOME"] = str(codex_home)
            status = subprocess.run(
                [str(executable), "login", "status"],
                capture_output=True, text=True, timeout=30, env=environment,
            )
            # `codex login status` writes its verdict to stderr on current CLIs.
            combined = (status.stdout + "\n" + status.stderr).lower()
            if status.returncode != 0 or "chatgpt" not in combined:
                raise ExecutorError(
                    "gateway Codex home is not logged in with your personal ChatGPT account. "
                    f"Sign in once with: CODEX_HOME={shlex.quote(str(codex_home))} {shlex.quote(str(executable))} login"
                )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def preflight(self) -> None:
        executable = self.config.executor.binary
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ExecutorError(f"Codex CLI is not executable: {executable}")
        version = subprocess.run([str(executable), "--version"], capture_output=True, text=True, timeout=30)
        if version.returncode != 0:
            raise ExecutorError(version.stderr.strip() or "Codex CLI version check failed")
        codex_home = self._prepare_codex_home()
        auth_file = codex_home / "auth.json"
        if not auth_file.exists():
            raise ExecutorError(
                "persistent gateway auth.json has not been created. "
                f"Sign in once with: CODEX_HOME={shlex.quote(str(codex_home))} {shlex.quote(str(executable))} login"
            )
        self._read_private_file(auth_file)
        self._login_status(executable.resolve(), codex_home)

    @staticmethod
    def _thread_id(output_path: Path) -> str | None:
        try:
            with output_path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(event, dict)
                        and event.get("type") == "thread.started"
                        and isinstance(event.get("thread_id"), str)
                        and event["thread_id"].strip()
                    ):
                        return event["thread_id"]
        except OSError:
            return None
        return None

    def run(self, task: Task, worktree: Path, runtime_dir: Path,
            profile: Path) -> CommandResult:
        output_path = runtime_dir / "executor-output.jsonl"
        error_path = runtime_dir / "executor-stderr.log"
        binary = self.config.executor.binary.resolve()
        codex_home = self._prepare_codex_home()
        self._login_status(binary, codex_home)
        # Codex builds its own seatbelt for model-generated commands. Nesting it
        # inside the gateway's outer sandbox is refused by the kernel
        # ("sandbox_apply: Operation not permitted"), so for this executor the
        # Codex permission profile is the enforcement layer; the trusted parent
        # process stays unsandboxed and keeps its own credential cache.
        command = [
            str(binary), "exec",
            "--json", "--cd", str(worktree), "--strict-config",
        ]
        if task.codex_session_id:
            # --cd is an exec-level option rather than a global flag, so keep it
            # before the resume subcommand; the prompt remains the final stdin argument.
            command.extend(["resume", task.codex_session_id, "-"])
        else:
            command.append("-")
        (profile.parent / "executor-command.json").write_text(
            json.dumps(command, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        environment = _clean_environment(runtime_dir, "codex")
        environment["CODEX_HOME"] = str(codex_home)
        prompt = _task_prompt(
            task,
            "Work only in the supplied Git worktree. Make changes only inside that worktree. "
            "Do not access credentials or unrelated user data. Do not commit, push, merge, open a pull "
            "request, migrate a database, or modify .git. Follow the acceptance criteria and summarize "
            "the changed files and checks.",
        )
        with output_path.open("wb") as output, error_path.open("wb") as error:
            try:
                completed = subprocess.run(
                    command, input=prompt, text=True, stdout=output, stderr=error,
                    timeout=self.config.task_timeout_seconds, env=environment, cwd=worktree,
                )
                output.flush()
                error.flush()
                if completed.returncode != 0 and error_path.stat().st_size == 0:
                    error.write(f"Codex exited with code {completed.returncode} without stderr\n".encode())
                    error.flush()
                session_id = self._thread_id(output_path) or task.codex_session_id
                return CommandResult(completed.returncode, session_id=session_id)
            except subprocess.TimeoutExpired:
                output.flush()
                error.write(f"\nGateway timeout after {self.config.task_timeout_seconds} seconds.\n".encode())
                error.flush()
                session_id = self._thread_id(output_path) or task.codex_session_id
                return CommandResult(124, timed_out=True, session_id=session_id)

CheckRunner = Callable[[ProjectConfig, str, tuple[str, ...], Path, Path, Path, int], CommandResult]


class Runner:
    def __init__(self, config: GatewayConfig, *, executor: Any | None = None,
                 check_runner: CheckRunner | None = None) -> None:
        self.config = config
        if executor is not None:
            self.executor = executor
        elif config.executor.kind == "qoder":
            self.executor = QoderExecutor(config)
        elif config.executor.kind == "codex":
            self.executor = CodexExecutor(config)
        else:
            raise ExecutorError(f"unsupported executor kind: {config.executor.kind}")
        self.check_runner = check_runner or self._run_check

    def _discard_dead_attempt(self, repository: Path, worktree: Path) -> None:
        """Remove the worktree a killed attempt of this same ticket left behind.

        An interrupted worker (Ctrl-C, a sleeping host, a killed shell) leaves its
        worktree in place. An explicit `sgo dispatch` then starts a new attempt for
        the same ticket and would be refused forever because the directory still
        exists. Only a clean worktree of this repository is removed; anything
        holding uncommitted changes is still refused.
        """
        if worktree.is_symlink() or not worktree.is_dir():
            raise ExecutorError(f"refusing to reuse an existing worktree: {worktree}")
        root = self.config.worktree_root.resolve()
        resolved = worktree.resolve()
        if not _within(resolved, root) or resolved == root:
            raise ExecutorError(f"refusing to discard a worktree outside {root}: {worktree}")
        worktree_common = _git(worktree, "rev-parse", "--git-common-dir").stdout.decode().strip()
        repository_common = _git(repository, "rev-parse", "--git-common-dir").stdout.decode().strip()
        if (worktree / worktree_common).resolve() != (repository / repository_common).resolve():
            raise ExecutorError(f"refusing to discard a worktree of another repository: {worktree}")
        status = _git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        if status:
            raise ExecutorError(
                f"refusing to discard a worktree that holds uncommitted changes: {worktree}"
            )
        _git(repository, "worktree", "remove", "--force", str(worktree))

    def _run_check(self, project: ProjectConfig, name: str, argv: tuple[str, ...],
                   worktree: Path, runtime_dir: Path, profile: Path,
                   timeout: int) -> CommandResult:
        executable = shutil.which(argv[0])
        command = list(argv)
        if executable and executable.startswith("/usr/bin/"):
            resolved = subprocess.run(
                ["/usr/bin/xcrun", "--find", argv[0]], capture_output=True, text=True, timeout=30,
            )
            if resolved.returncode != 0:
                raise ExecutorError(f"cannot resolve check executable {argv[0]}: {resolved.stderr.strip()}")
            command[0] = resolved.stdout.strip()
        read_allowlist = self.config.executor.read_allowlist
        environment = _clean_environment(runtime_dir, f"check-{name}")
        write_sandbox_profile(
            profile, worktree, runtime_dir, read_allowlist, allow_network=False,
        )
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        log_path = runtime_dir / "checks" / f"{name}.log"
        with log_path.open("wb") as log:
            try:
                completed = subprocess.run(
                    ["/usr/bin/sandbox-exec", "-f", str(profile), *command], cwd=worktree,
                    stdout=log, stderr=subprocess.STDOUT, env=environment, timeout=timeout,
                )
                if completed.returncode != 0 and log_path.stat().st_size == 0:
                    log.write(f"command exited with code {completed.returncode} without output\n".encode())
                return CommandResult(completed.returncode)
            except subprocess.TimeoutExpired:
                log.write(f"\nGateway timeout after {timeout} seconds.\n".encode())
                return CommandResult(124, timed_out=True)

    def _copy_runtime_evidence(self, runtime_dir: Path, evidence_dir: Path) -> None:
        names = ("executor-output.jsonl", "executor-stderr.log")
        for name in names:
            source = runtime_dir / name
            if source.exists() or source.is_symlink():
                _safe_copy(source, evidence_dir / name)
        checks = runtime_dir / "checks"
        if checks.is_dir() and not checks.is_symlink():
            for source in sorted(checks.iterdir()):
                destination = evidence_dir / "checks" / source.name
                if (source.name.endswith(".log") and (source.exists() or source.is_symlink())
                        and not destination.exists() and not destination.is_symlink()):
                    _safe_copy(source, destination)

    def _collect(self, worktree: Path, evidence_dir: Path,
                 patterns: tuple[str, ...]) -> tuple[list[str], list[str], list[str]]:
        status = _git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        (evidence_dir / "git-status.bin").write_bytes(status.stdout)
        diff = _git(worktree, "diff", "--binary", "--full-index", "--no-ext-diff",
                    "--no-textconv", "HEAD", "--")
        (evidence_dir / "changes.patch").write_bytes(diff.stdout)
        names = _git(worktree, "diff", "--name-only", "-z", "HEAD", "--").stdout
        changed = {os.fsdecode(item) for item in names.split(b"\0") if item}
        untracked_raw = _git(
            worktree, "ls-files", "--others", "--exclude-standard", "-z"
        ).stdout
        untracked = [os.fsdecode(item) for item in untracked_raw.split(b"\0") if item]
        changed.update(untracked)
        violations: list[str] = []
        for relative in sorted(changed):
            try:
                normalized = normalize_repo_path(relative)
            except ValueError as error:
                violations.append(f"{relative!r}: {error}")
                continue
            if forbidden_path(normalized, patterns):
                violations.append(f"forbidden path: {normalized}")
                continue
            candidate = worktree / normalized
            if not _within(candidate.resolve(strict=False), worktree.resolve()):
                violations.append(f"path resolves outside the worktree: {normalized}")
        omissions: list[str] = []
        total = 0
        for relative in untracked:
            source = worktree / relative
            try:
                metadata = source.lstat()
            except OSError as error:
                omissions.append(f"{relative}: {error}")
                continue
            if source.is_symlink():
                with (evidence_dir / "untracked-symlinks.txt").open("a", encoding="utf-8") as links:
                    links.write(f"{relative} -> {os.readlink(source)}\n")
                continue
            if not source.is_file():
                omissions.append(f"{relative}: not a regular file")
                continue
            if metadata.st_size > MAX_UNTRACKED_FILE_BYTES or total + metadata.st_size > MAX_UNTRACKED_BYTES:
                omissions.append(f"{relative}: untracked evidence size limit")
                continue
            destination = evidence_dir / "untracked" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            total += metadata.st_size
        (evidence_dir / "untracked-omissions.txt").write_text(
            "\n".join(omissions) + ("\n" if omissions else ""), encoding="utf-8"
        )
        return sorted(changed), violations, omissions

    def _archive(self, evidence_dir: Path, evidence_root: Path, run_id: str) -> tuple[Path, str]:
        evidence_root.mkdir(parents=True, exist_ok=True)
        archive = evidence_root / f"{run_id}.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(evidence_dir, arcname=run_id)
        return archive, _sha256(archive)

    def run(self, task: Task) -> dict[str, Any]:
        project = self.config.projects[task.project]
        self.config.evidence_root.mkdir(parents=True, exist_ok=True)
        self.config.worktree_root.mkdir(parents=True, exist_ok=True)
        run_id = f"{task.task_id}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        evidence_dir = self.config.evidence_root / run_id
        runtime_dir = self.config.evidence_root / f"{run_id}.runtime"
        evidence_dir.mkdir(mode=0o700)
        runtime_dir.mkdir(mode=0o700)
        (evidence_dir / "checks").mkdir()
        (runtime_dir / "checks").mkdir()
        worktree_key = task.worktree_key or task.task_id
        worktree = self.config.worktree_root / worktree_key
        result: dict[str, Any] = {
            "task_id": task.task_id,
            "project": task.project,
            "mode": task.mode,
            "status": "failed",
            "worktree_path": str(worktree),
            "worktree_key": worktree_key,
            "continued_from": task.continue_from,
            "evidence_dir": str(evidence_dir),
            "runtime_dir": str(runtime_dir),
            "changed_paths": [],
            "checks": [],
            "started_at": _timestamp(),
        }
        try:
            self.executor.preflight()
            repository = project.repository
            top_level = _git(repository, "rev-parse", "--show-toplevel").stdout.decode().strip()
            if Path(top_level).resolve() != repository.resolve():
                raise ExecutorError("project repository must be a Git worktree root")
            if project.fetch_remote and project.fetch_ref:
                ref_parts = project.fetch_ref.split(":")
                if (project.fetch_remote.startswith("-") or len(ref_parts) != 2
                        or any(not part.startswith("refs/") or ".." in part for part in ref_parts)):
                    raise ExecutorError("fetch_remote and fetch_ref must name a safe Git refspec")
                _git(repository, "fetch", "--no-tags", project.fetch_remote, project.fetch_ref)
            if task.codex_session_id:
                if self.config.executor.kind != "codex" or not task.worktree_key:
                    raise ExecutorError("Codex continuation requires a Codex session and registered worktree")
                if worktree.is_symlink() or not worktree.is_dir():
                    raise ExecutorError("continuation worktree is missing or is not a real directory")
                resolved_worktree = worktree.resolve(strict=True)
                expected_worktree = (self.config.worktree_root / worktree_key).resolve(strict=False)
                if resolved_worktree != expected_worktree:
                    raise ExecutorError("continuation worktree does not match the gateway worktree key")
                worktree_top = _git(worktree, "rev-parse", "--show-toplevel").stdout.decode().strip()
                if Path(worktree_top).resolve() != resolved_worktree:
                    raise ExecutorError("continuation worktree Git root does not match its registered path")
                common_dir_raw = _git(worktree, "rev-parse", "--git-common-dir").stdout.decode().strip()
                common_dir = Path(common_dir_raw)
                if not common_dir.is_absolute():
                    common_dir = (worktree / common_dir).resolve()
                else:
                    common_dir = common_dir.resolve()
                repository_common_raw = _git(repository, "rev-parse", "--git-common-dir").stdout.decode().strip()
                repository_common = Path(repository_common_raw)
                if not repository_common.is_absolute():
                    repository_common = (repository / repository_common).resolve()
                else:
                    repository_common = repository_common.resolve()
                if common_dir != repository_common:
                    raise ExecutorError("continuation worktree belongs to a different source repository")
                listed = _git(repository, "worktree", "list", "--porcelain").stdout.decode()
                registered_paths = {
                    str(Path(line[len("worktree "):]).resolve())
                    for line in listed.splitlines()
                    if line.startswith("worktree ")
                }
                if str(resolved_worktree) not in registered_paths:
                    raise ExecutorError("continuation path is not a registered Git worktree")
                base = _git(worktree, "rev-parse", "HEAD").stdout.decode().strip()
            else:
                selected_base_ref = task.base_ref or project.base_ref
                base = _git(
                    repository, "rev-parse", "--verify", "--end-of-options",
                    f"{selected_base_ref}^{{commit}}",
                ).stdout.decode().strip()
                if worktree.exists() or worktree.is_symlink():
                    self._discard_dead_attempt(repository, worktree)
                _git(repository, "worktree", "add", "--detach", str(worktree), base)
            result["base_commit"] = base
            profile = evidence_dir / "executor.sb"
            executor_result = self.executor.run(task, worktree, runtime_dir, profile)
            result["executor_exit_code"] = executor_result.exit_code
            result["codex_session_id"] = (
                executor_result.session_id or task.codex_session_id
            ) if self.config.executor.kind == "codex" else None
            changed, violations, omissions = self._collect(worktree, evidence_dir, project.forbidden_paths)
            result["changed_paths"] = changed
            result["untracked_omissions"] = omissions
            result["policy_violations"] = violations
            policy_ok = not violations and not (task.mode == "analyze" and changed)
            if task.mode == "analyze" and changed and not violations:
                violations.append("analyze mode produced repository changes")
                result["policy_violations"] = violations
            check_results: list[dict[str, Any]] = []
            requested = ["diff-check", *[name for name in task.checks if name != "diff-check"]]
            for name in requested:
                evidence_log = evidence_dir / "checks" / f"{name}.log"
                if name == "diff-check":
                    exit_code = 0 if policy_ok else 1
                    evidence_log.write_text(
                        "\n".join(violations) if violations else "diff policy passed\n", encoding="utf-8"
                    )
                elif not policy_ok:
                    exit_code = 125
                    evidence_log.write_text("not run because diff policy failed\n", encoding="utf-8")
                else:
                    check_profile = evidence_dir / "checks" / f"{name}.sb"
                    completed = self.check_runner(
                        project, name, project.checks[name], worktree, runtime_dir,
                        check_profile, self.config.check_timeout_seconds,
                    )
                    exit_code = completed.exit_code
                    runtime_log = runtime_dir / "checks" / f"{name}.log"
                    if runtime_log.exists() or runtime_log.is_symlink():
                        _safe_copy(runtime_log, evidence_log)
                    else:
                        evidence_log.write_text("check produced no log\n", encoding="utf-8")
                check_results.append({
                    "name": name, "exit_code": exit_code,
                    "status": "passed" if exit_code == 0 else "failed", "log_path": str(evidence_log),
                })
            result["checks"] = check_results
            changed, final_violations, omissions = self._collect(
                worktree, evidence_dir, project.forbidden_paths
            )
            result["changed_paths"] = changed
            result["untracked_omissions"] = omissions
            if final_violations:
                result["policy_violations"] = sorted(set(result["policy_violations"] + final_violations))
            if task.mode == "analyze" and changed:
                result["policy_violations"] = sorted(set(
                    result["policy_violations"] + ["analyze mode produced repository changes"]
                ))
            for check in check_results:
                if check["name"] == "diff-check" and result["policy_violations"]:
                    check["exit_code"] = 1
                    check["status"] = "failed"
                    Path(check["log_path"]).write_text(
                        "\n".join(result["policy_violations"]) + "\n", encoding="utf-8"
                    )
            all_checks_passed = all(check["exit_code"] == 0 for check in check_results)
            if result["policy_violations"]:
                result["status"] = "blocked"
                result["error"] = "; ".join(result["policy_violations"])
            elif executor_result.exit_code != 0:
                result["status"] = "failed"
                result["error"] = (
                    f"{self.config.executor.kind} exited with code {executor_result.exit_code}"
                )
            elif not all_checks_passed:
                result["status"] = "failed"
                result["error"] = "one or more checks failed"
            else:
                result["status"] = "succeeded"
        except Exception as error:
            result["status"] = "failed"
            result["error"] = f"{type(error).__name__}: {error}"
        try:
            self._copy_runtime_evidence(runtime_dir, evidence_dir)
        except Exception as error:
            result["status"] = "failed"
            result["error"] = f"{result.get('error') or ''}; evidence copy failed: {error}".strip("; ")
        result["finished_at"] = _timestamp()
        (evidence_dir / "task.json").write_text(
            json.dumps({
                "task_id": task.task_id, "project": task.project, "mode": task.mode,
                "acceptance": task.acceptance, "checks": task.checks, "max_turns": task.max_turns,
                "prompt": task.prompt, "is_query": task.is_query,
                "continue_from": task.continue_from,
                "research_context": task.research_context,
            }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        result["archive_path"] = str(self.config.evidence_root / f"{run_id}.tar.gz")
        (evidence_dir / "manifest.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        archive, archive_hash = self._archive(evidence_dir, self.config.evidence_root, run_id)
        result["archive_sha256"] = archive_hash
        archive.with_name(archive.name + ".sha256").write_text(
            f"{archive_hash}  {archive.name}\n", encoding="utf-8"
        )
        return result
