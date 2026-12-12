"""KAN-187: trusted paper gate workflow, ci_paper_gate.py, licence verification, and pages dispatch tests.

All tests run 100% offline using mocked GitHub API clients and local bare git repositories.
"""

from __future__ import annotations

import base64
import json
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

import ci_paper_gate as gate  # noqa: E402
from a4b import catalogue, paper_check_v02, paper_search, paper_text  # noqa: E402
from a4b.grounding import check_quote_grounding, normalize_text  # noqa: E402

PAPER_GATE_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate.yml"
PAGES_YML = REPO_ROOT / ".github" / "workflows" / "pages.yml"
CODEOWNERS = REPO_ROOT / ".github" / "CODEOWNERS"
APP_JS = REPO_ROOT / "web" / "assets" / "app.js"

PMCID = "PMC9876543"
SHARD = PMCID[:7]
FOLDER = f"papers/{SHARD}/{PMCID}"
SHA_A = "a" * 40
SHA_B = "b" * 40


pytestmark = pytest.mark.usefixtures("no_network")

# ---------------------------------------------------------------- helpers


from conftest import init_git_repo as _init_repo_with_main, run_git as _git


def _sample_yaml_blobs(
    pmcid: str = PMCID,
    contributor: str = "alice-bio",
    access_status: str = "open_access_reuse",
    licence: str = "CC-BY-4.0",
    schema_version: str = "0.4",
    pmid: str = "12345678",
    doi: str = "10.1234/example.2026",
    n_claims: int = 1,
    rests_on: str = "text",
) -> dict[str, bytes]:
    paper = (
        f'schema_version: "{schema_version}"\n'
        f'paper_id: "{pmcid}"\n'
        f'kind: research\n'
        f'pmcid: "{pmcid}"\n'
        f'pmid: "{pmid}"\n'
        f'doi: "{doi}"\n'
        f'title: "Synthetic fixture paper"\n'
        f'year: 2026\n'
        f'access_status: "{access_status}"\n'
        f'license: "{licence}"\n'
        f'provenance:\n'
        f'  contributor: "{contributor}"\n'
        f'  agent: "test-agent"\n'
        f'  model: "test-model"\n'
    ).encode("utf-8")
    experiments = f'schema_version: "{schema_version}"\nmodels: []\n'.encode("utf-8")
    claims_items = [
        {
            "claim_id": f"{pmcid}.c{i:03d}",
            "rests_on": rests_on,
            "locator": {"quote": "Synthetic grounded sentence in paper."}
            if access_status == "open_access_reuse"
            else {"sentence_sha256": "0" * 64, "short_anchor": "Synthetic grounded sentence"},
        }
        for i in range(1, n_claims + 1)
    ]
    claims = yaml.safe_dump({"schema_version": schema_version, "claims": claims_items, "citations": []}, sort_keys=False).encode(
        "utf-8"
    )
    return {"paper.yaml": paper, "experiments.yaml": experiments, "claims.yaml": claims}


