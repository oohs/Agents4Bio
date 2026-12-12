#!/usr/bin/env python3
"""Serialized merge worker for passed paper-gate pull requests (KAN-294, scale plan lever 5).

Drains passed PRs strictly sequentially (1 at a time) under a single serialized workflow run,
discovering verdicts exclusively from verified `paper_gate.yml` workflow artifacts, verifying live
PR state, head SHA, `checker_main_sha` staleness, mergeability, trusted reviews, and post-merge
integrity before advancing `expected_base` cleanly.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request
import zipfile

# Ensure scripts/ is importable under `python -I` (isolated mode) after stdlib.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from _paper_gate.common import (  # noqa: E402
    API_TIMEOUT_S,
    BODY_HASH_RE,
    CHECKED_CLAIMS_RE,
    GateError,
    GitHubAPI,
    GitHubHTTPError,
    MERGE_BASE_MODIFIED_TEXT,
    MERGE_STATUS_403,
    MERGE_STATUS_DUP,
    MERGE_STATUS_STALE,
    PMCID_RE,
    SHA_RE,
    STALE_MAIN_MARKER_RE,
    STICKY_MARKER,
    USER_AGENT,
    VALID_VERDICTS,
    _git,
    _parse_iso_utc,
    _sanitize_merge_detail,
    compute_body_hash,
    validate_nonneg_int,
    validate_positive_int,
    validate_repo,
    validate_sha,
)
from _paper_gate.merge import MainRefreshError, _verify_for_merge, refresh_main_checkout  # noqa: E402
from _paper_gate.report import _find_sticky_comment, render_sticky_comment  # noqa: E402
from _paper_gate.telemetry import RateLimitTracker, flush_tracker_outputs  # noqa: E402
from _paper_gate.validation import find_duplicate_ids_on_main, set_checked_claims  # noqa: E402

DEFAULT_REPO = "Harlan144/Agents4Bio"
GATE_WORKFLOW_FILE = "paper_gate.yml"
GATE_WORKFLOW_PATH = ".github/workflows/paper_gate.yml"
GATE_ARTIFACT_NAME = "paper-gate-verdict"
MAX_PR_PAGES = 10
MAX_RUN_PAGES = 5
MAX_REVIEW_PAGES = 10
MAX_EXTERNAL_RACE_RETRIES = 2
MAX_QUEUE_FILE_BYTES = 5 * 1024 * 1024
MAX_ARTIFACT_ZIP_BYTES = 2 * 1024 * 1024
MAX_VERDICT_JSON_BYTES = 1 * 1024 * 1024

ALLOWED_EVENTS = frozenset({"pull_request_target", "issue_comment", "workflow_dispatch"})
TRUSTED_REVIEWER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
CHECKER_PATH_PREFIXES = ("scripts/_paper_gate/", "src/a4b/", "schema/", "registry/", "requirements/")
CHECKER_EXACT_PATHS = frozenset(
    {
        "scripts/ci_paper_gate.py",
        "scripts/check_path_leaks.py",
        "scripts/verify_ci_lockfile.py",
        ".github/workflows/paper_gate.yml",
        "web/build.py",
        "pyproject.toml",
    }
)
TERMINAL_STICKY_STATUSES = frozenset(
    {MERGE_STATUS_403, MERGE_STATUS_DUP, "behind_main", "merge_conflict", "verification_failed"}
)
RE_GATE_STICKY_STATUSES = frozenset({MERGE_STATUS_STALE, "stale_base", "no_passed_verdict"})

ALLOWED_MODES_RE = re.compile(r"^[a-z_]{1,40}$")
RUN_TITLE_RE = re.compile(
    r"^Paper gate #([1-9][0-9]*)(?: @?([0-9a-f]{12,40})(?: ([0-9a-f]{12})(?: (?:id-[0-9]{1,20}|login-[a-z0-9-]{1,39}|none))?)?)?$"
)
STICKY_FOOTER_RE = re.compile(
    r"(?:\A|\n)_mode: ([a-z_]+) · sha: ([0-9a-f]{40})(?: · body: ([0-9a-f]{12}))?(?: · status: ([a-z0-9_]+))?_\Z"
)
PAPER_FOLDER_FILE_RE = re.compile(r"^papers/[^/]+/(PMC[0-9]{1,12})/.+$")
_MAX_UTC = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


class MergeWorkerError(GateError):
    """Raised on malformed verdict metadata or unrecoverable merge worker failure."""


@dataclass(frozen=True)
class VerdictRecord:
    """Validated metadata for a passed pull request queued for serialized merge."""

    pr_number: int
    head_sha: str
    base_sha: str | None = None
    checker_main_sha: str | None = None
    verdict: str = "merge"
    pmcid: str = ""
    body_hash: str | None = None
    mode: str = "new"
    passed_at: datetime | None = None
    queue_order: int | None = None
    event: str = "pull_request_target"
    comment_id: int | None = None
    checked_claims: str = ""
    commit_title: str | None = None
    commit_message: str | None = None
    pmid: str | None = None
    doi: str | None = None


class _SafeArtifactRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip GitHub credentials on cross-origin artifact storage redirects."""

    def __init__(self, allowed_base_scheme: str) -> None:
        self._allowed_base_scheme = allowed_base_scheme

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        target = urllib.parse.urlparse(newurl)
        if target.scheme not in ("https", self._allowed_base_scheme):
            raise MergeWorkerError(f"refused artifact redirect to unsupported scheme {target.scheme!r}")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is None:
            return None
        orig = urllib.parse.urlparse(req.full_url)
        if target.netloc != orig.netloc or target.scheme != orig.scheme:
            for hdr in list(redirected.headers):
                if hdr.lower() in ("authorization", "x-github-api-version"):
                    redirected.remove_header(hdr)
            for hdr in list(redirected.unredirected_hdrs):
                if hdr.lower() in ("authorization", "x-github-api-version"):
                    del redirected.unredirected_hdrs[hdr]
        return redirected


class MergeWorkerGitHubAPI(GitHubAPI):
    """GitHub REST API client extending GitHubAPI with workflow artifact discovery, reviews, refs, and compare."""

    def __init__(
        self,
        repo: str,
        token: str | None = None,
        base_url: str = "https://api.github.com",
        tracker: RateLimitTracker | None = None,
    ) -> None:
        super().__init__(
            repo,
            token=token,
            base_url=base_url,
            tracker=tracker if tracker is not None else RateLimitTracker(job_name="merge-worker"),
        )
        self.last_open_prs_truncated = False
        self.last_runs_truncated = False

    def list_open_prs(self, *, base: str = "main", max_pages: int = MAX_PR_PAGES) -> list[dict[str, Any]]:
        self.last_open_prs_truncated = False
        prs: list[dict[str, Any]] = []
        base_q = urllib.parse.quote(base, safe="")
        for page in range(1, max_pages + 1):
            _, batch = self.request(
                "GET",
                f"/repos/{self.repo}/pulls?state=open&base={base_q}&sort=created&direction=asc&per_page=100&page={page}",
            )
            if not isinstance(batch, list):
                raise MergeWorkerError("unexpected pull requests listing response")
            prs.extend(p for p in batch if isinstance(p, dict))
            if len(batch) < 100:
                return prs
        self.last_open_prs_truncated = True
        print(
            f"::warning::open PR listing hit page cap ({max_pages} pages); remaining PRs deferred to next run",
            file=sys.stderr,
        )
        return prs

    def list_workflow_runs(
        self,
        workflow_file: str = GATE_WORKFLOW_FILE,
        *,
        status: str = "completed",
        max_pages: int = MAX_RUN_PAGES,
    ) -> list[dict[str, Any]]:
        self.last_runs_truncated = False
        runs: list[dict[str, Any]] = []
        wf_q = urllib.parse.quote(workflow_file, safe="")
        st_q = urllib.parse.quote(status, safe="")
        for page in range(1, max_pages + 1):
            _, data = self.request(
                "GET",
                f"/repos/{self.repo}/actions/workflows/{wf_q}/runs?status={st_q}&per_page=100&page={page}",
            )
            if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
                raise MergeWorkerError("unexpected workflow runs listing response")
            batch = [r for r in data["workflow_runs"] if isinstance(r, dict)]
            runs.extend(batch)
            if len(data["workflow_runs"]) < 100:
                return runs
        self.last_runs_truncated = True
        print(
            f"::warning::workflow runs listing hit page cap ({max_pages} pages); older gate runs skipped",
            file=sys.stderr,
        )
        return runs

    def list_workflow_runs_query(
        self,
        workflow_file: str = GATE_WORKFLOW_FILE,
        *,
        event: str | None = None,
        head_sha: str | None = None,
        status: str | None = None,
        created_since: str | None = None,
        max_pages: int = MAX_RUN_PAGES,
    ) -> list[dict[str, Any]]:
        runs: list[dict[str, Any]] = []
        wf_q = urllib.parse.quote(workflow_file, safe="")
        params: list[tuple[str, str]] = []
        if status:
            params.append(("status", status))
        if event:
            params.append(("event", event))
        if head_sha:
            params.append(("head_sha", head_sha))
        if created_since:
            params.append(("created", f">={created_since}"))
        params.append(("per_page", "100"))
        qs = urllib.parse.urlencode(params)
        for page in range(1, max_pages + 1):
            _, data = self.request(
                "GET",
                f"/repos/{self.repo}/actions/workflows/{wf_q}/runs?{qs}&page={page}",
            )
            if not isinstance(data, dict) or not isinstance(data.get("workflow_runs"), list):
                raise MergeWorkerError("unexpected workflow runs listing response")
            batch = [r for r in data["workflow_runs"] if isinstance(r, dict)]
            runs.extend(batch)
            if len(data["workflow_runs"]) < 100:
                return runs
        return runs

    def list_run_artifacts(self, run_id: int) -> list[dict[str, Any]]:
        rid = validate_positive_int(run_id, "run_id")
        _, data = self.request("GET", f"/repos/{self.repo}/actions/runs/{rid}/artifacts?per_page=100")
        if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
            raise MergeWorkerError(f"unexpected artifacts response for run {rid}")
        return [a for a in data["artifacts"] if isinstance(a, dict)]

    def download_artifact_zip(self, artifact_id: int) -> bytes:
        aid = validate_positive_int(artifact_id, "artifact_id")
        path = f"/repos/{self.repo}/actions/artifacts/{aid}/zip"
        url = f"{self.base_url}{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        base_scheme = urllib.parse.urlparse(self.base_url).scheme or "https"
        opener = urllib.request.build_opener(_SafeArtifactRedirectHandler(base_scheme))
        try:
            with opener.open(req, timeout=API_TIMEOUT_S) as resp:
                self.tracker.record_http_call("GET", resp.headers, status_code=resp.status, paper_id=self._paper_id)
                raw = resp.read(MAX_ARTIFACT_ZIP_BYTES + 1)
                if len(raw) > MAX_ARTIFACT_ZIP_BYTES:
                    raise MergeWorkerError(f"artifact {aid} exceeds {MAX_ARTIFACT_ZIP_BYTES} bytes")
                return raw
        except urllib.error.HTTPError as exc:
            self.tracker.record_http_call("GET", exc.headers, status_code=exc.code, paper_id=self._paper_id)
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code in (403, 429) and "rate limit" in err_body.lower():
                raise GitHubHTTPError(
                    exc.code,
                    f"GitHub API rate limit exceeded downloading artifact {aid}: {exc.code}",
                    rate_limited=True,
                ) from exc
            raise GitHubHTTPError(
                exc.code,
                f"GitHub API GET {path} failed with HTTP {exc.code}: {err_body[:400]}",
            ) from exc
        except OSError as exc:
            raise GateError(f"GitHub API GET {path} network error: {exc}") from exc

    def list_pr_reviews(self, pr_number: int, max_pages: int = MAX_REVIEW_PAGES) -> list[dict[str, Any]]:
        reviews: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            _, batch = self.request(
                "GET",
                f"/repos/{self.repo}/pulls/{pr_number}/reviews?per_page=100&page={page}",
            )
            if not isinstance(batch, list):
                raise MergeWorkerError(f"unexpected PR #{pr_number} reviews response")
            reviews.extend(r for r in batch if isinstance(r, dict))
            if len(batch) < 100:
                return reviews
        raise MergeWorkerError(f"PR #{pr_number} reviews exceed {max_pages} pages; refusing unverified merge")

    def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
        clean_ref = ref.lstrip("/")
        if not clean_ref or ".." in clean_ref:
            raise MergeWorkerError(f"invalid git ref name: {ref!r}")
        _, data = self.request("GET", f"/repos/{self.repo}/git/ref/{clean_ref}")
        if not isinstance(data, dict):
            raise MergeWorkerError(f"unexpected git ref response for {clean_ref!r}")
        return data

    def compare_commits(self, base_sha: str, head_sha: str) -> dict[str, Any]:
        validate_sha(base_sha)
        validate_sha(head_sha)
        _, data = self.request("GET", f"/repos/{self.repo}/compare/{base_sha}...{head_sha}")
        if not isinstance(data, dict):
            raise MergeWorkerError("unexpected commit compare response")
        return data


