"""KAN-218 Round 2 tests: scheduled paper gate sweep, B1 403 behind-main sticky, and B2/B3 hardening."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"
SWEEP_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate_sweep.yml"
JOIN_MD = REPO_ROOT / "docs" / "JOIN.md"

SHA_1 = "a" * 40
SHA_2 = "b" * 40
NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
BOT_USER = {"id": sweep.GITHUB_ACTIONS_BOT_ID, "type": "Bot", "login": sweep.GITHUB_ACTIONS_BOT_LOGIN}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(
    number: int,
    sha: str = SHA_1,
    body: str = "Paper: PMC1234567\n",
    *,
    draft: bool = False,
    state: str = "open",
    base_ref: str = "main",
    updated_at: datetime | None = None,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "number": number,
        "state": state,
        "draft": draft,
        "body": body,
        "head": {"sha": sha},
        "base": {"ref": base_ref},
        "updated_at": _iso(updated_at or NOW),
    }
    if user is not None:
        rec["user"] = user
    return rec


def _sticky_comment(
    body: str,
    *,
    cid: int = 10,
    user: dict[str, Any] | None = None,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "user": user if user is not None else dict(BOT_USER),
        "body": body,
        "updated_at": _iso(updated_at or NOW),
    }


def _run(
    pr_number: int,
    sha: str | None = SHA_1,
    body_hash: str | None = None,
    author_key: str | None = None,
    *,
    event: str = "workflow_dispatch",
    status: str = "completed",
    conclusion: str | None = "failure",
    created_at: datetime | None = None,
) -> dict[str, Any]:
    title = f"Paper gate #{pr_number}"
    if sha:
        title += f" {sha}"
        if body_hash:
            title += f" {body_hash}"
            if author_key:
                title += f" {author_key}"
    return {
        "display_title": title,
        "name": title,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "created_at": _iso(created_at or (NOW - timedelta(hours=1))),
    }


class FakeSweepAPI:
    def __init__(
        self,
        *,
        prs: list[dict[str, Any]] | None = None,
        comments_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        files_by_pr: dict[int, list[dict[str, Any]]] | None = None,
        active_runs: Any = None,
        dispatch_runs: Any = None,
        sweep_runs: Any = None,
        error_prs: dict[int, Exception] | None = None,
    ) -> None:
        self.prs = prs or []
        self.comments_by_pr = comments_by_pr or {}
        self.files_by_pr = files_by_pr or {}
        self.active_runs = [] if active_runs is None else active_runs
        self.dispatch_runs = [] if dispatch_runs is None else dispatch_runs
        self.sweep_runs = [] if sweep_runs is None else sweep_runs
        self.error_prs = error_prs or {}
        self.dispatched: list[tuple[int, str, str]] = []
        self.dispatched_authors: list[str] = []

    def list_open_prs(self) -> list[dict[str, Any]]:
        return list(self.prs)

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        if pr_number in self.error_prs:
            raise self.error_prs[pr_number]
        return list(self.comments_by_pr.get(pr_number, []))

    def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
        return list(
            self.files_by_pr.get(
                pr_number,
                [{"filename": "papers/PMC1234/PMC1234567/paper.yaml"}],
            )
        )

    def list_active_workflow_runs(self) -> Any:
        return self.active_runs

    def list_dispatch_workflow_runs(self, since: datetime) -> Any:
        return self.dispatch_runs

    def list_sweep_runs(self) -> Any:
        return list(self.sweep_runs)

    def dispatch_paper_gate(
        self, pr_number: int, head_sha: str, body_hash: str = "", ref: str = "main", author_key: str = ""
    ) -> None:
        sweep.validate_positive_int(pr_number, "pr_number")
        sweep.validate_sha(head_sha)
        if body_hash:
            sweep.validate_body_hash(body_hash)
        if author_key:
            sweep.validate_author_key(author_key)
        self.dispatched.append((pr_number, head_sha, body_hash))
        self.dispatched_authors.append(author_key)


# ---------------------------------------------------------------- 1. Workflow invariants


def test_sweep_and_gate_workflow_security_invariants() -> None:
    raw_sweep = SWEEP_YML.read_text(encoding="utf-8")
    wf_sweep = yaml.safe_load(raw_sweep)
    assert wf_sweep["permissions"] == {}
    assert "secrets." not in raw_sweep
    triggers = wf_sweep.get("on") or wf_sweep.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    job = wf_sweep["jobs"]["sweep"]
    assert job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "write"}

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    sweep_runs: list[str] = []
    for step in job["steps"]:
        if "uses" in step:
            assert sha_pin_re.fullmatch(step["uses"])
            if step["uses"].startswith("actions/checkout@"):
                assert (step.get("with") or {}).get("persist-credentials") is False
        if "run" in step:
            assert "${{" not in step["run"]
            sweep_runs.append(step["run"])
    # R16: sweep step must execute Python in isolated mode (-I)
    assert any("python3 -I" in cmd for cmd in sweep_runs)

    # paper_gate.yml: inputs.head_sha and inputs.body_hash appear ONLY in run-name (W01)
    raw_gate = PAPER_GATE_YML.read_text(encoding="utf-8")
    wf_gate = yaml.safe_load(raw_gate)
    gate_triggers = wf_gate.get("on") or wf_gate.get(True)
    wd_inputs = gate_triggers["workflow_dispatch"]["inputs"]
    assert "head_sha" in wd_inputs and wd_inputs["head_sha"]["required"] is False
    assert "Paper gate #" in wf_gate["run-name"]
    assert "inputs.head_sha" in wf_gate["run-name"]
    assert "inputs.body_hash" in wf_gate["run-name"]

    wf_gate_without_run_name = {k: v for k, v in wf_gate.items() if k != "run-name"}
    dumped_rest = yaml.safe_dump(wf_gate_without_run_name)
    assert "inputs.head_sha" not in dumped_rest
    assert "inputs.body_hash" not in dumped_rest

    check_step = next(s for s in wf_gate["jobs"]["gate"]["steps"] if s.get("id") == "check")
    assert check_step["env"]["EXPECTED_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert "inputs.head_sha" not in str(check_step)
    assert "merge" not in wf_gate["jobs"]
    assert wf_gate["jobs"]["report"]["needs"] == "gate"


# ---------------------------------------------------------------- 2. Cancelled gate & cancelled merge


def test_cancelled_gate_run_is_retried_and_does_not_burn_cap() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    api = FakeSweepAPI(
        prs=[_pr(10, SHA_1, body)],
        comments_by_pr={10: []},
        dispatch_runs=[
            _run(10, SHA_1, bh, conclusion="cancelled"),
            _run(10, SHA_1, bh, conclusion="cancelled"),
            _run(10, SHA_1, bh, conclusion="cancelled"),
        ],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [10]
    assert out["dispatched"][0]["reason"] == "missing sticky comment"
    assert api.dispatched == [(10, SHA_1, bh)]


def test_cancelled_merge_sticky_is_retried_and_cancelled_runs_do_not_burn_cap() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    sticky_body = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_1,
        {
            "mode": "new",
            "body_hash": bh,
            "retry_status": "merge_cancelled",
            "reasons": ["merge job did not succeed (result=cancelled)"],
        },
    )
    api = FakeSweepAPI(
        prs=[_pr(11, SHA_1, body)],
        comments_by_pr={11: [_sticky_comment(sticky_body)]},
        dispatch_runs=[
            _run(11, SHA_1, bh, conclusion="cancelled"),
            _run(11, SHA_1, bh, conclusion="cancelled"),
        ],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [11]
    assert out["dispatched"][0]["reason"] == "previous merge job cancelled"


# ---------------------------------------------------------------- 3. B1 Option 1: 403 behind-main sticky


def test_merge_403_sticky_and_sweep_treats_as_waiting_on_contributor(tmp_path: Path) -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)

    # Render via run_report with merge_status=behind_main_403
    posted: list[str] = []

    class FakeReportAPI:
        repo = "Harlan144/Agents4Bio"

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return _pr(pr_number, SHA_1, body)

        def list_issue_labels(self, pr_number: int) -> list[str]:
            return ["checked"]

        def remove_label(self, pr_number: int, label: str) -> None:
            pass

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            pass

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            return []

        def create_comment(self, pr_number: int, comment_body: str) -> dict[str, Any]:
            posted.append(comment_body)
            return {"id": 99}

    summary_b64 = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": "PMC1234567", "reasons": [], "body_hash": bh})
    gate.run_report(
        FakeReportAPI(),  # type: ignore[arg-type]
        77,
        "merge",
        SHA_1,
        "PMC1234567",
        summary_b64,
        merge_result="failure",
        merge_status=gate.MERGE_STATUS_403,
    )
    assert len(posted) == 1
    sticky_text = posted[0]
    assert "gh pr update-branch 77" in sticky_text
    assert "Update branch" in sticky_text
    assert "other causes" in sticky_text
    footer = sweep.parse_sticky_footer(sticky_text)
    assert footer == {"mode": "new", "sha": SHA_1, "body_hash": bh, "status": "behind_main_403"}

    # Sweep treats behind_main_403 sticky as waiting on contributor (even if PR description is edited)
    api = FakeSweepAPI(
        prs=[_pr(77, SHA_1, body + "\nedited description\n")],
        comments_by_pr={77: [_sticky_comment(sticky_text)]},
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert out["skipped"] == [{"pr_number": 77, "reason": "waiting on contributor (merge 403)"}]

    # Once contributor updates branch (new SHA), sweep recovers if gate hasn't updated sticky yet
    api_updated = FakeSweepAPI(
        prs=[_pr(77, SHA_2, body)],
        comments_by_pr={77: [_sticky_comment(sticky_text)]},
    )
    out_updated = sweep.run_sweep(api_updated, now=NOW)
    assert [d["pr_number"] for d in out_updated["dispatched"]] == [77]

    # JOIN.md instructs contributors to sync fork with main before branching
    join_text = JOIN_MD.read_text(encoding="utf-8")
    assert "sync your fork" in join_text.lower() and "before branching" in join_text.lower()


def test_run_merge_catches_non_ratelimit_403_and_propagates_ratelimit_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_merge returns merge_status=behind_main_403 on HTTP 403, but still raises on rate-limit 403."""
    repo = tmp_path / "repo"
    repo.mkdir()
    cls = gate.FileClassification(kind="new", pmcid="PMC1234567", shard="PMC1234", folder="papers/PMC1234/PMC1234567")

    class FakeMergeAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self, rate_limited: bool) -> None:
            self.rate_limited = rate_limited

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return {
                "number": pr_number,
                "state": "open",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": SHA_1},
                "user": {"login": "alice", "id": 1001, "type": "User"},
                "changed_files": 3,
                "commits": 1,
                "body": "Paper: PMC1234567\n",
            }

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return []

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            raise gate.GitHubHTTPError(
                403,
                "HTTP 403 Resource not accessible by integration",
                rate_limited=self.rate_limited,
            )

    monkeypatch.setattr(gate, "classify_pr_files", lambda *a, **kw: cls)
    monkeypatch.setattr(
        gate,
        "fetch_and_verify_blobs",
        lambda *a, **kw: ({"paper.yaml": b"pmcid: PMC1234567\nprovenance:\n  contributor: alice\n"}, []),
    )
    monkeypatch.setattr(gate, "find_duplicate_ids_on_main", lambda *a, **kw: [])
    monkeypatch.setattr(
        gate,
        "_git",
        lambda *a, **kw: type("P", (), {"stdout": (SHA_2 + "\n").encode("ascii"), "returncode": 0})(),
    )

    res = gate.run_merge(FakeMergeAPI(rate_limited=False), repo, 77, SHA_1, "pull_request_target")  # type: ignore[arg-type]
    assert res == {"merged": "false", "merge_status": "behind_main_403", "pages_dispatched": "false"}

    with pytest.raises(gate.GitHubHTTPError):
        gate.run_merge(FakeMergeAPI(rate_limited=True), repo, 77, SHA_1, "pull_request_target")  # type: ignore[arg-type]


