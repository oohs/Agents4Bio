"""KAN-239: fixes for the merge-gate attack review (per-paper merge concurrency, comment-path filter, data to owner review)."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from test_kan199_data_gate import (  # noqa: E402
    FakeGitHubAPI as DataFakeAPI,
    _fake_stage_with_data,
    _make_bare_pr_remote,
    _sample_core_blobs,
    _sample_data_bytes,
    _sample_repro_bytes,
)
from test_kan218_gate_sweep import NOW, SHA_1, _run  # noqa: E402
from test_kan187_paper_gate import (  # noqa: E402
    FOLDER,
    PMCID,
    FakeGitHubAPI,
    _git,
    _init_repo_with_main,
    _sample_yaml_blobs,
)

PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"


pytestmark = pytest.mark.usefixtures("no_network")

def _workflow() -> dict[str, Any]:
    return yaml.safe_load(PAPER_GATE_YML.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- F1: per-paper merge concurrency


def test_merge_concurrency_is_keyed_by_validated_paper_id() -> None:
    wf = _workflow()
    assert "merge" not in wf["jobs"]
    mw_wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "merge_worker.yml").read_text(encoding="utf-8"))
    conc = mw_wf["concurrency"]
    assert conc["group"] == "paper-merge-worker"
    assert conc["cancel-in-progress"] is False
    assert "pmcid" in wf["jobs"]["gate"]["outputs"]
    assert gate.validate_output_token("pmcid", "PMC123") == "PMC123"
    for bad in ("PMC12 x", "../x", "PMC1\nx", "pmc1"):
        with pytest.raises(gate.GateError):
            gate.validate_output_token("pmcid", bad)


def _origin_with_pr(tmp_path: Path, doi: str = "10.1234/example.2026") -> tuple[Path, Path, Path, str, FakeGitHubAPI]:
    """Return (origin_bare, seed, checkout, head_sha, api) for a new-paper PR #42 against a bare origin."""
    seed = _init_repo_with_main(tmp_path / "seed")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(origin), str(checkout)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", "pr-42")
    blobs = _sample_yaml_blobs(contributor="alice-bio", doi=doi)
    (work / FOLDER).mkdir(parents=True)
    for k, v in blobs.items():
        (work / FOLDER / k).write_bytes(v)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "PR 42")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(origin), "HEAD:refs/pull/42/head")
    files = [
        {"filename": f"{FOLDER}/{k}", "status": "added", "sha": _git(work, "rev-parse", f"HEAD:{FOLDER}/{k}")}
        for k in blobs
    ]
    pr = {
        "number": 42, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    return origin, seed, checkout, head_sha, FakeGitHubAPI(pr=pr, files=files)


def _advance_origin(seed: Path, origin: Path, name: str) -> None:
    (seed / f"{name}.txt").write_text(name, encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", name)
    _git(seed, "push", "-q", str(origin), "HEAD:refs/heads/main")


def _run_merge(api: FakeGitHubAPI, checkout: Path, origin: Path, head_sha: str) -> dict[str, str]:
    return gate.run_merge(
        api, checkout, 42, head_sha, "pull_request_target",
        remote_url=str(origin), allow_local_remote=True, refresh_main=True,
    )


def test_merge_reverifies_when_main_moves_then_merges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, seed, checkout, head_sha, api = _origin_with_pr(tmp_path)
    real_refresh = gate.refresh_main_checkout
    calls: list[int] = []

    def moving_refresh(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 2:
            _advance_origin(seed, origin, "moved")
        real_refresh(*args, **kwargs)

    monkeypatch.setattr(gate, "refresh_main_checkout", moving_refresh)
    assert _run_merge(api, checkout, origin, head_sha) == {"merged": "true", "pages_dispatched": "true"}
    assert len(api.merged_calls) == 1
    assert len(calls) == 5  # verify, confirm (moved), verify, confirm, post-merge scan


def test_merge_fails_closed_when_main_keeps_moving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, seed, checkout, head_sha, api = _origin_with_pr(tmp_path)
    real_refresh = gate.refresh_main_checkout
    calls: list[int] = []

    def moving_refresh(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) % 2 == 0:
            _advance_origin(seed, origin, f"moved{len(calls)}")
        real_refresh(*args, **kwargs)

    monkeypatch.setattr(gate, "refresh_main_checkout", moving_refresh)
    with pytest.raises(gate.GateError, match="main kept moving"):
        _run_merge(api, checkout, origin, head_sha)
    assert api.merged_calls == []
    assert len(calls) == 2 * gate.MERGE_VERIFY_ATTEMPTS


def test_post_merge_scan_fails_loudly_on_cross_paper_duplicate(tmp_path: Path) -> None:
    origin, seed, checkout, head_sha, api = _origin_with_pr(tmp_path)

    class RacingAPI(FakeGitHubAPI):
        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            other = _sample_yaml_blobs(pmcid="PMC1111111", contributor="bob-bio", pmid="87654321")
            (seed / "papers" / "PMC1111" / "PMC1111111").mkdir(parents=True)
            for k, v in other.items():
                (seed / "papers" / "PMC1111" / "PMC1111111" / k).write_bytes(v)
            _advance_origin(seed, origin, "other-paper")
            return super().merge_pr(pr_number, sha, title, message)

    racing = RacingAPI(pr=api.pr, files=api.files)
    with pytest.raises(gate.GateError, match=r"WAS MERGED.*duplicate doi"):
        _run_merge(racing, checkout, origin, head_sha)
    assert len(racing.merged_calls) == 1
    assert racing.dispatched_refs == []


def test_post_merge_scan_is_quiet_without_duplicate(tmp_path: Path) -> None:
    origin, _seed, checkout, head_sha, api = _origin_with_pr(tmp_path)
    assert _run_merge(api, checkout, origin, head_sha) == {"merged": "true", "pages_dispatched": "true"}
    assert api.dispatched_refs == ["main"]


# ---------------------------------------------------------------- F2 / F4: comment path and sweep


APPROVER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"}


def _association_filter(expr: str) -> bool:
    return "fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\",\"CONTRIBUTOR\"]')" in expr and (
        "github.event.comment.author_association" in expr
    )


def test_comment_path_requires_trusted_author_association() -> None:
    jobs = _workflow()["jobs"]
    assert _association_filter(jobs["preflight"]["if"])
    assert _association_filter(jobs["gate"]["if"])
    for expr in (jobs["preflight"]["if"], jobs["gate"]["if"]):
        assert APPROVER_ASSOCIATIONS == set(
            re.findall(r'"([A-Z]+)"', expr.split("fromJSON(", 1)[1].split(")", 1)[0])
        )


def test_every_gate_approver_has_a_trusted_association() -> None:
    owner_comment = {"user": {"id": 1, "login": "the-owner"}, "author_association": "OWNER"}
    contributor_comment = {"user": {"id": 1001, "login": "alice-bio"}, "author_association": "CONTRIBUTOR"}
    stranger_comment = {"user": {"id": 5, "login": "mallory"}, "author_association": "NONE"}
    assert gate._is_approver(owner_comment, "the-owner", 1001)
    assert gate._is_approver(contributor_comment, "the-owner", 1001)
    assert not gate._is_approver(stranger_comment, "the-owner", 1001)


def test_sweep_guard_ignores_comment_triggered_runs() -> None:
    comment_run = _run(42, SHA_1, event="issue_comment", status="in_progress", conclusion=None)
    assert sweep._pr_run_guard(42, SHA_1, "a" * 12, [comment_run], [], now=NOW) is None
    dispatch_run = _run(42, SHA_1, status="in_progress", conclusion=None)
    assert sweep._pr_run_guard(42, SHA_1, "a" * 12, [dispatch_run], [], now=NOW) == "gate run already active"
    pr_run = _run(42, SHA_1, event="pull_request_target", status="queued", conclusion=None)
    assert sweep._pr_run_guard(42, SHA_1, "a" * 12, [pr_run], [], now=NOW) == "gate run already active"


def test_sweep_fetches_one_comment_page(monkeypatch: pytest.MonkeyPatch) -> None:
    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="t")
    paths: list[str] = []

    def fake_request(method: str, path: str, body: Any = None) -> tuple[int, Any, dict[str, str]]:
        paths.append(path)
        return 200, [{"id": i} for i in range(100)], {}

    monkeypatch.setattr(api, "_request_with_headers", fake_request)
    assert len(api.list_issue_comments(7)) == 100
    assert paths == ["/repos/Harlan144/Agents4Bio/issues/7/comments?per_page=100&page=1"]
    monkeypatch.setattr(api, "_request_with_headers", lambda *a, **k: (200, {"message": "x"}, {}))
    with pytest.raises(sweep.SweepError):
        api.list_issue_comments(7)


# ---------------------------------------------------------------- F3: data and reproductions go to owner review


def _data_scenario(tmp_path: Path, kind: str) -> tuple[Path, str, str, DataFakeAPI]:
    repo = _init_repo_with_main(tmp_path / "repo")
    core = _sample_core_blobs(contributor="alice-bio")
    commit_pulls: dict[str, list[dict[str, Any]]] = {}
    if kind == "data_only":
        (repo / FOLDER).mkdir(parents=True)
        for k, v in core.items():
            (repo / FOLDER / k).write_bytes(v)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Add paper")
        add_sha = _git(repo, "rev-parse", "HEAD")
        commit_pulls = {add_sha: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha, "user": {"login": "alice-bio", "id": 1001}}]}
        data_bytes, _ = _sample_data_bytes(tmp_path, contributor="alice-bio", contributor_id=1001)
        pr_files = {f"{FOLDER}/data.yaml": data_bytes}
        author = {"login": "alice-bio", "id": 1001}
    elif kind == "paper_and_data":
        data_bytes, _ = _sample_data_bytes(tmp_path, contributor="alice-bio", contributor_id=1001)
        pr_files = {f"{FOLDER}/{k}": v for k, v in {**core, "data.yaml": data_bytes}.items()}
        author = {"login": "alice-bio", "id": 1001}
    else:
        (repo / FOLDER).mkdir(parents=True)
        for k, v in core.items():
            (repo / FOLDER / k).write_bytes(v)
        data_bytes, tsv_path = _sample_data_bytes(tmp_path, contributor="bob-data", contributor_id=2002)
        (repo / FOLDER / "data.yaml").write_bytes(data_bytes)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Add paper and data")
        commit = _git(repo, "rev-parse", "HEAD")
        commit_pulls = {commit: [{"number": 2, "merged_at": "2026-12-04T01:00:00Z", "merge_commit_sha": commit, "user": {"login": "bob-data", "id": 2002}}]}
        repro = _sample_repro_bytes(data_bytes, tsv_path, tmp_path, contributor="carol-repro", contributor_id=3003)
        pr_files = {f"{FOLDER}/reproductions/carol-repro.yaml": repro}
        author = {"login": "carol-repro", "id": 3003}
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 50, pr_files)
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 50, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": author, "changed_files": len(files), "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    return repo, remote, head_sha, DataFakeAPI(pr=pr, files=files, commit_pulls=commit_pulls)