def _validate_optional_sha(raw: Any, label: str) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not SHA_RE.fullmatch(raw):
        raise MergeWorkerError(f"malformed {label}: expected 40-hex SHA, got {raw!r}")
    return raw


def _validate_optional_text(raw: Any, label: str, max_len: int = 1000) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise MergeWorkerError(f"malformed {label}: expected string")
    if len(raw) > max_len or any(ord(ch) < 32 and ch != "\n" or ord(ch) == 127 for ch in raw):
        raise MergeWorkerError(f"malformed {label}: contains control chars or exceeds {max_len} chars")
    return raw


def _parse_timestamp_field(raw: Any, label: str) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    if not isinstance(raw, str):
        raise MergeWorkerError(f"malformed {label}: expected ISO-8601 timestamp string, got {raw!r}")
    dt = _parse_iso_utc(raw.strip())
    if dt is None:
        raise MergeWorkerError(f"malformed {label}: invalid ISO-8601 timestamp {raw!r}")
    return dt


def validate_verdict_record(raw: Any) -> VerdictRecord:
    """Validate and normalize a raw verdict dict or VerdictRecord; fail loudly on malformed fields."""
    if isinstance(raw, VerdictRecord):
        raw_map: dict[str, Any] = {
            "pr_number": raw.pr_number,
            "head_sha": raw.head_sha,
            "base_sha": raw.base_sha,
            "checker_main_sha": raw.checker_main_sha,
            "verdict": raw.verdict,
            "pmcid": raw.pmcid,
            "body_hash": raw.body_hash,
            "mode": raw.mode,
            "passed_at": raw.passed_at,
            "queue_order": raw.queue_order,
            "event": raw.event,
            "comment_id": raw.comment_id,
            "checked_claims": raw.checked_claims,
            "commit_title": raw.commit_title,
            "commit_message": raw.commit_message,
            "pmid": raw.pmid,
            "doi": raw.doi,
        }
    elif isinstance(raw, dict):
        raw_map = raw
    else:
        raise MergeWorkerError(f"malformed verdict entry: expected mapping, got {type(raw).__name__}")

    raw_pr = raw_map.get("pr_number")
    if raw_pr is None or isinstance(raw_pr, bool):
        raise MergeWorkerError(f"malformed verdict metadata: invalid pr_number {raw_pr!r}")
    try:
        pr_number = validate_positive_int(raw_pr, "pr_number")
    except GateError as exc:
        raise MergeWorkerError(f"malformed verdict metadata: {exc}") from exc

    raw_head = raw_map.get("head_sha") if "head_sha" in raw_map else raw_map.get("checked_sha")
    if not isinstance(raw_head, str) or not SHA_RE.fullmatch(raw_head):
        raise MergeWorkerError(f"PR #{pr_number}: malformed verdict head_sha {raw_head!r}")

    base_sha = _validate_optional_sha(raw_map.get("base_sha"), f"PR #{pr_number} base_sha")
    checker_main_sha = _validate_optional_sha(raw_map.get("checker_main_sha"), f"PR #{pr_number} checker_main_sha")
    if base_sha is not None and checker_main_sha is not None and base_sha != checker_main_sha:
        raise MergeWorkerError(f"PR #{pr_number}: conflicting base_sha ({base_sha}) and checker_main_sha ({checker_main_sha})")
    checker_main_sha = checker_main_sha or base_sha
    base_sha = base_sha or checker_main_sha

    raw_verdict = raw_map.get("verdict")
    if not isinstance(raw_verdict, str) or raw_verdict not in VALID_VERDICTS:
        raise MergeWorkerError(f"PR #{pr_number}: malformed verdict token {raw_verdict!r}")

    raw_pmcid = raw_map.get("pmcid")
    pmcid = ""
    if raw_pmcid is not None and raw_pmcid != "":
        if not isinstance(raw_pmcid, str) or not PMCID_RE.fullmatch(raw_pmcid):
            raise MergeWorkerError(f"PR #{pr_number}: malformed pmcid {raw_pmcid!r}")
        pmcid = raw_pmcid

    raw_bh = raw_map.get("body_hash")
    body_hash: str | None = None
    if raw_bh is not None and raw_bh != "":
        if not isinstance(raw_bh, str) or not BODY_HASH_RE.fullmatch(raw_bh):
            raise MergeWorkerError(f"PR #{pr_number}: malformed body_hash {raw_bh!r}")
        body_hash = raw_bh

    raw_mode = raw_map.get("mode")
    mode = "new"
    if raw_mode is not None and raw_mode != "":
        if not isinstance(raw_mode, str) or not ALLOWED_MODES_RE.fullmatch(raw_mode):
            raise MergeWorkerError(f"PR #{pr_number}: malformed mode {raw_mode!r}")
        mode = raw_mode

    ts_raw = raw_map.get("passed_at")
    if ts_raw is None:
        ts_raw = raw_map.get("verdict_at") if "verdict_at" in raw_map else raw_map.get("checked_at")
    passed_at = _parse_timestamp_field(ts_raw, f"PR #{pr_number} passed_at")

    raw_q_order = raw_map.get("queue_order")
    queue_order: int | None = None
    if raw_q_order is not None:
        if isinstance(raw_q_order, bool) or not isinstance(raw_q_order, int):
            raise MergeWorkerError(f"PR #{pr_number}: malformed queue_order {raw_q_order!r}")
        queue_order = raw_q_order

    raw_event = raw_map.get("event")
    event = "pull_request_target"
    if raw_event is not None and raw_event != "":
        if not isinstance(raw_event, str) or raw_event not in ALLOWED_EVENTS:
            raise MergeWorkerError(f"PR #{pr_number}: malformed event {raw_event!r}")
        event = raw_event

    raw_cid = raw_map.get("comment_id") if "comment_id" in raw_map else raw_map.get("approval_comment_id")
    comment_id: int | None = None
    if raw_cid is not None and raw_cid != "":
        try:
            comment_id = validate_positive_int(raw_cid, "comment_id")
        except GateError as exc:
            raise MergeWorkerError(f"PR #{pr_number}: malformed comment_id ({exc})") from exc

    raw_claims = raw_map.get("checked_claims") if "checked_claims" in raw_map else raw_map.get("claims_hash")
    checked_claims = ""
    if raw_claims is not None and raw_claims != "":
        if not isinstance(raw_claims, str) or not CHECKED_CLAIMS_RE.fullmatch(raw_claims):
            raise MergeWorkerError(f"PR #{pr_number}: malformed checked_claims {raw_claims!r}")
        checked_claims = raw_claims

    commit_title = _validate_optional_text(raw_map.get("commit_title"), f"PR #{pr_number} commit_title", max_len=256)
    commit_message = _validate_optional_text(
        raw_map.get("commit_message"), f"PR #{pr_number} commit_message", max_len=4000
    )
    pmid = _validate_optional_text(raw_map.get("pmid"), f"PR #{pr_number} pmid", max_len=64)
    doi = _validate_optional_text(raw_map.get("doi"), f"PR #{pr_number} doi", max_len=256)

    return VerdictRecord(
        pr_number=pr_number,
        head_sha=raw_head,
        base_sha=base_sha,
        checker_main_sha=checker_main_sha,
        verdict=raw_verdict,
        pmcid=pmcid,
        body_hash=body_hash,
        mode=mode,
        passed_at=passed_at,
        queue_order=queue_order,
        event=event,
        comment_id=comment_id,
        checked_claims=checked_claims,
        commit_title=commit_title,
        commit_message=commit_message,
        pmid=pmid,
        doi=doi,
    )


def verdict_sort_key(v: VerdictRecord) -> tuple[datetime, int, int]:
    """Deterministic queue order: oldest passed verdict first, queue_order next, PR number tiebreak."""
    ts = v.passed_at if v.passed_at is not None else _MAX_UTC
    q_ord = v.queue_order if v.queue_order is not None else 0
    return (ts, q_ord, v.pr_number)


def sort_verdicts(verdicts: Sequence[VerdictRecord]) -> list[VerdictRecord]:
    return sorted(verdicts, key=verdict_sort_key)