def _make_bare_pr_remote(
    tmp_path: Path,
    base_repo: Path,
    pr_number: int,
    files_to_write: dict[str, bytes],
    *,
    symlinks: dict[str, str] | None = None,
    executables: set[str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Create a bare remote with refs/pull/<pr>/head and return (remote_url, head_sha, blob_shas)."""
    remote = tmp_path / f"remote_{pr_number}.git"
    work = tmp_path / f"work_{pr_number}"
    subprocess.run(["git", "clone", "-q", "--bare", str(base_repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(base_repo), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", f"pr-{pr_number}")
    for rel, content in files_to_write.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        if executables and rel in executables:
            p.chmod(0o755)
    for rel, target in (symlinks or {}).items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.symlink_to(target)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_number}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/{pr_number}/head")
    blob_shas: dict[str, str] = {}
    for rel in list(files_to_write) + list(symlinks or {}):
        blob_shas[rel] = _git(work, "rev-parse", f"HEAD:{rel}")
    return str(remote), head_sha, blob_shas


class FakeGitHubAPI(gate.GitHubAPI):
    """In-memory mock of GitHubAPI for offline testing."""

    def __init__(
        self,
        repo: str = "Harlan144/Agents4Bio",
        pr: dict[str, Any] | None = None,
        files: list[dict[str, Any]] | None = None,
        comments: dict[int, dict[str, Any]] | None = None,
        commit_pulls: dict[str, list[dict[str, Any]]] | None = None,
        labels: list[str] | None = None,
        commits_by_sha: dict[str, dict[str, Any]] | None = None,
        fail_pages_dispatch: bool = False,
        preserve_missing_commits: bool = False,
    ) -> None:
        super().__init__(repo, token="fake-token")
        self.pr = dict(pr or {})
        if self.pr and not preserve_missing_commits and "commits" not in self.pr:
            self.pr["commits"] = 1
        self.files = files or []
        self.comments_by_id = dict(comments or {})
        self.issue_comments: list[dict[str, Any]] = list(self.comments_by_id.values())
        self.commit_pulls = dict(commit_pulls or {})
        self.labels = list(labels or [])
        self.commits_by_sha = dict(commits_by_sha or {})
        self.fail_pages_dispatch = fail_pages_dispatch
        self.merged_calls: list[dict[str, Any]] = []
        self.dispatched_refs: list[str] = []

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return self.pr

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        return list(self.files)

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        return self.comments_by_id[comment_id]

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return list(self.commit_pulls.get(commit_sha, []))

    def get_commit(self, commit_sha: str) -> dict[str, Any]:
        if commit_sha in self.commits_by_sha:
            return self.commits_by_sha[commit_sha]
        return {"sha": commit_sha, "parents": [], "files": list(self.files)}

    def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
        self.merged_calls.append({"pr": pr_number, "sha": sha, "title": title, "message": message})
        return {"merged": True, "sha": "f" * 40}

    def dispatch_pages(self, ref: str = "main") -> None:
        if self.fail_pages_dispatch:
            raise gate.GateError("simulated Pages dispatch failure")
        self.dispatched_refs.append(ref)

    def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
        pass

    def list_issue_labels(self, pr_number: int) -> list[str]:
        return list(self.labels)

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        for lb in labels:
            if lb not in self.labels:
                self.labels.append(lb)

    def remove_label(self, pr_number: int, label: str) -> None:
        if label in self.labels:
            self.labels.remove(label)

    def list_issue_comments(self, pr_number: int) -> list[dict[str, Any]]:
        return list(self.issue_comments)

    def create_comment(self, pr_number: int, body: str) -> dict[str, Any]:
        cid = max((c.get("id", 0) for c in self.issue_comments), default=100) + 1
        rec = {"id": cid, "user": {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": "github-actions[bot]", "type": "Bot"}, "body": body}
        self.issue_comments.append(rec)
        self.comments_by_id[cid] = rec
        return rec

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        for rec in self.issue_comments:
            if rec.get("id") == comment_id:
                rec["body"] = body
                return rec
        raise AssertionError(f"comment {comment_id} not found")

    def list_recent_workflow_runs(
        self,
        *,
        actor: str,
        event: str,
        since_iso: str,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        return list(getattr(self, "recent_workflow_runs", []))

    def list_recent_closed_prs(self, per_page: int = 100) -> list[dict[str, Any]]:
        return list(getattr(self, "recent_closed_prs", []))


def _fake_stage_ok(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
    docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
    return {"docs": docs, "check_paper": {"result": "passed"}}, []


# ---------------------------------------------------------------- 1. Workflow & CODEOWNERS lint


def test_paper_gate_workflow_security_invariants() -> None:
    raw = PAPER_GATE_YML.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    assert wf["permissions"] == {}
    assert "secrets." not in raw

    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"pull_request_target", "issue_comment", "workflow_dispatch"}
    assert set(triggers["pull_request_target"]["types"]) == {"opened", "synchronize", "reopened", "ready_for_review"}
    assert triggers["issue_comment"]["types"] == ["created"]
    assert "pr_number" in triggers["workflow_dispatch"]["inputs"]

    jobs = wf["jobs"]
    assert set(jobs) == {"preflight", "pushbound", "gate", "merge", "report", "queue"}
    assert jobs["preflight"]["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read"}
    assert jobs["preflight"]["concurrency"] == {
        "group": "paper-gate-preflight-${{ github.event.comment.user.id || github.run_id }}-${{ github.event.issue.number || github.run_id }}",
        "cancel-in-progress": True,
    }
    assert jobs["gate"]["needs"] == ["preflight", "pushbound"]
    push = jobs["pushbound"]
    assert push["if"] == (
        "github.event_name == 'pull_request_target' && github.event.sender.type != 'Bot' && "
        "!github.event.pull_request.draft"
    )
    assert push["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read"}
    assert push["concurrency"] == {
        "group": "paper-gate-push-${{ github.event.pull_request.user.id }}",
        "cancel-in-progress": False,
    }
    assert push["outputs"]["proceed"] == "${{ steps.pushbound.outputs.proceed }}"
    assert [str(s.get("uses", "")).split("@")[0] for s in push["steps"] if "uses" in s] == ["actions/checkout", "actions/upload-artifact"]
    push_run = next(s["run"] for s in push["steps"] if s.get("id") == "pushbound")
    assert push_run.startswith("python3 -I scripts/ci_paper_gate.py pushbound")
    assert '--actor "$ACTOR"' in push_run and "pip" not in json.dumps(push)
    assert next(s for s in push["steps"] if s.get("id") == "pushbound")["env"]["ACTOR"] == "${{ github.actor }}"
    gate_cond = " ".join(jobs["gate"]["if"].split())
    assert gate_cond == (
        "!cancelled() && "
        "(needs.preflight.result == 'skipped' || "
        "(needs.preflight.result == 'success' && needs.preflight.outputs.proceed == 'true')) && "
        "(needs.pushbound.result == 'skipped' || "
        "(needs.pushbound.result == 'success' && needs.pushbound.outputs.proceed == 'true')) && "
        "((github.event_name == 'pull_request_target' && github.event.sender.type != 'Bot' && "
        "!github.event.pull_request.draft) || "
        "(github.event_name == 'issue_comment' && github.event.issue.pull_request != null && "
        "github.event.comment.user.type != 'Bot' && "
        "contains(fromJSON('[\"OWNER\",\"MEMBER\",\"COLLABORATOR\",\"CONTRIBUTOR\"]'), github.event.comment.author_association) && "
        "startsWith(github.event.comment.body, 'a4b-approve ')) || "
        "github.event_name == 'workflow_dispatch')"
    )
    assert "needs.pushbound.result == 'skipped'" in gate_cond
    assert "needs.pushbound.result == 'success' && needs.pushbound.outputs.proceed == 'true'" in gate_cond
    merge_if = jobs["merge"]["if"]
    assert "!cancelled()" in merge_if
    assert "needs.gate.result == 'success'" in merge_if
    assert "needs.gate.outputs.verdict == 'merge'" in merge_if
    assert jobs["gate"]["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read"}
    assert "recompute" not in jobs
    assert jobs["merge"]["needs"] == "gate"
    assert "recompute" not in jobs["merge"]["if"]
    assert "recompute" not in raw
    assert jobs["merge"]["permissions"] == {"contents": "write", "pull-requests": "write", "actions": "write"}
    assert jobs["report"]["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert "!github.event.pull_request.draft" in jobs["gate"]["if"]
    assert "github.event.issue.pull_request != null" in jobs["gate"]["if"]
    assert "github.event.comment.user.type != 'Bot'" in jobs["gate"]["if"]
    assert "/approve" not in jobs["gate"]["if"]
    assert set(jobs["merge"]["concurrency"]) == {"group", "cancel-in-progress"}
    assert jobs["merge"]["concurrency"]["cancel-in-progress"] is False
    assert jobs["gate"]["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request_target' }}"
    assert "pages_dispatched" in (jobs["merge"].get("outputs") or {})
    assert "merge_detail" in (jobs["merge"].get("outputs") or {})

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    for jname, job in jobs.items():
        for step in job["steps"]:
            if "uses" in step:
                uses = step["uses"]
                assert sha_pin_re.fullmatch(uses), f"{jname}: unpinned action {uses!r}"
                if uses.startswith("actions/checkout@"):
                    step_with = step.get("with") or {}
                    assert step_with.get("persist-credentials") is False, f"{jname}: checkout must disable persist-credentials"
                    if jname in ("merge", "pushbound", "queue"):
                        assert step_with.get("ref") == "main"
                    else:
                        assert "ref" not in step_with, f"{jname}: checkout must not specify untrusted ref"
                if uses.startswith("actions/cache"):
                    assert uses.startswith("actions/cache/restore@"), f"{jname}: cache must be restore-only"
            if "run" in step:
                assert "${{" not in step["run"], f"{jname}: raw expression inside run block"
    assert "--refresh-main" in "\n".join(s.get("run", "") for s in jobs["merge"]["steps"])


def test_pages_workflow_pinned_and_guarded() -> None:
    raw = PAGES_YML.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"push", "workflow_dispatch", "schedule"}
    assert wf["permissions"] == {}
    for jname in ("build", "deploy"):
        assert wf["jobs"][jname]["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    for job in wf["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                assert sha_pin_re.fullmatch(step["uses"]), f"pages.yml unpinned action {step['uses']!r}"
    assert "fetch_open_targets_slice.py" not in raw
    assert "scripts/verify_ot_slice.py" in raw


def test_codeowners_covers_tooling_paths() -> None:
    text = CODEOWNERS.read_text(encoding="utf-8")
    for path in ("/src/", "/scripts/", "/schema/", "/registry/", "/.github/"):
        assert f"{path} @Harlan144" in text
    assert "/trusted_verifications/" not in text


def test_ci_workflow_main_push_concurrency_and_registry_cache() -> None:
    ci_raw = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_raw)
    triggers = ci.get("on") or ci.get(True)
    assert triggers["push"]["branches"] == ["main"]
    assert ci["concurrency"] == {
        "group": "ci-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }
    assert "registry/build/registry_v1.sqlite" in ci_raw
    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    for jname, job in ci["jobs"].items():
        for step in job["steps"]:
            if "uses" in step:
                assert sha_pin_re.fullmatch(step["uses"]), f"ci.yml {jname}: unpinned action {step['uses']!r}"


def test_app_js_restricts_agent_and_model_fields() -> None:
    js = APP_JS.read_text(encoding="utf-8")
    assert "[A-Za-z0-9._+-]{1,28}" in js


# ---------------------------------------------------------------- 2. Output validation & raw-byte scan


@pytest.mark.parametrize(
    "key,bad",
    [
        ("verdict", "merge\ninjected=1"),
        ("verdict", "approve"),
        ("checked_sha", "not-a-sha"),
        ("checked_sha", SHA_A + "\nfoo=bar"),
        ("pmcid", "PMC123\n<<EOF"),
        ("pmcid", "papers/PMC123"),
        ("summary_b64", "not valid base64!"),
        ("summary_b64", "A" * (gate.MAX_SUMMARY_B64_BYTES + 1)),
    ],
)
def test_output_validator_rejects_injection_and_bad_tokens(key: str, bad: str) -> None:
    with pytest.raises(gate.GateError):
        gate.validate_output_token(key, bad)


def test_scan_raw_bytes_and_grounding_invisible_chars() -> None:
    assert gate.scan_raw_bytes("paper.yaml", b"title: clean text\n") == []
    assert gate.scan_raw_bytes("paper.yaml", b"\xff\xfe")
    assert gate.scan_raw_bytes("paper.yaml", "bad\x00nul\n".encode("utf-8"))
    assert gate.scan_raw_bytes("paper.yaml", "bad\rcarriage\n".encode("utf-8"))
    assert gate.scan_raw_bytes("paper.yaml", "bad\u202ebidi\n".encode("utf-8"))
    assert gate.scan_raw_bytes("paper.yaml", "bad\u200bzwsp\n".encode("utf-8"))
    assert gate.scan_raw_bytes("paper.yaml", "bad\ue000pua\n".encode("utf-8"))
    assert gate.scan_raw_bytes("paper.yaml", "bad\ufe0fvs16\n".encode("utf-8"))
    assert gate.scan_raw_bytes("paper.yaml", "bad\U000e0100vs17\n".encode("utf-8"))

    # normalize_text drops U+00AD and U+200B so a clean quote matches paper text containing them
    assert normalize_text("auto\u00adimmune dis\u200bease") == "autoimmune disease"
    assert check_quote_grounding("autoimmune disease in patients", "Study of auto\u00adimmune dis\u200bease in patients.")


# ---------------------------------------------------------------- 3. Classification & limits


def test_classify_pr_files_covers_all_cases(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    # Tooling only
    res = gate.classify_pr_files([{"filename": "src/a4b/cli.py", "status": "modified"}], 1, repo)
    assert res.kind == "tooling"

    # >100 files mixing .github/ and papers/ -> fail, NEVER tooling (fork case 15)
    mixed = [{"filename": f".github/f{i}.txt", "status": "added"} for i in range(105)]
    mixed.append({"filename": f"{FOLDER}/paper.yaml", "status": "added"})
    res_mix = gate.classify_pr_files(mixed, len(mixed), repo)
    assert res_mix.kind == "fail"

    # links.yaml refused
    res_links = gate.classify_pr_files(
        [
            {"filename": f"{FOLDER}/paper.yaml", "status": "added"},
            {"filename": f"{FOLDER}/experiments.yaml", "status": "added"},
            {"filename": f"{FOLDER}/claims.yaml", "status": "added"},
            {"filename": f"{FOLDER}/links.yaml", "status": "added"},
        ],
        4,
        repo,
    )
    assert res_links.kind == "fail"

    # Deletion -> flag (needs-owner)
    res_del = gate.classify_pr_files([{"filename": f"{FOLDER}/claims.yaml", "status": "removed"}], 1, repo)
    assert res_del.kind == "flag"

    # Rename -> flag (needs-owner)
    res_ren = gate.classify_pr_files([{"filename": f"{FOLDER}/claims.yaml", "status": "renamed"}], 1, repo)
    assert res_ren.kind == "flag"


def test_soft_limits_400kb_and_400_claims_owner_ruling() -> None:
    blobs_ok = {"paper.yaml": b"a" * 400_000, "experiments.yaml": b"b", "claims.yaml": b"c"}
    docs_ok = {
        "paper": {"kind": "research"},
        "experiments": {},
        "claims": {"claims": [{"rests_on": "text"}] * 400, "citations": [{}] * 250},
    }
    assert gate.check_soft_limits(blobs_ok, docs_ok) == []

    blobs_big = {**blobs_ok, "claims.yaml": b"c" * 400_001}
    assert any("400000" in r for r in gate.check_soft_limits(blobs_big, docs_ok))

    docs_401 = {**docs_ok, "claims": {"claims": [{"rests_on": "text"}] * 401, "citations": []}}
    assert any("400-claim" in r for r in gate.check_soft_limits(blobs_ok, docs_401))

    docs_no_text = {**docs_ok, "claims": {"claims": [{"rests_on": "figure"}], "citations": []}}
    assert gate.check_soft_limits(blobs_ok, docs_no_text) == []

    docs_long_str = {**docs_ok, "paper": {"kind": "research", "note": "x" * 2001}}
    assert any("2000-char" in r for r in gate.check_soft_limits(blobs_ok, docs_long_str))


# ---------------------------------------------------------------- 4. Bare fetch & tree modes


def test_bare_fetch_refuses_symlink_executable_and_oversized_blob(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "main_repo")
    blobs = _sample_yaml_blobs()

    # Symlink in claims.yaml -> refused
    remote_sym, sha_sym, shas_sym = _make_bare_pr_remote(
        tmp_path,
        repo,
        10,
        {f"{FOLDER}/paper.yaml": blobs["paper.yaml"], f"{FOLDER}/experiments.yaml": blobs["experiments.yaml"]},
        symlinks={f"{FOLDER}/claims.yaml": "/etc/passwd"},
    )
    files_sym = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_sym.items()]
    cls_sym = gate.classify_pr_files(files_sym, 3, repo)
    got, probs = gate.fetch_and_verify_blobs(remote_sym, 10, sha_sym, cls_sym, repo, allow_local_remote=True)
    assert got is None and any("100644" in p for p in probs)

    # Executable bit 100755 -> refused
    remote_exe, sha_exe, shas_exe = _make_bare_pr_remote(
        tmp_path,
        repo,
        11,
        {f"{FOLDER}/{k}": v for k, v in blobs.items()},
        executables={f"{FOLDER}/paper.yaml"},
    )
    files_exe = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_exe.items()]
    cls_exe = gate.classify_pr_files(files_exe, 3, repo)
    got, probs = gate.fetch_and_verify_blobs(remote_exe, 11, sha_exe, cls_exe, repo, allow_local_remote=True)
    assert got is None and any("100644" in p for p in probs)

    # >1 MB blob -> omitted by blob:limit=1m or exceeds cap -> refused
    big_blobs = {**blobs, "claims.yaml": b"x" * (gate.MAX_FETCH_BLOB_BYTES + 100)}
    remote_big, sha_big, shas_big = _make_bare_pr_remote(
        tmp_path, repo, 12, {f"{FOLDER}/{k}": v for k, v in big_blobs.items()}
    )
    files_big = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_big.items()]
    cls_big = gate.classify_pr_files(files_big, 3, repo)
    got, probs = gate.fetch_and_verify_blobs(remote_big, 12, sha_big, cls_big, repo, allow_local_remote=True)
    assert got is None and any("1048576" in p or "size" in p for p in probs)


# ---------------------------------------------------------------- 5. Europe PMC licence verification (§3.2, B1)


def test_verify_epmc_licence_table_and_xml_veto() -> None:
    oa_ccby = {"access_status": "open_access_reuse", "license": "CC-BY-4.0"}
    oa_cc0 = {"access_status": "open_access_reuse", "license": "CC0-1.0"}
    free_entry = {"access_status": "free_to_read_no_reuse", "license": "CC-BY-NC-ND-4.0"}

    # Clean matches
    assert paper_check_v02.verify_epmc_licence(oa_ccby, "cc by", ["https://creativecommons.org/licenses/by/4.0/"]) == []
    assert paper_check_v02.verify_epmc_licence(oa_cc0, "cc0", ["https://creativecommons.org/publicdomain/zero/1.0/"]) == []

    # Spoofed open_access_reuse on CC BY-SA, CC BY-NC-ND, or absent licence -> refused
    for epmc_lic in ("cc by-sa", "cc by-nc-nd", "cc by-nc", None):
        probs = paper_check_v02.verify_epmc_licence(oa_ccby, epmc_lic, [])
        assert probs and "free_to_read_no_reuse" in probs[0]

    # XML CC_URL veto overrides permissive Europe PMC field
    probs_veto = paper_check_v02.verify_epmc_licence(
        oa_ccby, "cc by", ["https://creativecommons.org/licenses/by-sa/4.0/"]
    )
    assert probs_veto and "non-reuse Creative Commons URL" in probs_veto[0]

    # Family mismatch (Europe PMC says CC0, entry says CC BY)
    probs_fam = paper_check_v02.verify_epmc_licence(oa_ccby, "cc0", [])
    assert probs_fam and "does not match" in probs_fam[0]

    # free_to_read_no_reuse passes on restricted, CC BY-SA, or absent licence
    for epmc_lic in ("cc by-sa", "cc by-nc-nd", None):
        assert paper_check_v02.verify_epmc_licence(free_entry, epmc_lic, ["https://creativecommons.org/licenses/by-nc/4.0/"]) == []


def test_article_cc_urls_extracts_permissions_urls() -> None:
    xml_bytes = (
        b"<article><front><article-meta><permissions>"
        b'<license xlink:href="https://creativecommons.org/licenses/by-nc-nd/4.0/" '
        b'xmlns:xlink="http://www.w3.org/1999/xlink"><license-p>CC BY-NC-ND</license-p></license>'
        b"</permissions></article-meta></front><body><p>Body mentions https://creativecommons.org/licenses/by/4.0/</p></body></article>"
    )
    urls = paper_text.article_cc_urls(xml_bytes)
    assert urls == ["https://creativecommons.org/licenses/by-nc-nd/4.0/"]


def test_fetch_epmc_licence_failure_is_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: str) -> bytes:
        raise OSError("Europe PMC unreachable")

    monkeypatch.setattr(catalogue, "http_get", boom)
    with pytest.raises(paper_search.SearchError):
        paper_search.fetch_epmc_licence("PMC1234567")


# ---------------------------------------------------------------- 6. End-to-end gate, merge, edit, suggestion, approval, report


@pytest.mark.parametrize("access_status,licence", [("open_access_reuse", "CC-BY-4.0"), ("free_to_read_no_reuse", "CC-BY-NC-ND-4.0")])
def test_new_entry_auto_merges_for_both_oa_and_free_to_read(tmp_path: Path, access_status: str, licence: str) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _sample_yaml_blobs(contributor="alice-bio", access_status=access_status, licence=licence)
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 42, {f"{FOLDER}/{k}": v for k, v in blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 42,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": 3,
        "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    out = gate.run_check(
        api, repo, 42, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "merge" and out["pmcid"] == PMCID

    m_out = gate.run_merge(
        api, repo, 42, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True,
    )
    assert m_out == {"merged": "true", "pages_dispatched": "true"}
    assert len(api.merged_calls) == 1
    assert api.merged_calls[0]["title"] == f"Add paper {PMCID} (#42)"
    assert api.dispatched_refs == ["main"]

    gate.run_report(api, 42, out["verdict"], head_sha, PMCID, out["summary_b64"], merge_result="success")
    assert api.labels == ["checked"]
    assert len(api.issue_comments) == 1 and gate.STICKY_MARKER in api.issue_comments[0]["body"]


def test_draft_stale_contributor_mismatch_and_format_01_handled(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _sample_yaml_blobs(contributor="someone-else")
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 50, {f"{FOLDER}/{k}": v for k, v in blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]

    # Draft PR -> exits quietly (None)
    pr_draft = {
        "number": 50, "state": "open", "draft": True, "base": {"ref": "main"},
        "head": {"sha": head_sha}, "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3,
    }
    assert gate.run_check(FakeGitHubAPI(pr=pr_draft, files=files), repo, 50, "pull_request_target") is None

    # Contributor mismatch -> fail
    pr_bad_contrib = {**pr_draft, "draft": False, "body": f"Paper: {PMCID}\nBlocked: no\n"}
    out = gate.run_check(
        FakeGitHubAPI(pr=pr_bad_contrib, files=files), repo, 50, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "fail"

    # Format 0.1 -> fail
    blobs_01 = _sample_yaml_blobs(contributor="alice-bio", schema_version="0.1")
    r01, sha01, shas01 = _make_bare_pr_remote(tmp_path, repo, 51, {f"{FOLDER}/{k}": v for k, v in blobs_01.items()})
    files01 = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas01.items()]
    pr01 = {**pr_bad_contrib, "number": 51, "head": {"sha": sha01}}
    out01 = gate.run_check(
        FakeGitHubAPI(pr=pr01, files=files01), repo, 51, "pull_request_target",
        expected_sha=sha01, remote_url=r01, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out01 is not None and out01["verdict"] == "fail"


def test_own_edit_and_suggestion_approval_lifecycle(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    orig_blobs = _sample_yaml_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in orig_blobs.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add paper {PMCID} (#1)")
    add_commit = _git(repo, "rev-parse", "HEAD")

    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }

    # 1. Own edit by alice-bio (user.id 1001) -> auto-merges
    edited_claims = orig_blobs["claims.yaml"] + b"# minor note\n"
    r_own, sha_own, shas_own = _make_bare_pr_remote(tmp_path, repo, 60, {f"{FOLDER}/claims.yaml": edited_claims})
    files_own = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas_own[f"{FOLDER}/claims.yaml"]}]
    pr_own = {
        "number": 60, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_own},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n",
    }
    api_own = FakeGitHubAPI(pr=pr_own, files=files_own, commit_pulls=commit_pulls)
    out_own = gate.run_check(
        api_own, repo, 60, "pull_request_target",
        expected_sha=sha_own, remote_url=r_own, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_own is not None and out_own["verdict"] == "merge"
    gate.run_merge(api_own, repo, 60, sha_own, "pull_request_target", remote_url=r_own, allow_local_remote=True)
    assert api_own.merged_calls[0]["title"] == f"Update paper {PMCID} (#60)"

    # 2. Suggestion by bob-bio (user.id 2002) -> verdict suggest
    r_sug, sha_sug, shas_sug = _make_bare_pr_remote(tmp_path, repo, 61, {f"{FOLDER}/claims.yaml": edited_claims})
    files_sug = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas_sug[f"{FOLDER}/claims.yaml"]}]
    pr_sug = {**pr_own, "number": 61, "head": {"sha": sha_sug}, "user": {"login": "bob-bio", "id": 2002}}
    api_sug = FakeGitHubAPI(pr=pr_sug, files=files_sug, commit_pulls=commit_pulls)
    out_sug = gate.run_check(
        api_sug, repo, 61, "pull_request_target",
        expected_sha=sha_sug, remote_url=r_sug, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_sug is not None and out_sug["verdict"] == "suggest"
    gate.run_report(api_sug, 61, "suggest", sha_sug, PMCID, out_sug["summary_b64"])
    assert api_sug.labels == ["suggestion"]
    assert f"a4b-approve {sha_sug}" in api_sug.issue_comments[0]["body"]

    # 3. Invalid approval comments (wrong user, edited comment, stale SHA) -> None (no label/comment change)
    bad_comments = {
        201: {"id": 201, "user": {"login": "bob-bio", "id": 2002}, "body": f"a4b-approve {sha_sug}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z"},
        202: {"id": 202, "user": {"login": "alice-bio", "id": 1001}, "body": f"a4b-approve {sha_sug}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:01:00Z"},
        203: {"id": 203, "user": {"login": "alice-bio", "id": 1001}, "body": f"a4b-approve {SHA_B}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z"},
    }
    api_bad = FakeGitHubAPI(pr=pr_sug, files=files_sug, comments=bad_comments, commit_pulls=commit_pulls)
    for cid in (201, 202, 203):
        assert gate.run_check(
            api_bad, repo, 61, "issue_comment",
            comment_id=cid, remote_url=r_sug, allow_local_remote=True, stage_runner=_fake_stage_ok,
        ) is None

    # 4. `/approve <sha>` is rejected (only `a4b-approve <sha>` is accepted); valid `a4b-approve <sha>` -> merge!
    slash_comment = {
        300: {"id": 300, "user": {"login": "alice-renamed", "id": 1001}, "body": f"/approve {sha_sug}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z"},
    }
    api_slash = FakeGitHubAPI(pr=pr_sug, files=files_sug, comments=slash_comment, commit_pulls=commit_pulls)
    assert gate.run_preflight(api_slash, 61, 300) is False

    good_comment = {
        301: {"id": 301, "user": {"login": "alice-renamed", "id": 1001}, "body": f"a4b-approve {sha_sug}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z"},
    }
    api_ok = FakeGitHubAPI(pr=pr_sug, files=files_sug, comments=good_comment, commit_pulls=commit_pulls)
    assert gate.run_preflight(api_ok, 61, 301) is True
    out_app = gate.run_check(
        api_ok, repo, 61, "issue_comment",
        comment_id=301, remote_url=r_sug, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_app is not None and out_app["verdict"] == "merge"
    gate.run_merge(api_ok, repo, 61, sha_sug, "issue_comment", comment_id=301, remote_url=r_sug, allow_local_remote=True)
    assert "approved suggestion" in api_ok.merged_calls[0]["title"]


def test_sticky_comment_renderer_neutralizes_fences_and_mentions() -> None:
    hostile = "```\n@everyone @Harlan144 ````` break out\n"
    body = gate.render_sticky_comment("fail", PMCID, SHA_A, {"mode": "new", "reasons": [hostile], "not_checked": True})
    assert body.startswith(gate.STICKY_MARKER)
    assert "``````text\n" in body
    assert "@everyone" not in body and "@Harlan144" not in body
    assert "`@`everyone" in body and "`@`Harlan144" in body
    assert "close and reopen" in body
    assert len(body) <= gate.MAX_COMMENT_CHARS


# ---------------------------------------------------------------- 7. Round 2 security attack regressions


def test_three_way_merge_bypass_on_same_file_is_refused_in_gate_and_merge(tmp_path: Path) -> None:
    """Blocking #1: PR A and PR B edit different hunks of claims.yaml from the same base; after A merges, B must fail."""
    repo = _init_repo_with_main(tmp_path / "repo")
    base_blobs = _sample_yaml_blobs(contributor="alice-bio")
    base_claims = b'schema_version: "0.4"\n# hunk-top\nclaims:\n  - claim_id: "PMC9876543.c001"\n    rests_on: "text"\n# hunk-bottom\ncitations: []\n'
    base_blobs["claims.yaml"] = base_claims
    (repo / FOLDER).mkdir(parents=True)
    for k, v in base_blobs.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add paper {PMCID} (#1)")
    add_commit = _git(repo, "rev-parse", "HEAD")

    # Branch PR B from base BEFORE PR A merges into main (edits bottom hunk)
    claims_b = base_claims.replace(b"# hunk-bottom", b"# hunk-bottom-B")
    r_b, sha_b, shas_b = _make_bare_pr_remote(tmp_path, repo, 72, {f"{FOLDER}/claims.yaml": claims_b})
    files_b = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas_b[f"{FOLDER}/claims.yaml"]}]

    # Now PR A merges into main (edits top hunk of the SAME file)
    claims_a = base_claims.replace(b"# hunk-top", b"# hunk-top-A")
    (repo / FOLDER / "claims.yaml").write_bytes(claims_a)
    _git(repo, "add", f"{FOLDER}/claims.yaml")
    _git(repo, "commit", "-qm", f"Update paper {PMCID} (#71)")

    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }
    pr_b = {
        "number": 72, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_b},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api_b = FakeGitHubAPI(pr=pr_b, files=files_b, commit_pulls=commit_pulls)

    # Gate on fresh main must refuse PR B
    out_b = gate.run_check(
        api_b, repo, 72, "pull_request_target",
        expected_sha=sha_b, remote_url=r_b, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_b is not None and out_b["verdict"] == "fail"
    summary_b = gate.decode_summary(out_b["summary_b64"])
    assert any("update your branch from main" in r for r in summary_b["reasons"])

    # Merge on fresh main must also refuse PR B
    with pytest.raises(gate.GateError, match="update your branch from main"):
        gate.run_merge(api_b, repo, 72, sha_b, "pull_request_target", remote_url=r_b, allow_local_remote=True)
    assert api_b.merged_calls == []


def test_stale_checkout_refreshes_main_before_merge_and_catches_race(tmp_path: Path) -> None:
    """Blocking #2: merge job started from stale GITHUB_SHA refreshes main from remote and refuses racing PR B."""
    origin_bare = tmp_path / "origin.git"
    seed = _init_repo_with_main(tmp_path / "seed")
    base_blobs = _sample_yaml_blobs(contributor="alice-bio")
    (seed / FOLDER).mkdir(parents=True)
    for k, v in base_blobs.items():
        (seed / FOLDER / k).write_bytes(v)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", f"Add paper {PMCID} (#1)")
    add_commit = _git(seed, "rev-parse", "HEAD")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin_bare)], check=True)

    # Stale checkout at event time (before PR A merges)
    stale_checkout = tmp_path / "stale_checkout"
    subprocess.run(["git", "clone", "-q", str(origin_bare), str(stale_checkout)], check=True)

    # PR B edits experiments.yaml off base
    work_b = tmp_path / "work_b"
    subprocess.run(["git", "clone", "-q", str(origin_bare), str(work_b)], check=True)
    _git(work_b, "config", "user.name", "Contributor")
    _git(work_b, "config", "user.email", "user@example.org")
    _git(work_b, "checkout", "-qb", "pr-80")
    (work_b / FOLDER / "experiments.yaml").write_bytes(base_blobs["experiments.yaml"] + b"# edit B\n")
    _git(work_b, "add", "-A")
    _git(work_b, "commit", "-qm", "PR 80")
    sha_b = _git(work_b, "rev-parse", "HEAD")
    exp_sha_b = _git(work_b, "rev-parse", f"HEAD:{FOLDER}/experiments.yaml")
    _git(work_b, "push", "-q", str(origin_bare), "HEAD:refs/pull/80/head")

    # Meanwhile PR A merges into origin's main (editing claims.yaml)
    (seed / FOLDER / "claims.yaml").write_bytes(base_blobs["claims.yaml"] + b"# edit A\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "PR 79 merged")
    _git(seed, "push", "-q", str(origin_bare), "HEAD:refs/heads/main")

    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }
    pr_b = {
        "number": 80, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_b},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    files_b = [{"filename": f"{FOLDER}/experiments.yaml", "status": "modified", "sha": exp_sha_b}]
    api_b = FakeGitHubAPI(pr=pr_b, files=files_b, commit_pulls=commit_pulls)

    # With refresh_main=True, stale_checkout fetches fresh origin/main and refuses PR B!
    with pytest.raises(gate.GateError, match="update your branch from main"):
        gate.run_merge(
            api_b, stale_checkout, 80, sha_b, "pull_request_target",
            remote_url=str(origin_bare), allow_local_remote=True, refresh_main=True,
        )
    assert api_b.merged_calls == []


