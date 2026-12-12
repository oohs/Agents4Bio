"""KAN-294: serialized merge worker unit, git-integration, isolation, and workflow tests."""

from __future__ import annotations

import email.message
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import urllib.request
import urllib.response
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
WORKFLOW_YML = REPO_ROOT / ".github" / "workflows" / "merge_worker.yml"
PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"
WORKER_SCRIPT = SCRIPTS_DIR / "merge_worker.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
import merge_worker as mw  # noqa: E402
from test_kan187_paper_gate import _git, _init_repo_with_main, _sample_yaml_blobs  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

BASE_0 = "0" * 40
HEAD_1 = "1" * 40
HEAD_2 = "2" * 40
HEAD_3 = "3" * 40
HEAD_4 = "4" * 40
HEAD_ALT = "f" * 40
BOT_USER = {"id": gate.GITHUB_ACTIONS_BOT_ID, "type": "Bot", "login": gate.GITHUB_ACTIONS_BOT_LOGIN}


def _sha(ch: str) -> str:
    return ch * 40


def _make_verdict_zip(payload: dict[str, Any], *, member_name: str = "verdict.json") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, json.dumps(payload, ensure_ascii=True))
    return buf.getvalue()


def _make_gate_run(
    run_id: int,
    pr_number: int,
    head_sha: str,
    *,
    event: str = "pull_request_target",
    conclusion: str = "success",
    path: str = ".github/workflows/paper_gate.yml",
    head_branch: str = "main",
    run_head_sha: str | None = None,
    updated_at: str = "2026-12-11T01:00:00Z",
    title: str | None = None,
) -> dict[str, Any]:
    default_title = f"Paper gate #{pr_number}" if event == "issue_comment" else f"Paper gate #{pr_number} {head_sha}"
    return {
        "id": run_id,
        "name": title or default_title,
        "display_title": title or default_title,
        "path": path,
        "event": event,
        "status": "completed",
        "conclusion": conclusion,
        "head_branch": head_branch,
        "head_sha": run_head_sha if run_head_sha is not None else (head_sha if event == "pull_request_target" else BASE_0),
        "head_repository": {"full_name": "Harlan144/Agents4Bio"},
        "created_at": updated_at,
        "updated_at": updated_at,
    }


def _make_gate_artifact_payload(
    pr_number: int,
    head_sha: str,
    *,
    checker_main_sha: str = BASE_0,
    verdict: str = "merge",
    mode: str = "new",
    pmcid: str = "PMC1000001",
    body: str = "Paper: PMC1000001\nBlocked: none\n",
    event: str = "pull_request_target",
    approval_comment_id: int | None = None,
    claims_hash: str = "",
    checked_at: str = "2026-12-11T01:00:00Z",
) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "pr_number": pr_number,
        "checked_sha": head_sha,
        "checker_main_sha": checker_main_sha,
        "verdict": verdict,
        "mode": mode,
        "pmcid": pmcid,
        "body_hash": gate.compute_body_hash(body),
        "event": event,
        "approval_comment_id": approval_comment_id,
        "claims_hash": claims_hash,
        "checked_at": checked_at,
        "reasons": [],
    }


class _StatefulMockGitHubAPI:
    """Mocked GitHub REST server enforcing sequential base consistency and tracking API calls."""

    def __init__(
        self,
        *,
        main_sha: str = BASE_0,
        prs: dict[int, dict[str, Any]] | None = None,
        reviews: dict[int, list[dict[str, Any]]] | None = None,
        comments: dict[int, list[dict[str, Any]]] | None = None,
        comparisons: dict[tuple[str, str], dict[str, Any]] | None = None,
        workflow_runs: list[dict[str, Any]] | None = None,
        run_artifacts: dict[int, list[dict[str, Any]]] | None = None,
        artifact_zips: dict[int, bytes] | None = None,
    ) -> None:
        self.repo = "Harlan144/Agents4Bio"
        self.main_sha = main_sha
        self.prs: dict[int, dict[str, Any]] = prs or {}
        self.reviews: dict[int, list[dict[str, Any]]] = reviews or {}
        self.comments: dict[int, list[dict[str, Any]]] = comments or {}
        self.comparisons: dict[tuple[str, str], dict[str, Any]] = comparisons or {}
        self.workflow_runs: list[dict[str, Any]] = workflow_runs or []
        self.run_artifacts: dict[int, list[dict[str, Any]]] = run_artifacts or {}
        self.artifact_zips: dict[int, bytes] = artifact_zips or {}
        self.merge_calls: list[dict[str, Any]] = []
        self.pages_dispatches: list[str] = []
        self.tv_dispatches: list[tuple[str, dict[str, Any] | None]] = []
        self.gate_dispatches: list[tuple[int, str, str]] = []
        self.poll_counts: dict[int, int] = {}
        self.mergeable_after_poll: dict[int, tuple[bool, str]] = {}
        self.inject_405_once: set[int] = set()
        self.inject_405_always: set[int] = set()
        self.inject_403: set[int] = set()
        self.inject_409: set[int] = set()
        self.fail_get_pr: dict[int, Exception] = {}
        self.external_base_advance_on_405: tuple[str, list[str]] | None = None
        self.commit_files: dict[str, list[dict[str, Any]]] = {}
        self.last_open_prs_truncated = False
        self.last_runs_truncated = False
        self.tracker = mw.RateLimitTracker(job_name="merge-worker")
        self._merge_seq = 0
        self._next_comment_id = 10_000

    def set_paper_context(self, paper_id: str | None) -> None:
        if paper_id:
            self.tracker.record_paper(paper_id)

    def add_gate_artifact_run(
        self,
        run_id: int,
        pr_number: int,
        head_sha: str,
        payload: dict[str, Any],
        **run_kwargs: Any,
    ) -> None:
        run = _make_gate_run(run_id, pr_number, head_sha, **run_kwargs)
        self.workflow_runs.append(run)
        art_id = run_id * 10 + 1
        self.run_artifacts[run_id] = [{"id": art_id, "name": mw.GATE_ARTIFACT_NAME, "expired": False}]
        self.artifact_zips[art_id] = _make_verdict_zip(payload)

    def list_open_prs(self, *, base: str = "main", max_pages: int = 10) -> list[dict[str, Any]]:
        return [
            dict(p)
            for _, p in sorted(self.prs.items())
            if p.get("state") == "open" and (p.get("base") or {}).get("ref", "main") == base
        ]

    def list_workflow_runs(
        self,
        workflow_file: str = mw.GATE_WORKFLOW_FILE,
        *,
        status: str = "completed",
        max_pages: int = mw.MAX_RUN_PAGES,
    ) -> list[dict[str, Any]]:
        return [dict(r) for r in self.workflow_runs]

    def list_run_artifacts(self, run_id: int) -> list[dict[str, Any]]:
        return list(self.run_artifacts.get(run_id, []))

    def download_artifact_zip(self, artifact_id: int) -> bytes:
        return self.artifact_zips[artifact_id]

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        if pr_number in self.fail_get_pr:
            raise self.fail_get_pr[pr_number]
        self.poll_counts[pr_number] = self.poll_counts.get(pr_number, 0) + 1
        pr = dict(self.prs[pr_number])
        if pr_number in self.mergeable_after_poll and self.poll_counts[pr_number] >= 2:
            m_bool, m_state = self.mergeable_after_poll[pr_number]
            pr["mergeable"] = m_bool
            pr["mergeable_state"] = m_state
            self.prs[pr_number] = pr
        return pr

    def list_issue_comments(self, pr_number: int, total: int | None = None) -> list[dict[str, Any]]:
        return list(self.comments.get(pr_number, []))

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        for clist in self.comments.values():
            for c in clist:
                if c.get("id") == comment_id:
                    return dict(c)
        raise gate.GitHubHTTPError(404, f"comment {comment_id} not found")

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        self._next_comment_id += 1
        c = {
            "id": self._next_comment_id,
            "user": dict(BOT_USER),
            "body": body,
            "created_at": "2026-12-11T12:00:00Z",
            "updated_at": "2026-12-11T12:00:00Z",
        }
        self.comments.setdefault(pr_number, []).append(c)
        return dict(c)

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        for clist in self.comments.values():
            for c in clist:
                if c.get("id") == comment_id:
                    c["body"] = body
                    c["updated_at"] = "2026-12-11T12:05:00Z"
                    return dict(c)
        raise gate.GitHubHTTPError(404, f"comment {comment_id} not found")

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        pr = self.prs[pr_number]
        existing = {lb.get("name") for lb in pr.get("labels") or [] if isinstance(lb, dict)}
        for lb in labels:
            if lb not in existing:
                pr.setdefault("labels", []).append({"name": lb})

    def remove_label(self, pr_number: int, label: str) -> None:
        pr = self.prs[pr_number]
        pr["labels"] = [lb for lb in (pr.get("labels") or []) if not (isinstance(lb, dict) and lb.get("name") == label)]

    def list_pr_reviews(self, pr_number: int) -> list[dict[str, Any]]:
        return list(self.reviews.get(pr_number, []))

    def get_ref(self, ref: str = "heads/main") -> dict[str, Any]:
        assert ref == "heads/main"
        return {"ref": "refs/heads/main", "object": {"sha": self.main_sha}}

    def compare_commits(self, base_sha: str, head_sha: str) -> dict[str, Any]:
        if (base_sha, head_sha) in self.comparisons:
            return dict(self.comparisons[(base_sha, head_sha)])
        return {"status": "diverged", "files": []}

    def get_commit(self, sha: str) -> dict[str, Any]:
        return {"sha": sha, "files": self.commit_files.get(sha, [])}

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        pr = self.prs[pr_number]
        if pr.get("merged"):
            raise AssertionError(f"double-merge attempted on PR #{pr_number}")
        if (pr.get("head") or {}).get("sha") != sha:
            raise gate.GitHubHTTPError(409, "Head branch was modified")
        if pr_number in self.inject_403:
            raise gate.GitHubHTTPError(403, "Resource not accessible by integration")
        if pr_number in self.inject_409:
            raise gate.GitHubHTTPError(409, "Merge conflict")
        if pr_number in self.inject_405_always or pr_number in self.inject_405_once:
            if pr_number in self.inject_405_once:
                self.inject_405_once.discard(pr_number)
                if self.external_base_advance_on_405 is not None:
                    new_base, files = self.external_base_advance_on_405
                    old_base = self.main_sha
                    self.main_sha = new_base
                    self.comparisons[(old_base, new_base)] = {
                        "status": "ahead",
                        "files": [{"filename": f} for f in files],
                    }
                    orig_base = (pr.get("base") or {}).get("sha")
                    if orig_base and orig_base != old_base:
                        self.comparisons[(orig_base, new_base)] = {
                            "status": "ahead",
                            "files": [{"filename": f} for f in files],
                        }
            raise gate.GitHubHTTPError(405, f"{gate.MERGE_BASE_MODIFIED_TEXT}. Please try again.")

        self._merge_seq += 1
        merge_sha = f"{self._merge_seq:040x}"
        self.merge_calls.append(
            {
                "pr_number": pr_number,
                "sha": sha,
                "onto_base": self.main_sha,
                "merge_sha": merge_sha,
                "title": title,
            }
        )
        self.main_sha = merge_sha
        pr["state"] = "closed"
        pr["merged"] = True
        pr["merged_at"] = "2026-12-11T00:00:00Z"
        return {"merged": True, "sha": merge_sha}

    def dispatch_pages(self, ref: str = "main") -> None:
        self.pages_dispatches.append(ref)

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        self.tv_dispatches.append((ref, inputs))

    def dispatch_paper_gate(self, pr_number: int, head_sha: str, body_hash: str = "", *, ref: str = "main") -> None:
        self.gate_dispatches.append((pr_number, head_sha, body_hash))