def blocking_review_reasons(reviews: Sequence[dict[str, Any]]) -> list[str]:
    """Return trusted reviewer labels (OWNER/MEMBER/COLLABORATOR) whose latest decisive review is CHANGES_REQUESTED."""
    ordered: list[tuple[datetime, int, dict[str, Any]]] = []
    for idx, rev in enumerate(reviews):
        if not isinstance(rev, dict):
            continue
        assoc = str(rev.get("author_association") or "").upper()
        if assoc not in TRUSTED_REVIEWER_ASSOCIATIONS:
            continue
        ts = _parse_iso_utc(rev.get("submitted_at") or rev.get("created_at")) or _EPOCH_UTC
        ordered.append((ts, idx, rev))
    ordered.sort(key=lambda item: (item[0], item[1]))

    latest_state: dict[str, tuple[str, str]] = {}
    for _, idx, rev in ordered:
        state = str(rev.get("state") or "").upper()
        if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        user = rev.get("user") if isinstance(rev.get("user"), dict) else {}
        uid = user.get("id")
        login = user.get("login")
        if isinstance(uid, int) and not isinstance(uid, bool):
            key = f"id-{uid}"
        elif isinstance(login, str) and login.strip():
            key = f"login-{login.strip().casefold()}"
        else:
            key = f"idx-{idx}"
        label = str(login) if isinstance(login, str) and login.strip() else key
        latest_state[key] = (state, label)

    return sorted(label for state, label in latest_state.values() if state == "CHANGES_REQUESTED")


def _pr_has_label(pr: dict[str, Any], label: str) -> bool:
    for item in pr.get("labels") or []:
        if isinstance(item, dict) and item.get("name") == label:
            return True
    return False


def _parse_run_title(run: dict[str, Any]) -> tuple[int, str | None, str | None] | None:
    for field in ("display_title", "name"):
        title = run.get(field)
        if not isinstance(title, str):
            continue
        m = RUN_TITLE_RE.fullmatch(title.strip())
        if m:
            return int(m.group(1)), m.group(2), m.group(3)
    return None


def _sha_matches(run_sha: str | None, head_sha: str) -> bool:
    if run_sha is None:
        return True
    if len(run_sha) == 40:
        return run_sha == head_sha
    if len(run_sha) == 12:
        return head_sha.startswith(run_sha)
    return False


