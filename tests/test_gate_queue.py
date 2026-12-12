"""Gate queue: skipped runs are not counted, pushbound is keyed per pull request, a refused or finished run kicks the sweep."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"
SWEEP_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate_sweep.yml"
BOT = {"id": gate.GITHUB_ACTIONS_BOT_ID, "type": "Bot", "login": gate.GITHUB_ACTIONS_BOT_LOGIN}


def _wf() -> dict[str, Any]:
    return yaml.safe_load(PAPER_GATE_YML.read_text(encoding="utf-8"))


def _iso_ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class _RunsAPI:
    repo = "owner/repo"

    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self.runs = runs

    def list_recent_workflow_runs(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.runs)

    def list_recent_closed_prs(self) -> list[dict[str, Any]]:
        return []


def _runs(n: int, conclusion: str | None, start: int = 0) -> list[dict[str, Any]]:
    return [{"id": start + i, "created_at": _iso_ago(5), "conclusion": conclusion, "pull_requests": []} for i in range(n)]


# ---------------------------------------------------------------- skipped runs


def test_skipped_runs_are_not_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    cap = gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR
    assert gate._push_rate_exceeded(_RunsAPI(_runs(26, "skipped") + _runs(cap - 1, "success", 100)), "a") is False
    assert gate._push_rate_exceeded(_RunsAPI(_runs(gate.PUSH_RUNS_PER_PAGE - 1, "skipped")), "a") is False
    # A full page may be hiding older real runs behind newer skipped ones, so every run counts.
    assert gate._push_rate_exceeded(_RunsAPI(_runs(gate.PUSH_RUNS_PER_PAGE, "skipped")), "a") is True


@pytest.mark.parametrize("conclusion", [None, "cancelled", "failure", "success", "timed_out"])
def test_other_conclusions_still_count(monkeypatch: pytest.MonkeyPatch, conclusion: str | None) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    cap = gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR
    runs = _runs(26, "skipped") + _runs(cap, conclusion, 100)
    assert gate._push_rate_exceeded(_RunsAPI(runs), "a") is True
    assert gate._push_rate_exceeded(_RunsAPI(runs[:-1]), "a") is False


def test_warning_names_the_queue(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    api = _RunsAPI(_runs(gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR, "failure"))
    assert gate.run_pushbound(api, "alice-bio") is False
    err = capsys.readouterr().err
    assert "queued" in err and "no action is needed" in err
    assert "re-checks open pull requests" not in err


# ---------------------------------------------------------------- workflow shape


def test_pushbound_group_is_per_author_and_gate_group_is_per_pr() -> None:
    jobs = _wf()["jobs"]
    assert jobs["pushbound"]["concurrency"] == {
        "group": "paper-gate-push-${{ github.event.pull_request.user.id }}",
        "cancel-in-progress": False,
    }
    assert jobs["gate"]["concurrency"]["group"].startswith("paper-gate-${{ github.event.pull_request.number")


def test_pushbound_step_passes_only_numeric_ids_and_logins_through_env() -> None:
    step = next(s for s in _wf()["jobs"]["pushbound"]["steps"] if s.get("id") == "pushbound")
    assert step["env"]["AUTHOR_ID"] == "${{ github.event.pull_request.user.id }}"
    assert '--author-id "$AUTHOR_ID"' in step["run"] and "${{" not in step["run"]


def test_queue_job_permissions_and_shape() -> None:
    q = _wf()["jobs"]["queue"]
    assert "kick" not in _wf()["jobs"] and "queued" not in _wf()["jobs"]
    assert q["needs"] == ["pushbound", "gate", "report"]
    assert q["permissions"] == {"contents": "read", "pull-requests": "write", "actions": "write"}
    assert q["concurrency"] == {
        "group": "paper-gate-queue-${{ github.event.pull_request.number || github.event.issue.number || inputs.pr_number }}",
        "cancel-in-progress": False,
    }
    assert [s.get("uses", "").split("@")[0] for s in q["steps"] if "uses" in s] == ["actions/checkout", "actions/upload-artifact"]
    checkout = next(s for s in q["steps"] if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}
    step = next(s for s in q["steps"] if "ci_paper_gate.py queue" in (s.get("run") or ""))
    assert step["run"] == 'python3 -I scripts/ci_paper_gate.py queue --repo "$GH_REPO" --pr "$PR_NUMBER" --refused "$REFUSED" --comments "$COMMENTS"'
    assert set(step["env"]) == {"GITHUB_TOKEN", "GH_REPO", "PR_NUMBER", "REFUSED", "COMMENTS"}
    assert step["env"]["COMMENTS"] == "${{ github.event.pull_request.comments || 0 }}"
    assert step["env"]["PR_NUMBER"] == "${{ github.event.pull_request.number || github.event.issue.number || inputs.pr_number }}"
    assert step["env"]["REFUSED"] == "${{ needs.pushbound.outputs.proceed == 'false' }}"
    assert "outputs" not in q and "GITHUB_OUTPUT" not in yaml.safe_dump(q) and "pip" not in yaml.safe_dump(q)
    assert "${{" not in step["run"]


def _eval_if(expr: str, res: dict[str, str], proceed: str, cancelled: bool, skip_queue: str = "", verdict: str = "merge") -> bool:
    """Evaluate the queue job's `if` for given job results (a small subset of the Actions expression language)."""
    py = " ".join(expr.split()).replace("&&", " and ").replace("||", " or ")
    py = py.replace("!cancelled()", "(not cancelled)")
    py = py.replace("needs.pushbound.outputs.proceed", "proceed").replace("needs.pushbound.outputs.skip_queue", "skip_queue")
    py = py.replace("needs.gate.outputs.verdict", "verdict")
    for job in ("pushbound", "gate", "merge", "report"):
        py = py.replace(f"needs.{job}.result", f"res['{job}']")
    return bool(eval(py, {}, {"res": res, "proceed": proceed, "cancelled": cancelled, "skip_queue": skip_queue, "verdict": verdict}))  # noqa: S307


def test_queue_runs_exactly_when_a_gate_finished_or_a_push_was_refused() -> None:
    import itertools

    expr = _wf()["jobs"]["queue"]["if"]
    for pb, gate_r, merge_r, report_r, proceed, wf_cancelled, skip, verdict in itertools.product(
        ["success", "skipped", "cancelled", "failure"],
        ["success", "failure", "skipped", "cancelled"],
        ["success", "failure", "skipped", "cancelled"],
        ["success", "failure", "skipped"],
        ["true", "false", ""],
        [False, True],
        ["true", "false", ""],
        ["merge", "tooling", "fail"],
    ):
        got = _eval_if(expr, dict(pushbound=pb, gate=gate_r, merge=merge_r, report=report_r), proceed, wf_cancelled, skip, verdict)
        refused = pb == "success" and proceed == "false" and skip != "true"
        finished = gate_r == "failure" or (gate_r == "success" and verdict != "tooling")
        want = (not wf_cancelled) and (finished or refused)
        assert got == want, (pb, gate_r, merge_r, report_r, proceed, wf_cancelled, skip, verdict)


def test_queue_waits_for_merge_and_report_so_the_sweep_never_overlaps_them() -> None:
    needs = _wf()["jobs"]["queue"]["needs"]
    assert "gate" in needs and "report" in needs


def test_every_job_still_declares_its_own_permissions() -> None:
    wf = _wf()
    assert wf["permissions"] == {}
    for name, job in wf["jobs"].items():
        assert "permissions" in job, name
    assert wf["jobs"]["report"]["permissions"] == {"contents": "read", "pull-requests": "write"}


def test_sweep_cron_avoids_the_busy_minutes() -> None:
    wf = yaml.safe_load(SWEEP_YML.read_text(encoding="utf-8"))
    triggers = wf.get("on") or wf.get(True)
    assert triggers["schedule"] == [{"cron": "17,47 * * * *"}]
    assert "workflow_dispatch" in triggers
    assert wf["concurrency"] == {"group": "paper-gate-sweep", "cancel-in-progress": False}


# ---------------------------------------------------------------- kick and queued commands


class _Recorder(gate.GitHubAPI):
    def __init__(self, repo: str, comments: list[dict[str, Any]] | None = None) -> None:
        super().__init__(repo, token="t")
        self.calls: list[tuple[str, str, Any]] = []
        self.comments = comments if comments is not None else []

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/comments?per_page=100&page=1"):
            return 200, list(self.comments)
        if method == "POST" and path.endswith("/comments"):
            c = {"id": len(self.comments) + 1, "user": BOT, "body": body["body"]}
            self.comments.append(c)
            return 201, c
        if method == "PATCH":
            cid = int(path.rsplit("/", 1)[1])
            for c in self.comments:
                if c["id"] == cid:
                    c["body"] = body["body"]
            return 200, {}
        return 204, None


def _queue(api: _Recorder, pr: int, refused: bool) -> bool:
    return gate.run_queue_job(api, pr, refused)


SWEEP_DISPATCH = ("POST", "/repos/owner/repo/actions/workflows/paper_gate_sweep.yml/dispatches", {"ref": "main"})


def test_queue_command_after_a_finished_gate_only_dispatches_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Recorder("owner/repo")
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: api)
    assert gate.main(["queue", "--repo", "owner/repo", "--pr", "7", "--refused", "false", "--comments", "0"]) == 0
    assert api.calls == [SWEEP_DISPATCH]


def test_queue_command_for_a_refused_push_posts_once_and_kicks_only_when_it_changed_something() -> None:
    api = _Recorder("owner/repo")
    assert _queue(api, 7, True) is True
    assert [c for c in api.calls if c[0] == "POST" and c[1].endswith("/comments")] != []
    assert api.calls[-1] == SWEEP_DISPATCH
    n_calls = len(api.calls)
    assert _queue(api, 7, True) is False
    assert [c[0] for c in api.calls[n_calls:]] == ["POST", "GET"]  # label first, then the comment listing; no kick
    assert len(api.comments) == 1


def test_two_refusals_on_one_pr_leave_one_comment_even_if_the_first_comment_is_not_listed_yet() -> None:
    api = _Recorder("owner/repo")
    _queue(api, 7, True)
    _queue(api, 7, True)
    _queue(api, 7, True)
    assert sum(gate.QUEUED_MARKER in c["body"] for c in api.comments) == 1