def test_sticky_comment_ignores_attacker_spoofed_marker() -> None:
    """Finding #3: attacker comment containing STICKY_MARKER must not be hijacked/updated."""
    pr = {"number": 90, "state": "open", "head": {"sha": SHA_A}}
    attacker_comment = {
        "id": 5,
        "user": {"login": "mallory", "type": "User"},
        "body": f"{gate.STICKY_MARKER}\nfake prompt",
    }
    bot_comment = {
        "id": 9,
        "user": {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": "github-actions[bot]", "type": "Bot"},
        "body": f"{gate.STICKY_MARKER}\nold bot status",
    }
    api = FakeGitHubAPI(pr=pr, comments={5: attacker_comment, 9: bot_comment})
    summary_b64 = gate.encode_summary({"verdict": "fail", "mode": "new", "pmcid": PMCID, "reasons": ["bad quote"]})
    gate.run_report(api, 90, "fail", SHA_A, PMCID, summary_b64)
    assert api.comments_by_id[5]["body"] == f"{gate.STICKY_MARKER}\nfake prompt"
    assert "bad quote" in api.comments_by_id[9]["body"]


def test_extended_raw_byte_filter_and_parsed_duplicate_check(tmp_path: Path) -> None:
    """Findings #4 & #9: Zl/Zp/Cn/invisible fillers refused; parsed paper_doc catches YAML-typed duplicate pmid."""
    for ch in ("\u2028", "\u2029", "\u034f", "\u115f", "\u1160", "\u3164", "\uffa0", "\u2800", "\u0378"):
        assert gate.scan_raw_bytes("paper.yaml", f"title: a{ch}b\n".encode("utf-8")), f"missed U+{ord(ch):04X}"

    repo = _init_repo_with_main(tmp_path / "repo")
    existing = _sample_yaml_blobs(pmcid="PMC1111111", pmid="55555555", doi="10.1000/existing")
    (repo / "papers" / "PMC1111" / "PMC1111111").mkdir(parents=True)
    for k, v in existing.items():
        (repo / "papers" / "PMC1111" / "PMC1111111" / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "existing paper")

    # Flow-style / quoted key YAML that bypasses simple line regex is caught by parsed paper_doc in gate
    blobs = _sample_yaml_blobs(pmcid=PMCID, contributor="alice-bio", pmid="99999999", doi="10.1000/other")
    blobs["paper.yaml"] = (
        f'schema_version: "0.4"\npaper_id: "{PMCID}"\nkind: research\npmcid: "{PMCID}"\n'
        f'"pmid": !!str 55555555\ndoi: "10.1000/other"\ntitle: "Dup"\nyear: 2026\n'
        f'access_status: "open_access_reuse"\nlicense: "CC-BY-4.0"\n'
        f'provenance:\n  contributor: "alice-bio"\n'
    ).encode("utf-8")
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 91, {f"{FOLDER}/{k}": v for k, v in blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 91, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    out = gate.run_check(
        FakeGitHubAPI(pr=pr, files=files), repo, 91, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "fail"
    assert any("duplicate pmid 55555555" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])


def test_lookup_original_contributor_matches_merge_commit_sha(tmp_path: Path) -> None:
    """Finding #11: pick only the merged PR whose merge_commit_sha equals the adding commit."""
    repo = _init_repo_with_main(tmp_path / "repo")
    (repo / FOLDER).mkdir(parents=True)
    (repo / FOLDER / "paper.yaml").write_text("paper_id: PMC9876543\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add paper")
    add_sha = _git(repo, "rev-parse", "HEAD")

    api = FakeGitHubAPI(
        commit_pulls={
            add_sha: [
                {"number": 2, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": SHA_B, "user": {"id": 9999}},
                {"number": 3, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha, "user": {"id": 1001}},
            ]
        }
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == 1001


# ---------------------------------------------------------------- 8. Round 3 criss-cross & cached-list regressions


@pytest.mark.parametrize("kind", ["new", "edit"])
def test_crisscross_two_merge_bases_reverting_tooling_is_refused(tmp_path: Path, kind: str) -> None:
    """Round 3 Blocking: a criss-cross head with 2 merge bases that would revert scripts/tool.py is refused in gate & merge."""
    repo = _init_repo_with_main(tmp_path / f"repo_{kind}")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "tool.py").write_text("SECURITY_CHECK = False\n", encoding="utf-8")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    if kind == "edit":
        (repo / FOLDER).mkdir(parents=True)
        for k, v in blobs.items():
            (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base P0")
    add_commit = _git(repo, "rev-parse", "HEAD")

    # Side branch S sets SECURITY_CHECK = True
    _git(repo, "checkout", "-qb", "side-s")
    (repo / "scripts" / "tool.py").write_text("SECURITY_CHECK = True\n", encoding="utf-8")
    _git(repo, "add", "scripts/tool.py")
    _git(repo, "commit", "-qm", "enable security check (S)")
    s_sha = _git(repo, "rev-parse", "HEAD")

    # Main advances to P1, then merges S with --no-ff -> M = merge(P1, S)
    _git(repo, "checkout", "-q", "main")
    (repo / "README.md").write_text("# main advanced to P1\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "advance main (P1)")
    p1_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "merge", "--no-ff", "-qm", "Merge side-s into main", s_sha)

    # Attacker creates bare remote and builds criss-cross head = P1 + merge -s ours S + paper change
    remote = tmp_path / f"remote_{kind}.git"
    work = tmp_path / f"work_{kind}"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
    _git(work, "config", "user.name", "Attacker")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", "crisscross", p1_sha)
    _git(work, "merge", "-s", "ours", "-qm", "ours S", s_sha)

    if kind == "new":
        (work / FOLDER).mkdir(parents=True)
        for k, v in blobs.items():
            (work / FOLDER / k).write_bytes(v)
        changed_rels = [f"{FOLDER}/{k}" for k in gate.ENTRY_FILES]
        status = "added"
    else:
        (work / FOLDER / "claims.yaml").write_bytes(blobs["claims.yaml"] + b"# innocent edit\n")
        changed_rels = [f"{FOLDER}/claims.yaml"]
        status = "modified"
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "paper change on criss-cross head")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), "HEAD:refs/pull/95/head")

    # Fake GitHub API reports ONLY the paper file(s), as happens when GitHub diffs against P1
    files = [{"filename": rel, "status": status, "sha": _git(work, "rev-parse", f"HEAD:{rel}")} for rel in changed_rels]
    pr = {
        "number": 95, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": len(files), "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }
    api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=commit_pulls)

    out = gate.run_check(
        api, repo, 95, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "fail"
    assert any("more than one merge base" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])

    with pytest.raises(gate.GateError, match="more than one merge base"):
        gate.run_merge(api, repo, 95, head_sha, "pull_request_target", remote_url=str(remote), allow_local_remote=True)
    assert api.merged_calls == []


