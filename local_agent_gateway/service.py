from __future__ import annotations

import hashlib
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .github import GitHub, Issue, redact, render_comments, split_text
from .information_space import InformationSpaceClient
from .model import ConfigError, GatewayConfig, TASK_ID, TaskError, parse_task
from .runner import Runner
from .store import Store, TaskConflict


class Service:
    def __init__(self, config: GatewayConfig, *, github: GitHub | None = None,
                 runner: Runner | None = None, store: Store | None = None,
                 information_space: InformationSpaceClient | None = None) -> None:
        self.config = config
        self.github = github or GitHub(config.github_repo)
        self.runner = runner or Runner(config)
        self.store = store or Store(config.state_dir)
        self.information_space = information_space
        if self.information_space is None and config.information_space.enabled:
            self.information_space = InformationSpaceClient(config.information_space)

    def close(self) -> None:
        self.store.close()

    def doctor(self) -> None:
        self.github.doctor()
        self.runner.executor.preflight()
        if self.information_space is not None:
            status = self.information_space.doctor()
            print(
                "SimiGo IS available "
                f"(schema={status.get('schema_version')}, objects={status.get('object_count')})"
            )
        if not Path("/usr/bin/sandbox-exec").is_file():
            raise RuntimeError("macOS sandbox-exec is unavailable")
        for name, project in self.config.projects.items():
            from .runner import _git
            top_level = _git(project.repository, "rev-parse", "--show-toplevel").stdout.decode().strip()
            if Path(top_level).resolve() != project.repository.resolve():
                raise RuntimeError(f"project {name} repository is not a Git worktree root")

    def _queue_comments(self, task_id: str, sections: list[str]) -> int:
        chunks: list[str] = []
        for section in sections:
            chunks.extend(split_text(redact(section), self.config.max_comment_chars))
        omitted = 0
        if len(chunks) > self.config.max_comment_chunks:
            omitted = len(chunks) - self.config.max_comment_chunks
            chunks = chunks[:self.config.max_comment_chunks]
            chunks[-1] += (
                f"\n\n_{omitted} additional evidence chunk(s) omitted from GitHub; "
                "the complete local archive is listed above._"
            )
        comments = [
            (index, f"local-agent-gateway:{task_id}:chunk:{index}", chunk)
            for index, chunk in enumerate(chunks, start=1)
        ]
        self.store.queue_comments(task_id, comments)
        return len(comments)

    def _post_pending(self, issue_number: int, task_id: str) -> int:
        for row in self.store.pending_comments(task_id):
            self.github.comment(issue_number, row["body"], marker=row["marker"])
            self.store.mark_comment_posted(task_id, row["chunk_index"])
        count = self.store.posted_comment_count(task_id)
        self.store.mark_reported(task_id, count)
        return count

    def _report_rejection(self, issue: Issue, body_hash: str, reason: str) -> None:
        self.store.claim_rejection(issue.number, body_hash, reason)
        rejection = self.store.get_rejection(issue.number)
        if rejection is None or rejection["reported_at"]:
            return
        marker = f"local-agent-gateway-rejection:{issue.number}:{body_hash[:12]}"
        self.github.comment(
            issue.number,
            "## Local Agent Gateway\n\n**Status:** `blocked`\n\n"
            f"Task validation failed: {redact(reason)}\n\nNo executor was started.",
            marker=marker,
        )
        self.store.mark_rejection_reported(issue.number)

    def _prepare_continuation(self, task, issue_author: str):
        if self.config.executor.kind != "codex":
            raise TaskError("continue_from is supported only when executor.kind is codex")
        if not task.continue_from or not TASK_ID.fullmatch(task.continue_from):
            raise TaskError("continue_from must identify a valid prior task")
        parent = self.store.get(task.continue_from)
        if parent is None:
            raise TaskError(f"continuation parent task does not exist: {task.continue_from}")
        if parent["status"] not in {"succeeded", "failed"}:
            raise TaskError("continuation parent must have succeeded or failed; blocked/running tasks cannot be resumed")
        if (parent.get("issue_author") or "").lower() != issue_author.lower():
            raise TaskError("continuation must be requested by the original GitHub Issue author")
        if parent["project"] != task.project:
            raise TaskError("continuation must stay within the original project")
        if parent["mode"] != task.mode:
            raise TaskError("continuation must preserve the original task mode")
        session_id = parent.get("codex_session_id")
        worktree_key = parent.get("worktree_key")
        worktree_path = parent.get("worktree_path")
        if not isinstance(session_id, str) or not session_id.strip():
            raise TaskError("continuation parent has no persisted Codex session ID")
        if not isinstance(worktree_key, str) or not TASK_ID.fullmatch(worktree_key):
            raise TaskError("continuation parent has no valid gateway worktree key")
        expected_path = self.config.worktree_root / worktree_key
        try:
            recorded_path = Path(worktree_path).resolve(strict=False) if isinstance(worktree_path, str) else None
            resolved_expected = expected_path.resolve(strict=False)
        except OSError as error:
            raise TaskError("continuation parent worktree path cannot be resolved") from error
        if recorded_path != resolved_expected:
            raise TaskError("continuation parent worktree path is outside the gateway worktree registry")
        if expected_path.is_symlink() or not expected_path.is_dir():
            raise TaskError("continuation parent worktree is missing or is not a real directory")
        return replace(
            task,
            codex_session_id=session_id,
            worktree_key=worktree_key,
        )

    def process_issue(self, issue: Issue) -> str:
        if issue.author.lower() not in self.config.trusted_authors:
            print(f"skip issue #{issue.number}: untrusted author {issue.author}", file=sys.stderr)
            return "skipped"
        body_editor = self.github.last_body_editor(issue.number, issue.author)
        if body_editor.lower() not in self.config.trusted_authors:
            print(
                f"skip issue #{issue.number}: latest body editor is not trusted ({body_editor})",
                file=sys.stderr,
            )
            return "skipped"
        body_hash = hashlib.sha256(issue.body.encode("utf-8")).hexdigest()
        try:
            task = parse_task(issue.body, self.config)
        except (TaskError, ConfigError) as error:
            self._report_rejection(issue, body_hash, str(error))
            return "blocked"
        if task.continue_from:
            try:
                task = self._prepare_continuation(task, issue.author)
            except TaskError as error:
                self._report_rejection(issue, body_hash, str(error))
                return "blocked"
        payload_hash = hashlib.sha256(task.payload_sha256_input.encode("utf-8")).hexdigest()
        try:
            claimed = self.store.claim(
                issue.number, task.task_id, payload_hash, task.project, task.mode,
                issue_author=issue.author,
            )
        except TaskConflict as error:
            self._report_rejection(issue, body_hash, str(error))
            return "blocked"
        if not claimed:
            existing = self.store.get(task.task_id)
            if existing and existing["status"] in {"succeeded", "failed", "blocked"}:
                if self.store.pending_comments(task.task_id):
                    self._post_pending(issue.number, task.task_id)
            return "duplicate"
        self.store.set_running(task.task_id)
        try:
            retrieval = None
            if self.information_space is not None:
                try:
                    retrieval = self.information_space.search(task)
                    task = replace(task, research_context=retrieval.prompt_context)
                except Exception as is_error:
                    if self.config.information_space.required:
                        evidence_dir = self.config.evidence_root / f"blocked-{task.task_id}-{body_hash[:8]}"
                        evidence_dir.mkdir(parents=True, exist_ok=True)
                        result = {
                            "task_id": task.task_id, "project": task.project, "mode": task.mode,
                            "status": "blocked",
                            "error": "Required SimiGo IS retrieval failed; executor was not started "
                                     f"({type(is_error).__name__}).",
                            "worktree_path": str(self.config.worktree_root / task.task_id),
                            "evidence_dir": str(evidence_dir), "changed_paths": [], "checks": [],
                        }
                    else:
                        task = replace(
                            task,
                            research_context=(
                                "## SimiGo IS retrieval unavailable\n"
                                f"The local historical search failed ({type(is_error).__name__}). "
                                "Do not infer that no prior research exists; continue with this limitation explicit."
                            ),
                        )
                        result = self.runner.run(task)
            else:
                result = self.runner.run(task)
            if retrieval is not None:
                # Successful retrieval must hand the enriched task to the local executor.
                result = self.runner.run(task)
                result["information_space"] = {
                    "query": retrieval.query,
                    "demand_id": retrieval.demand_id,
                    "retrieval_settlement_id": retrieval.retrieval_settlement_id,
                    "reused": retrieval.reused,
                    "item_count": retrieval.item_count,
                }
        except Exception as error:
            evidence_dir = self.config.evidence_root / f"failed-{task.task_id}-{body_hash[:8]}"
            evidence_dir.mkdir(parents=True, exist_ok=True)
            result = {
                "task_id": task.task_id, "project": task.project, "mode": task.mode,
                "status": "failed", "error": f"{type(error).__name__}: {error}",
                "worktree_path": str(self.config.worktree_root / task.task_id),
                "evidence_dir": str(evidence_dir), "changed_paths": [], "checks": [],
            }
        self.store.finish(
            task.task_id,
            result["status"],
            base_commit=result.get("base_commit"),
            worktree_path=result.get("worktree_path"),
            evidence_dir=result.get("evidence_dir"),
            archive_path=result.get("archive_path"),
            archive_sha256=result.get("archive_sha256"),
            error=result.get("error"),
            codex_session_id=result.get("codex_session_id"),
            worktree_key=result.get("worktree_key"),
            continued_from=result.get("continued_from"),
        )
        try:
            self._queue_comments(task.task_id, render_comments(result, self.config, issue.url))
            self._post_pending(issue.number, task.task_id)
        except Exception as error:
            self.store.update(task.task_id, error=f"reporting failed: {error}")
            raise
        print(f"issue #{issue.number}: {result['status']} ({task.task_id})")
        return result["status"]

    def once(self) -> bool:
        ok = True
        for issue in self.github.open_tasks(self.config.github_label):
            try:
                status = self.process_issue(issue)
                if status in {"failed", "blocked"}:
                    ok = False
            except Exception as error:
                ok = False
                print(f"issue #{issue.number} failed: {type(error).__name__}: {error}", file=sys.stderr)
        return ok

    def serve(self) -> None:
        while True:
            try:
                self.once()
            except Exception as error:
                print(f"poll failed: {type(error).__name__}: {error}", file=sys.stderr)
            time.sleep(self.config.poll_seconds)

    def status(self) -> list[dict[str, Any]]:
        return self.store.list()