def test_queued_comment_is_created_once_then_not_duplicated() -> None:
    api = _Recorder("owner/repo")
    assert gate.run_queued_comment(api, 7) == "created"
    assert gate.run_queued_comment(api, 7) == "unchanged"
    assert gate.run_queued_comment(api, 7) == "unchanged"
    assert len(api.comments) == 1
    body = api.comments[0]["body"]
    assert gate.STICKY_MARKER not in body and gate.QUEUED_MARKER in body
    assert body.startswith(gate.QUEUED_MARKER) and "queued" in body and "automatically" in body
    assert "No action is needed" in body


def test_queued_comment_is_edited_in_place_when_text_differs() -> None:
    stale = {"id": 9, "user": BOT, "body": gate.QUEUED_MARKER + "\nolder wording"}
    api = _Recorder("owner/repo", [stale])
    assert gate.run_queued_comment(api, 7) == "updated"
    assert len(api.comments) == 1 and api.comments[0]["body"] == gate.QUEUED_BODY
    assert [c[0] for c in api.calls if c[0] == "PATCH"] == ["PATCH"]
    assert not [c for c in api.calls if c[0] == "POST" and c[1].endswith("/comments")]


def test_queued_comment_ignores_a_forged_marker_from_another_user() -> None:
    forged = {"id": 3, "user": {"id": 5, "type": "User", "login": "mallory"}, "body": gate.QUEUED_MARKER}
    api = _Recorder("owner/repo", [forged])
    assert gate.run_queued_comment(api, 7) == "created"
    assert len(api.comments) == 2 and api.comments[0]["body"] == gate.QUEUED_MARKER


def test_report_marks_the_queued_comment_done(monkeypatch: pytest.MonkeyPatch) -> None:
    queued = {"id": 4, "user": BOT, "body": gate.QUEUED_BODY}
    api = _Recorder("owner/repo", [queued])
    head = "a" * 40
    api.get_pr = lambda n: {"state": "open", "head": {"sha": head}}  # type: ignore[method-assign]
    api.list_issue_labels = lambda n: []  # type: ignore[method-assign]
    gate.run_report(api, 7, "flag", head, "", gate.encode_summary({"mode": "entry"}))
    assert api.comments[0]["body"] == gate.QUEUED_DONE_BODY
    assert any(gate.STICKY_MARKER in c["body"] for c in api.comments)


# ---------------------------------------------------------------- simulated burst


class _World:
    """In-memory repository: pull requests, comments, runs, and the gate and sweep reacting to each other."""

    def __init__(self, n_prs: int) -> None:
        self.now = datetime.now(timezone.utc)
        self.prs = {
            100 + i: {
                "number": 100 + i, "state": "open", "draft": False, "base": {"ref": "main"},
                "head": {"sha": f"{i + 1:040x}"}, "body": f"Paper {i}", "user": {"id": 42, "login": "mallory"},
            }
            for i in range(n_prs)
        }
        self.comments: dict[int, list[dict[str, Any]]] = {n: [] for n in self.prs}
        self.dispatch_runs: list[dict[str, Any]] = []
        self.sweeps = 0
        self.gate_runs = 0

    def title(self, n: int) -> str:
        pr = self.prs[n]
        return f"Paper gate #{n} {pr['head']['sha']} {sweep.compute_body_hash(pr['body'])} id-42"

    def gate_finishes(self, n: int) -> None:
        pr = self.prs[n]
        footer = f"_mode: entry · sha: {pr['head']['sha']} · body: {sweep.compute_body_hash(pr['body'])}_"
        self.comments[n] = [{"id": n, "user": BOT, "body": f"{sweep.STICKY_MARKER}\nok\n\n{footer}",
                              "updated_at": gate_iso(self.now)}]
        self.gate_runs += 1


def gate_iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class _SweepAPI:
    def __init__(self, world: _World) -> None:
        self.w = world
        self.dispatched: list[int] = []

    def list_open_prs(self) -> list[dict[str, Any]]:
        return list(self.w.prs.values())

    def list_issue_comments(self, n: int) -> list[dict[str, Any]]:
        return list(self.w.comments[n])

    def list_pr_files(self, n: int) -> list[dict[str, Any]]:
        return [{"filename": f"papers/PMC{n}.yaml"}]

    def list_active_workflow_runs(self) -> list[dict[str, Any]]:
        return []

    def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
        return list(self.w.dispatch_runs)

    def dispatch_paper_gate(self, n: int, sha: str, body_hash: str = "", ref: str = "main", author_key: str = "") -> None:
        self.dispatched.append(n)
        self.w.dispatch_runs.append({
            "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
            "created_at": gate_iso(self.w.now), "display_title": self.w.title(n),
        })


def _drain(world: _World, first_kicks: int, max_sweeps: int = 100) -> None:
    pending = first_kicks
    while pending and world.sweeps < max_sweeps:
        pending = 0
        world.sweeps += 1
        api = _SweepAPI(world)
        out = sweep.run_sweep(api, now=world.now)
        for n in api.dispatched:
            world.gate_finishes(n)
            pending += 1
        assert out["errors"] == []


def test_burst_of_14_prs_from_one_author_ends_with_every_pr_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    world = _World(14)
    cap = gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR

    # The burst: 26 draft-event runs (skipped) plus 14 ready runs; nothing reaches the cap, so no PR is refused.
    burst = _runs(26, "skipped") + _runs(14, None, 100)
    assert gate.run_pushbound(_RunsAPI(burst), "mallory") is True

    # Worse case: the author is over the cap, every ready run is refused, none gets a gate run of its own.
    refused = _runs(cap, "success")
    kicks = 0
    for n in world.prs:
        if not gate.run_pushbound(_RunsAPI(refused), "mallory"):
            kicks += 1
    assert kicks == 14

    # Each refusal kicks the sweep. Extra kicks collapse in the sweep's concurrency group, so one kick is enough to
    # start a chain in which every finished gate run kicks again.
    _drain(world, first_kicks=1)
    assert all(world.comments[n] for n in world.prs)
    assert world.gate_runs == 14
    assert world.sweeps == 14 // gate.MAX_CONCURRENT_GATES_PER_AUTHOR + 1  # K gates per sweep, then one that finds nothing
    last = _SweepAPI(world)
    assert sweep.run_sweep(last, now=world.now)["dispatched"] == []


def test_chain_ends_when_no_pr_needs_a_gate() -> None:
    world = _World(0)
    _drain(world, first_kicks=1)
    assert world.sweeps == 1 and world.gate_runs == 0


def test_chain_is_bounded_when_a_gate_never_leaves_a_sticky() -> None:
    """A PR whose gate run writes no verdict is retried only up to the per-(PR, sha, body) rerun cap."""
    world = _World(1)
    n = next(iter(world.prs))
    sweeps = 0
    while sweeps < 20:
        sweeps += 1
        api = _SweepAPI(world)
        out = sweep.run_sweep(api, now=world.now)
        if not out["dispatched"]:
            break
    assert len(world.dispatch_runs) == sweep.MAX_RERUNS_PER_KEY
    assert sweeps == sweep.MAX_RERUNS_PER_KEY + 1
    assert world.prs[n]["state"] == "open"


def test_sweep_still_skips_drafts_and_other_bases() -> None:
    world = _World(3)
    nums = list(world.prs)
    world.prs[nums[0]]["draft"] = True
    world.prs[nums[1]]["base"] = {"ref": "dev"}
    api = _SweepAPI(world)
    out = sweep.run_sweep(api, now=world.now)
    assert api.dispatched == [nums[2]]
    assert {s["reason"] for s in out["skipped"]} >= {"draft", "base is not main"}


# ---------------------------------------------------------------- merge race (HTTP 405 base branch modified)

import subprocess  # noqa: E402
from types import SimpleNamespace  # noqa: E402

BASE_MODIFIED = '{"message":"Base branch was modified. Review and try the merge again."}'


class _Main:
    """Shared main branch: each merge bumps the version; a merge verified on an older version gets a 405."""

    def __init__(self) -> None:
        self.version = 0
        self.verified: dict[int, int] = {}
        self.verifications: dict[int, int] = {}
        self.merged: list[int] = []
        self.puts: dict[int, int] = {}
        self.on_first_verify: dict[int, Any] = {}


class _RaceAPI:
    repo = "owner/repo"

    def __init__(self, main: _Main, error_text: str = BASE_MODIFIED, status: int = 405, always_fail: bool = False) -> None:
        self.main, self.error_text, self.status, self.always_fail = main, error_text, status, always_fail

    def merge_pr(self, pr: int, sha: str, title: str, message: str) -> dict[str, Any]:
        m = self.main
        m.puts[pr] = m.puts.get(pr, 0) + 1
        if m.verified[pr] != m.version or self.always_fail:
            raise gate.GitHubHTTPError(self.status, f"GitHub API PUT /repos/o/r/pulls/{pr}/merge failed with HTTP {self.status}: {self.error_text}")
        m.version += 1
        m.merged.append(pr)
        return {"merged": True, "sha": f"{pr:040x}"}

    def get_commit(self, sha: str) -> dict[str, Any]:
        return {"sha": sha, "parents": [], "files": [{"filename": "papers/X/paper.yaml"}]}

    def dispatch_pages(self, ref: str = "main") -> None:
        pass

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        pass


@pytest.fixture
def merge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, _Main, list[float]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    main = _Main()
    sleeps: list[float] = []

    def fake_verify(api: Any, repo_root: Path, pr: int, *a: Any, **kw: Any) -> Any:
        main.verifications[pr] = main.verifications.get(pr, 0) + 1
        main.verified[pr] = main.version
        hook = main.on_first_verify.pop(pr, None)
        if hook:
            hook()
        cls = SimpleNamespace(files_by_name={"paper.yaml": {"filename": "papers/X/paper.yaml"}}, kind="edit",
                              folder="papers/X", pmcid="PMC1")
        return cls, "t", "m", "https://example.invalid/r.git", {}

    monkeypatch.setattr(gate, "_verify_for_merge", fake_verify)
    monkeypatch.setattr(gate, "refresh_main_checkout", lambda *a, **k: None)
    clock = [0.0]
    monkeypatch.setattr(gate, "time", SimpleNamespace(sleep=lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)), monotonic=lambda: clock[0]))
    return repo, main, sleeps


