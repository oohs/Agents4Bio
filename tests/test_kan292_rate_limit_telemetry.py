"""KAN-292: GitHub API rate-limit and content-write telemetry across gate, merge, report, sweep, and Pages."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _paper_gate import telemetry  # noqa: E402
import ci_paper_gate as gate  # noqa: E402
import count_in_progress_prs as cip  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

UPLOAD_ARTIFACT_SHA = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
SHA_PIN_RE = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
SHA_1 = "a" * 40
SHA_2 = "b" * 40


def _make_response(
    url: str,
    payload: Any,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> urllib.response.addinfourl:
    msg = email.message.Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    resp = urllib.response.addinfourl(io.BytesIO(raw), msg, url, status)
    resp.msg = "OK"  # type: ignore[attr-defined]
    return resp


def test_parse_headers_and_delta_normal_and_wraparound() -> None:
    parsed = telemetry.parse_rate_limit_headers(
        {
            "x-ratelimit-used": "42",
            "X-RateLimit-Remaining": "4958",
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": "1700003600",
            "X-RateLimit-Resource": "Core",
        }
    )
    assert parsed == {
        "resource": "core",
        "used": 42,
        "remaining": 4958,
        "limit": 5000,
        "reset": 1700003600,
    }

    normal = telemetry.compute_rate_limit_delta(
        {"used": 100, "remaining": 4900, "limit": 5000, "reset": 1700003600},
        {"used": 117, "remaining": 4883, "limit": 5000, "reset": 1700003600},
    )
    assert normal["reset_wraparound"] is False
    assert normal["used_delta"] == 17
    assert normal["remaining_delta"] == 17
    assert normal["rate_limit_used_delta"] == 17

    # Wraparound via used decreasing & remaining jumping upward & reset advancing
    wrapped = telemetry.compute_rate_limit_delta(
        {"used": 4992, "remaining": 8, "limit": 5000, "reset": 1700003600},
        {"used": 9, "remaining": 4991, "limit": 5000, "reset": 1700007200},
    )
    assert wrapped["reset_wraparound"] is True
    assert wrapped["used_delta"] == 9
    assert wrapped["remaining_delta"] == 0
    assert wrapped["rate_limit_used_delta"] == 9

    # Remaining-only fallback when X-RateLimit-Used is absent
    rem_only = telemetry.compute_rate_limit_delta(
        {"remaining": 4900, "limit": 5000, "reset": 1700003600},
        {"remaining": 4894, "limit": 5000, "reset": 1700003600},
    )
    assert rem_only["reset_wraparound"] is False
    assert rem_only["rate_limit_used_delta"] == 6

    # Wraparound with remaining-only headers
    rem_wrap = telemetry.compute_rate_limit_delta(
        {"remaining": 10, "limit": 5000, "reset": 1700003600},
        {"remaining": 4993, "limit": 5000, "reset": 1700007200},
    )
    assert rem_wrap["reset_wraparound"] is True
    assert rem_wrap["rate_limit_used_delta"] == 7


def test_tracker_content_writes_per_paper_zero_division_and_bounded_memory() -> None:
    tracker = telemetry.RateLimitTracker(job_name="gate")
    # Zero papers must not raise ZeroDivisionError
    empty = tracker.to_dict()
    assert empty["papers_count"] == 0
    assert empty["calls_per_paper"] is None
    assert empty["content_writes_per_paper"] is None
    assert empty["rate_limit_used_per_paper"] is None

    # Record a sequence across a rate-limit window reset
    tracker.set_papers_count(2)
    tracker.record_http_call(
        "GET",
        {"X-RateLimit-Used": "4998", "X-RateLimit-Remaining": "2", "X-RateLimit-Resource": "core", "X-RateLimit-Reset": "100"},
        status_code=200,
        paper_id="PMC1111111",
    )
    tracker.record_http_call(
        "POST",
        {"X-RateLimit-Used": "4999", "X-RateLimit-Remaining": "1", "X-RateLimit-Resource": "core", "X-RateLimit-Reset": "100"},
        status_code=201,
        paper_id="PMC1111111",
    )
    tracker.record_http_call(
        "PATCH",
        {"X-RateLimit-Used": "1", "X-RateLimit-Remaining": "4999", "X-RateLimit-Resource": "core", "X-RateLimit-Reset": "3700"},
        status_code=200,
        paper_id="PMC2222222",
    )
    tracker.record_http_call(
        "PUT",
        {"X-RateLimit-Used": "2", "X-RateLimit-Remaining": "4998", "X-RateLimit-Resource": "core", "X-RateLimit-Reset": "3700"},
        status_code=200,
        paper_id="PMC2222222",
    )
    tracker.record_http_call(
        "DELETE",
        {"X-RateLimit-Used": "1", "X-RateLimit-Remaining": "4999", "X-RateLimit-Resource": "graphql", "X-RateLimit-Reset": "3700"},
        status_code=204,
        paper_id="PMC2222222",
    )
    tracker.record_git_write(2, paper_id="PMC1111111")

    summary = tracker.to_dict()
    assert summary["api_calls"] == 5
    assert summary["http_writes"] == 4
    assert summary["git_writes"] == 2
    assert summary["content_writes"] == 6
    assert summary["papers_count"] == 2
    assert summary["calls_per_paper"] == 2.5
    assert summary["content_writes_per_paper"] == 3.0
    assert summary["reset_wraparound"] is True
    # Core step deltas: (4999-4998) + 1 (wrap) + (2-1) = 3; plus graphql first obs
    assert summary["resources"]["core"]["reset_wraparound"] is True
    assert summary["resources"]["core"]["step_used_delta"] == 3
    assert summary["per_paper"]["PMC1111111"] == {"api_calls": 2, "content_writes": 3}
    assert summary["per_paper"]["PMC2222222"] == {"api_calls": 3, "content_writes": 3}

    # Bounded memory caps
    bounded = telemetry.RateLimitTracker(job_name="bounded")
    for idx in range(telemetry.MAX_TRACKED_PAPERS + 50):
        bounded.record_http_call(
            f"M{idx}",
            {"X-RateLimit-Used": "1", "X-RateLimit-Remaining": "99", "X-RateLimit-Resource": f"res{idx}"},
            status_code=200 + (idx % 100),
            paper_id=f"PMC{idx:07d}",
        )
    assert len(bounded.per_paper) == telemetry.MAX_TRACKED_PAPERS
    assert bounded.per_paper_truncated is True
    assert len(bounded.resources) == telemetry.MAX_TRACKED_RESOURCES
    assert len(bounded.methods) == telemetry.MAX_TRACKED_METHODS
    assert len(bounded.status_codes) == telemetry.MAX_TRACKED_STATUS_CODES


def test_step_summary_formatting_and_noop_outside_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    tracker = telemetry.RateLimitTracker(job_name="report")
    assert telemetry.append_step_summary(tracker.to_dict()) is False

    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    metrics = telemetry.combine_job_metrics(
        job_name="report",
        pre_snapshot={"resources": {"core": {"used": 10, "remaining": 4990, "limit": 5000, "reset": 500}}},
        post_snapshot={"resources": {"core": {"used": 16, "remaining": 4984, "limit": 5000, "reset": 500}}},
        inproc_metrics={
            "api_calls": 6,
            "http_writes": 3,
            "git_writes": 0,
            "content_writes": 3,
            "papers_count": 1,
            "methods": {"GET": 3, "POST": 1, "PATCH": 1, "DELETE": 1},
            "resources": {
                "core": {
                    "observations": 6,
                    "first": {"used": 11, "remaining": 4989, "limit": 5000, "reset": 500},
                    "last": {"used": 16, "remaining": 4984, "limit": 5000, "reset": 500},
                    "step_used_delta": 5,
                    "step_wraparounds": 0,
                }
            },
            "per_paper": {"PMC1234567": {"api_calls": 6, "content_writes": 3}},
        },
    )
    assert telemetry.append_step_summary(metrics) is True
    rendered = summary_file.read_text(encoding="utf-8")
    assert "GitHub API Rate-Limit Telemetry (`report`)" in rendered
    assert "| API calls (counted) | 6 |" in rendered
    assert "| Content writes | 3 (http=3, git=0, extra=0) |" in rendered
    assert "| Rate-limit used delta (headers) | 6 |" in rendered
    assert "| Remaining delta | 6 |" in rendered
    assert "| Papers count | 1 |" in rendered
    assert "| Calls per paper | 6.00 |" in rendered
    assert "| `core` | 10 | 16 | 4990 | 4984 | 6 | no |" in rendered
    assert "| `PMC1234567` | 6 | 3 |" in rendered


def test_github_api_gate_merge_report_cli_capture_headers_and_write_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_uas: list[str | None] = []
    call_counter = {"used": 200, "remaining": 4800}

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None):
        seen_uas.append(req.get_header("User-agent"))
        call_counter["used"] += 1
        call_counter["remaining"] -= 1
        headers = {
            "X-RateLimit-Used": str(call_counter["used"]),
            "X-RateLimit-Remaining": str(call_counter["remaining"]),
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": "1700003600",
            "X-RateLimit-Resource": "core",
        }
        url = req.full_url
        if url.endswith("/pulls/12"):
            return _make_response(
                url,
                {
                    "number": 12,
                    "state": "open",
                    "draft": False,
                    "base": {"ref": "main"},
                    "head": {"sha": SHA_1},
                    "user": {"id": 1, "login": "owner", "type": "User"},
                    "commits": 1,
                    "changed_files": 1,
                    "body": "Paper: PMC1234567\n",
                    "comments": 0,
                },
                headers=headers,
            )
        if "/pulls/12/files" in url:
            return _make_response(
                url,
                [{"filename": "README.md", "status": "modified", "sha": SHA_2}],
                headers=headers,
            )
        if "/issues/12/labels" in url and req.get_method() == "GET":
            return _make_response(url, [{"name": "checked"}], headers=headers)
        if "/issues/12/labels/" in url and req.get_method() == "DELETE":
            return _make_response(url, b"", status=204, headers=headers)
        if "/issues/12/labels" in url and req.get_method() == "POST":
            return _make_response(url, [], status=200, headers=headers)
        if "/issues/12/comments" in url and req.get_method() == "GET":
            return _make_response(url, [], headers=headers)
        if "/issues/12/comments" in url and req.get_method() == "POST":
            return _make_response(url, {"id": 77}, status=201, headers=headers)
        if "/pulls/12/merge" in url and req.get_method() == "PUT":
            return _make_response(url, {"merged": True, "sha": SHA_2}, status=200, headers=headers)
        if "/dispatches" in url and req.get_method() == "POST":
            return _make_response(url, b"", status=204, headers=headers)
        return _make_response(url, {}, headers=headers)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("A4B_TELEMETRY_DEFER_SUMMARY", raising=False)

    # 1. Gate tooling PR (papers_count == 0)
    gate_metrics = tmp_path / "gate_metrics.json"
    gate_summary = tmp_path / "gate_summary.md"
    gate_out = tmp_path / "gate_out.txt"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(gate_summary))
    rc = gate.main(
        [
            "check",
            "--repo",
            "owner/repo",
            "--pr",
            "12",
            "--event",
            "pull_request_target",
            "--repo-root",
            str(tmp_path),
            "--github-output",
            str(gate_out),
            "--metrics-out",
            str(gate_metrics),
        ]
    )
    assert rc == 0
    g_data = json.loads(gate_metrics.read_text(encoding="utf-8"))
    assert g_data["job"] == "gate"
    assert g_data["api_calls"] == 2
    assert g_data["content_writes"] == 0
    assert g_data["papers_count"] == 0
    assert g_data["calls_per_paper"] is None
    assert "Calls per paper | n/a" in gate_summary.read_text(encoding="utf-8")

    # 2. Report path (writes: DELETE label, POST label, POST sticky comment -> 3 content writes)
    rep_metrics = tmp_path / "report_metrics.json"
    rep_summary = tmp_path / "report_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(rep_summary))
    summary_b64 = gate.encode_summary({"verdict": "flag", "mode": "new", "pmcid": "PMC1234567", "reasons": ["test"]})
    rc = gate.main(
        [
            "report",
            "--repo",
            "owner/repo",
            "--pr",
            "12",
            "--verdict",
            "flag",
            "--checked-sha",
            SHA_1,
            "--pmcid",
            "PMC1234567",
            "--summary-b64",
            summary_b64,
            "--metrics-out",
            str(rep_metrics),
        ]
    )
    assert rc == 0
    r_data = json.loads(rep_metrics.read_text(encoding="utf-8"))
    assert r_data["job"] == "report"
    assert r_data["api_calls"] == 6
    assert r_data["content_writes"] == 3
    assert r_data["papers_count"] == 1
    assert r_data["calls_per_paper"] == 6.0
    assert r_data["content_writes_per_paper"] == 3.0
    assert r_data["per_paper"] == {"PMC1234567": {"api_calls": 6, "content_writes": 3}}
    assert r_data["resources"]["core"]["rate_limit_used_delta"] == 5

    # 3. Direct GitHubAPI merge calls record PUT merge + POST dispatches as content writes
    api = gate.GitHubAPI("owner/repo", token="tok")
    api.set_paper_context("PMC1234567")
    api.merge_pr(12, SHA_1, "title", "msg")
    api.dispatch_pages("main")
    m_data = api.tracker.to_dict()
    assert m_data["api_calls"] == 2
    assert m_data["content_writes"] == 2
    assert m_data["methods"] == {"POST": 1, "PUT": 1}

    assert seen_uas and all(ua == "Python-urllib/3" for ua in seen_uas)


def test_sweep_and_pages_telemetry_preserve_stdout_and_count_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_uas: list[str | None] = []
    state = {"used": 50, "remaining": 4950}

    def fake_urlopen(req: urllib.request.Request, timeout: float | None = None):
        seen_uas.append(req.get_header("User-agent"))
        url = req.full_url
        if url.endswith("/rate_limit"):
            return _make_response(
                url,
                {
                    "resources": {
                        "core": {
                            "limit": 5000,
                            "used": state["used"],
                            "remaining": state["remaining"],
                            "reset": 1700003600,
                        }
                    }
                },
                headers={"X-RateLimit-Used": str(state["used"]), "X-RateLimit-Remaining": str(state["remaining"]), "X-RateLimit-Resource": "core"},
            )
        state["used"] += 1
        state["remaining"] -= 1
        headers = {
            "X-RateLimit-Used": str(state["used"]),
            "X-RateLimit-Remaining": str(state["remaining"]),
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Reset": "1700003600",
            "X-RateLimit-Resource": "core",
        }
        if "/pulls?" in url:
            return _make_response(
                url,
                [
                    {
                        "number": 21,
                        "state": "open",
                        "draft": False,
                        "base": {"ref": "main"},
                        "head": {"sha": SHA_1},
                        "user": {"id": 9, "login": "alice", "type": "User"},
                        "body": "Paper: PMC1234567\n",
                        "updated_at": "2026-12-10T00:00:00Z",
                    }
                ],
                headers=headers,
            )
        if "/pulls/21/files" in url:
            return _make_response(
                url,
                [{"filename": "papers/PMC1234/PMC1234567/paper.yaml"}],
                headers=headers,
            )
        if "/issues/21/comments" in url:
            return _make_response(url, [], headers=headers)
        if "/actions/workflows/paper_gate.yml/runs" in url:
            return _make_response(url, {"workflow_runs": []}, headers=headers)
        if "/dispatches" in url:
            return _make_response(url, b"", status=204, headers=headers)
        return _make_response(url, {}, headers=headers)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.delenv("A4B_TELEMETRY_DEFER_SUMMARY", raising=False)

    # Pre snapshot
    pre_path = tmp_path / "pre.json"
    inproc_path = tmp_path / "inproc.json"
    env_path = tmp_path / "github_env.txt"
    assert (
        telemetry.main(
            [
                "snapshot",
                "--phase",
                "pre",
                "--job",
                "sweep",
                "--out",
                str(pre_path),
                "--inproc-out",
                str(inproc_path),
                "--github-env",
                str(env_path),
            ]
        )
        == 0
    )
    assert "A4B_TELEMETRY_DEFER_SUMMARY=1" in env_path.read_text(encoding="utf-8")

    # Run sweep CLI (stdout must remain pure JSON)
    monkeypatch.setenv("A4B_METRICS_OUT", str(inproc_path))
    monkeypatch.setenv("A4B_TELEMETRY_DEFER_SUMMARY", "1")
    summary_path = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))

    assert sweep.main(["--repo", "owner/repo"]) == 0
    sweep_stdout = json.loads(capsys.readouterr().out)
    assert sweep_stdout["inspected"] == 1
    assert len(sweep_stdout["dispatched"]) == 1
    assert not summary_path.exists()  # deferred to finalize

    # Finalize merges pre + inproc + post
    final_path = tmp_path / "rate_limit_metrics.json"
    assert (
        telemetry.main(
            [
                "finalize",
                "--job",
                "sweep",
                "--pre",
                str(pre_path),
                "--inproc",
                str(inproc_path),
                "--out",
                str(final_path),
            ]
        )
        == 0
    )
    final_metrics = json.loads(final_path.read_text(encoding="utf-8"))
    assert final_metrics["job"] == "sweep"
    assert final_metrics["api_calls"] == 10
    assert final_metrics["content_writes"] == 1
    assert final_metrics["rate_limit_used_delta"] == 10
    assert final_metrics["papers_count"] == 1
    assert final_metrics["per_paper"]["PR#21"] == {"api_calls": 3, "content_writes": 1}
    assert summary_path.is_file()

    # Pages in-progress counter + papers-count-file + extra-writes-file
    capsys.readouterr()
    pages_inproc = tmp_path / "pages_inproc.json"
    pages_out = tmp_path / "in_progress.json"
    assert cip.main(["--repo", "owner/repo", "--out", str(pages_out), "--metrics-out", str(pages_inproc)]) == 0
    cip_stdout = json.loads(capsys.readouterr().out)
    assert cip_stdout["status"] == "ok"
    meta_file = tmp_path / "map_release_meta.json"
    meta_file.write_text(json.dumps({"paper_count": 42}), encoding="utf-8")
    extra_writes = tmp_path / "extra_writes.txt"
    extra_writes.write_text("1\n1\n", encoding="utf-8")
    pages_final = tmp_path / "pages_rate_limit_metrics.json"
    assert (
        telemetry.main(
            [
                "finalize",
                "--job",
                "build",
                "--pre",
                str(pre_path),
                "--inproc",
                str(pages_inproc),
                "--papers-count-file",
                str(meta_file),
                "--extra-writes-file",
                str(extra_writes),
                "--out",
                str(pages_final),
                "--no-summary",
            ]
        )
        == 0
    )
    p_data = json.loads(pages_final.read_text(encoding="utf-8"))
    assert p_data["papers_count"] == 42
    assert p_data["api_calls"] == 1
    assert p_data["content_writes"] == 2

    assert seen_uas and all(ua == "Python-urllib/3" for ua in seen_uas)


def test_telemetry_fails_loudly_unless_allow_snapshot_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_urlopen(_req: urllib.request.Request, timeout: float | None = None):
        raise urllib.error.URLError("simulated network error")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    with pytest.raises(telemetry.TelemetryError):
        telemetry.fetch_rate_limit_snapshot(token="tok")

    out_path = tmp_path / "pre.json"
    rc_fail = telemetry.main(["snapshot", "--phase", "pre", "--job", "gate", "--out", str(out_path)])
    assert rc_fail == 1
    assert not out_path.exists()

    rc_allow = telemetry.main(
        ["snapshot", "--phase", "pre", "--job", "gate", "--out", str(out_path), "--allow-snapshot-error"]
    )
    assert rc_allow == 0
    snap = json.loads(out_path.read_text(encoding="utf-8"))
    assert "error" in snap


def test_telemetry_cli_isolated_mode_and_generic_user_agent() -> None:
    clean_env = {"PATH": os.environ.get("PATH", "")}
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS_DIR / "_paper_gate" / "telemetry.py"), "--help"],
        capture_output=True,
        text=True,
        env=clean_env,
        cwd=str(REPO_ROOT),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert "snapshot" in proc.stdout and "finalize" in proc.stdout
    assert telemetry.USER_AGENT in ("Python-urllib/3", "Mozilla/5.0")


def test_workflows_instrumented_with_sha_pinned_upload_and_preserved_security() -> None:
    expected_workflows = {
        "paper_gate.yml": {"preflight", "pushbound", "gate", "report", "queue"},
        "paper_gate_sweep.yml": {"sweep"},
        "pages.yml": {
            "build-wheelhouse",
            "build",
            "deploy",
            "publish-map-release",
            "pack-site-bundle",
            "publish-site-bundle",
        },
    }
    for wf_name, expected_jobs in expected_workflows.items():
        raw = (WORKFLOWS_DIR / wf_name).read_text(encoding="utf-8")
        wf = yaml.safe_load(raw)
        assert wf["permissions"] == {}
        jobs = wf["jobs"]
        assert set(jobs) == expected_jobs, f"{wf_name}: unexpected jobs {set(jobs)}"
        if wf_name != "pages.yml":
            assert "secrets." not in raw, f"{wf_name}: unexpected secrets.* reference"

        for job_name, job in jobs.items():
            assert "permissions" in job, f"{wf_name}:{job_name}: missing job permissions"
            steps = job["steps"]
            for step in steps:
                if "uses" in step:
                    assert SHA_PIN_RE.fullmatch(step["uses"]), f"{wf_name}:{job_name}: unpinned {step['uses']}"
                if "run" in step:
                    assert "${{" not in step["run"], f"{wf_name}:{job_name}: raw expression in run block"

            upload_steps = [
                s
                for s in steps
                if s.get("uses") == UPLOAD_ARTIFACT_SHA
                and str((s.get("with") or {}).get("path") or "") == "_rate_limit/rate_limit_metrics.json"
            ]
            assert len(upload_steps) == 1, f"{wf_name}:{job_name}: expected rate_limit_metrics.json upload step"
            assert upload_steps[0].get("if") == "always()"
            assert upload_steps[0].get("continue-on-error") is True
            assert (upload_steps[0].get("with") or {}).get("name") == f"rate-limit-metrics-{job_name}"

            pre_steps = [s for s in steps if "Snapshot GitHub API rate limit (pre)" in str(s.get("name") or "")]
            fin_steps = [s for s in steps if "Finalize GitHub API rate-limit telemetry" in str(s.get("name") or "")]
            assert len(pre_steps) == 1, f"{wf_name}:{job_name}: missing pre snapshot step"
            assert pre_steps[0].get("continue-on-error") is True
            assert len(fin_steps) == 1, f"{wf_name}:{job_name}: missing finalize step"
            assert fin_steps[0].get("if") == "always()"
            assert fin_steps[0].get("continue-on-error") is True


def test_telemetry_http_exception_and_loader_errors_isolated_with_allow_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom_incomplete(_req: urllib.request.Request, timeout: float | None = None):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(urllib.request, "urlopen", boom_incomplete)
    with pytest.raises(telemetry.TelemetryError):
        telemetry.fetch_rate_limit_snapshot(token="tok")

    pre_path = tmp_path / "pre.json"
    out_path = tmp_path / "metrics.json"
    assert telemetry.main(["snapshot", "--phase", "pre", "--job", "gate", "--out", str(pre_path), "--allow-snapshot-error"]) == 0
    assert "error" in json.loads(pre_path.read_text(encoding="utf-8"))
    assert telemetry.main(["finalize", "--job", "gate", "--out", str(out_path), "--no-summary", "--allow-snapshot-error"]) == 0
    fin_data = json.loads(out_path.read_text(encoding="utf-8"))
    assert fin_data["status"] == "partial"

    class _BadReadHTTPError(urllib.error.HTTPError):
        def read(self, amt: int = -1) -> bytes:
            raise http.client.BadStatusLine("HTTP/1.1")

    def boom_http_err(req: urllib.request.Request, timeout: float | None = None):
        raise _BadReadHTTPError(req.full_url, 502, "Bad Gateway", email.message.Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", boom_http_err)
    with pytest.raises(telemetry.TelemetryError, match="HTTP 502"):
        telemetry.fetch_rate_limit_snapshot(token="tok")

    # Malformed pre/inproc/papers-count/extra-writes files fail loudly without flag and isolate with flag
    bad_pre = tmp_path / "bad_pre.json"
    bad_inproc = tmp_path / "bad_inproc.json"
    bad_papers = tmp_path / "bad_papers.json"
    bad_extra = tmp_path / "bad_extra.txt"
    bad_pre.write_text("{not json", encoding="utf-8")
    bad_inproc.write_text("[]", encoding="utf-8")
    bad_papers.write_text(json.dumps({"other": 1}), encoding="utf-8")
    bad_extra.write_text("not-an-int\n", encoding="utf-8")

    def ok_urlopen(req: urllib.request.Request, timeout: float | None = None):
        return _make_response(req.full_url, {"resources": {"core": {"used": 1, "remaining": 4999, "limit": 5000, "reset": 100}}})

    monkeypatch.setattr(urllib.request, "urlopen", ok_urlopen)
    assert telemetry.main(["finalize", "--job", "gate", "--pre", str(bad_pre), "--out", str(out_path), "--no-summary"]) == 1
    assert telemetry.main(
        [
            "finalize",
            "--job",
            "gate",
            "--pre",
            str(bad_pre),
            "--inproc",
            str(bad_inproc),
            "--papers-count-file",
            str(bad_papers),
            "--extra-writes-file",
            str(bad_extra),
            "--out",
            str(out_path),
            "--no-summary",
            "--allow-snapshot-error",
        ]
    ) == 0
    partial = json.loads(out_path.read_text(encoding="utf-8"))
    assert partial["status"] == "partial"
    assert len(partial["snapshot_errors"]) == 4


def test_metrics_flush_error_never_overrides_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_dir = tmp_path / "is_a_dir"
    bad_dir.mkdir()
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("A4B_METRICS_OUT", raising=False)
    monkeypatch.delenv("A4B_TELEMETRY_DEFER_SUMMARY", raising=False)

    # Direct flush_tracker_outputs warns on stderr without raising
    tracker = telemetry.RateLimitTracker(job_name="gate")
    res = telemetry.flush_tracker_outputs(tracker, metrics_out=bad_dir, summary_path=bad_dir)
    assert res["job"] == "gate"
    assert "warning" in capsys.readouterr().err.lower()

    # ci_paper_gate.main passing check returns 0 even when --metrics-out is a directory
    monkeypatch.setattr(gate, "run_check", lambda *a, **k: {"verdict": "merge"})
    monkeypatch.setattr(gate, "write_github_output", lambda *a, **k: None)
    assert gate.main(["check", "--repo", "owner/repo", "--pr", "1", "--event", "pull_request_target", "--metrics-out", str(bad_dir)]) == 0

    # sweep_paper_gate.main and count_in_progress_prs.main also preserve exit code 0
    def ok_urlopen(req: urllib.request.Request, timeout: float | None = None):
        return _make_response(req.full_url, [])

    monkeypatch.setattr(urllib.request, "urlopen", ok_urlopen)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    assert sweep.main(["--repo", "owner/repo", "--metrics-out", str(bad_dir)]) == 0
    assert cip.main(["--repo", "owner/repo", "--out", str(tmp_path / "in_progress.json"), "--metrics-out", str(bad_dir)]) == 0
    capsys.readouterr()


def test_telemetry_edge_guards_validation_and_rekeying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Job name validation rejects unsafe/special chars
    for bad_name in ("", "bad/job", "bad job", "a\nb", "x" * 65):
        with pytest.raises(telemetry.TelemetryError):
            telemetry.RateLimitTracker(job_name=bad_name)

    # Negative ints in header/snapshot payloads are rejected as None
    neg_delta = telemetry.compute_rate_limit_delta({"used": -5}, {"used": 10})
    assert neg_delta["used_before"] is None
    assert neg_delta["rate_limit_used_delta"] == 0

    # Wraparound via reset advancing alone (even when used increases and remaining decreases)
    reset_only = telemetry.compute_rate_limit_delta(
        {"used": 5, "remaining": 4995, "reset": 100},
        {"used": 10, "remaining": 4990, "reset": 3700},
    )
    assert reset_only["reset_wraparound"] is True
    assert reset_only["rate_limit_used_delta"] == 10

    # Wraparound via used dropping alone (without reset advancing or remaining increasing)
    used_drop_only = telemetry.compute_rate_limit_delta(
        {"used": 20, "reset": 100},
        {"used": 5, "reset": 100},
    )
    assert used_drop_only["reset_wraparound"] is True
    assert used_drop_only["rate_limit_used_delta"] == 5

    # Prefer used_delta over remaining_delta when both exist and differ
    prefer_used = telemetry.compute_rate_limit_delta(
        {"used": 10, "remaining": 100},
        {"used": 20, "remaining": 95},
    )
    assert prefer_used["reset_wraparound"] is False
    assert prefer_used["rate_limit_used_delta"] == 10

    # GITHUB_ENV injection guards reject newline, CR, and heredoc marker
    env_file = tmp_path / "gh_env.txt"
    for unsafe_val in ("a\nb", "a\rb", "a<<EOF"):
        with pytest.raises(telemetry.TelemetryError):
            telemetry._write_github_env(env_file, {"KEY": unsafe_val})

    # Invalid extra writes lines raise TelemetryError
    bad_extra = tmp_path / "extra.txt"
    bad_extra.write_text("1\nnot_a_number\n", encoding="utf-8")
    with pytest.raises(telemetry.TelemetryError):
        telemetry._read_extra_writes_file(bad_extra)
    bad_extra.write_text("-2\n", encoding="utf-8")
    with pytest.raises(telemetry.TelemetryError):
        telemetry._read_extra_writes_file(bad_extra)

    # GitHubAPI.request records HTTPError responses against tracker and paper context
    def err_urlopen(req: urllib.request.Request, timeout: float | None = None):
        hdrs = email.message.Message()
        hdrs["X-RateLimit-Resource"] = "core"
        hdrs["X-RateLimit-Used"] = "12"
        hdrs["X-RateLimit-Remaining"] = "4988"
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs, io.BytesIO(b"missing"))

    monkeypatch.setattr(urllib.request, "urlopen", err_urlopen)
    api = gate.GitHubAPI("owner/repo", token="tok")
    api.set_paper_context("PMC1234567")
    with pytest.raises(gate.GitHubHTTPError):
        api.get_pr(99)
    assert api.tracker.api_calls == 1
    assert api.tracker.status_codes == {"404": 1}
    assert api.tracker.per_paper["PMC1234567"] == {"api_calls": 1, "content_writes": 0}

    # run_check rekeys PR#n to cls.pmcid once files are classified
    def check_urlopen(req: urllib.request.Request, timeout: float | None = None):
        url = req.full_url
        if url.endswith("/pulls/15"):
            return _make_response(
                url,
                {
                    "number": 15,
                    "state": "open",
                    "draft": False,
                    "base": {"ref": "main"},
                    "head": {"sha": SHA_1},
                    "user": {"id": 1, "login": "alice", "type": "User"},
                    "commits": 1,
                    "changed_files": 1,
                    "body": "Paper: PMC1234567\n",
                },
            )
        if "/pulls/15/files" in url:
            return _make_response(
                url,
                [
                    {"filename": "papers/PMC1234/PMC1234567/paper.yaml", "status": "removed", "sha": SHA_2},
                ],
            )
        return _make_response(url, {})

    monkeypatch.setattr(urllib.request, "urlopen", check_urlopen)
    check_api = gate.GitHubAPI("owner/repo", token="tok")
    check_out = gate.run_check(check_api, tmp_path, 15, "pull_request_target")
    assert check_out is not None
    assert "PR#15" not in check_api.tracker.per_paper
    assert check_api.tracker.per_paper["PMC1234567"]["api_calls"] == 2
    assert check_api.tracker.papers_count == 1

    # run_sweep sets tracker.papers_count to open non-draft PR count even when cached PRs make no per_paper calls
    def sweep_urlopen(req: urllib.request.Request, timeout: float | None = None):
        url = req.full_url
        if "/pulls?" in url:
            return _make_response(
                url,
                [
                    {
                        "number": 31,
                        "state": "open",
                        "draft": False,
                        "base": {"ref": "main"},
                        "head": {"sha": SHA_1},
                        "user": {"id": 1, "login": "alice", "type": "User"},
                        "body": "Paper: PMC1111111\n",
                    },
                    {
                        "number": 32,
                        "state": "open",
                        "draft": False,
                        "base": {"ref": "main"},
                        "head": {"sha": SHA_2},
                        "user": {"id": 2, "login": "bob", "type": "User"},
                        "body": "Paper: PMC2222222\n",
                    },
                ],
            )
        if "/issues/" in url and "/comments" in url:
            return _make_response(url, [])
        if "/pulls/32/files" in url:
            return _make_response(url, [{"filename": "README.md"}])
        return _make_response(url, {})

    monkeypatch.setattr(urllib.request, "urlopen", sweep_urlopen)
    sweep_api = sweep.SweepGitHubAPI("owner/repo", token="tok")
    cached_state = {
        "version": 1,
        "prs": {
            "31": {
                "head_sha": SHA_1,
                "body_hash": sweep.compute_body_hash("Paper: PMC1111111\n"),
                "labels": [],
                "outcome": "up_to_date",
            }
        },
    }
    sweep.run_sweep(sweep_api, dry_run=True, state=cached_state)
    assert sweep_api.tracker.papers_count == 2
    assert list(sweep_api.tracker.per_paper) == ["PR#32"]
