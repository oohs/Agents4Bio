"""KAN-241: the gate recomputes data.yaml and reproduction receipts from the Europe PMC copy of the authors' file.

All network access is stubbed. Fixture data are synthetic (obviously fake gene ids and values)."""

from __future__ import annotations

import copy
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import sys
from types import SimpleNamespace
from typing import Any
import urllib.error
import warnings
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
import a4b.data_tables as dt  # noqa: E402
from a4b import cli  # noqa: E402
from a4b.data_tables import canonical_json_sha256, holder_proof, recompute_data_dir  # noqa: E402
import test_kan187_paper_gate as K187  # noqa: E402
from test_kan199_data_gate import (  # noqa: E402
    FOLDER,
    PMCID,
    SHARD,
    SUPPLEMENT_NAME,
    SUPPLEMENT_TEXT,
    SYNTHETIC_FEATURE_MAP,
    FakeGitHubAPI,
    _fake_stage_with_data,
    _git,
    _init_repo_with_main,
    _make_bare_pr_remote,
    _sample_core_blobs,
    _sample_data_bytes,
    _sample_repro_bytes,
    supplement_package,
)

CLAIM = f"{PMCID}.c001"
ALICE = {"login": "alice-bio", "id": 1001}
BOB = {"login": "bob-data", "id": 2002}
CAROL = {"login": "carol-repro", "id": 3003}


@pytest.fixture(autouse=True)
def switch_on_and_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", True)
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", True)


# ------------------------------------------------------------------ helpers


def _paper_on_main(tmp: Path, *, data: tuple[bytes, Path] | None = None) -> tuple[Path, dict[str, list[dict[str, Any]]]]:
    repo = _init_repo_with_main(tmp / "repo")
    (repo / FOLDER).mkdir(parents=True)
    for name, raw in _sample_core_blobs(contributor=ALICE["login"], claim_id=CLAIM).items():
        (repo / FOLDER / name).write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add paper")
    add_sha = _git(repo, "rev-parse", "HEAD")
    pulls = {add_sha: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha, "user": ALICE}]}
    if data is not None:
        (repo / FOLDER / "data.yaml").write_bytes(data[0])
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Add data")
    return repo, pulls


