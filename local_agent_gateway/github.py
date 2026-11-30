from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class GitHubError(RuntimeError):
    pass


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    author: str
    labels: frozenset[str]
    url: str


def redact(text: str) -> str:
    patterns = (
        r"\bgh[pousr]_[A-Za-z0-9]{20,}\b",
        r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",
        r"(?i)(\bAuthorization\s*[:=]\s*Bearer\s+)[^\s\"']+",
        r"(?i)(\b(?:password|passwd|token|secret|api[_-]?key|access[_-]?token|secret[_-]?key)\b\s*[:=]\s*)[^\s\"']+",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bsk-[A-Za-z0-9_-]{20,}\b",
    )
    redacted = text
    for pattern in patterns:
        redacted = re.sub(pattern, lambda match: (match.group(1) + "[REDACTED]")
                          if match.lastindex else "[REDACTED]", redacted)
    redacted = re.sub(
        r"(?i)(\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:/\s]+:)[^@/\s]+(@)",
        r"\1[REDACTED]\2",
        redacted,
    )
    redacted = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        "[REDACTED PRIVATE KEY]",
        redacted,
        flags=re.DOTALL,
    )
    return redacted


def split_text(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks or [""]


class GitHub:
    def __init__(self, repository: str, gh_binary: str = "gh") -> None:
        self.repository = repository
        self.gh_binary = gh_binary

    def _run(self, args: list[str], *, input_text: str | None = None) -> str:
        result = subprocess.run(
            [self.gh_binary, *args], input=input_text, capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            detail = redact(result.stderr.strip() or result.stdout.strip())
            raise GitHubError(f"gh {' '.join(args[:2])} failed: {detail}")
        return result.stdout

    def doctor(self) -> None:
        self._run(["auth", "status"])

    def last_body_editor(self, issue_number: int, fallback_author: str) -> str:
        raw = self._run([
            "api", "--paginate",
            f"repos/{self.repository}/issues/{issue_number}/timeline",
            "-H", "Accept: application/vnd.github+json",
            "--jq", '.[] | select(.event == "edited" and .changes.body? != null) | .actor.login',
        ])
        editors = [line.strip() for line in raw.splitlines() if line.strip()]
        return editors[-1] if editors else fallback_author

    def open_tasks(self, label: str) -> list[Issue]:
        raw = self._run([
            "issue", "list", "--repo", self.repository, "--label", label,
            "--state", "open", "--limit", "100", "--json",
            "number,title,body,author,labels,url",
        ])
        try:
            values = json.loads(raw)
        except json.JSONDecodeError as error:
            raise GitHubError(f"gh returned invalid issue JSON: {error}") from error
        if not isinstance(values, list):
            raise GitHubError("gh returned a non-list issue payload")
        issues: list[Issue] = []
        for value in values:
            if not isinstance(value, dict) or value.get("state", "OPEN") != "OPEN":
                continue
            labels = value.get("labels")
            author = value.get("author")
            if not isinstance(labels, list) or not isinstance(author, dict):
                raise GitHubError("gh returned an issue without labels or author")
            names = frozenset(
                item["name"] for item in labels
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            )
            if label not in names:
                continue
            issues.append(Issue(
                number=int(value["number"]),
                title=str(value.get("title", "")),
                body=str(value.get("body", "")),
                author=str(author.get("login", "")),
                labels=names,
                url=str(value.get("url", "")),
            ))
        return sorted(issues, key=lambda issue: issue.number)

    def comment(self, issue_number: int, body: str, *, marker: str | None = None) -> bool:
        if marker and self.has_comment(issue_number, marker):
            return False
        prefix = f"<!-- {marker} -->\n\n" if marker else ""
        self._run([
            "issue", "comment", str(issue_number), "--repo", self.repository,
            "--body-file", "-",
        ], input_text=prefix + body)
        return True

    def has_comment(self, issue_number: int, marker: str) -> bool:
        raw = self._run([
            "issue", "view", str(issue_number), "--repo", self.repository,
            "--json", "comments",
        ])
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise GitHubError(f"gh returned invalid comments JSON: {error}") from error
        comments = payload.get("comments") if isinstance(payload, dict) else None
        if not isinstance(comments, list):
            raise GitHubError("gh returned an invalid comments list")
        return any(isinstance(item, dict) and marker in str(item.get("body", "")) for item in comments)


def render_comments(result: dict[str, Any], config: Any, issue_url: str) -> list[str]:
    evidence_value = result.get("evidence_dir")
    run_id = Path(evidence_value).name if evidence_value else "unavailable"
    comments = [
        "## Local Agent Gateway\n\n"
        f"**Status:** `{result['status']}`\n\n"
        f"- Task: `{result['task_id']}`\n"
        f"- Issue: {issue_url}\n"
        f"- Mode: `{result['mode']}`\n"
        f"- Base commit: `{result.get('base_commit') or 'unavailable'}`\n"
        f"- Worktree key: `{result.get('worktree_key') or result['task_id']}`\n"
        f"- Continued from: `{result.get('continued_from') or 'new session'}`\n"
        f"- Evidence run: `{run_id}`\n"
        f"- Archive SHA-256: `{result.get('archive_sha256') or 'unavailable'}`\n"
        f"- Changed paths: {len(result.get('changed_paths', []))}\n\n"
        "No commit, push, pull request, merge, or database migration was performed."
    ]
    information_space = result.get("information_space")
    if isinstance(information_space, dict):
        comments.append(
            "### SimiGo IS retrieval\n\n"
            f"- Demand: `{information_space.get('demand_id', 'unavailable')}`\n"
            f"- Retrieval settlement: `{information_space.get('retrieval_settlement_id', 'unavailable')}`\n"
            f"- Reused: `{information_space.get('reused', False)}`\n"
            f"- Fragments supplied: {information_space.get('item_count', 0)}"
        )
    if result.get("error"):
        comments.append(f"### Error\n\n```text\n{redact(str(result['error']))}\n```")
    changed = result.get("changed_paths", [])
    if changed:
        comments.append("### Changed paths\n\n```text\n" + redact("\n".join(changed)) + "\n```")
    if result["status"] == "blocked":
        return comments
    checks = result.get("checks", [])
    if checks:
        lines = ["| Check | Exit | Result |", "| --- | ---: | --- |"]
        for check in checks:
            lines.append(f"| `{check['name']}` | {check['exit_code']} | {check['status']} |")
        comments.append("### Checks\n\n" + "\n".join(lines))
    for check in checks:
        log = Path(check["log_path"]).read_text(encoding="utf-8", errors="replace")
        tail = log[-12_000:]
        comments.append(
            f"### Check log: `{check['name']}` (tail)\n\n```text\n{redact(tail)}\n```"
        )
    evidence = Path(result["evidence_dir"])
    output_path = evidence / "executor-output.jsonl"
    if output_path.exists():
        output = output_path.read_text(encoding="utf-8", errors="replace")[-16_000:]
        comments.append(
            f"### Executor output (tail)\n\n```text\n{redact(output)}\n```"
        )
    if config.include_diff:
        patch_path = evidence / "changes.patch"
        if patch_path.exists():
            patch = patch_path.read_text(encoding="utf-8", errors="replace")
            comments.append("### Full tracked diff\n\n```diff\n" + redact(patch) + "\n```")
    return comments