def _merge(api: _RaceAPI, repo: Path, pr: int, refresh: bool = True) -> dict[str, str]:
    return gate.run_merge(api, repo, pr, "a" * 40, "workflow_dispatch", refresh_main=refresh)  # type: ignore[arg-type]


def test_two_prs_merging_at_once_both_end_merged(merge_env: Any) -> None:
    repo, main, sleeps = merge_env
    api = _RaceAPI(main)
    # PR 2 is verified, then PR 1 merges before PR 2's merge call.
    main.on_first_verify[2] = lambda: _merge(api, repo, 1)
    assert _merge(api, repo, 2) == {"merged": "true", "pages_dispatched": "true"}
    assert main.merged == [1, 2]
    assert main.puts == {1: 1, 2: 2}
    assert main.verifications[2] == 2, "the retry must re-verify on the fresh main before the second PUT"
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 6


def test_merge_405_that_keeps_losing_stops_after_the_bound(merge_env: Any) -> None:
    repo, main, sleeps = merge_env
    api = _RaceAPI(main)
    orig = api.merge_pr

    def always_stale(pr: int, *a: Any) -> dict[str, Any]:
        main.version += 1  # another PR lands before every attempt
        return orig(pr, *a)

    api.merge_pr = always_stale  # type: ignore[method-assign]
    with pytest.raises(gate.GitHubHTTPError):
        _merge(api, repo, 5)
    assert main.puts[5] == gate.MERGE_BASE_MODIFIED_ATTEMPTS
    assert main.verifications[5] == gate.MERGE_BASE_MODIFIED_ATTEMPTS
    assert len(sleeps) == gate.MERGE_BASE_MODIFIED_ATTEMPTS - 1


def test_other_405_and_other_errors_are_not_retried(merge_env: Any) -> None:
    repo, main, sleeps = merge_env
    for status, text in ((405, '{"message":"Pull Request is not mergeable"}'), (500, BASE_MODIFIED), (409, "Head branch was modified")):
        main.puts.clear()
        with pytest.raises(gate.GitHubHTTPError):
            _merge(_RaceAPI(main, text, status, always_fail=True), repo, 6)
        assert main.puts[6] == 1
    assert sleeps == []


def test_405_without_refresh_main_is_not_retried(merge_env: Any) -> None:
    repo, main, sleeps = merge_env
    api = _RaceAPI(main)
    main.on_first_verify[3] = lambda: setattr(main, "version", 9)
    with pytest.raises(gate.GitHubHTTPError):
        _merge(api, repo, 3, refresh=False)
    assert main.puts[3] == 1 and sleeps == []


def test_retry_never_merges_when_reverification_fails_on_the_new_main(merge_env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, main, sleeps = merge_env
    api = _RaceAPI(main)
    main.on_first_verify[4] = lambda: setattr(main, "version", 9)
    real = gate._verify_for_merge

    def verify_then_fail(a: Any, r: Path, pr: int, *args: Any, **kw: Any) -> Any:
        if main.verifications.get(pr, 0) >= 1:
            raise gate.GateError("merge refused: duplicate id on new main")
        return real(a, r, pr, *args, **kw)

    monkeypatch.setattr(gate, "_verify_for_merge", verify_then_fail)
    with pytest.raises(gate.GateError, match="duplicate id"):
        _merge(api, repo, 4)
    assert main.puts[4] == 1 and main.merged == []


# ---------------------------------------------------------------- transient failures are retried by the queue


def test_check_timeouts_end_as_not_checked_so_the_sweep_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from test_kan187_paper_gate import FOLDER, PMCID, _sample_yaml_blobs
    from test_kan231_disease_list import _repo

    repo = _repo(tmp_path, "TEST_0000001\n", ("TEST_0000001",))
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    (repo / "papers").mkdir(exist_ok=True)
    blobs = _sample_yaml_blobs(PMCID, contributor="alice-bio")
    files = [{"filename": f"{FOLDER}/{rel}", "status": "added"} for rel in blobs]
    cls = gate.classify_pr_files(files, len(files), repo)

    def timeout_run(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 1))

    monkeypatch.setattr(gate.subprocess, "run", timeout_run)
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert out is not None and out["not_checked"] is True
    assert errs == [f"not checked: check-paper timed out after {gate.CHECK_PAPER_TIMEOUT_S}s"]

    summary = {"mode": "new", "not_checked": True, "reasons": errs, "body_hash": sweep.compute_body_hash("")}
    body = gate.render_sticky_comment("fail", PMCID, "a" * 40, summary)
    assert "retries automatically" in body and body.rstrip().endswith("status: not_checked_")
    footer = sweep.parse_sticky_footer(body)
    assert footer is not None and footer["status"] == "not_checked"
    pr = {"state": "open", "draft": False, "base": {"ref": "main"}, "number": 1, "head": {"sha": "a" * 40}, "body": ""}
    comment = {"user": BOT, "body": body, "updated_at": "2026-12-07T00:00:00Z"}
    needs, reason = sweep.evaluate_pr(pr, [comment])
    assert needs is True


def test_merge_that_lost_the_race_is_reported_as_retried_by_the_queue() -> None:
    summary = {"mode": "new", "body_hash": sweep.compute_body_hash(""), "retry_status": "merge_failed", "reasons": ["merge job did not succeed (result=failure)"]}
    body = gate.render_sticky_comment("fail", "PMC1", "a" * 40, summary)
    assert "retries automatically" in body and "no action is needed" in body
    footer = sweep.parse_sticky_footer(body)
    assert footer is not None and footer["status"] == "merge_failed"
    pr = {"state": "open", "draft": False, "base": {"ref": "main"}, "number": 1, "head": {"sha": "a" * 40}, "body": ""}
    needs, reason = sweep.evaluate_pr(pr, [{"user": BOT, "body": body, "updated_at": "2026-12-07T00:00:00Z"}])
    assert needs is True and reason == "previous merge job failed"


def test_content_failure_has_no_retry_marker() -> None:
    body = gate.render_sticky_comment("fail", "PMC1", "a" * 40, {"mode": "new", "body_hash": sweep.compute_body_hash(""), "reasons": ["claim quote not found"]})
    assert "status:" not in body.splitlines()[-1] and "retries automatically" not in body
    footer = sweep.parse_sticky_footer(body)
    pr = {"state": "open", "draft": False, "base": {"ref": "main"}, "number": 1, "head": {"sha": "a" * 40}, "body": ""}
    assert footer is not None and footer["status"] is None
    assert sweep.evaluate_pr(pr, [{"user": BOT, "body": body, "updated_at": "2026-12-07T00:00:00Z"}]) == (False, "up to date")


def test_retries_of_a_timing_out_pr_are_bounded_by_the_rerun_caps() -> None:
    """A PR whose gate always ends not_checked is re-dispatched at most MAX_RERUNS_PER_KEY times per 24 h for one head."""
    world = _World(1)
    n = next(iter(world.prs))
    sha = world.prs[n]["head"]["sha"]
    footer = f"_mode: new · sha: {sha} · body: {sweep.compute_body_hash(world.prs[n]['body'])} · status: not_checked_"
    world.comments[n] = [{"id": 1, "user": BOT, "body": f"{sweep.STICKY_MARKER}\nx\n\n{footer}", "updated_at": gate_iso(world.now)}]
    dispatches = 0
    for _ in range(20):
        api = _SweepAPI(world)
        if not sweep.run_sweep(api, now=world.now)["dispatched"]:
            break
        dispatches += 1
    assert dispatches == sweep.MAX_RERUNS_PER_KEY


# ================================================================ round 2

import itertools  # noqa: E402

import gate_queue_sim as gsim  # noqa: E402

K = gate.MAX_CONCURRENT_GATES_PER_AUTHOR


def test_concurrency_constant_is_named_and_shared_by_push_path_and_sweep() -> None:
    assert K == sweep.MAX_CONCURRENT_GATES_PER_AUTHOR == 2
    assert gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR == 60


# ---------------------------------------------------------------- B2: a full page of runs


class _TruncatingAPI(gate.GitHubAPI):
    """Returns only the newest per_page runs, newest first, as GitHub does."""

    def __init__(self, runs: list[dict[str, Any]]) -> None:
        super().__init__("owner/repo", token=None)
        self.runs = runs

    def list_recent_workflow_runs(self, *, actor: str, event: str, since_iso: str, per_page: int = 100) -> list[dict[str, Any]]:
        return sorted(self.runs, key=lambda r: r["id"], reverse=True)[:per_page]

    def list_recent_closed_prs(self) -> list[dict[str, Any]]:
        return []


@pytest.mark.parametrize("real,draft", [(1, 1), (3, 2), (59, 41), (1, 0)])
def test_draft_padding_cannot_hide_counted_runs(monkeypatch: pytest.MonkeyPatch, real: int, draft: int) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    runs: list[dict[str, Any]] = []
    allowed = 0
    rid = 0
    for _ in range(400):
        for _ in range(real):
            rid += 1
            if gate._push_rate_exceeded(_TruncatingAPI(runs), "mallory"):
                break
            allowed += 1
            runs.append({"id": rid, "created_at": _iso_ago(1), "conclusion": "success", "pull_requests": []})
        else:
            for _ in range(draft):
                rid += 1
                runs.append({"id": rid, "created_at": _iso_ago(1), "conclusion": "skipped", "pull_requests": []})
            continue
        break
    assert gate._push_rate_exceeded(_TruncatingAPI(runs), "mallory") is True
    assert allowed <= gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR


# ---------------------------------------------------------------- B3: queued comment match


def test_queued_marker_quoted_in_a_verdict_never_selects_the_verdict_comment() -> None:
    reasons = [f"claims.yaml line 3 is not valid: {gate.QUEUED_MARKER}"]
    sticky_body = gate.render_sticky_comment("fail", "PMC1", "a" * 40, {"mode": "new", "reasons": reasons})
    assert gate.QUEUED_MARKER in sticky_body and sticky_body.startswith(gate.STICKY_MARKER)
    sticky = {"id": 1, "user": BOT, "body": sticky_body}
    assert gate._find_queued_comment([sticky]) is None
    midway = {"id": 2, "user": BOT, "body": "text\n" + gate.QUEUED_BODY}
    assert gate._find_queued_comment([midway]) is None
    both = {"id": 3, "user": BOT, "body": gate.QUEUED_MARKER + "\n" + gate.STICKY_MARKER}
    assert gate._find_queued_comment([both]) is None
    api = _Recorder("owner/repo", [sticky])
    assert gate.run_queued_comment(api, 7) == "created"
    assert api.comments[0]["body"] == sticky_body