def _open_pr(
    tmp: Path, repo: Path, number: int, files: dict[str, bytes], author: dict[str, Any],
    pulls: dict[str, list[dict[str, Any]]], status: str = "added",
) -> tuple[FakeGitHubAPI, str, str]:
    tmp.mkdir(parents=True, exist_ok=True)
    remote, head, shas = _make_bare_pr_remote(tmp, repo, number, files)
    changed = [{"filename": rel, "status": status, "sha": sh} for rel, sh in shas.items()]
    pr = {
        "number": number, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
        "user": author, "changed_files": len(changed), "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    return FakeGitHubAPI(pr=pr, files=changed, commit_pulls=pulls), remote, head


def _check(api: FakeGitHubAPI, repo: Path, remote: str, head: str, number: int) -> dict[str, Any]:
    out = gate.run_check(
        api, repo, number, "pull_request_target", expected_sha=head, remote_url=remote,
        allow_local_remote=True, stage_runner=_fake_stage_with_data,
    )
    assert out is not None
    return out


def _reasons(out: dict[str, Any]) -> list[str]:
    return gate.decode_summary(out["summary_b64"])["reasons"]


def _data_with_tampered_claim(tmp: Path) -> bytes:
    raw, _ = _sample_data_bytes(tmp, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
    doc = yaml.safe_load(raw)
    tbl = doc["tables"][0]
    tbl["claim_evidence"][0]["effect_value"] = 9.99
    tbl["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(tbl["claim_evidence"])
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


def _write_dir(tmp: Path, raw: bytes) -> Path:
    d = tmp / "recompute_dir"
    d.mkdir(exist_ok=True)
    (d / "data.yaml").write_bytes(raw)
    return d


def _recompute(tmp: Path, raw: bytes, package: bytes | None = None, holder: int = 7) -> dict[str, Any]:
    return recompute_data_dir(
        _write_dir(tmp, raw), holder, fetcher=lambda pid: package or supplement_package(),
        feature_map=SYNTHETIC_FEATURE_MAP, repo_root=REPO_ROOT,
    )


# ------------------------------------------------------------------ honest entries merge, fabricated ones do not


@pytest.mark.parametrize("claim_id", [None, CLAIM], ids=["computed_top_unclaimed", "claim_lookup"])
def test_honest_entry_merges_with_switch_on(tmp_path: Path, claim_id: str | None) -> None:
    repo, pulls = _paper_on_main(tmp_path)
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=claim_id)
    doc = yaml.safe_load(raw)
    assert bool(doc["tables"][0]["claim_evidence"]) == (claim_id is not None)
    assert bool(doc["tables"][0]["top_unclaimed"]) == (claim_id is None)
    api, remote, head = _open_pr(tmp_path, repo, 10, {f"{FOLDER}/data.yaml": raw}, ALICE, pulls)
    out = _check(api, repo, remote, head, 10)
    assert out["verdict"] == "merge"
    merged = gate.run_merge(api, repo, 10, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert merged["merged"] == "true"


def test_data_the_gate_cannot_reproduce_still_merges(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    tbl = doc["tables"][0]
    tbl["input"]["sha256"] = "1" * 64
    for row in tbl["top_unclaimed"]:
        row.update(effect_value=9.99, p_value=1e-300, p_adjust=1e-290)
    tbl["output_fingerprint"]["top_unclaimed_sha256"] = canonical_json_sha256(tbl["top_unclaimed"])
    fabricated = yaml.safe_dump(doc, sort_keys=False).encode("utf-8")

    res = _recompute(tmp_path, fabricated)
    assert res["status"] == "fail" and "declared input hash" in res["reasons"][0]

    repo, pulls = _paper_on_main(tmp_path)
    api, remote, head = _open_pr(tmp_path, repo, 11, {f"{FOLDER}/data.yaml": fabricated}, ALICE, pulls)
    assert _check(api, repo, remote, head, 11)["verdict"] == "merge"


def test_fabricated_computed_rows_with_the_true_input_hash_are_refused(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    tbl = doc["tables"][0]
    tbl["top_unclaimed"][0].update(effect_value=9.99, p_value=1e-300)
    tbl["output_fingerprint"]["top_unclaimed_sha256"] = canonical_json_sha256(tbl["top_unclaimed"])
    res = _recompute(tmp_path, yaml.safe_dump(doc, sort_keys=False).encode("utf-8"))
    assert res["status"] == "fail"
    assert any("output_fingerprint differs" in r for r in res["reasons"])


def test_fabricated_claim_lookup_value_fails_the_library_recompute_only(tmp_path: Path) -> None:
    res = _recompute(tmp_path, _data_with_tampered_claim(tmp_path))
    assert res["status"] == "fail"
    assert any("effect_value 9.99 differs from the authors' table value" in r for r in res["reasons"])
    repo, pulls = _paper_on_main(tmp_path)
    api, remote, head = _open_pr(tmp_path, repo, 12, {f"{FOLDER}/data.yaml": _data_with_tampered_claim(tmp_path)}, ALICE, pulls)
    assert _check(api, repo, remote, head, 12)["verdict"] == "merge"


def test_claim_row_pointing_at_a_row_outside_the_table_is_refused(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
    doc = yaml.safe_load(raw)
    tbl = doc["tables"][0]
    tbl["claim_evidence"][0]["source_row_index"] = 2
    tbl["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(tbl["claim_evidence"])
    res = _recompute(tmp_path, yaml.safe_dump(doc, sort_keys=False).encode("utf-8"))
    assert res["status"] == "fail" and "is not in the authors' table at that row" in " ".join(res["reasons"])


def test_values_within_tolerance_pass_and_beyond_fail(tmp_path: Path) -> None:
    def with_effect(value: float) -> bytes:
        raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
        doc = yaml.safe_load(raw)
        tbl = doc["tables"][0]
        tbl["claim_evidence"][0]["effect_value"] = value
        tbl["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(tbl["claim_evidence"])
        return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")

    assert _recompute(tmp_path, with_effect(1.42 * (1 + dt.RECOMPUTE_REL_TOL / 10)))["status"] == "ok"
    assert _recompute(tmp_path, with_effect(1.42 * (1 + dt.RECOMPUTE_REL_TOL * 100)))["status"] == "fail"
    assert dt._close_or_both_none(None, None) and not dt._close_or_both_none(None, 0.0)


@pytest.mark.parametrize("kind", ["archive_member", "geo", "zenodo"])
def test_repository_and_archive_member_tables_merge(tmp_path: Path, kind: str) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    src = doc["tables"][0]["source"]
    if kind == "archive_member":
        src["archive_member"] = "inner.tsv"
    elif kind == "geo":
        src.update(kind="paper_named_repository", repository="GEO", accession="GSE000001",
                   listed_in_section="Data Availability", source_uri="https://ftp.ncbi.nlm.nih.gov/geo/x.tsv")
    else:
        src.update(kind="paper_named_repository", repository="Zenodo", accession="10.5281/zenodo.1234567",
                   listed_in_section="Data Availability", source_uri="https://zenodo.org/records/1234567/files/x.tsv")
    raw = yaml.safe_dump(doc, sort_keys=False).encode("utf-8")
    assert _recompute(tmp_path, raw)["status"] == "flag"

    repo, pulls = _paper_on_main(tmp_path)
    api, remote, head = _open_pr(tmp_path, repo, 13, {f"{FOLDER}/data.yaml": raw}, ALICE, pulls)
    assert _check(api, repo, remote, head, 13)["verdict"] == "merge"
    gate.run_merge(api, repo, 13, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert len(api.merged_calls) == 1


def test_xlsx_table_is_recomputed(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["gene", "log2FoldChange", "lfcSE", "pvalue", "padj"])
    ws.append(["GENE1", 1.42, 0.21, 1.2e-11, 4.5e-8])
    buf = io.BytesIO()
    wb.save(buf)
    xlsx = buf.getvalue()
    spec = {
        "table_id": "TableS2_XLSX", "context_id": "CTX_DEMO", "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090", "feature_namespace": "gene_symbol",
        "source": {"kind": "pmc_supplement", "source_uri": dt.epmc_supplement_uri(PMCID),
                   "supplement_filename": "TableS2.xlsx", "repository": None, "accession": None,
                   "listed_in_section": None, "archive_member": None, "sheet": "Sheet1", "cell_range": None,
                   "encoding": None, "decimal_separator": "."},
        "columns": {"feature": "gene", "effect_metric": "log2FC", "effect_value": "log2FoldChange", "se": "lfcSE",
                    "p_value": "pvalue", "p_adjust": "padj", "author_hit_flag": None},
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    (tmp_path / "TableS2.xlsx").write_bytes(xlsx)
    tbl = dt.ingest_table(spec, tmp_path / "TableS2.xlsx", claim_evidence=None, feature_map=SYNTHETIC_FEATURE_MAP)
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    doc["tables"] = [tbl]
    res = _recompute(tmp_path, yaml.safe_dump(doc, sort_keys=False).encode("utf-8"), supplement_package({"TableS2.xlsx": xlsx}))
    assert res["status"] == "ok" and res["tables"][0]["holder_proof"] == holder_proof(xlsx, 7)


PILOT_FOLDERS = ["papers/PMC1147/PMC11474080", "papers/PMC4041/PMC4041451", "papers/PMC9396/PMC9396789"]


def test_the_three_pilot_papers_cite_the_mirror_and_pass_the_source_uri_rule() -> None:
    """The pilots cite the open-data mirror. The source_uri rule accepts it, so the gate goes on to the
    Europe PMC fetch (stubbed here as unreachable) instead of refusing the entry."""
    def unreachable(pid: str) -> bytes:
        raise dt.SourceVerificationUnavailable("stubbed")

    pilots = [REPO_ROOT / ln / "data.yaml" for ln in PILOT_FOLDERS]
    assert len(pilots) == 3 and all(p.is_file() for p in pilots)
    for path in pilots:
        doc = yaml.safe_load(path.read_text())
        for tbl in doc["tables"]:
            src = tbl["source"]
            assert src["source_uri"].rsplit("/", 1)[1] == src["supplement_filename"], path
            assert src["source_uri"] != dt.epmc_supplement_uri(doc["paper_id"]), path
        res = recompute_data_dir(path.parent, 1, fetcher=unreachable,
                                 feature_map=SYNTHETIC_FEATURE_MAP, repo_root=REPO_ROOT)
        assert res["status"] == "not_checked", path
        assert not any("source_uri must be" in r for r in res["reasons"]), path


MIRROR_NAME = SUPPLEMENT_NAME


def _mirror(pmcid: str = PMCID, version: str = "1", name: str = MIRROR_NAME) -> str:
    return f"https://pmc-oa-opendata.s3.amazonaws.com/{pmcid}.{version}/{name}"


def _with_uris(tmp: Path, *uris: str) -> dict[str, Any]:
    raw, _ = _sample_data_bytes(tmp, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    first = doc["tables"][0]
    assert first["source"]["supplement_filename"] == MIRROR_NAME
    doc["tables"] = []
    for i, uri in enumerate(uris):
        tbl = copy.deepcopy(first)
        tbl["table_id"] = f"{first['table_id']}_{i}"
        tbl["source"]["source_uri"] = uri
        doc["tables"].append(tbl)
    return _recompute(tmp, yaml.safe_dump(doc, sort_keys=False).encode("utf-8"))


def _refused_for_uri(res: dict[str, Any]) -> bool:
    return res["status"] == "fail" and "source_uri" in res["reasons"][0] and res["tables"] == []


def test_mirror_uri_with_matching_pmcid_and_file_name_passes_the_source_uri_rule(tmp_path: Path) -> None:
    for version in ("1", "2", "10"):
        assert not _refused_for_uri(_with_uris(tmp_path, _mirror(version=version))), version


BAD_MIRRORS = {
    "other_pmcid": _mirror(pmcid="PMC1234567"),
    "other_file": _mirror(name="other.tsv"),
    "lower_pmcid": _mirror(pmcid=PMCID.lower()),
    "upper_name": _mirror(name=SUPPLEMENT_NAME.upper()),
    "upper_host": _mirror().replace("pmc-oa", "PMC-OA"),
    "port": _mirror().replace(".com/", ".com:443/"),
    "query": _mirror() + "?x=1",
    "fragment": _mirror() + "#x",
    "trailing_slash": _mirror() + "/",
    "leading_space": " " + _mirror(),
    "trailing_space": _mirror() + " ",
    "http": _mirror().replace("https", "http"),
    "version_leading_zero": _mirror(version="01"),
    "version_zero": _mirror(version="0"),
    "missing_version": f"https://pmc-oa-opendata.s3.amazonaws.com/{PMCID}/{MIRROR_NAME}",
    "non_ascii_digit": _mirror(version="\u0661"),
    "percent_encoded_name": _mirror(name=SUPPLEMENT_NAME.replace("_", "%5F", 1) if "_" in SUPPLEMENT_NAME
                                    else SUPPLEMENT_NAME.replace(".", "%2E", 1)),
    "extra_segment": _mirror(name="x/" + SUPPLEMENT_NAME),
    "other_bucket": _mirror().replace("pmc-oa-opendata", "other-bucket"),
}


@pytest.mark.parametrize("uri", list(BAD_MIRRORS.values()), ids=list(BAD_MIRRORS))
def test_malformed_mirror_uri_fails_the_source_uri_rule(tmp_path: Path, uri: str) -> None:
    res = _with_uris(tmp_path, uri)
    assert _refused_for_uri(res)
    if "source_uri must be" in res["reasons"][0]:
        assert "pmc-oa-opendata.s3.amazonaws.com" in res["reasons"][0] and "europepmc" in res["reasons"][0]


def test_europe_pmc_and_mirror_tables_mix_and_one_bad_table_fails_the_document(tmp_path: Path) -> None:
    epmc = dt.epmc_supplement_uri(PMCID)
    assert not _refused_for_uri(_with_uris(tmp_path, epmc, _mirror()))
    res = _with_uris(tmp_path, epmc, _mirror(), _mirror(pmcid="PMC1234567"))
    assert _refused_for_uri(res) and res["reasons"][0].endswith("_2")


# ------------------------------------------------------------------ receipts


def _main_with_data_by_alice(tmp: Path) -> tuple[Path, dict[str, list[dict[str, Any]]], bytes, Path]:
    raw, tsv = _sample_data_bytes(tmp, contributor=ALICE["login"], contributor_id=ALICE["id"])
    repo, pulls = _paper_on_main(tmp, data=(raw, tsv))
    return repo, pulls, raw, tsv


def test_honest_receipt_merges(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"])
    rel = f"{FOLDER}/reproductions/{CAROL['login']}.yaml"
    api, remote, head = _open_pr(tmp_path, repo, 20, {rel: receipt}, CAROL, pulls)
    out = _check(api, repo, remote, head, 20)
    assert out["verdict"] == "merge", _reasons(out)
    gate.run_merge(api, repo, 20, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert len(api.merged_calls) == 1


def _copied_receipt(raw: bytes, login: str, uid: int, *, holder: str | None = None, **overrides: Any) -> bytes:
    d = yaml.safe_load(raw)
    t = d["tables"][0]
    entry = {
        "table_id": t["table_id"], "upstream_status": "matched", "status": "match",
        "input_sha256": t["input"]["sha256"], "output_sha256": t["output_fingerprint"]["sha256"],
        "claim_evidence_sha256": t["output_fingerprint"]["claim_evidence_sha256"],
        "top_unclaimed_sha256": t["output_fingerprint"]["top_unclaimed_sha256"],
    }
    if holder is not None:
        entry["holder_proof"] = holder
    entry.update(overrides)
    rec = {
        "data_schema_version": d["data_schema_version"], "paper_id": d["paper_id"], "a4b_version": d["a4b_version"],
        "registry_version": d["registry_version"],
        "provenance": {"contributor": login, "contributor_id": uid, "agent": "x", "model": "x",
                       "reproduced_at": "2026-12-05T15:00:00Z"},
        "tables": [entry],
    }
    return yaml.safe_dump(rec, sort_keys=False).encode("utf-8")


def _stage_with_real_check_data(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
    out, problems = _fake_stage_with_data(repo_root, cls, raw_blobs)
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td) / cls.pmcid
        (folder / "reproductions").mkdir(parents=True)
        (folder / "data.yaml").write_bytes((repo_root / cls.folder / "data.yaml").read_bytes())
        for rel, raw in raw_blobs.items():
            if rel.startswith("reproductions/"):
                (folder / rel).write_bytes(raw)
        res = dt.check_data_entry(folder, repo_root=REPO_ROOT)
    return out, problems + [str(e) for e in res["errors"]]


def _receipt_pr(tmp_path: Path, number: int, make_receipt: Any, author: dict[str, Any] = CAROL, name: str | None = None):
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    rel = f"{FOLDER}/reproductions/{name or author['login']}.yaml"
    api, remote, head = _open_pr(tmp_path, repo, number, {rel: make_receipt(raw)}, author, pulls)
    return repo, remote, head, api


def _check_real(api: FakeGitHubAPI, repo: Path, remote: str, head: str, number: int) -> dict[str, Any]:
    out = gate.run_check(
        api, repo, number, "pull_request_target", expected_sha=head, remote_url=remote,
        allow_local_remote=True, stage_runner=_stage_with_real_check_data,
    )
    assert out is not None
    return out


def test_receipt_without_holder_proof_merges(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _copied_receipt(raw, "other-checker", 999001)
    rel = f"{FOLDER}/reproductions/other-checker.yaml"
    api, remote, head = _open_pr(tmp_path, repo, 21, {rel: receipt}, {"login": "other-checker", "id": 999001}, pulls)
    assert _check_real(api, repo, remote, head, 21)["verdict"] == "merge"


def test_mismatch_receipt_merges_and_the_entry_is_then_disputed(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    bad = _sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"], force_mismatch=True)
    assert yaml.safe_load(bad)["tables"][0]["status"] == "mismatch"
    rel = f"{FOLDER}/reproductions/{CAROL['login']}.yaml"
    api, remote, head = _open_pr(tmp_path, repo, 30, {rel: bad}, CAROL, pulls)
    assert _check_real(api, repo, remote, head, 30)["verdict"] == "merge"
    gate.run_merge(api, repo, 30, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert len(api.merged_calls) == 1

    (repo / FOLDER / "reproductions").mkdir()
    (repo / FOLDER / "reproductions" / f"{CAROL['login']}.yaml").write_bytes(bad)
    res = dt.check_data_entry(repo / FOLDER, repo_root=REPO_ROOT)
    assert res["passed"] is True
    assert {v["status"] for v in res["verification_status"].values()} == {"disputed"}


@pytest.mark.parametrize("override", [
    {"upstream_status": "upstream_file_changed", "status": "upstream_file_changed"},
    {"upstream_status": "upstream_file_unavailable", "status": "upstream_file_unavailable"},
    {"status": "mismatch", "top_unclaimed_sha256": "0" * 64},
    {"status": "mismatch", "input_sha256": "0" * 64},
])
def test_receipt_may_record_any_status(tmp_path: Path, override: dict[str, Any]) -> None:
    repo, remote, head, api = _receipt_pr(tmp_path, 24, lambda raw: _copied_receipt(raw, CAROL["login"], CAROL["id"], **override))
    assert _check_real(api, repo, remote, head, 24)["verdict"] == "merge"


def test_receipt_under_a_name_other_than_the_author_is_refused(tmp_path: Path) -> None:
    repo, remote, head, api = _receipt_pr(
        tmp_path, 25, lambda raw: _copied_receipt(raw, CAROL["login"], CAROL["id"]), name="someone-else"
    )
    out = _check_real(api, repo, remote, head, 25)
    assert out["verdict"] == "fail" and any("must match pull request author" in r for r in _reasons(out))


def test_receipt_with_another_login_or_id_inside_is_refused(tmp_path: Path) -> None:
    for i, (login, uid) in enumerate((("not-carol", CAROL["id"]), (CAROL["login"], 4242))):
        (tmp_path / f"w{i}").mkdir()
        repo, remote, head, api = _receipt_pr(tmp_path / f"w{i}", 26 + i, lambda raw: _copied_receipt(raw, login, uid))
        out = _check_real(api, repo, remote, head, 26 + i)
        assert out["verdict"] == "fail" and any("provenance.contributor" in r for r in _reasons(out)), i


def test_receipt_listing_an_unknown_or_repeated_table_is_refused(tmp_path: Path) -> None:
    def unknown(raw: bytes) -> bytes:
        doc = yaml.safe_load(_copied_receipt(raw, CAROL["login"], CAROL["id"]))
        doc["tables"][0]["table_id"] = "NoSuchTable"
        return yaml.safe_dump(doc, sort_keys=False).encode()

    def repeated(raw: bytes) -> bytes:
        doc = yaml.safe_load(_copied_receipt(raw, CAROL["login"], CAROL["id"]))
        doc["tables"].append(copy.deepcopy(doc["tables"][0]))
        return yaml.safe_dump(doc, sort_keys=False).encode()

    for i, make in enumerate((unknown, repeated)):
        (tmp_path / f"t{i}").mkdir()
        repo, remote, head, api = _receipt_pr(tmp_path / f"t{i}", 27 + i, make)
        out = _check_real(api, repo, remote, head, 27 + i)
        assert out["verdict"] == "fail" and any("table_id" in r for r in _reasons(out)), i


def test_receipt_edits_renames_and_extra_files_are_refused(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _copied_receipt(raw, CAROL["login"], CAROL["id"])
    rel = f"{FOLDER}/reproductions/{CAROL['login']}.yaml"
    other = f"{FOLDER}/reproductions/dave.yaml"
    sha = "0" * 40
    added = {"filename": rel, "status": "added", "sha": sha}
    for files, kind, why in (
        ([{"filename": rel, "status": "modified", "sha": sha}], "fail", "append-only"),
        ([{"filename": rel, "status": "removed", "sha": sha}], "fail", "append-only"),
        ([{"filename": rel, "status": "renamed", "previous_filename": other, "sha": sha}], "fail", "disallowed rename"),
        ([added, {"filename": f"{FOLDER}/paper.yaml", "status": "modified", "sha": sha}], "fail", "unsupported file status"),
        ([added, {"filename": other, "status": "added", "sha": sha}], "fail", "unsupported added file set"),
        ([added, {"filename": "README.md", "status": "added", "sha": sha}], "fail", "non-paper path"),
    ):
        cls = gate.classify_pr_files(files, len(files), repo)
        assert cls.kind == kind and cls.reasons, files
        assert why in " ".join(cls.reasons), (files, cls.reasons)


def test_receipt_is_never_merged_from_an_issue_comment_event(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _copied_receipt(raw, CAROL["login"], CAROL["id"])
    rel = f"{FOLDER}/reproductions/{CAROL['login']}.yaml"
    api, remote, head = _open_pr(tmp_path, repo, 26, {rel: receipt}, CAROL, pulls)
    with pytest.raises(gate.GateError, match="never merged from an issue_comment"):
        gate._verify_for_merge(
            api, repo, 26, head, "issue_comment", comment_id=1, remote_url=remote, allow_local_remote=True,
        )
    assert api.merged_calls == []


@pytest.mark.parametrize("kind", ["new_with_data", "data_add", "own_data_edit"])
def test_data_prs_are_never_merged_from_an_issue_comment_event(tmp_path: Path, kind: str) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
    if kind == "new_with_data":
        repo = _init_repo_with_main(tmp_path / "repo")
        pulls: dict[str, Any] = {}
        core = {f"{FOLDER}/{k}": v for k, v in _sample_core_blobs(contributor=ALICE["login"], claim_id=CLAIM).items()}
        files, status = {**core, f"{FOLDER}/data.yaml": raw}, "added"
    elif kind == "data_add":
        repo, pulls = _paper_on_main(tmp_path)
        files, status = {f"{FOLDER}/data.yaml": raw}, "added"
    else:
        repo, pulls, _, _ = _main_with_data_by_alice(tmp_path)
        edited, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
        files, status = {f"{FOLDER}/data.yaml": edited}, "modified"
    api, remote, head = _open_pr(tmp_path, repo, 29, files, ALICE, pulls, status=status)
    api.comments_by_id[1] = {"user": {"login": "repo-owner", "id": 999}, "body": f"approve {head}"}
    with pytest.raises(gate.GateError, match="never merged from an issue_comment"):
        gate._verify_for_merge(
            api, repo, 29, head, "issue_comment", comment_id=1, remote_url=remote, allow_local_remote=True,
            owner_login="repo-owner",
        )
    assert api.merged_calls == []


def test_receipt_checked_against_data_v1_is_refused_after_v2_lands(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _copied_receipt(raw, CAROL["login"], CAROL["id"])
    rel = f"{FOLDER}/reproductions/{CAROL['login']}.yaml"
    api, remote, head = _open_pr(tmp_path, repo, 28, {rel: receipt}, CAROL, pulls)
    assert _check_real(api, repo, remote, head, 28)["verdict"] == "merge"
    (repo / FOLDER / "data.yaml").write_bytes(raw + b"# v2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Data v2")
    with pytest.raises(gate.GateError, match="changed on main since this branch diverged"):
        gate.run_merge(api, repo, 28, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []


def test_self_reproduction_is_still_refused(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _copied_receipt(raw, ALICE["login"], ALICE["id"])
    rel = f"{FOLDER}/reproductions/{ALICE['login']}.yaml"
    api, remote, head = _open_pr(tmp_path, repo, 25, {rel: receipt}, ALICE, pulls)
    out = _check(api, repo, remote, head, 25)
    assert out["verdict"] == "fail" and any("self-reproduction refused" in r for r in _reasons(out))


# ------------------------------------------------------------------ per-account receipt cap


def _commit_receipts(repo: Path, uid: int, n: int, *, old: bool = False, start: int = 0) -> None:
    env = dict(os.environ)
    if old:
        env["GIT_COMMITTER_DATE"] = "2020-01-01T00:00:00Z"
        env["GIT_AUTHOR_DATE"] = "2020-01-01T00:00:00Z"
    for i in range(start, start + n):
        pmcid = f"PMC77700{i:02d}"
        rel = repo / "papers" / pmcid[:7] / pmcid / "reproductions" / f"lab-{uid}-{i}.yaml"
        rel.parent.mkdir(parents=True, exist_ok=True)
        rel.write_text(yaml.safe_dump({"paper_id": pmcid, "provenance": {"contributor": f"lab-{uid}-{i}", "contributor_id": uid}}))
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", f"receipt {i}"], check=True, env=env)


def test_receipt_cap_counts_numeric_id_in_the_last_day(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    _commit_receipts(repo, CAROL["id"], 3, old=True)
    _commit_receipts(repo, 4004, 9, start=10)
    _commit_receipts(repo, CAROL["id"], gate.DATA_RECEIPT_CAP_PER_DAY - 1, start=20)
    assert gate.count_receipts_by_id(repo, CAROL["id"]) == gate.DATA_RECEIPT_CAP_PER_DAY - 1
    receipt = _sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"])
    rel = f"{FOLDER}/reproductions/{CAROL['login']}.yaml"
    api, remote, head = _open_pr(tmp_path / "ok", repo, 40, {rel: receipt}, CAROL, pulls)
    assert _check(api, repo, remote, head, 40)["verdict"] == "merge"
    _commit_receipts(repo, CAROL["id"], 1, start=40)
    api, remote, head = _open_pr(tmp_path / "over", repo, 41, {rel: receipt}, CAROL, pulls)
    out = _check(api, repo, remote, head, 41)
    assert out["verdict"] == "fail" and "reproduction cap reached" in _reasons(out)[0]
    with pytest.raises(gate.GateError, match="reproduction cap reached"):
        gate._verify_for_merge(api, repo, 41, head, "pull_request_target", remote_url=remote, allow_local_remote=True)


# ------------------------------------------------------------------ who may add data


def test_data_added_by_someone_other_than_the_paper_contributor_is_flagged(tmp_path: Path) -> None:
    repo, pulls = _paper_on_main(tmp_path)
    raw, _ = _sample_data_bytes(tmp_path, contributor=BOB["login"], contributor_id=BOB["id"])
    api, remote, head = _open_pr(tmp_path, repo, 50, {f"{FOLDER}/data.yaml": raw}, BOB, pulls)
    out = _check(api, repo, remote, head, 50)
    assert out["verdict"] == "flag"
    api_unknown = FakeGitHubAPI(pr=api.pr, files=api.files, commit_pulls={})
    assert _check(api_unknown, repo, remote, head, 50)["verdict"] == "flag"


# ------------------------------------------------------------------ switch off, merge-time binding, recompute job


def test_with_the_switches_off_every_data_pull_request_is_flagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", False)
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", False)
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"])
    api, remote, head = _open_pr(tmp_path, repo, 60, {f"{FOLDER}/reproductions/{CAROL['login']}.yaml": receipt}, CAROL, pulls)
    out = _check(api, repo, remote, head, 60)
    assert out["verdict"] == "flag"
    with pytest.raises(gate.GateError, match="classification is 'flag'"):
        gate.run_merge(api, repo, 60, head, "pull_request_target", remote_url=remote, allow_local_remote=True)


def test_report_has_no_recompute_downgrade() -> None:
    api = K187.FakeGitHubAPI(pr={"number": 7, "state": "open", "merged": False, "head": {"sha": "a" * 40}})
    summary = gate.encode_summary({"verdict": "merge", "mode": "data_add", "pmcid": PMCID, "reasons": [], "body_hash": "a" * 12})
    with pytest.raises(TypeError):
        gate.run_report(api, 7, "merge", "a" * 40, PMCID, summary, merge_result="skipped", recompute_result="failure")


def test_gate_has_no_recompute_subcommand_or_job() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text())
    assert "recompute" not in wf["jobs"]
    assert "recompute" not in json.dumps(wf)
    assert "merge" not in wf["jobs"]
    assert "secrets." not in json.dumps(wf)
    assert wf["jobs"]["gate"]["permissions"] == {"contents": "read", "pull-requests": "read", "actions": "read"}
    uses = [str(s.get("uses", "")) for j in wf["jobs"].values() for s in j["steps"]]
    assert all("/restore@" in u for u in uses if u.startswith("actions/cache"))
    assert not any("download-artifact" in u for u in uses)
    for gone in ("run_recompute", "run_head_check", "DATA_RECOMPUTER", "_receipt_problems", "_recompute_pr_data", "_main_data_blob"):
        assert not hasattr(gate, gone)
    with pytest.raises(gate.GateError):
        gate.validate_output_token("recomputed_sha", "")


# ------------------------------------------------------------------ fetch and unpack hardening


def _zip_of(members: dict[str, bytes], *, symlink: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, raw in members.items():
            zf.writestr(name, raw)
        if symlink:
            info = zipfile.ZipInfo(symlink)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "target")
    return buf.getvalue()


HOSTILE_CASES = ["bomb_member", "bomb_total", "too_many", "traversal", "absolute", "missing", "duplicate", "symlink", "corrupt"]


def _hostile_package(monkeypatch: pytest.MonkeyPatch, case: str) -> bytes:
    good = SUPPLEMENT_TEXT.encode("utf-8")
    monkeypatch.setattr(dt, "MAX_SUPPLEMENT_MEMBER_BYTES", 4096)
    monkeypatch.setattr(dt, "MAX_SUPPLEMENT_TOTAL_BYTES", 10_000)
    monkeypatch.setattr(dt, "MAX_SUPPLEMENT_MEMBERS", 3)
    if case == "duplicate":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf, warnings.catch_warnings():
            warnings.simplefilter("ignore")
            zf.writestr(SUPPLEMENT_NAME, good)
            zf.writestr(SUPPLEMENT_NAME, good)
        return buf.getvalue()
    return {
        "bomb_member": _zip_of({SUPPLEMENT_NAME: b"0" * 50_000}),
        "bomb_total": _zip_of({SUPPLEMENT_NAME: good, "pad.bin": b"0" * 9000, "pad2.bin": b"0" * 9000}),
        "too_many": _zip_of({SUPPLEMENT_NAME: good, "a": b"1", "b": b"2", "c": b"3"}),
        "traversal": _zip_of({SUPPLEMENT_NAME: good, "../evil.sh": b"x"}),
        "absolute": _zip_of({SUPPLEMENT_NAME: good, "/etc/evil": b"x"}),
        "missing": _zip_of({"other.tsv": good}),
        "symlink": _zip_of({SUPPLEMENT_NAME: good}, symlink="link.tsv"),
        "corrupt": b"PK\x03\x04 not a zip",
    }[case]


@pytest.mark.parametrize("case", HOSTILE_CASES)
def test_hostile_packages_end_in_not_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    assert _recompute(tmp_path, raw, _hostile_package(monkeypatch, case))["status"] == "fail"


def test_a_data_pull_request_merges_with_network_refused_and_the_recomputer_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])

    monkeypatch.setattr(dt, "recompute_data_dir", lambda *a, **k: pytest.fail("the gate must not recompute data"))
    repo, pulls = _paper_on_main(tmp_path)
    api, remote, head = _open_pr(tmp_path, repo, 80, {f"{FOLDER}/data.yaml": raw}, ALICE, pulls)
    assert _check(api, repo, remote, head, 80)["verdict"] == "merge"


def test_nested_archives_next_to_the_declared_file_do_not_block_it(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    pkg = _zip_of({SUPPLEMENT_NAME: SUPPLEMENT_TEXT.encode(), "extra.zip": b"PK", "more.gz": b"x"})
    assert _recompute(tmp_path, raw, pkg)["status"] == "ok"


def test_wrong_file_hash_ends_in_not_merge(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    res = _recompute(tmp_path, raw, supplement_package({SUPPLEMENT_NAME: SUPPLEMENT_TEXT.encode().replace(b"1.42", b"1.43")}))
    assert res["status"] == "fail" and "declared input hash" in res["reasons"][0]


class _FakeResp:
    def __init__(self, raw: bytes) -> None:
        self._buf = io.BytesIO(raw)

    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)


def _stub_opener(monkeypatch: pytest.MonkeyPatch, behaviour: Any) -> list[str]:
    urls: list[str] = []

    def opener_open(req: Any, timeout: float = 0) -> Any:
        urls.append(req.full_url)
        return behaviour()

    monkeypatch.setattr(dt.urllib.request, "build_opener", lambda *h: SimpleNamespace(open=opener_open))
    return urls


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", code, "x", {}, io.BytesIO(b""))  # type: ignore[arg-type]


def test_fetch_uses_only_the_fixed_europe_pmc_route(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = _stub_opener(monkeypatch, lambda: _FakeResp(b"zipbytes"))
    assert dt.fetch_epmc_supplement_zip("PMC123") == b"zipbytes"
    assert urls == ["https://www.ebi.ac.uk/europepmc/webservices/rest/PMC123/supplementaryFiles"]
    for bad in ("PMC1/../x", "http://evil/x", "", "pmc1", "PMC1?x=1"):
        with pytest.raises(dt.DataTableError):
            dt.fetch_epmc_supplement_zip(bad)
    assert len(urls) == 1


def test_fetch_installs_a_handler_that_refuses_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(dt.urllib.request, "build_opener", lambda *h: (seen.extend(h), SimpleNamespace(open=lambda r, timeout=0: _FakeResp(b"x")))[1])
    dt.fetch_epmc_supplement_zip("PMC123")
    assert any(isinstance(h, dt._NoRedirect) for h in seen)
    assert dt._NoRedirect().redirect_request() is None


@pytest.mark.parametrize("failure", ["http500", "http429", "redirect", "timeout", "urlerror", "oserror"])
def test_fetch_failures_are_never_a_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    def boom() -> Any:
        raise {
            "http500": _http_error(500), "http429": _http_error(429), "redirect": _http_error(302),
            "timeout": TimeoutError("slow"), "urlerror": urllib.error.URLError("down"), "oserror": OSError("reset"),
        }[failure]

    _stub_opener(monkeypatch, boom)
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    res = recompute_data_dir(_write_dir(tmp_path, raw), 1, feature_map=SYNTHETIC_FEATURE_MAP, repo_root=REPO_ROOT)
    assert res["status"] == "not_checked" and res["tables"] == []


def test_http_404_and_oversize_download_are_refusals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    _stub_opener(monkeypatch, lambda: (_ for _ in ()).throw(_http_error(404)))
    res = recompute_data_dir(_write_dir(tmp_path, raw), 1, feature_map=SYNTHETIC_FEATURE_MAP, repo_root=REPO_ROOT)
    assert res["status"] == "fail"

    monkeypatch.setattr(dt, "MAX_SUPPLEMENT_ZIP_BYTES", 1000)
    _stub_opener(monkeypatch, lambda: _FakeResp(b"0" * 5000))
    with pytest.raises(dt.HostileInputError):
        dt.fetch_epmc_supplement_zip("PMC123", max_bytes=1000)
    res = recompute_data_dir(_write_dir(tmp_path, raw), 1, fetcher=lambda pid: dt.fetch_epmc_supplement_zip(pid, max_bytes=1000),
                             feature_map=SYNTHETIC_FEATURE_MAP, repo_root=REPO_ROOT)
    assert res["status"] == "fail"


def test_fetch_deadline_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Slow(_FakeResp):
        def read(self, n: int = -1) -> bytes:
            return b"x"

    ticks = iter(range(0, 10_000, 100))
    monkeypatch.setattr(dt, "time", SimpleNamespace(monotonic=lambda: float(next(ticks))))
    _stub_opener(monkeypatch, lambda: _Slow(b""))
    with pytest.raises(dt.SourceVerificationUnavailable, match="TimeoutError"):
        dt.fetch_epmc_supplement_zip("PMC123", timeout=5.0)


def test_nothing_is_written_outside_a_temp_dir(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    before = sorted(p.name for p in tmp_path.iterdir())
    _recompute(tmp_path, raw)
    after = sorted(p.name for p in tmp_path.iterdir())
    assert after == sorted(set(before) | {"recompute_dir"})
    assert sorted(p.name for p in (tmp_path / "recompute_dir").iterdir()) == ["data.yaml"]


# ------------------------------------------------------------------ the isolated child and the CLI


def test_cli_recompute_data_prints_json_and_fails_when_unchecked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    d = _write_dir(tmp_path, raw)

    def down(pmcid: str) -> bytes:
        raise dt.SourceVerificationUnavailable("down")

    monkeypatch.setattr(dt, "fetch_epmc_supplement_zip", down)
    assert cli.main(["recompute-data", str(d), "--holder-id", "5"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "not_checked"


def test_reproduce_data_entry_writes_the_holder_proof(tmp_path: Path) -> None:
    raw, tsv = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    rec = yaml.safe_load(_sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"]))
    assert rec["tables"][0]["holder_proof"] == holder_proof(tsv.read_bytes(), CAROL["id"])
    schema = json.loads((REPO_ROOT / "schema" / "data_v0.1" / "reproduction.schema.json").read_text())
    assert dt._validate_json_schema(rec, schema) == []
    bad = copy.deepcopy(rec)
    bad["tables"][0]["holder_proof"] = "xyz"
    assert dt._validate_json_schema(bad, schema)


def test_registry_index_is_built_once_per_taxon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[str] = []

    def fake_index(taxon: str, repo_root: Path | None = None) -> dict[str, tuple[str, str]]:
        built.append(taxon)
        return {"gene1": ("MGI:0000001", "GENE1")}

    monkeypatch.setattr(dt, "_build_registry_feature_index", fake_index)
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    second = copy.deepcopy(doc["tables"][0])
    second["table_id"] = "TableS1_again"
    doc["tables"].append(second)
    res = recompute_data_dir(
        _write_dir(tmp_path, yaml.safe_dump(doc, sort_keys=False).encode("utf-8")), 7,
        fetcher=lambda pid: supplement_package(), repo_root=REPO_ROOT,
    )
    assert res["status"] == "ok" and len(res["tables"]) == 2
    assert built == ["NCBITaxon:10090"]


# ------------------------------------------------------------------ KAN-241 fix round


def test_no_absolute_tolerance_b1(tmp_path: Path) -> None:
    close = dt._close_or_both_none
    assert not close(1e-300, 9e-13) and not close(0.0, 9e-13) and not close(9.1e-13, 9e-13)
    assert close(9e-13, 9e-13) and close(9.000000001e-13, 9e-13) and close(0.0, 0.0)
    for typical in (1.2e-11, 0.1 + 0.2, 4.5e-8, 1.42):
        assert close(yaml.safe_load(yaml.safe_dump(typical)), typical)

    tsv = "gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.42\t0.21\t9e-13\t4.5e-8\n".encode()
    pkg = supplement_package({SUPPLEMENT_NAME: tsv})
    (tmp_path / SUPPLEMENT_NAME).write_bytes(tsv)
    sample, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
    base = yaml.safe_load(sample)
    t = base["tables"][0]
    spec = {k: t[k] for k in ("table_id", "context_id", "experiment_id", "taxon", "feature_namespace", "source", "columns", "row_filters", "low_mapping_reason")}
    ce = copy.deepcopy(t["claim_evidence"])
    ce[0]["p_value"] = 9e-13

    def declared(value: float) -> bytes:
        rec = dt.ingest_table(spec, tmp_path / SUPPLEMENT_NAME, claim_evidence=copy.deepcopy(ce), feature_map=SYNTHETIC_FEATURE_MAP)
        rows = copy.deepcopy(ce)
        rows[0]["p_value"] = value
        rec["claim_evidence"] = rows
        rec["output_fingerprint"]["claim_evidence_sha256"] = canonical_json_sha256(rows)
        return yaml.safe_dump({**base, "tables": [rec]}, sort_keys=False).encode()

    assert _recompute(tmp_path, declared(9e-13), pkg)["status"] == "ok"
    assert _recompute(tmp_path, declared(9.000000001e-13), pkg)["status"] == "ok"
    for bad in (1e-300, 0.0, 9.1e-13):
        assert _recompute(tmp_path, declared(bad), pkg)["status"] == "fail", bad


def test_source_uri_must_be_the_europe_pmc_uri_the_gate_fetches_b2(tmp_path: Path) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    doc = yaml.safe_load(raw)
    assert doc["tables"][0]["source"]["source_uri"] == dt.epmc_supplement_uri(PMCID)
    assert _recompute(tmp_path, raw)["status"] == "ok"
    for bad in (
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC1111111/bin/unrelated.xlsx",
        f"https://pmc-oa-opendata.s3.amazonaws.com/{PMCID}.1/other.tsv",
        dt.epmc_supplement_uri("PMC1111111"),
    ):
        doc["tables"][0]["source"]["source_uri"] = bad
        res = _recompute(tmp_path, yaml.safe_dump(doc, sort_keys=False).encode(), holder=1)
        assert res["status"] == "fail" and res["tables"] == []
        assert res["reasons"] == [
            f"source_uri must be {dt.epmc_supplement_uri(PMCID)} or "
            f"https://pmc-oa-opendata.s3.amazonaws.com/{PMCID}.<version>/<supplement_filename> "
            "for every recomputed table: TableS1_DE"
        ]


def test_reproduce_downloads_the_file_the_gate_uses_b2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    pdir = tmp_path / "paper"
    pdir.mkdir()
    (pdir / "data.yaml").write_bytes(raw)
    asked: list[str] = []
    monkeypatch.setattr(dt, "fetch_epmc_supplement_zip", lambda pmcid: (asked.append(pmcid), supplement_package())[1])
    monkeypatch.setattr(dt, "fetch_allowlisted_source", lambda *a, **k: pytest.fail("source_uri must not be fetched"))
    rec, _ = dt.reproduce_data_entry(
        pdir, contributor=CAROL["login"], contributor_id=CAROL["id"], fetch_remote=True,
        feature_map=SYNTHETIC_FEATURE_MAP, repo_root=REPO_ROOT, write_receipt=False,
    )
    assert asked == [PMCID]
    assert rec["tables"][0]["upstream_status"] == "matched"
    assert rec["tables"][0]["holder_proof"] == holder_proof(SUPPLEMENT_TEXT.encode(), CAROL["id"])


def test_reproduction_receipts_go_to_owner_review_whatever_the_data_switch_b3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", False)
    assert gate.DATA_AUTO_MERGE is True
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"])
    api, remote, head = _open_pr(tmp_path, repo, 90, {f"{FOLDER}/reproductions/{CAROL['login']}.yaml": receipt}, CAROL, pulls)
    out = _check(api, repo, remote, head, 90)
    assert out["verdict"] == "flag"
    assert _reasons(out) == ["reproduction receipts need owner review"]
    with pytest.raises(gate.GateError, match="classification is 'flag'"):
        gate.run_merge(api, repo, 90, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []

    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", False)
    assert _check(api, repo, remote, head, 90)["verdict"] == "flag"


def test_data_prs_still_follow_the_data_switch_when_receipts_are_off_b3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", False)
    repo, pulls = _paper_on_main(tmp_path)
    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    api, remote, head = _open_pr(tmp_path, repo, 91, {f"{FOLDER}/data.yaml": raw}, ALICE, pulls)
    assert _check(api, repo, remote, head, 91)["verdict"] == "merge"
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", False)
    out = _check(api, repo, remote, head, 91)
    assert out["verdict"] == "flag" and _reasons(out) == ["data files need owner review"]


def _stage_reporting_orphans(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]):
    out, problems = _fake_stage_with_data(repo_root, cls, raw_blobs)
    known = {c["claim_id"] for c in out["docs"]["claims"]["claims"]}
    out["check_data"]["orphaned_claims"] = [
        {"table_id": t["table_id"], "claim_id": ce["claim_id"], "status": "orphaned"}
        for t in out["docs"]["data"]["tables"] for ce in t["claim_evidence"] if ce["claim_id"] not in known
    ]
    return out, problems


@pytest.mark.parametrize("kind", ["new_with_data", "data_add", "data_edit"])
def test_orphan_claim_id_fails_every_data_pull_request_m1(tmp_path: Path, kind: str) -> None:
    orphan = f"{PMCID}.c999"
    good_raw, good_tsv = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
    bad_raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=orphan)
    if kind == "new_with_data":
        repo = _init_repo_with_main(tmp_path / "repo")
        pulls: dict[str, Any] = {}
        core = {f"{FOLDER}/{k}": v for k, v in _sample_core_blobs(contributor=ALICE["login"], claim_id=CLAIM).items()}
        files, status = {**core, f"{FOLDER}/data.yaml": bad_raw}, "added"
    elif kind == "data_add":
        repo, pulls = _paper_on_main(tmp_path)
        files, status = {f"{FOLDER}/data.yaml": bad_raw}, "added"
    else:
        repo, pulls = _paper_on_main(tmp_path, data=(good_raw, good_tsv))
        files, status = {f"{FOLDER}/data.yaml": bad_raw}, "modified"
    api, remote, head = _open_pr(tmp_path, repo, 92, files, ALICE, pulls, status=status)
    out = gate.run_check(api, repo, 92, "pull_request_target", expected_sha=head, remote_url=remote,
                         allow_local_remote=True, stage_runner=_stage_reporting_orphans)
    assert out is not None and out["verdict"] == "fail", gate.decode_summary(out["summary_b64"])["reasons"]
    assert _reasons(out) == [f"claim_evidence names claim_id(s) not in claims.yaml: {orphan}"]


def test_data_edit_in_a_folder_with_receipts_goes_to_owner_review_m2(tmp_path: Path) -> None:
    repo, pulls, raw, tsv = _main_with_data_by_alice(tmp_path)
    receipt = _sample_repro_bytes(raw, tsv, tmp_path, contributor=CAROL["login"], contributor_id=CAROL["id"])
    rdir = repo / FOLDER / "reproductions"
    rdir.mkdir()
    (rdir / f"{CAROL['login']}.yaml").write_bytes(receipt)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add receipt")
    edited, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
    api, remote, head = _open_pr(tmp_path, repo, 93, {f"{FOLDER}/data.yaml": edited}, ALICE, pulls, status="modified")
    out = _check(api, repo, remote, head, 93)
    assert out["verdict"] == "flag" and "has reproduction receipts" in _reasons(out)[0]

    (tmp_path / "clean").mkdir()
    clean, cpulls, _, _ = _main_with_data_by_alice(tmp_path / "clean")
    api2, remote2, head2 = _open_pr(tmp_path / "clean", clean, 94, {f"{FOLDER}/data.yaml": edited}, ALICE, cpulls, status="modified")
    assert _check(api2, clean, remote2, head2, 94)["verdict"] == "merge"


def _flaky(monkeypatch: pytest.MonkeyPatch, *behaviours: Any) -> list[int]:
    calls: list[int] = []

    def behave() -> Any:
        calls.append(1)
        b = behaviours[len(calls) - 1]
        if isinstance(b, BaseException):
            raise b
        return b

    _stub_opener(monkeypatch, behave)
    return calls


@pytest.mark.parametrize("first", [TimeoutError("read timed out"), urllib.error.URLError("reset"), ConnectionResetError("reset")])
def test_fetch_retries_once_after_a_timeout_or_connection_error(monkeypatch: pytest.MonkeyPatch, first: BaseException) -> None:
    calls = _flaky(monkeypatch, first, _FakeResp(b"zipbytes"))
    assert dt.fetch_epmc_supplement_zip("PMC123") == b"zipbytes"
    assert len(calls) == 2


def test_fetch_gives_up_after_the_second_failure_and_never_retries_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _flaky(monkeypatch, TimeoutError("a"), TimeoutError("b"), _FakeResp(b"late"))
    with pytest.raises(dt.SourceVerificationUnavailable):
        dt.fetch_epmc_supplement_zip("PMC123")
    assert len(calls) == 2
    for code in (404, 429, 500):
        calls = _flaky(monkeypatch, _http_error(code), _FakeResp(b"late"))
        with pytest.raises(dt.DataTableError):
            dt.fetch_epmc_supplement_zip("PMC123")
        assert len(calls) == 1


def test_fetch_limits() -> None:
    assert dt.SUPPLEMENT_TIMEOUT_S == 120.0 and dt.MAX_SUPPLEMENT_ZIP_BYTES == 64 * 1024 * 1024
    assert dt.MAX_SUPPLEMENT_MEMBER_BYTES == 25 * 1024 * 1024


def test_gunzipped_member_is_capped_at_the_member_cap_l5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gzip

    raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
    t = yaml.safe_load(raw)["tables"][0]
    spec = {k: t[k] for k in ("table_id", "context_id", "experiment_id", "taxon", "feature_namespace", "source", "columns", "row_filters", "low_mapping_reason")}
    spec["source"]["supplement_filename"] = "TableS1.tsv.gz"
    body = SUPPLEMENT_TEXT.encode() + b"\t1\t1\t1\t1\n" * 2000
    (tmp_path / "TableS1.tsv.gz").write_bytes(gzip.compress(body))
    assert dt.ingest_table(spec, tmp_path / "TableS1.tsv.gz", feature_map=SYNTHETIC_FEATURE_MAP)["input"]["bytes"] > 0
    monkeypatch.setattr(dt, "MAX_SUPPLEMENT_MEMBER_BYTES", len(body) - 1)
    with pytest.raises(dt.HostileInputError, match="Gzip"):
        dt.ingest_table(spec, tmp_path / "TableS1.tsv.gz", feature_map=SYNTHETIC_FEATURE_MAP)


@pytest.mark.parametrize("kind", ["data_add", "data_edit"])
def test_data_add_and_data_edit_merge_with_network_refused_and_no_tokens(tmp_path: Path, kind: str) -> None:
    if kind == "data_add":
        repo, pulls = _paper_on_main(tmp_path)
        raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"])
        api, remote, head = _open_pr(tmp_path, repo, 95, {f"{FOLDER}/data.yaml": raw}, ALICE, pulls)
    else:
        repo, pulls, _, _ = _main_with_data_by_alice(tmp_path)
        edited, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=CLAIM)
        api, remote, head = _open_pr(tmp_path, repo, 95, {f"{FOLDER}/data.yaml": edited}, ALICE, pulls, status="modified")
    assert _check(api, repo, remote, head, 95)["verdict"] == "merge"
    gate.run_merge(api, repo, 95, head, "pull_request_target", remote_url=remote, allow_local_remote=True)
    assert len(api.merged_calls) == 1
