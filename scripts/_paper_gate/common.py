"""Shared constants, validators, GitHub REST API client, and core helpers for the paper gate."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from _paper_gate.telemetry import RateLimitTracker

USER_AGENT = "Python-urllib/3"

# Soft limits (exceeding any sends a passing entry to `flag` / `needs-owner`)
MAX_FILE_BYTES = 400_000
MAX_CLAIMS = 400
MAX_CITATIONS = 250
MAX_STRING_CHARS = 2_000

# Hard safety limits
MAX_FETCH_BLOB_BYTES = 1_048_576
MAX_DATA_YAML_BYTES = 262_144
MAX_REPRO_YAML_BYTES = 4_096
MAX_REPRODUCTION_FILES = 3
MAX_REVIEW_YAML_BYTES = 32_768
REVIEW_SLOTS = 2
REVIEW_MAX_FILES = 20
REVIEW_MAX_AMENDMENTS = 2
MAX_CONFIRMATION_YAML_BYTES = 65_536
CONFIRMATION_SLOTS = 2
CONFIRMATION_MAX_FILES = 20
MAX_PAPER_YAML_LINE_CHARS = 1_000
MAX_PR_BODY_CHARS = 65_536
MAX_YAML_DEPTH = 12
MAX_INT_TEXT = 64
MAX_PR_FILES = 3_000
MAX_PR_COMMITS = 50
MERGE_VERIFY_ATTEMPTS = 3
MERGE_BASE_MODIFIED_ATTEMPTS = 4
MERGE_BASE_MODIFIED_BACKOFF_S = 2.0
MERGE_BASE_MODIFIED_TEXT = "Base branch was modified"
MERGE_RETRY_DEADLINE_S = 150
MAX_CONCURRENT_GATES_PER_AUTHOR = 2
PUSH_RUNS_PER_PAGE = 100
GATE_CONCURRENCY_WINDOW_MINUTES = 40
ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})
DATA_AUTO_MERGE = True
REPRODUCTION_AUTO_MERGE = True
REVIEW_AUTO_MERGE = True
CONFIRMATION_AUTO_MERGE = True
DATA_RECEIPT_CAP_PER_DAY = 5
DATA_RECEIPT_WINDOW_HOURS = 24
MAX_RECEIPTS_SCANNED = 500
SITE_EXPORT_TIMEOUT_S = 360
COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR = 15
PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR = 60
TRIGGER_RATE_WINDOW_HOURS = 1
MAX_SUMMARY_B64_BYTES = 32_768
MAX_COMMENT_CHARS = 60_000
MAX_MERGE_DETAIL_CHARS = 500
CHECK_PAPER_TIMEOUT_S = 420
GIT_TIMEOUT_S = 60
API_TIMEOUT_S = 30
GHOST_USER_ID = 10137
GHOST_USER_LOGIN = "ghost"
GITHUB_ACTIONS_BOT_ID = 41898282
GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"

ENTRY_FILES = ("paper.yaml", "experiments.yaml", "claims.yaml")
ALLOWED_ACCESS_STATUSES = ("open_access_reuse", "free_to_read_no_reuse")
VALID_VERDICTS = ("merge", "suggest", "flag", "tooling", "fail")
GATE_LABELS = ("checked", "suggestion", "needs-owner")
STICKY_MARKER = "<!-- a4b-paper-gate -->"
MERGE_STATUS_403 = "behind_main_403"
MERGE_STATUS_DUP = "duplicate_ids_post_merge"
MERGE_STATUS_STALE = "stale_checker"
MAX_COMMENT_LAST_PAGE = 200
RETRY_STATUSES = frozenset({"merge_cancelled", "merge_failed", "not_checked"})
STALE_MAIN_MARKER_RE = re.compile(r"<!--\s*a4b-stale-main:\s*([0-9a-f]{40})\s*-->")

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RUN_PR_RE = re.compile(
    r"^Paper gate #([1-9][0-9]*)(?: @?[0-9a-f]{12,40}(?: [0-9a-f]{12}(?: (?:id-[0-9]{1,20}|login-[a-z0-9-]{1,39}|none))?)?)?$"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BODY_HASH_RE = re.compile(r"^[0-9a-f]{12}$")
PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
B64_RE = re.compile(r"^[A-Za-z0-9+/=]*$")
PAPER_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/(paper|experiments|claims)\.yaml$")
DATA_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/data\.yaml$")
REPRO_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/reproductions/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
REPRO_REL_RE = re.compile(r"^reproductions/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
REVIEW_PATH_RE = re.compile(r"^papers/([^/]+)/(PMC[0-9]{1,12})/reviews/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
REVIEW_REL_RE = re.compile(r"^reviews/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
CONFIRMATION_PATH_RE = re.compile(
    r"^papers/([^/]+)/(PMC[0-9]{1,12})/confirmations/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$"
)
CONFIRMATION_REL_RE = re.compile(r"^confirmations/([a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?)\.yaml$")
APPROVE_RE = re.compile(r"^a4b-approve ([0-9a-f]{40})$")
BODY_PAPER_RE = re.compile(r"(?i)^[ \t]*Paper:[ \t]*(PMC[0-9]{1,12})[ \t]*$")
BODY_BLOCKED_RE = re.compile(r"(?i)^[ \t]*Blocked(?:[ \t]*\([^)]*\))?:(.*)$")
BACKTICK_RUN_RE = re.compile(r"`+")
MENTION_RE = re.compile(r"@(?=[A-Za-z0-9_-])")

# Fixed-pattern per-line scalar extractors for stdlib-only main-side duplicate checks in `merge`.
_YAML_SCALAR_RE = {
    "pmcid": re.compile(r"^pmcid:[ \t]*(.*)$"),
    "pmid": re.compile(r"^pmid:[ \t]*(.*)$"),
    "doi": re.compile(r"^doi:[ \t]*(.*)$"),
    "paper_id": re.compile(r"^paper_id:[ \t]*(.*)$"),
    "contributor": re.compile(r"^[ \t]+contributor:[ \t]*(.*)$"),
}


_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
CHECKED_CLAIMS_RE = re.compile(r"^([0-9a-f]{64}):([0-9a-f]{64})$")


class GateError(RuntimeError):
    """Unrecoverable operational failure (bad inputs, API failure, rate limit)."""


class GitHubHTTPError(GateError):
    """HTTP error returned by the GitHub REST API, preserving status code."""

    def __init__(self, status_code: int, message: str, *, rate_limited: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited


def compute_body_hash(body: str | None) -> str:
    """Return a 12-hex SHA-256 digest of the pull request description."""
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()[:12]


@dataclass
class FileClassification:
    kind: str  # "new" | "edit" | "new_with_data" | "data_add" | "data_edit" | "reproduction_add" | "review_add" | "review_amend" | "confirmation_add" | "tooling" | "flag" | "fail"
    pmcid: str = ""
    shard: str = ""
    folder: str = ""
    files_by_name: dict[str, dict[str, Any]] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- validators & outputs


def validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise GateError(f"invalid repository name: {repo!r}")
    return repo


def validate_sha(sha: str) -> str:
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise GateError(f"invalid 40-hex commit SHA: {sha!r}")
    return sha


def validate_pmcid(pmcid: str) -> str:
    if not isinstance(pmcid, str) or not PMCID_RE.fullmatch(pmcid):
        raise GateError(f"invalid PMCID: {pmcid!r}")
    return pmcid


def validate_login(login: Any) -> str | None:
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
        return None
    return login


def validate_nonneg_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise GateError(f"{label} must be a non-negative integer")
    text = str(raw).strip()
    if not text.isascii() or not text.isdigit() or len(text) > 9:
        raise GateError(f"{label} must be a non-negative integer, got {raw!r}")
    return int(text)


def validate_positive_int(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise GateError(f"{label} must be a positive integer")
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise GateError(f"{label} must be a positive integer, got {raw!r}") from exc
    if val <= 0:
        raise GateError(f"{label} must be > 0, got {val}")
    return val


def encode_summary(summary: dict[str, Any]) -> str:
    raw = json.dumps(summary, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    if len(b64) <= MAX_SUMMARY_B64_BYTES:
        return b64
    trimmed = {
        "verdict": summary.get("verdict"),
        "mode": summary.get("mode"),
        "pmcid": summary.get("pmcid"),
        "reasons": [str(r)[:300] for r in (summary.get("reasons") or [])[:25]],
        "truncated": True,
    }
    b64 = base64.b64encode(json.dumps(trimmed, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).decode("ascii")
    if len(b64) > MAX_SUMMARY_B64_BYTES:
        b64 = base64.b64encode(
            json.dumps({"verdict": summary.get("verdict"), "truncated": True}, ensure_ascii=True).encode("utf-8")
        ).decode("ascii")
    return b64


def decode_summary(b64: str) -> dict[str, Any]:
    if not isinstance(b64, str) or len(b64) > MAX_SUMMARY_B64_BYTES or not B64_RE.fullmatch(b64):
        raise GateError("invalid summary_b64 token")
    try:
        data = json.loads(base64.b64decode(b64.encode("ascii"), validate=True).decode("utf-8"))
    except Exception as exc:
        raise GateError(f"could not decode summary_b64: {exc}") from exc
    if not isinstance(data, dict):
        raise GateError("decoded summary_b64 must be a JSON object")
    return data


def _sanitize_merge_detail(text: str) -> str:
    """Scrub control characters, newlines, and heredoc markers for GITHUB_OUTPUT and sticky reporting."""
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in text)
    while "<<" in cleaned:
        cleaned = cleaned.replace("<<", "< <")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_MERGE_DETAIL_CHARS:
        cleaned = cleaned[: MAX_MERGE_DETAIL_CHARS - 3].rstrip() + "..."
    return cleaned


def validate_output_token(key: str, value: str) -> str:
    if not isinstance(value, str) or "\n" in value or "\r" in value or "<<" in value:
        raise GateError(f"unsafe output value for {key!r}")
    if key == "verdict":
        if value not in VALID_VERDICTS:
            raise GateError(f"invalid verdict token: {value!r}")
    elif key == "checked_sha":
        if value != "" and not SHA_RE.fullmatch(value):
            raise GateError(f"invalid checked_sha token: {value!r}")
    elif key == "pmcid":
        if value != "" and not PMCID_RE.fullmatch(value):
            raise GateError(f"invalid pmcid token: {value!r}")
    elif key == "claims_hash":
        if value != "" and not CHECKED_CLAIMS_RE.fullmatch(value):
            raise GateError(f"invalid claims_hash token: {value!r}")
    elif key == "summary_b64":
        if len(value) > MAX_SUMMARY_B64_BYTES or not B64_RE.fullmatch(value):
            raise GateError("invalid summary_b64 output token")
    elif key in ("proceed", "skip_queue", "merged", "pages_dispatched"):
        if value not in ("true", "false"):
            raise GateError(f"invalid boolean token for {key!r}: {value!r}")
    elif key == "merge_status":
        if value not in ("merged", MERGE_STATUS_403, MERGE_STATUS_DUP, MERGE_STATUS_STALE):
            raise GateError(f"invalid merge_status token: {value!r}")
    elif key == "merge_detail":
        if len(value) > MAX_MERGE_DETAIL_CHARS or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise GateError(f"invalid merge_detail token: {value!r}")
    else:
        raise GateError(f"unknown output key: {key!r}")
    return value


def write_github_output(output_path: str | Path | None, values: dict[str, str]) -> None:
    if not output_path:
        return
    lines = [f"{k}={validate_output_token(k, v)}\n" for k, v in values.items()]
    with open(output_path, "a", encoding="utf-8") as fh:
        fh.writelines(lines)


# ---------------------------------------------------------------- GitHub REST API client


class GitHubAPI:
    def __init__(
        self,
        repo: str,
        token: str | None = None,
        base_url: str = "https://api.github.com",
        tracker: RateLimitTracker | None = None,
    ) -> None:
        self.repo = validate_repo(repo)
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.tracker = tracker if tracker is not None else RateLimitTracker(job_name="paper_gate")
        self._paper_id: str | None = None
        self._last_response_headers: dict[str, str] = {}

    def set_paper_context(self, paper_id: str | None) -> None:
        self._paper_id = paper_id
        if paper_id:
            self.tracker.record_paper(paper_id)

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        self._last_response_headers = {}
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT_S) as resp:
                self._last_response_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                self.tracker.record_http_call(
                    method,
                    resp.headers,
                    status_code=resp.status,
                    paper_id=self._paper_id,
                )
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else None
                return resp.status, parsed
        except urllib.error.HTTPError as exc:
            self.tracker.record_http_call(
                method,
                exc.headers,
                status_code=exc.code,
                paper_id=self._paper_id,
            )
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (403, 429) and "rate limit" in err_body.lower():
                raise GitHubHTTPError(
                    exc.code,
                    f"GitHub API rate limit exceeded on {method} {path}: {exc.code}",
                    rate_limited=True,
                ) from exc
            raise GitHubHTTPError(
                exc.code,
                f"GitHub API {method} {path} failed with HTTP {exc.code}: {err_body[:400]}",
            ) from exc
        except OSError as exc:
            raise GateError(f"GitHub API {method} {path} network error: {exc}") from exc

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        _, data = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}")
        if not isinstance(data, dict):
            raise GateError("unexpected pull request response")
        return data

    def list_pr_files(self, pr_number: int, max_files: int = MAX_PR_FILES) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            _, batch = self.request("GET", f"/repos/{self.repo}/pulls/{pr_number}/files?per_page=100&page={page}")
            if not isinstance(batch, list):
                raise GateError("unexpected pull request files response")
            if not batch:
                break
            files.extend(batch)
            if len(files) > max_files:
                return files
            if len(batch) < 100:
                break
            page += 1
        return files

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        _, data = self.request("GET", f"/repos/{self.repo}/issues/comments/{comment_id}")
        if not isinstance(data, dict):
            raise GateError("unexpected comment response")
        return data

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        validate_sha(commit_sha)
        _, data = self.request("GET", f"/repos/{self.repo}/commits/{commit_sha}/pulls")
        if not isinstance(data, list):
            raise GateError("unexpected commit pulls response")
        return data

    def get_commit(self, commit_sha: str) -> dict[str, Any]:
        validate_sha(commit_sha)
        _, data = self.request("GET", f"/repos/{self.repo}/commits/{commit_sha}")
        if not isinstance(data, dict):
            raise GateError("unexpected commit response")
        return data

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        validate_sha(sha)
        _, data = self.request(
            "PUT",
            f"/repos/{self.repo}/pulls/{pr_number}/merge",
            {"merge_method": "squash", "sha": sha, "commit_title": title, "commit_message": message},
        )
        if not isinstance(data, dict) or not data.get("merged"):
            raise GateError(f"merge API did not confirm merge: {data!r}")
        return data

    def dispatch_pages(self, ref: str = "main") -> None:
        self.request("POST", f"/repos/{self.repo}/actions/workflows/pages.yml/dispatches", {"ref": ref})

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        body: dict[str, Any] = {"ref": ref}
        if inputs:
            body["inputs"] = inputs
        self.request(
            "POST",
            f"/repos/{self.repo}/actions/workflows/trusted_verifications.yml/dispatches",
            body,
        )

    def dispatch_sweep(self, ref: str = "main") -> None:
        self.request("POST", f"/repos/{self.repo}/actions/workflows/paper_gate_sweep.yml/dispatches", {"ref": ref})

    def dispatch_paper_gate(
        self,
        pr_number: int,
        head_sha: str,
        body_hash: str = "",
        *,
        ref: str = "main",
        approval_comment_id: int | None = None,
    ) -> None:
        num = validate_positive_int(pr_number, "pr_number")
        sha = validate_sha(head_sha)
        inputs: dict[str, str] = {"pr_number": str(num), "head_sha": sha}
        if body_hash:
            if not isinstance(body_hash, str) or not BODY_HASH_RE.fullmatch(body_hash):
                raise GateError(f"invalid body_hash: {body_hash!r}")
            inputs["body_hash"] = body_hash
        if approval_comment_id is not None:
            inputs["approval_comment_id"] = str(validate_positive_int(approval_comment_id, "approval_comment_id"))
        self.request(
            "POST",
            f"/repos/{self.repo}/actions/workflows/paper_gate.yml/dispatches",
            {"ref": ref, "inputs": inputs},
        )

    def list_issue_labels(self, pr_number: int) -> list[str]:
        _, data = self.request("GET", f"/repos/{self.repo}/issues/{pr_number}/labels")
        if not isinstance(data, list):
            return []
        return [str(lb.get("name")) for lb in data if isinstance(lb, dict) and lb.get("name")]

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        if labels:
            self.request("POST", f"/repos/{self.repo}/issues/{pr_number}/labels", {"labels": labels})

    def remove_label(self, pr_number: int, label: str) -> None:
        encoded = urllib.parse.quote(label, safe="")
        try:
            self.request("DELETE", f"/repos/{self.repo}/issues/{pr_number}/labels/{encoded}")
        except GateError as exc:
            if "HTTP 404" not in str(exc):
                raise

    def _parse_last_comment_page(self, link_header: str, pr_number: int) -> int | None:
        if not isinstance(link_header, str) or not link_header:
            return None
        base_parts = urllib.parse.urlparse(self.base_url)
        expected_path = f"{base_parts.path.rstrip('/')}/repos/{self.repo}/issues/{pr_number}/comments"
        for part in link_header.split(","):
            m = re.match(r'\s*<([^>]+)>\s*;\s*rel="last"\s*$', part.strip())
            if not m:
                continue
            target = urllib.parse.urlparse(m.group(1))
            if target.scheme != base_parts.scheme or target.netloc != base_parts.netloc:
                continue
            if target.path != expected_path:
                continue
            page_vals = urllib.parse.parse_qs(target.query).get("page")
            if not page_vals or not (page_vals[0].isascii() and page_vals[0].isdigit()):
                continue
            page = int(page_vals[0])
            if 2 <= page <= MAX_COMMENT_LAST_PAGE:
                return page
        return None

    def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
        """Page 1 (oldest 100) plus the last page when `total` or Link rel='last' shows later comments.

        Cost is at most two calls whatever the comment count; a comment on neither page is not seen."""
        base = f"/repos/{self.repo}/issues/{pr_number}/comments?per_page=100&page="
        _, first = self.request("GET", base + "1")
        if not isinstance(first, list):
            return []
        if len(first) < 100:
            return first
        last_page: int | None = None
        if isinstance(total, int) and not isinstance(total, bool):
            last_page = -(-total // 100)
        else:
            last_page = self._parse_last_comment_page(self._last_response_headers.get("link", ""), pr_number)
        if last_page is None or last_page < 2:
            return first
        _, last = self.request("GET", base + str(last_page))
        seen = {c.get("id") for c in first if isinstance(c, dict)}
        return first + [c for c in (last if isinstance(last, list) else []) if isinstance(c, dict) and c.get("id") not in seen]

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        _, data = self.request("POST", f"/repos/{self.repo}/issues/{pr_number}/comments", {"body": body})
        return data if isinstance(data, dict) else {}

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        _, data = self.request("PATCH", f"/repos/{self.repo}/issues/comments/{comment_id}", {"body": body})
        return data if isinstance(data, dict) else {}

    def list_recent_workflow_runs(
        self,
        *,
        actor: str,
        event: str,
        since_iso: str,
        per_page: int = PUSH_RUNS_PER_PAGE,
    ) -> list[dict[str, Any]]:
        actor_login = validate_login(actor)
        if not actor_login:
            raise GateError(f"invalid workflow run actor: {actor!r}")
        if event not in ("issue_comment", "pull_request_target"):
            raise GateError(f"unsupported rate-limit event filter: {event!r}")
        query = (
            f"actor={urllib.parse.quote(actor_login, safe='')}"
            f"&event={urllib.parse.quote(event, safe='')}"
            f"&created={urllib.parse.quote('>=' + since_iso, safe='')}"
            f"&per_page={per_page}"
        )
        _, data = self.request("GET", f"/repos/{self.repo}/actions/workflows/paper_gate.yml/runs?{query}")
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise GateError("unexpected workflow runs response")
        return [r for r in data["workflow_runs"] if isinstance(r, dict)]

    def list_recent_dispatch_runs(self, *, since_iso: str, per_page: int = PUSH_RUNS_PER_PAGE) -> list[dict[str, Any]]:
        query = f"event=workflow_dispatch&created={urllib.parse.quote('>=' + since_iso, safe='')}&per_page={per_page}"
        _, data = self.request("GET", f"/repos/{self.repo}/actions/workflows/paper_gate.yml/runs?{query}")
        if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
            raise GateError("unexpected workflow runs response")
        return [r for r in data["workflow_runs"] if isinstance(r, dict)]

    def list_recent_closed_prs(self, per_page: int = 100) -> list[dict[str, Any]]:
        _, data = self.request(
            "GET",
            f"/repos/{self.repo}/pulls?state=closed&sort=updated&direction=desc&per_page={per_page}",
        )
        if not isinstance(data, list):
            raise GateError("unexpected closed pull requests response")
        return [p for p in data if isinstance(p, dict)]



def _git(
    cwd: Path,
    *args: str,
    check: bool = True,
    no_lazy_fetch: bool = True,
    timeout: float = GIT_TIMEOUT_S,
) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    if no_lazy_fetch:
        env["GIT_NO_LAZY_FETCH"] = "1"
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            check=check,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        sub = args[0] if args else "command"
        raise GateError(f"git {sub} timed out after {timeout}s") from exc


def _is_ghost_user(user: Any) -> bool:
    if not isinstance(user, dict):
        return False
    uid = user.get("id")
    login = user.get("login")
    return uid == GHOST_USER_ID or (isinstance(login, str) and login.lower() == GHOST_USER_LOGIN)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