def test_single_merge_base_with_stale_api_file_list_is_refused(tmp_path: Path) -> None:
    """Case H: single merge base where git diff touches scripts/tool.py even though API file list omits it -> refused."""
    repo = _init_repo_with_main(tmp_path / "repo_h")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "tool.py").write_text("SECURITY_CHECK = False\n", encoding="utf-8")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in blobs.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base P1")
    add_commit = _git(repo, "rev-parse", "HEAD")

    # Branch S enables security check
    _git(repo, "checkout", "-qb", "branch-s")
    (repo / "scripts" / "tool.py").write_text("SECURITY_CHECK = True\n", encoding="utf-8")
    _git(repo, "add", "scripts/tool.py")
    _git(repo, "commit", "-qm", "S")
    s_sha = _git(repo, "rev-parse", "HEAD")

    # Attacker builds head = P1 + ours(S) + claims.yaml edit
    _git(repo, "checkout", "-qb", "attacker", add_commit)
    _git(repo, "merge", "-s", "ours", "-qm", "ours S", s_sha)
    (repo / FOLDER / "claims.yaml").write_bytes(blobs["claims.yaml"] + b"# edit\n")
    _git(repo, "add", f"{FOLDER}/claims.yaml")
    _git(repo, "commit", "-qm", "edit claims")
    head_sha = _git(repo, "rev-parse", "HEAD")
    claims_sha = _git(repo, "rev-parse", f"HEAD:{FOLDER}/claims.yaml")

    # Owner merges S into main -> now head and main share ONE merge base (S), and diff(S, head) touches scripts/tool.py
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-qm", "Merge S", s_sha)

    remote = tmp_path / "remote_h.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    _git(repo, "push", "-q", str(remote), f"{head_sha}:refs/pull/96/head")

    # Cached API file list still reports ONLY claims.yaml
    files = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": claims_sha}]
    pr = {
        "number": 96, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }
    api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=commit_pulls)

    out = gate.run_check(
        api, repo, 96, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "fail"
    assert any("disallowed path" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])

    with pytest.raises(gate.GateError, match="disallowed path"):
        gate.run_merge(api, repo, 96, head_sha, "pull_request_target", remote_url=str(remote), allow_local_remote=True)
    assert api.merged_calls == []