def test_report_never_rewrites_the_sticky_it_just_wrote_as_the_queued_comment() -> None:
    head = "a" * 40
    api = _Recorder("owner/repo")
    api.get_pr = lambda n: {"state": "open", "head": {"sha": head}}  # type: ignore[method-assign]
    api.list_issue_labels = lambda n: []  # type: ignore[method-assign]
    bad = gate.encode_summary({"mode": "new", "reasons": [f"quote: {gate.QUEUED_MARKER}"]})
    gate.run_report(api, 7, "fail", head, "", bad)
    assert len(api.comments) == 1 and gate.QUEUED_MARKER in api.comments[0]["body"]
    gate.run_report(api, 7, "flag", head, "", gate.encode_summary({"mode": "entry"}))
    assert len(api.comments) == 1
    body = api.comments[0]["body"]
    assert body.startswith(gate.STICKY_MARKER) and body != gate.QUEUED_DONE_BODY and gate.QUEUED_MARKER not in body


def test_report_still_closes_a_real_queued_comment() -> None:
    head = "a" * 40
    api = _Recorder("owner/repo", [{"id": 4, "user": BOT, "body": gate.QUEUED_BODY}])
    api.get_pr = lambda n: {"state": "open", "head": {"sha": head}}  # type: ignore[method-assign]
    api.list_issue_labels = lambda n: []  # type: ignore[method-assign]
    gate.run_report(api, 7, "flag", head, "", gate.encode_summary({"mode": "entry"}))
    assert api.comments[0]["body"] == gate.QUEUED_DONE_BODY
    assert any(c["body"].startswith(gate.STICKY_MARKER) for c in api.comments)


# ---------------------------------------------------------------- push path: at most K concurrent gates


