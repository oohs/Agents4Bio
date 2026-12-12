"""KAN-269: post-merge trusted writer for `trusted_verifications/<paper_id>.claims.json`."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any
import urllib.request

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import check_paper, paper_check_v02, paper_search, paper_text, trusted_verifications  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.grounding import sentence_sha256  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.trusted_verifications import (  # noqa: E402
    discover_all_papers,
    discover_changed_papers,
    discover_reconcile_targets,
    parse_paper_ids_arg,
    run_trusted_verifications,
    verify_and_write_paper,
)
from a4b.verification import (  # noqa: E402
    read_machine_verifications,
    resolve_papers_verification_statuses,
    write_claim_verifications,
)
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_GENE_A  # noqa: E402
import publish_trusted_verifications as publisher_cli  # noqa: E402
import write_trusted_verifications as writer_cli  # noqa: E402

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "trusted_verifications.yml"
CODEOWNERS = REPO_ROOT / ".github" / "CODEOWNERS"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_paper_text_network", "patch_synth_registry")

@pytest.fixture(autouse=True)
def clear_github_run_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_NUMBER", raising=False)


@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

def _bio_claim(
    claim_id: str,
    *,
    rests_on: str = "text",
    quote: str | None = None,
    sha: str | None = None,
    anchor: str | None = None,
) -> dict[str, Any]:
    loc: dict[str, Any] = {"section": "Results"}
    if rests_on in ("figure", "both"):
        loc["figure_or_table"] = "Figure 1"
    if quote is not None:
        loc["quote"] = quote
    if sha is not None:
        loc["sentence_sha256"] = sha
    if anchor is not None:
        loc["short_anchor"] = anchor
    return {
        "claim_id": claim_id,
        "subject": {"kind": "rna", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
        "predicate": "differs_between",
        "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CTRL"}},
        "context_id": "ctx1",
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": rests_on,
        "locator": loc,
    }


def _method_claim(
    claim_id: str,
    *,
    quote: str | None = None,
    sha: str | None = None,
    anchor: str | None = None,
) -> dict[str, Any]:
    loc: dict[str, Any] = {"section": "Results"}
    if quote is not None:
        loc["quote"] = quote
    if sha is not None:
        loc["sentence_sha256"] = sha
    if anchor is not None:
        loc["short_anchor"] = anchor
    return {
        "claim_id": claim_id,
        "claim_kind": "method_performance",
        "method": {"kind": "method", "label": "FakeMethodA", "version": "1.0"},
        "comparator": {"kind": "method", "label": "FakeBaselineB"},
        "comparison_outcome": "outperforms",
        "task": {
            "label": "synthetic fixture classification",
            "target_entity": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
        },
        "metrics": [
            {
                "name": "auroc",
                "higher_is_better": True,
                "method_value": 0.92,
                "comparator_value": 0.79,
                "delta": 0.13,
            }
        ],
        "significance": "significant",
        "evaluation_split": "held_out_external",
        "is_authors_own_method": True,
        "context_id": "ctx1",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": loc,
    }


def _write_entry(
    papers_root: Path,
    paper_id: str,
    claims: list[dict[str, Any]],
    *,
    access_status: str = "open_access_reuse",
    license_name: str | None = "CC-BY-4.0",
    contributor: str = "fake-author-a",
) -> Path:
    folder = papers_root / paper_id[:7] / paper_id
    folder.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": check_paper.NEWEST, "paper_id": paper_id}
    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Tests",
        "access_status": access_status,
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "fake-agent", "model": "fake-model"},
    }
    if license_name is not None:
        paper_doc["license"] = license_name
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
            "cell_type": [],
            "disease_state": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    experiments = [
        {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:FAKE_ASSAY",
            "design": "cross_sectional",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    (folder / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (folder / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (folder / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return folder


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=fake", "-c", "user.email=fake", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _patch_bundle(
    monkeypatch: pytest.MonkeyPatch,
    articles: dict[str, paper_text.ArticleRecord],
    epmc_licences: dict[str, str] | None = None,
) -> None:
    def fake_bundle(pmcid: str, *_a: object, **_kw: object) -> paper_text.ArticleRecord:
        if pmcid not in articles:
            raise paper_text.PaperTextError(f"{pmcid}: synthetic unavailable")
        return articles[pmcid]

    def fake_epmc_lic(pmcid: str) -> str:
        if epmc_licences and pmcid in epmc_licences:
            return epmc_licences[pmcid]
        return "cc by"

    monkeypatch.setattr(paper_check_v02, "fetch_open_access_bundle", fake_bundle)
    monkeypatch.setattr(paper_check_v02, "fetch_open_access_record", fake_bundle)
    monkeypatch.setattr(paper_check_v02, "fetch_epmc_licence", fake_epmc_lic)


# ---------------------------------------------------------------- 1. OA & non-reuse grounding


def test_post_merge_writer_verifies_open_access_and_nonreuse_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reg: Registry
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    oa_id = "PMC0000901"
    oa_q1 = "SYNTH_GENE_A RNA increased in synthetic fixture condition A."
    oa_qm = "FakeMethodA outperformed FakeBaselineB on synthetic fixture classification."
    oa_dir = _write_entry(
        papers,
        oa_id,
        [
            _bio_claim("c01", rests_on="text", quote=oa_q1),
            _bio_claim("c02", rests_on="figure"),
            _method_claim("m01", quote=oa_qm),
        ],
        access_status="open_access_reuse",
        license_name="CC-BY-4.0",
    )

    nr_id = "PMC0000902"
    nr_s1 = "SYNTH_GENE_A RNA elevated significantly in synthetic fixture cohort."
    nr_sm = "FakeMethodA beat FakeBaselineB on held-out synthetic benchmark."
    nr_dir = _write_entry(
        papers,
        nr_id,
        [
            _bio_claim("c01", rests_on="text", sha=sentence_sha256(nr_s1), anchor="SYNTH_GENE_A RNA elevated"),
            _bio_claim("c02", rests_on="figure"),
            _method_claim("m01", sha=sentence_sha256(nr_sm), anchor="FakeMethodA beat FakeBaselineB"),
        ],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )

    ca_id = "PMC0000903"
    ca_s1 = "SYNTH_GENE_A RNA increased in closed access cohort."
    _write_entry(
        papers,
        ca_id,
        [_bio_claim("c01", rests_on="text", sha=sentence_sha256(ca_s1), anchor="SYNTH_GENE_A RNA increased")],
        access_status="closed_access",
        license_name=None,
    )

    _patch_bundle(
        monkeypatch,
        {
            oa_id: paper_text.ArticleRecord(
                f"## Results\n[Figure 1]\n{oa_q1}\n{oa_qm}\n",
                "fetched",
                {"pmcid": oa_id},
                f"pmc-mirror:{oa_id}.1",
                [],
                "CC BY",
            ),
            nr_id: paper_text.ArticleRecord(
                f"## Results\n[Figure 1]\n{nr_s1}\n{nr_sm}\n",
                "fetched",
                {"pmcid": nr_id},
                "europepmc",
                [],
                None,
            ),
        },
        epmc_licences={nr_id: "cc by-nc"},
    )

    rc = writer_cli.main(["--repo-root", str(repo), "--all", "--json"])
    assert rc == 0

    oa_artifact = vdir / f"{oa_id}.claims.json"
    nr_artifact = vdir / f"{nr_id}.claims.json"
    ca_artifact = vdir / f"{ca_id}.claims.json"
    assert oa_artifact.is_file()
    assert nr_artifact.is_file()
    assert not ca_artifact.exists()

    oa_doc = json.loads(oa_artifact.read_text(encoding="utf-8"))
    assert oa_doc["claims_content_sha256"] == claims_content_sha256((oa_dir / "claims.yaml").read_bytes())
    assert oa_doc["claims"][f"{oa_id}.c01"]["status"] == "machine_verified"
    assert oa_doc["claims"][f"{oa_id}.c02"]["status"] == "unverified"
    assert oa_doc["claims"][f"{oa_id}.m01"]["status"] == "machine_verified"

    nr_doc = json.loads(nr_artifact.read_text(encoding="utf-8"))
    assert nr_doc["claims_content_sha256"] == claims_content_sha256((nr_dir / "claims.yaml").read_bytes())
    assert nr_doc["claims"][f"{nr_id}.c01"]["status"] == "machine_verified"
    assert nr_doc["claims"][f"{nr_id}.c02"]["status"] == "unverified"
    assert nr_doc["claims"][f"{nr_id}.m01"]["status"] == "machine_verified"

    resolved = resolve_papers_verification_statuses(papers, verifications_dir=vdir)
    assert resolved == {
        f"{oa_id}.c01": "machine_verified",
        f"{oa_id}.c02": "unverified",
        f"{oa_id}.m01": "machine_verified",
        f"{nr_id}.c01": "machine_verified",
        f"{nr_id}.c02": "unverified",
        f"{nr_id}.m01": "machine_verified",
        f"{ca_id}.c01": "unverified",
    }


# ---------------------------------------------------------------- 2. Finding 4: Refuse no-hash artifacts


@pytest.mark.parametrize("bad_hash", [None, "", "   ", "not-a-hex-digest", "a" * 63])
def test_refuses_no_hash_artifacts_on_write_and_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_hash: Any
) -> None:
    import a4b.verification as ver_mod

    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    pid = "PMC0000910"
    entry_dir = _write_entry(papers, pid, [_bio_claim("c01", quote="SYNTH_GENE_A RNA increased.")])
    raw = (entry_dir / "claims.yaml").read_bytes()

    monkeypatch.setattr(ver_mod, "claims_content_sha256", lambda *_a, **_kw: bad_hash)
    with pytest.raises(ValueError, match="claims_content_sha256"):
        write_claim_verifications(
            entry_dir,
            vdir,
            {f"{pid}.c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )
    assert not (vdir / f"{pid}.claims.json").exists()

    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / f"{pid}.claims.json").write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": pid,
                "claims_content_sha256": bad_hash,
                "claims": {f"{pid}.c01": {"status": "machine_verified", "grounded_quote": True}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="claims_content_sha256"):
        read_machine_verifications(pid, vdir, claims_raw=raw)


# ---------------------------------------------------------------- 3. Finding 5 & Probe 10


def test_finding5_removes_stale_artifact_on_actual_check_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    oa_id = "PMC0000911"
    oa_quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A."
    oa_dir = _write_entry(papers, oa_id, [_bio_claim("c01", quote=oa_quote)])

    nr_id = "PMC0000912"
    nr_sent = "SYNTH_GENE_A RNA elevated in nonreuse synthetic cohort."
    nr_dir = _write_entry(
        papers,
        nr_id,
        [_bio_claim("c01", sha=sentence_sha256(nr_sent), anchor="SYNTH_GENE_A RNA elevated")],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )

    _patch_bundle(
        monkeypatch,
        {
            oa_id: paper_text.ArticleRecord(
                f"## Results\n{oa_quote}\n", "fetched", {"pmcid": oa_id}, f"pmc-mirror:{oa_id}.1", [], "CC BY"
            ),
            nr_id: paper_text.ArticleRecord(
                f"## Results\n{nr_sent}\n", "fetched", {"pmcid": nr_id}, "europepmc", [], None
            ),
        },
        epmc_licences={nr_id: "cc by-nc"},
    )
    first = run_trusted_verifications(repo_root=repo, paper_ids=[oa_id, nr_id])
    assert first["exit_code"] == 0
    assert (vdir / f"{oa_id}.claims.json").is_file()
    assert (vdir / f"{nr_id}.claims.json").is_file()

    # Subsequent online check fetches text where OA quote and non-reuse sentence hash no longer match -> removed!
    _patch_bundle(
        monkeypatch,
        {
            oa_id: paper_text.ArticleRecord(
                "## Results\nCompletely different text.\n", "fetched", {"pmcid": oa_id}, f"pmc-mirror:{oa_id}.2", [], "CC BY"
            ),
            nr_id: paper_text.ArticleRecord(
                "## Results\nCompletely different nonreuse text.\n", "fetched", {"pmcid": nr_id}, "europepmc", [], None
            ),
        },
        epmc_licences={nr_id: "cc by-nc"},
    )
    second = run_trusted_verifications(repo_root=repo, paper_ids=[oa_id, nr_id])
    assert second["exit_code"] == 1
    assert second["refused_count"] == 2
    assert not (vdir / f"{oa_id}.claims.json").exists()
    assert not (vdir / f"{nr_id}.claims.json").exists()
    assert read_machine_verifications(oa_id, vdir, claims_raw=(oa_dir / "claims.yaml").read_bytes()) == set()
    assert read_machine_verifications(nr_id, vdir, claims_raw=(nr_dir / "claims.yaml").read_bytes()) == set()


def test_probe10_preserves_matching_artifact_when_unfetched_or_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    oa_id = "PMC0000913"
    oa_quote = "SYNTH_GENE_A RNA increased in synthetic fixture condition A."
    oa_dir = _write_entry(papers, oa_id, [_bio_claim("c01", quote=oa_quote)])

    nr_id = "PMC0000914"
    nr_sent = "SYNTH_GENE_A RNA elevated in nonreuse synthetic cohort."
    nr_dir = _write_entry(
        papers,
        nr_id,
        [_bio_claim("c01", sha=sentence_sha256(nr_sent), anchor="SYNTH_GENE_A RNA elevated")],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )

    _patch_bundle(
        monkeypatch,
        {
            oa_id: paper_text.ArticleRecord(
                f"## Results\n{oa_quote}\n", "fetched", {"pmcid": oa_id}, "europepmc", [], None
            ),
            nr_id: paper_text.ArticleRecord(
                f"## Results\n{nr_sent}\n", "fetched", {"pmcid": nr_id}, "europepmc", [], None
            ),
        },
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[oa_id, nr_id])["exit_code"] == 0
    oa_before = (vdir / f"{oa_id}.claims.json").read_bytes()
    nr_before = (vdir / f"{nr_id}.claims.json").read_bytes()

    # 1. Network outage / rate limit on fetch -> not checked -> artifacts preserved byte-for-byte
    _patch_bundle(monkeypatch, {})
    outage = run_trusted_verifications(repo_root=repo, paper_ids=[oa_id, nr_id])
    assert outage["exit_code"] == 2
    assert outage["not_checked_count"] == 2
    assert all(p["preserved_existing"] is True for p in outage["papers"])
    assert (vdir / f"{oa_id}.claims.json").read_bytes() == oa_before
    assert (vdir / f"{nr_id}.claims.json").read_bytes() == nr_before

    # 2. EPMC licence lookup SearchError -> not checked -> artifact preserved
    _patch_bundle(
        monkeypatch,
        {
            oa_id: paper_text.ArticleRecord(
                f"## Results\n{oa_quote}\n", "fetched", {"pmcid": oa_id}, "europepmc", [], None
            )
        },
    )
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_epmc_licence",
        lambda *_a, **_kw: (_ for _ in ()).throw(paper_search.SearchError("rate limited")),
    )
    lic_outage = run_trusted_verifications(repo_root=repo, paper_ids=[oa_id])
    assert lic_outage["exit_code"] == 2
    assert lic_outage["papers"][0]["preserved_existing"] is True
    assert (vdir / f"{oa_id}.claims.json").read_bytes() == oa_before

    # 3. Direct check_entry --no-fetch and failing local --text do not clobber existing trusted artifact
    res_nofetch = paper_check_v02.check_entry(oa_dir, fetch=False, verifications_dir=vdir)
    assert res_nofetch["result"] == "not checked"
    assert (vdir / f"{oa_id}.claims.json").read_bytes() == oa_before

    bad_txt = tmp_path / "wrong.txt"
    bad_txt.write_text("## Results\nWrong file text.\n", encoding="utf-8")
    res_local = paper_check_v02.check_entry(oa_dir, text_file=bad_txt, fetch=False, verifications_dir=vdir)
    assert res_local["result"] == "refused"
    assert (vdir / f"{oa_id}.claims.json").read_bytes() == oa_before


def test_misnamed_paper_id_never_deletes_another_papers_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    victim_id = "PMC0000915"
    victim_quote = "SYNTH_GENE_A RNA increased in victim cohort."
    _write_entry(papers, victim_id, [_bio_claim("c01", quote=victim_quote)])

    rogue_folder_id = "PMC0000916"
    rogue_dir = _write_entry(papers, rogue_folder_id, [_bio_claim("c01", quote="irrelevant")])
    pdoc = yaml.safe_load((rogue_dir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["paper_id"] = victim_id
    pdoc["pmcid"] = victim_id
    (rogue_dir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")

    _patch_bundle(
        monkeypatch,
        {
            victim_id: paper_text.ArticleRecord(
                f"## Results\n{victim_quote}\n", "fetched", {"pmcid": victim_id}, "europepmc", [], None
            )
        },
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[victim_id])["exit_code"] == 0
    assert (vdir / f"{victim_id}.claims.json").is_file()

    # Running on rogue folder refuses layout mismatch without touching victim's artifact
    rogue_res = run_trusted_verifications(repo_root=repo, paper_dirs=[rogue_dir])
    assert rogue_res["exit_code"] == 1
    assert (vdir / f"{victim_id}.claims.json").is_file()


# ---------------------------------------------------------------- 4. Target discovery & cleanup


def test_git_diff_discovery_and_deleted_paper_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "papers").mkdir()
    (repo / "papers" / "README.md").write_text("# Papers\n", encoding="utf-8")
    _git(repo, "add", "-A")
    c0 = _git(repo, "commit", "-q", "-m", "init") or _git(repo, "rev-parse", "HEAD")
    c0 = _git(repo, "rev-parse", "HEAD")

    p1 = "PMC0000921"
    q1 = "SYNTH_GENE_A RNA increased in cohort one."
    d1 = _write_entry(papers, p1, [_bio_claim("c01", quote=q1)])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "add p1")
    c1 = _git(repo, "rev-parse", "HEAD")

    _patch_bundle(
        monkeypatch,
        {
            p1: paper_text.ArticleRecord(
                f"## Results\n{q1}\n", "fetched", {"pmcid": p1}, f"pmc-mirror:{p1}.1", [], "CC BY"
            )
        },
    )
    res1 = run_trusted_verifications(repo_root=repo, before=c0, after=c1)
    assert res1["exit_code"] == 0
    assert res1["targets_count"] == 1
    assert (vdir / f"{p1}.claims.json").is_file()

    # Zero-SHA before also discovers p1
    dirs_zero, del_zero = discover_changed_papers(repo, "0" * 40, c1, papers_root=papers)
    assert dirs_zero == [d1] and del_zero == []

    # Delete p1 and add p2 in next commit
    import shutil

    shutil.rmtree(d1)
    p2 = "PMC0000922"
    q2 = "SYNTH_GENE_A RNA increased in cohort two."
    _write_entry(papers, p2, [_bio_claim("c01", quote=q2)])
    (repo / "papers" / "README.md").write_text("# Papers updated\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "replace p1 with p2")
    c2 = _git(repo, "rev-parse", "HEAD")

    _patch_bundle(
        monkeypatch,
        {
            p2: paper_text.ArticleRecord(
                f"## Results\n{q2}\n", "fetched", {"pmcid": p2}, f"pmc-mirror:{p2}.1", [], "CC BY"
            )
        },
    )
    res2 = run_trusted_verifications(repo_root=repo, before=c1, after=c2)
    assert res2["exit_code"] == 0
    assert res2["deleted_papers_cleaned"] == [p1]
    assert not (vdir / f"{p1}.claims.json").exists()
    assert (vdir / f"{p2}.claims.json").is_file()

    assert parse_paper_ids_arg(["PMC0000922, PMC0000922", "PMC0000923"]) == ["PMC0000922", "PMC0000923"]
    with pytest.raises(ValueError, match="unsafe"):
        parse_paper_ids_arg(["../evil"])
    assert discover_all_papers(papers) == [papers / p2[:7] / p2]


# ---------------------------------------------------------------- 5. Contributor PR & workflow security


def test_ci_paper_gate_and_codeowners_forbid_pr_changes_to_trusted_verifications(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "papers").mkdir()

    for pr_files in (
        [{"filename": "trusted_verifications/PMC0000921.claims.json", "status": "added"}],
        [{"filename": "trusted_verifications/PMC0000921.claims.json", "status": "modified"}],
        [{"filename": "trusted_verifications/PMC0000921.claims.json", "status": "removed"}],
        [
            {
                "filename": "papers/PMC0000/PMC0000921/claims.yaml",
                "previous_filename": "trusted_verifications/PMC0000921.claims.json",
                "status": "renamed",
            }
        ],
        [
            {"filename": "papers/PMC0000/PMC0000921/claims.yaml", "status": "modified"},
            {"filename": "trusted_verifications/PMC0000921.claims.json", "status": "added"},
        ],
        [
            {
                "filename": "scripts/helper.py",
                "previous_filename": "trusted_verifications/PMC0000921.claims.json",
                "status": "renamed",
            }
        ],
    ):
        cls = gate.classify_pr_files(pr_files, len(pr_files), repo)
        assert cls.kind == "fail", pr_files
        assert any("trusted_verifications" in r for r in cls.reasons), cls.reasons

    assert "/trusted_verifications/" not in CODEOWNERS.read_text(encoding="utf-8")
    gate_paths = [
        REPO_ROOT / "scripts" / "ci_paper_gate.py",
        *sorted((REPO_ROOT / "scripts" / "_paper_gate").rglob("*.py")),
    ]
    assert len(gate_paths) > 1
    for gate_path in gate_paths:
        assert "--verifications-dir" not in gate_path.read_text(encoding="utf-8"), gate_path


def test_trusted_verifications_workflow_security_and_structure() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on") or wf.get(True)

    assert set(triggers) == {"push", "schedule", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["paths"] == ["papers/**"]
    assert triggers["schedule"] and len(triggers["schedule"]) == 1
    assert "pull_request" not in raw
    assert "issue_comment" not in raw
    assert "secrets." not in raw
    assert wf["permissions"] == {}
    assert wf["concurrency"] == {"group": "trusted-verifications", "cancel-in-progress": False}

    assert set(wf["jobs"]) == {"verify", "publish"}
    verify_job = wf["jobs"]["verify"]
    publish_job = wf["jobs"]["publish"]
    assert verify_job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert verify_job["permissions"] == {"contents": "read"}
    assert "Harlan144/Agents4Bio" in publish_job["if"]
    assert "refs/heads/main" in publish_job["if"]
    assert publish_job["needs"] == "verify"
    assert publish_job["permissions"] == {"contents": "write", "pull-requests": "write", "actions": "write"}

    sha_pin_re = re.compile(r"^actions/[A-Za-z0-9/_-]+@[0-9a-f]{40}$")
    for job in (verify_job, publish_job):
        for step in job["steps"]:
            if "uses" in step:
                assert sha_pin_re.fullmatch(step["uses"]), step["uses"]
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False
                assert step["with"]["ref"] == "main"

    verify_runs = "\n".join(str(s.get("run") or "") for s in verify_job["steps"])
    assert "scripts/write_trusted_verifications.py" in verify_runs
    assert "scripts/check_path_leaks.py _tv_stage/files" in verify_runs
    assert "--reconcile" in verify_runs
    assert "--max-runtime-seconds" in verify_runs
    assert "--no-verify-licence" not in verify_runs
    for step in verify_job["steps"]:
        assert "GITHUB_TOKEN" not in (step.get("env") or {})
        assert "GH_TOKEN" not in (step.get("env") or {})

    # Drive the verify step's event-branch shell logic with a stub python to verify flags per trigger
    verify_script = next(str(s["run"]) for s in verify_job["steps"] if s.get("id") == "verify")
    for event_name, extra_env, expected_flags in (
        ("schedule", {}, ["--reconcile"]),
        ("push", {"BEFORE_SHA": "a" * 40, "AFTER_SHA": "b" * 40}, ["--before", "a" * 40, "--after", "b" * 40, "--reconcile"]),
        ("workflow_dispatch", {"INPUT_PAPER_IDS": "PMC0000901", "INPUT_RECONCILE": "false"}, ["--paper-id", "PMC0000901"]),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            stub_bin = tdir / "bin"
            stub_bin.mkdir()
            args_out = tdir / "args.json"
            stub_py = stub_bin / "python"
            stub_py.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "for idx, arg in enumerate(sys.argv[1:], start=1):\n"
                "    if arg.endswith('write_trusted_verifications.py'):\n"
                "        pathlib.Path(os.environ['STUB_ARGS_OUT']).write_text(json.dumps(sys.argv[idx + 1:]))\n"
                "        pathlib.Path('_tv_report.json').write_text(json.dumps({"
                "'targets_count': 0, 'reconcile_up_to_date_count': 0, 'written_count': 0, "
                "'skipped_closed_access_count': 0, 'not_checked_count': 0, 'refused_count': 0, "
                "'error_count': 0, 'deferred_count': 0, 'has_changes': False, 'papers': []}))\n"
                "        break\n",
                encoding="utf-8",
            )
            stub_py.chmod(0o755)
            env = {
                "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
                "EVENT_NAME": event_name,
                "STUB_ARGS_OUT": str(args_out),
                "GITHUB_OUTPUT": str(tdir / "gh_out.txt"),
                "GITHUB_STEP_SUMMARY": str(tdir / "gh_sum.txt"),
                **extra_env,
            }
            subprocess.run(["bash", "-c", verify_script], cwd=tdir, env=env, check=True)
            recorded = json.loads(args_out.read_text(encoding="utf-8"))
            for flag in expected_flags:
                assert flag in recorded, (event_name, recorded)
            assert "--no-verify-licence" not in recorded

    publish_runs = "\n".join(str(s.get("run") or "") for s in publish_job["steps"])
    assert "scripts/publish_trusted_verifications.py" in publish_runs
    assert "pip install" not in publish_runs
    assert "write_trusted_verifications.py" not in publish_runs
    assert "refs/heads/main" not in publish_runs

    # Publisher script must remain strictly stdlib-only (zero a4b or third-party imports)
    pub_src = (REPO_ROOT / "scripts" / "publish_trusted_verifications.py").read_text(encoding="utf-8")
    assert "import a4b" not in pub_src and "from a4b" not in pub_src


# ---------------------------------------------------------------- 6. R2 fixes: reconcile, PR publish, closed flip, mutant kills


def test_reconcile_recovers_missed_papers_skips_current_and_prunes_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    stage = tmp_path / "stage"

    p_a, q_a = "PMC0000931", "SYNTH_GENE_A RNA increased in cohort A."
    p_b, q_b = "PMC0000932", "SYNTH_GENE_A RNA increased in cohort B."
    p_c, q_c = "PMC0000933", "SYNTH_GENE_A RNA increased in cohort C."
    _write_entry(papers, p_a, [_bio_claim("c01", quote=q_a)])
    d_b = _write_entry(papers, p_b, [_bio_claim("c01", quote=q_b)])
    _write_entry(
        papers,
        p_c,
        [_bio_claim("c01", sha=sentence_sha256(q_c), anchor="SYNTH_GENE_A RNA increased")],
        access_status="closed_access",
        license_name=None,
    )

    seen_fetches: list[str] = []

    def fake_bundle(pmcid: str, *_a: object, **_kw: object) -> paper_text.ArticleRecord:
        seen_fetches.append(pmcid)
        text_map = {p_a: q_a, p_b: q_b}
        return paper_text.ArticleRecord(
            f"## Results\n{text_map[pmcid]}\n", "fetched", {"pmcid": pmcid}, f"pmc-mirror:{pmcid}.1", [], "CC BY"
        )

    monkeypatch.setattr(paper_check_v02, "fetch_open_access_bundle", fake_bundle)

    # First verify only p_b (simulating missed p_a)
    assert run_trusted_verifications(repo_root=repo, paper_ids=[p_b])["exit_code"] == 0
    assert seen_fetches == [p_b]
    seen_fetches.clear()

    # Reconcile recovers p_a, skips up-to-date p_b and closed_access p_c, and stages only p_a
    rec1 = run_trusted_verifications(repo_root=repo, reconcile=True, stage_dir=stage)
    assert rec1["exit_code"] == 0
    assert seen_fetches == [p_a]
    assert rec1["reconcile_up_to_date_count"] == 2
    assert rec1["updated_artifacts"] == [p_a]
    assert rec1["removed_artifacts"] == []
    manifest1 = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    assert manifest1 == {"schema_version": 1, "updated": [p_a], "removed": []}
    assert (stage / "files" / f"{p_a}.claims.json").is_file()

    # Delete p_b from disk, edit p_a claims, and reconcile again
    import shutil

    seen_fetches.clear()
    shutil.rmtree(d_b)
    a_claims = yaml.safe_load((papers / p_a[:7] / p_a / "claims.yaml").read_text(encoding="utf-8"))
    a_claims["claims"][0]["notes"] = "updated note triggers re-verification"
    (papers / p_a[:7] / p_a / "claims.yaml").write_text(yaml.safe_dump(a_claims, sort_keys=False), encoding="utf-8")

    rec2 = run_trusted_verifications(repo_root=repo, reconcile=True, stage_dir=stage)
    assert rec2["exit_code"] == 0
    assert seen_fetches == [p_a]
    assert rec2["deleted_papers_cleaned"] == [p_b]
    assert rec2["updated_artifacts"] == [p_a]
    assert rec2["removed_artifacts"] == [p_b]
    assert not (vdir / f"{p_b}.claims.json").exists()
    manifest2 = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    assert manifest2 == {"schema_version": 1, "updated": [p_a], "removed": [p_b]}


def test_closed_access_flip_immediately_revokes_machine_verified_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    pid = "PMC0000934"
    sent = "SYNTH_GENE_A RNA increased in nonreuse cohort."
    folder = _write_entry(
        papers,
        pid,
        [_bio_claim("c01", sha=sentence_sha256(sent), anchor="SYNTH_GENE_A RNA increased")],
        access_status="free_to_read_no_reuse",
        license_name="CC-BY-NC-4.0",
    )
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{sent}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
        epmc_licences={pid: "cc by-nc"},
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[pid])["exit_code"] == 0
    raw_claims = (folder / "claims.yaml").read_bytes()
    assert resolve_papers_verification_statuses(papers, verifications_dir=vdir)[f"{pid}.c01"] == "machine_verified"

    # Flip paper.yaml to closed_access without touching claims.yaml (F3): reader immediately rejects machine_verified
    pdoc = yaml.safe_load((folder / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "closed_access"
    pdoc.pop("license", None)
    (folder / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")

    assert read_machine_verifications(pid, vdir, claims_raw=raw_claims, access_status="closed_access") == set()
    assert resolve_papers_verification_statuses(papers, verifications_dir=vdir)[f"{pid}.c01"] == "unverified"

    # check_entry and reconcile both remove the stale artifact for closed_access
    assert (vdir / f"{pid}.claims.json").is_file()
    out_closed = paper_check_v02.check_entry(folder, fetch=True, verifications_dir=vdir)
    assert out_closed["result"] == "not checked"
    assert not (vdir / f"{pid}.claims.json").exists()


def test_publish_bundle_validates_opens_pr_merges_and_dispatches_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    (seed / "trusted_verifications").mkdir()
    stale_id = "PMC0000942"
    (seed / "trusted_verifications" / f"{stale_id}.claims.json").write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": stale_id,
                "claims_content_sha256": "0" * 64,
                "claims": {},
            }
        ),
        encoding="utf-8",
    )
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-q", "origin", "main")

    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(remote), str(checkout)], check=True)

    new_id = "PMC0000941"
    stage = tmp_path / "stage"
    (stage / "files").mkdir(parents=True)
    artifact_bytes = (
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": new_id,
                "claims_content_sha256": "a" * 64,
                "access_status": "open_access_reuse",
                "claims": {f"{new_id}.c01": {"status": "machine_verified", "grounded_quote": True}},
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")
    (stage / "files" / f"{new_id}.claims.json").write_bytes(artifact_bytes)
    (stage / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "updated": [new_id], "removed": [stale_id]}),
        encoding="utf-8",
    )

    class _FakeAPI:
        repo = "Harlan144/Agents4Bio"
        token = "fake-token"

        def __init__(self) -> None:
            self.pr: dict[str, Any] | None = None
            self.merged: list[tuple[int, str]] = []
            self.deleted_branches: list[str] = []
            self.pages_dispatched: list[str] = []
            self.attempts = 0

        def find_open_pr(self, branch: str) -> dict[str, Any] | None:
            return self.pr

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            assert self.pr is not None
            branch = self.pr["head"]["ref"]
            self.pr["head"]["sha"] = _git(remote, "rev-parse", f"refs/heads/{branch}")
            return self.pr

        def create_pr(self, branch: str, title: str, body: str) -> dict[str, Any]:
            head_sha = _git(remote, "rev-parse", f"refs/heads/{branch}")
            self.pr = {
                "number": 88,
                "base": {"ref": "main"},
                "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": self.repo}},
                "user": {"login": "github-actions[bot]"},
                "changed_files": 2,
            }
            return self.pr

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return [
                {"filename": f"trusted_verifications/{new_id}.claims.json", "status": "added"},
                {"filename": f"trusted_verifications/{stale_id}.claims.json", "status": "removed"},
            ]

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            self.attempts += 1
            if self.attempts == 1:
                raise publisher_cli.PublishError("GitHub API PUT merge failed with HTTP 405: Base branch was modified")
            self.merged.append((pr_number, sha))
            return {"merged": True, "sha": sha}

        def delete_branch(self, branch: str) -> None:
            self.deleted_branches.append(branch)

        def dispatch_pages(self, ref: str = "main") -> None:
            self.pages_dispatched.append(ref)

    fake_api = _FakeAPI()
    monkeypatch.setattr(publisher_cli.time, "sleep", lambda *_a: None)
    res = publisher_cli.publish_bundle(
        repo="Harlan144/Agents4Bio",
        stage_dir=stage,
        repo_root=checkout,
        api=fake_api,  # type: ignore[arg-type]
    )
    assert res["published"] is True
    assert res["pr_number"] == 88
    assert res["pages_dispatched"] is True
    assert fake_api.attempts == 2
    assert fake_api.deleted_branches == ["trusted-verifications/update"]
    assert fake_api.pages_dispatched == ["main"]
    assert (checkout / "trusted_verifications" / f"{new_id}.claims.json").is_file()
    assert not (checkout / "trusted_verifications" / f"{stale_id}.claims.json").exists()

    # Tampered staged artifact (bad paper_id or missing hash) must be refused
    bad_stage = tmp_path / "bad_stage"
    (bad_stage / "files").mkdir(parents=True)
    (bad_stage / "files" / f"{new_id}.claims.json").write_text(
        json.dumps({"schema_version": "claim-verification-0.1", "paper_id": "PMC9999999", "claims_content_sha256": "a" * 64, "claims": {}}),
        encoding="utf-8",
    )
    (bad_stage / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "updated": [new_id], "removed": []}),
        encoding="utf-8",
    )
    with pytest.raises(publisher_cli.PublishError, match="paper_id"):
        publisher_cli.load_and_validate_stage_bundle(bad_stage)


def test_gate_merge_dispatches_trusted_verifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")

    pmcid = "PMC0000951"
    cls = gate.FileClassification(
        "new",
        pmcid,
        pmcid[:7],
        f"papers/{pmcid[:7]}/{pmcid}",
        {"paper.yaml": {"filename": f"papers/{pmcid[:7]}/{pmcid}/paper.yaml"}},
    )
    monkeypatch.setattr(
        gate,
        "_verify_for_merge",
        lambda *_a, **_kw: (cls, f"Add paper {pmcid}", "msg", "https://example.invalid/r.git", {}),
    )

    class _MergeAPI:
        def __init__(self) -> None:
            self.pages: list[str] = []
            self.tv: list[tuple[str, dict[str, Any] | None]] = []

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            return {"merged": True, "sha": "a" * 40}

        def get_commit(self, sha: str) -> dict[str, Any]:
            return {"sha": sha, "parents": [], "files": [{"filename": f"papers/{pmcid[:7]}/{pmcid}/paper.yaml"}]}

        def dispatch_pages(self, ref: str = "main") -> None:
            self.pages.append(ref)

        def dispatch_trusted_verifications(self, ref: str = "main", inputs: dict[str, Any] | None = None) -> None:
            self.tv.append((ref, inputs))

    for kind in ("new", "new_with_data", "edit"):
        api = _MergeAPI()
        cls_kind = dataclasses.replace(cls, kind=kind)
        monkeypatch.setattr(
            gate,
            "_verify_for_merge",
            lambda *_a, _c=cls_kind, **_kw: (_c, f"Add paper {pmcid}", "msg", "https://example.invalid/r.git", {}),
        )
        out = gate.run_merge(api, repo, 12, "b" * 40, "pull_request_target")  # type: ignore[arg-type]
        assert out == {"merged": "true", "pages_dispatched": "true"}
        assert api.pages == ["main"]
        assert api.tv == [("main", {"paper_ids": pmcid, "reconcile": "true"})]


def test_mutant_kills_for_hash_mismatch_preflight_direct_check_entry_and_loud_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")

    # 1. Direct read_machine_verifications returns empty on claims hash mismatch
    pid = "PMC0000961"
    quote = "SYNTH_GENE_A RNA increased in cohort one."
    folder = _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{quote}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[pid])["exit_code"] == 0
    assert (vdir / f"{pid}.claims.json").is_file()
    altered_claims = (folder / "claims.yaml").read_bytes() + b"\n# trigger\n"
    # Comments don't change hash, value edit does
    cdoc = yaml.safe_load(altered_claims.decode("utf-8"))
    cdoc["claims"][0]["direction"] = "decrease"
    assert read_machine_verifications(pid, vdir, claims_raw=yaml.safe_dump(cdoc, sort_keys=False).encode("utf-8")) == set()

    # 2. Direct check_paper preflight refusal (extra unexpected file) removes stale artifact
    extra = folder / "unexpected.txt"
    extra.write_text("bad\n", encoding="utf-8")
    assert check_paper.main([str(folder), "--verifications-dir", str(vdir), "--json"]) == 1
    assert not (vdir / f"{pid}.claims.json").exists()
    extra.unlink()

    # 3. Direct check_entry removes artifact on quote failure and format failure
    assert run_trusted_verifications(repo_root=repo, paper_ids=[pid])["exit_code"] == 0
    assert (vdir / f"{pid}.claims.json").is_file()
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord("## Results\nDifferent sentence.\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )
    assert paper_check_v02.check_entry(folder, fetch=True, verifications_dir=vdir)["result"] == "refused"
    assert not (vdir / f"{pid}.claims.json").exists()

    # 4. Misnamed paper_id inside papers/ refuses write_claim_verifications directly AND never deletes another paper's artifact in check_entry
    victim_id = "PMC0000962"
    victim_q = "SYNTH_GENE_A RNA increased in victim study."
    _write_entry(papers, victim_id, [_bio_claim("c01", quote=victim_q)])
    _patch_bundle(
        monkeypatch,
        {victim_id: paper_text.ArticleRecord(f"## Results\n{victim_q}\n", "fetched", {"pmcid": victim_id}, "europepmc", [], None)},
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[victim_id])["exit_code"] == 0
    assert (vdir / f"{victim_id}.claims.json").is_file()

    rogue_dir = _write_entry(papers, "PMC0000963", [_bio_claim("c01", quote="irrelevant")])
    pdoc = yaml.safe_load((rogue_dir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["paper_id"] = victim_id
    pdoc["pmcid"] = victim_id
    (rogue_dir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")

    with pytest.raises(ValueError, match="does not match folder"):
        write_claim_verifications(
            rogue_dir, vdir, {f"{victim_id}.c01": "machine_verified"},
            text_source="fetched", paper_source="europepmc", identity="checked",
        )
    assert paper_check_v02.check_entry(rogue_dir, fetch=True, verifications_dir=vdir)["result"] == "refused"
    assert (vdir / f"{victim_id}.claims.json").is_file()

    # Format refusal inside check_entry also must not delete victim's artifact
    (rogue_dir / "claims.yaml").write_text(
        f"schema_version: {check_paper.NEWEST!r}\npaper_id: PMC0000962\nclaims: []\n",
        encoding="utf-8",
    )
    assert paper_check_v02.check_entry(rogue_dir, fetch=False, verifications_dir=vdir)["result"] == "refused"
    assert (vdir / f"{victim_id}.claims.json").is_file()

    # 5. verify_and_write_paper refused branch removes folder's own stale artifact even if check_paper didn't
    with monkeypatch.context() as m:
        m.setattr("a4b.trusted_verifications._run_check_paper", lambda *_a, **_kw: (1, {"result": "refused", "errors": [{"message": "mocked"}]}))
        res_mocked = verify_and_write_paper(papers / victim_id[:7] / victim_id, vdir)
        assert res_mocked["outcome"] == "removed_on_failure"
        assert not (vdir / f"{victim_id}.claims.json").exists()

    # 6. Loud failures on invalid git diff paths and parse errors in _entry_metadata (F6)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    c0 = _git(repo, "rev-parse", "HEAD")
    bad_folder = papers / "PMC0000" / "PMC9999999"
    bad_folder.mkdir(parents=True, exist_ok=True)
    (bad_folder / "paper.yaml").write_text("x: 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bad shard")
    c1 = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="invalid paper entry path"):
        discover_changed_papers(repo, c0, c1, papers_root=papers)

    (folder / "claims.yaml").write_text(":\n  - [unclosed\n", encoding="utf-8")
    meta_err_rec = verify_and_write_paper(folder, vdir)
    assert meta_err_rec["outcome"] == "refused"
    assert meta_err_rec.get("metadata_errors")


# ---------------------------------------------------------------- 7. R3 fixes: N1-N8 & mutant kills


def test_n1_check_entry_error_preserves_matching_artifact_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    pid = "PMC0000971"
    quote = "SYNTH_GENE_A RNA increased in N1 error cohort."
    _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{quote}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )
    first = run_trusted_verifications(repo_root=repo, paper_ids=[pid])
    assert first["exit_code"] == 0
    art = vdir / f"{pid}.claims.json"
    before = art.read_bytes()

    def broken_fetch(pmcid: str, *_a: object, **_kw: object) -> paper_text.ArticleRecord:
        raise ValueError(f"{pmcid}: synthetic parser crash")

    monkeypatch.setattr(paper_check_v02, "fetch_open_access_bundle", broken_fetch)
    second = run_trusted_verifications(repo_root=repo, paper_ids=[pid])
    assert second["exit_code"] == 1
    assert second["error_count"] == 1
    assert second["refused_count"] == 0
    rec = second["papers"][0]
    assert rec["result"] == "error"
    assert rec["outcome"] == "error"
    assert rec["preserved_existing"] is True
    assert art.is_file() and art.read_bytes() == before


def test_n2_entries_resolver_enforces_access_status_and_uses_preloaded_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"

    pid = "PMC0000972"
    quote = "SYNTH_GENE_A RNA increased in N2 entries cohort."
    folder = _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{quote}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )
    assert run_trusted_verifications(papers_root=papers, verifications_dir=vdir, paper_ids=[pid])["exit_code"] == 0

    # View-entry shape (no 'paper' key, with 'dir') and preloaded access_statuses (0 paper.yaml reads)
    view_entry = {"paper_id": pid, "dir": str(folder), "claims": [{"claim_id": "c01"}]}
    v02_entry = {
        "paper_id": pid,
        "dir": str(folder),
        "paper": {"access_status": "open_access_reuse"},
        "claims": [{"claim_id": "c01"}],
    }
    read_calls = 0
    orig_read_text = Path.read_text

    def count_paper_reads(self: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        if self.name == "paper.yaml":
            read_calls += 1
        return orig_read_text(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", count_paper_reads)
        assert resolve_papers_verification_statuses(
            papers, [view_entry], verifications_dir=vdir, access_statuses={pid: "open_access_reuse"}
        ) == {f"{pid}.c01": "machine_verified"}
        assert resolve_papers_verification_statuses(papers, [v02_entry], verifications_dir=vdir) == {
            f"{pid}.c01": "machine_verified"
        }
        assert read_calls == 0

    # Entries without 'paper' or access_statuses read paper.yaml once and fail closed on closed_access or missing dir/access
    assert resolve_papers_verification_statuses(papers, [view_entry], verifications_dir=vdir) == {
        f"{pid}.c01": "machine_verified"
    }
    assert resolve_papers_verification_statuses(
        papers, [{"paper_id": pid, "claims": [{"claim_id": "c01"}]}], verifications_dir=vdir
    ) == {f"{pid}.c01": "unverified"}

    pdoc = yaml.safe_load((folder / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["access_status"] = "closed_access"
    pdoc.pop("license", None)
    (folder / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    assert resolve_papers_verification_statuses(papers, [view_entry], verifications_dir=vdir) == {
        f"{pid}.c01": "unverified"
    }
    assert resolve_papers_verification_statuses(
        papers, [view_entry], verifications_dir=vdir, access_statuses={pid: "closed_access"}
    ) == {f"{pid}.c01": "unverified"}

    # Artifact with closed_access must never pass even if reader is called with access_status=None
    art_path = vdir / f"{pid}.claims.json"
    art_doc = json.loads(art_path.read_text(encoding="utf-8"))
    art_doc["access_status"] = "closed_access"
    art_path.write_text(json.dumps(art_doc), encoding="utf-8")
    assert read_machine_verifications(pid, vdir, claims_raw=(folder / "claims.yaml").read_bytes(), access_status=None) == set()


def test_n3_publisher_rejects_unreadable_and_malformed_stage_bundles(tmp_path: Path) -> None:
    pid = "PMC0000973"
    valid_doc = {
        "schema_version": "claim-verification-0.1",
        "paper_id": pid,
        "claims_content_sha256": "a" * 64,
        "access_status": "open_access_reuse",
        "claims": {f"{pid}.c01": {"status": "machine_verified", "grounded_quote": True}},
    }

    def make_stage(name: str, payload_bytes: bytes | None = None, manifest: dict[str, Any] | None = None) -> Path:
        sdir = tmp_path / name
        (sdir / "files").mkdir(parents=True, exist_ok=True)
        (sdir / "manifest.json").write_text(
            json.dumps(manifest or {"schema_version": 1, "updated": [pid], "removed": []}),
            encoding="utf-8",
        )
        if payload_bytes is not None:
            (sdir / "files" / f"{pid}.claims.json").write_bytes(payload_bytes)
        return sdir

    bad_cases: list[tuple[str, Path]] = [
        ("empty_key", make_stage("empty_key", json.dumps({**valid_doc, "claims": {"": {"status": "machine_verified"}}}).encode())),
        ("list_rec", make_stage("list_rec", json.dumps({**valid_doc, "claims": {f"{pid}.c01": ["machine_verified"]}}).encode())),
        ("bogus_status", make_stage("bogus_status", json.dumps({**valid_doc, "claims": {f"{pid}.c01": {"status": "bogus"}}}).encode())),
        ("claims_list", make_stage("claims_list", json.dumps({**valid_doc, "claims": ["c01"]}).encode())),
        ("bad_access", make_stage("bad_access", json.dumps({**valid_doc, "access_status": "closed_access"}).encode())),
        ("bad_schema", make_stage("bad_schema", json.dumps({**valid_doc, "schema_version": "bad"}).encode())),
        ("bad_hash", make_stage("bad_hash", json.dumps({**valid_doc, "claims_content_sha256": "xyz"}).encode())),
        ("oversize", make_stage("oversize", (json.dumps(valid_doc) + " " * 1_000_005).encode("utf-8"))),
        ("bad_json", make_stage("bad_json", b"{not-json")),
        ("bad_id", make_stage("bad_id", None, {"schema_version": 1, "updated": ["../evil"], "removed": []})),
        ("overlap", make_stage("overlap", json.dumps(valid_doc).encode(), {"schema_version": 1, "updated": [pid], "removed": [pid]})),
    ]
    sym_stage = make_stage("symlink")
    target_json = tmp_path / "real.json"
    target_json.write_text(json.dumps(valid_doc), encoding="utf-8")
    (sym_stage / "files" / f"{pid}.claims.json").symlink_to(target_json)
    bad_cases.append(("symlink", sym_stage))

    for label, sdir in bad_cases:
        with pytest.raises(publisher_cli.PublishError):
            publisher_cli.load_and_validate_stage_bundle(sdir)
            raise AssertionError(f"expected PublishError for {label}")


def test_n4_runtime_budget_stops_early_and_prioritizes_oldest_stale_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    stage = tmp_path / "stage"

    p_stale, q_stale = "PMC0000974", "SYNTH_GENE_A RNA increased in stale cohort."
    p_old, q_old = "PMC0000975", "SYNTH_GENE_A RNA increased in old cohort."
    p_new, q_new = "PMC0000976", "SYNTH_GENE_A RNA increased in new cohort."

    d_stale = _write_entry(papers, p_stale, [_bio_claim("c01", quote=q_stale)])
    d_old = _write_entry(papers, p_old, [_bio_claim("c01", quote=q_old)])
    d_new = _write_entry(papers, p_new, [_bio_claim("c01", quote=q_new)])

    # Existing stale artifact for p_stale with oldest timestamp (t=100), p_old claims at t=200, p_new claims at t=300
    vdir.mkdir(parents=True, exist_ok=True)
    art_stale = vdir / f"{p_stale}.claims.json"
    art_stale.write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": p_stale,
                "claims_content_sha256": "0" * 64,
                "access_status": "open_access_reuse",
                "claims": {},
            }
        ),
        encoding="utf-8",
    )
    os.utime(art_stale, (100, 100))
    os.utime(d_old / "claims.yaml", (200, 200))
    os.utime(d_new / "claims.yaml", (300, 300))

    processed_order: list[str] = []
    clock = [0.0]

    def fake_verify(edir: Path, out_vdir: Path, *, verify_licence: bool = True) -> dict[str, Any]:
        processed_order.append(edir.name)
        clock[0] += 10.0
        write_claim_verifications(
            edir,
            out_vdir,
            {"c01": "machine_verified"},
            text_source="fetched",
            paper_source="europepmc",
            identity="checked",
        )
        return {
            "paper_id": edir.name,
            "entry_dir": str(edir),
            "access_status": "open_access_reuse",
            "outcome": "written",
            "result": "passed",
            "machine_verified": 1,
            "unverified": 0,
        }

    monkeypatch.setattr(trusted_verifications, "verify_and_write_paper", fake_verify)
    monkeypatch.setattr(trusted_verifications.time, "monotonic", lambda: clock[0])

    res = run_trusted_verifications(
        repo_root=repo,
        reconcile=True,
        stage_dir=stage,
        max_runtime_seconds=15.0,
    )
    assert processed_order == [p_stale, p_old]
    assert res["budget_exhausted"] is True
    assert res["deferred_count"] == 1
    assert res["processed_count"] == 2
    assert res["exit_code"] == 2
    assert res["updated_artifacts"] == [p_stale, p_old]
    assert not (vdir / f"{p_new}.claims.json").exists()
    manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["updated"] == [p_stale, p_old]


def test_n6_n8_publisher_merge_guards_sha_pin_and_retry_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-q", "origin", "main")

    pid = "PMC0000977"
    stage = tmp_path / "stage"
    (stage / "files").mkdir(parents=True)
    (stage / "files" / f"{pid}.claims.json").write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": pid,
                "claims_content_sha256": "b" * 64,
                "access_status": "open_access_reuse",
                "claims": {f"{pid}.c01": {"status": "machine_verified", "grounded_quote": True}},
            }
        ),
        encoding="utf-8",
    )
    (stage / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "updated": [pid], "removed": []}),
        encoding="utf-8",
    )

    # 1. Protected branch names refused
    for bad_branch in ("main", "master", "-flag"):
        with pytest.raises(publisher_cli.PublishError, match="branch"):
            publisher_cli.publish_bundle(repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=seed, branch=bad_branch, dry_run=True)

    # 2. GitHubAPI.merge_pr sends sha and squash in request JSON
    captured: list[dict[str, Any]] = []

    class _FakeResp:
        status = 200

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"merged": True, "sha": "c" * 40}).encode("utf-8")

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeResp:
        captured.append(json.loads(req.data.decode("utf-8")))  # type: ignore[union-attr]
        return _FakeResp()

    with monkeypatch.context() as m:
        m.setattr(urllib.request, "urlopen", fake_urlopen)
        gh = publisher_cli.GitHubAPI("Harlan144/Agents4Bio", "tok")
        gh.merge_pr(5, "c" * 40, "title", "msg")
    assert captured == [{"merge_method": "squash", "sha": "c" * 40, "commit_title": "title", "commit_message": "msg"}]

    # 3. _verify_pr_for_merge rejects bad author, head sha, fork repo, PR paths, previous_filename, changed_files mismatch
    class _PrAPI:
        repo = "Harlan144/Agents4Bio"

        def __init__(self, files: list[dict[str, Any]]) -> None:
            self._files = files

        def list_pr_files(self, _pr_num: int) -> list[dict[str, Any]]:
            return self._files

    good_sha = "d" * 40
    good_files = [{"filename": f"trusted_verifications/{pid}.claims.json", "status": "added"}]
    base_pr = {
        "number": 10,
        "base": {"ref": "main"},
        "head": {"ref": "trusted-verifications/update", "sha": good_sha, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": {"login": "github-actions[bot]"},
        "changed_files": 1,
    }
    assert publisher_cli._verify_pr_for_merge(_PrAPI(good_files), base_pr, "trusted-verifications/update", good_sha) == 10  # type: ignore[arg-type]

    bad_prs = [
        ({**base_pr, "user": {"login": "evil-user"}}, good_files, "author"),
        ({**base_pr, "head": {**base_pr["head"], "sha": "e" * 40}}, good_files, "head SHA"),
        ({**base_pr, "head": {**base_pr["head"], "repo": {"full_name": "evil/fork"}}}, good_files, "head does not match"),
        ({**base_pr, "changed_files": 2}, good_files, "changed_files"),
        ({**base_pr, "changed_files": 0}, [], "no changed files"),
        (base_pr, [{"filename": "papers/PMC0000/PMC0000977/paper.yaml"}], "disallowed path"),
        (base_pr, [{"filename": f"trusted_verifications/{pid}.claims.json", "previous_filename": "README.md"}], "disallowed path"),
    ]
    for bad_pr, files, msg_pat in bad_prs:
        with pytest.raises(publisher_cli.PublishError, match=msg_pat):
            publisher_cli._verify_pr_for_merge(_PrAPI(files), bad_pr, "trusted-verifications/update", good_sha)  # type: ignore[arg-type]

    # 4. Untracked file at repo root is NOT staged; pre-staged disallowed file under trusted_verifications IS refused
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(remote), str(checkout)], check=True)
    (checkout / "untracked_outside.txt").write_text("must not be staged\n", encoding="utf-8")
    (checkout / "trusted_verifications").mkdir(exist_ok=True)
    (checkout / "trusted_verifications" / "bad.txt").write_text("bad\n", encoding="utf-8")
    _git(checkout, "add", "trusted_verifications/bad.txt")
    with pytest.raises(publisher_cli.PublishError, match="unexpected staged paths"):
        publisher_cli.publish_bundle(repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=checkout, token="tok")
    _git(checkout, "reset", "-q", "HEAD", "--", "trusted_verifications/bad.txt")
    (checkout / "trusted_verifications" / "bad.txt").unlink()

    # 5. Stale head.sha on existing PR polls get_pr cleanly, and attempt-2 already_up_to_date closes open bot PR
    class _SyncAPI:
        repo = "Harlan144/Agents4Bio"
        token = "tok"

        def __init__(self) -> None:
            self.pr: dict[str, Any] = {
                "number": 99,
                "base": {"ref": "main"},
                "head": {"ref": "trusted-verifications/update", "sha": "0" * 40, "repo": {"full_name": self.repo}},
                "user": {"login": "github-actions[bot]"},
                "changed_files": 1,
            }
            self.get_calls = 0
            self.fail_merge = False
            self.closed: list[int] = []
            self.deleted: list[str] = []

        def find_open_pr(self, branch: str) -> dict[str, Any] | None:
            return self.pr

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            self.get_calls += 1
            if self.get_calls >= 2:
                self.pr["head"]["sha"] = _git(remote, "rev-parse", "refs/heads/trusted-verifications/update")
            return self.pr

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return [{"filename": f"trusted_verifications/{pid}.claims.json", "status": "added"}]

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            assert "untracked_outside.txt" not in _git(checkout, "show", "--name-only", "--format=", sha).splitlines()
            if self.fail_merge:
                raise publisher_cli.PublishError("GitHub API PUT merge failed with HTTP 405: Base branch was modified")
            return {"merged": True, "sha": sha}

        def close_pr(self, pr_number: int) -> None:
            self.closed.append(pr_number)

        def delete_branch(self, branch: str) -> None:
            self.deleted.append(branch)

        def dispatch_pages(self, ref: str = "main") -> None:
            return None

    monkeypatch.setattr(publisher_cli.time, "sleep", lambda *_a: None)
    sync_api = _SyncAPI()
    pub_res = publisher_cli.publish_bundle(
        repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=checkout, api=sync_api  # type: ignore[arg-type]
    )
    assert pub_res["published"] is True
    assert sync_api.get_calls == 2

    # Simulate main already updated when retry runs (attempt 1 gets HTTP 405, attempt 2 closes bot PR & deletes branch)
    _git(checkout, "push", "-q", "origin", "HEAD:main")
    _git(checkout, "reset", "--hard", "-q", "HEAD~1")
    sync_api.deleted.clear()
    sync_api.fail_merge = True
    up_to_date = publisher_cli.publish_bundle(
        repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=checkout, api=sync_api  # type: ignore[arg-type]
    )
    assert up_to_date == {"published": False, "reason": "already_up_to_date", "updated": 0, "removed": 0}
    assert sync_api.closed == [99]
    assert sync_api.deleted == ["trusted-verifications/update"]


def test_n7_n8_reconcile_edge_cases_non_utf8_and_deleted_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    p_flip, q_flip = "PMC0000981", "SYNTH_GENE_A RNA increased in flip cohort."
    p_closed, q_closed = "PMC0000982", "SYNTH_GENE_A RNA increased in closed cohort."
    p_unknown, q_unknown = "PMC0000983", "SYNTH_GENE_A RNA increased in unknown cohort."
    p_bad_utf8, q_bad_utf8 = "PMC0000984", "SYNTH_GENE_A RNA increased in bad utf8 cohort."
    p_deleted = "PMC0000985"

    d_flip = _write_entry(papers, p_flip, [_bio_claim("c01", quote=q_flip)])
    d_closed = _write_entry(papers, p_closed, [_bio_claim("c01", quote=q_closed)])
    _patch_bundle(
        monkeypatch,
        {
            p_flip: paper_text.ArticleRecord(f"## Results\n{q_flip}\n", "fetched", {"pmcid": p_flip}, "europepmc", [], None),
            p_closed: paper_text.ArticleRecord(f"## Results\n{q_closed}\n", "fetched", {"pmcid": p_closed}, "europepmc", [], None),
        },
        epmc_licences={p_flip: "cc by", p_closed: "cc by"},
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[p_flip, p_closed])["exit_code"] == 0

    # Flip p_flip access_status without changing claims.yaml (reconcile_ignores_stale_access)
    _patch_bundle(
        monkeypatch,
        {p_flip: paper_text.ArticleRecord(f"## Results\n{q_flip}\n", "fetched", {"pmcid": p_flip}, "europepmc", [], None)},
        epmc_licences={p_flip: "cc by-nc"},
    )
    fdoc = yaml.safe_load((d_flip / "paper.yaml").read_text(encoding="utf-8"))
    fdoc["access_status"] = "free_to_read_no_reuse"
    fdoc["license"] = "CC-BY-NC-4.0"
    (d_flip / "paper.yaml").write_text(yaml.safe_dump(fdoc, sort_keys=False), encoding="utf-8")
    cdoc = yaml.safe_load((d_flip / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["claims"][0]["locator"] = {"section": "Results", "sentence_sha256": sentence_sha256(q_flip), "short_anchor": "SYNTH_GENE_A RNA increased"}
    # Keep same claims hash for stale-access check via discover_reconcile_targets before editing claims
    targets_access, _, up_access = discover_reconcile_targets(papers, vdir)
    assert d_flip in targets_access and up_access == 1

    # Flip p_closed to closed_access (reconcile_closed_artifact_not_targeted)
    pdoc_c = yaml.safe_load((d_closed / "paper.yaml").read_text(encoding="utf-8"))
    pdoc_c["access_status"] = "closed_access"
    pdoc_c.pop("license", None)
    (d_closed / "paper.yaml").write_text(yaml.safe_dump(pdoc_c, sort_keys=False), encoding="utf-8")

    # Add unknown access_status paper (reconcile_unknown_access_not_targeted)
    d_unknown = _write_entry(papers, p_unknown, [_bio_claim("c01", quote=q_unknown)], access_status="embargoed")

    # Add non-UTF-8 paper.yaml (N7 + reconcile_meta_error_not_targeted)
    d_bad = _write_entry(papers, p_bad_utf8, [_bio_claim("c01", quote=q_bad_utf8)])
    (d_bad / "paper.yaml").write_bytes(b"\xff\xfe\x00invalid-utf8")

    # Add stale artifact for deleted paper p_deleted
    (vdir / f"{p_deleted}.claims.json").write_text(
        json.dumps({"schema_version": "claim-verification-0.1", "paper_id": p_deleted, "claims_content_sha256": "a" * 64, "claims": {}}),
        encoding="utf-8",
    )

    targets, deleted_ids, up_to_date = discover_reconcile_targets(papers, vdir)
    assert set(targets) == {d_flip, d_closed, d_unknown, d_bad}
    assert deleted_ids == [p_deleted]
    assert up_to_date == 0

    # Write updated locator for p_flip so its re-check passes while p_unknown/p_bad refuse cleanly and p_deleted is cleaned
    (d_flip / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    res = run_trusted_verifications(repo_root=repo, paper_ids=[p_deleted], reconcile=True)
    assert res["exit_code"] == 1
    assert res["deleted_papers_cleaned"] == [p_deleted]
    assert not (vdir / f"{p_deleted}.claims.json").exists()
    assert not (vdir / f"{p_closed}.claims.json").exists()
    assert json.loads((vdir / f"{p_flip}.claims.json").read_text(encoding="utf-8"))["access_status"] == "free_to_read_no_reuse"
    by_id = {r["paper_id"]: r for r in res["papers"]}
    assert by_id[p_bad_utf8]["outcome"] == "refused"
    assert by_id[p_unknown]["outcome"] == "refused"


# ---------------------------------------------------------------- 8. R4 fixes: R3-1, R3-2, R3-3, R3-6, R3-7, N6, N9


def test_r3_1_preflight_io_error_exits_4_and_preserves_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    pid = "PMC0000991"
    quote = "SYNTH_GENE_A RNA increased in R3-1 EIO cohort."
    folder = _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{quote}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )
    first = run_trusted_verifications(repo_root=repo, paper_ids=[pid])
    assert first["exit_code"] == 0
    art = vdir / f"{pid}.claims.json"
    before = art.read_bytes()

    real_open = open
    real_listdir = check_paper.os.listdir

    def eio_claims(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).name == "claims.yaml":
            raise OSError(errno.EIO, "Input/output error")
        return real_open(path, *args, **kwargs)

    def eio_paper_yaml(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).name == "paper.yaml":
            raise OSError(errno.EIO, "Input/output error")
        return real_open(path, *args, **kwargs)

    def eio_listdir_folder(path: Any) -> list[str]:
        if Path(path).name == pid:
            raise OSError(errno.EIO, "Input/output error")
        return real_listdir(path)

    def eio_listdir_reviews(path: Any) -> list[str]:
        if Path(path).name == "reviews":
            raise OSError(errno.EIO, "Input/output error")
        return real_listdir(path)

    (folder / "reviews").mkdir()
    (folder / "reviews" / "alice.yaml").write_text("verdicts: []\n", encoding="utf-8")

    for label, patch_fn in (
        ("open_claims", lambda m: m.setattr(check_paper, "open", eio_claims, raising=False)),
        ("open_paper", lambda m: m.setattr(check_paper, "open", eio_paper_yaml, raising=False)),
        ("listdir_folder", lambda m: m.setattr(check_paper.os, "listdir", eio_listdir_folder)),
        ("listdir_reviews", lambda m: m.setattr(check_paper.os, "listdir", eio_listdir_reviews)),
    ):
        stage = tmp_path / f"stage_{label}"
        with monkeypatch.context() as m:
            patch_fn(m)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = check_paper.main([str(folder), "--verifications-dir", str(vdir), "--json"])
            assert rc == 4, label
            assert json.loads(buf.getvalue())["result"] == "error", label
            assert art.is_file() and art.read_bytes() == before, label

            with contextlib.redirect_stderr(io.StringIO()):
                rep = run_trusted_verifications(repo_root=repo, paper_ids=[pid], stage_dir=stage)
            assert rep["exit_code"] == 1, label
            assert rep["error_count"] == 1, label
            assert rep["refused_count"] == 0, label
            rec = rep["papers"][0]
            assert rec["result"] == "error" and rec["outcome"] == "error", label
            assert rec["preserved_existing"] is True, label
            assert rep["updated_artifacts"] == [] and rep["removed_artifacts"] == [], label
            assert art.is_file() and art.read_bytes() == before, label
            manifest = json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
            assert manifest == {"schema_version": 1, "updated": [], "removed": []}, label


def test_r3_2_r3_3_stale_artifacts_and_explicit_targets_prioritized_and_scan_excluded_from_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    # Explicit target sorts alphabetically AFTER stale target and has NO artifact + newer mtime,
    # while stale target has an artifact and failing targets have NO artifact and older mtimes.
    p_fail_a = "PMC0000901"
    p_fail_b = "PMC0000902"
    p_stale = "PMC0000905"
    p_explicit = "PMC0000999"

    q1 = "SYNTH_GENE_A RNA increased in budget priority cohort."
    q2 = "SYNTH_GENE_A RNA fell in budget priority cohort."
    d_fa = _write_entry(papers, p_fail_a, [_bio_claim("c01", quote=q1)])
    d_fb = _write_entry(papers, p_fail_b, [_bio_claim("c01", quote=q1)])
    d_stale = _write_entry(papers, p_stale, [_bio_claim("c01", quote=q1)])
    d_exp = _write_entry(papers, p_explicit, [_bio_claim("c01", quote=q1)])

    write_claim_verifications(
        d_stale,
        vdir,
        {"c01": "machine_verified"},
        text_source="fetched",
        paper_source="europepmc",
        identity="checked",
    )
    # Edit stale claims so reconcile sees it as stale, and set artifact mtime NEWER than failing entries
    _write_entry(papers, p_stale, [_bio_claim("c01", quote=q1), _bio_claim("c02", quote=q2)])
    os.utime(d_fa / "claims.yaml", (100, 100))
    os.utime(d_fb / "claims.yaml", (110, 110))
    os.utime(vdir / f"{p_stale}.claims.json", (500, 500))
    os.utime(d_exp / "claims.yaml", (900, 900))

    # 1. Explicit target goes FIRST (killing explicit_targets_not_first), then stale artifact, then failing entries
    seen: list[str] = []
    clock = [0.0]
    write_in_fake = [True]
    scan_cost = [0.0]

    orig_discover = trusted_verifications.discover_reconcile_targets

    def timed_discover(p_root: Path, v_dir: Path) -> tuple[list[Path], list[str], int]:
        clock[0] += scan_cost[0]
        return orig_discover(p_root, v_dir)

    def fake_verify(edir: Path, out_vdir: Path, *, verify_licence: bool = True) -> dict[str, Any]:
        seen.append(edir.name)
        clock[0] += 100.0
        if not write_in_fake[0] or edir.name in (p_fail_a, p_fail_b):
            return {"paper_id": edir.name, "entry_dir": str(edir), "outcome": "not_checked", "result": "not checked"}
        write_claim_verifications(
            edir, out_vdir, {"c01": "machine_verified"}, text_source="fetched", paper_source="europepmc", identity="checked"
        )
        return {"paper_id": edir.name, "entry_dir": str(edir), "outcome": "written", "result": "passed"}

    monkeypatch.setattr(trusted_verifications, "discover_reconcile_targets", timed_discover)
    monkeypatch.setattr(trusted_verifications, "verify_and_write_paper", fake_verify)
    monkeypatch.setattr(trusted_verifications.time, "monotonic", lambda: clock[0])

    # With scan fitting inside budget (50s + 2*100s), explicit and stale run while failing targets defer
    scan_cost[0] = 40.0
    rep = run_trusted_verifications(
        repo_root=repo,
        paper_ids=[p_explicit],
        reconcile=True,
        max_runtime_seconds=200.0,
    )
    assert seen == [p_explicit, p_stale]
    assert rep["processed_count"] == 2
    assert rep["deferred_count"] == 2

    # 2. Single wall-clock deadline covers BOTH scan and explicit targets (R4-3)
    seen.clear()
    clock[0] = 0.0
    scan_cost[0] = 500.0
    rep_scan_over = run_trusted_verifications(
        repo_root=repo,
        paper_ids=[p_explicit],
        reconcile=True,
        max_runtime_seconds=150.0,
    )
    assert seen == []
    assert rep_scan_over["processed_count"] == 0
    assert rep_scan_over["deferred_count"] == 3
    assert rep_scan_over["exit_code"] == 2

    seen.clear()
    clock[0] = 0.0
    scan_cost[0] = 0.0
    rep_exp_cap = run_trusted_verifications(
        repo_root=repo,
        paper_ids=[p_explicit, p_fail_a],
        reconcile=True,
        max_runtime_seconds=50.0,
    )
    assert seen == [p_explicit]
    assert rep_exp_cap["deferred_count"] == 2

    # 3. CLI --max-runtime-seconds passes through to run_trusted_verifications (kills cli_budget_dropped)
    seen.clear()
    clock[0] = 0.0
    rc = writer_cli.main(["--repo-root", str(repo), "--reconcile", "--max-runtime-seconds", "50", "--json"])
    assert rc == 2
    assert len(seen) == 1

    # 4. GITHUB_RUN_NUMBER rotates both stale and unverified tiers and alternates tier priority across runs (R4-2)
    _write_entry(papers, p_stale, [_bio_claim("c01", quote=q1), _bio_claim("c02", quote=q2), _bio_claim("c03", quote=q2)])
    write_in_fake[0] = False
    unverified_orders: list[tuple[str, ...]] = []
    for rnum in range(1, 7):
        seen.clear()
        clock[0] = 0.0
        with monkeypatch.context() as m:
            m.setenv("GITHUB_RUN_NUMBER", str(rnum))
            run_trusted_verifications(repo_root=repo, paper_ids=[p_explicit], reconcile=True)
        assert seen[0] == p_explicit
        if rnum % 2 == 1:
            assert seen[1] == p_stale
            unverified_orders.append(tuple(seen[2:]))
        else:
            assert seen[-1] == p_stale
            unverified_orders.append(tuple(seen[1:-1]))
    assert len(set(unverified_orders)) > 1


def test_r3_6_post_check_guard_restores_altered_or_deleted_and_cleans_fresh_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    pid = "PMC0000992"
    quote = "SYNTH_GENE_A RNA increased in R3-6 guard cohort."
    _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{quote}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )

    # Case A & B: existing artifact tampered (keeping same hash) or deleted during error run -> restored, nothing staged
    assert run_trusted_verifications(repo_root=repo, paper_ids=[pid])["exit_code"] == 0
    art = vdir / f"{pid}.claims.json"
    before = art.read_bytes()

    def error_tamper(_edir: Path, out_vdir: Path, **_kw: Any) -> tuple[int, dict[str, Any]]:
        doc = json.loads((out_vdir / f"{pid}.claims.json").read_text(encoding="utf-8"))
        doc["claims"][f"{pid}.c01"]["status"] = "unverified"
        (out_vdir / f"{pid}.claims.json").write_text(json.dumps(doc), encoding="utf-8")
        return 4, {"result": "error", "error_type": "RuntimeError", "message": "tampered"}

    def error_delete(_edir: Path, out_vdir: Path, **_kw: Any) -> tuple[int, dict[str, Any]]:
        (out_vdir / f"{pid}.claims.json").unlink()
        return 4, {"result": "error", "error_type": "RuntimeError", "message": "deleted"}

    def unknown_result(_edir: Path, _out_vdir: Path, **_kw: Any) -> tuple[int, dict[str, Any]]:
        return 4, {"result": "mystery_status"}

    real_replace = trusted_verifications.os.replace
    replace_calls: list[Path] = []

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append(Path(dst))
        real_replace(src, dst)

    for label, stub in (("tamper", error_tamper), ("delete", error_delete), ("unknown", unknown_result)):
        stage = tmp_path / f"stage_{label}"
        replace_calls.clear()
        with monkeypatch.context() as m:
            m.setattr(trusted_verifications.os, "replace", spy_replace)
            m.setattr(trusted_verifications, "_run_check_paper", stub)
            rep = run_trusted_verifications(repo_root=repo, paper_ids=[pid], stage_dir=stage)
        assert rep["exit_code"] == 1, label
        assert rep["papers"][0]["outcome"] == "error", label
        assert rep["updated_artifacts"] == [] and rep["removed_artifacts"] == [], label
        assert art.is_file() and art.read_bytes() == before, label
        if label in ("tamper", "delete"):
            assert art in replace_calls, label

    # Case C: no pre-existing artifact, check_paper writes one, then post-check raises -> removed, nothing staged
    art.unlink()
    orig_run = trusted_verifications._run_check_paper

    def fail_after_write(edir: Path, out_vdir: Path, *, verify_licence: bool = True) -> tuple[int, dict[str, Any]]:
        orig_run(edir, out_vdir, verify_licence=verify_licence)
        raise ValueError("post-check failure")

    def error_after_fresh_write(edir: Path, out_vdir: Path, *, verify_licence: bool = True) -> tuple[int, dict[str, Any]]:
        orig_run(edir, out_vdir, verify_licence=verify_licence)
        return 4, {"result": "error", "error_type": "RuntimeError", "message": "fresh write before error"}

    for label, stub in (("post_raise", fail_after_write), ("fresh_then_error", error_after_fresh_write)):
        stage_c = tmp_path / f"stage_{label}"
        with monkeypatch.context() as m:
            m.setattr(trusted_verifications, "_run_check_paper", stub)
            rep_c = run_trusted_verifications(repo_root=repo, paper_ids=[pid], stage_dir=stage_c)
        assert rep_c["exit_code"] == 1, label
        assert rep_c["papers"][0]["outcome"] == "error", label
        assert not art.exists(), label
        assert rep_c["updated_artifacts"] == [] and rep_c["removed_artifacts"] == [], label


def test_r3_7_n6_n9_resolver_fail_closed_publisher_token_and_retry_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reg: Registry
) -> None:
    # 1. Missing paper.yaml + artifact without access_status fails closed (kills resolver_no_paper_yaml_fails_open)
    papers = tmp_path / "papers"
    vdir = tmp_path / "trusted_verifications"
    pid = "PMC0000993"
    quote = "SYNTH_GENE_A RNA increased in missing paper.yaml cohort."
    folder = _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    write_claim_verifications(
        folder, vdir, {f"{pid}.c01": "machine_verified"}, text_source="fetched", paper_source="europepmc", identity="checked"
    )
    art_path = vdir / f"{pid}.claims.json"
    art_doc = json.loads(art_path.read_text(encoding="utf-8"))
    art_doc.pop("access_status", None)
    art_path.write_text(json.dumps(art_doc), encoding="utf-8")
    (folder / "paper.yaml").unlink()

    view_entry = {"paper_id": pid, "dir": str(folder), "claims": [{"claim_id": "c01"}]}
    assert resolve_papers_verification_statuses(papers, [view_entry], verifications_dir=vdir) == {
        f"{pid}.c01": "unverified"
    }

    # 2. site.disease_data passes access_statuses map (kills site_disease_access_map_dropped)
    from a4b import site as a4b_site

    p_dis = "PMC0000994"
    d_dis = _write_entry(papers, p_dis, [_bio_claim("c01", quote=quote)])
    seen_access_maps: list[Any] = []
    orig_resolve = a4b_site.resolve_papers_verification_statuses

    def spy_resolve(*args: Any, **kwargs: Any) -> dict[str, str]:
        seen_access_maps.append(kwargs.get("access_statuses"))
        return orig_resolve(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(a4b_site, "resolve_papers_verification_statuses", spy_resolve)
        m.setattr(a4b_site, "_stage_views", lambda *_a, **_kw: tmp_path / "staged")
        m.setattr(a4b_site, "disease_view", lambda *_a, **_kw: {"dummy": True})
        m.setattr(a4b_site, "_check_view", lambda *_a, **_kw: None)
        m.setattr(a4b_site, "site_data", lambda *_a, **_kw: {"ok": True})
        loaded = {
            "view_entries": [{"paper_id": p_dis, "dir": str(d_dis), "contexts": {}, "claims": [{"claim_id": "c01"}]}],
            "paper_docs": {p_dis: {"paper_id": p_dis, "access_status": "open_access_reuse"}},
        }
        out_dis = list(
            a4b_site.disease_data(
                [DISEASE], papers, tmp_path, reg=reg, _loaded=loaded, _demo_checked=True, repo_root=tmp_path
            )
        )
    assert len(out_dis) == 1
    assert seen_access_maps == [{p_dis: "open_access_reuse"}]

    # 3. Publisher: token never in git argv (N9), HTTP 405 "not mergeable" retried, stale non-bot PR not closed,
    #    and attempt-2 already_up_to_date with no open PR deletes stale branch (kills 3 N6 mutants)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-q", "origin", "main")

    stage = tmp_path / "stage"
    (stage / "files").mkdir(parents=True)
    (stage / "files" / f"{p_dis}.claims.json").write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": p_dis,
                "claims_content_sha256": "a" * 64,
                "access_status": "open_access_reuse",
                "claims": {f"{p_dis}.c01": {"status": "machine_verified", "grounded_quote": True}},
            }
        ),
        encoding="utf-8",
    )
    (stage / "manifest.json").write_text(
        json.dumps({"schema_version": 1, "updated": [p_dis], "removed": []}), encoding="utf-8"
    )

    secret_token = "ghs_super_secret_token_value"
    expected_b64 = base64.b64encode(f"x-access-token:{secret_token}".encode("ascii")).decode("ascii")
    git_invocations: list[tuple[list[str], dict[str, str] | None]] = []
    real_subprocess_run = publisher_cli.subprocess.run

    def spy_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        git_invocations.append((list(cmd), kwargs.get("env")))
        return real_subprocess_run(cmd, *args, **kwargs)

    class _EdgeAPI:
        repo = "Harlan144/Agents4Bio"
        token = secret_token

        def __init__(self, *, stale_pr: dict[str, Any] | None, fail_times: int) -> None:
            self.stale_pr = stale_pr
            self.fail_times = fail_times
            self.attempts = 0
            self.closed: list[int] = []
            self.deleted: list[str] = []

        def find_open_pr(self, branch: str) -> dict[str, Any] | None:
            return self.stale_pr

        def get_pr(self, pr_number: int) -> dict[str, Any]:
            assert self.stale_pr is not None
            branch = self.stale_pr["head"]["ref"]
            self.stale_pr["head"]["sha"] = _git(remote, "rev-parse", f"refs/heads/{branch}")
            return self.stale_pr

        def create_pr(self, branch: str, title: str, body: str) -> dict[str, Any]:
            head_sha = _git(remote, "rev-parse", f"refs/heads/{branch}")
            self.stale_pr = {
                "number": 101,
                "base": {"ref": "main"},
                "head": {"ref": branch, "sha": head_sha, "repo": {"full_name": self.repo}},
                "user": {"login": "github-actions[bot]"},
                "changed_files": 1,
            }
            return self.stale_pr

        def list_pr_files(self, pr_number: int) -> list[dict[str, Any]]:
            return [{"filename": f"trusted_verifications/{p_dis}.claims.json", "status": "added"}]

        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            self.attempts += 1
            if self.attempts <= self.fail_times:
                raise publisher_cli.PublishError("GitHub API PUT merge failed with HTTP 405: Pull Request is not mergeable")
            return {"merged": True, "sha": sha}

        def close_pr(self, pr_number: int) -> None:
            self.closed.append(pr_number)

        def delete_branch(self, branch: str) -> None:
            self.deleted.append(branch)

        def dispatch_pages(self, ref: str = "main") -> None:
            return None

    monkeypatch.setattr(publisher_cli.time, "sleep", lambda *_a: None)

    # 3a. Token not in git argv, and HTTP 405 "not mergeable" retries cleanly
    co1 = tmp_path / "co1"
    subprocess.run(["git", "clone", "-q", str(remote), str(co1)], check=True)
    api1 = _EdgeAPI(stale_pr=None, fail_times=1)
    with monkeypatch.context() as m:
        m.setattr(publisher_cli.subprocess, "run", spy_run)
        res1 = publisher_cli.publish_bundle(
            repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=co1, api=api1  # type: ignore[arg-type]
        )
    assert res1["published"] is True and api1.attempts == 2
    assert "GIT_CONFIG_COUNT" not in os.environ
    assert "GIT_CONFIG_KEY_0" not in os.environ
    assert "GIT_CONFIG_VALUE_0" not in os.environ
    for cmd_args, cmd_env in git_invocations:
        joined = " ".join(cmd_args)
        assert secret_token not in joined
        assert expected_b64 not in joined
        assert "extraheader" not in joined
        if "push" in cmd_args or "fetch" in cmd_args:
            assert cmd_env is not None and cmd_env is not os.environ
            assert cmd_env.get("GIT_CONFIG_COUNT") == "1"
            assert cmd_env.get("GIT_CONFIG_KEY_0") == "http.https://github.com/.extraheader"
            assert cmd_env.get("GIT_CONFIG_VALUE_0") == f"AUTHORIZATION: basic {expected_b64}"

    # 3b. Attempt 2 already_up_to_date with NO open PR deletes stale branch (kills publisher_stale_branch_not_deleted)
    _git(co1, "push", "-q", "origin", "HEAD:main")
    co2 = tmp_path / "co2"
    subprocess.run(["git", "clone", "-q", str(remote), str(co2)], check=True)
    # Reset co2 back to initial commit so attempt 1 commits and gets 405, then attempt 2 fetches main
    init_sha = _git(co2, "rev-list", "--max-parents=0", "HEAD")
    _git(co2, "reset", "--hard", "-q", init_sha)
    api2 = _EdgeAPI(stale_pr=None, fail_times=3)
    orig_find = api2.find_open_pr
    find_calls = [0]

    def find_none_on_second(branch: str) -> dict[str, Any] | None:
        find_calls[0] += 1
        if find_calls[0] >= 2:
            return None
        return orig_find(branch)

    api2.find_open_pr = find_none_on_second  # type: ignore[method-assign]
    res2 = publisher_cli.publish_bundle(
        repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=co2, api=api2  # type: ignore[arg-type]
    )
    assert res2 == {"published": False, "reason": "already_up_to_date", "updated": 0, "removed": 0}
    assert api2.deleted == ["trusted-verifications/update"]

    # 3c. Attempt 2 already_up_to_date with non-bot PR does NOT close it or delete branch (kills publisher_stale_pr_author_unchecked)
    co3 = tmp_path / "co3"
    subprocess.run(["git", "clone", "-q", str(remote), str(co3)], check=True)
    _git(co3, "reset", "--hard", "-q", init_sha)
    non_bot_pr = {
        "number": 202,
        "base": {"ref": "main"},
        "head": {"ref": "trusted-verifications/update", "sha": "0" * 40, "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": {"login": "some-other-user"},
        "changed_files": 1,
    }
    api3 = _EdgeAPI(stale_pr=non_bot_pr, fail_times=3)

    def fake_create_then_nonbot(_branch: str, _title: str, _body: str) -> dict[str, Any]:
        return non_bot_pr

    # Attempt 1 finds non_bot_pr and fails _verify_pr_for_merge? No: let attempt 1 create a bot PR then get 405,
    # and on attempt 2 find_open_pr returns non_bot_pr when not staged!
    api3_calls = [0]

    def find_bot_then_nonbot(branch: str) -> dict[str, Any] | None:
        api3_calls[0] += 1
        if api3_calls[0] == 1:
            return None
        return non_bot_pr

    api3.find_open_pr = find_bot_then_nonbot  # type: ignore[method-assign]
    res3 = publisher_cli.publish_bundle(
        repo="Harlan144/Agents4Bio", stage_dir=stage, repo_root=co3, api=api3  # type: ignore[arg-type]
    )
    assert res3 == {"published": False, "reason": "already_up_to_date", "updated": 0, "removed": 0}
    assert api3.closed == []
    assert api3.deleted == []


def test_r4_1_r4_4_data_yaml_and_preflight_lstat_repro_io_errors_preserve_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types
    from a4b import data_tables
    from a4b.data_tables import DATA_SCHEMA_VERSION, ingest_table, reproduce_data_entry

    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    pid = "PMC0000995"
    quote = "SYNTH_GENE_A RNA increased in R4-1 data_tables EIO cohort."
    folder = _write_entry(papers, pid, [_bio_claim("c01", quote=quote)])
    (folder / "reviews").mkdir()
    (folder / "reviews" / "alice.yaml").write_text("verdicts: []\n", encoding="utf-8")

    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text(
        "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t1.2e-11\t4.5e-8\n",
        encoding="utf-8",
    )
    feature_map = {"GENE1": "MGI:0000001"}
    spec = {
        "table_id": "TableS1",
        "context_id": "ctx1",
        "experiment_id": "exp1",
        "taxon": HUMAN,
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://pmc.ncbi.nlm.nih.gov/articles/instance/0000001/bin/TableS1.tsv",
            "supplement_filename": "TableS1.tsv",
            "repository": None,
            "accession": None,
            "listed_in_section": None,
            "archive_member": None,
            "sheet": None,
            "cell_range": None,
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    tbl = ingest_table(spec, tsv_path, feature_map=feature_map)
    data_doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": pid,
        "a4b_version": "0.1.0",
        "registry_version": "2026-12-01",
        "environment": {"python": "3.13.1", "pandas": "2.2.3", "openpyxl": "3.1.5", "numpy": "2.1.3"},
        "provenance": {
            "contributor": "fake-author-a",
            "contributor_id": 1001,
            "agent": "fake-agent",
            "model": "fake-model",
            "submitted_at": "2026-12-05T14:20:00Z",
        },
        "skipped_method_performance_claims": 0,
        "tables": [tbl],
    }
    (folder / "data.yaml").write_text(yaml.safe_dump(data_doc, sort_keys=False), encoding="utf-8")
    _, repro_path = reproduce_data_entry(
        folder,
        contributor="bob-repro",
        contributor_id=2002,
        agent="fake-agent",
        model="fake-model",
        table_files={"TableS1": tsv_path},
        feature_map=feature_map,
        repo_root=REPO_ROOT,
    )
    dres = data_tables.check_data_entry(folder, verify_sources=False)
    assert dres["passed"], dres["errors"]

    _patch_bundle(
        monkeypatch,
        {pid: paper_text.ArticleRecord(f"## Results\n{quote}\n", "fetched", {"pmcid": pid}, "europepmc", [], None)},
    )
    assert run_trusted_verifications(repo_root=repo, paper_ids=[pid])["exit_code"] == 0
    art = vdir / f"{pid}.claims.json"
    before = art.read_bytes()

    # 1. Probe 14: EIO on read() inside data_tables for data.yaml and claims.yaml -> exit 4 + error + artifact kept
    real_dt_os = data_tables.os

    class _ReadFails:
        def __init__(self, fh: Any) -> None:
            self._fh = fh

        def read(self, *_a: Any, **_k: Any) -> bytes:
            raise OSError(errno.EIO, "Input/output error")

        def __enter__(self) -> "_ReadFails":
            return self

        def __exit__(self, *_a: Any) -> bool:
            self._fh.close()
            return False

    def make_dt_os_proxy(target_name: str) -> Any:
        proxy = types.ModuleType("os")
        proxy.__dict__.update(real_dt_os.__dict__)

        def fdopen(fd: int, *a: Any, **k: Any) -> Any:
            fh = real_dt_os.fdopen(fd, *a, **k)
            if Path(real_dt_os.readlink(f"/proc/self/fd/{fd}")).name == target_name:
                return _ReadFails(fh)
            return fh

        proxy.fdopen = fdopen  # type: ignore[attr-defined]
        return proxy

    for target_name in ("data.yaml", "claims.yaml"):
        stage = tmp_path / f"stage_dt_{target_name}"
        with monkeypatch.context() as m:
            m.setattr(data_tables, "os", make_dt_os_proxy(target_name))
            with contextlib.redirect_stderr(io.StringIO()):
                rep = run_trusted_verifications(repo_root=repo, paper_ids=[pid], stage_dir=stage)
        assert rep["exit_code"] == 1, target_name
        assert rep["error_count"] == 1 and rep["refused_count"] == 0, target_name
        assert rep["papers"][0]["outcome"] == "error", target_name
        assert rep["papers"][0]["preserved_existing"] is True, target_name
        assert rep["updated_artifacts"] == [] and rep["removed_artifacts"] == [], target_name
        assert art.is_file() and art.read_bytes() == before, target_name

    # 2. Kill the 6 surviving R4 lstat & reproductions preflight mutants
    real_lstat = check_paper.os.lstat
    real_listdir = check_paper.os.listdir

    def lstat_eio_on(name: str, *, on_call: int = 1) -> Any:
        seen_calls = [0]

        def wrapped(path: Any, *a: Any, **kw: Any) -> Any:
            if Path(path).name == name:
                seen_calls[0] += 1
                if seen_calls[0] == on_call:
                    raise OSError(errno.EIO, "Input/output error")
            return real_lstat(path, *a, **kw)

        return wrapped

    def listdir_eio_repro(path: Any) -> list[str]:
        if Path(path).name == "reproductions":
            raise OSError(errno.EIO, "Input/output error")
        return real_listdir(path)

    for label, make_patch in (
        ("lstat_folder", lambda: (lambda m: m.setattr(check_paper.os, "lstat", lstat_eio_on(pid)))),
        ("lstat_claims", lambda: (lambda m: m.setattr(check_paper.os, "lstat", lstat_eio_on("claims.yaml")))),
        ("lstat_review_child", lambda: (lambda m: m.setattr(check_paper.os, "lstat", lstat_eio_on("alice.yaml")))),
        ("listdir_repro", lambda: (lambda m: m.setattr(check_paper.os, "listdir", listdir_eio_repro))),
        ("lstat_repro_child", lambda: (lambda m: m.setattr(check_paper.os, "lstat", lstat_eio_on(repro_path.name)))),
        ("lstat_repro_data", lambda: (lambda m: m.setattr(check_paper.os, "lstat", lstat_eio_on("data.yaml", on_call=2)))),
    ):
        stage = tmp_path / f"stage_{label}"
        with monkeypatch.context() as m:
            make_patch()(m)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = check_paper.main([str(folder), "--verifications-dir", str(vdir), "--json"])
            assert rc == 4, label
            assert json.loads(buf.getvalue())["result"] == "error", label
            assert art.is_file() and art.read_bytes() == before, label

        with monkeypatch.context() as m:
            make_patch()(m)
            with contextlib.redirect_stderr(io.StringIO()):
                rep = run_trusted_verifications(repo_root=repo, paper_ids=[pid], stage_dir=stage)
            assert rep["exit_code"] == 1 and rep["error_count"] == 1 and rep["refused_count"] == 0, label
            assert rep["papers"][0]["preserved_existing"] is True, label
            assert art.is_file() and art.read_bytes() == before, label


def test_r4_2_probe15_stale_failing_never_starves_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    stale_failing = ["PMC0000951", "PMC0000952", "PMC0000953"]
    new_pid = "PMC0000959"
    q1 = "SYNTH_GENE_A RNA rose in R4-2 stale cohort."
    q2 = "SYNTH_GENE_A RNA fell in R4-2 stale cohort."
    for pid in stale_failing:
        d = _write_entry(papers, pid, [_bio_claim("c01", quote=q1)])
        write_claim_verifications(
            d, vdir, {"c01": "machine_verified"}, text_source="fetched", paper_source="europepmc", identity="checked"
        )
        _write_entry(papers, pid, [_bio_claim("c01", quote=q1), _bio_claim("c02", quote=q2)])
    _write_entry(papers, new_pid, [_bio_claim("c01", quote=q1)])

    clock = [0.0]

    def fake_bundle(pmcid: str, *_a: object, **_kw: object) -> paper_text.ArticleRecord:
        clock[0] += 100.0
        if pmcid != new_pid:
            raise paper_text.PaperTextError(f"{pmcid}: synthetic outage")
        return paper_text.ArticleRecord(f"## Results\n{q1}\n", "fetched", {"pmcid": pmcid}, "europepmc", [], None)

    monkeypatch.setattr(paper_check_v02, "fetch_open_access_bundle", fake_bundle)
    monkeypatch.setattr(paper_check_v02, "fetch_epmc_licence", lambda *_a: "cc by")
    monkeypatch.setattr(trusted_verifications.time, "monotonic", lambda: clock[0])

    processed_in_run: list[int] = []
    stale_orders: list[tuple[str, ...]] = []
    for run in (1, 2, 3, 5, 7):
        clock[0] = 0.0
        with monkeypatch.context() as m:
            m.setenv("GITHUB_RUN_NUMBER", str(run))
            rep = run_trusted_verifications(repo_root=repo, reconcile=True, max_runtime_seconds=250.0)
        done = [p["paper_id"] for p in rep["papers"]]
        if new_pid in done:
            processed_in_run.append(run)
        if run % 2 == 1:
            stale_orders.append(tuple(done))
    assert 2 in processed_in_run
    assert (vdir / f"{new_pid}.claims.json").is_file()
    assert len(set(stale_orders)) >= 2


def test_github_run_number_2_rotates_target_selection_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    p_explicit = "PMC0000990"
    stale_ids = ["PMC0000981", "PMC0000982", "PMC0000983"]
    unverified_ids = ["PMC0000984", "PMC0000985", "PMC0000986"]
    q1 = "SYNTH_GENE_A RNA increased in rotation test."
    q2 = "SYNTH_GENE_A RNA decreased in rotation test."

    for idx, pid in enumerate(stale_ids, start=1):
        d = _write_entry(papers, pid, [_bio_claim("c01", quote=q1)])
        write_claim_verifications(
            d, vdir, {"c01": "machine_verified"}, text_source="fetched", paper_source="europepmc", identity="checked"
        )
        _write_entry(papers, pid, [_bio_claim("c01", quote=q1), _bio_claim("c02", quote=q2)])
        os.utime(vdir / f"{pid}.claims.json", (100 + idx * 10, 100 + idx * 10))
    for idx, pid in enumerate(unverified_ids, start=1):
        d = _write_entry(papers, pid, [_bio_claim("c01", quote=q1)])
        os.utime(d / "claims.yaml", (200 + idx * 10, 200 + idx * 10))
    d_exp = _write_entry(papers, p_explicit, [_bio_claim("c01", quote=q1)])
    os.utime(d_exp / "claims.yaml", (900, 900))

    seen: list[str] = []

    def fake_verify(edir: Path, out_vdir: Path, *, verify_licence: bool = True) -> dict[str, Any]:
        seen.append(edir.name)
        return {"paper_id": edir.name, "entry_dir": str(edir), "outcome": "not_checked", "result": "not checked"}

    monkeypatch.setattr(trusted_verifications, "verify_and_write_paper", fake_verify)
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "2")

    run_trusted_verifications(repo_root=repo, paper_ids=[p_explicit], reconcile=True)

    expected_unverified = sorted(unverified_ids, key=lambda pid: hashlib.sha256(f"2:{pid}".encode("utf-8")).hexdigest())
    expected_stale = sorted(stale_ids, key=lambda pid: hashlib.sha256(f"2:{pid}".encode("utf-8")).hexdigest())
    expected_order = [p_explicit, *expected_unverified, *expected_stale]
    assert expected_unverified != unverified_ids or expected_stale != stale_ids
    assert seen == expected_order