def test_edit_behind_main_with_unchanged_folder_still_merges(tmp_path: Path) -> None:
    """Positive control: an edit branched behind main whose paper folder did not change on main merges cleanly."""
    repo = _init_repo_with_main(tmp_path / "repo_pos")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in blobs.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add paper {PMCID}")
    add_commit = _git(repo, "rev-parse", "HEAD")

    # Branch PR off add_commit
    remote, head_sha, shas = _make_bare_pr_remote(
        tmp_path, repo, 97, {f"{FOLDER}/claims.yaml": blobs["claims.yaml"] + b"# clean edit\n"}
    )

    # Main advances on an unrelated file (README.md)
    (repo / "README.md").write_text("# unrelated main update\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "unrelated main change")

    files = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas[f"{FOLDER}/claims.yaml"]}]
    pr = {
        "number": 97, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }
    api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=commit_pulls)
    out = gate.run_check(
        api, repo, 97, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "merge"
    gate.run_merge(api, repo, 97, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert len(api.merged_calls) == 1


# ---------------------------------------------------------------- 9. Round 4 security & merge-job regressions


def test_extract_paper_ids_regex_is_linear_and_long_lines_are_refused(tmp_path: Path) -> None:
    """Round 4 Blocking: _YAML_SCALAR_RE is linear on blank-line padding and long lines; >1000-char lines are refused."""
    import time

    base_paper = _sample_yaml_blobs(contributor="alice-bio")["paper.yaml"].decode("utf-8")
    padded = base_paper.replace("provenance:", "\n" * 100_000 + "provenance:")
    spaced = "doi: a" + (" " * 20_000) + '"b"c\n' + base_paper

    t0 = time.monotonic()
    ids_pad = gate.extract_paper_ids_regex(padded)
    t_pad = time.monotonic() - t0
    assert t_pad < 0.5, f"blank-line padding took {t_pad:.2f}s"
    assert ids_pad["pmcid"] == PMCID and ids_pad["contributor"] == "alice-bio"

    t0 = time.monotonic()
    ids_sp = gate.extract_paper_ids_regex(spaced)
    t_sp = time.monotonic() - t0
    assert t_sp < 0.5, f"long spaced doi line took {t_sp:.2f}s"
    assert ids_sp["doi"] == "10.1234/example.2026"

    # Line over MAX_PAPER_YAML_LINE_CHARS is refused in both gate and merge
    repo = _init_repo_with_main(tmp_path / "repo_long")
    long_blobs = _sample_yaml_blobs(contributor="alice-bio")
    long_blobs["paper.yaml"] = (f"note: {'x' * (gate.MAX_PAPER_YAML_LINE_CHARS + 5)}\n").encode("utf-8") + long_blobs["paper.yaml"]
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 101, {f"{FOLDER}/{k}": v for k, v in long_blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 101, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    out = gate.run_check(
        api, repo, 101, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "fail"
    assert any("exceeds" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])
    with pytest.raises(gate.GateError, match="exceeds"):
        gate.run_merge(api, repo, 101, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []


def test_no_renames_catches_deleted_tooling_file_moved_into_new_entry(tmp_path: Path) -> None:
    """Round 4 #2: --no-renames is load-bearing; deleting scripts/tool.py with identical content to claims.yaml must fail."""
    repo = _init_repo_with_main(tmp_path / "repo_ren")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "tool.py").write_bytes(blobs["claims.yaml"])
    _git(repo, "add", "scripts/tool.py")
    _git(repo, "commit", "-qm", "add tool.py")

    remote = tmp_path / "remote_ren.git"
    work = tmp_path / "work_ren"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
    _git(work, "config", "user.name", "Attacker")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", "pr-102")
    (work / "scripts" / "tool.py").unlink()
    (work / FOLDER).mkdir(parents=True)
    for k, v in blobs.items():
        (work / FOLDER / k).write_bytes(v)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "rename tool.py into claims.yaml")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), "HEAD:refs/pull/102/head")

    files = [
        {"filename": f"{FOLDER}/{k}", "status": "added", "sha": _git(work, "rev-parse", f"HEAD:{FOLDER}/{k}")}
        for k in gate.ENTRY_FILES
    ]
    pr = {
        "number": 102, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files)
    out = gate.run_check(
        api, repo, 102, "pull_request_target",
        expected_sha=head_sha, remote_url=str(remote), allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out is not None and out["verdict"] == "fail"
    assert any("disallowed path" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])
    with pytest.raises(gate.GateError, match="disallowed path"):
        gate.run_merge(api, repo, 102, head_sha, "pull_request_target", remote_url=str(remote), allow_local_remote=True)
    assert api.merged_calls == []


def test_merge_pr_request_pins_squash_method_and_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kills mj_merge_method and mj_merge_without_sha by asserting the actual PUT body."""
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(self: gate.GitHubAPI, method: str, path: str, body: dict[str, Any] | None = None):
        recorded.append((method, path, body))
        return 200, {"merged": True, "sha": SHA_B}

    monkeypatch.setattr(gate.GitHubAPI, "request", fake_request)
    api = gate.GitHubAPI("Harlan144/Agents4Bio", token="tok")
    res = api.merge_pr(42, SHA_A, "Add paper PMC9876543 (#42)", "msg")
    assert res["merged"] is True
    assert len(recorded) == 1
    method, path, body = recorded[0]
    assert method == "PUT"
    assert path == "/repos/Harlan144/Agents4Bio/pulls/42/merge"
    assert body == {
        "merge_method": "squash",
        "sha": SHA_A,
        "commit_title": "Add paper PMC9876543 (#42)",
        "commit_message": "msg",
    }


def test_refresh_main_checkout_raises_gate_error_on_detach_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kills r3_detach_failure_silent."""
    repo = _init_repo_with_main(tmp_path / "repo_detach")
    real_git = gate._git

    def fake_git(cwd: Path, *args: str, **kwargs: Any):
        if args and args[0] == "checkout":
            return subprocess.CompletedProcess(["git", *args], returncode=1, stdout=b"", stderr=b"checkout failed")
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(gate, "_git", fake_git)
    with pytest.raises(gate.GateError, match="failed to detach main checkout"):
        gate.refresh_main_checkout(repo, str(repo), allow_local_remote=True)