def _extract_gate_verdict_from_zip(zip_bytes: bytes) -> dict[str, Any]:
    """Safely extract and parse verdict.json from an artifact zip without path traversal or zip bombs."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except (zipfile.BadZipFile, OSError) as exc:
        raise MergeWorkerError(f"malformed gate verdict artifact zip: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > 5:
            raise MergeWorkerError(f"gate verdict artifact zip has too many entries ({len(infos)})")
        target_info: zipfile.ZipInfo | None = None
        for info in infos:
            if info.is_dir():
                continue
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise MergeWorkerError("gate verdict artifact zip contains a symlink")
            parts = Path(info.filename).parts
            if ".." in parts or info.filename.startswith("/"):
                raise MergeWorkerError(f"unsafe path in gate verdict artifact zip: {info.filename!r}")
            if info.filename == "verdict.json" or parts[-1:] == ("verdict.json",):
                target_info = info
                break
        if target_info is None:
            raise MergeWorkerError("gate verdict artifact zip missing verdict.json")
        if target_info.file_size > MAX_VERDICT_JSON_BYTES:
            raise MergeWorkerError(f"gate verdict JSON exceeds {MAX_VERDICT_JSON_BYTES} bytes")
        with zf.open(target_info, "r") as fh:
            raw = fh.read(MAX_VERDICT_JSON_BYTES + 1)
        if len(raw) > MAX_VERDICT_JSON_BYTES:
            raise MergeWorkerError(f"gate verdict JSON stream exceeds {MAX_VERDICT_JSON_BYTES} bytes")

    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MergeWorkerError(f"malformed gate verdict JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise MergeWorkerError("gate verdict JSON must be an object")
    return loaded


def _git_is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    if not _git_commit_exists(repo_root, ancestor) or not _git_commit_exists(repo_root, descendant):
        return False
    proc = _git(repo_root, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    return proc.returncode == 0


def _is_trusted_gate_run_shape(
    run: dict[str, Any],
    *,
    repo: str,
    target_branch: str,
    pr_number: int,
    head_sha: str,
    repo_root: Path | None = None,
    live_base_sha: str | None = None,
) -> bool:
    if run.get("path") != GATE_WORKFLOW_PATH:
        return False
    event = run.get("event")
    if event not in ALLOWED_EVENTS:
        return False

    if event == "workflow_dispatch":
        if run.get("head_branch") != target_branch:
            return False
        head_repo = run.get("head_repository")
        if isinstance(head_repo, dict) and head_repo.get("full_name") != repo:
            return False
        run_head = run.get("head_sha")
        if not isinstance(run_head, str) or not SHA_RE.fullmatch(run_head):
            return False
        if (
            repo_root is not None
            and live_base_sha is not None
            and _git_commit_exists(repo_root, run_head)
            and _git_commit_exists(repo_root, live_base_sha)
            and not _git_is_ancestor(repo_root, run_head, live_base_sha)
        ):
            return False
    elif event == "issue_comment":
        head_branch = run.get("head_branch")
        if head_branch is not None and head_branch != target_branch:
            return False
        head_repo = run.get("head_repository")
        if isinstance(head_repo, dict) and head_repo.get("full_name") != repo:
            return False
    elif event == "pull_request_target":
        run_head = run.get("head_sha")
        if run_head is not None and run_head != head_sha:
            return False

    parsed = _parse_run_title(run)
    if parsed is not None:
        if parsed[0] != pr_number or not _sha_matches(parsed[1], head_sha):
            return False
    return True


def _is_trusted_gate_run(
    run: dict[str, Any],
    *,
    repo: str,
    target_branch: str,
    pr_number: int,
    head_sha: str,
    repo_root: Path | None = None,
    live_base_sha: str | None = None,
) -> bool:
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return False
    return _is_trusted_gate_run_shape(
        run,
        repo=repo,
        target_branch=target_branch,
        pr_number=pr_number,
        head_sha=head_sha,
        repo_root=repo_root,
        live_base_sha=live_base_sha,
    )


def _validate_gate_artifact(
    artifact: dict[str, Any],
    *,
    pr_number: int,
    head_sha: str,
    run: dict[str, Any],
) -> VerdictRecord:
    if artifact.get("pr_number") != pr_number:
        raise MergeWorkerError(f"PR #{pr_number}: artifact pr_number {artifact.get('pr_number')!r} mismatch")
    if artifact.get("checked_sha") != head_sha:
        raise MergeWorkerError(f"PR #{pr_number}: artifact checked_sha {artifact.get('checked_sha')!r} != {head_sha}")

    run_event = run.get("event")
    art_event = artifact.get("event")
    if art_event != run_event:
        raise MergeWorkerError(f"PR #{pr_number}: artifact event {art_event!r} != run event {run_event!r}")

    checker_main_sha = artifact.get("checker_main_sha")
    if not isinstance(checker_main_sha, str) or not SHA_RE.fullmatch(checker_main_sha):
        raise MergeWorkerError(f"PR #{pr_number}: gate artifact missing valid checker_main_sha ({checker_main_sha!r})")

    if run_event == "issue_comment":
        raw_cid = artifact.get("approval_comment_id")
        if raw_cid is None or isinstance(raw_cid, bool):
            raise MergeWorkerError(f"PR #{pr_number}: issue_comment artifact missing approval_comment_id")

    normalized = dict(artifact)
    normalized.setdefault("passed_at", artifact.get("checked_at") or run.get("updated_at") or run.get("created_at"))
    return validate_verdict_record(normalized)


def _extract_sticky_footer(
    sticky: dict[str, Any] | None,
) -> tuple[str, str | None, str | None, str | None]:
    if sticky is None:
        return "", None, None, None
    body = sticky.get("body") or ""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("<!--")]
    headline = lines[0] if lines else ""
    footer_match = STICKY_FOOTER_RE.search(body.rstrip("\r\n"))
    if not footer_match:
        return headline, None, None, None
    return headline, footer_match.group(2), footer_match.group(3), footer_match.group(4)


def _sticky_blocks_retry(
    comments: list[dict[str, Any]],
    head_sha: str,
    run_ts: datetime | None,
    *,
    live_base_sha: str | None = None,
) -> tuple[bool, str]:
    """Return (blocked, detail) if worker already recorded a terminal failure on this head SHA after the gate run."""
    sticky = _find_sticky_comment(comments)
    if sticky is None:
        return False, ""
    headline, footer_sha, _, footer_status = _extract_sticky_footer(sticky)
    if footer_sha != head_sha:
        return False, ""
    if headline.startswith("**Paper gate passed**") or headline.startswith("**Paper gate passed and merged**"):
        return False, ""
    sticky_ts = _parse_iso_utc(sticky.get("updated_at") or sticky.get("created_at"))
    if footer_status in TERMINAL_STICKY_STATUSES and (run_ts is None or sticky_ts is None or sticky_ts >= run_ts):
        return True, f"already recorded terminal status {footer_status!r} on head {head_sha[:12]}"
    if footer_status in RE_GATE_STICKY_STATUSES and live_base_sha and SHA_RE.fullmatch(live_base_sha):
        m = STALE_MAIN_MARKER_RE.search(sticky.get("body") or "")
        if m and m.group(1) == live_base_sha and (run_ts is None or sticky_ts is None or sticky_ts >= run_ts):
            return True, f"already queued {footer_status!r} re-gate on base {live_base_sha[:12]}"
    return False, ""


def _run_sort_key(run: dict[str, Any]) -> tuple[datetime, int, int]:
    ts = _parse_iso_utc(run.get("updated_at") or run.get("created_at")) or _EPOCH_UTC
    raw_attempt = run.get("run_attempt")
    attempt = raw_attempt if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) and raw_attempt > 0 else 1
    raw_id = run.get("id")
    run_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else 0
    return ts, attempt, run_id


def _pick_latest_verdict_artifact(artifacts: list[dict[str, Any]]) -> dict[str, Any] | None:
    matching = [
        a
        for a in artifacts
        if a.get("name") == GATE_ARTIFACT_NAME
        and not a.get("expired")
        and isinstance(a.get("id"), int)
        and not isinstance(a.get("id"), bool)
        and a["id"] > 0
    ]
    return max(matching, key=lambda a: a["id"], default=None)


def _discover_candidate_verdict(
    api: Any,
    num: int,
    pr: dict[str, Any],
    *,
    runs_sorted: list[dict[str, Any]],
    use_targeted_queries: bool,
    target_branch: str,
    repo_root: Path | None,
    live_base_sha: str | None,
    dispatched_stale: set[tuple[int, str, str]] | None,
    dry_run: bool,
    verdicts: list[VerdictRecord],
    skipped: list[dict[str, Any]],
    errored: list[dict[str, Any]],
) -> None:
    head_sha = str(pr["head"]["sha"])
    pr_comments_total = pr.get("comments") if isinstance(pr.get("comments"), int) else None
    raw_body = pr.get("body")
    pr_body_hash = compute_body_hash(raw_body) if isinstance(raw_body, str) else None
    matched_verdict: VerdictRecord | None = None
    resolved = False
    try:
        if use_targeted_queries:
            pr_runs = api.list_workflow_runs_query(
                GATE_WORKFLOW_FILE, event="pull_request_target", head_sha=head_sha
            )
            candidate_runs = sorted(runs_sorted + pr_runs, key=_run_sort_key, reverse=True)
        else:
            candidate_runs = runs_sorted

        seen_run_ids: set[int] = set()
        comments_cache: list[dict[str, Any]] | None = None

        def _get_pr_comments() -> list[dict[str, Any]]:
            nonlocal comments_cache
            if comments_cache is None and hasattr(api, "list_issue_comments"):
                comments_cache = api.list_issue_comments(num, pr_comments_total)
            return comments_cache or []

        for run in candidate_runs:
            run_id = run.get("id")
            if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
                continue
            if run_id in seen_run_ids:
                continue
            seen_run_ids.add(run_id)

            if not _is_trusted_gate_run_shape(
                run,
                repo=api.repo,
                target_branch=target_branch,
                pr_number=num,
                head_sha=head_sha,
                repo_root=repo_root,
                live_base_sha=live_base_sha,
            ):
                continue

            if not _is_trusted_gate_run(
                run,
                repo=api.repo,
                target_branch=target_branch,
                pr_number=num,
                head_sha=head_sha,
                repo_root=repo_root,
                live_base_sha=live_base_sha,
            ):
                if run.get("status") == "completed" and run.get("conclusion") == "skipped":
                    continue
                parsed_title = _parse_run_title(run)
                belongs_to_pr = (
                    run.get("event") == "pull_request_target"
                    or (parsed_title is not None and parsed_title[0] == num)
                )
                non_ok_art_json: dict[str, Any] | None = None
                try:
                    non_ok_arts = api.list_run_artifacts(run_id)
                    non_ok_art = _pick_latest_verdict_artifact(non_ok_arts)
                    if non_ok_art is not None:
                        zip_bytes = api.download_artifact_zip(non_ok_art["id"])
                        non_ok_art_json = _extract_gate_verdict_from_zip(zip_bytes)
                except GateError as exc:
                    if isinstance(exc, GitHubHTTPError) and exc.rate_limited:
                        raise
                    non_ok_art_json = None
                if non_ok_art_json is not None:
                    if non_ok_art_json.get("pr_number") != num or non_ok_art_json.get("checked_sha") != head_sha:
                        continue
                    belongs_to_pr = True
                if not belongs_to_pr:
                    continue
                if run.get("status") != "completed":
                    skipped.append(
                        {
                            "pr_number": num,
                            "head_sha": head_sha,
                            "reason": "gate_in_progress",
                            "detail": f"gate run {run_id} has status={run.get('status')!r}",
                        }
                    )
                    resolved = True
                    break
                if non_ok_art_json is not None and non_ok_art_json.get("verdict") != "merge":
                    try:
                        rec = _validate_gate_artifact(non_ok_art_json, pr_number=num, head_sha=head_sha, run=run)
                    except MergeWorkerError:
                        rec = None
                    if rec is not None and rec.verdict != "merge":
                        skipped.append(
                            {
                                "pr_number": num,
                                "head_sha": head_sha,
                                "reason": "non_merge_verdict",
                                "detail": f"gate artifact verdict={rec.verdict!r}",
                            }
                        )
                        resolved = True
                        break
                break

            try:
                artifacts = api.list_run_artifacts(run_id)
                art = _pick_latest_verdict_artifact(artifacts)
                if art is None:
                    continue
                zip_bytes = api.download_artifact_zip(art["id"])
                art_json = _extract_gate_verdict_from_zip(zip_bytes)
            except GateError as exc:
                if isinstance(exc, GitHubHTTPError) and exc.rate_limited:
                    raise
                safe_err = _sanitize_merge_detail(str(exc))
                print(f"::error::PR #{num}: {safe_err}", file=sys.stderr)
                errored.append({"pr_number": num, "reason": "artifact_fetch_error", "error": safe_err})
                resolved = True
                break

            if art_json.get("pr_number") != num or art_json.get("checked_sha") != head_sha:
                continue

            try:
                rec = _validate_gate_artifact(art_json, pr_number=num, head_sha=head_sha, run=run)
            except MergeWorkerError as exc:
                safe_err = _sanitize_merge_detail(str(exc))
                print(f"::error::{safe_err}", file=sys.stderr)
                errored.append({"pr_number": num, "reason": "malformed_verdict_metadata", "error": safe_err})
                resolved = True
                break

            if rec.verdict != "merge":
                skipped.append(
                    {
                        "pr_number": num,
                        "head_sha": head_sha,
                        "reason": "non_merge_verdict",
                        "detail": f"gate artifact verdict={rec.verdict!r}",
                    }
                )
                resolved = True
                break

            if hasattr(api, "list_issue_comments"):
                comments = _get_pr_comments()
                run_ts = _parse_iso_utc(run.get("updated_at") or run.get("created_at"))
                blocked, why = _sticky_blocks_retry(
                    comments, head_sha, run_ts, live_base_sha=live_base_sha
                )
                if blocked:
                    skipped.append(
                        {
                            "pr_number": num,
                            "head_sha": head_sha,
                            "reason": "already_reported_outcome",
                            "detail": why,
                        }
                    )
                    resolved = True
                    break

            matched_verdict = rec
            resolved = True
            break

        if matched_verdict is not None:
            verdicts.append(matched_verdict)
        elif not resolved:
            comments = _get_pr_comments() if hasattr(api, "list_issue_comments") else []
            sticky = _find_sticky_comment(comments) if comments else None
            _, footer_sha, _, footer_status = _extract_sticky_footer(sticky)
            sticky_has_regate = footer_sha == head_sha and footer_status in RE_GATE_STICKY_STATUSES
            sticky_terminal = footer_sha == head_sha and footer_status in TERMINAL_STICKY_STATUSES
            if not sticky_terminal and (_pr_has_label(pr, "checked") or sticky_has_regate):
                _record_pr_outcome(
                    api,
                    VerdictRecord(pr_number=num, head_sha=head_sha, body_hash=pr_body_hash),
                    outcome_kind="no_passed_verdict",
                    pmcid="",
                    mode="entry",
                    detail="no usable paper-gate-verdict artifact found for checked PR",
                    pr_comments_total=pr_comments_total,
                    live_base_sha=live_base_sha,
                    dispatched_stale=dispatched_stale,
                    dry_run=dry_run,
                )
            skipped.append(
                {
                    "pr_number": num,
                    "head_sha": head_sha,
                    "reason": "no_passed_verdict",
                    "detail": "no matching passed paper-gate-verdict artifact found",
                }
            )
    except GateError as exc:
        if isinstance(exc, GitHubHTTPError) and exc.rate_limited:
            raise
        safe_err = _sanitize_merge_detail(str(exc))
        print(f"::error::PR #{num}: {safe_err}", file=sys.stderr)
        errored.append({"pr_number": num, "reason": "discovery_error", "error": safe_err})


def discover_passed_verdicts(
    api: Any,
    *,
    target_branch: str = "main",
    pr_number: int | None = None,
    require_checked_label: bool = False,
    repo_root: Path | None = None,
    live_base_sha: str | None = None,
    dispatched_stale: set[tuple[int, str, str]] | None = None,
    dry_run: bool = False,
) -> tuple[list[VerdictRecord], list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover passed PR verdicts from open PRs and verified `paper_gate.yml` workflow artifacts."""
    if pr_number is not None:
        prs = [api.get_pr(pr_number)]
    else:
        prs = api.list_open_prs(base=target_branch)

    verdicts: list[VerdictRecord] = []
    skipped: list[dict[str, Any]] = []
    errored: list[dict[str, Any]] = []

    if getattr(api, "last_open_prs_truncated", False):
        errored.append(
            {
                "pr_number": None,
                "reason": "open_prs_page_cap",
                "error": f"open PR listing exceeded {MAX_PR_PAGES} pages",
            }
        )

    candidates: dict[int, dict[str, Any]] = {}
    for pr in prs:
        if not isinstance(pr, dict):
            errored.append(
                {
                    "pr_number": None,
                    "reason": "malformed_pr_payload",
                    "error": f"expected PR mapping, got {type(pr).__name__}",
                }
            )
            continue
        num = pr.get("number")
        if isinstance(num, bool) or not isinstance(num, int) or num <= 0:
            errored.append({"pr_number": num, "reason": "malformed_pr_payload", "error": f"invalid PR number {num!r}"})
            continue
        head_sha = (pr.get("head") or {}).get("sha") or ""
        if pr.get("merged") is True or pr.get("merged_at"):
            skipped.append({"pr_number": num, "head_sha": head_sha, "reason": "already_merged", "detail": "already merged"})
            continue
        if pr.get("state") != "open":
            skipped.append({"pr_number": num, "head_sha": head_sha, "reason": "not_open", "detail": f"state={pr.get('state')!r}"})
            continue
        if pr.get("draft") is True:
            skipped.append({"pr_number": num, "head_sha": head_sha, "reason": "draft", "detail": "PR is marked draft"})
            continue
        if (pr.get("base") or {}).get("ref") not in (None, target_branch):
            skipped.append(
                {
                    "pr_number": num,
                    "head_sha": head_sha,
                    "reason": "base_not_target",
                    "detail": f"base ref={(pr.get('base') or {}).get('ref')!r}",
                }
            )
            continue
        head_ref = str((pr.get("head") or {}).get("ref") or "")
        if head_ref.startswith("bot/batch-merge-"):
            skipped.append({"pr_number": num, "head_sha": head_sha, "reason": "bot_batch_pr", "detail": f"head ref {head_ref!r}"})
            continue
        if pr_number is None and require_checked_label and not _pr_has_label(pr, "checked"):
            skipped.append(
                {
                    "pr_number": num,
                    "head_sha": head_sha,
                    "reason": "missing_checked_label",
                    "detail": "PR lacks 'checked' label",
                }
            )
            continue
        if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
            errored.append({"pr_number": num, "reason": "malformed_pr_payload", "error": f"invalid head SHA {head_sha!r}"})
            continue
        candidates[num] = pr

    if not candidates:
        return verdicts, skipped, errored

    if live_base_sha is None:
        live_base_sha = _resolve_live_base_sha(api, repo_root, target_branch=target_branch)

    use_targeted_queries = hasattr(api, "list_workflow_runs_query")
    if use_targeted_queries:
        created_since = (datetime.now(timezone.utc) - timedelta(days=8)).strftime("%Y-%m-%d")
        runs: list[dict[str, Any]] = []
        for ev in ("workflow_dispatch", "issue_comment"):
            runs.extend(api.list_workflow_runs_query(GATE_WORKFLOW_FILE, event=ev, created_since=created_since))
    else:
        runs = api.list_workflow_runs(GATE_WORKFLOW_FILE, status="completed")

    runs_sorted = sorted(
        runs,
        key=_run_sort_key,
        reverse=True,
    )

    for num, pr in candidates.items():
        _discover_candidate_verdict(
            api,
            num,
            pr,
            runs_sorted=runs_sorted,
            use_targeted_queries=use_targeted_queries,
            target_branch=target_branch,
            repo_root=repo_root,
            live_base_sha=live_base_sha,
            dispatched_stale=dispatched_stale,
            dry_run=dry_run,
            verdicts=verdicts,
            skipped=skipped,
            errored=errored,
        )

    return verdicts, skipped, errored