# ---------------------------------------------------------------- 4. Comment storm, description-edit storm, 24h expiry


def test_comment_storm_same_sha_does_not_trigger_or_reset_cap() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    up_to_date_sticky = gate.render_sticky_comment(
        "fail", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "reasons": ["quote mismatch"]}
    )
    # PR updated_at is much newer than sticky due to comment storm, but SHA & body_hash match -> up to date.
    api = FakeSweepAPI(
        prs=[_pr(20, SHA_1, body, updated_at=NOW)],
        comments_by_pr={
            20: [
                _sticky_comment(up_to_date_sticky, updated_at=NOW - timedelta(hours=3)),
                {"id": 201, "user": {"id": 555, "type": "User", "login": "chatty"}, "body": "ping", "updated_at": _iso(NOW)},
            ]
        },
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert out["skipped"] == [{"pr_number": 20, "reason": "up to date"}]

    # Even on not_checked (retryable), 2 completed runs in 24h cap further retries despite comment storm.
    not_checked_sticky = gate.render_sticky_comment(
        "fail", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "reasons": ["not checked: timeout"], "not_checked": True}
    )
    assert "reset after 24 hours" in not_checked_sticky
    api_capped = FakeSweepAPI(
        prs=[_pr(20, SHA_1, body, updated_at=NOW)],
        comments_by_pr={20: [_sticky_comment(not_checked_sticky, updated_at=NOW - timedelta(hours=2))]},
        dispatch_runs=[
            _run(20, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=2)),
            _run(20, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=1)),
        ],
    )
    out_capped = sweep.run_sweep(api_capped, now=NOW)
    assert out_capped["dispatched"] == []
    assert "rerun cap reached for (pr, sha, body) (2/2 in 24h)" in out_capped["skipped"][0]["reason"]