def test_merge_job_rechecks_reject_all_invalid_states(tmp_path: Path) -> None:
    """Covers merge-job re-checks: head pin, FETCH_HEAD mismatch, draft, base, body, dup on main, contributors, approvals."""
    repo = _init_repo_with_main(tmp_path / "repo_mj")
    existing_blobs = _sample_yaml_blobs(pmcid="PMC1111111", contributor="alice-bio", pmid="77777777", doi="10.1234/existing")
    (repo / "papers" / "PMC1111" / "PMC1111111").mkdir(parents=True)
    for k, v in existing_blobs.items():
        (repo / "papers" / "PMC1111" / "PMC1111111" / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add existing paper")
    add_commit = _git(repo, "rev-parse", "HEAD")

    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }

    # New entry fixture
    new_blobs = _sample_yaml_blobs(pmcid=PMCID, contributor="alice-bio", pmid="88888888", doi="10.1234/new")
    r_new, sha_new, shas_new = _make_bare_pr_remote(tmp_path, repo, 110, {f"{FOLDER}/{k}": v for k, v in new_blobs.items()})
    files_new = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_new.items()]
    base_pr = {
        "number": 110, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha_new},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }

    # 1. mj_head_not_pinned
    with pytest.raises(gate.GateError, match="head SHA changed"):
        gate.run_merge(FakeGitHubAPI(pr=base_pr, files=files_new), repo, 110, SHA_B, "pull_request_target", remote_url=r_new, allow_local_remote=True)

    # 2. mj_draft_merges
    with pytest.raises(gate.GateError, match="draft"):
        gate.run_merge(FakeGitHubAPI(pr={**base_pr, "draft": True}, files=files_new), repo, 110, sha_new, "pull_request_target", remote_url=r_new, allow_local_remote=True)

    # 3. mj_other_base_merges
    with pytest.raises(gate.GateError, match="base branch is not main"):
        gate.run_merge(FakeGitHubAPI(pr={**base_pr, "base": {"ref": "dev"}}, files=files_new), repo, 110, sha_new, "pull_request_target", remote_url=r_new, allow_local_remote=True)

    # 4. mj_body_rules (omitting Blocked: is allowed; an active Blocked: reason fails)
    assert gate.check_body_rules(f"Paper: {PMCID}\n", PMCID) == []
    with pytest.raises(gate.GateError, match="body rules failed"):
        gate.run_merge(FakeGitHubAPI(pr={**base_pr, "body": f"Paper: {PMCID}\nBlocked: step 4 paywalled\n"}, files=files_new), repo, 110, sha_new, "pull_request_target", remote_url=r_new, allow_local_remote=True)

    # 5. mj_fetch_head_not_compared (remote ref points to sha_new, but PR/checked_sha claims SHA_A)
    with pytest.raises(gate.GateError, match="does not match expected head SHA"):
        gate.run_merge(FakeGitHubAPI(pr={**base_pr, "head": {"sha": SHA_A}}, files=files_new), repo, 110, SHA_A, "pull_request_target", remote_url=r_new, allow_local_remote=True)

    # 6. mj_duplicate_on_fresh_main
    dup_blobs = _sample_yaml_blobs(pmcid=PMCID, contributor="alice-bio", pmid="77777777", doi="10.1234/other")
    r_dup, sha_dup, shas_dup = _make_bare_pr_remote(tmp_path, repo, 111, {f"{FOLDER}/{k}": v for k, v in dup_blobs.items()})
    files_dup = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_dup.items()]
    pr_dup = {**base_pr, "number": 111, "head": {"sha": sha_dup}}
    with pytest.raises(gate.GateError, match="duplicate on fresh main"):
        gate.run_merge(FakeGitHubAPI(pr=pr_dup, files=files_dup), repo, 111, sha_dup, "pull_request_target", remote_url=r_dup, allow_local_remote=True)

    # 7. mj_new_contributor
    bad_contrib_blobs = _sample_yaml_blobs(pmcid=PMCID, contributor="someone-else", pmid="88888889", doi="10.1234/other2")
    r_nc, sha_nc, shas_nc = _make_bare_pr_remote(tmp_path, repo, 112, {f"{FOLDER}/{k}": v for k, v in bad_contrib_blobs.items()})
    files_nc = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas_nc.items()]
    pr_nc = {**base_pr, "number": 112, "head": {"sha": sha_nc}}
    with pytest.raises(gate.GateError, match="provenance.contributor does not match"):
        gate.run_merge(FakeGitHubAPI(pr=pr_nc, files=files_nc), repo, 112, sha_nc, "pull_request_target", remote_url=r_nc, allow_local_remote=True)

    # 8. mj_own_edit_contributor
    ex_folder = "papers/PMC1111/PMC1111111"
    altered_paper = existing_blobs["paper.yaml"].replace(b'"alice-bio"', b'"mallory"')
    r_oe, sha_oe, shas_oe = _make_bare_pr_remote(tmp_path, repo, 113, {f"{ex_folder}/paper.yaml": altered_paper})
    files_oe = [{"filename": f"{ex_folder}/paper.yaml", "status": "modified", "sha": shas_oe[f"{ex_folder}/paper.yaml"]}]
    pr_oe = {
        **base_pr, "number": 113, "head": {"sha": sha_oe}, "changed_files": 1,
        "body": "Paper: PMC1111111\nBlocked: no\n",
    }
    with pytest.raises(gate.GateError, match="own edit contributor does not match"):
        gate.run_merge(FakeGitHubAPI(pr=pr_oe, files=files_oe, commit_pulls=commit_pulls), repo, 113, sha_oe, "pull_request_target", remote_url=r_oe, allow_local_remote=True)

    # 9. mj_suggestion_changes_contributor
    pr_sug_alt = {**pr_oe, "user": {"login": "bob-bio", "id": 2002}}
    good_comment_oe = {
        501: {"id": 501, "user": {"login": "alice-bio", "id": 1001}, "body": f"a4b-approve {sha_oe}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z"},
    }
    with pytest.raises(gate.GateError, match="suggestion altered provenance.contributor"):
        gate.run_merge(
            FakeGitHubAPI(pr=pr_sug_alt, files=files_oe, comments=good_comment_oe, commit_pulls=commit_pulls),
            repo, 113, sha_oe, "issue_comment", comment_id=501, remote_url=r_oe, allow_local_remote=True,
        )

    # 10 & 11. mj_suggestion_without_comment and mj_any_commenter_approves
    r_sg, sha_sg, shas_sg = _make_bare_pr_remote(
        tmp_path, repo, 114, {f"{ex_folder}/claims.yaml": existing_blobs["claims.yaml"] + b"# suggestion\n"}
    )
    files_sg = [{"filename": f"{ex_folder}/claims.yaml", "status": "modified", "sha": shas_sg[f"{ex_folder}/claims.yaml"]}]
    pr_sg = {
        **base_pr, "number": 114, "head": {"sha": sha_sg}, "user": {"login": "bob-bio", "id": 2002},
        "changed_files": 1, "body": "Paper: PMC1111111\nBlocked: no\n",
    }
    with pytest.raises(gate.GateError, match="suggestion has no approval comment"):
        gate.run_merge(
            FakeGitHubAPI(pr=pr_sg, files=files_sg, commit_pulls=commit_pulls),
            repo, 114, sha_sg, "pull_request_target", remote_url=r_sg, allow_local_remote=True,
        )
    stranger_comment = {
        502: {"id": 502, "user": {"login": "charlie", "id": 3003}, "body": f"a4b-approve {sha_sg}",
              "created_at": "2026-12-04T12:00:00Z", "updated_at": "2026-12-04T12:00:00Z"},
    }
    with pytest.raises(gate.GateError, match="neither original contributor nor owner"):
        gate.run_merge(
            FakeGitHubAPI(pr=pr_sg, files=files_sg, comments=stranger_comment, commit_pulls=commit_pulls),
            repo, 114, sha_sg, "issue_comment", comment_id=502, remote_url=r_sg, allow_local_remote=True,
        )


