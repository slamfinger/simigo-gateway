from __future__ import annotations

import hashlib
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .github import GitHub, Issue, redact, render_comments, split_text
from .information_space import InformationSpaceClient
from .model import ConfigError, GatewayConfig, TASK_ID, TaskError, parse_task
from .runner import Runner
from .store import Store, TaskConflict, utc_now
from .task_slots import SAFE_BASE, TaskSlot, TaskSlotClient, TaskSlotError, lease_expired


class Service:
    def __init__(self, config: GatewayConfig, *, github: GitHub | None = None,
                 runner: Runner | None = None, store: Store | None = None,
                 information_space: InformationSpaceClient | None = None,
                 task_slots: TaskSlotClient | None = None) -> None:
        self.config = config
        self.github = github or GitHub(config.github_repo)
        self.runner = runner or Runner(config)
        self.store = store or Store(config.state_dir)
        self.information_space = information_space
        if self.information_space is None and config.information_space.enabled:
            self.information_space = InformationSpaceClient(config.information_space)
        self.task_slots = task_slots
        if self.task_slots is None and config.task_slots.enabled:
            self.task_slots = TaskSlotClient(config.task_slots)

    def close(self) -> None:
        self.store.close()

    def doctor(self) -> None:
        if self.task_slots is None:
            self.github.doctor()
        self.runner.executor.preflight()
        if self.information_space is not None:
            status = self.information_space.doctor()
            print(
                "SimiGo IS available "
                f"(schema={status.get('schema_version')}, objects={status.get('object_count')})"
            )
        if self.task_slots is not None:
            slot_status = self.task_slots.doctor()
            print(
                "SimiGo task slots available "
                f"(session={slot_status['session']}, schema={slot_status['schema_version']})"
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


    def list_task_slots(self) -> list[dict[str, str]]:
        if self.task_slots is None:
            raise TaskSlotError("task_slots.enabled must be true")
        return [row.to_dict() for row in self.task_slots.list_active(session=self.config.task_slots.session)]

    def publish_task_slot(
        self, *, ticket: str, note: str, base: str,
        exclusive_keys: tuple[str, ...] = (), lease_minutes: int | None = None,
    ) -> dict[str, str]:
        if self.task_slots is None:
            raise TaskSlotError("task_slots.enabled must be true")
        task = parse_task(note, self.config)
        if task.task_id != ticket:
            raise TaskError("slot ticket must equal the task_id in its local-agent-task:v1 note")
        output = self.task_slots.publish(
            ticket=ticket, note=note, base=base,
            exclusive_keys=exclusive_keys, lease_minutes=lease_minutes,
        )
        return {
            "ticket": ticket,
            "session": self.config.task_slots.session,
            "base": base,
            "sgo_output": output,
        }

    def dispatch_task_slot(
        self, *, ticket: str, note: str | None = None,
        lease_minutes: int | None = None,
    ) -> dict[str, str]:
        if self.task_slots is None:
            raise TaskSlotError("task_slots.enabled must be true")
        if note is not None:
            task = parse_task(note, self.config)
            if task.task_id != ticket:
                raise TaskError("slot ticket must equal the task_id in its local-agent-task:v1 note")
        output = self.task_slots.dispatch(ticket=ticket, note=note, lease_minutes=lease_minutes)
        return {"ticket": ticket, "session": self.config.task_slots.session, "sgo_output": output}

    @staticmethod
    def _slot_payload_hash(slot: TaskSlot) -> str:
        material = "\0".join((slot.slot_id, slot.ticket, slot.session, slot.base, slot.note))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _slot_result_status(local: dict[str, Any]) -> str:
        try:
            result = json.loads(local.get("result_json") or "{}")
        except json.JSONDecodeError:
            result = {}
        status = result.get("status") if isinstance(result, dict) else None
        return status if status in {"succeeded", "failed", "blocked"} else "failed"

    def _apply_slot_feedback(self, slot_id: str) -> bool:
        if self.task_slots is None:
            return False
        local = self.store.get_slot_run(slot_id)
        if local is None or not local.get("verdict") or not local.get("target_state"):
            return False
        try:
            remote = self.task_slots.get_slot(slot_id)
            if remote is None:
                raise TaskSlotError("slot disappeared before feedback was closed")
            if remote.claimed_at != local.get("claimed_at") or remote.session != local.get("session"):
                self.store.update_slot_run(
                    slot_id,
                    status="superseded_feedback",
                    error="A newer sgo dispatch generation replaced this pending feedback; no old verdict was applied.",
                )
                return True
            if remote.state == "released":
                self.store.update_slot_run(
                    slot_id,
                    status=self._slot_result_status(local),
                    finished_at=utc_now(),
                    error=None,
                )
                return True
            if remote.state != local["target_state"]:
                self.task_slots.set_state(slot_id, local["target_state"])
            self.task_slots.release(slot_id, local["verdict"])
        except Exception as error:
            self.store.update_slot_run(
                slot_id, status="feedback_pending",
                error=f"{type(error).__name__}: {error}",
            )
            print(f"slot {slot_id}: feedback pending ({type(error).__name__})", file=sys.stderr)
            return False
        self.store.update_slot_run(
            slot_id,
            status=self._slot_result_status(local),
            finished_at=utc_now(),
            error=None,
        )
        return True

    def _reconcile_slot_feedback(self) -> bool:
        if self.task_slots is None:
            return False
        ok = True
        for local in self.store.list_slot_runs(limit=500):
            if local["status"] not in {"awaiting_release", "feedback_pending"}:
                continue
            if not self._apply_slot_feedback(local["slot_id"]):
                ok = False
        return ok

    def _slot_verdict(self, slot: TaskSlot, task: Any, result: dict[str, Any]) -> tuple[str, str]:
        succeeded = result.get("status") == "succeeded"
        target_state = "delivered" if succeeded else "blocked"
        checks = result.get("checks") if isinstance(result.get("checks"), list) else []
        check_summary = ",".join(
            f"{item.get('name', 'check')}={item.get('exit_code', 'unknown')}"
            for item in checks if isinstance(item, dict)
        ) or "none"
        archive_sha = result.get("archive_sha256") or "none"
        base_commit = result.get("base_commit") or "unresolved"
        evidence_path = result.get("archive_path") or result.get("evidence_dir") or "not-created"
        if succeeded:
            verdict = (
                f"DELIVERED: ticket={slot.ticket}; task_id={task.task_id}; "
                f"base_commit={base_commit}; checks={check_summary}; "
                f"evidence={evidence_path}; archive_sha256={archive_sha}; "
                "Gateway did not commit, push, create a PR, or merge."
            )
        else:
            reason = redact(str(result.get("error") or result.get("status") or "execution failed"))
            reason = " ".join(reason.split())[:1000]
            verdict = (
                f"ABORTED: ticket={slot.ticket}; task_id={task.task_id}; "
                f"status={result.get('status')}; reason={reason}; "
                f"evidence={evidence_path}; archive_sha256={archive_sha}."
            )
        return target_state, verdict[:3900]

    def _close_rejected_slot(self, slot: TaskSlot, payload_hash: str, error: Exception) -> bool:
        if self.task_slots is None:
            return False
        if not self.store.claim_slot(
            slot.slot_id, slot.ticket, slot.session, slot.claimed_at, payload_hash,
        ):
            return False
        reason = " ".join(redact(str(error)).split())[:1000]
        verdict = f"REJECTED: invalid task note for ticket={slot.ticket}; reason={reason}"
        result = {"status": "blocked", "error": reason}
        self.store.update_slot_run(
            slot.slot_id, status="awaiting_release",
            result_json=json.dumps(result, ensure_ascii=False),
            verdict=verdict,
            target_state="blocked",
            error=reason,
        )
        return self._apply_slot_feedback(slot.slot_id)

    def _prepare_slot_continuation(self, task: Any):
        if not task.continue_from:
            return task
        if self.config.executor.kind != "codex":
            raise TaskError("slot continue_from requires executor.kind=codex")
        parent = self.store.get_slot_run_by_ticket(task.continue_from)
        if parent is None:
            raise TaskError(f"slot continuation parent does not exist: {task.continue_from}")
        if parent.get("status") not in {"succeeded", "failed"}:
            raise TaskError("slot continuation parent must be closed as succeeded or failed")
        try:
            result = json.loads(parent.get("result_json") or "{}")
        except json.JSONDecodeError as error:
            raise TaskError("slot continuation parent has invalid saved result evidence") from error
        if not isinstance(result, dict):
            raise TaskError("slot continuation parent has no result object")
        if result.get("project") != task.project:
            raise TaskError("slot continuation must stay within the original project")
        if result.get("mode") != task.mode:
            raise TaskError("slot continuation must preserve the original task mode")
        session_id = result.get("codex_session_id")
        worktree_key = result.get("worktree_key")
        worktree_path = result.get("worktree_path")
        if not isinstance(session_id, str) or not session_id.strip():
            raise TaskError("slot continuation parent has no persisted Codex thread")
        if not isinstance(worktree_key, str) or not TASK_ID.fullmatch(worktree_key):
            raise TaskError("slot continuation parent has no valid gateway worktree key")
        expected = self.config.worktree_root / worktree_key
        if expected.is_symlink() or not expected.is_dir():
            raise TaskError("slot continuation parent worktree is missing or not a real directory")
        try:
            if Path(worktree_path).resolve(strict=True) != expected.resolve(strict=True):
                raise TaskError("slot continuation worktree is outside the Gateway registry")
        except (OSError, TypeError) as error:
            raise TaskError("slot continuation worktree path cannot be verified") from error
        return replace(task, codex_session_id=session_id, worktree_key=worktree_key)

    def process_task_slot(self, slot: TaskSlot) -> str:
        if self.task_slots is None:
            raise TaskSlotError("task_slots.enabled must be true")
        payload_hash = self._slot_payload_hash(slot)
        if not slot.claimed_at:
            print(f"slot {slot.slot_id}: missing claimed_at; not executed", file=sys.stderr)
            return "skipped"
        if lease_expired(slot.lease_until):
            print(
                f"slot {slot.slot_id}: lease expired or invalid; no automatic redispatch",
                file=sys.stderr,
            )
            return "expired"
        try:
            task = parse_task(slot.note, self.config)
            if task.task_id != slot.ticket:
                raise TaskError("slot ticket does not match the task_id in its note")
            if not slot.base:
                raise TaskError("slot base is required")
            if not SAFE_BASE.fullmatch(slot.base) or ".." in slot.base or "@{" in slot.base:
                raise TaskError("slot base is not a safe Git ref or commit identifier")
            task = replace(task, base_ref=slot.base)
            task = self._prepare_slot_continuation(task)
        except (TaskError, ConfigError) as error:
            self._close_rejected_slot(slot, payload_hash, error)
            return "blocked"
        if not self.store.claim_slot(
            slot.slot_id, slot.ticket, slot.session, slot.claimed_at, payload_hash,
        ):
            return "duplicate"
        self.store.update_slot_run(slot.slot_id, task_id=task.task_id)
        try:
            self.task_slots.set_state(slot.slot_id, "running")
        except Exception as error:
            self.store.update_slot_run(
                slot.slot_id, status="handoff_failed",
                error=f"{type(error).__name__}: {error}",
            )
            print(f"slot {slot.slot_id}: could not set running state", file=sys.stderr)
            return "blocked"
        self.store.update_slot_run(
            slot.slot_id, status="running", started_at=utc_now(), error=None,
        )

        result: dict[str, Any] | None = None
        retrieval = None
        try:
            if self.information_space is not None:
                try:
                    retrieval = self.information_space.search(task)
                    task = replace(task, research_context=retrieval.prompt_context)
                except Exception as is_error:
                    if self.config.information_space.required:
                        evidence_dir = self.config.evidence_root / f"blocked-{task.task_id}-{slot.slot_id[:8]}"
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
                                "## SimiGo IS retrieval unavailable\\n"
                                f"The local historical search failed ({type(is_error).__name__}). "
                                "Do not infer that no prior research exists; continue with this limitation explicit."
                            ),
                        )
            if result is None:
                result = self.runner.run(task)
            if retrieval is not None:
                result["information_space"] = {
                    "query": retrieval.query,
                    "demand_id": retrieval.demand_id,
                    "retrieval_settlement_id": retrieval.retrieval_settlement_id,
                    "reused": retrieval.reused,
                    "item_count": retrieval.item_count,
                }
        except Exception as error:
            evidence_dir = self.config.evidence_root / f"failed-{task.task_id}-{slot.slot_id[:8]}"
            evidence_dir.mkdir(parents=True, exist_ok=True)
            result = {
                "task_id": task.task_id, "project": task.project, "mode": task.mode,
                "status": "failed", "error": f"{type(error).__name__}: {error}",
                "worktree_path": str(self.config.worktree_root / task.task_id),
                "evidence_dir": str(evidence_dir), "changed_paths": [], "checks": [],
            }
        target_state, verdict = self._slot_verdict(slot, task, result)
        self.store.update_slot_run(
            slot.slot_id,
            status="awaiting_release",
            finished_at=utc_now(),
            evidence_dir=result.get("evidence_dir"),
            archive_path=result.get("archive_path"),
            archive_sha256=result.get("archive_sha256"),
            error=result.get("error"),
            verdict=verdict,
            target_state=target_state,
            result_json=json.dumps(result, ensure_ascii=False, default=str),
        )
        if not self._apply_slot_feedback(slot.slot_id):
            return "feedback_pending"
        return result.get("status", "failed")

    def slot_once(self) -> bool:
        if self.task_slots is None:
            raise TaskSlotError("task_slots.enabled must be true")
        ok = self._reconcile_slot_feedback()
        try:
            slots = self.task_slots.assigned()
        except Exception as error:
            print(f"SimiGo task-slot read failed: {type(error).__name__}: {error}", file=sys.stderr)
            return False
        processed = 0
        for slot in slots:
            if processed >= self.config.task_slots.max_tasks_per_poll:
                break
            if lease_expired(slot.lease_until):
                print(
                    f"slot {slot.slot_id}: lease expired; waiting for explicit sgo dispatch",
                    file=sys.stderr,
                )
                continue
            processed += 1
            try:
                status = self.process_task_slot(slot)
                if status in {"failed", "blocked", "feedback_pending"}:
                    ok = False
            except Exception as error:
                ok = False
                print(
                    f"slot {slot.slot_id} failed: {type(error).__name__}: {error}",
                    file=sys.stderr,
                )
        return ok

    def once(self) -> bool:
        if self.task_slots is not None:
            return self.slot_once()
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

    def slot_status(self) -> list[dict[str, Any]]:
        return self.store.list_slot_runs(limit=200)

    def status(self) -> list[dict[str, Any]]:
        return self.store.list()