def _resolve_live_base_sha(
    api: Any,
    repo_root: Path | None,
    *,
    target_branch: str,
    fallback_sha: str | None = None,
) -> str | None:
    if hasattr(api, "get_ref"):
        ref_data = api.get_ref(f"heads/{target_branch}")
        obj = ref_data.get("object") if isinstance(ref_data, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if isinstance(sha, str):
            if not SHA_RE.fullmatch(sha):
                raise MergeWorkerError(f"malformed live base SHA from get_ref: {sha!r}")
            return sha
    if repo_root is not None and (repo_root / ".git").exists():
        proc = _git(repo_root, "rev-parse", "HEAD", check=False)
        if proc.returncode == 0:
            sha = proc.stdout.decode("ascii", errors="replace").strip()
            if SHA_RE.fullmatch(sha):
                return sha
    return fallback_sha


def _git_commit_exists(repo_root: Path, sha: str) -> bool:
    proc = _git(repo_root, "cat-file", "-e", f"{sha}^{{commit}}", check=False)
    return proc.returncode == 0


def _is_checker_path(path: str) -> bool:
    return path in CHECKER_EXACT_PATHS or any(path.startswith(prefix) for prefix in CHECKER_PATH_PREFIXES)


def _collect_batch_chain(
    batch_transitions: dict[str, dict[str, Any]],
    start_base: str,
    target_base: str,
) -> tuple[bool, set[str], set[str], set[str], set[str]]:
    """Return (reached, pmcids, files, pmids, dois) if start_base reaches target_base via worker merges."""
    if start_base == target_base:
        return True, set(), set(), set(), set()
    pmcids: set[str] = set()
    files: set[str] = set()
    pmids: set[str] = set()
    dois: set[str] = set()
    cur = start_base
    visited: set[str] = set()
    while cur != target_base:
        if cur in visited:
            return False, set(), set(), set(), set()
        visited.add(cur)
        step = batch_transitions.get(cur)
        if step is None:
            return False, set(), set(), set(), set()
        if step.get("pmcid"):
            pmcids.add(step["pmcid"])
        files.update(step.get("files") or ())
        if step.get("pmid"):
            pmids.add(step["pmid"])
        if step.get("doi"):
            dois.add(step["doi"])
        cur = step["next_base"]
    return True, pmcids, files, pmids, dois


def _check_base_move(
    api: Any,
    repo_root: Path | None,
    v: VerdictRecord,
    live_base_sha: str,
    pr_base_sha: str | None,
    batch_transitions: dict[str, dict[str, Any]],
    *,
    pr_files: list[str] | None = None,
    strict_base_match: bool = False,
) -> tuple[bool, str, str]:
    """Check whether checker_main_sha matches or moved safely without requiring re-gate.

    Returns (ok, skip_reason, detail).
    """
    anchor_base = v.checker_main_sha or v.base_sha or pr_base_sha
    if anchor_base is None:
        return False, "stale_base", "missing checker_main_sha anchor"
    if anchor_base == live_base_sha:
        return True, "", ""

    reached, batch_pmcids, batch_files, batch_pmids, batch_dois = _collect_batch_chain(
        batch_transitions, anchor_base, live_base_sha
    )
    if reached:
        if v.pmcid and v.pmcid in batch_pmcids:
            return False, "stale_base", f"same paper {v.pmcid} already merged earlier in queue"
        if v.pmid and v.pmid in batch_pmids:
            return False, "stale_base", f"duplicate PMID {v.pmid} already merged earlier in queue"
        if v.doi and v.doi.lower() in batch_dois:
            return False, "stale_base", f"duplicate DOI {v.doi} already merged earlier in queue"
        if pr_files and any(f in batch_files for f in pr_files):
            return False, "stale_base", "PR touches file already modified earlier in queue"
        if v.pmcid and any(f.startswith("papers/") and f"/{v.pmcid}/" in f for f in batch_files):
            return False, "stale_base", f"target paper folder {v.pmcid} modified earlier in queue"
        return True, "", ""

    if strict_base_match:
        return False, MERGE_STATUS_STALE, f"base moved ({anchor_base[:12]} -> {live_base_sha[:12]}); gate rerun required"

    changed_files: list[str] | None = None
    if repo_root is not None and _git_commit_exists(repo_root, anchor_base) and _git_commit_exists(repo_root, live_base_sha):
        anc = _git(repo_root, "merge-base", "--is-ancestor", anchor_base, live_base_sha, check=False)
        if anc.returncode != 0:
            return False, "stale_base", f"base diverged or was rewritten ({anchor_base[:12]} -> {live_base_sha[:12]})"
        diff_proc = _git(repo_root, "diff", "--name-only", f"{anchor_base}..{live_base_sha}", check=False)
        if diff_proc.returncode != 0:
            return False, "stale_base", "could not diff moved base commits"
        changed_files = [ln.strip() for ln in diff_proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    elif hasattr(api, "compare_commits"):
        try:
            cmp_data = api.compare_commits(anchor_base, live_base_sha)
        except GateError as exc:
            return False, "stale_base", f"could not compare moved base ({exc})"
        status = cmp_data.get("status")
        if status not in ("ahead", "identical"):
            return False, "stale_base", f"base moved non-fast-forward (status={status!r}, {anchor_base[:12]} -> {live_base_sha[:12]})"
        raw_files = cmp_data.get("files")
        if isinstance(raw_files, list):
            changed_files = [
                str(item.get("filename") or "")
                for item in raw_files
                if isinstance(item, dict) and item.get("filename")
            ]

    if not changed_files:
        return False, "stale_base", f"base moved ({anchor_base[:12]} -> {live_base_sha[:12]}) without verifiable clean diff"

    for fname in changed_files:
        if _is_checker_path(fname):
            return False, MERGE_STATUS_STALE, f"base moved across non-paper checker file {fname!r}; gate rerun required"
        m = PAPER_FOLDER_FILE_RE.fullmatch(fname)
        if m:
            if v.pmcid and m.group(1) == v.pmcid:
                return False, "stale_base", f"base moved inside target paper {v.pmcid}; gate rerun required"
            if pr_files and fname in pr_files:
                return False, "stale_base", f"base moved across overlapping file {fname!r}; gate rerun required"

    return True, "", ""


def _read_mergeable_with_single_poll(api: Any, pr_number: int, pr: dict[str, Any]) -> dict[str, Any]:
    if "mergeable" in pr and pr.get("mergeable") is None and pr.get("mergeable_state") in (None, "unknown"):
        return api.get_pr(pr_number)
    return pr


def _verify_post_merge_commit(api: Any, pr_number: int, merge_sha: str, allowed_paths: set[str]) -> None:
    commit = api.get_commit(merge_sha)
    commit_files = commit.get("files")
    if not isinstance(commit_files, list) or not commit_files:
        raise MergeWorkerError(f"PR #{pr_number} merged ({merge_sha}), but commit reported no files")
    touched: list[str] = []
    for item in commit_files:
        if not isinstance(item, dict):
            continue
        if item.get("filename"):
            touched.append(str(item["filename"]))
        if isinstance(item.get("previous_filename"), str) and item["previous_filename"]:
            touched.append(item["previous_filename"])
    outside = [p for p in touched if p not in allowed_paths]
    if not touched or outside:
        raise MergeWorkerError(
            f"PR #{pr_number} merged ({merge_sha}), but touched disallowed path(s): {', '.join(outside[:5])}"
        )


def _skip_entry(v: VerdictRecord, reason: str, detail: str) -> dict[str, Any]:
    safe_detail = _sanitize_merge_detail(detail)
    print(f"::warning::PR #{v.pr_number} skipped ({reason}): {safe_detail}", file=sys.stderr)
    return {
        "pr_number": v.pr_number,
        "head_sha": v.head_sha,
        "base_sha": v.checker_main_sha or v.base_sha,
        "pmcid": v.pmcid,
        "reason": reason,
        "detail": safe_detail,
    }


def _upsert_sticky_comment(api: Any, pr_number: int, body: str, comments_total: int | None = None) -> None:
    if not hasattr(api, "list_issue_comments"):
        return
    comments = api.list_issue_comments(pr_number, comments_total)
    sticky = _find_sticky_comment(comments)
    if sticky is not None and isinstance(sticky.get("id"), int) and hasattr(api, "update_comment"):
        api.update_comment(sticky["id"], body)
    elif hasattr(api, "create_comment"):
        api.create_comment(pr_number, body)


def _record_pr_outcome(
    api: Any,
    v: VerdictRecord,
    *,
    outcome_kind: str,
    pmcid: str,
    mode: str,
    detail: str = "",
    pr_comments_total: int | None = None,
    live_base_sha: str | None = None,
    dispatched_stale: set[tuple[int, str, str]] | None = None,
    dry_run: bool = False,
    add_needs_owner: bool = False,
) -> None:
    """Record merge or terminal skip outcome on the PR (sticky comment, labels, and capped stale re-dispatch)."""
    if dry_run:
        return
    safe_detail = _sanitize_merge_detail(detail)
    body_hash = v.body_hash
    try:
        if outcome_kind == "merged":
            body = render_sticky_comment(
                "merge",
                pmcid,
                v.head_sha,
                {"mode": mode, "merged": True, "body_hash": body_hash, "pr_number": v.pr_number},
            )
            _upsert_sticky_comment(api, v.pr_number, body, pr_comments_total)
            return

        if outcome_kind in ("post_merge_failed", MERGE_STATUS_DUP):
            if hasattr(api, "remove_label"):
                api.remove_label(v.pr_number, "checked")
            if outcome_kind == MERGE_STATUS_DUP and hasattr(api, "add_labels"):
                api.add_labels(v.pr_number, ["needs-owner"])
            body = render_sticky_comment(
                "merge",
                pmcid,
                v.head_sha,
                {
                    "mode": mode,
                    "merged": True,
                    "post_merge_failed": True,
                    "body_hash": body_hash,
                    "pr_number": v.pr_number,
                    "reasons": [safe_detail] if safe_detail else [],
                },
            )
            _upsert_sticky_comment(api, v.pr_number, body, pr_comments_total)
            return

        if outcome_kind in (MERGE_STATUS_STALE, "stale_base", "no_passed_verdict"):
            dispatched_sha: str | None = None
            existing_sticky: dict[str, Any] | None = None
            if live_base_sha and SHA_RE.fullmatch(live_base_sha):
                already_dispatched = dispatched_stale is not None and (v.pr_number, v.head_sha, live_base_sha) in dispatched_stale
                if not already_dispatched and hasattr(api, "list_issue_comments"):
                    existing_comments = api.list_issue_comments(v.pr_number, pr_comments_total)
                    sticky = _find_sticky_comment(existing_comments)
                    existing_sticky = sticky
                    if sticky is not None:
                        m = STALE_MAIN_MARKER_RE.search(sticky.get("body") or "")
                        if m and m.group(1) == live_base_sha:
                            already_dispatched = True
                if not already_dispatched and hasattr(api, "dispatch_paper_gate"):
                    if v.comment_id is not None:
                        try:
                            api.dispatch_paper_gate(
                                v.pr_number, v.head_sha, body_hash or "", approval_comment_id=v.comment_id
                            )
                        except TypeError:
                            api.dispatch_paper_gate(v.pr_number, v.head_sha, body_hash or "")
                    else:
                        api.dispatch_paper_gate(v.pr_number, v.head_sha, body_hash or "")
                    dispatched_sha = live_base_sha
                    if dispatched_stale is not None:
                        dispatched_stale.add((v.pr_number, v.head_sha, live_base_sha))
                elif already_dispatched:
                    dispatched_sha = live_base_sha
            if existing_sticky is not None and dispatched_sha:
                _, ex_sha, _, ex_status = _extract_sticky_footer(existing_sticky)
                ex_m = STALE_MAIN_MARKER_RE.search(existing_sticky.get("body") or "")
                if ex_sha == v.head_sha and ex_status == outcome_kind and ex_m and ex_m.group(1) == dispatched_sha:
                    return
            summary_fields: dict[str, Any] = {
                "mode": mode,
                "stale_checker": outcome_kind == MERGE_STATUS_STALE,
                "stale_base": outcome_kind == "stale_base",
                "no_passed_verdict": outcome_kind == "no_passed_verdict",
                "stale_main_sha": dispatched_sha,
                "body_hash": body_hash,
                "pr_number": v.pr_number,
                "reasons": [safe_detail] if safe_detail else [],
            }
            if outcome_kind in ("stale_base", "no_passed_verdict"):
                summary_fields["worker_status"] = outcome_kind
            body = render_sticky_comment("fail", pmcid, v.head_sha, summary_fields)
            _upsert_sticky_comment(api, v.pr_number, body, pr_comments_total)
            return

        if outcome_kind in (MERGE_STATUS_403, "behind_main"):
            if hasattr(api, "remove_label"):
                api.remove_label(v.pr_number, "checked")
            payload_flags = (
                {"merge_403": True}
                if outcome_kind == MERGE_STATUS_403
                else {"behind_main": True, "worker_status": "behind_main"}
            )
            body = render_sticky_comment(
                "fail",
                pmcid,
                v.head_sha,
                {
                    "mode": mode,
                    **payload_flags,
                    "body_hash": body_hash,
                    "pr_number": v.pr_number,
                    "reasons": [safe_detail] if safe_detail else [],
                },
            )
            _upsert_sticky_comment(api, v.pr_number, body, pr_comments_total)
            return

        if outcome_kind in ("merge_conflict", "verification_failed"):
            if hasattr(api, "remove_label"):
                api.remove_label(v.pr_number, "checked")
            if add_needs_owner and hasattr(api, "add_labels"):
                api.add_labels(v.pr_number, ["needs-owner"])
            body = render_sticky_comment(
                "fail",
                pmcid,
                v.head_sha,
                {
                    "mode": mode,
                    "worker_status": outcome_kind,
                    "body_hash": body_hash,
                    "pr_number": v.pr_number,
                    "reasons": [safe_detail] if safe_detail else [],
                },
            )
            _upsert_sticky_comment(api, v.pr_number, body, pr_comments_total)
    except GateError as exc:
        print(
            f"::warning::PR #{v.pr_number}: failed to record {outcome_kind} outcome on PR: {_sanitize_merge_detail(str(exc))}",
            file=sys.stderr,
        )


def _evaluate_and_merge_one(
    api: Any,
    v: VerdictRecord,
    *,
    repo_root: Path | None,
    target_branch: str,
    merged_prs: set[int],
    merged_sink: list[dict[str, Any]],
    errored_sink: list[dict[str, Any]],
    batch_transitions: dict[str, dict[str, Any]],
    expected_base: str | None,
    dispatched_stale: set[tuple[int, str, str]],
    dry_run: bool,
    refresh_main: bool,
    verify_repo: bool,
    verify_post_merge: bool,
    remote_url: str | None,
    allow_local_remote: bool,
    owner_login: str | None,
    max_external_race_retries: int,
    strict_base_match: bool,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """Evaluate readiness and squash-merge one PR sequentially.

    Records a merge immediately once GitHub returns a merge SHA (before post-merge checks).
    Returns (outcome, record, new_expected_base).
    """
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(v.pmcid or f"PR#{v.pr_number}")

    if v.pr_number in merged_prs:
        return "skipped", _skip_entry(v, "already_merged", "already merged earlier in this worker run"), expected_base

    if v.verdict != "merge":
        return "skipped", _skip_entry(v, "non_merge_verdict", f"verdict={v.verdict!r}"), expected_base

    clone_url = remote_url or f"https://github.com/{api.repo}.git"

    for attempt in range(max_external_race_retries + 1):
        if refresh_main and repo_root is not None:
            refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)

        pr = api.get_pr(v.pr_number)
        pr_comments_total = pr.get("comments") if isinstance(pr.get("comments"), int) else None
        if pr.get("merged") is True or pr.get("merged_at"):
            return "skipped", _skip_entry(v, "already_merged", "PR is already merged on GitHub"), expected_base
        if pr.get("state") != "open":
            return "skipped", _skip_entry(v, "not_open", f"state={pr.get('state')!r}"), expected_base
        if pr.get("draft") is True:
            return "skipped", _skip_entry(v, "draft", "PR is marked draft"), expected_base
        if (pr.get("base") or {}).get("ref") not in (None, target_branch):
            return (
                "skipped",
                _skip_entry(v, "base_not_target", f"base ref={(pr.get('base') or {}).get('ref')!r}"),
                expected_base,
            )

        live_head = (pr.get("head") or {}).get("sha")
        if not isinstance(live_head, str) or not SHA_RE.fullmatch(live_head):
            raise MergeWorkerError(f"PR #{v.pr_number}: malformed live head SHA {live_head!r}")
        if live_head != v.head_sha:
            return (
                "skipped",
                _skip_entry(v, "head_moved", f"live head {live_head} != passed {v.head_sha}"),
                expected_base,
            )

        if v.body_hash is not None:
            live_bh = compute_body_hash(pr.get("body"))
            if live_bh != v.body_hash:
                return (
                    "skipped",
                    _skip_entry(v, "body_changed", f"PR body hash {live_bh} != passed {v.body_hash}"),
                    expected_base,
                )

        pr = _read_mergeable_with_single_poll(api, v.pr_number, pr)
        live_head_after = (pr.get("head") or {}).get("sha")
        if live_head_after != v.head_sha:
            return (
                "skipped",
                _skip_entry(v, "head_moved", f"live head {live_head_after} != passed {v.head_sha}"),
                expected_base,
            )
        if pr.get("draft") is True or pr.get("mergeable_state") == "draft":
            return "skipped", _skip_entry(v, "draft", "PR is draft"), expected_base
        if pr.get("mergeable_state") == "dirty" or ("mergeable" in pr and pr.get("mergeable") is False):
            detail = f"mergeable={pr.get('mergeable')!r}, state={pr.get('mergeable_state')!r}"
            _record_pr_outcome(
                api, v, outcome_kind="merge_conflict", pmcid=v.pmcid, mode=v.mode,
                detail=detail, pr_comments_total=pr_comments_total, dry_run=dry_run,
            )
            return "skipped", _skip_entry(v, "merge_conflict", detail), expected_base
        if "mergeable" in pr and pr.get("mergeable") is None:
            return "skipped", _skip_entry(v, "mergeable_unknown", "GitHub mergeable status remained unknown"), expected_base
        if pr.get("mergeable_state") == "blocked":
            return "skipped", _skip_entry(v, "blocked", "PR mergeable_state is blocked"), expected_base
        if pr.get("mergeable_state") == "behind":
            detail = "PR branch is behind main and requires contributor branch update"
            _record_pr_outcome(
                api, v, outcome_kind="behind_main", pmcid=v.pmcid, mode=v.mode,
                detail=detail, pr_comments_total=pr_comments_total, dry_run=dry_run,
            )
            return "skipped", _skip_entry(v, "stale_base", detail), expected_base

        unresolved_threads = pr.get("unresolved_review_threads")
        if isinstance(unresolved_threads, int) and not isinstance(unresolved_threads, bool) and unresolved_threads > 0:
            return (
                "skipped",
                _skip_entry(v, "unresolved_review_threads", f"{unresolved_threads} unresolved review thread(s)"),
                expected_base,
            )

        if hasattr(api, "list_pr_reviews"):
            reviews = api.list_pr_reviews(v.pr_number)
            blockers = blocking_review_reasons(reviews)
            if blockers:
                return (
                    "skipped",
                    _skip_entry(v, "changes_requested", f"unresolved CHANGES_REQUESTED from {', '.join(blockers)}"),
                    expected_base,
                )

        pr_base_sha = (pr.get("base") or {}).get("sha")
        if pr_base_sha is not None and (not isinstance(pr_base_sha, str) or not SHA_RE.fullmatch(pr_base_sha)):
            pr_base_sha = None
        live_base_sha = _resolve_live_base_sha(
            api, repo_root, target_branch=target_branch, fallback_sha=pr_base_sha or expected_base or v.checker_main_sha
        )
        if live_base_sha is not None:
            base_ok, base_reason, base_why = _check_base_move(
                api,
                repo_root if verify_repo else None,
                v,
                live_base_sha,
                pr_base_sha,
                batch_transitions,
                strict_base_match=strict_base_match,
            )
            if not base_ok:
                if base_reason == MERGE_STATUS_STALE:
                    _record_pr_outcome(
                        api, v, outcome_kind=MERGE_STATUS_STALE, pmcid=v.pmcid, mode=v.mode,
                        detail=base_why, pr_comments_total=pr_comments_total,
                        live_base_sha=live_base_sha, dispatched_stale=dispatched_stale, dry_run=dry_run,
                    )
                elif base_reason == "stale_base":
                    if base_why.startswith("duplicate PMID ") or base_why.startswith("duplicate DOI "):
                        _record_pr_outcome(
                            api, v, outcome_kind="verification_failed", pmcid=v.pmcid, mode=v.mode,
                            detail=base_why, pr_comments_total=pr_comments_total, dry_run=dry_run,
                            add_needs_owner=True,
                        )
                    else:
                        _record_pr_outcome(
                            api, v, outcome_kind="stale_base", pmcid=v.pmcid, mode=v.mode,
                            detail=base_why, pr_comments_total=pr_comments_total,
                            live_base_sha=live_base_sha, dispatched_stale=dispatched_stale, dry_run=dry_run,
                        )
                return "skipped", _skip_entry(v, base_reason, base_why), expected_base

        title = v.commit_title or f"Merge paper {v.pmcid or f'PR #{v.pr_number}'} (#{v.pr_number})"
        message = v.commit_message or f"Automated serialized merge worker for {v.pmcid or f'PR #{v.pr_number}'} (PR #{v.pr_number})."
        allowed_paths: set[str] | None = None
        cls_pmcid = v.pmcid
        cls_mode = v.mode
        head_pmid = v.pmid
        head_doi = v.doi.lower() if v.doi else None
        cls_folder = ""

        if verify_repo and repo_root is not None:
            try:
                set_checked_claims(v.checked_claims)
                cls, title, message, _, head_ids = _verify_for_merge(
                    api,
                    repo_root,
                    v.pr_number,
                    v.head_sha,
                    v.event,
                    comment_id=v.comment_id,
                    remote_url=remote_url,
                    allow_local_remote=allow_local_remote,
                    owner_login=owner_login,
                    refresh_main=False,
                )
            except GateError as exc:
                if isinstance(exc, GitHubHTTPError) and exc.rate_limited:
                    raise
                if isinstance(exc, MainRefreshError):
                    raise
                is_dup = "duplicate on fresh main" in str(exc)
                reason = "stale_base" if is_dup else "verification_failed"
                _record_pr_outcome(
                    api, v, outcome_kind="verification_failed", pmcid=v.pmcid, mode=v.mode,
                    detail=str(exc), pr_comments_total=pr_comments_total, dry_run=dry_run,
                    add_needs_owner=is_dup,
                )
                return "skipped", _skip_entry(v, reason, str(exc)), expected_base
            finally:
                set_checked_claims("")
            allowed_paths = {str(f.get("filename") or "") for f in cls.files_by_name.values() if f.get("filename")}
            cls_pmcid = cls.pmcid or v.pmcid
            cls_mode = cls.kind
            cls_folder = cls.folder
            head_pmid = head_ids.get("pmid") or head_pmid
            head_doi = (head_ids.get("doi") or head_doi or "").lower() or None

            if live_base_sha is not None and _git_commit_exists(repo_root, live_base_sha) and _git_commit_exists(repo_root, v.head_sha):
                mt = _git(repo_root, "merge-tree", "--write-tree", live_base_sha, v.head_sha, check=False)
                if mt.returncode != 0:
                    detail = "git merge-tree reported conflict against live base"
                    _record_pr_outcome(
                        api, v, outcome_kind="merge_conflict", pmcid=cls_pmcid, mode=cls_mode,
                        detail=detail, pr_comments_total=pr_comments_total, dry_run=dry_run,
                    )
                    return "skipped", _skip_entry(v, "merge_conflict", detail), expected_base

        if dry_run:
            return (
                "dry_run_ready",
                {
                    "pr_number": v.pr_number,
                    "head_sha": v.head_sha,
                    "base_sha": live_base_sha or v.checker_main_sha or v.base_sha,
                    "pmcid": cls_pmcid,
                    "mode": cls_mode,
                    "dry_run": True,
                },
                expected_base,
            )

        try:
            merge_resp = api.merge_pr(v.pr_number, v.head_sha, title, message)
        except GitHubHTTPError as exc:
            if exc.rate_limited:
                raise
            if exc.status_code == 403:
                _record_pr_outcome(
                    api, v, outcome_kind=MERGE_STATUS_403, pmcid=cls_pmcid, mode=cls_mode,
                    detail=str(exc), pr_comments_total=pr_comments_total, dry_run=dry_run,
                )
                return "skipped", _skip_entry(v, MERGE_STATUS_403, str(exc)), expected_base
            if exc.status_code in (409, 422):
                _record_pr_outcome(
                    api, v, outcome_kind="merge_conflict", pmcid=cls_pmcid, mode=cls_mode,
                    detail=str(exc), pr_comments_total=pr_comments_total, dry_run=dry_run,
                )
                return "skipped", _skip_entry(v, "merge_conflict", str(exc)), expected_base
            if exc.status_code == 405 and MERGE_BASE_MODIFIED_TEXT in str(exc):
                if attempt < max_external_race_retries:
                    print(
                        f"::warning::PR #{v.pr_number}: external base move detected during merge "
                        f"(retry {attempt + 1}/{max_external_race_retries})",
                        file=sys.stderr,
                    )
                    continue
                race_base = _resolve_live_base_sha(
                    api, repo_root, target_branch=target_branch, fallback_sha=live_base_sha or expected_base
                )
                detail = f"base modified repeatedly ({max_external_race_retries} retries exhausted)"
                _record_pr_outcome(
                    api, v, outcome_kind="stale_base", pmcid=cls_pmcid, mode=cls_mode,
                    detail=detail, pr_comments_total=pr_comments_total,
                    live_base_sha=race_base, dispatched_stale=dispatched_stale, dry_run=dry_run,
                )
                return (
                    "skipped",
                    _skip_entry(v, "stale_base", detail),
                    expected_base,
                )
            raise MergeWorkerError(f"PR #{v.pr_number}: merge failed with HTTP {exc.status_code}: {exc}") from exc

        merge_sha = merge_resp.get("sha")
        if not merge_resp.get("merged") or not isinstance(merge_sha, str) or not SHA_RE.fullmatch(merge_sha):
            raise MergeWorkerError(f"PR #{v.pr_number}: merge response missing valid sha ({merge_resp!r})")

        # Record the landed merge immediately before any post-merge checks so a later error never hides it.
        merged_entry = {
            "pr_number": v.pr_number,
            "head_sha": v.head_sha,
            "passed_base_sha": v.checker_main_sha or v.base_sha,
            "merged_onto_base_sha": live_base_sha,
            "merge_sha": merge_sha,
            "pmcid": cls_pmcid,
            "mode": cls_mode,
        }
        merged_sink.append(merged_entry)
        merged_prs.add(v.pr_number)
        if live_base_sha is not None:
            batch_transitions[live_base_sha] = {
                "next_base": merge_sha,
                "pmcid": cls_pmcid,
                "files": allowed_paths or set(),
                "pmid": head_pmid,
                "doi": head_doi,
            }

        try:
            if verify_post_merge and allowed_paths is not None and hasattr(api, "get_commit"):
                _verify_post_merge_commit(api, v.pr_number, merge_sha, allowed_paths)

            if refresh_main and repo_root is not None and cls_mode in ("new", "new_with_data"):
                refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
                dup_problems = find_duplicate_ids_on_main(
                    repo_root, cls_pmcid, head_pmid, head_doi, exclude_folder=cls_folder,
                )
                if dup_problems:
                    raise MergeWorkerError(
                        f"PR #{v.pr_number} WAS MERGED ({merge_sha}), but {MERGE_STATUS_DUP}: {'; '.join(dup_problems)}"
                    )
        except GateError as exc:
            safe_err = _sanitize_merge_detail(str(exc))
            print(f"::error::{safe_err}", file=sys.stderr)
            outcome_kind = MERGE_STATUS_DUP if MERGE_STATUS_DUP in str(exc) else "post_merge_failed"
            _record_pr_outcome(
                api, v, outcome_kind=outcome_kind, pmcid=cls_pmcid, mode=cls_mode,
                detail=safe_err, pr_comments_total=pr_comments_total, dry_run=dry_run,
            )
            errored_sink.append(
                {
                    "pr_number": v.pr_number,
                    "head_sha": v.head_sha,
                    "merge_sha": merge_sha,
                    "reason": outcome_kind,
                    "error": safe_err,
                }
            )
            if (isinstance(exc, GitHubHTTPError) and exc.rate_limited) or "rate limit" in str(exc).lower() or isinstance(exc, MainRefreshError):
                raise
            return "merged_with_error", merged_entry, merge_sha

        _record_pr_outcome(
            api, v, outcome_kind="merged", pmcid=cls_pmcid, mode=cls_mode,
            pr_comments_total=pr_comments_total, dry_run=dry_run,
        )
        return "merged", merged_entry, merge_sha

    return "skipped", _skip_entry(v, "stale_base", "merge retries exhausted"), expected_base


def run_merge_worker(
    api: Any,
    *,
    queue: Sequence[VerdictRecord | dict[str, Any]] | None = None,
    repo_root: Path | None = None,
    target_branch: str = "main",
    pr_number: int | None = None,
    require_checked_label: bool = False,
    dry_run: bool = False,
    refresh_main: bool = False,
    verify_repo: bool | None = None,
    verify_post_merge: bool | None = None,
    dispatch_after_merge: bool = True,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    max_external_race_retries: int = MAX_EXTERNAL_RACE_RETRIES,
    strict_base_match: bool = False,
) -> dict[str, Any]:
    """Drain passed PRs strictly sequentially and return structured merge/skip/error summary."""
    use_verify_repo = True if verify_repo is None else verify_repo
    if use_verify_repo and (repo_root is None or not (repo_root / ".git").exists()):
        raise MergeWorkerError("a git checkout (--repo-root) is required when verify_repo is enabled")
    use_verify_post = use_verify_repo if verify_post_merge is None else verify_post_merge

    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    valid_verdicts: list[VerdictRecord] = []
    skipped: list[dict[str, Any]] = []
    errored: list[dict[str, Any]] = []
    merged: list[dict[str, Any]] = []
    ready: list[dict[str, Any]] = []
    ordered: list[VerdictRecord] = []
    initial_base_sha: str | None = None
    expected_base: str | None = None
    pages_dispatched = False
    tv_dispatched = False

    try:
        if refresh_main and repo_root is not None:
            refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)

        initial_base_sha = _resolve_live_base_sha(api, repo_root if use_verify_repo else None, target_branch=target_branch)
        expected_base = initial_base_sha
        dispatched_stale: set[tuple[int, str, str]] = set()

        if queue is not None:
            for item in queue:
                try:
                    rec = validate_verdict_record(item)
                except MergeWorkerError as exc:
                    raw_num = item.get("pr_number") if isinstance(item, dict) else None
                    safe_err = _sanitize_merge_detail(str(exc))
                    print(f"::error::{safe_err}", file=sys.stderr)
                    errored.append({"pr_number": raw_num, "reason": "malformed_verdict_metadata", "error": safe_err})
                    continue
                if pr_number is not None and rec.pr_number != pr_number:
                    skipped.append(
                        {
                            "pr_number": rec.pr_number,
                            "head_sha": rec.head_sha,
                            "reason": "pr_filter_excluded",
                            "detail": f"filtered by --pr {pr_number}",
                        }
                    )
                    continue
                valid_verdicts.append(rec)
        else:
            discovered, disc_skipped, disc_errored = discover_passed_verdicts(
                api,
                target_branch=target_branch,
                pr_number=pr_number,
                require_checked_label=require_checked_label,
                repo_root=repo_root if use_verify_repo else None,
                live_base_sha=initial_base_sha,
                dispatched_stale=dispatched_stale,
                dry_run=dry_run,
            )
            valid_verdicts.extend(discovered)
            skipped.extend(disc_skipped)
            errored.extend(disc_errored)

        ordered = sort_verdicts(valid_verdicts)
        tracker = getattr(api, "tracker", None)
        if tracker is not None:
            tracker.set_papers_count(len(ordered))

        merged_prs: set[int] = set()
        batch_transitions: dict[str, dict[str, Any]] = {}

        for rec in ordered:
            try:
                outcome, entry, expected_base = _evaluate_and_merge_one(
                    api,
                    rec,
                    repo_root=repo_root,
                    target_branch=target_branch,
                    merged_prs=merged_prs,
                    merged_sink=merged,
                    errored_sink=errored,
                    batch_transitions=batch_transitions,
                    expected_base=expected_base,
                    dispatched_stale=dispatched_stale,
                    dry_run=dry_run,
                    refresh_main=refresh_main,
                    verify_repo=use_verify_repo,
                    verify_post_merge=use_verify_post,
                    remote_url=remote_url,
                    allow_local_remote=allow_local_remote,
                    owner_login=owner_login,
                    max_external_race_retries=max_external_race_retries,
                    strict_base_match=strict_base_match,
                )
            except GateError as exc:
                safe_err = _sanitize_merge_detail(str(exc))
                if not any(e.get("pr_number") == rec.pr_number and e.get("merge_sha") for e in errored):
                    print(f"::error::{safe_err}", file=sys.stderr)
                    errored.append({"pr_number": rec.pr_number, "head_sha": rec.head_sha, "reason": "merge_error", "error": safe_err})
                is_rate_limit = (isinstance(exc, GitHubHTTPError) and exc.rate_limited) or "rate limit" in str(exc).lower()
                if is_rate_limit or isinstance(exc, MainRefreshError):
                    break
                continue
            if outcome == "dry_run_ready" and entry is not None:
                ready.append(entry)
            elif outcome == "skipped" and entry is not None:
                skipped.append(entry)
    except GateError as exc:
        safe_err = _sanitize_merge_detail(str(exc))
        print(f"::error::{safe_err}", file=sys.stderr)
        errored.append({"pr_number": None, "reason": "worker_error", "error": safe_err})
    finally:
        if merged and not dry_run and dispatch_after_merge:
            if hasattr(api, "dispatch_pages"):
                try:
                    api.dispatch_pages(target_branch)
                    pages_dispatched = True
                except GateError as exc:
                    print(f"::warning::Pages dispatch failed after merge batch: {_sanitize_merge_detail(str(exc))}", file=sys.stderr)
            paper_ids = [
                m["pmcid"]
                for m in merged
                if m.get("pmcid") and m.get("mode") in ("new", "new_with_data", "edit")
            ]
            if paper_ids and hasattr(api, "dispatch_trusted_verifications"):
                try:
                    api.dispatch_trusted_verifications(
                        target_branch, {"paper_ids": " ".join(paper_ids), "reconcile": "true"}
                    )
                    tv_dispatched = True
                except GateError as exc:
                    print(
                        f"::warning::Trusted verifications dispatch failed after merge batch: {_sanitize_merge_detail(str(exc))}",
                        file=sys.stderr,
                    )
        if hasattr(api, "set_paper_context"):
            api.set_paper_context(None)

    return {
        "status": "error" if errored else "ok",
        "dry_run": dry_run,
        "initial_base_sha": initial_base_sha,
        "final_base_sha": expected_base,
        "queued_count": len(ordered) + sum(1 for e in errored if e.get("reason") == "malformed_verdict_metadata"),
        "merged_count": len(merged),
        "skipped_count": len(skipped),
        "errored_count": len(errored),
        "ready_count": len(ready),
        "merged": merged,
        "skipped": skipped,
        "errored": errored,
        "ready": ready,
        "pages_dispatched": pages_dispatched,
        "trusted_verifications_dispatched": tv_dispatched,
    }


def load_queue_file(path: Path) -> list[dict[str, Any]]:
    """Load and validate top-level structure of a JSON verdict queue file."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise MergeWorkerError(f"cannot read queue file {path}: {exc}") from exc
    if size > MAX_QUEUE_FILE_BYTES:
        raise MergeWorkerError(f"queue file {path} exceeds {MAX_QUEUE_FILE_BYTES} bytes")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MergeWorkerError(f"malformed queue file {path}: {exc}") from exc
    if isinstance(loaded, dict) and isinstance(loaded.get("queue"), list):
        return loaded["queue"]
    if isinstance(loaded, list):
        return loaded
    raise MergeWorkerError(f"malformed queue file {path}: expected JSON list or {{\"queue\": [...]}}")


def write_worker_github_output(output_path: str | Path | None, summary: dict[str, Any]) -> None:
    if not output_path:
        return
    status = summary.get("status")
    if status not in ("ok", "error"):
        raise MergeWorkerError(f"unsafe worker status token: {status!r}")
    final_sha = summary.get("final_base_sha") or ""
    if final_sha and not SHA_RE.fullmatch(str(final_sha)):
        raise MergeWorkerError(f"unsafe final_base_sha token: {final_sha!r}")
    rows = {
        "status": str(status),
        "merged_count": str(validate_nonneg_int(summary.get("merged_count", 0), "merged_count")),
        "skipped_count": str(validate_nonneg_int(summary.get("skipped_count", 0), "skipped_count")),
        "errored_count": str(validate_nonneg_int(summary.get("errored_count", 0), "errored_count")),
        "pages_dispatched": "true" if summary.get("pages_dispatched") else "false",
        "final_base_sha": str(final_sha),
    }
    lines = [f"{k}={v}\n" for k, v in rows.items()]
    with open(output_path, "a", encoding="utf-8") as fh:
        fh.writelines(lines)


def _format_step_summary(summary: dict[str, Any]) -> str:
    lines = [
        "### Serialized Merge Worker Summary",
        "",
        (
            f"- Status: `{summary['status']}` | Queued: {summary['queued_count']} | "
            f"Merged: {summary['merged_count']} | Skipped: {summary['skipped_count']} | "
            f"Errored: {summary['errored_count']} | Pages dispatched: `{summary['pages_dispatched']}`"
        ),
    ]
    if summary.get("merged"):
        lines.append("")
        lines.append("| PR | PMCID | Head SHA | Merge SHA |")
        lines.append("|---|---|---|---|")
        for m in summary["merged"]:
            lines.append(f"| #{m['pr_number']} | `{m.get('pmcid') or '-'}` | `{str(m['head_sha'])[:12]}` | `{str(m['merge_sha'])[:12]}` |")
    if summary.get("skipped"):
        lines.append("")
        lines.append("| Skipped PR | Reason | Detail |")
        lines.append("|---|---|---|")
        for s in summary["skipped"]:
            detail = _sanitize_merge_detail(str(s.get("detail") or ""))
            lines.append(f"| #{s['pr_number']} | `{s['reason']}` | {detail} |")
    if summary.get("errored"):
        lines.append("")
        lines.append("| Errored PR | Reason | Error |")
        lines.append("|---|---|---|")
        for e in summary["errored"]:
            err = _sanitize_merge_detail(str(e.get("error") or ""))
            lines.append(f"| {e.get('pr_number')} | `{e['reason']}` | {err} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="merge_worker.py")
    parser.add_argument("--repo", default=os.environ.get("GH_REPO") or DEFAULT_REPO)
    parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument("--target-branch", default="main")
    parser.add_argument("--pr", default=None)
    parser.add_argument("--queue-file", type=Path, default=None)
    parser.add_argument("--require-checked-label", action="store_true")
    parser.add_argument("--refresh-main", action="store_true")
    parser.add_argument("--strict-base-match", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-dispatch", action="store_true")
    parser.add_argument("--summary-out", type=Path, default=None)
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    parser.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN")
    api: MergeWorkerGitHubAPI | None = None
    summary: dict[str, Any] = {
        "status": "error",
        "dry_run": args.dry_run,
        "initial_base_sha": None,
        "final_base_sha": None,
        "queued_count": 0,
        "merged_count": 0,
        "skipped_count": 0,
        "errored_count": 0,
        "ready_count": 0,
        "merged": [],
        "skipped": [],
        "errored": [],
        "ready": [],
        "pages_dispatched": False,
        "trusted_verifications_dispatched": False,
    }
    exit_code = 1
    try:
        validate_repo(args.repo)
        pr_num = validate_positive_int(args.pr, "pr") if args.pr not in (None, "") else None
        queue = load_queue_file(args.queue_file) if args.queue_file is not None else None
        api = MergeWorkerGitHubAPI(args.repo, token=token)
        summary = run_merge_worker(
            api,
            queue=queue,
            repo_root=args.repo_root.resolve() if args.repo_root is not None else None,
            target_branch=args.target_branch,
            pr_number=pr_num,
            require_checked_label=args.require_checked_label,
            dry_run=args.dry_run,
            refresh_main=args.refresh_main,
            verify_repo=not args.dry_run or args.repo_root is not None,
            dispatch_after_merge=not args.no_dispatch,
            strict_base_match=args.strict_base_match,
        )
        exit_code = 1 if summary["errored"] else 0
    except GateError as exc:
        safe_err = _sanitize_merge_detail(str(exc))
        print(f"::error::{safe_err}", file=sys.stderr)
        summary["errored"] = [{"pr_number": None, "reason": "worker_error", "error": safe_err}]
        summary["errored_count"] = 1
        exit_code = 1
    except Exception as exc:
        safe_err = _sanitize_merge_detail(f"{type(exc).__name__}: {exc}")
        print(f"::error::{safe_err}", file=sys.stderr)
        summary["errored"] = [{"pr_number": None, "reason": "unexpected_error", "error": safe_err}]
        summary["errored_count"] = 1
        exit_code = 1
    finally:
        tracker = getattr(api, "tracker", None) if api is not None else None
        if tracker is not None and (args.metrics_out or os.environ.get("GITHUB_STEP_SUMMARY")):
            try:
                flush_tracker_outputs(tracker, metrics_out=args.metrics_out)
            except Exception as exc:
                print(f"::warning::failed to flush telemetry outputs: {_sanitize_merge_detail(str(exc))}", file=sys.stderr)
        write_worker_github_output(args.github_output, summary)
        if args.summary_out is not None:
            args.summary_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary:
            with open(step_summary, "a", encoding="utf-8") as fh:
                fh.write(_format_step_summary(summary))

    print(json.dumps(summary, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