class _GatesAPI(gate.GitHubAPI):
    def __init__(self, pushed: list[dict[str, Any]], dispatched: list[dict[str, Any]] | None = None) -> None:
        super().__init__("owner/repo", token=None)
        self.pushed, self.dispatched, self.calls = pushed, dispatched or [], []

    def list_recent_workflow_runs(self, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("pushed")
        return list(self.pushed)

    def list_recent_dispatch_runs(self, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("dispatch")
        return list(self.dispatched)

    def list_recent_closed_prs(self) -> list[dict[str, Any]]:
        self.calls.append("closed")
        return []


def _active(rid: int, minutes_ago: int = 1, status: str = "in_progress") -> dict[str, Any]:
    return {"id": rid, "status": status, "conclusion": None, "created_at": _iso_ago(minutes_ago), "pull_requests": []}


def _dispatch_run(rid: int, author: str, status: str = "in_progress") -> dict[str, Any]:
    return {"id": rid, "status": status, "conclusion": None, "created_at": _iso_ago(2),
            "display_title": f"Paper gate #{rid} {'a' * 40} {'b' * 12} {author}"}


def _pushbound(api: gate.GitHubAPI, run_id: int, author: int = 42) -> bool:
    import os
    os.environ["GITHUB_RUN_ID"] = str(run_id)
    try:
        return gate.run_pushbound(api, "mallory", author_id=author)
    finally:
        os.environ.pop("GITHUB_RUN_ID", None)


def test_simultaneous_pushes_let_exactly_k_gates_start(monkeypatch: pytest.MonkeyPatch) -> None:
    for n in (3, 20, 59):
        stamp = _iso_ago(0)
        runs = [{**_active(2000 + i), "created_at": stamp} for i in range(n)]
        passed = [_pushbound(_GatesAPI(runs), 2000 + i) for i in range(n)]
        assert sum(passed) == min(n, K) and passed[:K] == [True] * min(n, K)


def test_active_sweep_dispatched_gates_of_the_same_author_count_other_authors_do_not() -> None:
    mine = [_dispatch_run(1, "id-42"), _dispatch_run(2, "id-42")]
    assert _pushbound(_GatesAPI([_active(9)], mine), 9) is False
    assert _pushbound(_GatesAPI([_active(9)], mine[:1]), 9) is True
    assert _pushbound(_GatesAPI([_active(9)], [_dispatch_run(1, "id-7"), _dispatch_run(2, "id-7")]), 9) is True
    done = [_dispatch_run(1, "id-42", "completed"), _dispatch_run(2, "id-42", "completed")]
    assert _pushbound(_GatesAPI([_active(9)], done), 9) is True


def test_active_pushed_runs_older_than_this_one_count_newer_ones_do_not() -> None:
    older = [_active(1, 5), _active(2, 4)]
    assert _pushbound(_GatesAPI(older + [_active(9, 1)]), 9) is False
    newer = [_active(1, 0), _active(2, 0)]
    assert _pushbound(_GatesAPI([_active(9, 3)] + newer), 9) is True
    assert _pushbound(_GatesAPI([_active(1, 5, "completed"), _active(2, 4, "queued"), _active(9, 1)]), 9) is True


def test_rate_refusal_costs_one_call_and_a_held_push_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    api = _GatesAPI(_runs(gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR, "failure"))
    assert gate.run_pushbound(api, "mallory", author_id=42) is False
    assert api.calls == ["pushed"]
    api = _GatesAPI([_active(1, 5), _active(2, 4), _active(9, 1)])
    assert _pushbound(api, 9) is False
    assert api.calls == ["pushed", "dispatch"]


def test_closed_pr_listing_is_read_only_when_a_merged_pr_could_excuse_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    cap = gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR

    def run_on_pr(i: int, conclusion: str) -> dict[str, Any]:
        return {"id": i, "created_at": _iso_ago(5), "conclusion": conclusion, "display_title": f"Paper gate #{200 + i}",
                "pull_requests": []}

    # cap runs, all successes on distinct PRs: merged PRs could excuse them, so the closed listing is needed
    api = _GatesAPI([run_on_pr(i, "success") for i in range(cap)])
    api.list_recent_closed_prs = lambda: [{"number": 200 + i, "merged_at": "2026-12-07T00:00:00Z"} for i in range(5)]  # type: ignore[method-assign]
    assert gate.run_pushbound(api, "mallory", author_id=42) is True
    assert api.calls[:1] == ["pushed"]
    # cap runs on one PR: at most one can be excused, so the verdict is the same without the listing
    api = _GatesAPI([{**run_on_pr(i, "success"), "display_title": "Paper gate #200"} for i in range(cap + 1)])
    assert gate.run_pushbound(api, "mallory", author_id=42) is False
    assert api.calls == ["pushed"]


def test_held_push_message_says_it_is_queued(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert _pushbound(_GatesAPI([_active(1, 5), _active(2, 4), _active(9, 1)]), 9) is False
    err = capsys.readouterr().err
    assert "queued" in err and "no action is needed" in err and str(K) in err


def test_pushbound_cli_takes_a_numeric_author_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out.txt"
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: _GatesAPI([]))
    assert gate.main(["pushbound", "--repo", "owner/repo", "--actor", "mallory", "--author-id", "42", "--queued", "false", "--github-output", str(out)]) == 0
    assert out.read_text() == "proceed=true\nskip_queue=false\n"
    with pytest.raises(gate.GateError):
        gate.main(["pushbound", "--repo", "owner/repo", "--actor", "mallory", "--author-id", "4; rm", "--queued", "false", "--github-output", str(out)])


# ---------------------------------------------------------------- sweep: interval, concurrency cap, timed-out runs

T0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)


def _swrun(rid: int, ended_s_ago: float, status: str = "completed", conclusion: str = "success") -> dict[str, Any]:
    t = T0 - timedelta(seconds=ended_s_ago)
    iso = t.strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": rid, "status": status, "conclusion": conclusion, "created_at": iso, "run_started_at": iso, "updated_at": iso}


def test_sweep_waits_until_the_interval_after_the_previous_sweep_ended() -> None:
    f = sweep.seconds_until_next_sweep
    assert f([], 10, T0) == 0
    assert f([_swrun(9, 100)], 10, T0) == sweep.SWEEP_MIN_INTERVAL_S - 100
    assert f([_swrun(9, 400)], 10, T0) == 0
    assert f([_swrun(9, 400), _swrun(8, 10)], 10, T0) == sweep.SWEEP_MIN_INTERVAL_S - 10
    assert f([_swrun(9, 10, conclusion="cancelled")], 10, T0) == 0
    assert f([_swrun(10, 10), _swrun(11, 10)], 10, T0) == 0
    running = _swrun(9, 60, status="in_progress")
    assert f([running], 10, T0) == sweep.SWEEP_MIN_INTERVAL_S - 60


def test_sweep_main_waits_then_runs_and_fails_loudly_if_it_cannot_list_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []

    class API:
        def list_sweep_runs(self) -> list[dict[str, Any]]:
            return [_swrun(9, 100)]

    now = lambda: T0  # noqa: E731
    assert sweep.wait_for_min_interval(API(), 10, sleep=slept.append, now_fn=now) == sweep.SWEEP_MIN_INTERVAL_S - 100
    assert slept == [sweep.SWEEP_MIN_INTERVAL_S - 100]

    calls: list[str] = []

    class Boom(sweep.SweepGitHubAPI):
        def list_open_prs(self, max_pages: int = 10) -> list[dict[str, Any]]:
            return []

        def list_sweep_runs(self, per_page: int = 100) -> list[dict[str, Any]]:
            calls.append("list")
            raise sweep.SweepError("network")

    monkeypatch.setattr(sweep, "SweepGitHubAPI", lambda repo, token=None: Boom(repo))
    monkeypatch.setenv("GITHUB_RUN_ID", "55")
    assert sweep.main(["--repo", "owner/repo"]) == 1 and calls == ["list"]


def test_sweep_workflow_job_limit_covers_the_wait() -> None:
    wf = yaml.safe_load(SWEEP_YML.read_text(encoding="utf-8"))
    assert wf["jobs"]["sweep"]["timeout-minutes"] * 60 >= sweep.SWEEP_MAX_INTERVAL_S + 15 * 60


def _sweep_pr(n: int, author: int = 42) -> dict[str, Any]:
    return {"number": n, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": f"{n:040x}"},
            "body": "b", "user": {"id": author, "login": f"u{author}"}}


class _CapAPI:
    def __init__(self, prs: list[dict[str, Any]], active: list[dict[str, Any]] | None = None) -> None:
        self.prs, self.active, self.dispatched = prs, active or [], []

    def list_open_prs(self) -> list[dict[str, Any]]:
        return self.prs

    def list_issue_comments(self, n: int) -> list[dict[str, Any]]:
        return []

    def list_pr_files(self, n: int) -> list[dict[str, Any]]:
        return [{"filename": f"papers/P{n}/paper.yaml"}]

    def list_active_workflow_runs(self) -> list[dict[str, Any]]:
        return self.active

    def list_dispatch_workflow_runs(self, since: datetime) -> list[dict[str, Any]]:
        return []

    def dispatch_paper_gate(self, n: int, sha: str, body_hash: str = "", ref: str = "main", author_key: str = "") -> None:
        self.dispatched.append(n)


def _active_gate(n: int, event: str) -> dict[str, Any]:
    return {"status": "in_progress", "event": event, "display_title": f"Paper gate #{n}"}


def test_sweep_gives_one_author_up_to_k_gates_in_total() -> None:
    prs = [_sweep_pr(n) for n in (1, 2, 3, 4)]
    api = _CapAPI(prs)
    out = sweep.run_sweep(api, now=T0)
    assert api.dispatched == [1, 2] and len(out["dispatched"]) == K
    api = _CapAPI(prs, [_active_gate(3, "pull_request_target")])
    sweep.run_sweep(api, now=T0, max_dispatches=5)
    assert api.dispatched == [1]
    api = _CapAPI(prs, [_active_gate(3, "pull_request_target"), _active_gate(4, "workflow_dispatch")])
    out = sweep.run_sweep(api, now=T0, max_dispatches=5)
    assert api.dispatched == []
    assert {"pr_number": 1, "reason": "author at concurrent gate cap"} in out["skipped"]


def test_sweep_keeps_one_first_slot_per_author_before_a_second() -> None:
    prs = [_sweep_pr(1, 42), _sweep_pr(2, 42), _sweep_pr(3, 7)]
    api = _CapAPI(prs)
    sweep.run_sweep(api, now=T0)
    assert sorted(api.dispatched) == [1, 3]
    api = _CapAPI(prs)
    sweep.run_sweep(api, now=T0, max_dispatches=3)
    assert sorted(api.dispatched) == [1, 2, 3]


def test_cancelled_run_that_lasted_the_job_limit_counts_toward_the_caps() -> None:
    def run(duration_s: int) -> dict[str, Any]:
        start = T0 - timedelta(hours=1)
        end = start + timedelta(seconds=duration_s)
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        return {"event": "workflow_dispatch", "status": "completed", "conclusion": "cancelled",
                "created_at": start.strftime(fmt), "run_started_at": start.strftime(fmt), "updated_at": end.strftime(fmt),
                "display_title": f"Paper gate #5 {'a' * 40} {sweep.compute_body_hash('b')} id-42"}

    sha, bh = "a" * 40, sweep.compute_body_hash("b")
    short = [run(120), run(120)]
    assert sweep._pr_run_guard(5, sha, bh, [], short, now=T0) is None
    long = [run(sweep.GATE_JOB_TIMEOUT_S), run(sweep.GATE_JOB_TIMEOUT_S)]
    assert "rerun cap reached" in (sweep._pr_run_guard(5, sha, bh, [], long, now=T0) or "")


# ---------------------------------------------------------------- merge retry deadline


def test_merge_retry_stops_at_the_deadline(merge_env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, main, sleeps = merge_env
    monkeypatch.setattr(gate, "MERGE_RETRY_DEADLINE_S", 3)
    api = _RaceAPI(main)
    orig = api.merge_pr

    def always_stale(pr: int, *a: Any) -> dict[str, Any]:
        main.version += 1
        return orig(pr, *a)

    api.merge_pr = always_stale  # type: ignore[method-assign]
    with pytest.raises(gate.GitHubHTTPError):
        _merge(api, repo, 5)
    assert main.puts[5] == 3 and gate.MERGE_RETRY_DEADLINE_S < 300


# ---------------------------------------------------------------- the model: bursts end with every PR gated


@pytest.mark.parametrize("gate_s", [180, 300])
@pytest.mark.parametrize("spacing_s", [0, 60])
def test_burst_of_14_prs_ends_with_every_pr_gated_and_never_more_than_k_at_once(gate_s: int, spacing_s: int) -> None:
    sim = gsim.burst(14, gate_s, spacing_s=spacing_s)
    assert all(sim.gated(n) for n in sim.prs)
    assert sim.drain_time_s() < 60 * 60
    assert sim.max_active_gates <= K


def test_burst_refused_whole_over_the_hourly_cap_still_drains() -> None:
    sim = gsim.burst(14, 180, prior_counted_runs=gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR)
    assert sim.dispatched_gates == 14 and all(sim.gated(n) for n in sim.prs)
    assert sim.max_active_gates <= K
    refused_comments = sum(any(c["body"] == gate.QUEUED_BODY or c["body"] == gate.QUEUED_DONE_BODY for c in sim.comments[n]) for n in sim.prs)
    assert refused_comments >= 1


@pytest.mark.parametrize("k", [1, 2, 3])
def test_k_bounds_concurrent_gates_and_nothing_is_lost(k: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "MAX_CONCURRENT_GATES_PER_AUTHOR", k)
    sim = gsim.burst(14, 300, k=k)
    assert sim.max_active_gates <= k
    assert all(sim.gated(n) for n in sim.prs)


def test_held_and_dropped_pushes_are_recovered_by_the_sweep() -> None:
    sim = gsim.burst(14, 180)
    cancelled = [r for r in sim.runs if r["event"] == "pull_request_target" and r["conclusion"] == "cancelled"]
    assert len(cancelled) >= 10, "a simultaneous burst drops most pushes at the per-author group"
    assert all(sim.gated(n) for n in sim.prs)


def test_refused_pushes_cost_a_bounded_number_of_jobs_calls_and_sweeps() -> None:
    sim = gsim.Sim(40, 180, prior_counted_runs=gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR)
    pushes = 600
    for i in range(pushes):
        sim.push(100 + i % 40, i * 3.0)
    sim.run(limit_s=3600)
    assert sim.sweeps_per_hour_max() <= 3600 // (sweep.SWEEP_MIN_INTERVAL_S + gsim.SWEEP_WORK_S) + 1
    # one pushbound job per surviving push (the group drops the rest) and at most one queue job per surviving push
    survivors = [r for r in sim.runs if r["event"] == "pull_request_target" and r["conclusion"] != "cancelled"]
    assert sim.light_jobs <= 2 * len(survivors)
    assert len(survivors) <= 3600 // gsim.PUSHBOUND_S


def test_gate_runners_per_author_stay_within_k_plus_a_few_light_jobs() -> None:
    sim = gsim.burst(14, 300, spacing_s=5)
    assert sim.max_active_gates <= K


def test_join_doc_is_true_for_held_and_for_dropped_runs() -> None:
    text = " ".join((REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8").split())
    assert "held back or some pushes are dropped" in text
    assert "only when a push was held back, not when a run was dropped" in text


# ---------------------------------------------------------------- round 3: interval, full pages, F3, F6, F10


class _TruncatingSweepAPI(sweep.SweepGitHubAPI):
    """Sweep-run listing that, like GitHub, returns the newest runs first and only `per_page` of them."""

    def __init__(self, runs: list[dict[str, Any]]) -> None:
        super().__init__("owner/repo", token=None)
        self.runs = runs

    def _request_with_headers(self, method: str, path: str, body: Any = None) -> tuple[int, Any, dict[str, str]]:
        import urllib.parse

        assert method == "GET" and "/workflows/paper_gate_sweep.yml/runs?" in path, path
        per_page = int(urllib.parse.parse_qs(path.split("?", 1)[1])["per_page"][0])
        newest_first = sorted(self.runs, key=lambda r: r["id"], reverse=True)
        return 200, {"workflow_runs": [dict(r) for r in newest_first[:per_page]]}, {}


def _sweep_history(n_cancelled: int) -> tuple[list[dict[str, Any]], int]:
    runs = [_swrun(100, 20)] + [_swrun(100 + i, 300 - i, conclusion="cancelled") for i in range(1, n_cancelled + 1)]
    own = 100 + n_cancelled + 1
    runs.append(_swrun(own, 0, status="in_progress", conclusion=None))  # type: ignore[arg-type]
    return runs, own


@pytest.mark.parametrize("n_cancelled", [4, 10, 99, 100, 150, 400])
def test_sweep_interval_holds_when_cancelled_kicks_push_the_last_sweep_off_the_page(n_cancelled: int) -> None:
    runs, own = _sweep_history(n_cancelled)
    waits: list[float] = []
    waited = sweep.wait_for_min_interval(
        _TruncatingSweepAPI(runs), own, sleep=waits.append, now_fn=lambda: T0, min_interval_s=sweep.SWEEP_MIN_INTERVAL_S
    )
    assert waited > 0 and waits == [waited]
    on_page = any(r["id"] == 100 for r in sorted(runs, key=lambda r: -r["id"])[: sweep.SWEEP_RUNS_PER_PAGE])
    assert waited == (sweep.SWEEP_MIN_INTERVAL_S - 20 if on_page else sweep.SWEEP_MIN_INTERVAL_S)


def test_sweep_waits_the_full_interval_when_a_full_page_holds_no_earlier_sweep() -> None:
    full = [_swrun(i, 5, conclusion="cancelled") for i in range(1, sweep.SWEEP_RUNS_PER_PAGE + 1)]
    assert sweep.seconds_until_next_sweep(full, 10_000, T0, 1200) == 1200
    assert sweep.seconds_until_next_sweep(full[:-1], 10_000, T0, 1200) == 0


@pytest.mark.parametrize(
    ("open_prs", "interval"), [(0, 300), (1, 300), (10, 300), (11, 330), (40, 1200), (60, 1800), (61, 1800), (200, 1800)]
)
def test_sweep_interval_scales_with_open_prs_and_is_capped_at_the_cron_period(open_prs: int, interval: int) -> None:
    assert sweep.sweep_interval_s(open_prs) == interval
    assert (sweep.SWEEP_MIN_INTERVAL_S, sweep.SWEEP_INTERVAL_PER_PR_S, sweep.SWEEP_MAX_INTERVAL_S) == (300, 30, 1800)


def test_open_pr_count_for_the_interval_skips_drafts_and_closed() -> None:
    prs = [_sweep_pr(1), {**_sweep_pr(2), "draft": True}, {**_sweep_pr(3), "state": "closed"}, "junk", _sweep_pr(4)]
    assert sweep.count_open_non_draft(prs) == 2  # type: ignore[arg-type]


def test_sweep_main_lists_prs_waits_by_their_count_then_works_on_a_fresh_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[Any] = []
    prs = [_sweep_pr(n) for n in range(1, 41)]

    class API(sweep.SweepGitHubAPI):
        def list_open_prs(self, max_pages: int = 10) -> list[dict[str, Any]]:
            events.append("list_prs")
            return prs

        def list_sweep_runs(self, per_page: int = 100) -> list[dict[str, Any]]:
            events.append("list_sweep_runs")
            return [_swrun(9, 0)]

    def fake_run_sweep(api: Any, **kw: Any) -> dict[str, Any]:
        events.append(("run_sweep", kw["prs"] is prs))
        return {"errors": []}

    class FixedNow(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return T0

    monkeypatch.setattr(sweep, "SweepGitHubAPI", lambda repo, token=None: API(repo))
    monkeypatch.setattr(sweep, "run_sweep", fake_run_sweep)
    monkeypatch.setattr(sweep, "datetime", FixedNow)
    monkeypatch.setattr(sweep.time, "sleep", lambda s: events.append(("sleep", s)))
    monkeypatch.setenv("GITHUB_RUN_ID", "55")
    assert sweep.main(["--repo", "owner/repo"]) == 0
    assert events == ["list_prs", "list_sweep_runs", ("sleep", 1200.0), "list_prs", ("run_sweep", True)]


def test_sweep_with_nothing_to_wait_for_lists_open_prs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[Any] = []

    class API(sweep.SweepGitHubAPI):
        def list_open_prs(self, max_pages: int = 10) -> list[dict[str, Any]]:
            events.append("list_prs")
            return []

        def list_sweep_runs(self, per_page: int = 100) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(sweep, "SweepGitHubAPI", lambda repo, token=None: API(repo))
    monkeypatch.setenv("GITHUB_RUN_ID", "55")
    assert sweep.main(["--repo", "owner/repo"]) == 0
    assert events == ["list_prs"]


def test_sweep_workflow_job_waits_inside_the_job_and_its_limit_covers_the_longest_wait_and_the_work() -> None:
    wf = yaml.safe_load(SWEEP_YML.read_text(encoding="utf-8"))
    job = wf["jobs"]["sweep"]
    assert job["timeout-minutes"] >= (sweep.SWEEP_MAX_INTERVAL_S + 15 * 60) // 60
    assert wf["concurrency"]["cancel-in-progress"] is False


# -- full pages fail closed


def test_k_check_counts_a_full_page_of_runs_as_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    full_pushed = [{"id": i, "status": "completed", "created_at": _iso_ago(5), "pull_requests": []}
                   for i in range(gate.PUSH_RUNS_PER_PAGE)]
    assert gate._gates_ahead(_GatesAPI(full_pushed), "mallory", 42) == K
    api = _GatesAPI([], [{"id": i, "status": "completed", "created_at": _iso_ago(5)} for i in range(gate.PUSH_RUNS_PER_PAGE)])
    assert gate._gates_ahead(api, "mallory", 42) == K
    assert gate._gates_ahead(_GatesAPI([], []), "mallory", 42) == 0


def test_run_listing_defaults_share_one_page_size_constant() -> None:
    import inspect

    for fn in (gate.GitHubAPI.list_recent_workflow_runs, gate.GitHubAPI.list_recent_dispatch_runs):
        assert inspect.signature(fn).parameters["per_page"].default == gate.PUSH_RUNS_PER_PAGE
    assert sweep.SWEEP_RUNS_PER_PAGE == gate.PUSH_RUNS_PER_PAGE == 100


class _FullStatusAPI(sweep.SweepGitHubAPI):
    def __init__(self) -> None:
        super().__init__("owner/repo", token=None)

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        return 200, {"workflow_runs": [{"id": i, "status": "in_progress"} for i in range(100)]}


def test_sweep_run_listings_raise_when_the_page_cap_is_hit() -> None:
    api = _FullStatusAPI()
    with pytest.raises(sweep.SweepError):
        api.list_active_workflow_runs(max_pages=2)
    with pytest.raises(sweep.SweepError):
        api.list_dispatch_workflow_runs(T0, max_pages=2)


# -- F3


def test_pushbound_cli_requires_the_author_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: _GatesAPI([]))
    base = ["pushbound", "--repo", "owner/repo", "--actor", "mallory", "--queued", "false"]
    with pytest.raises(SystemExit):
        gate.main(base + ["--github-output", str(tmp_path / "o")])
    with pytest.raises(gate.GateError):
        gate.main(base + ["--author-id", "", "--github-output", str(tmp_path / "o")])
    assert not (tmp_path / "o").exists()


# -- F6


def _pushbound_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pushed: list[dict[str, Any]], queued: str) -> str:
    out = tmp_path / "out.txt"
    out.unlink(missing_ok=True)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: _GatesAPI(pushed))
    args = ["pushbound", "--repo", "owner/repo", "--actor", "mallory", "--author-id", "42", "--queued", queued]
    assert gate.main(args + ["--github-output", str(out)]) == 0
    return out.read_text()


def test_pushbound_skips_the_queue_job_only_for_a_refused_push_whose_pr_already_carries_the_queued_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over = _runs(gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR, "failure")
    assert _pushbound_cli(tmp_path, monkeypatch, over, "true") == "proceed=false\nskip_queue=true\n"
    assert _pushbound_cli(tmp_path, monkeypatch, over, "false") == "proceed=false\nskip_queue=false\n"
    assert _pushbound_cli(tmp_path, monkeypatch, [], "true") == "proceed=true\nskip_queue=false\n"
    held = [_active(1, 5), _active(2, 4)]
    assert _pushbound_cli(tmp_path, monkeypatch, held, "true") == "proceed=false\nskip_queue=true\n"


def test_pushbound_reads_the_queued_label_from_the_event_not_from_the_api() -> None:
    step = next(s for s in _wf()["jobs"]["pushbound"]["steps"] if s.get("id") == "pushbound")
    assert step["env"]["QUEUED"] == "${{ contains(github.event.pull_request.labels.*.name, 'gate-queued') }}"
    assert '--queued "$QUEUED"' in step["run"] and "${{" not in step["run"]
    assert gate.QUEUED_LABEL == "gate-queued"
    assert _wf()["jobs"]["pushbound"]["outputs"]["skip_queue"] == "${{ steps.pushbound.outputs.skip_queue }}"


def test_queue_job_sets_the_label_before_reading_comments_and_run_queued_comment_makes_no_label_call() -> None:
    api = _Recorder("owner/repo")
    assert gate.run_queued_comment(api, 7) == "created"
    assert not [c for c in api.calls if c[1].endswith("/labels")]
    api = _Recorder("owner/repo")
    assert gate.run_queue_job(api, 7, True) is True
    kinds = [(c[0], c[1].rsplit("/", 1)[-1].split("?")[0]) for c in api.calls]
    assert kinds[0] == ("POST", "labels") and kinds[1] == ("GET", "comments") and kinds[-1][1] == "dispatches"
    assert [c[2] for c in api.calls if c[1].endswith("/labels")] == [{"labels": [gate.QUEUED_LABEL]}]


def test_report_removes_the_queued_label_with_the_queued_comment() -> None:
    queued = {"id": 4, "user": BOT, "body": gate.QUEUED_BODY}
    api = _Recorder("owner/repo", [queued])
    head = "a" * 40
    api.get_pr = lambda n: {"state": "open", "head": {"sha": head}}  # type: ignore[method-assign]
    api.list_issue_labels = lambda n: [gate.QUEUED_LABEL]  # type: ignore[method-assign]
    gate.run_report(api, 7, "flag", head, "", gate.encode_summary({"mode": "entry"}))
    assert any(c[0] == "DELETE" and c[1].endswith(f"/labels/{gate.QUEUED_LABEL}") for c in api.calls)
    assert api.comments[0]["body"] == gate.QUEUED_DONE_BODY


def test_sim_second_refusal_of_a_pr_skips_the_queue_job_and_the_kick() -> None:
    sim = gsim.Sim(1, 180, prior_counted_runs=gate.PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR)
    iso = gsim._iso(sim.base)
    sim.sweep_runs.append({"id": 1, "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
                           "created_at": iso, "run_started_at": iso, "updated_at": iso})
    sim.push(100, 0.0)
    sim.push(100, 100.0)
    sim.run(limit_s=250)
    pushes = [r for r in sim.runs if r["event"] == "pull_request_target" and r.get("pr") == 100]
    assert len(pushes) == 2 and pushes[0]["queued_label"] is False and pushes[1]["queued_label"] is True
    assert sum(1 for c in sim.comments[100] if c["body"] == gate.QUEUED_BODY) == 1


def test_tooling_gate_does_not_start_the_queue_job() -> None:
    expr = _wf()["jobs"]["queue"]["if"]
    res = dict(pushbound="skipped", gate="success", merge="skipped", report="skipped")
    assert _eval_if(expr, res, "", False, "", "tooling") is False
    assert _eval_if(expr, res, "", False, "", "merge") is True


# -- F10


def test_queued_comment_tells_a_reopen_at_the_rerun_cap_to_push_and_the_cap_is_real() -> None:
    body = " ".join(gate.QUEUED_BODY.split())
    assert "push a new commit" in body and "24 hours" in body and "closed and reopened" in body
    head, bh = "a" * 40, sweep.compute_body_hash("b")
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    done = [{"event": "workflow_dispatch", "status": "completed", "conclusion": "failure",
             "created_at": (T0 - timedelta(hours=h)).strftime(fmt), "run_started_at": (T0 - timedelta(hours=h)).strftime(fmt),
             "updated_at": (T0 - timedelta(hours=h) + timedelta(minutes=6)).strftime(fmt),
             "display_title": f"Paper gate #5 {head} {bh} id-42"} for h in (3, 2)]
    assert "rerun cap" in str(sweep._pr_run_guard(5, head, bh, [], done, now=T0))
    assert sweep._pr_run_guard(5, "b" * 40, bh, [], done, now=T0) is None


def test_join_doc_drain_times_match_the_model() -> None:
    text = " ".join((REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8").split())
    assert "about 1 to 1.5 hours when about 25 pull requests are open" in text
    assert "about 2.5 to 3 hours when 50 or more are open" in text
    for other, lo, hi in ((10, 60, 90), (40, 140, 180), (100, 140, 180)):
        for gate_s in (180, 300):
            minutes = gsim.burst(14, gate_s, other_open_prs=other).drain_time_s() / 60
            assert lo <= minutes <= hi, (other, gate_s, minutes)


def test_active_gate_of_a_closed_pr_still_counts_toward_the_authors_cap() -> None:
    prs = [_sweep_pr(n) for n in (3, 4, 5)]
    push = {**_active_gate(1, "pull_request_target"), "actor": {"login": "u42"}}
    dispatch = _active_gate(2, "workflow_dispatch")
    dispatch["display_title"] = f"Paper gate #2 {'a' * 40} {'b' * 12} id-42"
    assert sweep._active_gates_by_author([push, dispatch], sweep._author_by_pr(prs), sweep._author_by_login(prs)) == {"id-42": 2}
    api = _CapAPI(prs, [push, dispatch])
    out = sweep.run_sweep(api, now=T0, max_dispatches=5)
    assert api.dispatched == [] and {"pr_number": 3, "reason": "author at concurrent gate cap"} in out["skipped"]
    stranger = {**_active_gate(9, "pull_request_target"), "actor": {"login": "nobody"}}
    assert sweep._active_gates_by_author([stranger], {}, sweep._author_by_login(prs)) == {}


# ---------------------------------------------------------------- round 4: padded comment lists, dispatch listing cap


class _Padded(gate.GitHubAPI):
    """One PR whose issue comments are the gate's own comments followed by `n_other` comments from other accounts."""

    def __init__(self, n_other: int, bot: list[str] | None = None, fail_labels: bool = False) -> None:
        super().__init__("owner/repo", token=None)
        other = {"id": 777, "type": "User", "login": "someone"}
        self.comments = [{"id": 10_000 + i, "user": BOT, "body": b} for i, b in enumerate(bot or [])]
        self.comments += [{"id": 1 + i, "user": other, "body": "padding"} for i in range(n_other)]
        self.labels: set[str] = set()
        self.fail_labels, self.calls = fail_labels, []

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        import urllib.parse

        self.calls.append(f"{method} {path.split('?')[0]}")
        if method == "GET" and "/comments?" in path:
            page = int(urllib.parse.parse_qs(path.split("?", 1)[1])["page"][0])
            return 200, [dict(c) for c in self.comments[(page - 1) * 100: page * 100]]
        if method == "POST" and path.endswith("/comments"):
            self.comments.append({"id": 50_000 + len(self.comments), "user": BOT, "body": body["body"]})
            return 201, {}
        if method == "PATCH":
            cid = int(path.rsplit("/", 1)[1])
            for c in self.comments:
                if c["id"] == cid:
                    c["body"] = body["body"]
            return 200, {}
        if method == "POST" and path.endswith("/labels"):
            if self.fail_labels:
                raise gate.GateError("HTTP 422 label")
            self.labels.update(body["labels"])
            return 200, []
        if method == "DELETE" and "/labels/" in path:
            self.labels.discard(path.rsplit("/", 1)[1])
            return 200, []
        if method == "GET" and path.endswith("/labels"):
            return 200, [{"name": n} for n in sorted(self.labels)]
        if method == "GET" and "/pulls/" in path:
            return 200, {"state": "open", "head": {"sha": "a" * 40}, "comments": len(self.comments)}
        if path.endswith("/dispatches"):
            return 204, None
        raise AssertionError(path)


def _refusals(api: _Padded, n: int, total: int | None) -> list[int]:
    costs = []
    for _ in range(n):
        if gate.QUEUED_LABEL in api.labels:  # pushbound skips the queue job when the payload carries the label
            costs.append(0)
            continue
        before = len(api.calls)
        gate.run_queue_job(api, 7, True, total)
        costs.append(len(api.calls) - before)
    return costs


@pytest.mark.parametrize("n_other", [0, 150, 999, 1000, 1500, 5000])
def test_queue_job_cost_does_not_grow_with_the_comment_count(n_other: int) -> None:
    api = _Padded(n_other)
    costs = _refusals(api, 5, n_other)
    assert costs[0] <= 6 and costs[1:] == [0, 0, 0, 0]
    assert gate.QUEUED_LABEL in api.labels
    assert sum(1 for c in api.comments if c["body"] == gate.QUEUED_BODY) == 1


def test_queue_job_sets_a_missing_label_when_the_queued_comment_is_already_current() -> None:
    api = _Padded(500, bot=[gate.QUEUED_BODY])
    assert _refusals(api, 5, 501)[1:] == [0, 0, 0, 0]
    assert gate.QUEUED_LABEL in api.labels
    assert sum(1 for c in api.comments if c["body"] == gate.QUEUED_BODY) == 1


@pytest.mark.parametrize("n_other", [0, 1000])
def test_queue_job_stops_after_one_call_and_does_not_kick_when_the_label_call_fails(n_other: int, capsys: pytest.CaptureFixture[str]) -> None:
    api = _Padded(n_other, fail_labels=True)
    assert gate.run_queue_job(api, 7, True, n_other) is False
    assert len(api.calls) == 1 and api.calls[0].endswith("/labels")
    err = capsys.readouterr().err
    assert "::warning::PR #7" in err and "gate-queued label" in err


def test_queue_job_still_kicks_when_the_comment_call_fails(capsys: pytest.CaptureFixture[str]) -> None:
    class Boom(_Padded):
        def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
            raise gate.GateError("HTTP 500")

    api = Boom(0)
    assert gate.run_queue_job(api, 7, True, 0) is True
    assert api.calls[-1].endswith("/dispatches")
    assert "queued comment" in capsys.readouterr().err


@pytest.mark.parametrize("n_other", [0, 1000, 1500])
def test_report_cost_does_not_grow_with_the_comment_count(n_other: int) -> None:
    api = _Padded(n_other, bot=[gate.STICKY_MARKER + "\nold", gate.QUEUED_BODY])
    api.labels.add(gate.QUEUED_LABEL)
    summary = gate.encode_summary({"verdict": "fail", "mode": "new", "pmcid": "PMC1", "reasons": ["x"]})
    gate.run_report(api, 7, "fail", "a" * 40, "PMC1", summary)
    assert len(api.calls) <= 10
    assert gate.QUEUED_LABEL not in api.labels
    assert next(c for c in api.comments if c["id"] == 10_001)["body"] == gate.QUEUED_DONE_BODY


def test_gate_comment_readers_take_the_newest_gate_comment_and_ignore_other_accounts() -> None:
    other = {"id": 5, "type": "User", "login": "someone"}
    old = {"id": 1, "user": BOT, "body": gate.QUEUED_BODY, "updated_at": "2026-12-01T00:00:00Z"}
    new = {"id": 2, "user": BOT, "body": gate.QUEUED_BODY, "updated_at": "2026-12-02T00:00:00Z"}
    forged = {"id": 3, "user": other, "body": gate.QUEUED_BODY, "updated_at": "2026-12-03T00:00:00Z"}
    assert gate._find_queued_comment([new, old, forged])["id"] == 2
    st_old = {"id": 1, "user": BOT, "body": gate.STICKY_MARKER + "\na", "updated_at": "2026-12-01T00:00:00Z"}
    st_new = {"id": 2, "user": BOT, "body": gate.STICKY_MARKER + "\nb", "updated_at": "2026-12-02T00:00:00Z"}
    st_forged = {"id": 3, "user": other, "body": gate.STICKY_MARKER + "\nc", "updated_at": "2026-12-03T00:00:00Z"}
    assert gate._find_sticky_comment([st_new, st_old, st_forged])["id"] == 2
    assert sweep.find_sticky_comment([st_old, st_new, st_forged])["id"] == 2


class _DispatchPages(sweep.SweepGitHubAPI):
    def __init__(self, n_runs: int) -> None:
        super().__init__("owner/repo", token=None)
        self.n_runs, self.pages = n_runs, 0

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        import urllib.parse

        page = int(urllib.parse.parse_qs(path.split("?", 1)[1])["page"][0])
        self.pages += 1
        lo, hi = (page - 1) * 100, min(page * 100, self.n_runs)
        return 200, {"workflow_runs": [{"id": i} for i in range(lo, max(lo, hi))]}


@pytest.mark.parametrize("n_runs", [0, 99, 100, 501, 999])
def test_dispatch_listing_pages_through_the_whole_day_without_raising(n_runs: int) -> None:
    api = _DispatchPages(n_runs)
    assert len(api.list_dispatch_workflow_runs(T0)) == n_runs
    assert api.pages <= sweep.MAX_DISPATCH_PAGES and sweep.MAX_DISPATCH_PAGES == 10 > sweep.MAX_RUN_PAGES


def test_dispatch_listing_raises_only_at_its_own_cap() -> None:
    with pytest.raises(sweep.SweepError):
        _DispatchPages(1000).list_dispatch_workflow_runs(T0)
    with pytest.raises(sweep.SweepError):
        _DispatchPages(10_000).list_dispatch_workflow_runs(T0)


def test_sweep_dispatches_nothing_when_the_active_run_listing_hits_its_cap(capsys: pytest.CaptureFixture[str]) -> None:
    class Capped(_CapAPI):
        def list_active_workflow_runs(self) -> list[dict[str, Any]]:
            raise sweep.ActiveRunCapReached("queued workflow runs fill 5 pages; cannot count active gates")

    api = Capped([_sweep_pr(1), _sweep_pr(2, 7)])
    out = sweep.run_sweep(api, now=T0)
    assert api.dispatched == [] and out["dispatched"] == [] and out["errors"] == []
    assert out["active_run_cap_reached"] is True
    assert "dispatching nothing" in capsys.readouterr().err


# ================================================================ round 5

HUMAN = {"id": 5, "type": "User", "login": "someone"}


class _PagedPR(gate.GitHubAPI):
    """A PR whose comments are served 100 to a page, with every call recorded; label and comment writes can be made to fail."""

    def __init__(self, n_comments: int, gate_comments: list[dict[str, Any]], fail: tuple[str, ...] = ()) -> None:
        super().__init__("owner/repo", token="t")
        self.comments = [{"id": i, "user": HUMAN, "body": "hi"} for i in range(1, n_comments - len(gate_comments) + 1)] + gate_comments
        assert len(self.comments) == n_comments
        self.calls: list[tuple[str, str, Any]] = []
        self.fail = fail

    @property
    def pages(self) -> list[int]:
        return [int(p.rsplit("page=", 1)[1]) for m, p, _ in self.calls if m == "GET" and "/comments?" in p]

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [(m, p.rsplit("/", 2)[-2] + "/" + p.rsplit("/", 1)[-1]) for m, p, _ in self.calls if m != "GET"]

    def request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        self.calls.append((method, path, body))
        kind = "labels" if path.endswith("/labels") else "comments" if "/comments" in path else "dispatches"
        if (method, kind) in {tuple(f.split(" ")) for f in self.fail}:
            raise gate.GateError(f"{method} {path} failed: HTTP 404")
        if method == "GET":
            page = int(path.rsplit("page=", 1)[1])
            return 200, self.comments[(page - 1) * 100 : page * 100]
        if method == "POST" and kind == "comments":
            c = {"id": 10_000 + len(self.calls), "user": BOT, "body": body["body"]}
            self.comments.append(c)
            return 201, c
        if method == "PATCH":
            cid = int(path.rsplit("/", 1)[1])
            for c in self.comments:
                if c["id"] == cid:
                    c["body"] = body["body"]
            return 200, {}
        return 204, None


def _queued(cid: int, body: str) -> dict[str, Any]:
    return {"id": cid, "user": BOT, "body": body}


# ---------------------------------------------------------------- the label call fails: R3


@pytest.mark.parametrize("comment_state", ["absent", "current"])
def test_a_refused_push_whose_label_call_fails_makes_one_call_and_neither_lists_comments_nor_kicks(
    comment_state: str, capsys: pytest.CaptureFixture[str]
) -> None:
    api = _PagedPR(3, [_queued(900_000, gate.QUEUED_BODY)] if comment_state == "current" else [], fail=("POST labels",))
    assert gate.run_queue_job(api, 7, True, 3) is False
    assert [(m, p) for m, p, _ in api.calls] == [("POST", "/repos/owner/repo/issues/7/labels")]
    err = capsys.readouterr().err
    assert err.count("::warning::") == 1 and "PR #7" in err and "gate-queued label" in err


def test_a_refused_push_whose_label_call_succeeds_but_comment_call_fails_still_kicks(capsys: pytest.CaptureFixture[str]) -> None:
    for fail, state in (("GET comments", []), ("POST comments", []), ("PATCH comments", [_queued(900_000, "<!-- a4b-paper-gate-queued -->\nold")])):
        api = _PagedPR(3, state, fail=(fail,))
        assert gate.run_queue_job(api, 7, True, 3) is True, fail
        assert api.calls[0][1].endswith("/7/labels") and api.calls[-1][1].endswith("/dispatches"), fail
        err = capsys.readouterr().err
        assert err.count("::warning::") == 1 and "queued comment" in err, fail


# ---------------------------------------------------------------- the gate's comments sit past page 1


COUNTS = [150, 200, 201, 300, 1000]
PAIR_COUNTS = [150, 200, 202, 300, 1000]  # at least two comments on the last page


def _last(n: int) -> int:
    return -(-n // 100)


@pytest.mark.parametrize("n", COUNTS)
def test_queue_job_finds_the_queued_comment_on_the_last_page_and_edits_it(n: int) -> None:
    api = _PagedPR(n, [_queued(900_000, gate.QUEUED_MARKER + "\nolder wording")])
    assert gate.run_queue_job(api, 7, True, n) is True
    assert api.pages == [1, _last(n)]
    assert api.writes[:2] == [("POST", "7/labels"), ("PATCH", "comments/900000")]
    assert not [1 for m, p, _ in api.calls if m == "POST" and p.endswith("/comments")]
    assert sum(gate.QUEUED_MARKER in c["body"] for c in api.comments) == 1 and api.comments[-1]["body"] == gate.QUEUED_BODY


@pytest.mark.parametrize("n", COUNTS)
def test_queue_job_sees_a_current_queued_comment_on_the_last_page_and_does_not_kick(n: int) -> None:
    api = _PagedPR(n, [_queued(900_000, gate.QUEUED_BODY)])
    assert gate.run_queue_job(api, 7, True, n) is False
    assert api.pages == [1, _last(n)]
    assert api.writes == [("POST", "7/labels")]


def test_queue_job_without_a_count_reads_only_page_one_and_posts_a_new_comment() -> None:
    api = _PagedPR(250, [_queued(900_000, gate.QUEUED_BODY)])
    assert gate.run_queue_job(api, 7, True) is True
    assert api.pages == [1]
    assert ("POST", "7/comments") in api.writes


@pytest.mark.parametrize("n", PAIR_COUNTS)
def test_report_finds_the_sticky_and_queued_comments_on_the_last_page_from_the_pr_count(n: int) -> None:
    sticky = {"id": 900_001, "user": BOT, "body": gate.STICKY_MARKER + "\nold verdict"}
    api = _PagedPR(n, [sticky, _queued(900_000, gate.QUEUED_BODY)])
    head = "a" * 40
    api.get_pr = lambda num: {"state": "open", "head": {"sha": head}, "comments": n}  # type: ignore[method-assign]
    api.list_issue_labels = lambda num: []  # type: ignore[method-assign]
    gate.run_report(api, 7, "flag", head, "", gate.encode_summary({"mode": "entry"}))
    assert api.pages == [1, _last(n)]
    assert [w for w in api.writes if w[0] == "PATCH"] == [("PATCH", "comments/900001"), ("PATCH", "comments/900000")]
    assert not [1 for m, p, _ in api.calls if m == "POST" and p.endswith("/comments")]
    assert sum(gate.STICKY_MARKER in c["body"] for c in api.comments) == 1


@pytest.mark.parametrize("n", COUNTS)
def test_queue_command_passes_the_count_through_to_the_two_page_read(n: int, monkeypatch: pytest.MonkeyPatch) -> None:
    api = _PagedPR(n, [_queued(900_000, gate.QUEUED_MARKER + "\nolder wording")])
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: api)
    assert gate.main(["queue", "--repo", "owner/repo", "--pr", "7", "--refused", "true", "--comments", str(n)]) == 0
    assert api.pages == [1, _last(n)]
    assert ("PATCH", "comments/900000") in api.writes and ("POST", "7/comments") not in api.writes


@pytest.mark.parametrize("n,pages", [(0, [1]), (99, [1]), (100, [1]), (101, [1, 2]), (200, [1, 2]), (201, [1, 3])])
def test_list_issue_comments_reads_the_last_page_only_when_the_count_points_past_a_full_page_one(n: int, pages: list[int]) -> None:
    api = _PagedPR(n, [])
    assert len(api.list_issue_comments(7, n)) == (n if n <= 100 else 100 + n - (_last(n) - 1) * 100)
    assert api.pages == pages


def test_list_issue_comments_reads_one_page_when_page_one_is_not_full_whatever_the_count() -> None:
    api = _PagedPR(40, [])
    assert len(api.list_issue_comments(7, 250)) == 40
    assert api.pages == [1]


def test_list_issue_comments_drops_a_comment_that_appears_on_both_pages() -> None:
    api = _PagedPR(150, [])
    base = api.request

    def shifted(method: str, path: str, body: Any = None) -> tuple[int, Any]:
        status, data = base(method, path, body)
        return status, (api.comments[99:150] if path.endswith("page=2") else data)

    api.request = shifted  # type: ignore[method-assign]
    got = api.list_issue_comments(7, 150)
    assert [c["id"] for c in got] == list(range(1, 151))


# ---------------------------------------------------------------- the --comments value


@pytest.mark.parametrize("raw", ["", " ", "-1", "+5", "1e3", "1.0", "0x10", "$(id)", "abc", "12 3", "٣", "²", "1234567890", True, None])
def test_validate_nonneg_int_rejects(raw: Any) -> None:
    with pytest.raises(gate.GateError):
        gate.validate_nonneg_int(raw, "comments")


@pytest.mark.parametrize("raw,want", [("0", 0), ("7", 7), (" 12 ", 12), ("007", 7), ("999999999", 999_999_999), (5, 5)])
def test_validate_nonneg_int_accepts(raw: Any, want: int) -> None:
    assert gate.validate_nonneg_int(raw, "comments") == want


def test_queue_command_requires_a_valid_comments_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _Recorder("owner/repo")
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: api)
    base = ["queue", "--repo", "owner/repo", "--pr", "7", "--refused", "true"]
    with pytest.raises(SystemExit):
        gate.main(base)
    with pytest.raises(gate.GateError):
        gate.main(base + ["--comments", "$(id)"])
    with pytest.raises(gate.GateError):
        gate.main(base + ["--comments", ""])
    assert api.calls == []


# ---------------------------------------------------------------- the real active-run listing at its cap


def test_the_real_active_run_listing_raises_active_run_cap_reached_not_a_plain_sweep_error() -> None:
    with pytest.raises(sweep.ActiveRunCapReached):
        _FullStatusAPI().list_active_workflow_runs(max_pages=2)
    assert issubclass(sweep.ActiveRunCapReached, sweep.SweepError)