def test_description_edit_storm_hits_total_per_sha_cap_of_5() -> None:
    old_body = "Paper: PMC1234567\nv1\n"
    new_body = "Paper: PMC1234567\nv6\n"
    old_bh = sweep.compute_body_hash(old_body)
    sticky = gate.render_sticky_comment(
        "flag", "PMC1234567", SHA_1, {"mode": "new", "body_hash": old_bh, "reasons": ["body rule"]}
    )
    # 5 prior dispatches across 5 distinct body hashes for the same (pr, sha) in last 24h
    prior_runs = [
        _run(30, SHA_1, sweep.compute_body_hash(f"body-v{i}"), conclusion="success", created_at=NOW - timedelta(hours=i + 1))
        for i in range(5)
    ]
    api = FakeSweepAPI(
        prs=[_pr(30, SHA_1, new_body)],
        comments_by_pr={30: [_sticky_comment(sticky)]},
        dispatch_runs=prior_runs,
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert "total rerun cap reached for (pr, sha) (5/5 in 24h)" in out["skipped"][0]["reason"]

    # With only 4 prior dispatches across other body hashes, the new body hash is allowed.
    api_ok = FakeSweepAPI(
        prs=[_pr(30, SHA_1, new_body)],
        comments_by_pr={30: [_sticky_comment(sticky)]},
        dispatch_runs=prior_runs[:4],
    )
    out_ok = sweep.run_sweep(api_ok, now=NOW)
    assert [d["pr_number"] for d in out_ok["dispatched"]] == [30]
    assert out_ok["dispatched"][0]["reason"] == "PR description changed"


def test_24h_window_expiry_allows_retry_next_day() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    sticky = gate.render_sticky_comment(
        "fail", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "reasons": ["not checked: 503"], "not_checked": True}
    )
    expired_runs = [
        _run(40, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=25)),
        _run(40, SHA_1, bh, conclusion="failure", created_at=NOW - timedelta(hours=26)),
    ]
    api = FakeSweepAPI(
        prs=[_pr(40, SHA_1, body)],
        comments_by_pr={40: [_sticky_comment(sticky)]},
        dispatch_runs=expired_runs,
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [40]


# ---------------------------------------------------------------- 5. Starvation, idle vs active limit, pagination


def test_starvation_oldest_first_and_idle_vs_active_dispatch_limit() -> None:
    prs = [
        _pr(1, SHA_1, user={"id": 1, "login": "a"}, updated_at=NOW - timedelta(hours=10)),
        _pr(2, SHA_1, user={"id": 2, "login": "b"}, updated_at=NOW - timedelta(hours=5)),
        _pr(3, SHA_1, user={"id": 3, "login": "c"}, updated_at=NOW - timedelta(hours=1)),
    ]
    # Idle (no active gate runs) -> dispatches 2 oldest PRs
    api_idle = FakeSweepAPI(prs=prs, active_runs=[])
    out_idle = sweep.run_sweep(api_idle, now=NOW)
    assert out_idle["effective_max_dispatches"] == 2
    assert [d["pr_number"] for d in out_idle["dispatched"]] == [1, 2]
    assert out_idle["dispatch_capped"] is True
    assert out_idle["skipped"] == [{"pr_number": 3, "reason": "dispatch cap reached"}]

    # Active gate run on unrelated PR #99 -> dispatches 1 oldest PR
    api_busy = FakeSweepAPI(
        prs=prs,
        active_runs=[_run(99, SHA_2, event="pull_request_target", status="in_progress", conclusion=None)],
    )
    out_busy = sweep.run_sweep(api_busy, now=NOW)
    assert out_busy["effective_max_dispatches"] == 1
    assert [d["pr_number"] for d in out_busy["dispatched"]] == [1]
    assert out_busy["dispatch_capped"] is True


def test_list_open_prs_paginates_more_than_one_page_and_sorts_oldest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    seen_paths: list[str] = []

    def fake_request(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        seen_paths.append(path)
        if path.endswith("&page=1"):
            return 200, [_pr(i) for i in range(1, 101)]
        if path.endswith("&page=2"):
            return 200, [_pr(i) for i in range(101, 106)]
        return 200, []

    monkeypatch.setattr(api, "request", fake_request)
    prs = api.list_open_prs()
    assert len(prs) == 105
    assert len(seen_paths) == 2
    assert all("sort=updated&direction=asc" in p for p in seen_paths)


# ---------------------------------------------------------------- 6. Error handling & isolation


def test_malformed_workflow_runs_payload_raises_sweep_error(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    for bad_payload in (None, [], {}, {"workflow_runs": "not-a-list"}, {"workflow_runs": ["not-a-dict"]}):
        monkeypatch.setattr(api, "request", lambda m, p, b=None, pl=bad_payload: (200, pl))
        with pytest.raises(sweep.SweepError, match="malformed"):
            api.list_active_workflow_runs()
        with pytest.raises(sweep.SweepError, match="malformed"):
            api.list_dispatch_workflow_runs(NOW - timedelta(hours=24))

    # Also raises inside run_sweep if API returns a non-list
    bad_api = FakeSweepAPI(prs=[_pr(50)], dispatch_runs="corrupted")
    with pytest.raises(sweep.SweepError, match="malformed"):
        sweep.run_sweep(bad_api, now=NOW)


def test_one_bad_pr_does_not_stop_remaining_prs() -> None:
    api = FakeSweepAPI(
        prs=[_pr(60), _pr(61)],
        error_prs={60: sweep.SweepError("HTTP 502 on PR #60")},
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [61]
    assert len(out["errors"]) == 1
    assert out["errors"][0]["pr_number"] == 60
    assert any(s["pr_number"] == 60 and "HTTP 502" in s["reason"] for s in out["skipped"])


# ---------------------------------------------------------------- 7. Bot numeric ID 41898282 & footer anchoring


def test_bot_numeric_id_41898282_blocks_spoofed_comments() -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    valid_sticky = gate.render_sticky_comment("merge", "PMC1234567", SHA_1, {"mode": "new", "body_hash": bh, "merged": False})

    spoofed_wrong_id = _sticky_comment(
        valid_sticky,
        cid=1,
        user={"id": 99999999, "type": "Bot", "login": "github-actions[bot]"},
    )
    spoofed_user = _sticky_comment(
        valid_sticky,
        cid=2,
        user={"id": 41898282, "type": "User", "login": "github-actions[bot]"},
    )
    assert sweep.find_sticky_comment([spoofed_wrong_id, spoofed_user]) is None

    # Sweep ignores spoofed sticky comments and still dispatches the PR
    api = FakeSweepAPI(prs=[_pr(70, SHA_1, body)], comments_by_pr={70: [spoofed_wrong_id, spoofed_user]})
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [70]
    assert out["dispatched"][0]["reason"] == "missing sticky comment"

    # Real bot comment with id 41898282 is trusted
    real_bot = _sticky_comment(valid_sticky, cid=3, user=dict(BOT_USER))
    assert sweep.find_sticky_comment([spoofed_wrong_id, real_bot]) == real_bot


def test_anchored_footer_survives_60k_truncation_and_rejects_midbody_spoof() -> None:
    bh = sweep.compute_body_hash("Paper: PMC1234567\n")
    huge_reason = "error line " + ("x" * 70_000)
    rendered = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_1,
        {"mode": "new", "body_hash": bh, "reasons": [huge_reason]},
    )
    assert len(rendered) <= gate.MAX_COMMENT_CHARS
    assert "...(truncated)" in rendered
    parsed = sweep.parse_sticky_footer(rendered)
    assert parsed == {"mode": "new", "sha": SHA_1, "body_hash": bh, "status": None}

    # Mid-body line matching footer syntax is NOT accepted when not anchored at the final line
    midbody_only = f"{gate.STICKY_MARKER}\n_mode: new · sha: {SHA_1} · body: {bh}_\ntrailing text"
    assert sweep.parse_sticky_footer(midbody_only) is None


# ---------------------------------------------------------------- 8. inputs.head_sha 40-hex validation


def test_dispatch_validates_head_sha_40_hex_before_api_call(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    called: list[Any] = []
    monkeypatch.setattr(api, "request", lambda m, p, b=None: (called.append((m, p, b)) or (204, None)))

    for bad_sha in ("", "abc123", "A" * 40, "g" * 40, SHA_1 + "\nwhoami", "$(id)"):
        with pytest.raises(sweep.SweepError, match="invalid 40-hex SHA"):
            api.dispatch_paper_gate(42, bad_sha)
    assert called == []

    api.dispatch_paper_gate(42, SHA_1, "0123456789ab")
    assert len(called) == 1
    assert called[0][2] == {
        "ref": "main",
        "inputs": {"pr_number": "42", "head_sha": SHA_1, "body_hash": "0123456789ab"},
    }


# ---------------------------------------------------------------- 9. Round 3 fairness (Probe 01), G01, & conclusions


def test_fairness_ordering_defeats_comment_and_edit_starvation_probe01() -> None:
    """Probe 01: attacker with 2 PRs editing descriptions + commenting on victim PR cannot starve victim."""
    attacker = {"id": 7001, "login": "mallory", "type": "User"}
    victim = {"id": 8001, "login": "honest-bio", "type": "User"}
    victim_body = "Paper: PMC1234567\n"
    victim_bh = sweep.compute_body_hash(victim_body)
    victim_sticky = gate.render_sticky_comment(
        "fail",
        "PMC1234567",
        SHA_1,
        {
            "mode": "new",
            "body_hash": victim_bh,
            "retry_status": "merge_cancelled",
            "reasons": ["merge job did not succeed (result=cancelled)"],
        },
    )

    # Case A (idle, 2 slots): attacker has 2 PRs (#101, #102) listed BEFORE victim (#103, newest updated_at).
    # Per-author 1-slot limit guarantees attacker gets at most 1 slot and victim gets the 2nd slot on sweep 1.
    prs_idle = [
        _pr(101, SHA_1, "Paper: PMC1234561\nv1\n", updated_at=NOW - timedelta(hours=5), user=attacker),
        _pr(102, SHA_1, "Paper: PMC1234562\nv1\n", updated_at=NOW - timedelta(hours=4), user=attacker),
        _pr(103, SHA_1, victim_body, updated_at=NOW, user=victim),
    ]
    api_idle = FakeSweepAPI(prs=prs_idle, comments_by_pr={103: [_sticky_comment(victim_sticky)]})
    out_idle = sweep.run_sweep(api_idle, now=NOW)
    assert [d["pr_number"] for d in out_idle["dispatched"]] == [101, 103]
    assert any(s == {"pr_number": 102, "reason": "author already dispatched this sweep"} for s in out_idle["skipped"])

    # Case B (busy, 1 slot per sweep): attacker keeps editing descriptions on #101/#102 and commenting on #103
    # before every sweep; author-first ordering sends victim #103 right after the attacker's first dispatch.
    dispatch_history: list[dict[str, Any]] = []
    victim_dispatched_sweep: int | None = None
    for step in range(1, 4):
        t = NOW + timedelta(minutes=30 * step)
        prs_step = [
            _pr(101, SHA_1, f"Paper: PMC1234561\nedit-{step}\n", updated_at=t - timedelta(minutes=2), user=attacker),
            _pr(102, SHA_1, f"Paper: PMC1234562\nedit-{step}\n", updated_at=t - timedelta(minutes=1), user=attacker),
            # Attacker commented on victim PR right before sweep -> victim has newest updated_at and is listed last!
            _pr(103, SHA_1, victim_body, updated_at=t, user=victim),
        ]
        api_step = FakeSweepAPI(
            prs=prs_step,
            comments_by_pr={103: [_sticky_comment(victim_sticky)]},
            dispatch_runs=list(dispatch_history),
        )
        out_step = sweep.run_sweep(api_step, max_dispatches=1, now=t)
        assert len(out_step["dispatched"]) == 1
        d = out_step["dispatched"][0]
        if d["pr_number"] == 103:
            victim_dispatched_sweep = step
        dispatch_history.append(
            _run(d["pr_number"], d["head_sha"], d["body_hash"], d["author_key"], conclusion="failure", created_at=t)
        )
    assert victim_dispatched_sweep == 2

    # Case C: per-author fallback to casefolded login when numeric user.id is absent
    prs_login = [
        _pr(201, SHA_1, user={"login": "AliceBio"}),
        _pr(202, SHA_1, user={"login": "alicebio"}),
        _pr(203, SHA_1, user={"login": "bob-bio"}),
    ]
    api_login = FakeSweepAPI(prs=prs_login)
    out_login = sweep.run_sweep(api_login, now=NOW)
    assert [d["pr_number"] for d in out_login["dispatched"]] == [201, 203]
    assert any(s == {"pr_number": 202, "reason": "author already dispatched this sweep"} for s in out_login["skipped"])


def test_run_report_ignores_spoofed_bot_id_and_creates_fresh_sticky() -> None:
    """G01: run_report must ignore comments whose numeric user.id != 41898282 and create a fresh sticky."""
    updated_ids: list[int] = []
    created_bodies: list[str] = []

    class FakeReportSpoofAPI:
        repo = "Harlan144/Agents4Bio"

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            return _pr(pr_number, SHA_1, "Paper: PMC1234567\n")

        def list_issue_labels(self, pr_number: int) -> list[str]:
            return []

        def remove_label(self, pr_number: int, label: str) -> None:
            pass

        def add_labels(self, pr_number: int, labels: list[str]) -> None:
            pass

        def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
            return [
                {
                    "id": 501,
                    "user": {"id": 99999999, "type": "Bot", "login": "github-actions[bot]"},
                    "body": f"{gate.STICKY_MARKER}\nspoofed bot id",
                },
                {
                    "id": 502,
                    "user": {"id": gate.GITHUB_ACTIONS_BOT_ID, "type": "User", "login": "github-actions[bot]"},
                    "body": f"{gate.STICKY_MARKER}\nspoofed user type",
                },
            ]

        def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
            updated_ids.append(comment_id)
            return {"id": comment_id}

        def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
            created_bodies.append(body)
            return {"id": 600}

    summary_b64 = gate.encode_summary(
        {"verdict": "fail", "mode": "new", "pmcid": "PMC1234567", "reasons": ["bad quote"], "body_hash": sweep.compute_body_hash("Paper: PMC1234567\n")}
    )
    gate.run_report(FakeReportSpoofAPI(), 88, "fail", SHA_1, "PMC1234567", summary_b64)  # type: ignore[arg-type]
    assert updated_ids == []
    assert len(created_bodies) == 1
    assert gate.STICKY_MARKER in created_bodies[0]


def test_non_cancelled_completed_conclusions_count_toward_cap() -> None:
    """Completed workflow_dispatch runs with timed_out / startup_failure count toward the 24h cap."""
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    api = FakeSweepAPI(
        prs=[_pr(90, SHA_1, body)],
        comments_by_pr={90: []},
        dispatch_runs=[
            _run(90, SHA_1, bh, conclusion="timed_out", created_at=NOW - timedelta(hours=2)),
            _run(90, SHA_1, bh, conclusion="startup_failure", created_at=NOW - timedelta(hours=1)),
        ],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == []
    assert "rerun cap reached for (pr, sha, body) (2/2 in 24h)" in out["skipped"][0]["reason"]


# ---------------------------------------------------------------- 10. KAN-222 follow-ups


def _failing_sticky(n: int, sha: str, body: str, **extra: Any) -> str:
    return gate.render_sticky_comment(
        "fail",
        f"PMC{n:07d}",
        sha,
        {"mode": "new", "body_hash": sweep.compute_body_hash(body), "reasons": ["claims.yaml: bad"], **extra},
    )


def test_author_first_ordering_two_accounts_with_older_pools_cannot_starve_victim() -> None:
    """C2: two accounts each hold older PRs that need a gate; the victim is served on the second sweep."""
    victim_body = "Paper: PMC0000100\n"
    victim = _pr(100, SHA_1, victim_body, user={"id": 5000, "login": "honest"})
    victim_sticky = _failing_sticky(100, SHA_1, victim_body, retry_status="merge_cancelled")
    pools = {
        9001: [_pr(n, SHA_1, f"Paper: PMC{n:07d}\nx\n", user={"id": 9001, "login": "x"}) for n in range(1, 6)],
        9002: [_pr(n, SHA_1, f"Paper: PMC{n:07d}\nx\n", user={"id": 9002, "login": "y"}) for n in range(11, 16)],
    }
    prs = pools[9001] + pools[9002] + [victim]
    history: list[dict[str, Any]] = []
    served: list[list[int]] = []
    for step in range(3):
        t = NOW + timedelta(minutes=30 * step)
        api = FakeSweepAPI(prs=prs, comments_by_pr={100: [_sticky_comment(victim_sticky)]}, dispatch_runs=list(history))
        out = sweep.run_sweep(api, now=t)
        served.append([d["pr_number"] for d in out["dispatched"]])
        for d in out["dispatched"]:
            history.append(_run(d["pr_number"], d["head_sha"], d["body_hash"], d["author_key"], created_at=t))
        if 100 in served[-1]:
            break
    assert 100 in served[-1] and len(served) <= 2


def test_ordering_uses_run_title_author_so_closed_prs_still_count() -> None:
    """C4: attackers close each PR after its dispatch; the author label in the run title still ranks them last."""
    victim_body = "Paper: PMC0000100\n"
    runs = [_run(7, SHA_1, "0" * 12, "id-9001", created_at=NOW - timedelta(minutes=30)),
            _run(8, SHA_1, "0" * 12, "id-9002", created_at=NOW - timedelta(minutes=30))]
    prs = [
        _pr(50, SHA_1, "Paper: PMC0000050\nx\n", user={"id": 9001}),
        _pr(51, SHA_1, "Paper: PMC0000051\nx\n", user={"id": 9002}),
        _pr(100, SHA_1, victim_body, user={"id": 5000}),
    ]
    api = FakeSweepAPI(
        prs=prs,
        comments_by_pr={100: [_sticky_comment(_failing_sticky(100, SHA_1, victim_body, retry_status="not_checked"))]},
        dispatch_runs=runs,
    )
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [100, 50]


def test_ordering_counts_cancelled_and_running_dispatches() -> None:
    """An author who cancels their own dispatched run has still taken a turn."""
    runs = [
        _run(1, SHA_1, "0" * 12, "id-1", conclusion="cancelled", created_at=NOW - timedelta(minutes=10)),
        _run(1, SHA_1, "0" * 12, "id-1", status="in_progress", conclusion=None, created_at=NOW - timedelta(minutes=5)),
        _run(2, SHA_1, "0" * 12, "id-2", created_at=NOW - timedelta(hours=2)),
    ]
    pr_last, author_last = sweep._last_dispatch(runs)
    assert pr_last[1] == NOW - timedelta(minutes=5) and author_last["id-1"] == NOW - timedelta(minutes=5)
    assert pr_last[2] == NOW - timedelta(hours=2) and author_last["id-2"] == NOW - timedelta(hours=2)


def test_null_author_prs_share_one_key_and_one_slot() -> None:
    assert sweep._author_key({"user": None}) == sweep.NO_AUTHOR_KEY
    assert sweep._author_key({}) == sweep.NO_AUTHOR_KEY
    assert sweep._author_key({"user": {"login": "Bad_Login!"}}) == sweep.NO_AUTHOR_KEY
    api = FakeSweepAPI(prs=[_pr(1, SHA_1, "Paper: PMC0000001\n"), _pr(2, SHA_1, "Paper: PMC0000002\n")])
    api.prs[0]["user"] = None
    api.prs[1]["user"] = None
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [1]
    assert out["skipped"] == [{"pr_number": 2, "reason": "author already dispatched this sweep"}]
    assert api.dispatched_authors == ["none"]


def test_active_runs_are_requested_by_status_and_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe 02: newer completed runs cannot hide an active one, because each active status is asked for."""
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    seen: list[str] = []
    queued = {"display_title": f"Paper gate #5 {SHA_1}", "status": "queued", "event": "pull_request_target"}

    def fake_request(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        seen.append(path)
        return 200, {"workflow_runs": [queued] if "status=queued&" in path else []}

    monkeypatch.setattr(api, "request", fake_request)
    assert api.list_active_workflow_runs() == [queued]
    asked = {re.search(r"status=([a-z_]+)&", p).group(1) for p in seen}
    assert asked == set(sweep.ACTIVE_RUN_STATUSES)
    assert all("per_page=100" in p for p in seen)

    monkeypatch.setattr(api, "request", lambda *a, **k: (200, {"nope": []}))
    with pytest.raises(sweep.SweepError):
        api.list_active_workflow_runs()


def test_active_run_for_same_pr_blocks_duplicate_dispatch() -> None:
    """S16: an active run titled for the PR means no second dispatch."""
    body = "Paper: PMC0000001\n"
    api = FakeSweepAPI(
        prs=[_pr(1, SHA_1, body, user={"id": 1})],
        active_runs=[_run(1, SHA_1, event="pull_request_target", status="queued", conclusion=None)],
    )
    out = sweep.run_sweep(api, now=NOW)
    assert out["dispatched"] == [] and out["skipped"] == [{"pr_number": 1, "reason": "gate run already active"}]


@pytest.mark.parametrize(
    ("merge_result", "status"), [("failure", "merge_failed"), ("timed_out", "merge_failed"), ("cancelled", "merge_cancelled")]
)
def test_merge_failures_other_than_403_are_retried_under_caps(merge_result: str, status: str) -> None:
    body = "Paper: PMC1234567\n"
    bh = sweep.compute_body_hash(body)
    posted: list[str] = []

    class FakeReportAPI:
        def get_pr(self, n: int) -> dict[str, Any]:
            return _pr(n, SHA_1, body)

        def list_issue_labels(self, n: int) -> list[str]:
            return []

        def remove_label(self, n: int, label: str) -> None:
            pass

        def add_labels(self, n: int, labels: list[str]) -> None:
            pass

        def list_issue_comments(self, n: int) -> list[dict[str, Any]]:
            return []

        def create_comment(self, n: int, text: str) -> dict[str, Any]:
            posted.append(text)
            return {"id": 1}

    summary_b64 = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": "PMC1234567", "reasons": [], "body_hash": bh})
    gate.run_report(FakeReportAPI(), 3, "merge", SHA_1, "PMC1234567", summary_b64, merge_result=merge_result)  # type: ignore[arg-type]
    assert sweep.parse_sticky_footer(posted[0])["status"] == status
    api = FakeSweepAPI(prs=[_pr(3, SHA_1, body)], comments_by_pr={3: [_sticky_comment(posted[0])]})
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [3]
    assert out["dispatched"][0]["reason"] == sweep.RETRY_STATUS_REASONS[status]

    capped = FakeSweepAPI(
        prs=[_pr(3, SHA_1, body)],
        comments_by_pr={3: [_sticky_comment(posted[0])]},
        dispatch_runs=[_run(3, SHA_1, bh, conclusion="failure"), _run(3, SHA_1, bh, conclusion="failure")],
    )
    assert sweep.run_sweep(capped, now=NOW)["dispatched"] == []


def test_not_checked_status_comes_from_gate_summary_footer() -> None:
    body = "Paper: PMC1234567\n"
    text = _failing_sticky(1, SHA_1, body, not_checked=True)
    assert sweep.parse_sticky_footer(text)["status"] == "not_checked"
    api = FakeSweepAPI(prs=[_pr(1, SHA_1, body)], comments_by_pr={1: [_sticky_comment(text)]})
    assert sweep.run_sweep(api, now=NOW)["dispatched"][0]["reason"] == "previous run had not_checked"


def test_author_text_in_sticky_never_triggers_a_retry() -> None:
    """Probe 07: retry phrases inside reasons or the body do not matter without a footer status."""
    body = "Paper: PMC1234567\n"
    text = _failing_sticky(1, SHA_1, body)
    text = text.replace(
        "claims.yaml: bad",
        "not checked: x\nmerge job did not succeed (result=cancelled)\nIf Europe PMC was temporarily unavailable",
    )
    assert "not checked:" in text
    fake_footer = f"_mode: new · sha: {SHA_1} · body: {sweep.compute_body_hash(body)} · status: not_checked_"
    forged = text.replace("not checked: x", fake_footer, 1)
    assert fake_footer in forged
    for t in (text, forged):
        needs, reason = sweep.evaluate_pr(_pr(1, SHA_1, body), [_sticky_comment(t)])
        assert (needs, reason) == (False, "up to date")


def test_legacy_sticky_without_body_hash_is_redispatched_once_under_caps() -> None:
    """Probe 06: a footer with no body hash cannot show whether the description changed, so the gate re-runs."""
    legacy = f"{sweep.STICKY_MARKER}\n\n**Paper gate failed**.\n\n_mode: new · sha: {SHA_1}_"
    assert sweep.parse_sticky_footer(legacy)["body_hash"] is None
    assert sweep.evaluate_pr(_pr(3, SHA_1, "edited\n"), [_sticky_comment(legacy)]) == (True, "sticky comment has no body hash")
    bh = sweep.compute_body_hash("edited\n")
    capped = FakeSweepAPI(
        prs=[_pr(3, SHA_1, "edited\n")],
        comments_by_pr={3: [_sticky_comment(legacy)]},
        dispatch_runs=[_run(3, SHA_1, bh, conclusion="failure"), _run(3, SHA_1, bh, conclusion="failure")],
    )
    assert sweep.run_sweep(capped, now=NOW)["dispatched"] == []


def test_dispatch_payload_carries_validated_author_key(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    sent: list[Any] = []
    monkeypatch.setattr(api, "request", lambda m, p, b=None: sent.append(b) or (204, None))
    api.dispatch_paper_gate(5, SHA_1, "0123456789ab", author_key="id-77")
    assert sent[0]["inputs"] == {"pr_number": "5", "head_sha": SHA_1, "body_hash": "0123456789ab", "author_key": "id-77"}
    with pytest.raises(sweep.SweepError):
        api.dispatch_paper_gate(5, SHA_1, "0123456789ab", author_key="x y; rm")
    title = {"display_title": f"Paper gate #5 {SHA_1} 0123456789ab id-77"}
    assert sweep.parse_run_title(title) == (5, SHA_1, "0123456789ab", "id-77")
    assert sweep.parse_run_title({"display_title": f"Paper gate #5 {SHA_1} 0123456789ab evil"}) is None


def test_sweep_main_exits_nonzero_when_a_pr_errors(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """S23: per-PR errors are isolated but still fail the step."""
    fake = FakeSweepAPI(prs=[_pr(1, SHA_1)], error_prs={1: sweep.SweepError("boom")})
    monkeypatch.setattr(sweep, "SweepGitHubAPI", lambda repo, token=None: fake)
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--dry-run"]) == 1
    assert "boom" in capsys.readouterr().out


def test_sweep_main_handles_github_run_id_env(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Regression: FakeSweepAPI supports list_sweep_runs when GITHUB_RUN_ID is set on GitHub Actions."""
    monkeypatch.setenv("GITHUB_RUN_ID", "48085955805")
    fake = FakeSweepAPI(prs=[_pr(1, SHA_1)], error_prs={1: sweep.SweepError("boom")})
    monkeypatch.setattr(sweep, "SweepGitHubAPI", lambda repo, token=None: fake)
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--dry-run"]) == 1
    assert "boom" in capsys.readouterr().out


def test_merge_non_403_http_errors_propagate_and_unmerged_exit_is_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G03: a 500 on merge is raised, not labelled 403. G04: an unmerged result exits 1."""
    cls = gate.FileClassification(kind="new", pmcid="PMC1234567", shard="PMC1234", folder="papers/PMC1234/PMC1234567")

    class FakeMergeAPI:
        repo = "Harlan144/Agents4Bio"

        def get_pr(self, n: int) -> dict[str, Any]:
            return {
                "number": n, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": SHA_1},
                "user": {"login": "alice", "id": 1001, "type": "User"}, "changed_files": 3, "commits": 1,
                "body": "Paper: PMC1234567\n",
            }

        def list_pr_files(self, n: int) -> list[dict[str, Any]]:
            return []

        def merge_pr(self, n: int, sha: str, title: str, message: str) -> dict[str, Any]:
            raise gate.GitHubHTTPError(500, "HTTP 500 server error")

    monkeypatch.setattr(gate, "classify_pr_files", lambda *a, **kw: cls)
    monkeypatch.setattr(
        gate, "fetch_and_verify_blobs",
        lambda *a, **kw: ({"paper.yaml": b"pmcid: PMC1234567\nprovenance:\n  contributor: alice\n"}, []),
    )
    monkeypatch.setattr(gate, "find_duplicate_ids_on_main", lambda *a, **kw: [])
    monkeypatch.setattr(gate, "_git", lambda *a, **kw: type("P", (), {"stdout": (SHA_2 + "\n").encode(), "returncode": 0})())
    (tmp_path / "repo").mkdir()
    with pytest.raises(gate.GitHubHTTPError):
        gate.run_merge(FakeMergeAPI(), tmp_path / "repo", 77, SHA_1, "pull_request_target")  # type: ignore[arg-type]

    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: object())
    monkeypatch.setattr(
        gate, "run_merge", lambda *a, **kw: {"merged": "false", "merge_status": gate.MERGE_STATUS_403, "pages_dispatched": "false"}
    )
    argv = ["merge", "--repo", "Harlan144/Agents4Bio", "--pr", "77", "--checked-sha", SHA_1,
            "--event", "pull_request_target", "--github-output", str(tmp_path / "out.txt")]
    assert gate.main(argv) == 1


def test_approve_preflight_is_a_separate_job_outside_the_concurrency_group() -> None:
    """Item 13: a rejected approve comment never reaches the gate job's concurrency group."""
    wf = yaml.safe_load(PAPER_GATE_YML.read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    pre, gate_job = jobs["preflight"], jobs["gate"]
    assert pre["concurrency"] == {
        "group": "paper-gate-preflight-${{ github.event.comment.user.id || github.run_id }}-${{ github.event.issue.number || github.run_id }}",
        "cancel-in-progress": True,
    }
    assert pre["concurrency"]["group"] != gate_job["concurrency"]["group"]
    assert "startsWith(github.event.comment.body, 'a4b-approve ')" in pre["if"]
    assert gate_job["needs"] == ["preflight", "pushbound"]
    cond = " ".join(gate_job["if"].split())
    assert "!cancelled()" in cond
    assert "needs.preflight.result == 'skipped'" in cond
    assert "needs.preflight.result == 'success' && needs.preflight.outputs.proceed == 'true'" in cond
    assert "steps.preflight" not in yaml.safe_dump(gate_job)
    assert pre["outputs"]["proceed"] == "${{ steps.preflight.outputs.proceed }}"
    pre_run = next(s["run"] for s in pre["steps"] if s.get("id") == "preflight")
    assert pre_run.startswith("python3 -I scripts/ci_paper_gate.py preflight") and "${{" not in pre_run
    for step in pre["steps"]:
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False and "ref" not in step["with"]
    assert "inputs.author_key" in wf["run-name"]
    assert "inputs.author_key" not in yaml.safe_dump({k: v for k, v in wf.items() if k != "run-name"})