def test_git_timeout_and_commit_cap_are_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """_git passes timeout=GIT_TIMEOUT_S and raises GateError on timeout; commit cap fails closed."""
    repo = _init_repo_with_main(tmp_path / "repo_to")

    seen_kwargs: dict[str, Any] = {}

    def capture_run(*args: Any, **kwargs: Any):
        seen_kwargs.clear()
        seen_kwargs.update(kwargs)
        return subprocess.CompletedProcess(args[0], 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", capture_run)
    gate._git(repo, "status")
    assert seen_kwargs.get("timeout") == gate.GIT_TIMEOUT_S
    assert seen_kwargs.get("env", {}).get("GIT_NO_LAZY_FETCH") == "1"

    def fake_run(*args: Any, **kwargs: Any):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 1))

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(gate.GateError, match="timed out"):
        gate._git(repo, "status", timeout=0.01)

    base_pr = {
        "number": 120, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": SHA_A},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3,
        "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    for bad_commits in (gate.MAX_PR_COMMITS + 1, None, "5", True, 0):
        pr_bad = {**base_pr, "commits": bad_commits}
        out = gate.run_check(FakeGitHubAPI(pr=pr_bad), repo, 120, "pull_request_target", expected_sha=SHA_A)
        assert out is not None and out["verdict"] == "fail"
        assert any("commit" in r for r in gate.decode_summary(out["summary_b64"])["reasons"])
        with pytest.raises(gate.GateError, match="commit"):
            gate.run_merge(FakeGitHubAPI(pr=pr_bad), repo, 120, SHA_A, "pull_request_target")

    # Missing `commits` key entirely also fails closed
    api_missing = FakeGitHubAPI(pr=base_pr, preserve_missing_commits=True)
    out_missing = gate.run_check(api_missing, repo, 120, "pull_request_target", expected_sha=SHA_A)
    assert out_missing is not None and out_missing["verdict"] == "fail"
    assert any("commit" in r for r in gate.decode_summary(out_missing["summary_b64"])["reasons"])
    with pytest.raises(gate.GateError, match="commit"):
        gate.run_merge(api_missing, repo, 120, SHA_A, "pull_request_target")


def test_ghost_account_is_treated_as_no_contributor_and_refused(tmp_path: Path) -> None:
    """Round 4 #5: GitHub's deleted-account ghost user (id 10137) is never treated as original contributor or valid author."""
    repo = _init_repo_with_main(tmp_path / "repo_ghost")
    blobs = _sample_yaml_blobs(contributor="ghost")
    (repo / FOLDER).mkdir(parents=True)
    for k, v in blobs.items():
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add paper by later-deleted user")
    add_commit = _git(repo, "rev-parse", "HEAD")

    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "ghost", "id": 10137}},
        ]
    }
    api_lookup = FakeGitHubAPI(commit_pulls=commit_pulls)
    assert gate.lookup_original_contributor_id(api_lookup, repo, FOLDER) is None

    remote, head_sha, shas = _make_bare_pr_remote(
        tmp_path, repo, 121, {f"{FOLDER}/claims.yaml": blobs["claims.yaml"] + b"# edit\n"}
    )
    files = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas[f"{FOLDER}/claims.yaml"]}]
    pr_ghost = {
        "number": 121, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "ghost", "id": 10137}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr_ghost, files=files, commit_pulls=commit_pulls)
    out = gate.run_check(
        api, repo, 121, "workflow_dispatch", remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok
    )
    assert out is not None and out["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="author login or numeric id is invalid"):
        gate.run_merge(api, repo, 121, head_sha, "workflow_dispatch", remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []


def test_join_doc_reflects_trusted_paper_gate() -> None:
    join_text = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "The owner reviews every pull request before merging" not in join_text
    assert "a4b-approve" in join_text
    assert "1,000 characters" in join_text
    assert "50 commits" in join_text


def test_body_rules_are_linear_and_capped() -> None:
    """KAN-214: PR body rules stay linear on adversarial whitespace (including bare CR) and cap length."""
    import time

    n = 60_000
    bodies = [
        "\n" * n + "x\n",
        "Paper: PMC1\nBlocked: a" + " " * n + "b\n",
        " " * n + "x\n",
        "Blocked:" + " " * 30_000 + "\rx",
        "Paper:" + " " * 30_000 + "\rx\nBlocked: no\n",
        "Blocked:" + " " * 30_000 + "\rx\nPaper: PMC1\nBlocked: no\n",
    ]
    for b in bodies:
        t0 = time.monotonic()
        problems = gate.check_body_rules(b, "PMC1")
        dt = time.monotonic() - t0
        assert dt < 0.25, f"check_body_rules took {dt:.3f}s (expected linear)"
        assert problems

    over_cap = f"Paper: {PMCID}\nBlocked: no\n" + ("a" * gate.MAX_PR_BODY_CHARS)
    cap_problems = gate.check_body_rules(over_cap, PMCID)
    assert len(cap_problems) == 1 and "exceeds" in cap_problems[0]

    assert gate.check_body_rules(f"  Paper: {PMCID}  \r\n  Blocked (none): no  \r\n", PMCID) == []


def test_gate_parses_main_paper_yaml_for_duplicate_ids(tmp_path: Path) -> None:
    """KAN-214: gate parses main's paper.yaml with PyYAML so quoted/tagged/folded IDs cannot evade duplicate checks."""
    repo = _init_repo_with_main(tmp_path / "repo_main_yaml")
    stored_dir = repo / "papers" / "PMC1111" / "PMC1111111"
    stored_dir.mkdir(parents=True)
    (stored_dir / "paper.yaml").write_text(
        'schema_version: "0.2"\n'
        'paper_id: "PMC1111111"\n'
        'kind: research\n'
        'pmcid: "PMC1111111"\n'
        '"pmid": !!str 77777777\n'
        'doi: >-\n'
        '  10.1234/hidden-doi\n'
        'title: "Stored paper"\n'
        'year: 2026\n'
        'access_status: "open_access_reuse"\n'
        'license: "CC-BY-4.0"\n'
        'provenance:\n'
        '  contributor: "alice-bio"\n',
        encoding="utf-8",
    )
    (stored_dir / "experiments.yaml").write_text('schema_version: "0.2"\nmodels: []\n', encoding="utf-8")
    (stored_dir / "claims.yaml").write_text('schema_version: "0.2"\nclaims: []\ncitations: []\n', encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add paper with non-plain YAML ids")

    dup_pmid_blobs = _sample_yaml_blobs(pmcid=PMCID, pmid="77777777", doi="10.1234/fresh-1")
    r1, sha1, shas1 = _make_bare_pr_remote(tmp_path, repo, 201, {f"{FOLDER}/{k}": v for k, v in dup_pmid_blobs.items()})
    files1 = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas1.items()]
    pr1 = {
        "number": 201, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha1},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    out1 = gate.run_check(
        FakeGitHubAPI(pr=pr1, files=files1), repo, 201, "pull_request_target",
        expected_sha=sha1, remote_url=r1, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out1 is not None and out1["verdict"] == "fail"
    assert any("duplicate pmid" in r for r in gate.decode_summary(out1["summary_b64"])["reasons"])

    dup_doi_blobs = _sample_yaml_blobs(pmcid=PMCID, pmid="88888888", doi="10.1234/hidden-doi")
    r2, sha2, shas2 = _make_bare_pr_remote(tmp_path, repo, 202, {f"{FOLDER}/{k}": v for k, v in dup_doi_blobs.items()})
    files2 = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas2.items()]
    pr2 = {**pr1, "number": 202, "head": {"sha": sha2}}
    out2 = gate.run_check(
        FakeGitHubAPI(pr=pr2, files=files2), repo, 202, "pull_request_target",
        expected_sha=sha2, remote_url=r2, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out2 is not None and out2["verdict"] == "fail"
    assert any("duplicate doi" in r for r in gate.decode_summary(out2["summary_b64"])["reasons"])

    # Malformed YAML in a stored main entry warns and falls back to regex rather than crashing the gate
    broken_dir = repo / "papers" / "PMC2222" / "PMC2222222"
    broken_dir.mkdir(parents=True)
    (broken_dir / "paper.yaml").write_text('pmid: "66666666"\nbad: [unclosed\n', encoding="utf-8")
    dups = gate.find_duplicate_ids_on_main(repo, PMCID, "66666666", None, use_yaml=True)
    assert any("duplicate pmid 66666666" in d for d in dups)


def test_post_merge_diff_check_catches_unexpected_files_and_warns_when_main_moves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """KAN-214: post-merge diff check fails loudly if merge touched outside folder, warns if main moved cleanly."""
    repo = _init_repo_with_main(tmp_path / "repo_postmerge")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 210, {f"{FOLDER}/{k}": v for k, v in blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 210, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }

    # 1. main moved between refresh and merge, but merge commit touched ONLY the checked paper folder -> warns & succeeds
    merge_sha = "f" * 40
    moved_parent = "e" * 40
    api_moved = FakeGitHubAPI(
        pr=pr, files=files,
        commits_by_sha={merge_sha: {"sha": merge_sha, "parents": [{"sha": moved_parent}], "files": list(files)}},
    )
    out = gate.run_merge(api_moved, repo, 210, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert out == {"merged": "true", "pages_dispatched": "true"}
    err = capsys.readouterr().err
    assert "::warning::main moved between refresh" in err

    # 2. merge commit touched an unexpected path outside the paper folder -> fails loudly, no Pages dispatch
    bad_files = list(files) + [{"filename": "README.md", "status": "modified"}]
    api_bad = FakeGitHubAPI(
        pr=pr, files=files,
        commits_by_sha={merge_sha: {"sha": merge_sha, "parents": [{"sha": moved_parent}], "files": bad_files}},
    )
    with pytest.raises(gate.GateError, match="WAS MERGED.*post-merge diff check failed"):
        gate.run_merge(api_bad, repo, 210, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    err2 = capsys.readouterr().err
    assert "::error::PR #210 WAS MERGED" in err2
    assert api_bad.dispatched_refs == []

    # 3. merge commit reports a rename from outside the paper folder via previous_filename -> fails loudly
    rename_files = [
        {"filename": f"{FOLDER}/paper.yaml", "previous_filename": "scripts/tool.py", "status": "renamed"},
        {"filename": f"{FOLDER}/experiments.yaml", "status": "added"},
        {"filename": f"{FOLDER}/claims.yaml", "status": "added"},
    ]
    api_rename = FakeGitHubAPI(
        pr=pr, files=files,
        commits_by_sha={merge_sha: {"sha": merge_sha, "parents": [{"sha": moved_parent}], "files": rename_files}},
    )
    with pytest.raises(gate.GateError, match="scripts/tool.py"):
        gate.run_merge(api_rename, repo, 210, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert api_rename.dispatched_refs == []

    # 4. report on a merged PR whose post-merge check failed says "Merged, but post-merge check failed" and keeps label
    merged_pr = {**pr, "state": "closed", "merged": True, "merged_at": "2026-12-04T18:00:00Z"}
    api_rep = FakeGitHubAPI(pr=merged_pr, files=files)
    summary_b64 = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": PMCID, "reasons": []})
    gate.run_report(api_rep, 210, "merge", head_sha, PMCID, summary_b64, merge_result="failure")
    body = api_rep.issue_comments[0]["body"]
    assert "Merged, but post-merge check failed" in body
    assert "Paper gate failed" not in body
    assert "checked" in api_rep.labels


def test_failed_pages_dispatch_warns_and_surfaces_in_sticky_comment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """KAN-214: failed Pages dispatch emits ::warning:: and surfaces in the sticky comment."""
    repo = _init_repo_with_main(tmp_path / "repo_pages_warn")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 211, {f"{FOLDER}/{k}": v for k, v in blobs.items()})
    files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": 211, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 3, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files, fail_pages_dispatch=True)
    m_out = gate.run_merge(api, repo, 211, head_sha, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert m_out == {"merged": "true", "pages_dispatched": "false"}
    assert "::warning::Pages workflow dispatch failed" in capsys.readouterr().err

    summary_b64 = gate.encode_summary({"verdict": "merge", "mode": "new", "pmcid": PMCID, "reasons": []})
    gate.run_report(api, 211, "merge", head_sha, PMCID, summary_b64, merge_result="success", pages_dispatched="false")
    assert "automatic site rebuild dispatch failed" in api.issue_comments[0]["body"]


def test_xml_cc_url_veto_handles_versionless_www_and_scheme_relative() -> None:
    """KAN-214: XML CC_URL veto catches versionless, www., and scheme-relative restrictive CC URLs."""
    oa_ccby = {"access_status": "open_access_reuse", "license": "CC-BY-4.0"}
    for url in (
        "https://creativecommons.org/licenses/by-nc-nd/",
        "https://www.creativecommons.org/licenses/by-nc/4.0/",
        "//creativecommons.org/licenses/by-sa/4.0/",
    ):
        xml = (
            f'<article><front><article-meta><permissions>'
            f'<license xlink:href="{url}" xmlns:xlink="http://www.w3.org/1999/xlink"/>'
            f'</permissions></article-meta></front></article>'
        ).encode("utf-8")
        found = paper_text.article_cc_urls(xml)
        assert found == [url]
        errs = paper_check_v02.verify_epmc_licence(oa_ccby, "cc by", found)
        assert errs, f"expected veto for {url}"


def test_extreme_sparsity_routes_new_research_to_suggest_while_leaving_mild_and_edits_unaffected(
    tmp_path: Path,
) -> None:
    """KAN-256 Option 2: severe_sparse_flag routes new/new_with_data research PRs to suggest, never flag."""
    from a4b.completeness import check_completeness

    repo = _init_repo_with_main(tmp_path / "repo_sev_sparse")
    blobs = _sample_yaml_blobs(contributor="alice-bio")
    canary = "SECRET_PAPER_CANARY_STRING_9981"

    def _paper_text(n_figures: int, n_tables: int, total_words: int) -> str:
        pad = " ".join(["neutral synthetic assay observation"] * max(1, (total_words // 4) + 10))
        words = pad.split()[: max(0, total_words - 40)]
        lines = [
            f"# {canary} Synthetic Study", "", "## Abstract", "Short abstract.", "", "## Results",
            f"{canary} in body prose.",
        ]
        for fi in range(1, n_figures + 1):
            lines.extend([f"[Figure {fi}]", f"Figure {fi} showed a 2-fold change (p = 0.01, n = 10)."])
        for ti in range(1, n_tables + 1):
            lines.extend([f"[Table {ti}]", f"Table {ti} lists cohort values."])
        lines.append(" ".join(words) + ".")
        return "\n".join(lines) + "\n"

    def _push_new_pr(pr_num: int, extra_blobs: dict[str, bytes] | None = None, *, kind: str = "research", n_claims: int = 1):
        pr_blobs = dict(blobs)
        if kind != "research":
            paper_obj = yaml.safe_load(pr_blobs["paper.yaml"].decode("utf-8"))
            paper_obj["kind"] = kind
            pr_blobs["paper.yaml"] = yaml.safe_dump(paper_obj, sort_keys=False).encode("utf-8")
        if n_claims > 1:
            claims_obj = yaml.safe_load(pr_blobs["claims.yaml"].decode("utf-8"))
            base = claims_obj["claims"][0]
            claims_obj["claims"] = [
                {**yaml.safe_load(yaml.safe_dump(base)), "claim_id": f"{PMCID}.c{i:02d}"}
                for i in range(1, n_claims + 1)
            ]
            pr_blobs["claims.yaml"] = yaml.safe_dump(claims_obj, sort_keys=False).encode("utf-8")
        if extra_blobs:
            pr_blobs.update(extra_blobs)
        rel_map = {f"{FOLDER}/{k}": v for k, v in pr_blobs.items()}
        remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, pr_num, rel_map)
        files = [{"filename": rel, "status": "added", "sha": sh} for rel, sh in shas.items()]
        pr = {
            "number": pr_num, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head_sha},
            "user": {"login": "alice-bio", "id": 1001}, "changed_files": len(files),
            "body": f"Paper: {PMCID}\nBlocked: no\n",
        }
        return remote, head_sha, files, pr

    # 1. Extreme sparse new research PR (>= 3 figs, < 1.0 cpf, >= 2500 words, uncovered figs) -> suggest (never flag).
    extreme_txt = _paper_text(n_figures=4, n_tables=1, total_words=3200)
    r1, sha1, files1, pr1 = _push_new_pr(301, n_claims=2)

    def _stage_with_txt(text: str):
        def _runner(_repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
            docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
            if "data.yaml" in raw_blobs:
                docs["data"] = yaml.safe_load(raw_blobs["data.yaml"].decode("utf-8"))
            docs["claims"]["claims"][0]["locator"]["figure_or_table"] = "Figure 1A"
            for c in docs["claims"]["claims"][1:]:
                c["locator"]["figure_or_table"] = "Figure 1B"
            return {
                "docs": docs,
                "check_paper": {"result": "passed", "completeness": check_completeness(docs, text)},
                "check_data": {"passed": True, "not_checked": False, "orphaned_claims": []},
            }, []
        return _runner

    api1 = FakeGitHubAPI(pr=pr1, files=files1)
    out1 = gate.run_check(
        api1, repo, 301, "pull_request_target",
        expected_sha=sha1, remote_url=r1, allow_local_remote=True, stage_runner=_stage_with_txt(extreme_txt),
    )
    assert out1 is not None and out1["verdict"] == "suggest"
    sum1 = gate.decode_summary(out1["summary_b64"])
    assert sum1["mode"] == "new"
    assert sum1["completeness"]["severe_sparse_flag"] is True
    gate.run_report(api1, 301, out1["verdict"], sha1, PMCID, out1["summary_b64"])
    assert api1.labels == ["suggestion"]
    assert "needs-owner" not in api1.labels
    body1 = api1.issue_comments[0]["body"]
    assert "**Entry needs fuller coverage before merge**" in body1
    assert "a4b-approve" not in body1
    assert "2 claim(s) across 4 main figure(s) (0.50 claims/figure, below 1.00)" in body1
    assert "uncovered main figure(s): 2, 3, 4" in body1
    assert "uncovered main table(s): 1" in body1
    assert canary not in body1
    assert canary not in json.dumps(sum1)

    # 2. Extreme sparse new_with_data research PR -> suggest (never flag).
    from test_kan199_data_gate import _sample_data_bytes

    data_src = tmp_path / "data_src"
    data_src.mkdir()
    data_bytes, _ = _sample_data_bytes(data_src, pmcid=PMCID, contributor="alice-bio", contributor_id=1001)
    r2, sha2, files2, pr2 = _push_new_pr(302, extra_blobs={"data.yaml": data_bytes}, n_claims=2)
    api2 = FakeGitHubAPI(pr=pr2, files=files2)
    out2 = gate.run_check(
        api2, repo, 302, "pull_request_target",
        expected_sha=sha2, remote_url=r2, allow_local_remote=True, stage_runner=_stage_with_txt(extreme_txt),
    )
    assert out2 is not None and out2["verdict"] == "suggest"
    assert gate.decode_summary(out2["summary_b64"])["mode"] == "new_with_data"
    gate.run_report(api2, 302, out2["verdict"], sha2, PMCID, out2["summary_b64"])
    assert api2.labels == ["suggestion"]
    assert "**Entry needs fuller coverage before merge**" in api2.issue_comments[0]["body"]
    assert canary not in api2.issue_comments[0]["body"]

    # 3. Non-research entry (method_or_resource) with same completeness -> unaffected (merge).
    r3, sha3, files3, pr3 = _push_new_pr(303, kind="method_or_resource", n_claims=2)
    api3 = FakeGitHubAPI(pr=pr3, files=files3)
    out3 = gate.run_check(
        api3, repo, 303, "pull_request_target",
        expected_sha=sha3, remote_url=r3, allow_local_remote=True, stage_runner=_stage_with_txt(extreme_txt),
    )
    assert out3 is not None and out3["verdict"] == "merge"

    # 4. Negative control (PMC12362197 shape: 4 claims, 1 fig, 1,707 words) -> severe_sparse_flag False, sparse_flag False, merge.
    neg_txt = _paper_text(n_figures=1, n_tables=0, total_words=1707)
    r4, sha4, files4, pr4 = _push_new_pr(304, n_claims=4)
    api4 = FakeGitHubAPI(pr=pr4, files=files4)
    out4 = gate.run_check(
        api4, repo, 304, "pull_request_target",
        expected_sha=sha4, remote_url=r4, allow_local_remote=True, stage_runner=_stage_with_txt(neg_txt),
    )
    assert out4 is not None and out4["verdict"] == "merge"
    comp4 = gate.decode_summary(out4["summary_b64"])["completeness"]
    assert comp4["sparse_flag"] is False
    assert comp4["severe_sparse_flag"] is False

    # 5. Mild sparse paper (cpf=1.11: 10 claims / 9 figs, >= 2500 words) -> sparse_flag True, severe False, merge with advisory.
    mild_txt = _paper_text(n_figures=9, n_tables=0, total_words=3500)
    r5, sha5, files5, pr5 = _push_new_pr(305, n_claims=10)
    api5 = FakeGitHubAPI(pr=pr5, files=files5)
    out5 = gate.run_check(
        api5, repo, 305, "pull_request_target",
        expected_sha=sha5, remote_url=r5, allow_local_remote=True, stage_runner=_stage_with_txt(mild_txt),
    )
    assert out5 is not None and out5["verdict"] == "merge"
    comp5 = gate.decode_summary(out5["summary_b64"])["completeness"]
    assert comp5["claims_per_figure"] == 1.11
    assert comp5["sparse_flag"] is True
    assert comp5["severe_sparse_flag"] is False
    gate.run_report(api5, 305, out5["verdict"], sha5, PMCID, out5["summary_b64"], merge_result="success")
    assert api5.labels == ["checked"]
    assert "(advisory: sparse entry)." in api5.issue_comments[0]["body"]

    # 6. Edit PR on an already-sparse entry -> unaffected (merge).
    for k, v in blobs.items():
        (repo / FOLDER / k).parent.mkdir(parents=True, exist_ok=True)
        (repo / FOLDER / k).write_bytes(v)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add paper {PMCID} (#1)")
    add_commit = _git(repo, "rev-parse", "HEAD")
    commit_pulls = {
        add_commit: [
            {"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_commit, "user": {"login": "alice-bio", "id": 1001}},
        ]
    }
    r6, sha6, shas6 = _make_bare_pr_remote(tmp_path, repo, 306, {f"{FOLDER}/paper.yaml": blobs["paper.yaml"] + b"# note\n"})
    files6 = [{"filename": f"{FOLDER}/paper.yaml", "status": "modified", "sha": shas6[f"{FOLDER}/paper.yaml"]}]
    pr6 = {
        "number": 306, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": sha6},
        "user": {"login": "alice-bio", "id": 1001}, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    api6 = FakeGitHubAPI(pr=pr6, files=files6, commit_pulls=commit_pulls)
    out6 = gate.run_check(
        api6, repo, 306, "pull_request_target",
        expected_sha=sha6, remote_url=r6, allow_local_remote=True, stage_runner=_stage_with_txt(extreme_txt),
    )
    assert out6 is not None and out6["verdict"] == "merge"
    assert gate.decode_summary(out6["summary_b64"])["mode"] == "edit"