def _make_pr(
    number: int,
    head_sha: str,
    *,
    base_sha: str = BASE_0,
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    mergeable: bool | None = True,
    mergeable_state: str = "clean",
    labels: list[str] | None = None,
    body: str = "Paper: PMC1000001\nBlocked: none\n",
    unresolved_threads: int = 0,
    head_ref: str = "patch-1",
) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": number,
        "state": state,
        "draft": draft,
        "merged": merged,
        "base": {"ref": "main", "sha": base_sha},
        "head": {"sha": head_sha, "ref": head_ref},
        "user": {"id": 1000 + number, "login": f"user{number}", "type": "User"},
        "body": body,
        "mergeable": mergeable,
        "mergeable_state": mergeable_state,
        "labels": [{"name": lb} for lb in (labels if labels is not None else ["checked"])],
        "comments": 1,
        "unresolved_review_threads": unresolved_threads,
    }
    if merged:
        pr["merged_at"] = "2026-12-11T00:00:00Z"
    return pr


def _sticky_comment(
    pmcid: str,
    head_sha: str,
    *,
    body: str = "Paper: PMC1000001\nBlocked: none\n",
    passed_at: str = "2026-12-11T01:00:00Z",
    mode: str = "new",
    cid: int = 10,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    text = gate.render_sticky_comment(
        "merge",
        pmcid,
        head_sha,
        {"mode": mode, "reasons": [], "body_hash": gate.compute_body_hash(body)},
    )
    return {"id": cid, "user": dict(user or BOT_USER), "body": text, "created_at": passed_at, "updated_at": passed_at}


# ---------------------------------------------------------------- 1. Deterministic sequential merges, zero races, zero double-merges


def test_sequential_merges_in_deterministic_order_without_races_or_double_merges() -> None:
    prs = {
        10: _make_pr(10, HEAD_1),
        20: _make_pr(20, HEAD_2),
        30: _make_pr(30, HEAD_3),
        50: _make_pr(50, HEAD_4, state="closed", merged=True),
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    queue = [
        {"pr_number": 30, "head_sha": HEAD_3, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000030", "passed_at": "2026-12-11T10:02:00Z"},
        {"pr_number": 20, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000020", "passed_at": "2026-12-11T10:01:00Z"},
        {"pr_number": 50, "head_sha": HEAD_4, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000050", "passed_at": "2026-12-11T10:00:00Z"},
        {"pr_number": 10, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000010", "passed_at": "2026-12-11T10:01:00Z"},
        {"pr_number": 10, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000010", "passed_at": "2026-12-11T10:03:00Z"},
    ]

    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)

    assert summary["status"] == "ok"
    assert summary["errored_count"] == 0
    assert [m["pr_number"] for m in summary["merged"]] == [10, 20, 30]
    assert [c["onto_base"] for c in api.merge_calls] == [BASE_0, f"{1:040x}", f"{2:040x}"]
    assert summary["initial_base_sha"] == BASE_0
    assert summary["final_base_sha"] == f"{3:040x}"
    assert [s["pr_number"] for s in summary["skipped"]] == [50, 10]
    assert all(s["reason"] == "already_merged" for s in summary["skipped"])
    assert api.pages_dispatches == ["main"]
    assert api.tv_dispatches == [("main", {"paper_ids": "PMC1000010 PMC1000020 PMC1000030", "reconcile": "true"})]


def test_same_paper_collision_in_batch_is_skipped_without_double_landing() -> None:
    prs = {11: _make_pr(11, HEAD_1), 12: _make_pr(12, HEAD_2)}
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    queue = [
        {"pr_number": 11, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC7777777", "passed_at": "2026-12-11T10:00:00Z"},
        {"pr_number": 12, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC7777777", "passed_at": "2026-12-11T10:01:00Z"},
    ]
    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)
    assert [m["pr_number"] for m in summary["merged"]] == [11]
    assert [s["pr_number"] for s in summary["skipped"]] == [12]
    assert summary["skipped"][0]["reason"] == "stale_base"
    assert "PMC7777777" in summary["skipped"][0]["detail"]


# ---------------------------------------------------------------- 2. Head moved, body changed, and F2 checkout requirement


def test_head_moved_after_verdict_is_not_merged_and_skipped_loudly(
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = {
        1: _make_pr(1, HEAD_ALT),
        2: _make_pr(2, HEAD_2),
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    queue = [
        {"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001", "passed_at": "2026-12-11T10:00:00Z"},
        {"pr_number": 2, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000002", "passed_at": "2026-12-11T10:01:00Z"},
    ]
    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)

    err = capsys.readouterr().err
    assert "::warning::PR #1 skipped (head_moved)" in err
    assert [m["pr_number"] for m in summary["merged"]] == [2]
    assert len(summary["skipped"]) == 1
    assert summary["skipped"][0]["pr_number"] == 1
    assert summary["skipped"][0]["reason"] == "head_moved"
    assert HEAD_ALT in summary["skipped"][0]["detail"]
    assert HEAD_1 in summary["skipped"][0]["detail"]


def test_body_changed_after_verdict_is_skipped() -> None:
    prs = {1: _make_pr(1, HEAD_1, body="Paper: PMC1000001\nBlocked: sneaky edit\n")}
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    queue = [
        {
            "pr_number": 1,
            "head_sha": HEAD_1,
            "base_sha": BASE_0,
            "verdict": "merge",
            "pmcid": "PMC1000001",
            "body_hash": gate.compute_body_hash("Paper: PMC1000001\nBlocked: none\n"),
        }
    ]
    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)
    assert summary["merged_count"] == 0
    assert summary["skipped"][0]["reason"] == "body_changed"


def test_repo_checkout_required_by_default_f2() -> None:
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs={1: _make_pr(1, HEAD_1)})
    with pytest.raises(mw.MergeWorkerError, match="repo-root"):
        mw.run_merge_worker(
            api,
            queue=[{"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001"}],
            repo_root=None,
        )
    assert api.merge_calls == []


# ---------------------------------------------------------------- 3. B4/B5: checker_main_sha staleness, auto re-dispatch, reviews, retries


def test_moved_base_checks_clean_paper_vs_stale_checker_and_diverged() -> None:
    moved_clean = _sha("a")
    moved_code = _sha("b")
    moved_same_paper = _sha("c")
    moved_diverged = _sha("d")

    prs = {
        1: _make_pr(1, HEAD_1, base_sha=moved_clean),
        2: _make_pr(2, HEAD_2, base_sha=moved_code),
        3: _make_pr(3, HEAD_3, base_sha=moved_same_paper),
        4: _make_pr(4, HEAD_4, base_sha=moved_diverged),
    }

    # 1: base moved cleanly via unrelated paper -> merges
    api_clean = _StatefulMockGitHubAPI(
        main_sha=moved_clean,
        prs={1: prs[1]},
        comparisons={(BASE_0, moved_clean): {"status": "ahead", "files": [{"filename": "papers/PMC9/PMC9999999/paper.yaml"}]}},
    )
    res_clean = mw.run_merge_worker(
        api_clean,
        queue=[{"pr_number": 1, "head_sha": HEAD_1, "checker_main_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001"}],
        verify_repo=False,
    )
    assert [m["pr_number"] for m in res_clean["merged"]] == [1]

    # 2: base moved across checker/workflow file -> refused with stale_checker + capped auto re-dispatch
    api_code = _StatefulMockGitHubAPI(
        main_sha=moved_code,
        prs={2: prs[2]},
        comments={2: [_sticky_comment("PMC1000002", HEAD_2)]},
        comparisons={(BASE_0, moved_code): {"status": "ahead", "files": [{"filename": ".github/workflows/paper_gate.yml"}]}},
    )
    q_code = [{"pr_number": 2, "head_sha": HEAD_2, "checker_main_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000002", "body_hash": gate.compute_body_hash(prs[2]["body"])}]
    res_code = mw.run_merge_worker(api_code, queue=q_code, verify_repo=False)
    assert res_code["merged_count"] == 0
    assert res_code["skipped"][0]["reason"] == "stale_checker"
    assert len(api_code.gate_dispatches) == 1
    assert api_code.gate_dispatches[0][0] == 2
    assert mw._pr_has_label(api_code.prs[2], "checked")
    assert f"<!-- a4b-stale-main: {moved_code} -->" in api_code.comments[2][0]["body"]
    assert "status: stale_checker" in api_code.comments[2][0]["body"]

    # Re-running against the same moved_code SHA does NOT re-dispatch a second time
    res_code_again = mw.run_merge_worker(api_code, queue=q_code, verify_repo=False)
    assert res_code_again["skipped"][0]["reason"] == "stale_checker"
    assert len(api_code.gate_dispatches) == 1

    # 3: base moved inside same paper folder -> refused (stale_base)
    api_same = _StatefulMockGitHubAPI(
        main_sha=moved_same_paper,
        prs={3: prs[3]},
        comparisons={(BASE_0, moved_same_paper): {"status": "ahead", "files": [{"filename": "papers/PMC1/PMC1000003/claims.yaml"}]}},
    )
    res_same = mw.run_merge_worker(
        api_same,
        queue=[{"pr_number": 3, "head_sha": HEAD_3, "checker_main_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000003"}],
        verify_repo=False,
    )
    assert res_same["merged_count"] == 0
    assert res_same["skipped"][0]["reason"] == "stale_base"
    assert "target paper" in res_same["skipped"][0]["detail"]

    # 4: base diverged / force-pushed -> refused (stale_base)
    api_div = _StatefulMockGitHubAPI(
        main_sha=moved_diverged,
        prs={4: prs[4]},
        comparisons={(BASE_0, moved_diverged): {"status": "diverged", "files": [{"filename": "papers/PMC9/PMC9999999/paper.yaml"}]}},
    )
    res_div = mw.run_merge_worker(
        api_div,
        queue=[{"pr_number": 4, "head_sha": HEAD_4, "checker_main_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000004"}],
        verify_repo=False,
    )
    assert res_div["merged_count"] == 0
    assert res_div["skipped"][0]["reason"] == "stale_base"


def test_draft_conflict_behind_blocked_unknown_and_trusted_review_checks() -> None:
    prs = {
        1: _make_pr(1, HEAD_1, draft=True),
        2: _make_pr(2, HEAD_2, mergeable=False, mergeable_state="dirty"),
        3: _make_pr(3, HEAD_3, mergeable=True, mergeable_state="behind"),
        4: _make_pr(4, HEAD_4, mergeable=None, mergeable_state="unknown"),
        5: _make_pr(5, _sha("5"), mergeable=True, mergeable_state="blocked"),
        6: _make_pr(6, _sha("6"), unresolved_threads=2),
        7: _make_pr(7, _sha("7")),  # trusted CHANGES_REQUESTED (OWNER) -> blocked
        8: _make_pr(8, _sha("8")),  # trusted CHANGES_REQUESTED then COMMENTED -> still blocked
        9: _make_pr(9, _sha("9")),  # trusted CHANGES_REQUESTED then APPROVED -> allowed
        10: _make_pr(10, _sha("a")),  # drive-by NONE CHANGES_REQUESTED -> ignored (B4)
    }
    reviews = {
        7: [{"user": {"id": 99, "login": "rev1"}, "state": "CHANGES_REQUESTED", "author_association": "OWNER", "submitted_at": "2026-12-11T09:00:00Z"}],
        8: [
            {"user": {"id": 99, "login": "rev1"}, "state": "CHANGES_REQUESTED", "author_association": "COLLABORATOR", "submitted_at": "2026-12-11T09:00:00Z"},
            {"user": {"id": 99, "login": "rev1"}, "state": "COMMENTED", "author_association": "COLLABORATOR", "submitted_at": "2026-12-11T09:05:00Z"},
        ],
        9: [
            {"user": {"id": 99, "login": "rev1"}, "state": "CHANGES_REQUESTED", "author_association": "MEMBER", "submitted_at": "2026-12-11T09:00:00Z"},
            {"user": {"id": 99, "login": "rev1"}, "state": "APPROVED", "author_association": "MEMBER", "submitted_at": "2026-12-11T09:10:00Z"},
        ],
        10: [
            {"user": {"id": 666, "login": "drive-by"}, "state": "CHANGES_REQUESTED", "author_association": "NONE", "submitted_at": "2026-12-11T09:00:00Z"},
        ],
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs, reviews=reviews)
    queue = [
        {"pr_number": i, "head_sha": prs[i]["head"]["sha"], "base_sha": BASE_0, "verdict": "merge", "pmcid": f"PMC10000{i:02d}", "queue_order": i}
        for i in range(1, 11)
    ]
    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)

    assert [m["pr_number"] for m in summary["merged"]] == [9, 10]
    reasons = {s["pr_number"]: s["reason"] for s in summary["skipped"]}
    assert reasons == {
        1: "draft",
        2: "merge_conflict",
        3: "stale_base",
        4: "mergeable_unknown",
        5: "blocked",
        6: "unresolved_review_threads",
        7: "changes_requested",
        8: "changes_requested",
    }
    assert api.poll_counts[4] == 2


def test_external_405_retries_bounded_and_403_409_do_not_retry_and_f3_recorded() -> None:
    prs = {
        1: _make_pr(1, HEAD_1),
        2: _make_pr(2, HEAD_2),
        3: _make_pr(3, HEAD_3),
        4: _make_pr(4, HEAD_4),
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    api.inject_405_once.add(1)
    api.external_base_advance_on_405 = (_sha("e"), ["papers/PMC8/PMC8888888/paper.yaml"])
    queue = [{"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001", "queue_order": 1}]
    res1 = mw.run_merge_worker(api, queue=queue, verify_repo=False, max_external_race_retries=2)
    assert [m["pr_number"] for m in res1["merged"]] == [1]

    prs2 = {2: _make_pr(2, HEAD_2), 3: _make_pr(3, HEAD_3), 4: _make_pr(4, HEAD_4)}
    api2 = _StatefulMockGitHubAPI(
        main_sha=BASE_0,
        prs=prs2,
        comments={3: [_sticky_comment("PMC1000003", HEAD_3, cid=13)], 4: [_sticky_comment("PMC1000004", HEAD_4, cid=14)]},
    )
    api2.inject_405_always.add(2)
    api2.inject_403.add(3)
    api2.inject_409.add(4)
    q2 = [
        {"pr_number": 2, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000002", "queue_order": 1},
        {"pr_number": 3, "head_sha": HEAD_3, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000003", "queue_order": 2, "body_hash": gate.compute_body_hash(prs2[3]["body"])},
        {"pr_number": 4, "head_sha": HEAD_4, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000004", "queue_order": 3, "body_hash": gate.compute_body_hash(prs2[4]["body"])},
    ]
    res2 = mw.run_merge_worker(api2, queue=q2, verify_repo=False, max_external_race_retries=1)
    assert res2["merged_count"] == 0
    reasons = {s["pr_number"]: s["reason"] for s in res2["skipped"]}
    assert reasons == {2: "stale_base", 3: gate.MERGE_STATUS_403, 4: "merge_conflict"}
    assert api2.poll_counts[2] == 2
    assert api2.poll_counts[3] == 1
    assert api2.poll_counts[4] == 1
    # F3: 403 and 409 removed `checked` label and updated sticky comment
    assert not mw._pr_has_label(api2.prs[3], "checked")
    assert "status: behind_main_403" in api2.comments[3][0]["body"]
    assert not mw._pr_has_label(api2.prs[4], "checked")
    assert "status: merge_conflict" in api2.comments[4][0]["body"]


# ---------------------------------------------------------------- 4. B2: Artifact-backed discovery + trust bindings + F1/F4/F8/s04/s05/s09


@pytest.mark.parametrize(
    "bad_entry",
    [
        "not-a-dict",
        {"pr_number": 0, "head_sha": HEAD_1, "verdict": "merge"},
        {"pr_number": True, "head_sha": HEAD_1, "verdict": "merge"},
        {"pr_number": 5, "head_sha": "short", "verdict": "merge"},
        {"pr_number": 5, "head_sha": HEAD_1, "base_sha": "bad-sha", "verdict": "merge"},
        {"pr_number": 5, "head_sha": HEAD_1, "verdict": "bogus"},
        {"pr_number": 5, "head_sha": HEAD_1},
        {"pr_number": 5, "head_sha": HEAD_1, "verdict": "merge", "passed_at": "not-a-date"},
        {"pr_number": 5, "head_sha": HEAD_1, "verdict": "merge", "pmcid": "INVALID"},
        {"pr_number": 5, "head_sha": HEAD_1, "verdict": "merge", "body_hash": "xyz"},
        {"pr_number": 5, "head_sha": HEAD_1, "verdict": "merge", "queue_order": False},
        {"pr_number": 5, "head_sha": HEAD_1, "base_sha": BASE_0, "checker_main_sha": HEAD_1, "verdict": "merge"},
    ],
)
def test_malformed_verdict_metadata_fails_loudly(bad_entry: Any) -> None:
    with pytest.raises(mw.MergeWorkerError):
        mw.validate_verdict_record(bad_entry)


def test_sticky_verdict_marker_parsing_removed_and_artifact_discovery_binds_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # F1: sticky verdict parsing is completely gone
    assert not hasattr(mw, "parse_sticky_verdict")

    # B2 + s04 + s05 + s09 + F4 + F8:
    # - PR #10: valid artifact, checked_at=10:05, even though sticky updated_at=10:59 (F8 order uses checked_at)
    # - PR #11: malformed artifact JSON -> errored_count == 1
    # - PR #12: missing 'checked' label with require_checked_label=True -> skipped (kills s04)
    # - PR #13: artifact verdict='fail' -> skipped (non_merge_verdict, kills s05 equivalent)
    # - PR #14: valid artifact, checked_at=10:01 (sorts BEFORE #10), plus contributor-authored fake sticky (kills s09)
    prs = {
        10: _make_pr(10, HEAD_1, labels=["checked"]),
        11: _make_pr(11, HEAD_2, labels=["checked"]),
        12: _make_pr(12, HEAD_3, labels=[]),
        13: _make_pr(13, HEAD_4, labels=["checked"]),
        14: _make_pr(14, _sha("e"), labels=["checked"]),
    }
    contributor_fake_sticky = _sticky_comment(
        "PMC1000014", _sha("e"), passed_at="2026-12-11T11:59:00Z", cid=777,
        user={"id": 9999, "type": "User", "login": "evil"},
    )
    api = _StatefulMockGitHubAPI(
        main_sha=BASE_0,
        prs=prs,
        comments={
            10: [_sticky_comment("PMC1000010", HEAD_1, passed_at="2026-12-11T10:59:00Z", cid=10)],
            14: [
                contributor_fake_sticky,
                _sticky_comment("PMC1000014", _sha("e"), passed_at="2026-12-11T10:01:00Z", cid=14),
            ],
        },
    )
    api.add_gate_artifact_run(
        100, 10, HEAD_1,
        _make_gate_artifact_payload(10, HEAD_1, pmcid="PMC1000010", checked_at="2026-12-11T10:05:00Z"),
        updated_at="2026-12-11T10:05:00Z",
    )
    # PR #11 malformed JSON inside artifact zip
    api.workflow_runs.append(_make_gate_run(101, 11, HEAD_2, updated_at="2026-12-11T10:02:00Z"))
    api.run_artifacts[101] = [{"id": 1011, "name": mw.GATE_ARTIFACT_NAME, "expired": False}]
    api.artifact_zips[1011] = _make_verdict_zip({"pr_number": 11, "checked_sha": HEAD_2, "event": "pull_request_target"})  # missing checker_main_sha
    api.add_gate_artifact_run(
        102, 12, HEAD_3,
        _make_gate_artifact_payload(12, HEAD_3, pmcid="PMC1000012", checked_at="2026-12-11T10:00:00Z"),
    )
    api.add_gate_artifact_run(
        103, 13, HEAD_4,
        _make_gate_artifact_payload(13, HEAD_4, pmcid="PMC1000013", verdict="fail"),
    )
    api.add_gate_artifact_run(
        104, 14, _sha("e"),
        _make_gate_artifact_payload(14, _sha("e"), pmcid="PMC1000014", checked_at="2026-12-11T10:01:00Z"),
        updated_at="2026-12-11T10:01:00Z",
    )

    # Note: _find_sticky_comment MUST ignore contributor_fake_sticky (id=777) and pick bot sticky (id=14) -> kills s09
    assert mw._find_sticky_comment(api.comments[14])["id"] == 14

    summary = mw.run_merge_worker(api, require_checked_label=True, verify_repo=False)
    err = capsys.readouterr().err
    assert "::error::" in err
    assert summary["status"] == "error"
    assert summary["queued_count"] == 3  # #10, #14 + malformed #11; PR #13 verdict='fail' never enters queue
    assert [m["pr_number"] for m in summary["merged"]] == [14, 10]
    assert [e["pr_number"] for e in summary["errored"]] == [11]
    assert summary["errored"][0]["reason"] == "malformed_verdict_metadata"
    skip_reasons = {s["pr_number"]: s["reason"] for s in summary["skipped"]}
    assert skip_reasons[12] == "missing_checked_label"
    assert skip_reasons[13] == "non_merge_verdict"
    assert next(s for s in summary["skipped"] if s["pr_number"] == 13)["detail"] == "gate artifact verdict='fail'"
    # F3: bot sticky on #14 updated (never the contributor fake #777!)
    assert "**Paper gate passed and merged**" in api.comments[14][1]["body"]
    assert "**Paper gate passed and merged**" not in api.comments[14][0]["body"]

    # CLI exits 1 on errored queue file, still writes summary & outputs in finally
    q_bad = tmp_path / "bad_queue.json"
    q_bad.write_text(json.dumps([{"pr_number": 11, "head_sha": "bad", "verdict": "merge"}]), encoding="utf-8")
    gh_out = tmp_path / "gh_out.txt"
    monkeypatch.setattr(mw, "MergeWorkerGitHubAPI", lambda repo, token=None: api)
    assert mw.main(["--repo", "owner/repo", "--queue-file", str(q_bad), "--dry-run", "--no-dispatch", "--github-output", str(gh_out)]) == 1
    assert "status=error" in gh_out.read_text(encoding="utf-8")


def test_untrusted_gate_runs_rejected_by_discovery() -> None:
    prs = {
        1: _make_pr(1, HEAD_1),
        2: _make_pr(2, HEAD_2),
        3: _make_pr(3, HEAD_3),
        4: _make_pr(4, HEAD_4),
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    # 1: pull_request event (never trusted)
    api.add_gate_artifact_run(10, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, event="pull_request_target"), event="pull_request")
    # 2: wrong workflow path
    api.add_gate_artifact_run(11, 2, HEAD_2, _make_gate_artifact_payload(2, HEAD_2), path=".github/workflows/evil.yml")
    # 3: workflow_dispatch on non-main branch
    api.add_gate_artifact_run(
        12, 3, HEAD_3,
        _make_gate_artifact_payload(3, HEAD_3, event="workflow_dispatch"),
        event="workflow_dispatch",
        head_branch="feature-branch",
    )
    # 4: conclusion failure
    api.add_gate_artifact_run(13, 4, HEAD_4, _make_gate_artifact_payload(4, HEAD_4), conclusion="failure")

    summary = mw.run_merge_worker(api, verify_repo=False)
    assert summary["merged_count"] == 0
    assert {s["pr_number"]: s["reason"] for s in summary["skipped"]} == {
        1: "no_passed_verdict",
        2: "no_passed_verdict",
        3: "no_passed_verdict",
        4: "no_passed_verdict",
    }


def test_b3_api_error_after_merge_isolates_per_pr_and_runs_dispatches() -> None:
    prs = {
        1: _make_pr(1, HEAD_1),
        2: _make_pr(2, HEAD_2),
        3: _make_pr(3, HEAD_3),
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    api.fail_get_pr[2] = gate.GitHubHTTPError(502, "Bad Gateway")
    queue = [
        {"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001"},
        {"pr_number": 2, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000002"},
        {"pr_number": 3, "head_sha": HEAD_3, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000003"},
    ]
    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)
    assert summary["status"] == "error"
    assert [m["pr_number"] for m in summary["merged"]] == [1, 3]
    assert [e["pr_number"] for e in summary["errored"]] == [2]
    assert api.pages_dispatches == ["main"]
    assert api.tv_dispatches == [("main", {"paper_ids": "PMC1000001 PMC1000003", "reconcile": "true"})]


def test_r03_rate_limit_stops_drain_immediately() -> None:
    prs = {
        1: _make_pr(1, HEAD_1),
        2: _make_pr(2, HEAD_2),
    }
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    api.fail_get_pr[1] = gate.GitHubHTTPError(403, "API rate limit exceeded", rate_limited=True)
    queue = [
        {"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001"},
        {"pr_number": 2, "head_sha": HEAD_2, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000002"},
    ]
    summary = mw.run_merge_worker(api, queue=queue, verify_repo=False)
    assert summary["merged_count"] == 0
    assert [e["pr_number"] for e in summary["errored"]] == [1]
    assert 2 not in api.poll_counts  # stopped on PR 1 rate limit without calling PR 2


def test_f4_listing_page_cap_sets_error_and_f6_sanitizes_warning(capsys: pytest.CaptureFixture[str]) -> None:
    prs = {1: _make_pr(1, HEAD_ALT)}
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    api.last_open_prs_truncated = True
    api.add_gate_artifact_run(10, 1, HEAD_ALT, _make_gate_artifact_payload(1, HEAD_ALT))
    summary = mw.run_merge_worker(api, verify_repo=False)
    assert summary["status"] == "error"
    assert any(e["reason"] == "open_prs_page_cap" for e in summary["errored"])

    rec = mw.validate_verdict_record({"pr_number": 1, "head_sha": HEAD_1, "verdict": "merge"})
    entry = mw._skip_entry(rec, "verification_failed", "bad\nline<<EOF\x07end")
    err = capsys.readouterr().err
    assert "\nline" not in err and "<<" not in err
    assert entry["detail"] == "bad line< <EOF end"


# ---------------------------------------------------------------- 5. Real git integration: B2 (review_add + issue_comment), p01, p02


def _setup_real_git_pr_repo(tmp_path: Path):
    seed = _init_repo_with_main(tmp_path / "seed")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    return seed, origin, checkout


def test_real_git_sequential_merge_and_duplicate_id_detection(tmp_path: Path) -> None:
    seed, origin, checkout = _setup_real_git_pr_repo(tmp_path)

    def make_paper_pr(pr_num: int, pmcid: str, doi: str, pmid: str, login: str, uid: int) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        work = tmp_path / f"work_{pr_num}"
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
        _git(work, "config", "user.name", "Contributor")
        _git(work, "config", "user.email", "user@example.org")
        _git(work, "checkout", "-qb", f"pr-{pr_num}")
        shard = pmcid[:7]
        folder = f"papers/{shard}/{pmcid}"
        blobs = _sample_yaml_blobs(pmcid=pmcid, contributor=login, pmid=pmid, doi=doi)
        (work / folder).mkdir(parents=True)
        for name, raw in blobs.items():
            (work / folder / name).write_bytes(raw)
        _git(work, "add", "-A")
        _git(work, "commit", "-qm", f"Add {pmcid}")
        head_sha = _git(work, "rev-parse", "HEAD")
        _git(work, "push", "-q", str(origin), f"HEAD:refs/pull/{pr_num}/head")
        files = [
            {"filename": f"{folder}/{k}", "status": "added", "sha": _git(work, "rev-parse", f"HEAD:{folder}/{k}")}
            for k in blobs
        ]
        pr = {
            "number": pr_num,
            "state": "open",
            "draft": False,
            "merged": False,
            "base": {"ref": "main", "sha": _git(seed, "rev-parse", "HEAD")},
            "head": {"sha": head_sha},
            "user": {"login": login, "id": uid},
            "commits": 1,
            "changed_files": len(files),
            "body": f"Paper: {pmcid}\nBlocked: none\n",
            "mergeable": True,
            "mergeable_state": "clean",
            "labels": [{"name": "checked"}],
        }
        return head_sha, pr, files

    base_sha = _git(seed, "rev-parse", "HEAD")
    h1, pr1, f1 = make_paper_pr(101, "PMC1000101", "10.1234/p101", "10000101", "alice-bio", 2001)
    h2, pr2, f2 = make_paper_pr(102, "PMC1000102", "10.1234/p102", "10000102", "bob-bio", 2002)
    h3, pr3, f3 = make_paper_pr(103, "PMC1000103", "10.1234/p101", "10000101", "carol-bio", 2003)

    class _GitBackedAPI(_StatefulMockGitHubAPI):
        def __init__(self) -> None:
            super().__init__(main_sha=base_sha, prs={101: pr1, 102: pr2, 103: pr3})
            self.files_map = {101: f1, 102: f2, 103: f3}

        def list_pr_files(self, pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
            return list(self.files_map[pr_number])

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            for f in self.files_map[pr_number]:
                rel = f["filename"]
                raw = subprocess.run(
                    ["git", "-C", str(origin), "show", f"{sha}:{rel}"],
                    check=True,
                    capture_output=True,
                ).stdout
                dest = seed / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            _git(seed, "add", "-A")
            _git(seed, "commit", "-qm", title)
            new_main = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
            self.main_sha = new_main
            self.prs[pr_number]["state"] = "closed"
            self.prs[pr_number]["merged"] = True
            self.merge_calls.append({"pr_number": pr_number, "sha": sha, "merge_sha": new_main})
            return {"merged": True, "sha": new_main}

        def get_commit(self, commit_sha: str) -> dict[str, Any]:
            names = subprocess.run(
                ["git", "-C", str(seed), "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            return {"sha": commit_sha, "files": [{"filename": n} for n in names if n]}

    api = _GitBackedAPI()
    queue = [
        {"pr_number": 101, "head_sha": h1, "checker_main_sha": base_sha, "verdict": "merge", "pmcid": "PMC1000101", "passed_at": "2026-12-11T10:00:00Z"},
        {"pr_number": 102, "head_sha": h2, "checker_main_sha": base_sha, "verdict": "merge", "pmcid": "PMC1000102", "passed_at": "2026-12-11T10:01:00Z"},
        {"pr_number": 103, "head_sha": h3, "checker_main_sha": base_sha, "verdict": "merge", "pmcid": "PMC1000103", "passed_at": "2026-12-11T10:02:00Z"},
    ]
    summary = mw.run_merge_worker(
        api,
        queue=queue,
        repo_root=checkout,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    assert [m["pr_number"] for m in summary["merged"]] == [101, 102]
    assert [s["pr_number"] for s in summary["skipped"]] == [103]
    assert summary["skipped"][0]["reason"] == "stale_base"
    assert "duplicate on fresh main" in summary["skipped"][0]["detail"]


def test_p01_and_p02_post_merge_checks_catch_disallowed_paths_and_concurrent_duplicates(tmp_path: Path) -> None:
    seed, origin, checkout = _setup_real_git_pr_repo(tmp_path)

    def make_pr(pr_num: int, pmcid: str, doi: str, pmid: str, login: str) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
        work = tmp_path / f"work_{pr_num}"
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
        _git(work, "config", "user.name", "Contributor")
        _git(work, "config", "user.email", "user@example.org")
        _git(work, "checkout", "-qb", f"pr-{pr_num}")
        folder = f"papers/{pmcid[:7]}/{pmcid}"
        blobs = _sample_yaml_blobs(pmcid=pmcid, contributor=login, pmid=pmid, doi=doi)
        (work / folder).mkdir(parents=True)
        for k, v in blobs.items():
            (work / folder / k).write_bytes(raw := v)
        _git(work, "add", "-A")
        _git(work, "commit", "-qm", f"Add {pmcid}")
        h = _git(work, "rev-parse", "HEAD")
        _git(work, "push", "-q", str(origin), f"HEAD:refs/pull/{pr_num}/head")
        files = [{"filename": f"{folder}/{k}", "status": "added", "sha": _git(work, "rev-parse", f"HEAD:{folder}/{k}")} for k in blobs]
        pr = {
            "number": pr_num, "state": "open", "draft": False, "merged": False,
            "base": {"ref": "main", "sha": _git(seed, "rev-parse", "HEAD")},
            "head": {"sha": h}, "user": {"login": login, "id": 3000 + pr_num},
            "commits": 1, "changed_files": len(files),
            "body": f"Paper: {pmcid}\nBlocked: none\n",
            "mergeable": True, "mergeable_state": "clean", "labels": [{"name": "checked"}],
        }
        return h, pr, files

    base_sha = _git(seed, "rev-parse", "HEAD")
    h1, pr1, f1 = make_pr(201, "PMC2000201", "10.1234/p201", "20000201", "alice-bio")
    h2, pr2, f2 = make_pr(202, "PMC2000202", "10.1234/p202", "20000202", "bob-bio")

    class _PostMergeTrapAPI(_StatefulMockGitHubAPI):
        def __init__(self) -> None:
            super().__init__(main_sha=base_sha, prs={201: pr1, 202: pr2})
            self.files_map = {201: f1, 202: f2}

        def list_pr_files(self, pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
            return list(self.files_map[pr_number])

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            if pr_number == 202:
                # Simulate external concurrent landing of duplicate PMID/DOI for PR 202 right before 202 lands
                dup_folder = seed / "papers" / "PMC2000" / "PMC2000999"
                dup_folder.mkdir(parents=True, exist_ok=True)
                for k, v in _sample_yaml_blobs(pmcid="PMC2000999", contributor="other", pmid="20000202", doi="10.1234/p202").items():
                    (dup_folder / k).write_bytes(v)
                _git(seed, "add", "-A")
                _git(seed, "commit", "-qm", "Concurrent duplicate")
            for f in self.files_map[pr_number]:
                rel = f["filename"]
                raw = subprocess.run(["git", "-C", str(origin), "show", f"{sha}:{rel}"], check=True, capture_output=True).stdout
                dest = seed / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            _git(seed, "add", "-A")
            _git(seed, "commit", "-qm", title)
            new_main = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
            self.main_sha = new_main
            self.prs[pr_number]["state"] = "closed"
            self.prs[pr_number]["merged"] = True
            return {"merged": True, "sha": new_main}

        def get_commit(self, commit_sha: str) -> dict[str, Any]:
            if commit_sha == self.prs[201].get("_merge_sha"):
                return {"sha": commit_sha, "files": [{"filename": ".github/workflows/ci.yml"}]}
            names = subprocess.run(
                ["git", "-C", str(seed), "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha],
                check=True, capture_output=True, text=True,
            ).stdout.splitlines()
            return {"sha": commit_sha, "files": [{"filename": n} for n in names if n]}

    api = _PostMergeTrapAPI()
    # Patch get_commit for PR 201 merge_sha specifically to simulate disallowed path (kills p01)
    orig_merge = api.merge_pr

    def tracked_merge(pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        resp = orig_merge(pr_number, sha, title, message)
        if pr_number == 201:
            api.prs[201]["_merge_sha"] = resp["sha"]
        return resp

    api.merge_pr = tracked_merge  # type: ignore[method-assign]

    queue = [
        {"pr_number": 201, "head_sha": h1, "checker_main_sha": base_sha, "verdict": "merge", "pmcid": "PMC2000201", "passed_at": "2026-12-11T10:00:00Z"},
        {"pr_number": 202, "head_sha": h2, "checker_main_sha": base_sha, "verdict": "merge", "pmcid": "PMC2000202", "passed_at": "2026-12-11T10:01:00Z"},
    ]
    summary = mw.run_merge_worker(
        api,
        queue=queue,
        repo_root=checkout,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
    )
    # B3: Both merges are STILL recorded in `merged` and dispatches still ran despite post-merge errors!
    assert [m["pr_number"] for m in summary["merged"]] == [201, 202]
    assert api.pages_dispatches == ["main"]
    errs = {e["pr_number"]: e["reason"] for e in summary["errored"]}
    assert errs[201] == "post_merge_failed"  # kills p01
    assert errs[202] == gate.MERGE_STATUS_DUP  # kills p02


def test_b2_issue_comment_approval_and_review_claims_hash_carried_from_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed, origin, checkout = _setup_real_git_pr_repo(tmp_path)
    pmcid = "PMC3000301"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    seed_blobs = _sample_yaml_blobs(pmcid=pmcid, contributor="alice-bio", pmid="30000301", doi="10.1234/p301")
    (seed / folder).mkdir(parents=True)
    for k, v in seed_blobs.items():
        (seed / folder / k).write_bytes(v)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", f"Seed {pmcid}")
    _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
    base_sha = _git(seed, "rev-parse", "HEAD")

    # PR #301: third-party edit suggestion approved via issue_comment (a4b-approve)
    work1 = tmp_path / "work_301"
    subprocess.run(["git", "clone", "-q", str(origin), str(work1)], check=True)
    _git(work1, "config", "user.name", "Suggester")
    _git(work1, "config", "user.email", "user@example.org")
    _git(work1, "checkout", "-qb", "pr-301")
    edited_paper = seed_blobs["paper.yaml"].decode("utf-8") + "\n# approved suggestion\n"
    (work1 / folder / "paper.yaml").write_text(edited_paper, encoding="utf-8")
    _git(work1, "add", "-A")
    _git(work1, "commit", "-qm", "Suggest edit")
    h1 = _git(work1, "rev-parse", "HEAD")
    _git(work1, "push", "-q", str(origin), "HEAD:refs/pull/301/head")
    f1 = [{"filename": f"{folder}/paper.yaml", "status": "modified", "sha": _git(work1, "rev-parse", f"HEAD:{folder}/paper.yaml")}]
    pr1 = {
        "number": 301, "state": "open", "draft": False, "merged": False,
        "base": {"ref": "main", "sha": base_sha}, "head": {"sha": h1},
        "user": {"login": "bob-suggester", "id": 4001},
        "commits": 1, "changed_files": 1,
        "body": f"Paper: {pmcid}\nBlocked: none\n",
        "mergeable": True, "mergeable_state": "clean", "labels": [{"name": "checked"}],
    }

    # PR #302: review_add on PMC3000302 carrying claims_hash from gate artifact (verified without PyYAML)
    pmcid2 = "PMC3000302"
    folder2 = f"papers/{pmcid2[:7]}/{pmcid2}"
    seed_blobs2 = _sample_yaml_blobs(pmcid=pmcid2, contributor="alice-bio", pmid="30000302", doi="10.1234/p302")
    (seed / folder2).mkdir(parents=True)
    for k, v in seed_blobs2.items():
        (seed / folder2 / k).write_bytes(v)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", f"Seed {pmcid2}")
    _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
    base_sha = _git(seed, "rev-parse", "HEAD")

    claims_raw = seed_blobs2["claims.yaml"]
    claims_hash = f"{gate._common.hashlib.sha256(claims_raw).hexdigest()}:{gate.claims_content_sha256(claims_raw)}"
    work2 = tmp_path / "work_302"
    subprocess.run(["git", "clone", "-q", str(origin), str(work2)], check=True)
    _git(work2, "config", "user.name", "Reviewer")
    _git(work2, "config", "user.email", "user@example.org")
    _git(work2, "checkout", "-qb", "pr-302")
    rev_dir = work2 / folder2 / "reviews"
    rev_dir.mkdir(parents=True)
    rev_yaml = (
        f"schema_version: '0.4'\n"
        f"paper_id: {pmcid2}\n"
        f"claims_sha256: {gate._common.hashlib.sha256(claims_raw).hexdigest()}\n"
        f"claims_content_sha256: {gate.claims_content_sha256(claims_raw)}\n"
        f"provenance:\n"
        f"  reviewer: carol-rev\n"
        f"  reviewer_id: 4002\n"
        f"verdicts:\n"
        f"  - claim_id: c1\n"
        f"    verdict: supported\n"
    )
    (rev_dir / "carol-rev.yaml").write_text(rev_yaml, encoding="utf-8")
    _git(work2, "add", "-A")
    _git(work2, "commit", "-qm", "Add review")
    h2 = _git(work2, "rev-parse", "HEAD")
    _git(work2, "push", "-q", str(origin), "HEAD:refs/pull/302/head")
    f2 = [{"filename": f"{folder2}/reviews/carol-rev.yaml", "status": "added", "sha": _git(work2, "rev-parse", f"HEAD:{folder2}/reviews/carol-rev.yaml")}]
    pr2 = {
        "number": 302, "state": "open", "draft": False, "merged": False,
        "base": {"ref": "main", "sha": base_sha}, "head": {"sha": h2},
        "user": {"login": "carol-rev", "id": 4002},
        "commits": 1, "changed_files": 1,
        "body": f"Paper: {pmcid2}\nBlocked: none\n",
        "mergeable": True, "mergeable_state": "clean", "labels": [{"name": "checked"}],
    }

    class _B2API(_StatefulMockGitHubAPI):
        def list_pr_files(self, pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
            return f1 if pr_number == 301 else f2

        def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
            return [{"state": "closed", "merged_at": "2026-12-11T00:00:00Z", "merge_commit_sha": commit_sha, "base": {"ref": "main"}, "user": {"login": "alice-bio", "id": 5001}}]

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            for f in self.list_pr_files(pr_number):
                rel = f["filename"]
                raw = subprocess.run(["git", "-C", str(origin), "show", f"{sha}:{rel}"], check=True, capture_output=True).stdout
                dest = seed / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
            _git(seed, "add", "-A")
            _git(seed, "commit", "-qm", title)
            new_main = _git(seed, "rev-parse", "HEAD")
            _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
            self.main_sha = new_main
            self.prs[pr_number]["state"] = "closed"
            self.prs[pr_number]["merged"] = True
            return {"merged": True, "sha": new_main}

        def get_commit(self, commit_sha: str) -> dict[str, Any]:
            names = subprocess.run(
                ["git", "-C", str(seed), "diff-tree", "--no-commit-id", "--name-only", "-r", commit_sha],
                check=True, capture_output=True, text=True,
            ).stdout.splitlines()
            return {"sha": commit_sha, "files": [{"filename": n} for n in names if n]}

    api = _B2API(
        main_sha=base_sha,
        prs={301: pr1, 302: pr2},
        comments={
            301: [{
                "id": 888,
                "user": {"login": "alice-bio", "id": 5001, "type": "User"},
                "author_association": "CONTRIBUTOR",
                "body": f"a4b-approve {h1}",
                "created_at": "2026-12-11T09:00:00Z",
                "updated_at": "2026-12-11T09:00:00Z",
            }],
        },
    )
    api.add_gate_artifact_run(
        3010, 301, h1,
        _make_gate_artifact_payload(
            301, h1, checker_main_sha=base_sha, pmcid=pmcid, mode="suggestion",
            body=pr1["body"], event="issue_comment", approval_comment_id=888, checked_at="2026-12-11T10:00:00Z",
        ),
        event="issue_comment",
        head_branch="main",
    )
    api.add_gate_artifact_run(
        3020, 302, h2,
        _make_gate_artifact_payload(
            302, h2, checker_main_sha=base_sha, pmcid=pmcid2, mode="review_add",
            body=pr2["body"], claims_hash=claims_hash, checked_at="2026-12-11T10:01:00Z",
        ),
    )

    monkeypatch.setitem(sys.modules, "yaml", None)
    summary = mw.run_merge_worker(
        api,
        repo_root=checkout,
        refresh_main=True,
        remote_url=str(origin),
        allow_local_remote=True,
        owner_login="Harlan144",
    )
    assert [m["pr_number"] for m in summary["merged"]] == [301, 302]


# ---------------------------------------------------------------- 6. Workflow YAML validation, isolated stdlib execution, F5 pagination


def test_merge_worker_and_paper_gate_workflow_yaml_security_and_b1_cutover() -> None:
    raw = WORKFLOW_YML.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    assert wf["permissions"] == {}
    assert "secrets." not in raw

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"schedule", "workflow_dispatch", "workflow_run"}
    assert triggers["workflow_run"]["workflows"] == ["Paper gate"]
    assert triggers["workflow_run"]["types"] == ["completed"]

    conc = wf["concurrency"]
    assert conc["group"] == "paper-merge-worker"
    assert conc["cancel-in-progress"] is False

    jobs = wf["jobs"]
    assert set(jobs) == {"merge-worker"}
    job = jobs["merge-worker"]
    assert job["if"] == (
        "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main' && "
        "(github.event_name != 'workflow_run' || github.event.workflow_run.conclusion == 'success') && "
        "(github.event_name != 'workflow_run' || (github.event.workflow_run.event != 'pull_request' && "
        "github.event.workflow_run.path == '.github/workflows/paper_gate.yml'))"
    )
    assert job["permissions"] == {"contents": "write", "pull-requests": "write", "actions": "write"}
    assert isinstance(job["timeout-minutes"], int) and job["timeout-minutes"] <= 30

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    runs: list[str] = []
    has_setup_python = False
    for step in job["steps"]:
        if "uses" in step:
            assert sha_pin_re.fullmatch(step["uses"]), f"unpinned action {step['uses']!r}"
            if step["uses"].startswith("actions/checkout@"):
                w = step.get("with") or {}
                assert w.get("ref") == "main"
                assert w.get("fetch-depth") == 0
                assert w.get("persist-credentials") is False
            if step["uses"].startswith("actions/setup-python@"):
                has_setup_python = True
                assert (step.get("with") or {}).get("python-version") == "3.13"
        if "run" in step:
            assert "${{" not in step["run"], f"raw expression inside run block: {step['run']!r}"
            assert "pip" not in step["run"], "merge worker must stay stdlib + git only (no pip)"
            runs.append(step["run"])

    assert has_setup_python
    assert any("python -I scripts/merge_worker.py" in r for r in runs)

    # B1: paper_gate.yml has no parallel merge job and uploads paper-gate-verdict artifact
    gate_wf = yaml.safe_load(PAPER_GATE_YML.read_text(encoding="utf-8"))
    assert "merge" not in gate_wf["jobs"]
    assert any(
        (s.get("with") or {}).get("name") == "paper-gate-verdict"
        for s in gate_wf["jobs"]["gate"]["steps"]
        if str(s.get("uses", "")).startswith("actions/upload-artifact@")
    )


def test_merge_worker_isolated_mode_and_stdlib_only_execution(tmp_path: Path) -> None:
    clean_env = {"PATH": os.environ.get("PATH", "")}
    help_proc = subprocess.run(
        [sys.executable, "-I", str(WORKER_SCRIPT), "--help"],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "--queue-file" in help_proc.stdout and "--refresh-main" in help_proc.stdout

    probe = """
import importlib
import importlib.abc
import importlib.util
from pathlib import Path
import sys

STDLIB = set(sys.stdlib_module_names) | set(sys.builtin_module_names)
ALLOWED_LOCAL = {"merge_worker", "_paper_gate"}

class _BlockNonStdlib(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        top = fullname.split(".", 1)[0]
        if top in STDLIB or top in ALLOWED_LOCAL:
            return None
        raise ImportError(f"blocked non-stdlib import: {fullname}")

sys.meta_path.insert(0, _BlockNonStdlib())
spec = importlib.util.spec_from_file_location("merge_worker", Path("scripts/merge_worker.py").resolve())
mod = importlib.util.module_from_spec(spec)
sys.modules["merge_worker"] = mod
spec.loader.exec_module(mod)
rec = mod.validate_verdict_record({"pr_number": 7, "head_sha": "a" * 40, "checker_main_sha": "b" * 40, "verdict": "merge"})
assert rec.pr_number == 7
print("MERGE_WORKER_STDLIB_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "MERGE_WORKER_STDLIB_OK" in proc.stdout


def test_cli_github_output_step_summary_and_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prs = {1: _make_pr(1, HEAD_1)}
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs)
    q_file = tmp_path / "queue.json"
    q_file.write_text(
        json.dumps([{"pr_number": 1, "head_sha": HEAD_1, "base_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000001"}]),
        encoding="utf-8",
    )
    gh_out = tmp_path / "gh_output.txt"
    sum_out = tmp_path / "summary.json"
    step_sum = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_sum))
    monkeypatch.setattr(mw, "MergeWorkerGitHubAPI", lambda repo, token=None: api)

    rc = mw.main([
        "--repo", "owner/repo",
        "--queue-file", str(q_file),
        "--dry-run",
        "--summary-out", str(sum_out),
        "--github-output", str(gh_out),
    ])
    assert rc == 0
    stdout_summary = json.loads(capsys.readouterr().out)
    assert stdout_summary["ready_count"] == 1
    assert stdout_summary["merged_count"] == 0
    assert api.merge_calls == []
    assert "merged_count=0" in gh_out.read_text(encoding="utf-8")
    assert "Serialized Merge Worker Summary" in step_sum.read_text(encoding="utf-8")


def test_http_client_user_agent_and_f5_comment_link_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_reqs: list[tuple[str, str, str | None]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None):
        seen_reqs.append((req.get_method(), req.full_url, req.get_header("User-agent")))
        hdrs = email.message.Message()
        url = req.full_url
        if "/pulls?" in url:
            payload: Any = [{"number": 1, "state": "open"}]
        elif "/reviews" in url:
            payload = [{"user": {"id": 9, "login": "rev"}, "state": "APPROVED"}]
        elif "/git/ref/heads/main" in url:
            payload = {"object": {"sha": BASE_0}}
        elif "/compare/" in url:
            payload = {"status": "ahead", "files": [{"filename": "papers/PMC1/PMC1000001/paper.yaml"}]}
        elif "/issues/1/comments?per_page=100&page=1" in url:
            payload = [{"id": i, "body": f"c{i}"} for i in range(1, 101)]
            hdrs["Link"] = '<https://api.github.com/repos/owner/repo/issues/1/comments?per_page=100&page=3>; rel="last"'
        elif "/issues/1/comments?per_page=100&page=3" in url:
            payload = [{"id": 250, "body": "late-sticky"}]
        else:
            payload = {}
        resp = urllib.response.addinfourl(io.BytesIO(json.dumps(payload).encode("utf-8")), hdrs, url, 200)
        resp.msg = "OK"
        return resp

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = mw.MergeWorkerGitHubAPI("owner/repo", token="tok")
    assert client.list_open_prs() == [{"number": 1, "state": "open"}]
    assert client.list_pr_reviews(1)[0]["state"] == "APPROVED"
    assert client.get_ref("heads/main")["object"]["sha"] == BASE_0
    assert client.compare_commits(BASE_0, HEAD_1)["status"] == "ahead"
    comments = client.list_issue_comments(1)  # total=None -> uses Link rel="last" (F5)
    assert any(c["id"] == 250 for c in comments)
    assert len(seen_reqs) == 6
    assert all(ua == "Python-urllib/3" for _, _, ua in seen_reqs)


def test_gate_run_check_writes_verdict_artifact_and_sweep_handles_stale_checker(tmp_path: Path) -> None:
    import sweep_paper_gate as sweep
    from test_kan187_paper_gate import FakeGitHubAPI

    seed, _, _ = _setup_real_git_pr_repo(tmp_path)
    pmcid = "PMC4000401"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    blobs = _sample_yaml_blobs(pmcid=pmcid, contributor="alice-bio", pmid="40000401", doi="10.1234/p401")
    work = tmp_path / "pr_work"
    subprocess.run(["git", "clone", "-q", str(seed), str(work)], check=True)
    _git(work, "config", "user.name", "Alice")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", "pr-401")
    (work / folder).mkdir(parents=True)
    for k, v in blobs.items():
        (work / folder / k).write_bytes(v)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"Add {pmcid}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(seed), f"HEAD:refs/pull/401/head")
    files = [{"filename": f"{folder}/{k}", "status": "added"} for k in blobs]
    pr = {
        "number": 401, "state": "open", "draft": False, "merged": False,
        "base": {"ref": "main", "sha": _git(seed, "rev-parse", "HEAD")},
        "head": {"sha": head_sha}, "user": {"login": "alice-bio", "id": 6001},
        "commits": 1, "changed_files": len(files),
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    verdict_file = tmp_path / "_gate_verdict" / "verdict.json"
    out = gate.run_check(
        api,
        seed,
        401,
        "pull_request_target",
        remote_url=str(seed),
        allow_local_remote=True,
        stage_runner=lambda r, c, b: ({"docs": {"paper": {"schema_version": "0.4", "paper_id": pmcid, "pmcid": pmcid, "access_status": "open_access_reuse", "provenance": {"contributor": "alice-bio"}, "kind": "review"}}}, []),
        verdict_out=verdict_file,
    )
    assert out is not None and out["verdict"] == "merge"
    art = json.loads(verdict_file.read_text(encoding="utf-8"))
    assert art["pr_number"] == 401
    assert art["checked_sha"] == head_sha
    assert art["checker_main_sha"] == _git(seed, "rev-parse", "HEAD")
    assert art["event"] == "pull_request_target"
    assert art["approval_comment_id"] is None

    # Sweep respects stale_checker: skips when <!-- a4b-stale-main: ... --> already dispatched, retries when absent
    bh = gate.compute_body_hash(pr["body"])
    sticky_dispatched = {
        "id": 1, "user": dict(BOT_USER), "updated_at": "2026-12-11T10:00:00Z",
        "body": gate.render_sticky_comment("fail", pmcid, head_sha, {
            "mode": "new", "stale_checker": True, "stale_main_sha": BASE_0, "body_hash": bh, "pr_number": 401,
        }),
    }
    assert sweep.evaluate_pr(pr, [sticky_dispatched]) == (False, "up to date")

    sticky_pending = {
        "id": 2, "user": dict(BOT_USER), "updated_at": "2026-12-11T10:00:00Z",
        "body": gate.render_sticky_comment("fail", pmcid, head_sha, {
            "mode": "new", "stale_checker": True, "body_hash": bh, "pr_number": 401,
        }),
    }
    assert sweep.evaluate_pr(pr, [sticky_pending]) == (True, "checker stale on main")


def test_r3_n1_stale_base_regate_and_terminal_duplicate_on_main(tmp_path: Path) -> None:
    moved_same = _sha("c")
    moved_again = _sha("d")
    prs = {3: _make_pr(3, HEAD_3, base_sha=moved_same, labels=["checked"])}
    api = _StatefulMockGitHubAPI(
        main_sha=moved_same,
        prs=prs,
        comments={3: [_sticky_comment("PMC1000003", HEAD_3)]},
        comparisons={(BASE_0, moved_same): {"status": "ahead", "files": [{"filename": "papers/PMC1/PMC1000003/claims.yaml"}]}},
    )
    q = [{"pr_number": 3, "head_sha": HEAD_3, "checker_main_sha": BASE_0, "verdict": "merge", "pmcid": "PMC1000003", "body_hash": gate.compute_body_hash(prs[3]["body"])}]
    res1 = mw.run_merge_worker(api, queue=q, verify_repo=False)
    assert res1["skipped"][0]["reason"] == "stale_base"
    assert len(api.gate_dispatches) == 1
    assert mw._pr_has_label(api.prs[3], "checked")
    assert f"<!-- a4b-stale-main: {moved_same} -->" in api.comments[3][0]["body"]
    assert "status: stale_base" in api.comments[3][0]["body"]

    # Same main SHA does not re-dispatch a second time
    res2 = mw.run_merge_worker(api, queue=q, verify_repo=False)
    assert res2["skipped"][0]["reason"] == "stale_base"
    assert len(api.gate_dispatches) == 1

    # Moving main again re-dispatches once for moved_again
    api.main_sha = moved_again
    api.comparisons[(BASE_0, moved_again)] = {"status": "ahead", "files": [{"filename": "papers/PMC1/PMC1000003/paper.yaml"}]}
    res3 = mw.run_merge_worker(api, queue=q, verify_repo=False)
    assert res3["skipped"][0]["reason"] == "stale_base"
    assert len(api.gate_dispatches) == 2
    assert f"<!-- a4b-stale-main: {moved_again} -->" in api.comments[3][0]["body"]

    # Terminal duplicate on fresh main: removes checked, adds needs-owner, no gate dispatch, blocks retries
    seed, origin, checkout = _setup_real_git_pr_repo(tmp_path)
    folder_a = "papers/PMC5000/PMC5000501"
    blobs_a = _sample_yaml_blobs(pmcid="PMC5000501", contributor="alice-bio", pmid="50000501", doi="10.1234/p501")
    (seed / folder_a).mkdir(parents=True)
    for k, v in blobs_a.items():
        (seed / folder_a / k).write_bytes(v)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "Seed existing paper")
    _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")
    fresh_base = _git(seed, "rev-parse", "HEAD")

    work_dup = tmp_path / "work_dup"
    subprocess.run(["git", "clone", "-q", str(origin), str(work_dup)], check=True)
    _git(work_dup, "config", "user.name", "Dup")
    _git(work_dup, "config", "user.email", "user@example.org")
    _git(work_dup, "checkout", "-qb", "pr-502")
    folder_b = "papers/PMC5000/PMC5000502"
    blobs_b = _sample_yaml_blobs(pmcid="PMC5000502", contributor="bob-bio", pmid="50000501", doi="10.1234/p501")
    (work_dup / folder_b).mkdir(parents=True)
    for k, v in blobs_b.items():
        (work_dup / folder_b / k).write_bytes(v)
    _git(work_dup, "add", "-A")
    _git(work_dup, "commit", "-qm", "Dup pmid")
    h_dup = _git(work_dup, "rev-parse", "HEAD")
    _git(work_dup, "push", "-q", str(origin), "HEAD:refs/pull/502/head")
    files_b = [{"filename": f"{folder_b}/{k}", "status": "added", "sha": _git(work_dup, "rev-parse", f"HEAD:{folder_b}/{k}")} for k in blobs_b]
    pr_dup = _make_pr(502, h_dup, base_sha=fresh_base, body="Paper: PMC5000502\nBlocked: none\n")
    pr_dup["user"] = {"id": 7002, "login": "bob-bio", "type": "User"}
    pr_dup["commits"] = 1
    pr_dup["changed_files"] = len(files_b)

    class _DupAPI(_StatefulMockGitHubAPI):
        def list_pr_files(self, pr_number: int, max_files: int = 3000) -> list[dict[str, Any]]:
            return files_b

    dup_api = _DupAPI(main_sha=fresh_base, prs={502: pr_dup})
    dup_api.add_gate_artifact_run(
        5020, 502, h_dup,
        _make_gate_artifact_payload(502, h_dup, checker_main_sha=fresh_base, pmcid="PMC5000502", body=pr_dup["body"]),
    )
    dup_res = mw.run_merge_worker(dup_api, repo_root=checkout, refresh_main=True, remote_url=str(origin), allow_local_remote=True)
    assert "duplicate on fresh main" in dup_res["skipped"][0]["detail"]
    assert dup_api.gate_dispatches == []
    assert not mw._pr_has_label(dup_api.prs[502], "checked")
    assert mw._pr_has_label(dup_api.prs[502], "needs-owner")
    assert "status: verification_failed" in dup_api.comments[502][0]["body"]


def test_r3_n2_targeted_run_queries_expired_regate_and_no_page_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_urls: list[str] = []

    def fake_urlopen(req: urllib.request.Request, timeout: int = 30) -> Any:
        url = req.full_url
        seen_urls.append(url)
        payload = {"workflow_runs": [{"id": 10}]}
        resp = urllib.response.addinfourl(io.BytesIO(json.dumps(payload).encode("utf-8")), email.message.Message(), url, 200)
        resp.msg = "OK"
        return resp

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = mw.MergeWorkerGitHubAPI("owner/repo", token="tok")
    res = client.list_workflow_runs_query(event="pull_request_target", head_sha=HEAD_1)
    assert len(res) == 1
    assert "event=pull_request_target" in seen_urls[0]
    assert f"head_sha={HEAD_1}" in seen_urls[0]

    class _TargetedAPI(_StatefulMockGitHubAPI):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.queries: list[tuple[str | None, str | None, str | None]] = []

        def list_workflow_runs_query(
            self,
            workflow_file: str = mw.GATE_WORKFLOW_FILE,
            *,
            event: str | None = None,
            head_sha: str | None = None,
            status: str | None = None,
            created_since: str | None = None,
            max_pages: int = mw.MAX_RUN_PAGES,
        ) -> list[dict[str, Any]]:
            self.queries.append((event, head_sha, created_since))
            return [
                r
                for r in self.workflow_runs
                if (event is None or r.get("event") == event) and (head_sha is None or r.get("head_sha") == head_sha)
            ]

    prs = {1: _make_pr(1, HEAD_1, labels=["checked"]), 2: _make_pr(2, HEAD_2, labels=["checked"])}
    api = _TargetedAPI(main_sha=BASE_0, prs=prs)
    api.last_runs_truncated = True
    api.add_gate_artifact_run(100, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, checker_main_sha=BASE_0, body=prs[1]["body"]))
    # PR #2 artifact is expired -> triggers capped re-gate without aborting PR #1
    api.add_gate_artifact_run(200, 2, HEAD_2, _make_gate_artifact_payload(2, HEAD_2, checker_main_sha=BASE_0, body=prs[2]["body"]))
    api.run_artifacts[200][0]["expired"] = True

    summary = mw.run_merge_worker(api, verify_repo=False)
    assert summary["errored_count"] == 0
    assert [m["pr_number"] for m in summary["merged"]] == [1]
    assert summary["skipped"][0]["reason"] == "no_passed_verdict"
    assert [d[0] for d in api.gate_dispatches] == [2]
    assert mw._pr_has_label(api.prs[2], "checked")
    assert f"<!-- a4b-stale-main: {BASE_0} -->" in api.comments[2][0]["body"]


def test_r3_followups_fa_to_fh_and_mutant_killers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # F-A (discovery error isolation) + F-B (newer failure blocks older pass; skipped does not) + F-D (highest artifact id & attempt)
    # Also kills a05, a07, a08, a09, b07, b08
    prs = {
        1: _make_pr(1, HEAD_1),
        2: _make_pr(2, HEAD_2),
        3: _make_pr(3, HEAD_3),
        4: _make_pr(4, HEAD_4),
    }

    class _EdgeAPI(_StatefulMockGitHubAPI):
        def list_issue_comments(self, pr_number: int, comments_total: int | None = None) -> list[dict[str, Any]]:
            if pr_number == 2:
                raise mw.GitHubHTTPError(502, "Bad Gateway")
            return super().list_issue_comments(pr_number, comments_total)

    api = _EdgeAPI(
        main_sha=BASE_0,
        prs=prs,
        comments={
            4: [{
                "id": 99,
                "user": dict(BOT_USER),
                "created_at": "2026-12-11T10:30:00Z",
                "updated_at": "2026-12-11T10:30:00Z",
                "body": gate.render_sticky_comment(
                    "fail", "PMC1000004", HEAD_4,
                    {"mode": "new", "worker_status": "verification_failed", "body_hash": gate.compute_body_hash(prs[4]["body"])},
                ),
            }],
        },
    )
    # PR 1: older fail (09:00), newer merge (10:00), plus skipped issue_comment (11:00) AND unnamed workflow_dispatch belonging to PR 99 (a05)
    api.add_gate_artifact_run(10, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, verdict="fail", checker_main_sha=BASE_0, body=prs[1]["body"]), updated_at="2026-12-11T09:00:00Z")
    api.add_gate_artifact_run(11, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, verdict="merge", checker_main_sha=BASE_0, body=prs[1]["body"]), updated_at="2026-12-11T10:00:00Z")
    # Duplicate artifact on run 11: higher id=11002 wins over 11001 (F-D)
    api.run_artifacts[11].insert(0, {"id": 11001, "name": mw.GATE_ARTIFACT_NAME, "expired": False})
    api.artifact_zips[11001] = b"not-a-zip"
    api.run_artifacts[11].append({"id": 11002, "name": mw.GATE_ARTIFACT_NAME, "expired": False})
    api.artifact_zips[11002] = api.artifact_zips[111]
    api.add_gate_artifact_run(12, 1, HEAD_1, {}, event="issue_comment", head_branch="main", conclusion="skipped", updated_at="2026-12-11T11:00:00Z")
    api.add_gate_artifact_run(13, 99, _sha("f"), _make_gate_artifact_payload(99, _sha("f"), checker_main_sha=BASE_0), event="workflow_dispatch", head_branch="main", updated_at="2026-12-11T12:00:00Z")
    api.workflow_runs[-1]["name"] = "Paper gate"
    api.workflow_runs[-1]["display_title"] = "Paper gate"
    # Newer issue_comment run for PR #1 on an older head SHA (kills a05_discovery_sha_unbound)
    api.add_gate_artifact_run(
        14, 1, _sha("e"),
        _make_gate_artifact_payload(1, _sha("e"), checker_main_sha=BASE_0, event="issue_comment", approval_comment_id=501),
        event="issue_comment", head_branch="main", title="Paper gate #1", updated_at="2026-12-11T12:30:00Z",
    )

    # PR 3: older merge (09:00), newer failure with verdict='fail' (10:00) -> F-B blocks merge
    api.add_gate_artifact_run(30, 3, HEAD_3, _make_gate_artifact_payload(3, HEAD_3, verdict="merge", checker_main_sha=BASE_0, body=prs[3]["body"]), updated_at="2026-12-11T09:00:00Z")
    api.add_gate_artifact_run(31, 3, HEAD_3, _make_gate_artifact_payload(3, HEAD_3, verdict="fail", checker_main_sha=BASE_0, body=prs[3]["body"]), conclusion="failure", updated_at="2026-12-11T10:00:00Z")

    # PR 4: passed run at 09:00 blocked by terminal sticky at 10:30 -> kills b07
    api.add_gate_artifact_run(40, 4, HEAD_4, _make_gate_artifact_payload(4, HEAD_4, verdict="merge", checker_main_sha=BASE_0, body=prs[4]["body"]), updated_at="2026-12-11T09:00:00Z")

    res = mw.run_merge_worker(api, verify_repo=False)
    assert [m["pr_number"] for m in res["merged"]] == [1]
    assert [e["pr_number"] for e in res["errored"]] == [2]
    skips = {s["pr_number"]: s["reason"] for s in res["skipped"]}
    assert skips[3] == "non_merge_verdict"
    assert skips[4] == "already_reported_outcome"

    # Kill b08 in reverse direction: older merge (09:00) + newer fail (10:00) with conclusion=success
    api_rev = _StatefulMockGitHubAPI(main_sha=BASE_0, prs={1: _make_pr(1, HEAD_1)})
    api_rev.add_gate_artifact_run(100, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, verdict="merge", checker_main_sha=BASE_0, body=prs[1]["body"]), updated_at="2026-12-11T09:00:00Z")
    api_rev.add_gate_artifact_run(101, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, verdict="fail", checker_main_sha=BASE_0, body=prs[1]["body"]), updated_at="2026-12-11T10:00:00Z")
    res_rev = mw.run_merge_worker(api_rev, verify_repo=False)
    assert res_rev["merged_count"] == 0
    assert res_rev["skipped"][0]["reason"] == "non_merge_verdict"

    # Kill a07, a08, a09
    bad_cases = [
        (_make_gate_artifact_payload(1, HEAD_1, checker_main_sha=BASE_0, event="issue_comment", approval_comment_id=5), "pull_request_target"),
        ({k: v for k, v in _make_gate_artifact_payload(1, HEAD_1, checker_main_sha=BASE_0).items() if k != "checker_main_sha"}, "pull_request_target"),
        (_make_gate_artifact_payload(1, HEAD_1, checker_main_sha=BASE_0, event="issue_comment", approval_comment_id=None), "issue_comment"),
    ]
    for payload, ev in bad_cases:
        api_bad = _StatefulMockGitHubAPI(main_sha=BASE_0, prs={1: _make_pr(1, HEAD_1)})
        api_bad.add_gate_artifact_run(90, 1, HEAD_1, payload, event=ev, head_branch="main")
        bad_res = mw.run_merge_worker(api_bad, verify_repo=False)
        assert bad_res["merged_count"] == 0
        assert bad_res["errored"][0]["reason"] == "malformed_verdict_metadata"

    # F-F: non-GateError exception in main() still writes errored summary + GITHUB_STEP_SUMMARY
    monkeypatch.setattr(mw, "run_merge_worker", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    step_sum = tmp_path / "step_summary.md"
    sum_out = tmp_path / "summary.json"
    gh_out = tmp_path / "gh_out.txt"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_sum))
    assert mw.main(["--repo", "owner/repo", "--summary-out", str(sum_out), "--github-output", str(gh_out)]) == 1
    written_sum = json.loads(sum_out.read_text(encoding="utf-8"))
    assert written_sum["errored_count"] == 1
    assert "RuntimeError: boom" in step_sum.read_text(encoding="utf-8")
    assert "status=error" in gh_out.read_text(encoding="utf-8")


def test_r3_fh_workflow_dispatch_preserves_approval_comment_id(tmp_path: Path) -> None:
    from test_kan187_paper_gate import FakeGitHubAPI

    seed, _, _ = _setup_real_git_pr_repo(tmp_path)
    pmcid = "PMC6000601"
    folder = f"papers/{pmcid[:7]}/{pmcid}"
    seed_blobs = _sample_yaml_blobs(pmcid=pmcid, contributor="alice-bio", pmid="60000601", doi="10.1234/p601")
    (seed / folder).mkdir(parents=True)
    for k, v in seed_blobs.items():
        (seed / folder / k).write_bytes(v)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", f"Seed {pmcid}")
    _git(seed, "push", "-q", str(seed), "HEAD:refs/heads/main")
    base_sha = _git(seed, "rev-parse", "HEAD")

    work = tmp_path / "pr_601"
    subprocess.run(["git", "clone", "-q", str(seed), str(work)], check=True)
    _git(work, "config", "user.name", "Bob")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", "pr-601")
    (work / folder / "paper.yaml").write_text(seed_blobs["paper.yaml"].decode("utf-8") + "\n# approved re-gate\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "Suggestion")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(seed), "HEAD:refs/pull/601/head")
    files = [{"filename": f"{folder}/paper.yaml", "status": "modified"}]
    pr = {
        "number": 601, "state": "open", "draft": False, "merged": False,
        "base": {"ref": "main", "sha": base_sha}, "head": {"sha": head_sha},
        "user": {"login": "bob-suggester", "id": 8002},
        "commits": 1, "changed_files": 1,
        "body": f"Paper: {pmcid}\nBlocked: none\n",
    }
    api = FakeGitHubAPI(
        pr=pr,
        files=files,
        comments={
            777: {
                "id": 777,
                "user": {"login": "alice-bio", "id": 6001, "type": "User"},
                "author_association": "CONTRIBUTOR",
                "body": f"a4b-approve {head_sha}",
                "created_at": "2026-12-11T09:00:00Z",
                "updated_at": "2026-12-11T09:00:00Z",
            }
        },
        commit_pulls={
            base_sha: [{
                "state": "closed",
                "merged_at": "2026-12-11T00:00:00Z",
                "merge_commit_sha": base_sha,
                "base": {"ref": "main"},
                "user": {"login": "alice-bio", "id": 6001},
            }]
        },
    )

    verdict_file = tmp_path / "_gate_verdict" / "verdict.json"
    out = gate.run_check(
        api,
        seed,
        601,
        "workflow_dispatch",
        comment_id=777,
        remote_url=str(seed),
        allow_local_remote=True,
        owner_login="Harlan144",
        stage_runner=lambda r, c, b: ({"docs": {"paper": {"schema_version": "0.4", "paper_id": pmcid, "pmcid": pmcid, "access_status": "open_access_reuse", "provenance": {"contributor": "alice-bio"}, "kind": "review"}}}, []),
        verdict_out=verdict_file,
    )
    assert out is not None and out["verdict"] == "merge"
    art = json.loads(verdict_file.read_text(encoding="utf-8"))
    assert art["event"] == "workflow_dispatch"
    assert art["approval_comment_id"] == 777

    cls, title, _, _, _ = mw._verify_for_merge(
        api, seed, 601, head_sha, "workflow_dispatch",
        comment_id=777, remote_url=str(seed), allow_local_remote=True, owner_login="Harlan144",
    )
    assert cls.kind == "edit"
    assert "(approved suggestion, #601)" in title


def test_r4_list_workflow_runs_truncation_and_behind_branch_does_not_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import sweep_paper_gate as sweep

    # B-R3-1: list_workflow_runs returns all pages and sets last_runs_truncated=True when hitting max_pages
    def fake_urlopen(req: urllib.request.Request, timeout: int = 30) -> Any:
        url = req.full_url
        page = 2 if "page=2" in url else 1
        payload = {"workflow_runs": [{"id": page * 1000 + i} for i in range(100)]}
        resp = urllib.response.addinfourl(io.BytesIO(json.dumps(payload).encode("utf-8")), email.message.Message(), url, 200)
        resp.msg = "OK"
        return resp

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = mw.MergeWorkerGitHubAPI("owner/repo", token="tok")
    runs = client.list_workflow_runs(max_pages=2)
    assert isinstance(runs, list) and len(runs) == 200
    assert client.last_runs_truncated is True

    # B-R3-2: mergeable_state == "behind" removes checked, writes behind_main guidance without dispatching,
    # and holds in both sweep_paper_gate and subsequent merge_worker runs
    prs = {1: _make_pr(1, HEAD_1, mergeable_state="behind", labels=["checked"])}
    api = _StatefulMockGitHubAPI(main_sha=BASE_0, prs=prs, comments={1: [_sticky_comment("PMC1000001", HEAD_1)]})
    api.add_gate_artifact_run(100, 1, HEAD_1, _make_gate_artifact_payload(1, HEAD_1, checker_main_sha=BASE_0, body=prs[1]["body"]))

    s1 = mw.run_merge_worker(api, require_checked_label=True, verify_repo=False)
    assert s1["merged_count"] == 0
    assert s1["skipped"][0]["reason"] == "stale_base"
    assert api.gate_dispatches == []
    assert not mw._pr_has_label(api.prs[1], "checked")
    sticky_body = api.comments[1][0]["body"]
    assert "status: behind_main" in sticky_body
    assert "gh pr update-branch 1" in sticky_body
    assert sweep.evaluate_pr(api.prs[1], api.comments[1]) == (False, "waiting on contributor (branch behind main)")

    # Second run (even without require_checked_label) stays blocked via TERMINAL_STICKY_STATUSES without re-dispatching
    s2 = mw.run_merge_worker(api, require_checked_label=False, verify_repo=False)
    assert s2["merged_count"] == 0
    assert s2["skipped"][0]["reason"] == "already_reported_outcome"
    assert api.gate_dispatches == []
