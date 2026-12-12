"""KAN-123 Phase 2: ChEMBL-to-ChEBI drug ID mapping and repeatable quarterly Open Targets import."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import import_open_targets_quarterly as q_cli  # noqa: E402
from a4b._common import (  # noqa: E402
    load_chembl_to_chebi_crosswalk,
    normalise_chebi_id,
    normalise_chembl_id,
    releases_equivalent,
    validate_quarterly_release,
)
from a4b.cli import main as cli_main  # noqa: E402
from a4b.compiler import (  # noqa: E402
    compile_edge_views,
    disease_query,
    drug_query,
    render_disease_query,
)
from a4b.disease_view import disease_view, render_disease_view  # noqa: E402
from a4b.imports import (  # noqa: E402
    LAYERS,
    SCHEMAS,
    build_open_targets_tables,
    read_table,
)
from a4b.ot_quarterly import (  # noqa: E402
    import_open_targets_quarterly,
    verify_quarterly_release_dir,
    verify_quarterly_release_root,
)
from a4b.registry import Registry, load_chembl_to_chebi_from_registry_dir  # noqa: E402
from ot_synth_fixture import stage_synth_kan129_papers, with_synth_ot_registry  # noqa: E402

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = "MONDO:9999001"
DISEASE_ALT = "MONDO:9999002"
TSC2 = "ENSG99900000001"
FKBP1A = "ENSG99900000003"
MAPPED_CHEMBL = "CHEMBL537"
MAPPED_CHEBI = "CHEBI:17594"
UNMAPPED_CHEMBL = "CHEMBL9990003"

pytestmark = pytest.mark.usefixtures("no_network")


def _resign_raw_slice(raw_dir: Path) -> None:
    manifest = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
    for req in manifest["requests"]:
        fname = req["file"]
        manifest["sha256"][fname] = hashlib.sha256((raw_dir / fname).read_bytes()).hexdigest()
    (raw_dir / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")


def _make_raw_slice(
    dest: Path,
    *,
    release: str = "2026-03",
    disease_raw: str = "MONDO_9999001",
    disease_name: str = "synthetic fixture condition A",
    tsc2_eva_score: float | None = None,
    add_mapped_drug: bool = True,
    mapped_drug_id_field: str = "id",
    mapped_drug_raw_id: str = MAPPED_CHEMBL,
) -> Path:
    shutil.copytree(FIXTURE, dest)
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    manifest["release"] = release
    manifest["disease_id"] = disease_raw

    meta_doc = json.loads((dest / "meta.json").read_text(encoding="utf-8"))
    parts = release.replace("-", ".").split(".")
    meta_doc["response"]["data"]["meta"]["dataVersion"] = {
        "year": parts[0][-2:],
        "month": parts[1],
        "iteration": parts[2] if len(parts) > 2 else None,
    }
    (dest / "meta.json").write_text(json.dumps(meta_doc, indent=1), encoding="utf-8")

    assoc_doc = json.loads((dest / "associations.json").read_text(encoding="utf-8"))
    assoc_doc["response"]["data"]["disease"]["id"] = disease_raw
    assoc_doc["response"]["data"]["disease"]["name"] = disease_name
    if tsc2_eva_score is not None:
        tsc2_row = next(
            r for r in assoc_doc["response"]["data"]["disease"]["associatedTargets"]["rows"]
            if r["target"]["id"] == TSC2
        )
        for ds in tsc2_row["datasourceScores"]:
            if ds["id"] == "eva":
                ds["score"] = tsc2_eva_score
    (dest / "associations.json").write_text(json.dumps(assoc_doc, indent=1), encoding="utf-8")

    drugs_doc = json.loads((dest / "drugs.json").read_text(encoding="utf-8"))
    drugs_doc["response"]["data"]["disease"]["id"] = disease_raw
    if add_mapped_drug:
        cands = drugs_doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"]
        drug_obj: dict[str, Any] = {
            "name": "SYNTH HYDROQUINONE",
            "drugType": "Small molecule",
            "maximumClinicalStage": "APPROVAL",
            "mechanismsOfAction": {
                "rows": [
                    {
                        "actionType": "INHIBITOR",
                        "mechanismOfAction": "Synthetic target C inhibitor",
                        "references": [{"source": "PubMed", "ids": ["99999901"]}],
                        "targets": [{"id": FKBP1A, "approvedSymbol": "SYNTH_GENE_C"}],
                    }
                ]
            },
        }
        drug_obj[mapped_drug_id_field] = mapped_drug_raw_id
        cands.append({
            "id": "syn-cand-mapped",
            "maxClinicalStage": "PHASE_2",
            "drug": drug_obj,
            "clinicalReports": [
                {
                    "id": "syn-nct-mapped-aact",
                    "source": "ClinicalTrials.gov",
                    "provider": "AACT",
                    "origin": "CLINICAL_TRIAL",
                    "type": "INDICATION",
                    "clinicalStage": "PHASE_2",
                    "url": "https://example.org/synthetic/clinical/syn-nct-mapped-aact",
                },
                {
                    "id": "syn-chembl-mapped",
                    "source": "DailyMed",
                    "provider": "ChEMBL",
                    "origin": "DRUG_LABEL",
                    "type": "INDICATION",
                    "clinicalStage": "APPROVAL",
                    "url": "https://example.org/synthetic/clinical/syn-chembl-mapped",
                },
            ],
        })
        drugs_doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["count"] = len(cands)
    (dest / "drugs.json").write_text(json.dumps(drugs_doc, indent=1), encoding="utf-8")

    for ev_file in sorted(dest.glob("evidence_*.json")):
        edoc = json.loads(ev_file.read_text(encoding="utf-8"))
        edoc["variables"]["id"] = disease_raw
        if disease_raw != "MONDO_9999001":
            for ev_row in edoc["response"]["data"]["disease"]["evidences"]["rows"]:
                ev_row["id"] = f"{disease_raw.lower()}-{ev_row['id']}"
        (dest / ev_file.name).write_text(json.dumps(edoc, indent=1), encoding="utf-8")
    for req in manifest["requests"]:
        if req["kind"] == "evidence":
            req["variables"]["id"] = disease_raw

    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    _resign_raw_slice(dest)
    return dest


def _view_rows(views_dir: Path, layer: str, table: str = "edges") -> list[dict[str, Any]]:
    conn = sqlite3.connect(views_dir / f"edges_{layer}.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]
    finally:
        conn.close()


def _make_contributed_contradiction(
    path: Path,
    *,
    assertion_id: str = "a4b-contrib-contradiction-1",
    original_source: str = "a4b_contributor_test",
    licence_layer: str = "open_core",
    licence: str = "CC BY 4.0",
) -> Path:
    row = {n: None for n in SCHEMAS["assertions"].names}
    row.update(
        assertion_id=assertion_id,
        subject_id=TSC2,
        subject_type="gene",
        subject_name="SYNTH_GENE_A",
        object_id=DISEASE,
        object_type="disease",
        object_name="synthetic fixture condition A",
        relationship_type="not_associated_with",
        relationship_source="not_associated_with",
        original_source=original_source,
        aggregator="a4b",
        release="a4b-test",
        publication_ids=[],
        source_tier="T1",
        licence=licence,
        licence_layer=licence_layer,
    )
    pq.write_table(pa.Table.from_pylist([row], schema=SCHEMAS["assertions"]), path)
    return path


def test_registry_resolves_chembl_to_chebi_deterministically_and_rejects_ambiguous(
    tmp_path: Path,
    session_reg: Registry,
) -> None:
    assert normalise_chembl_id("CHEMBL0537") == "CHEMBL537"
    assert session_reg.resolve_chembl_to_chebi("CHEMBL537") == "CHEBI:17594"
    assert session_reg.resolve_chembl_to_chebi("CHEMBL0537") == "CHEBI:17594"
    assert session_reg.resolve_chembl_to_chebi("CHEMBL:537") == "CHEBI:17594"
    assert session_reg.resolve_chembl_to_chebi("chembl_537") == "CHEBI:17594"
    assert session_reg.resolve_chembl_to_chebi("CHEMBL1337170") == "CHEBI:86989"
    assert "CHEMBL537" in session_reg.chebi_to_chembl_ids("CHEBI:17594")
    assert session_reg.resolve_chembl_to_chebi(UNMAPPED_CHEMBL) is None

    reg_copy = Registry.load(REPO_ROOT)
    try:
        reg_copy._seed["CHEBI:9990001"] = {
            "id": "CHEBI:9990001",
            "type": "chemical",
            "name": "ambiguous synth A",
            "synonyms": ["CHEMBL9990099"],
        }
        reg_copy._seed["CHEBI:9990002"] = {
            "id": "CHEBI:9990002",
            "type": "chemical",
            "name": "ambiguous synth B",
            "synonyms": ["CHEMBL9990099"],
        }
        assert reg_copy.resolve_chembl_to_chebi("CHEMBL9990099") is None

        reg_copy._seed["CHEBI:9990003"] = {
            "id": "CHEBI:9990003",
            "type": "disease",
            "name": "nonchem",
            "synonyms": ["CHEMBL9990077"],
        }
        assert reg_copy.resolve_chembl_to_chebi("CHEMBL9990077") is None

        cw_dir = tmp_path / "cw_conflict_dir"
        cw_dir.mkdir()
        (cw_dir / "chembl_chebi_crosswalk.tsv").write_text("chembl_id\tchebi_id\nCHEMBL1\tCHEBI:1\n", encoding="utf-8")
        (cw_dir / "chembl_chebi_crosswalk.json").write_text('{"CHEMBL1": "CHEBI:2"}', encoding="utf-8")
        reg_copy._registry_dir = cw_dir
        reg_copy._crosswalk_chembl_to_chebi_cache = None
        with pytest.raises(RuntimeError, match="conflicting"):
            reg_copy.chembl_to_chebi_map()

        cw_unreg = tmp_path / "cw_unreg_dir"
        cw_unreg.mkdir()
        (cw_unreg / "chembl_chebi_crosswalk.tsv").write_text(
            "chembl_id\tchebi_id\nCHEMBL9990003\tCHEBI:99999999\n",
            encoding="utf-8",
        )
        reg_copy._registry_dir = cw_unreg
        reg_copy._crosswalk_chembl_to_chebi_cache = None
        with pytest.raises(ValueError, match="CHEBI:99999999"):
            reg_copy.chembl_to_chebi_map()
    finally:
        reg_copy.close()

    raw_reg = tmp_path / "raw_reg"
    raw_reg.mkdir()
    (raw_reg / "seed_terms.yaml").write_text(
        yaml.safe_dump({
            "registry_version": "test",
            "terms": [
                {"id": "CHEBI:9990001", "type": "chemical", "name": "ambig A", "synonyms": ["CHEMBL9990099"]},
                {"id": "CHEBI:9990002", "type": "chemical", "name": "ambig B", "synonyms": ["CHEMBL9990099"]},
                {"id": "CHEBI:9990003", "type": "disease", "name": "nonchem", "synonyms": ["CHEMBL9990077"]},
                {"id": "CHEBI:9990004", "type": "chemical", "name": "alpha"},
                {"id": "CHEBI:9990005", "type": "chemical", "name": "uniq", "synonyms": ["CHEMBL9990066"]},
            ],
        }),
        encoding="utf-8",
    )
    with gzip.open(raw_reg / "registry_v1_terms.jsonl.gz", "wt", encoding="utf-8") as gz:
        gz.write(json.dumps({"id": "CHEBI:9990004", "type": "chemical", "name": "beta", "synonyms": ["CHEMBL9990088"]}) + "\n")
    dir_map = load_chembl_to_chebi_from_registry_dir(raw_reg)
    assert dir_map == {"CHEMBL9990066": "CHEBI:9990005"}

    (raw_reg / "chembl_chebi_crosswalk.tsv").write_text(
        "chembl_id\tchebi_id\nCHEMBL9990003\tCHEBI:99999999\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="CHEBI:99999999"):
        load_chembl_to_chebi_from_registry_dir(raw_reg)


@pytest.mark.parametrize("id_field,raw_id", [
    ("id", "CHEMBL537"),
    ("chemblId", "CHEMBL:537"),
    ("moleculeId", "chembl_537"),
])
def test_chembl_to_chebi_mapping_retains_unmapped_drugs_and_resolves_queries(
    tmp_path: Path,
    session_reg: Registry,
    id_field: str,
    raw_id: str,
) -> None:
    raw = _make_raw_slice(
        tmp_path / "raw",
        release="2026-03",
        mapped_drug_id_field=id_field,
        mapped_drug_raw_id=raw_id,
    )
    summary = build_open_targets_tables(raw, tmp_path / "tables", registry=session_reg)
    assert summary["release"] == "2026-03"
    assert summary["drug_id_mapping"] == {MAPPED_CHEMBL: MAPPED_CHEBI}
    assert summary["drugs_mapped_to_chebi"] == 1
    assert summary["drugs_unmapped_kept_as_chembl"] == 12
    assert summary["drugs_total"] == 13

    assertions = read_table(tmp_path / "tables" / "assertions.parquet", "assertions").to_pylist()
    mapped_rows = [r for r in assertions if r["subject_id"] == MAPPED_CHEBI]
    assert mapped_rows
    for r in mapped_rows:
        assert r["subject_type"] == "drug"
        assert r["release"] == "2026-03"
        assert json.loads(r["source_detail"])["source_id"] == MAPPED_CHEMBL

    # Unmapped drugs are NEVER dropped
    unmapped_rows = [r for r in assertions if r["subject_id"] == UNMAPPED_CHEMBL]
    assert unmapped_rows

    compile_edge_views(tmp_path / "tables", tmp_path / "views", combine=["open_core", "share_alike"])

    # ChEMBL stays strictly in share_alike and is blocked from open_core
    oc_rows = _view_rows(tmp_path / "views", "open_core")
    assert not [r for r in oc_rows if r["original_source"] == "chembl"]
    assert all(r["licence_layer"] == "open_core" for r in oc_rows)
    sa_rows = _view_rows(tmp_path / "views", "share_alike")
    assert sa_rows and all(r["licence_layer"] == "share_alike" and r["original_source"] == "chembl" for r in sa_rows)
    assert [r for r in sa_rows if r["subject_id"] == MAPPED_CHEBI]

    # Querying by disease, ChEBI ID, or ChEMBL ID finds the mapped drug and retains CHEMBL provenance
    dq_all = disease_query(tmp_path / "views", DISEASE, layer="combined")
    mapped_entry = next(d for d in dq_all["drugs"] if d["drug_id"] == MAPPED_CHEBI)
    assert mapped_entry["source_id"] == MAPPED_CHEMBL
    assert mapped_entry["source_ids"] == [MAPPED_CHEMBL]
    assert {l["source"] for l in mapped_entry["disease_links"]} == {"aact", "chembl"}
    assert all(l["release"] == "2026-03" for l in mapped_entry["disease_links"])
    assert [(t["symbol"], t["source"], t["source_id"], t["release"]) for t in mapped_entry["targets"]] == [
        ("SYNTH_GENE_C", "chembl", MAPPED_CHEMBL, "2026-03")
    ]

    for q_id in (MAPPED_CHEBI, MAPPED_CHEMBL, "CHEMBL:537"):
        filtered = disease_query(tmp_path / "views", DISEASE, layer="open_core", drug_id=q_id, registry=session_reg)
        assert len(filtered["drugs"]) == 1
        assert filtered["drugs"][0]["drug_id"] == MAPPED_CHEBI
        assert filtered["drugs"][0]["source_id"] == MAPPED_CHEMBL
        assert [l["release"] for l in filtered["drugs"][0]["disease_links"]] == ["2026-03"]

        by_drug = drug_query(tmp_path / "views", q_id, layer="share_alike", registry=session_reg)
        assert len(by_drug["drugs"]) == 1
        assert by_drug["drugs"][0]["drug_id"] == MAPPED_CHEBI
        assert by_drug["drugs"][0]["source_id"] == MAPPED_CHEMBL
        assert [l["release"] for l in by_drug["drugs"][0]["disease_links"]] == ["2026-03"]
        assert [t["release"] for t in by_drug["drugs"][0]["targets"]] == ["2026-03"]

    if id_field == "id":
        class _EmptyReg:
            def chembl_to_chebi_map(self) -> dict[str, str]:
                return {}

        build_open_targets_tables(raw, tmp_path / "unmapped_tables", registry=_EmptyReg())
        compile_edge_views(tmp_path / "unmapped_tables", tmp_path / "unmapped_views", combine=["open_core", "share_alike"])
        rev_dq = disease_query(tmp_path / "unmapped_views", DISEASE, layer="open_core", drug_id=MAPPED_CHEBI, registry=session_reg)
        assert [d["drug_id"] for d in rev_dq["drugs"]] == [MAPPED_CHEMBL]
        rev_drug = drug_query(tmp_path / "unmapped_views", MAPPED_CHEBI, layer="share_alike", registry=session_reg)
        assert [d["drug_id"] for d in rev_drug["drugs"]] == [MAPPED_CHEMBL]

    rendered = render_disease_query(dq_all)
    assert f"({MAPPED_CHEBI}, source {MAPPED_CHEMBL})" in rendered
    assert f"({UNMAPPED_CHEMBL})" in rendered


def test_disease_view_preserves_source_id_for_mapped_drugs(tmp_path: Path, session_reg: Registry) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    build_open_targets_tables(raw, tmp_path / "tables", registry=session_reg)
    compile_edge_views(tmp_path / "tables", tmp_path / "views", combine=["open_core"])
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    try:
        papers = stage_synth_kan129_papers(tmp_path)
        dv = disease_view(DISEASE, papers, tmp_path / "views", layer="open_core", reg=reg)
        mapped = next(d for d in dv["drugs_linked_without_target"] if d["drug_id"] == MAPPED_CHEBI)
        assert mapped["source_id"] == MAPPED_CHEMBL
        assert mapped["source_ids"] == [MAPPED_CHEMBL]
        txt = render_disease_view(dv)
        assert f"{MAPPED_CHEBI}, source {MAPPED_CHEMBL}" in txt
    finally:
        reg.close()


def test_disallowed_sources_are_excluded_counted_and_named(tmp_path: Path, session_reg: Registry) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    out_root = tmp_path / "quarterly"
    summary = import_open_targets_quarterly(
        out_root=out_root,
        release="2026-03",
        raw_dirs=[raw],
        disallowed_sources=["genomics_england", "europepmc", "ttd"],
        registry=session_reg,
    )
    assert summary["excluded_disallowed_sources"] == {
        "europepmc": 21,
        "genomics_england": 6,
        "open_targets": 15,
        "ttd": 1,
    }
    for layer in LAYERS:
        rows = _view_rows(out_root / "current" / "views", layer)
        assert not [r for r in rows if r["original_source"] in {"genomics_england", "europepmc", "ttd"}]
        # Ensure disallowed sources are not leaked via open_targets combines_datasources
        for r in rows:
            if r["original_source"] == "open_targets":
                combines = json.loads(r["source_detail"])["combines_datasources"]
                assert set(combines).isdisjoint({"genomics_england", "europepmc", "ttd"})

    # ChEMBL remains in share_alike and is recorded in exclusions for open_core
    assert _view_rows(out_root / "current" / "views", "share_alike")
    assert not [r for r in _view_rows(out_root / "current" / "views", "open_core") if r["original_source"] == "chembl"]

    excl_rows = list(csv.DictReader((out_root / "current" / "exclusions.csv").open("r", encoding="utf-8")))
    reasons_text = "\n".join(f"{r['source']}|{r['licence_layer']}|{r['reason']}|{r['count']}" for r in excl_rows)
    assert "disallowed source 'genomics_england' excluded" in reasons_text
    assert "disallowed source 'europepmc' excluded" in reasons_text
    assert "disallowed source 'ttd' excluded" in reasons_text
    assert "chembl|share_alike|excluded from open_core view (licence_layer=share_alike)" in reasons_text
    ev_counts = {
        (r["table"], r["source"]): int(r["count"])
        for r in excl_rows
        if r["table"] == "evidence" and "disallowed source" in r["reason"]
    }
    assert ev_counts == {("evidence", "europepmc"): 6, ("evidence", "genomics_england"): 4}

    for bad_src in ("genomics_englnd", ""):
        with pytest.raises(ValueError, match=bad_src or "non-empty"):
            import_open_targets_quarterly(
                out_root=tmp_path / "bad_src_q",
                release="2026-03",
                raw_dirs=[raw],
                disallowed_sources=[bad_src],
                registry=session_reg,
            )
        with pytest.raises(ValueError, match=bad_src or "non-empty"):
            build_open_targets_tables(
                raw,
                tmp_path / "bad_src_t",
                disallowed_sources=[bad_src],
                registry=session_reg,
            )


def test_repeatable_quarterly_update_preserves_prior_releases_and_contributed_contradictions(
    tmp_path: Path,
    session_reg: Registry,
) -> None:
    raw_q1_a = _make_raw_slice(
        tmp_path / "src_q1" / "MONDO_9999001" / "raw",
        release="2026-03",
        disease_raw="MONDO_9999001",
        tsc2_eva_score=0.51,
    )
    raw_q1_b = _make_raw_slice(
        tmp_path / "src_q1" / "MONDO_9999002" / "raw",
        release="2026-03",
        disease_raw="MONDO_9999002",
        disease_name="synthetic fixture condition B",
        add_mapped_drug=False,
    )
    cw_path = tmp_path / "crosswalk.tsv"
    cw_path.write_text("chembl_id\tchebi_id\nCHEMBL9990003\tCHEBI:6801\n", encoding="utf-8")
    contrib = _make_contributed_contradiction(tmp_path / "contrib.parquet")

    manifest_q1 = tmp_path / "src_q1" / "manifest.yaml"
    manifest_q1.write_text(
        yaml.safe_dump({
            "release": "2026-03",
            "diseases": [
                {"disease_id": "MONDO_9999001", "raw_dir": "MONDO_9999001/raw"},
                {"disease_id": "MONDO_9999002", "raw_dir": "MONDO_9999002/raw"},
            ],
            "contributed": ["../contrib.parquet"],
            "combine": ["open_core", "share_alike"],
            "chembl_crosswalk": "../crosswalk.tsv",
        }),
        encoding="utf-8",
    )

    out_root = tmp_path / "ot_root"
    res1 = import_open_targets_quarterly(
        out_root=out_root,
        manifest_path=manifest_q1,
        registry=session_reg,
    )
    assert res1["changed"] is True
    assert res1["status"] == "imported"
    assert res1["release"] == "2026-03"
    assert res1["diseases"] == [DISEASE, DISEASE_ALT]
    assert res1["n_assertions_contributed"] == 1
    assert res1["drug_id_mapping"][UNMAPPED_CHEMBL] == "CHEBI:6801"
    assert res1["drug_id_mapping"][MAPPED_CHEMBL] == MAPPED_CHEBI
    assert res1["chembl_crosswalk_sha256"] == hashlib.sha256(cw_path.read_bytes()).hexdigest()

    # Idempotent repeat run for the same 2026-03 release reports changed=False
    res1_again = import_open_targets_quarterly(
        out_root=out_root,
        manifest_path=manifest_q1,
        registry=session_reg,
    )
    assert res1_again["changed"] is False
    assert res1_again["status"] == "unchanged"

    # Q2 (2026.06) arrives with updated score (0.87) and WITHOUT re-passing contributed
    raw_q2_a = _make_raw_slice(
        tmp_path / "src_q2" / "MONDO_9999001" / "raw",
        release="2026.06",
        disease_raw="MONDO_9999001",
        tsc2_eva_score=0.87,
    )
    raw_q2_b = _make_raw_slice(
        tmp_path / "src_q2" / "MONDO_9999002" / "raw",
        release="2026.06",
        disease_raw="MONDO_9999002",
        disease_name="synthetic fixture condition B",
        add_mapped_drug=False,
    )
    res2 = import_open_targets_quarterly(
        out_root=out_root,
        release="2026.06",
        raw_dirs=[raw_q2_a, raw_q2_b],
        combine=["open_core", "share_alike"],
        chembl_to_chebi=cw_path,
        registry=session_reg,
    )
    assert res2["changed"] is True
    assert res2["release"] == "2026.06"
    assert res2["n_assertions_contributed"] == 1

    # Previous release snapshot 2026-03 remains untouched and verified
    q1_query = disease_query(out_root / "releases" / "2026-03" / "views", DISEASE, layer="open_core")
    q1_tsc2 = next(g for g in q1_query["genes"] if g["gene_id"] == TSC2)
    q1_eva = next(e for e in q1_tsc2["edges"] if e["source"] == "eva")
    assert q1_eva["score"] == pytest.approx(0.51)
    assert q1_eva["release"] == "2026-03"

    # Active current/ and 2026.06 snapshot have updated edges AND preserved contributed contradiction
    q2_query = disease_query(out_root / "current" / "views", DISEASE, layer="open_core")
    q2_tsc2 = next(g for g in q2_query["genes"] if g["gene_id"] == TSC2)
    q2_sources = {(e["source"], e["relationship_type"], e["release"]) for e in q2_tsc2["edges"]}
    assert ("eva", None, "2026.06") in q2_sources
    assert ("a4b_contributor_test", "not_associated_with", "a4b-test") in q2_sources
    q2_eva = next(e for e in q2_tsc2["edges"] if e["source"] == "eva")
    assert q2_eva["score"] == pytest.approx(0.87)

    verified_root = verify_quarterly_release_root(out_root)
    assert verified_root["current_release"] == "2026.06"
    assert verified_root["releases"] == ["2026-03", "2026.06"]

    # Re-running 2026.06 with modified score without --force fails loudly
    raw_q2_modified = _make_raw_slice(
        tmp_path / "src_q2_mod" / "MONDO_9999001" / "raw",
        release="2026.06",
        disease_raw="MONDO_9999001",
        tsc2_eva_score=0.91,
    )
    with pytest.raises(FileExistsError, match="already exists"):
        import_open_targets_quarterly(
            out_root=out_root,
            release="2026.06",
            raw_dirs=[raw_q2_modified, raw_q2_b],
            registry=session_reg,
        )
    # Previous current/ remained uncorrupted at 0.87
    assert next(
        e for e in next(g for g in disease_query(out_root / "current" / "views", DISEASE)["genes"] if g["gene_id"] == TSC2)["edges"]
        if e["source"] == "eva"
    )["score"] == pytest.approx(0.87)

    # With force=True, 2026.06 updates cleanly while preserving contributed assertions and 2026-03 snapshot
    res2_forced = import_open_targets_quarterly(
        out_root=out_root,
        release="2026.06",
        raw_dirs=[raw_q2_modified, raw_q2_b],
        combine=["open_core", "share_alike"],
        chembl_to_chebi=cw_path,
        force=True,
        registry=session_reg,
    )
    assert res2_forced["changed"] is True
    assert res2_forced["n_assertions_contributed"] == 1
    assert next(
        e for e in next(g for g in disease_query(out_root / "current" / "views", DISEASE)["genes"] if g["gene_id"] == TSC2)["edges"]
        if e["source"] == "eva"
    )["score"] == pytest.approx(0.91)
    assert next(
        e for e in next(g for g in disease_query(out_root / "releases" / "2026-03" / "views", DISEASE)["genes"] if g["gene_id"] == TSC2)["edges"]
        if e["source"] == "eva"
    )["score"] == pytest.approx(0.51)

    # CLI execution (import + --verify)
    rc_verify = q_cli.main(["--out-root", str(out_root), "--verify", "--json"])
    assert rc_verify == 0


def test_quarterly_script_cli_and_a4b_cli_flags(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    out_root = tmp_path / "out_root"
    assert q_cli.main([
        "--out-root", str(out_root),
        "--release", "2026-03",
        "--raw-dirs", str(raw),
        "--combine", "open_core", "share_alike",
        "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["release"] == "2026-03"
    assert payload["drugs_mapped_to_chebi"] == 1

    # Existing a4b CLI supports --drug filter and --release / --exclude-sources on ot-build-tables
    assert cli_main([
        "disease-query", "MONDO_9999001",
        "--views-dir", str(out_root / "current" / "views"),
        "--layer", "combined",
        "--drug", MAPPED_CHEMBL,
        "--json",
    ]) == 0
    dq = json.loads(capsys.readouterr().out)
    assert len(dq["drugs"]) == 1
    assert dq["drugs"][0]["drug_id"] == MAPPED_CHEBI
    assert dq["drugs"][0]["source_id"] == MAPPED_CHEMBL

    assert cli_main([
        "ot-build-tables", str(raw),
        "--out-dir", str(tmp_path / "cli_tables"),
        "--release", "2026-03",
        "--exclude-sources", "ttd",
    ]) == 0
    tbl_sum = json.loads(capsys.readouterr().out)
    assert tbl_sum["excluded_disallowed_sources"] == {"ttd": 1}

    with pytest.raises(ValueError, match="genomics_englnd"):
        cli_main([
            "ot-build-tables", str(raw),
            "--out-dir", str(tmp_path / "cli_tables_bad"),
            "--exclude-sources", "genomics_englnd",
        ])
    assert q_cli.main([
        "--out-root", str(tmp_path / "out_root_bad_src"),
        "--release", "2026-03",
        "--raw-dirs", str(raw),
        "--exclude-sources", "genomics_englnd",
    ]) == 1
    assert "genomics_englnd" in capsys.readouterr().err


def test_malformed_inputs_symlinks_and_invalid_json_fail_loudly(tmp_path: Path) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")

    # 1. Invalid release formats, bogus century, whitespace, patch equivalence, & release mismatch
    assert normalise_chebi_id("NOT_CHEBI") is None
    assert releases_equivalent("2026-03.1", "26.03.1")
    assert not releases_equivalent("2026-03", "26.03.1")
    assert not releases_equivalent("1926-03", "26.03")
    for bad_rel in ("", "2026_03", "2026-13", "2026-00", " 2026-03", "2026-03 ", "1926-03", "../2026-03", "bad"):
        with pytest.raises(ValueError, match="release"):
            validate_quarterly_release(bad_rel)
        with pytest.raises(ValueError, match="release"):
            import_open_targets_quarterly(out_root=tmp_path / "o1", release=bad_rel, raw_dirs=[raw])

    with pytest.raises(ValueError, match="does not match"):
        import_open_targets_quarterly(out_root=tmp_path / "o2", release="2026-06", raw_dirs=[raw])
    with pytest.raises(ValueError, match="release mismatch"):
        build_open_targets_tables(raw, tmp_path / "t_rel_mismatch", release_override="2026-06")

    # 2. Symlinked inputs and out_root
    linked_raw = tmp_path / "linked_raw"
    linked_raw.symlink_to(raw)
    with pytest.raises(ValueError, match="symlink"):
        import_open_targets_quarterly(out_root=tmp_path / "o3", release="2026-03", raw_dirs=[linked_raw])

    real_out = tmp_path / "real_out"
    real_out.mkdir()
    linked_out = tmp_path / "linked_out"
    linked_out.symlink_to(real_out)
    with pytest.raises(ValueError, match="symlink"):
        import_open_targets_quarterly(out_root=linked_out, release="2026-03", raw_dirs=[raw])

    cw_target = tmp_path / "cw.tsv"
    cw_target.write_text("chembl_id\tchebi_id\nCHEMBL1\tCHEBI:1\n", encoding="utf-8")
    cw_link = tmp_path / "cw_link.tsv"
    cw_link.symlink_to(cw_target)
    with pytest.raises(ValueError, match="symlink"):
        import_open_targets_quarterly(out_root=tmp_path / "o4", release="2026-03", raw_dirs=[raw], chembl_to_chebi=cw_link)

    # 3. Conflicting, malformed, or wrong-column crosswalk entries fail loudly
    bad_cw = tmp_path / "bad_cw.tsv"
    bad_cw.write_text("chembl_id\tchebi_id\nCHEMBL1\tCHEBI:1\nCHEMBL1\tCHEBI:2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="conflicting"):
        build_open_targets_tables(raw, tmp_path / "t_bad_cw", chembl_to_chebi=bad_cw)

    bad_cols_cw = tmp_path / "bad_cols_cw.tsv"
    bad_cols_cw.write_text("foo\tbar\nCHEMBL537\tCHEBI:17594\n", encoding="utf-8")
    with pytest.raises(ValueError, match="columns"):
        load_chembl_to_chebi_crosswalk(bad_cols_cw)

    bad_chembl_cw = tmp_path / "bad_chembl_cw.tsv"
    bad_chembl_cw.write_text("chembl_id\tchebi_id\nNOT_CHEMBL\tCHEBI:17594\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid ChEMBL ID"):
        load_chembl_to_chebi_crosswalk(bad_chembl_cw)

    bad_chebi_cw = tmp_path / "bad_chebi_cw.tsv"
    bad_chebi_cw.write_text("chembl_id\tchebi_id\nCHEMBL537\tNOT_CHEBI\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid ChEBI ID"):
        load_chembl_to_chebi_crosswalk(bad_chebi_cw)

    dup_json_cw = tmp_path / "dup_json_cw.json"
    dup_json_cw.write_text('{"CHEMBL537": "CHEBI:17594", "CHEMBL537": "CHEBI:6801"}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_chembl_to_chebi_crosswalk(dup_json_cw)

    dup_same_json_cw = tmp_path / "dup_same_json_cw.json"
    dup_same_json_cw.write_text('{"CHEMBL537": "CHEBI:17594", "CHEMBL537": "CHEBI:17594"}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_chembl_to_chebi_crosswalk(dup_same_json_cw)

    dup_tsv_cw = tmp_path / "dup_tsv_cw.tsv"
    dup_tsv_cw.write_text("chembl_id\tchebi_id\nCHEMBL537\tCHEBI:17594\nCHEMBL0537\tCHEBI:17594\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate ChEMBL ID"):
        load_chembl_to_chebi_crosswalk(dup_tsv_cw)

    unreg_cw = tmp_path / "unreg_cw.tsv"
    unreg_cw.write_text(f"chembl_id\tchebi_id\n{UNMAPPED_CHEMBL}\tCHEBI:99999999\n", encoding="utf-8")
    with pytest.raises(ValueError, match="CHEBI:99999999"):
        build_open_targets_tables(raw, tmp_path / "t_unreg_cw", chembl_to_chebi=unreg_cw)
    with pytest.raises(ValueError, match="CHEBI:99999999"):
        import_open_targets_quarterly(out_root=tmp_path / "o_unreg_cw", raw_dirs=[raw], chembl_to_chebi=unreg_cw)

    # 4. Non-finite JSON / invalid JSON / SHA-256 tamper / extra files / manifest mismatches fail loudly
    nan_raw = tmp_path / "nan_raw"
    shutil.copytree(raw, nan_raw)
    (nan_raw / "drugs.json").write_text(
        (nan_raw / "drugs.json").read_text(encoding="utf-8").replace('"PHASE_2"', "NaN"),
        encoding="utf-8",
    )
    _resign_raw_slice(nan_raw)
    with pytest.raises(ValueError, match="non-finite JSON"):
        import_open_targets_quarterly(out_root=tmp_path / "o5", release="2026-03", raw_dirs=[nan_raw])

    tamper_raw = tmp_path / "tamper_raw"
    shutil.copytree(raw, tamper_raw)
    (tamper_raw / "drugs.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        import_open_targets_quarterly(out_root=tmp_path / "o6", release="2026-03", raw_dirs=[tamper_raw])

    extra_raw = tmp_path / "extra_raw"
    shutil.copytree(raw, extra_raw)
    (extra_raw / "stray.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected extra"):
        import_open_targets_quarterly(out_root=tmp_path / "o6b", release="2026-03", raw_dirs=[extra_raw])

    req_sha_raw = tmp_path / "req_sha_raw"
    shutil.copytree(raw, req_sha_raw)
    req_m = json.loads((req_sha_raw / "manifest.json").read_text(encoding="utf-8"))
    req_m["sha256"]["ghost.json"] = "0" * 64
    (req_sha_raw / "manifest.json").write_text(json.dumps(req_m), encoding="utf-8")
    with pytest.raises(ValueError, match="requests and sha256 keys differ"):
        import_open_targets_quarterly(out_root=tmp_path / "o6c", release="2026-03", raw_dirs=[req_sha_raw])

    # 5. Missing drug id fails loudly
    no_id_raw = tmp_path / "no_id_raw"
    shutil.copytree(raw, no_id_raw)
    ddoc = json.loads((no_id_raw / "drugs.json").read_text(encoding="utf-8"))
    ddoc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"][0]["drug"].pop("id")
    (no_id_raw / "drugs.json").write_text(json.dumps(ddoc), encoding="utf-8")
    _resign_raw_slice(no_id_raw)
    with pytest.raises(ValueError, match="missing id"):
        build_open_targets_tables(no_id_raw, tmp_path / "t_no_id")

    # 6. Contributed chembl laundering into open_core fails loudly (regardless of case)
    for bad_src in ("chembl", "ChEMBL", "PRIDE", "pride"):
        bad_contrib = _make_contributed_contradiction(
            tmp_path / f"bad_contrib_{bad_src}.parquet",
            assertion_id=f"bad-launder-{bad_src}",
            original_source=bad_src,
            licence_layer="open_core",
        )
        with pytest.raises(ValueError, match="declares open_core, source is"):
            import_open_targets_quarterly(
                out_root=tmp_path / f"o7_{bad_src}",
                release="2026-03",
                raw_dirs=[raw],
                contributed=[bad_contrib],
            )

    # 7. Corrupting an existing quarterly release (content, fileset, view layer, folder name) fails verification
    ok_root = tmp_path / "ok_root"
    import_open_targets_quarterly(out_root=ok_root, release="2026-03", raw_dirs=[raw])
    rel_dir = ok_root / "releases" / "2026-03"

    stray_rel_file = rel_dir / "stray.txt"
    stray_rel_file.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="file set mismatch"):
        verify_quarterly_release_dir(rel_dir)
    stray_rel_file.unlink()

    orig_excl = (rel_dir / "exclusions.csv").read_bytes()
    (rel_dir / "exclusions.csv").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        verify_quarterly_release_dir(rel_dir)
    (rel_dir / "exclusions.csv").write_bytes(orig_excl)

    oc_db = rel_dir / "views" / "edges_open_core.sqlite"
    orig_db_bytes = oc_db.read_bytes()
    orig_manifest_bytes = (rel_dir / "release_manifest.json").read_bytes()
    conn = sqlite3.connect(oc_db)
    try:
        conn.execute(
            "UPDATE edges SET licence_layer = 'share_alike' WHERE rowid = (SELECT rowid FROM edges LIMIT 1)"
        )
        conn.commit()
    finally:
        conn.close()
    rm = json.loads(orig_manifest_bytes.decode("utf-8"))
    rm["sha256"]["views/edges_open_core.sqlite"] = hashlib.sha256(oc_db.read_bytes()).hexdigest()
    (rel_dir / "release_manifest.json").write_text(json.dumps(rm, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="disallowed layer"):
        verify_quarterly_release_dir(rel_dir)
    oc_db.write_bytes(orig_db_bytes)
    (rel_dir / "release_manifest.json").write_bytes(orig_manifest_bytes)

    renamed_root = tmp_path / "renamed_root"
    shutil.copytree(ok_root, renamed_root)
    (renamed_root / "releases" / "2026-03").rename(renamed_root / "releases" / "2026-06")
    with pytest.raises(ValueError, match="!= folder"):
        verify_quarterly_release_root(renamed_root)

    # 8. Mixed releases, duplicate disease, slice merge conflict, contrib conflict, missing current/
    raw_q2_alt = _make_raw_slice(
        tmp_path / "raw_q2_alt",
        release="2026-06",
        disease_raw="MONDO_9999002",
        disease_name="synthetic fixture condition B",
    )
    with pytest.raises(ValueError, match="mix releases"):
        import_open_targets_quarterly(out_root=tmp_path / "mix_root", raw_dirs=[raw, raw_q2_alt])

    raw_dup = _make_raw_slice(tmp_path / "raw_dup", release="2026-03")
    with pytest.raises(ValueError, match="duplicate disease"):
        import_open_targets_quarterly(out_root=tmp_path / "dup_root", raw_dirs=[raw, raw_dup])

    raw_alt = _make_raw_slice(
        tmp_path / "raw_alt",
        release="2026-03",
        disease_raw="MONDO_9999002",
        disease_name="synthetic fixture condition B",
    )
    ddoc_alt = json.loads((raw_alt / "drugs.json").read_text(encoding="utf-8"))
    for cand in ddoc_alt["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"]:
        if cand["drug"].get("id") == MAPPED_CHEMBL:
            cand["drug"]["name"] = "DIFFERENT DRUG NAME"
    (raw_alt / "drugs.json").write_text(json.dumps(ddoc_alt, indent=1), encoding="utf-8")
    _resign_raw_slice(raw_alt)
    with pytest.raises(ValueError, match="conflicting duplicate"):
        import_open_targets_quarterly(out_root=tmp_path / "conflict_root", raw_dirs=[raw, raw_alt])

    c1 = _make_contributed_contradiction(tmp_path / "c1.parquet", assertion_id="dup-cid", licence="CC BY 4.0")
    c2 = _make_contributed_contradiction(tmp_path / "c2.parquet", assertion_id="dup-cid", licence="CC0 1.0")
    with pytest.raises(ValueError, match="conflicting content"):
        import_open_targets_quarterly(out_root=tmp_path / "c_conflict_root", raw_dirs=[raw], contributed=[c1, c2])

    u_root = tmp_path / "u_root"
    import_open_targets_quarterly(out_root=u_root, raw_dirs=[raw])
    shutil.rmtree(u_root / "current")
    with pytest.raises(FileExistsError, match="already exists"):
        import_open_targets_quarterly(out_root=u_root, raw_dirs=[raw])
    res_restored = import_open_targets_quarterly(out_root=u_root, raw_dirs=[raw], force=True)
    assert res_restored["changed"] is True
    assert verify_quarterly_release_root(u_root)["current_release"] == "2026-03"


def test_cli_chembl_crosswalk_merges_with_default_registry_mappings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    cw = tmp_path / "extra_cw.tsv"
    cw.write_text(f"chembl_id\tchebi_id\n{UNMAPPED_CHEMBL}\tCHEBI:6801\n", encoding="utf-8")
    out_root = tmp_path / "out_root"
    assert q_cli.main([
        "--out-root", str(out_root),
        "--release", "2026-03",
        "--raw-dirs", str(raw),
        "--chembl-crosswalk", str(cw),
        "--json",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["drug_id_mapping"][MAPPED_CHEMBL] == MAPPED_CHEBI
    assert payload["drug_id_mapping"][UNMAPPED_CHEMBL] == "CHEBI:6801"
    assert payload["drugs_mapped_to_chebi"] == 2

    assert cli_main([
        "ot-build-tables", str(raw),
        "--out-dir", str(tmp_path / "cli_tables"),
        "--chembl-crosswalk", str(cw),
    ]) == 0
    tbl_sum = json.loads(capsys.readouterr().out)
    assert tbl_sum["drug_id_mapping"][MAPPED_CHEMBL] == MAPPED_CHEBI
    assert tbl_sum["drug_id_mapping"][UNMAPPED_CHEMBL] == "CHEBI:6801"


def test_explicit_chembl_crosswalk_conflict_with_registry_fails_loudly(tmp_path: Path, session_reg: Registry) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    with pytest.raises(ValueError, match="conflicting"):
        build_open_targets_tables(
            raw,
            tmp_path / "t_conflict_reg",
            registry=session_reg,
            chembl_to_chebi={MAPPED_CHEMBL: "CHEBI:6801"},
        )
    with pytest.raises(ValueError, match="conflicting"):
        build_open_targets_tables(
            raw,
            tmp_path / "t_conflict_default",
            chembl_to_chebi={MAPPED_CHEMBL: "CHEBI:6801"},
        )
    agreed = build_open_targets_tables(
        raw,
        tmp_path / "t_agreed",
        registry=session_reg,
        chembl_to_chebi={MAPPED_CHEMBL: MAPPED_CHEBI, UNMAPPED_CHEMBL: "CHEBI:6801"},
    )
    assert agreed["drug_id_mapping"] == {MAPPED_CHEMBL: MAPPED_CHEBI, UNMAPPED_CHEMBL: "CHEBI:6801"}


def test_verify_quarterly_release_refuses_directory_and_intermediate_symlinks(tmp_path: Path) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    ok_root = tmp_path / "ok_root"
    import_open_targets_quarterly(out_root=ok_root, release="2026-03", raw_dirs=[raw])

    dir_link = ok_root / "releases" / "2026-03" / "evil_link"
    dir_link.symlink_to(raw)
    with pytest.raises(ValueError, match="symlink"):
        verify_quarterly_release_dir(ok_root / "releases" / "2026-03")
    with pytest.raises(ValueError, match="symlink"):
        verify_quarterly_release_root(ok_root)
    dir_link.unlink()

    nested_link = ok_root / "releases" / "2026-03" / "tables" / "nested_dir_link"
    nested_link.symlink_to(raw)
    with pytest.raises(ValueError, match="symlink"):
        verify_quarterly_release_dir(ok_root / "releases" / "2026-03")
    nested_link.unlink()

    parent_link = tmp_path / "root_symlink"
    parent_link.symlink_to(ok_root)
    with pytest.raises(ValueError, match="symlink"):
        verify_quarterly_release_root(parent_link / "releases" / "2026-03")
    with pytest.raises(ValueError, match="symlink"):
        verify_quarterly_release_dir(parent_link / "releases" / "2026-03")


def test_disallowed_all_providers_for_mapped_drug_keeps_counts_consistent(tmp_path: Path) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    drugs_path = raw / "drugs.json"
    drugs_doc = json.loads(drugs_path.read_text(encoding="utf-8"))
    mapped_only = [
        c for c in drugs_doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"]
        if c["drug"].get("id") == MAPPED_CHEMBL
    ]
    assert len(mapped_only) == 1
    drugs_doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"] = mapped_only
    drugs_doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["count"] = 1
    drugs_path.write_text(json.dumps(drugs_doc, indent=1), encoding="utf-8")
    _resign_raw_slice(raw)

    tbl_sum = build_open_targets_tables(
        raw,
        tmp_path / "tables",
        disallowed_sources=["chembl", "aact"],
        chembl_to_chebi={MAPPED_CHEMBL: MAPPED_CHEBI},
    )
    assert tbl_sum["drugs_total"] == 0
    assert tbl_sum["drugs_mapped_to_chebi"] == 0
    assert tbl_sum["drugs_unmapped_kept_as_chembl"] == 0
    assert tbl_sum["drug_id_mapping"] == {}

    q_sum = import_open_targets_quarterly(
        out_root=tmp_path / "q_out",
        release="2026-03",
        raw_dirs=[raw],
        disallowed_sources=["chembl", "aact"],
        chembl_to_chebi={MAPPED_CHEMBL: MAPPED_CHEBI},
    )
    assert q_sum["drugs_total"] == 0
    assert q_sum["drugs_mapped_to_chebi"] == 0
    assert q_sum["drugs_unmapped_kept_as_chembl"] == 0
    assert q_sum["drug_id_mapping"] == {}


def test_many_to_one_chembl_to_chebi_preserves_provenance_and_queries(tmp_path: Path) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    out_root = tmp_path / "q_out"
    summary = import_open_targets_quarterly(
        out_root=out_root,
        release="2026-03",
        raw_dirs=[raw],
        combine=["open_core", "share_alike"],
        chembl_to_chebi={MAPPED_CHEMBL: MAPPED_CHEBI, UNMAPPED_CHEMBL: MAPPED_CHEBI},
    )
    assert summary["drug_id_mapping"] == {MAPPED_CHEMBL: MAPPED_CHEBI, UNMAPPED_CHEMBL: MAPPED_CHEBI}
    assert summary["drugs_mapped_to_chebi"] == 1
    assert summary["drugs_unmapped_kept_as_chembl"] == 11
    assert summary["drugs_total"] == 12
    assert 0 <= summary["drugs_mapped_to_chebi"] <= summary["drugs_total"]

    views_dir = out_root / "current" / "views"
    for q_id in (MAPPED_CHEMBL, UNMAPPED_CHEMBL, MAPPED_CHEBI):
        dq = disease_query(views_dir, DISEASE, layer="combined", drug_id=q_id)
        assert len(dq["drugs"]) == 1
        d_entry = dq["drugs"][0]
        assert d_entry["drug_id"] == MAPPED_CHEBI
        assert d_entry["source_ids"] == [MAPPED_CHEMBL, UNMAPPED_CHEMBL]
        assert {l["source_id"] for l in d_entry["disease_links"]} == {MAPPED_CHEMBL, UNMAPPED_CHEMBL}
        assert {t["source_id"] for t in d_entry["targets"]} == {MAPPED_CHEMBL, UNMAPPED_CHEMBL}

        by_drug = drug_query(views_dir, q_id, layer="combined")
        assert len(by_drug["drugs"]) == 1
        assert by_drug["drugs"][0]["drug_id"] == MAPPED_CHEBI
        assert by_drug["drugs"][0]["source_ids"] == [MAPPED_CHEMBL, UNMAPPED_CHEMBL]

    rendered = render_disease_query(disease_query(views_dir, DISEASE, layer="combined", drug_id=UNMAPPED_CHEMBL))
    assert MAPPED_CHEMBL in rendered and UNMAPPED_CHEMBL in rendered


def test_exclusions_csv_attributes_actual_disallowed_source(tmp_path: Path, session_reg: Registry) -> None:
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    out_root = tmp_path / "q_out"
    import_open_targets_quarterly(
        out_root=out_root,
        release="2026-03",
        raw_dirs=[raw],
        disallowed_sources=["chembl", "aact", "eva", "gtex"],
        registry=session_reg,
    )
    assert not [
        r for r in _view_rows(out_root / "current" / "views", "open_core", table="levels")
        if r["original_source"] == "gtex"
    ]
    excl_rows = list(csv.DictReader((out_root / "current" / "exclusions.csv").open("r", encoding="utf-8")))
    disallowed_rows = [
        r for r in excl_rows
        if "disallowed source" in r["reason"] or "overall score excluded" in r["reason"]
    ]
    assert disallowed_rows
    assert {r["source"] for r in disallowed_rows} <= {"chembl", "aact", "eva", "gtex", "open_targets"}
    assert any(r["table"] == "levels" and r["source"] == "gtex" for r in disallowed_rows)
    assert all(r["source"] != DISEASE for r in disallowed_rows)
    ordinary_rows = [r for r in excl_rows if r["licence_layer"] == "excluded" and r not in disallowed_rows]
    assert ordinary_rows
    assert all(r["source"] == "open_targets" for r in ordinary_rows)


def test_equivalent_release_tags_reuse_canonical_release_dir(tmp_path: Path) -> None:
    raw1 = _make_raw_slice(tmp_path / "r1", release="2026-03")
    raw2 = _make_raw_slice(tmp_path / "r2", release="26.03")
    out_root = tmp_path / "q_out"

    res1 = import_open_targets_quarterly(out_root=out_root, release="2026-03", raw_dirs=[raw1])
    assert res1["changed"] is True
    res2 = import_open_targets_quarterly(out_root=out_root, release="26.03", raw_dirs=[raw2])
    assert res2["changed"] is False
    assert res2["status"] == "unchanged"
    assert res2["release"] == "2026-03"
    assert sorted(p.name for p in (out_root / "releases").iterdir()) == ["2026-03"]

    raw2_changed = _make_raw_slice(tmp_path / "r2_mod", release="26.03", tsc2_eva_score=0.91)
    with pytest.raises(FileExistsError, match="already exists"):
        import_open_targets_quarterly(out_root=out_root, release="26.03", raw_dirs=[raw2_changed])
    res2_forced = import_open_targets_quarterly(out_root=out_root, release="26.03", raw_dirs=[raw2_changed], force=True)
    assert res2_forced["changed"] is True
    assert res2_forced["release"] == "2026-03"
    assert sorted(p.name for p in (out_root / "releases").iterdir()) == ["2026-03"]

    shutil.copytree(out_root / "releases" / "2026-03", out_root / "releases" / "26.03")
    with pytest.raises(ValueError, match="duplicate equivalent"):
        verify_quarterly_release_root(out_root)


def test_import_open_targets_quarterly_script_subprocess_smoke(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "import_open_targets_quarterly.py"
    help_proc = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "--out-root" in help_proc.stdout

    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    out_root = tmp_path / "q_out"
    import_proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--out-root",
            str(out_root),
            "--release",
            "2026-03",
            "--raw-dirs",
            str(raw),
            "--json",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert import_proc.returncode == 0, import_proc.stderr
    summary = json.loads(import_proc.stdout)
    assert summary["release"] == "2026-03"
    assert summary["drugs_mapped_to_chebi"] == 1

    verify_proc = subprocess.run(
        [sys.executable, str(script), "--out-root", str(out_root), "--verify", "--json"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_proc.returncode == 0, verify_proc.stderr
    verified = json.loads(verify_proc.stdout)
    assert verified["current_release"] == "2026-03"
    assert verified["releases"] == ["2026-03"]


def test_import_open_targets_quarterly_subprocess_load_order_and_clean_exit(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "import_open_targets_quarterly.py"
    env_src = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env_src["PYTHONPATH"] = f"{REPO_ROOT / 'src'}{os.pathsep}{REPO_ROOT / 'scripts'}"

    load_ok = subprocess.run(
        [
            sys.executable,
            "-c",
            "import import_open_targets_quarterly, sqlite3, pyarrow; sqlite3.connect(':memory:').close(); print('ok')",
        ],
        cwd=str(tmp_path),
        env=env_src,
        capture_output=True,
        text=True,
        check=False,
    )
    assert load_ok.returncode == 0 and load_ok.stdout.strip() == "ok", load_ok.stderr

    load_order_guard = subprocess.run(
        [
            sys.executable,
            "-c",
            "import pyarrow, import_open_targets_quarterly, sqlite3; print('ok')",
        ],
        cwd=str(tmp_path),
        env=env_src,
        capture_output=True,
        text=True,
        check=False,
    )
    if load_order_guard.returncode:
        assert "Import a4b (or sqlite3) before pyarrow" in load_order_guard.stderr, load_order_guard.stderr
    else:
        assert load_order_guard.stdout.strip() == "ok"

    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    out_root = tmp_path / "q_out"
    import_open_targets_quarterly(out_root=out_root, release="2026-03", raw_dirs=[raw])

    for i in range(5):
        verify_proc = subprocess.run(
            [sys.executable, str(script), "--out-root", str(out_root), "--verify", "--json"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_proc.returncode == 0, f"verify iter {i} rc={verify_proc.returncode}: {verify_proc.stderr}"
        assert verify_proc.stderr == "", verify_proc.stderr
        assert json.loads(verify_proc.stdout)["current_release"] == "2026-03"

    read_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; from a4b.imports import read_table; "
                "t = read_table(sys.argv[1], 'assertions'); assert t.num_rows > 0"
            ),
            str(out_root / "current" / "tables" / "assertions.parquet"),
        ],
        cwd=str(tmp_path),
        env=env_src,
        capture_output=True,
        text=True,
        check=False,
    )
    assert read_proc.returncode == 0, f"read_table rc={read_proc.returncode}: {read_proc.stderr}"
    assert read_proc.stderr == "", read_proc.stderr


def test_quarterly_guards_meta_cwd_empty_scores_older_quarter_and_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Symlinked registry/ directory works for default ChEMBL->ChEBI mapping
    linked_reg = tmp_path / "linked_reg_checkout"
    linked_reg.mkdir()
    (linked_reg / "registry").symlink_to(REPO_ROOT / "registry")
    assert load_chembl_to_chebi_from_registry_dir(linked_reg / "registry")["CHEMBL537"] == MAPPED_CHEBI

    # Default ChEMBL->ChEBI map does not depend on cwd
    raw = _make_raw_slice(tmp_path / "raw_q1", release="2026-03")
    fake_cwd = tmp_path / "other_checkout"
    (fake_cwd / "registry").mkdir(parents=True)
    (fake_cwd / "schema").mkdir()
    (fake_cwd / "registry" / "seed_terms.yaml").write_text(
        "terms:\n- id: CHEBI:424242\n  type: chemical\n  name: planted\n  synonyms: [CHEMBL537]\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(fake_cwd)
    res_cwd = import_open_targets_quarterly(out_root=tmp_path / "cwd_root", raw_dirs=[raw])
    assert res_cwd["drug_id_mapping"][MAPPED_CHEMBL] == MAPPED_CHEBI

    # Manifest release must agree with meta.json dataVersion
    bad_meta = _make_raw_slice(tmp_path / "bad_meta", release="2026-03")
    mdoc = json.loads((bad_meta / "meta.json").read_text(encoding="utf-8"))
    mdoc["response"]["data"]["meta"]["dataVersion"] = {"year": "26", "month": "09", "iteration": None}
    (bad_meta / "meta.json").write_text(json.dumps(mdoc, indent=1), encoding="utf-8")
    _resign_raw_slice(bad_meta)
    with pytest.raises(ValueError, match="dataVersion"):
        import_open_targets_quarterly(out_root=tmp_path / "bad_meta_root", raw_dirs=[bad_meta])
    with pytest.raises(ValueError, match="dataVersion"):
        build_open_targets_tables(bad_meta, tmp_path / "bad_meta_tables")

    # Empty datasourceScores fails loudly instead of silently dropping the overall row
    empty_ds = _make_raw_slice(tmp_path / "empty_ds", release="2026-03")
    adoc = json.loads((empty_ds / "associations.json").read_text(encoding="utf-8"))
    adoc["response"]["data"]["disease"]["associatedTargets"]["rows"][-1]["datasourceScores"] = []
    (empty_ds / "associations.json").write_text(json.dumps(adoc, indent=1), encoding="utf-8")
    _resign_raw_slice(empty_ds)
    with pytest.raises(ValueError, match="datasourceScores"):
        build_open_targets_tables(empty_ds, tmp_path / "empty_ds_tables")

    # Importing an older quarter after a newer one is refused
    raw_q2 = _make_raw_slice(tmp_path / "raw_q2", release="2026-06")
    q_root = tmp_path / "ordered_root"
    import_open_targets_quarterly(out_root=q_root, raw_dirs=[raw_q2])
    with pytest.raises(ValueError, match="older release"):
        import_open_targets_quarterly(out_root=q_root, raw_dirs=[raw])


def test_quarterly_release_reimport_is_byte_identical_across_paths_and_times(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _tree_hashes(root: Path) -> dict[str, str]:
        return {
            p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    raw = _make_raw_slice(tmp_path / "raw", release="2026-03")
    res_a = import_open_targets_quarterly(out_root=tmp_path / "a", raw_dirs=[raw])
    time.sleep(1.1)
    res_b = import_open_targets_quarterly(out_root=tmp_path / "b" / "nested", raw_dirs=[raw])
    assert res_a["imported_at"] == "2026-12-05T00:00:00+00:00"
    assert res_b["imported_at"] == res_a["imported_at"]
    assert _tree_hashes(tmp_path / "a" / "releases" / "2026-03") == _tree_hashes(
        tmp_path / "b" / "nested" / "releases" / "2026-03"
    )

    no_ts_raw = _make_raw_slice(tmp_path / "no_ts_raw", release="2026-03")
    m = json.loads((no_ts_raw / "manifest.json").read_text(encoding="utf-8"))
    m.pop("fetched_at", None)
    (no_ts_raw / "manifest.json").write_text(json.dumps(m, indent=1), encoding="utf-8")
    with pytest.raises(ValueError, match="deterministic imported_at"):
        import_open_targets_quarterly(out_root=tmp_path / "no_ts_fail", raw_dirs=[no_ts_raw])

    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1764936000")
    res_epoch = import_open_targets_quarterly(out_root=tmp_path / "no_ts_ok", raw_dirs=[no_ts_raw])
    assert res_epoch["imported_at"] == "2025-12-05T12:00:00+00:00"