def test_data_auto_merge_switch_is_on() -> None:
    assert gate.DATA_AUTO_MERGE is True
    assert gate.REPRODUCTION_AUTO_MERGE is True


@pytest.mark.parametrize("kind", ["data_only", "paper_and_data", "reproduction"])
def test_data_prs_end_in_flag_and_merge_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", False)
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", False)
    repo, remote, head_sha, api = _data_scenario(tmp_path, kind)
    out = gate.run_check(
        api, repo, 50, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out is not None and out["verdict"] == "flag"
    expected = "reproduction receipts need owner review" if kind == "reproduction" else "data files need owner review"
    assert gate.decode_summary(out["summary_b64"])["reasons"] == [expected]
    with pytest.raises(gate.GateError, match="classification is 'flag'"):
        gate.run_merge(api, repo, 50, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []


@pytest.mark.parametrize("kind", ["data_only", "paper_and_data", "reproduction"])
def test_data_prs_merge_only_when_constant_is_true(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", True)
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", True)
    repo, remote, head_sha, api = _data_scenario(tmp_path, kind)
    out = gate.run_check(
        api, repo, 50, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out is not None and out["verdict"] == "merge"


def test_paper_only_prs_are_unaffected_by_data_flag() -> None:
    files = [
        {"filename": f"{FOLDER}/{name}", "status": "added", "sha": "0" * 40}
        for name in gate.ENTRY_FILES
    ]
    cls = gate.classify_pr_files(files, 3, REPO_ROOT / "nonexistent")
    assert cls.kind == "new"
