"""KAN-159: Paper-only relationships promoted to two-paper edges only after >= 2 independent papers.

Verifies owner rulings AQ, CC, and CD across compiler, disease_view, site export (+ schema), map_sqlite, and web/build.py:
- Single-paper claims stay claims-only (never promoted to two-paper edges).
- Two papers sharing the same dataset_id count as ONE source (not promoted; Rule CC).
- Author overlap does NOT disqualify dataset-independent papers, and shared authors are computed and shown (Rule CC).
- A paper plus its own recomputed Stage-1/vector dataset counts as ONE source (not promoted; Rule CD).
- Conflicting / mixed directions across >= 2 independent papers are flagged clearly (agree vs disagree / mixed).
- Two-paper edges are kept strictly apart from imported Open Targets / KB edges and surface recomputed data support.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys

from jsonschema import Draft202012Validator
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b._sqlite import sqlite3  # noqa: E402
from a4b.claim_identity import (  # noqa: E402
    build_two_paper_edges,
    claim_pair_independence,
    compute_direction_summary,
    compute_shared_authors,
    evaluate_group_independence,
    extract_paper_authors,
    group_claim_links,
    recomputed_records_for_claims,
    summarize_recomputed_support,
)
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.compiler import compile_map  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    DATA_SCHEMA_VERSION,
    ingest_table,
    reproduce_data_entry,
    stage1_claim_evidence_for_dirs,
)
from a4b.disease_view import disease_view, render_disease_view  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME, build_map_sqlite_release  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import review_task  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import claims_map, claims_map_input, export_site_data, render_disease_page  # noqa: E402
import web.build as web_build  # noqa: E402

from conftest import write_paper_entry  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    HUMAN,
    MOUSE,
    SYNTH_DISEASE,
    SYNTH_DISEASE_ALT,
    SYNTH_DISEASE_NAME,
    SYNTH_GENE_B,
    SYNTH_MOUSE_OBJ,
)

pytestmark = pytest.mark.usefixtures("no_network", "patch_synth_registry")


@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg


@pytest.fixture(scope="module")
def views(views_dir: Path) -> Path:
    return views_dir


def _write_two_paper_entry(
    papers_root: Path,
    paper_id: str,
    *,
    dataset_ids: list[str] | None,
    authors: list[Any] | None = None,
    subject: dict[str, Any] | None = None,
    obj: dict[str, Any] | None = None,
    predicate: str = "differs_between",
    direction: str = "increase",
    claim_type: str = "quantitative_result",
    retracted: bool = False,
    year: int = 2025,
    contributor: str = "fake_alice",
    rests_on: str = "both",
    schema_version: str = "0.3",
    data_availability: dict[str, Any] | None = None,
    disease_in_context: str | None = SYNTH_DISEASE,
) -> Path:
    subj_doc = subject or {"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"}
    obj_doc = obj or {"kind": "measured_outcome", "label": "FAKE_PAPER_ONLY_OUTCOME"}
    use_mouse = subj_doc.get("id") == SYNTH_MOUSE_OBJ
    ctx_doc = {
        "context_id": "ctx1",
        "taxon": MOUSE if use_mouse else HUMAN,
        "anatomy": [{"kind": "anatomy", "label": "FAKE_CORTEX"}],
        "cell_type": [],
        "model_system": "animal_in_vivo" if use_mouse else "human_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
        "disease_state": (
            {"kind": "disease", "id": disease_in_context, "label": SYNTH_DISEASE_NAME}
            if disease_in_context
            else None
        ),
    }
    exp_doc: dict[str, Any] = {
        "experiment_id": "exp1",
        "locator": "Results",
        "assay": "EFO:0008896",
        "design": "controlled_laboratory_experiment",
        "context_id": "ctx1",
        "reported_n": 6,
        "reported_unit": "donor",
        "data_availability": data_availability
        or (
            {"kind": "deposited_accession", "accession_or_file": dataset_ids[0]}
            if dataset_ids
            else {"kind": "not_deposited", "accession_or_file": None}
        ),
    }
    if dataset_ids:
        exp_doc["datasets"] = [
            {
                "dataset_id": did,
                "source_kind": "repository",
                "repository": "GEO",
                "described_as": f"synthetic dataset {did}",
                "locatable": True,
                "use": "reused",
            }
            for did in dataset_ids
        ]
    claim_doc: dict[str, Any] = {
        "claim_id": f"{paper_id}.c01",
        "subject": subj_doc,
        "predicate": predicate,
        "object": obj_doc,
        "direction": direction,
        "context_id": "ctx1",
        "claim_type": claim_type,
        "asserted_strength": "associational",
        "author_certainty": "demonstrated" if claim_type != "open_question" else "speculated",
        "backed_by": ["exp1"],
        "rests_on": rests_on,
        "locator": (
            {"section": "Discussion", "quote": "FAKE open question quote"}
            if claim_type == "open_question"
            else {"section": "Figure 1" if rests_on in ("figure", "both") else "Results"}
        ),
    }
    if claim_type != "open_question":
        claim_doc["significance"] = "significant"
    if predicate == "differs_between" and claim_type != "open_question":
        claim_doc["comparison"] = {"type": "two_group", "comparator": {"label": "FAKE_CONTROL"}}
    elif predicate == "associated_with" and claim_type != "open_question":
        claim_doc["comparison"] = {"type": "continuous"}

    return write_paper_entry(
        papers_root,
        paper_id,
        schema_version="0.4" if claim_type == "open_question" else schema_version,
        authors=authors,
        contributor=contributor,
        agent="fake-agent",
        model="fake-model",
        title=f"FAKE study {paper_id}",
        year=year,
        include_doi=False,
        retracted=retracted,
        contexts_override=[ctx_doc],
        experiments_override=[exp_doc],
        claims_override=[claim_doc],
    )


def _attach_stage1_data(
    pdir: Path,
    paper_id: str,
    tsv_path: Path,
    *,
    contributor: str,
    contributor_id: int,
    feature_label: str = "Synth_b",
    feature_id: str = SYNTH_GENE_B,
    effect_value: float = 1.50,
    direction_agreement: str = "agrees",
    reproduce_by: tuple[str, int] | None = None,
) -> None:
    spec = {
        "table_id": "TableS1_DE",
        "context_id": "ctx1",
        "experiment_id": "exp1",
        "taxon": MOUSE if feature_id == SYNTH_MOUSE_OBJ else HUMAN,
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": f"https://pmc-oa-opendata.s3.amazonaws.com/{paper_id}.1/TableS1.tsv",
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
            "se": None,
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    claim_ev = [
        {
            "claim_id": f"{paper_id}.c01",
            "link_type": "same_experiment",
            "variable_match": "exact",
            "context_match": "exact",
            "modality_match": "same",
            "feature_id": feature_id,
            "feature_label": feature_label,
            "effect_metric": "log2FC",
            "effect_value": effect_value,
            "se": None,
            "p_value": 1e-6,
            "p_adjust": 1e-4,
            "direction_agreement": direction_agreement,
            "source_row_index": 1,
        }
    ]
    rec = ingest_table(spec, tsv_path, claim_evidence=claim_ev, feature_map={feature_label: feature_id})
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_id,
        "a4b_version": "0.1.0",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "environment": {"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
        "provenance": {
            "contributor": contributor,
            "contributor_id": contributor_id,
            "agent": "fake-agent",
            "model": "fake-model",
            "submitted_at": "2026-12-06T00:00:00Z",
        },
        "skipped_method_performance_claims": 0,
        "tables": [rec],
    }
    (pdir / "data.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    if reproduce_by is not None:
        rlogin, ruid = reproduce_by
        reproduce_data_entry(
            pdir,
            contributor=rlogin,
            contributor_id=ruid,
            agent="fake-agent",
            model="fake-model",
            table_files={"TableS1_DE": tsv_path},
            feature_map={feature_label: feature_id},
        )


def _setup_repo_root(tmp_path: Path, papers_dir: Path) -> Path:
    root = tmp_path / f"repo_{id(papers_dir)}"
    root.mkdir(parents=True, exist_ok=True)
    for name in ("registry", "schema"):
        target = root / name
        if not target.exists():
            target.symlink_to(REPO_ROOT / name, target_is_directory=True)
    if (root / "papers").exists():
        shutil.rmtree(root / "papers")
    shutil.copytree(papers_dir, root / "papers")
    return root


def _validate_site_export(site_json: dict, def_name: str | None = None) -> None:
    schema_path = REPO_ROOT / "src" / "a4b" / "site_export.schema.json"
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    if def_name is None:
        Draft202012Validator(raw).validate(site_json)
        return
    sub = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": raw["$defs"],
        "$ref": f"#/$defs/{def_name}",
    }
    Draft202012Validator(sub).validate(site_json)


def test_single_paper_and_same_dataset_stay_claims_only(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """AQ + CC: 1 paper, or 2 papers sharing one dataset_id, NEVER becomes a two-paper edge."""
    papers_single = tmp_path / "papers_single"
    _write_two_paper_entry(papers_single, "PMC0000591", dataset_ids=["GSE_SYNTH_A"])

    rows1, yrs1, lo1 = claims_map_input(papers_single, reg)
    cm1 = claims_map(rows1, yrs1, lo1, reg)
    assert cm1["counts"]["edge"] == 0
    assert cm1["counts"]["two_paper_edges"] == 0
    assert cm1["two_paper_edges"] == []
    assert cm1["links"][0]["status"] == "claim"
    _validate_site_export(cm1, "claimsMap")

    # Now add a second paper citing the exact same dataset (case-insensitive match) -> still 1 source (CC).
    papers_same_ds = tmp_path / "papers_same_ds"
    _write_two_paper_entry(papers_same_ds, "PMC0000591", dataset_ids=["GSE_SYNTH_SHARED"])
    _write_two_paper_entry(papers_same_ds, "PMC0000592", dataset_ids=["gse_synth_shared"])

    rows2, yrs2, lo2 = claims_map_input(papers_same_ds, reg)
    cm2 = claims_map(rows2, yrs2, lo2, reg)
    assert cm2["counts"]["links"] == 1
    assert cm2["counts"]["edge"] == 0
    assert cm2["counts"]["two_paper_edges"] == 0
    assert cm2["two_paper_edges"] == []
    assert cm2["links"][0]["status"] == "claim"

    dv = disease_view(SYNTH_DISEASE, papers_same_ds, views, reg=reg)
    assert dv["n_two_paper_edges"] == 0
    assert dv["two_paper_edges"] == []

    root = _setup_repo_root(tmp_path, papers_same_ds)
    vdir = tmp_path / "vectors_same"
    vdir.mkdir()
    summary = compile_map(vdir, tmp_path / "same.sqlite", repo_root=root)
    assert summary["n_two_paper_edges"] == 0


def test_paper_plus_own_recomputed_data_counts_as_one_source_rule_cd(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """Rule CD: 1 paper + its own Stage-1 recomputed dataset counts as ONE source, NOT a two-paper edge."""
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nSynth_b\t1.50\t1e-6\t1e-4\n", encoding="utf-8")

    pdir = _write_two_paper_entry(
        papers,
        "PMC0000593",
        dataset_ids=["GSE_SYNTH_OWN"],
        authors=["Fake Author One", "Fake Author Two"],
        subject={"kind": "gene", "id": SYNTH_GENE_B, "label": "Synth_b"},
        obj={"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
        data_availability={"kind": "supplementary_table", "accession_or_file": "TableS1.tsv"},
    )
    _attach_stage1_data(
        pdir,
        "PMC0000593",
        tsv,
        contributor="fakealice",
        contributor_id=1001,
        feature_label="Synth_b",
        feature_id=SYNTH_GENE_B,
        effect_value=1.50,
        direction_agreement="agrees",
        reproduce_by=("fakeverifier", 1002),
    )

    exp_dir = tmp_path / "site_export"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm_doc, "claimsMap")
    assert cm_doc["counts"]["two_paper_edges"] == 0
    assert cm_doc["two_paper_edges"] == []
    assert cm_doc["counts"]["edge"] == 0
    assert cm_doc["links"][0]["status"] == "claim"
    # Recomputed support from the paper's own Stage-1 dataset is still attached on the claim link.
    assert cm_doc["links"][0]["recomputed_support"]["supported"] is True
    assert cm_doc["links"][0]["recomputed_support"]["status"] == "supported"

    dv = disease_view(SYNTH_DISEASE, papers, views, reg=reg)
    assert dv["n_two_paper_edges"] == 0
    assert dv["two_paper_edges"] == []

    root = _setup_repo_root(tmp_path, papers)
    vdir = tmp_path / "vectors"
    vdir.mkdir()
    summary = compile_map(vdir, tmp_path / "cd.sqlite", repo_root=root)
    assert summary["n_two_paper_edges"] == 0


def test_two_independent_papers_with_shared_authors_and_stage1_support_across_stack(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """Rules AQ + CC: >= 2 dataset-independent papers form a separate two-paper edge with shared authors and Stage-1 support."""
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nSynth_obj\t1.80\t1e-6\t1e-4\n", encoding="utf-8")

    # Paper 1 and Paper 2 cite DIFFERENT datasets and share two authors (including "Last, First" and dict format).
    p1 = _write_two_paper_entry(
        papers,
        "PMC0000594",
        dataset_ids=["GSE_SYNTH_IND_1"],
        authors=["Alice Fake", "Bob Shared", {"given": "Carol", "family": "Overlap"}],
        subject={"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"},
        obj={"kind": "measured_outcome", "label": "FAKE_NOVEL_OUTCOME"},
        contributor="fakealice",
        year=2024,
        data_availability={"kind": "supplementary_table", "accession_or_file": "TableS1.tsv"},
    )
    _attach_stage1_data(
        p1,
        "PMC0000594",
        tsv,
        contributor="fakealice",
        contributor_id=2001,
        feature_label="Synth_obj",
        feature_id=SYNTH_MOUSE_OBJ,
        effect_value=1.80,
        direction_agreement="agrees",
        reproduce_by=("fakeverifier", 2002),
    )

    _write_two_paper_entry(
        papers,
        "PMC0000595",
        dataset_ids=["GSE_SYNTH_IND_2"],
        authors=["Shared, Bob", "Overlap, Carol", "Dana Unique"],
        subject={"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"},
        obj={"kind": "measured_outcome", "label": "FAKE_NOVEL_OUTCOME"},
        contributor="fakebob",
        year=2025,
    )

    # 1. compiler.compile_map: SQLite table + summary counts
    root = _setup_repo_root(tmp_path, papers)
    vdir = tmp_path / "vectors"
    vdir.mkdir()
    comp_db = tmp_path / "map.sqlite"
    summary = compile_map(vdir, comp_db, repo_root=root)
    assert summary["n_two_paper_edges"] == 1
    assert summary["two_paper_edges_by_direction_status"] == {"agree": 1, "disagree": 0, "mixed": 0}
    assert summary["n_two_paper_edges_recomputed_supported"] == 1
    assert summary["n_two_paper_edges_with_shared_authors"] == 1

    conn = sqlite3.connect(comp_db)
    try:
        tp_rows = conn.execute(
            "SELECT edge_kind, n_independent_papers, direction_status, shared_authors_json, "
            "recomputed_supported, recomputed_status FROM two_paper_edges"
        ).fetchall()
    finally:
        conn.close()
    assert len(tp_rows) == 1
    edge_kind, n_indep, dir_status, authors_json, recomp_sup, recomp_status = tp_rows[0]
    assert edge_kind == "two_paper_claim"
    assert n_indep == 2
    assert dir_status == "agree"
    assert json.loads(authors_json) == ["Bob Shared", "Carol Overlap"]
    assert recomp_sup == 1
    assert recomp_status == "supported"

    # 2. disease_view: strict separation from imported Open Targets/KB edges
    dv_baseline = disease_view(SYNTH_DISEASE, papers, views, reg=reg)
    # Remove papers? Compare imported backbone gene count directly against disease_view output:
    assert dv_baseline["n_two_paper_edges"] == 1
    assert dv_baseline["links"] == []
    assert dv_baseline["n_claims_linked"] == 0
    assert dv_baseline["n_claims_observed"] == 0
    # Imported Open Targets genes in backbone stay untouched (no paper-only gene added to genes_associated).
    imported_gene_ids = {g["gene_id"] for g in dv_baseline["parts"]["genes_associated"]["rows"]}
    assert all(g.startswith("ENSG") for g in imported_gene_ids)

    tp_dv = dv_baseline["two_paper_edges"][0]
    assert tp_dv["edge_kind"] == "two_paper_claim"
    assert tp_dv["matches_imported_edge"] is False
    assert tp_dv["n_independent_papers"] == 2
    assert tp_dv["paper_ids"] == ["PMC0000594", "PMC0000595"]
    assert tp_dv["shared_authors"] == ["Bob Shared", "Carol Overlap"]
    assert tp_dv["direction_status"] == "agree"
    assert tp_dv["directions_agree"] is True
    assert tp_dv["recomputed_support"]["supported"] is True
    assert tp_dv["recomputed_support"]["status"] == "supported"

    rendered_dv = render_disease_view(dv_baseline)
    assert "TWO-PAPER EDGES (1" in rendered_dv
    assert "Bob Shared, Carol Overlap" in rendered_dv
    assert "author table: supported" in rendered_dv
    assert "rule: different datasets (different_datasets)" in rendered_dv

    # 3. site.export_site_data + site_export.schema.json + disease HTML
    exp_dir = tmp_path / "site_export"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm_doc, "claimsMap")
    assert cm_doc["counts"]["two_paper_edges"] == 1
    assert cm_doc["counts"]["edge"] == 1
    assert len(cm_doc["two_paper_edges"]) == 1
    tp_cm = cm_doc["two_paper_edges"][0]
    assert tp_cm["shared_authors"] == ["Bob Shared", "Carol Overlap"]
    assert tp_cm["recomputed_support"]["supported"] is True
    assert cm_doc["links"][0]["shared_authors"] == ["Bob Shared", "Carol Overlap"]
    assert cm_doc["links"][0]["recomputed_support"]["supported"] is True

    disease_json = json.loads((exp_dir / "MONDO_9999001.json").read_text(encoding="utf-8"))
    _validate_site_export(disease_json)
    assert len(disease_json["two_paper_edges"]) == 1
    assert disease_json["stats"]["claims_from_papers"] == 0
    assert disease_json["stats"]["genes_associated"] == len(imported_gene_ids)

    disease_html = render_disease_page(disease_json)
    assert 'id="two-paper-edges"' in disease_html
    assert "Bob Shared, Carol Overlap" in disease_html
    assert "supported" in disease_html

    # 4. map_sqlite release
    rel_dir = tmp_path / "release"
    build_map_sqlite_release(exp_dir, rel_dir, papers_root=papers, repo_root=REPO_ROOT, reg=reg)
    rel_conn = sqlite3.connect(f"file:{rel_dir / MAP_SQLITE_FILENAME}?mode=ro", uri=True)
    try:
        rel_rows = rel_conn.execute(
            "SELECT edge_kind, independent_paper_count, direction_status, shared_authors_json, "
            "recomputed_supported, recomputed_status FROM two_paper_edges"
        ).fetchall()
    finally:
        rel_conn.close()
    assert len(rel_rows) == 1
    assert rel_rows[0][0] == "two_paper_claim"
    assert rel_rows[0][1] == 2
    assert json.loads(rel_rows[0][3]) == ["Bob Shared", "Carol Overlap"]
    assert rel_rows[0][4] == 1

    # 5. web/build.py full static site build
    site_out = tmp_path / "web_out"
    web_build.build_first_slice(exp_dir, site_out, repo_root=REPO_ROOT)
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert 'id="two-paper-edges"' in map_html
    assert "Two-paper edges (paper-derived) (1)" in map_html
    assert "Bob Shared, Carol Overlap" in map_html
    assert "supported" in map_html


def test_conflicting_and_mixed_directions_across_independent_papers(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """Two independent papers that disagree -> promoted to two_paper_edges with direction_status='disagree' (and 'mixed' for 3+)."""
    papers_disagree = tmp_path / "papers_disagree"
    _write_two_paper_entry(
        papers_disagree,
        "PMC0000596",
        dataset_ids=["GSE_SYNTH_D1"],
        direction="increase",
    )
    _write_two_paper_entry(
        papers_disagree,
        "PMC0000597",
        dataset_ids=["GSE_SYNTH_D2"],
        direction="decrease",
    )

    exp_dir = tmp_path / "site_disagree"
    export_site_data([SYNTH_DISEASE], papers_disagree, views, exp_dir, reg=reg, repo_root=REPO_ROOT)
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm_doc, "claimsMap")

    # Backward compatibility: `links[].status` stays 'claim' when directions disagree, while `two_paper_edges` promotes it.
    assert cm_doc["counts"]["edge"] == 0
    assert cm_doc["counts"]["two_paper_edges"] == 1
    assert cm_doc["links"][0]["status"] == "claim"
    tpe = cm_doc["two_paper_edges"][0]
    assert tpe["n_independent_papers"] == 2
    assert tpe["directions"] == ["decrease", "increase"]
    assert tpe["directions_agree"] is False
    assert tpe["direction_status"] == "disagree"
    assert tpe["direction_counts"] == {"decrease": 1, "increase": 1}

    site_out = tmp_path / "web_disagree"
    web_build.build_first_slice(exp_dir, site_out, repo_root=REPO_ROOT)
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert "Two-paper edges (paper-derived) (1)" in map_html
    assert "disagree (decrease, increase)" in map_html

    # Adding a 3rd independent paper agreeing with increase -> still direction_status='disagree' with breakdown counts.
    papers_three = tmp_path / "papers_three"
    shutil.copytree(papers_disagree, papers_three)
    _write_two_paper_entry(
        papers_three,
        "PMC0000598",
        dataset_ids=["GSE_SYNTH_D3"],
        direction="increase",
    )
    rows_3, yrs_3, lo_3 = claims_map_input(papers_three, reg)
    cm_3 = claims_map(rows_3, yrs_3, lo_3, reg)
    assert cm_3["counts"]["two_paper_edges"] == 1
    tpe_3 = cm_3["two_paper_edges"][0]
    assert tpe_3["n_independent_papers"] == 3
    assert tpe_3["directions_agree"] is False
    assert tpe_3["direction_status"] == "disagree"
    assert tpe_3["direction_counts"] == {"decrease": 1, "increase": 2}

    # Non-opposing differing directions (increase vs not_stated) -> direction_status='mixed'.
    papers_mixed = tmp_path / "papers_mixed"
    _write_two_paper_entry(papers_mixed, "PMC0000605", dataset_ids=["GSE_SYNTH_M1"], direction="increase")
    _write_two_paper_entry(papers_mixed, "PMC0000606", dataset_ids=["GSE_SYNTH_M2"], direction="not_stated")
    rows_m, yrs_m, lo_m = claims_map_input(papers_mixed, reg)
    cm_m = claims_map(rows_m, yrs_m, lo_m, reg)
    assert cm_m["counts"]["two_paper_edges"] == 1
    tpe_m = cm_m["two_paper_edges"][0]
    assert tpe_m["directions_agree"] is False
    assert tpe_m["direction_status"] == "mixed"
    assert tpe_m["direction_counts"] == {"increase": 1, "not_stated": 1}


def test_recomputed_contradiction_disputed_and_retracted_or_open_question_exclusions(
    tmp_path: Path, reg: Registry
) -> None:
    """Contradicted/disputed recomputation stays flagged; retracted papers and open_question claims do not promote."""
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nSynth_obj\t-1.40\t1e-6\t1e-4\n", encoding="utf-8")

    p1 = _write_two_paper_entry(
        papers,
        "PMC0000599",
        dataset_ids=["GSE_SYNTH_R1"],
        data_availability={"kind": "supplementary_table", "accession_or_file": "TableS1.tsv"},
    )
    _attach_stage1_data(
        p1,
        "PMC0000599",
        tsv,
        contributor="fakealice",
        contributor_id=3001,
        feature_label="Synth_obj",
        feature_id=SYNTH_MOUSE_OBJ,
        effect_value=-1.40,
        direction_agreement="disagrees",
    )
    _write_two_paper_entry(papers, "PMC0000600", dataset_ids=["GSE_SYNTH_R2"])

    rows, yrs, lo = claims_map_input(papers, reg)
    edges = build_two_paper_edges(
        rows,
        yrs,
        reg,
        recomputed_by_claim={
            ("PMC0000599", "PMC0000599.c01"): [
                {
                    "source": "stage1_data_table",
                    "paper_id": "PMC0000599",
                    "claim_id": "PMC0000599.c01",
                    "verification_status": "reproduced",
                    "direction_agreement": "disagrees",
                }
            ]
        },
        repo_root=REPO_ROOT,
    )
    assert len(edges) == 1
    assert edges[0]["recomputed_support"]["supported"] is False
    assert edges[0]["recomputed_support"]["status"] == "contradicted"
    assert edges[0]["recomputed_support"]["n_disagrees"] == 1

    # Disputed verification_status prevents Stage-1 claim evidence from counting as supported.
    disputed_edges = build_two_paper_edges(
        rows,
        yrs,
        reg,
        recomputed_by_claim={
            ("PMC0000599", "PMC0000599.c01"): [
                {
                    "source": "stage1_data_table",
                    "paper_id": "PMC0000599",
                    "claim_id": "PMC0000599.c01",
                    "verification_status": "disputed",
                    "direction_agreement": "agrees",
                }
            ]
        },
        repo_root=REPO_ROOT,
    )
    assert len(disputed_edges) == 1
    assert disputed_edges[0]["recomputed_support"]["supported"] is False
    assert disputed_edges[0]["recomputed_support"]["status"] == "disputed"

    # Retracted second paper -> never promoted.
    papers_ret = tmp_path / "papers_ret"
    _write_two_paper_entry(papers_ret, "PMC0000601", dataset_ids=["GSE_SYNTH_OK"])
    _write_two_paper_entry(papers_ret, "PMC0000602", dataset_ids=["GSE_SYNTH_RET"], retracted=True)
    rows_r, yrs_r, lo_r = claims_map_input(papers_ret, reg)
    cm_r = claims_map(rows_r, yrs_r, lo_r, reg)
    assert cm_r["counts"]["two_paper_edges"] == 0
    assert cm_r["two_paper_edges"] == []
    assert cm_r["counts"]["edge"] == 0
    assert cm_r["links"][0]["status"] == "claim"

    # Open question second paper -> never promoted.
    papers_oq = tmp_path / "papers_oq"
    _write_two_paper_entry(
        papers_oq,
        "PMC0000603",
        dataset_ids=["GSE_SYNTH_OQ1"],
        predicate="associated_with",
        obj={"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
        direction="not_stated",
    )
    _write_two_paper_entry(
        papers_oq,
        "PMC0000604",
        dataset_ids=["GSE_SYNTH_OQ2"],
        predicate="associated_with",
        obj={"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
        claim_type="open_question",
        direction="not_stated",
        rests_on="text",
    )
    rows_o, yrs_o, lo_o = claims_map_input(papers_oq, reg)
    cm_o = claims_map(rows_o, yrs_o, lo_o, reg)
    assert cm_o["counts"]["two_paper_edges"] == 0
    assert cm_o["two_paper_edges"] == []


def _write_conflict_review(folder: Path, reviewer: str = "fakereviewer", reviewer_id: int = 9001) -> Path:
    raw = (folder / "claims.yaml").read_bytes()
    claims_doc = yaml.safe_load(raw.decode("utf-8"))
    task = review_task(folder.name, reviewer_id, claims_doc["claims"])
    verdicts = [
        {
            "claim_id": c["claim_id"],
            "verdict": "conflicts",
            "quote": "A sentence from the paper.",
            "where": "Results",
            "note": "Conflicts with figure/table.",
        }
        for c in task
    ]
    doc = {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": hashlib.sha256(raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "fake-model",
            "reviewed_at": "2026-12-08",
        },
        "verdicts": verdicts,
    }
    rpath = folder / "reviews" / f"{reviewer.lower()}.yaml"
    rpath.parent.mkdir(exist_ok=True)
    rpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return rpath


def test_claim_level_disputed_review_blocks_recomputed_support_and_promotion(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """A claim-level `disputed` review never yields recomputed_support.supported=True and never promotes."""
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nSynth_obj\t1.80\t1e-6\t1e-4\n", encoding="utf-8")

    p1 = _write_two_paper_entry(
        papers,
        "PMC0000611",
        dataset_ids=["GSE_SYNTH_DISP_1"],
        data_availability={"kind": "supplementary_table", "accession_or_file": "TableS1.tsv"},
    )
    _attach_stage1_data(
        p1,
        "PMC0000611",
        tsv,
        contributor="fakealice",
        contributor_id=4001,
        feature_label="Synth_obj",
        feature_id=SYNTH_MOUSE_OBJ,
        effect_value=1.80,
        direction_agreement="agrees",
        reproduce_by=("fakebob", 4002),
    )
    _write_conflict_review(p1)
    _write_two_paper_entry(papers, "PMC0000612", dataset_ids=["GSE_SYNTH_DISP_2"])

    exp_dir = tmp_path / "exp_2"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir, reg=reg, repo_root=REPO_ROOT)
    cm = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm, "claimsMap")
    assert cm["counts"]["two_paper_edges"] == 0
    assert cm["two_paper_edges"] == []
    assert cm["counts"]["edge"] == 0
    assert cm["links"][0]["status"] == "claim"
    assert cm["links"][0]["recomputed_support"]["supported"] is False
    assert cm["links"][0]["recomputed_support"]["status"] == "disputed"
    assert cm["links"][0]["recomputed_support"]["stage1_verification_statuses"] == ["reproduced"]

    dv = disease_view(SYNTH_DISEASE, papers, views, reg=reg)
    assert dv["n_two_paper_edges"] == 0

    root = _setup_repo_root(tmp_path, papers)
    vdir = tmp_path / "vectors_2"
    vdir.mkdir()
    summary = compile_map(vdir, tmp_path / "disp2.sqlite", repo_root=root)
    assert summary["n_two_paper_edges"] == 0

    # Adding a 3rd independent non-disputed paper promotes only the 2 non-disputed papers.
    _write_two_paper_entry(papers, "PMC0000613", dataset_ids=["GSE_SYNTH_DISP_3"])
    exp_dir3 = tmp_path / "exp_3"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir3, reg=reg, repo_root=REPO_ROOT)
    cm3 = json.loads((exp_dir3 / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm3, "claimsMap")
    assert cm3["counts"]["two_paper_edges"] == 1
    assert cm3["two_paper_edges"][0]["paper_ids"] == ["PMC0000612", "PMC0000613"]
    assert cm3["two_paper_edges"][0]["n_independent_papers"] == 2
    assert cm3["links"][0]["status"] == "edge"
    assert cm3["links"][0]["recomputed_support"]["supported"] is False
    assert cm3["links"][0]["recomputed_support"]["status"] == "disputed"


def test_disease_view_matches_disease_endpoint_without_disease_context(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two-paper edges whose source or target is `disease:<D>` appear in disease_view(D) even when context.disease_state is null."""
    papers = tmp_path / "papers_ep"
    _write_two_paper_entry(
        papers,
        "PMC0000621",
        dataset_ids=["GSE_SYNTH_EP1"],
        subject={"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
        obj={"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
        predicate="associated_with",
        direction="not_stated",
        disease_in_context=None,
    )
    _write_two_paper_entry(
        papers,
        "PMC0000622",
        dataset_ids=["GSE_SYNTH_EP2"],
        subject={"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
        obj={"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME},
        predicate="associated_with",
        direction="not_stated",
        disease_in_context=None,
    )

    dv = disease_view(SYNTH_DISEASE, papers, views, reg=reg)
    assert dv["n_two_paper_edges"] == 1
    tp = dv["two_paper_edges"][0]
    assert f"disease:{SYNTH_DISEASE}" in (tp["source"], tp["target"])
    assert tp["matches_imported_edge"] is True

    exp_dir = tmp_path / "exp_ep"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir, reg=reg, repo_root=REPO_ROOT)
    d_json = json.loads((exp_dir / "MONDO_9999001.json").read_text(encoding="utf-8"))
    _validate_site_export(d_json)
    assert len(d_json["two_paper_edges"]) == 1

    # Descendant disease endpoint also matches parent disease_view when is_a relation exists in registry.
    monkeypatch.setattr(
        reg,
        "relations",
        [
            *reg.relations,
            {
                "subject": SYNTH_DISEASE_ALT,
                "predicate": "is_a",
                "object": SYNTH_DISEASE,
                "source": "Synthetic Test",
                "release": "test",
            },
        ],
    )
    papers_child = tmp_path / "papers_child"
    _write_two_paper_entry(
        papers_child,
        "PMC0000623",
        dataset_ids=["GSE_SYNTH_CH1"],
        subject={"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
        obj={"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"},
        predicate="associated_with",
        direction="not_stated",
        disease_in_context=None,
    )
    _write_two_paper_entry(
        papers_child,
        "PMC0000624",
        dataset_ids=["GSE_SYNTH_CH2"],
        subject={"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
        obj={"kind": "disease", "id": SYNTH_DISEASE_ALT, "label": "synthetic fixture condition B"},
        predicate="associated_with",
        direction="not_stated",
        disease_in_context=None,
    )
    dv_parent = disease_view(SYNTH_DISEASE, papers_child, views, reg=reg)
    assert dv_parent["n_two_paper_edges"] == 1


def test_author_matching_orcid_unicode_suffix_and_middle_initials() -> None:
    """Shared-author normalization handles ORCID, NFC/NFD accents, 3-part suffixes, and middle initials without false positives."""
    assert extract_paper_authors(["Smith, John, Jr.", "Jose\u0301 Garci\u0301a"]) == [
        "John Smith Jr.",
        "José García",
    ]
    assert compute_shared_authors(
        ["P1", "P2"],
        {
            "P1": [{"name": "J. Doe", "orcid": "0000-0001-2345-6789"}],
            "P2": [{"name": "Jane Doe", "orcid": "https://orcid.org/0000-0001-2345-6789"}],
        },
    ) == ["Jane Doe"]
    assert compute_shared_authors(
        ["P1", "P2"],
        {
            "P1": [{"name": "Jane Doe", "orcid": "0000-0001-2345-6789"}],
            "P2": [{"name": "Jane Doe", "orcid": "0000-0002-0000-0000"}],
        },
    ) == []
    assert compute_shared_authors(["P1", "P2"], {"P1": ["J. Doe"], "P2": ["Jane Doe"]}) == []
    assert compute_shared_authors(["P1", "P2"], {"P1": ["José García"], "P2": ["Jose\u0301 Garci\u0301a"]}) == ["José García"]
    assert compute_shared_authors(["P1", "P2"], {"P1": ["José García"], "P2": ["Jose Garcia"]}) == ["José García"]
    assert compute_shared_authors(["P1", "P2"], {"P1": ["Smith, John, Jr."], "P2": ["John Smith Jr."]}) == ["John Smith Jr."]
    assert compute_shared_authors(["P1", "P2"], {"P1": ["Alice M. Fake"], "P2": ["Alice Fake"]}) == ["Alice M. Fake"]
    assert compute_shared_authors(["P1", "P2"], {"P1": ["Alice M. Fake"], "P2": ["Alice K. Fake"]}) == []


def test_b1_paper_id_rule_blocks_shared_accession_and_labels_honestly(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """B1: Unnamed-dataset papers promote only when entries share zero accessions, and UI never calls them dataset-independent."""
    # Two entries sharing an accession in data_availability (with no datasets[] named on claims) must NOT promote.
    papers_shared_acc = tmp_path / "papers_shared_acc"
    _write_two_paper_entry(
        papers_shared_acc,
        "PMC0000631",
        dataset_ids=None,
        data_availability={"kind": "deposited_accession", "accession_or_file": "PRJNA0000001"},
    )
    _write_two_paper_entry(
        papers_shared_acc,
        "PMC0000632",
        dataset_ids=None,
        data_availability={"kind": "deposited_accession", "accession_or_file": "PRJNA0000001"},
    )
    rows_s, yrs_s, lo_s = claims_map_input(papers_shared_acc, reg)
    cm_s = claims_map(rows_s, yrs_s, lo_s, reg)
    assert cm_s["counts"]["two_paper_edges"] == 0
    assert cm_s["two_paper_edges"] == []
    assert cm_s["links"][0]["status"] == "claim"

    # Direct claim_pair_independence check with shared entry_dataset_ids and unnamed claims:
    ind_shared = claim_pair_independence(
        "PMC1", None, [], ["PRJNA0000001"],
        "PMC2", None, [], ["prjna0000001"],
    )
    assert ind_shared["independent"] is False
    assert ind_shared["reason"] == "same_dataset"

    # Two papers with no dataset and no shared accession DO promote under `different_paper_ids`,
    # and disease page + /map/ render the honest rule instead of claiming "dataset-independent".
    papers_no_acc = tmp_path / "papers_no_acc"
    _write_two_paper_entry(papers_no_acc, "PMC0000633", dataset_ids=None)
    _write_two_paper_entry(papers_no_acc, "PMC0000634", dataset_ids=None)
    exp_dir = tmp_path / "exp_b1"
    export_site_data([SYNTH_DISEASE], papers_no_acc, views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm_doc, "claimsMap")
    assert len(cm_doc["two_paper_edges"]) == 1
    assert cm_doc["two_paper_edges"][0]["independence_rule"] == "different_paper_ids"

    disease_json = json.loads((exp_dir / "MONDO_9999001.json").read_text(encoding="utf-8"))
    disease_html = render_disease_page(disease_json)
    assert "dataset-independent" not in disease_html
    assert "different_paper_ids" in disease_html

    site_out = tmp_path / "web_b1"
    web_build.build_first_slice(exp_dir, site_out, repo_root=REPO_ROOT)
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert "dataset-independent" not in map_html
    assert "different_paper_ids" in map_html


def test_b2_f1_f2_f5_unreproduced_table_retracted_link_authors_and_match_fields(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    """B2, F1, F2, F5: Unreproduced Stage-1 tables never display as supported; retracted link tables excluded;
    unrecorded authors say 'not recorded'; mismatched claim_evidence fields count as not_comparable."""
    papers = tmp_path / "papers"
    tsv = tmp_path / "TableS1.tsv"
    tsv.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nSynth_obj\t1.80\t1e-6\t1e-4\n", encoding="utf-8")

    # Stage-1 table with 0 reproductions -> not_yet_reproduced
    p1 = _write_two_paper_entry(
        papers,
        "PMC0000641",
        dataset_ids=["GSE_SYNTH_B2_1"],
        subject={"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"},
        obj={"kind": "measured_outcome", "label": "FAKE_B2_OUTCOME"},
        data_availability={"kind": "supplementary_table", "accession_or_file": "TableS1.tsv"},
    )
    _attach_stage1_data(
        p1,
        "PMC0000641",
        tsv,
        contributor="fakealice",
        contributor_id=5001,
        feature_label="Synth_obj",
        feature_id=SYNTH_MOUSE_OBJ,
        effect_value=1.80,
        direction_agreement="agrees",
        reproduce_by=None,
    )
    _write_two_paper_entry(
        papers,
        "PMC0000642",
        dataset_ids=["GSE_SYNTH_B2_2"],
        subject={"kind": "gene", "id": SYNTH_MOUSE_OBJ, "label": "Synth_obj"},
        obj={"kind": "measured_outcome", "label": "FAKE_B2_OUTCOME"},
    )

    exp_dir = tmp_path / "exp_b2"
    export_site_data([SYNTH_DISEASE], papers, views, exp_dir, reg=reg, repo_root=REPO_ROOT)
    cm_doc = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    _validate_site_export(cm_doc, "claimsMap")
    tp = cm_doc["two_paper_edges"][0]
    assert tp["recomputed_support"]["supported"] is False
    assert tp["recomputed_support"]["status"] == "not_yet_reproduced"
    assert tp["authors_recorded"] is False

    lk = cm_doc["links"][0]
    assert lk["recomputed_support"]["supported"] is False
    assert lk["recomputed_support"]["status"] == "not_yet_reproduced"

    disease_json = json.loads((exp_dir / "MONDO_9999001.json").read_text(encoding="utf-8"))
    disease_html = render_disease_page(disease_json)
    assert "not yet reproduced" in disease_html.lower()
    assert "not recorded" in disease_html

    site_out = tmp_path / "web_b2"
    web_build.build_first_slice(exp_dir, site_out, repo_root=REPO_ROOT)
    map_html = (site_out / "map" / "index.html").read_text(encoding="utf-8")
    assert "Recomputed data support: supported" not in map_html
    assert "not yet reproduced" in map_html.lower()
    assert "<td>not recorded</td>" in map_html
    assert "<td>None</td>" not in map_html

    # F1: Retracted paper's Stage-1 table must not count toward link-level recomputed_support.
    rows, yrs, lo = claims_map_input(papers, reg)
    retracted_row = {**rows[0], "paper_retracted": True}
    cm_ret = claims_map(
        [retracted_row],
        {"PMC0000641": 2025},
        [],
        reg,
        recomputed_by_claim={
            ("PMC0000641", "PMC0000641.c01"): [
                {
                    "source": "stage1_data_table",
                    "paper_id": "PMC0000641",
                    "claim_id": "PMC0000641.c01",
                    "verification_status": "reproduced",
                    "direction_agreement": "agrees",
                }
            ]
        },
    )
    assert "recomputed_support" not in cm_ret["links"][0]

    # F5: variable_match/context_match='different' and link_type='independent_dataset' count as not_comparable.
    for bad_fields in (
        {"variable_match": "different"},
        {"context_match": "different"},
        {"modality_match": "different"},
        {"link_type": "independent_dataset"},
    ):
        rs = summarize_recomputed_support([
            {
                "source": "stage1_data_table",
                "paper_id": "PMC1",
                "claim_id": "PMC1.c01",
                "verification_status": "reproduced",
                "direction_agreement": "agrees",
                **bad_fields,
            }
        ])
        assert rs["supported"] is False
        assert rs["status"] == "not_comparable"
        assert rs["n_agrees"] == 0
        assert rs["n_not_comparable"] == 1


def test_f3_f4_f6_f7_f8_scale_author_shape_determinism_and_cap(
    tmp_path: Path, reg: Registry
) -> None:
    """F3, F4, F6, F7, F8: fast hub independence & authors, author shape check, deterministic node labels, and /map/ cap."""
    import time

    # F3: 400-paper hub + large author lists stay sub-second.
    hub_rows = [
        {
            "claim_id": f"PMC{i:04d}.c01",
            "paper_id": f"PMC{i:04d}",
            "direction": "increase",
            "dataset_ids": json.dumps([f"GSE{i:04d}"]),
            "named_dataset_ids": json.dumps([f"GSE{i:04d}"]),
            "entry_dataset_ids": json.dumps([f"GSE{i:04d}"]),
        }
        for i in range(400)
    ]
    t0 = time.perf_counter()
    ind_hub = evaluate_group_independence(hub_rows)
    assert ind_hub["n_independent_papers"] == 400
    assert ind_hub["best_rule"] == "different_datasets"
    assert time.perf_counter() - t0 < 1.0

    big_authors = {
        f"PMC{i}": [f"Given{j} Family{j}" for j in range(300)]
        for i in range(10)
    }
    t1 = time.perf_counter()
    shared = compute_shared_authors([f"PMC{i}" for i in range(10)], big_authors)
    assert len(shared) == 300
    assert time.perf_counter() - t1 < 1.0

    # F6: free-text sentence / URL / invalid ORCID in paper.yaml `authors` fails validate_entry.
    bad_papers = tmp_path / "bad_authors"
    p_bad = _write_two_paper_entry(
        bad_papers,
        "PMC0000651",
        dataset_ids=["GSE_BAD_AUTH"],
        authors=["This is a long sentence that should never be accepted as an author name in paper yaml."],
    )
    errs = validate_entry(p_bad, repo_root=REPO_ROOT, reg=reg)
    assert any("does not look like an author name" in err for err in errs)

    # F7: group_claim_links node labels are deterministic regardless of row input order.
    sig = json.dumps({"anatomy": [], "cell_line": None, "cell_type": [], "delivery": [None, [], None, []],
                      "disease": [], "host_taxon": None, "model": None, "taxon": "NCBITaxon:9606"}, sort_keys=True)
    end_g = json.dumps({"id": SYNTH_GENE_B, "kind": "gene"}, sort_keys=True)
    end_o = json.dumps({"id": "GO:0006119", "kind": "pathway_or_process"}, sort_keys=True)
    key = json.dumps(["associated_with", sorted([end_g, end_o]), sig, {"type": "continuous"}, []])
    row_upper = {
        "claim_id": "PMC1.c01", "paper_id": "PMC1", "claim_key": key,
        "subject_json": json.dumps({"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"}),
        "predicate": "associated_with",
        "object_json": json.dumps({"kind": "pathway_or_process", "label": "Oxidative Phosphorylation"}),
        "direction": "not_stated", "significance": "significant", "claim_type": "quantitative_result",
        "normalised": "association", "dataset_ids": None, "named_dataset_ids": "[]", "entry_dataset_ids": "[]",
    }
    row_lower = {
        **row_upper,
        "claim_id": "PMC2.c01", "paper_id": "PMC2",
        "object_json": json.dumps({"kind": "pathway_or_process", "label": "oxidative phosphorylation"}),
    }
    nodes_a, _, _ = group_claim_links([row_upper, row_lower], reg, repo_root=REPO_ROOT)
    nodes_b, _, _ = group_claim_links([row_lower, row_upper], reg, repo_root=REPO_ROOT)
    assert nodes_a == nodes_b

    # F8: /map/ two-paper edges table caps at MAP_PREVIEW_LINK_CAP.
    many_edges = [
        {
            "key": f"k{i:03d}",
            "edge_kind": "two_paper_claim",
            "source": "s",
            "target": "t",
            "source_label": f"Gene{i}",
            "target_label": "Disease",
            "directed": True,
            "predicate_family": "differs_between",
            "predicate_family_label": "differs between groups",
            "context": {},
            "n_claims": 2,
            "n_papers": 2,
            "n_independent_papers": 2,
            "paper_ids": ["PMC1", "PMC2"],
            "papers": [],
            "directions": ["increase"],
            "directions_agree": True,
            "direction_status": "agree",
            "direction_counts": {"increase": 2},
            "independence_rule": "different_datasets",
            "shared_authors": [],
            "authors_recorded": False,
            "recomputed_support": {"status": "none", "n_records": 0},
        }
        for i in range(web_build.MAP_PREVIEW_LINK_CAP + 15)
    ]
    capped_html = web_build._render_two_paper_edges_section(many_edges)
    assert 'data-two-paper-preview-capped="1"' in capped_html
    assert capped_html.count("<tr>") == web_build.MAP_PREVIEW_LINK_CAP + 1  # 1 header + 200 rows


def test_f9_kill_surviving_mutants_across_producers_and_validators(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F9: Kill surviving mutants from round-1 mutation audit."""
    # 1. ci_retracted_promotes, ci_open_question_promotes, comp_retracted_not_marked, dv_retracted_not_marked
    sig = json.dumps({"anatomy": [], "cell_line": None, "cell_type": [], "delivery": [None, [], None, []],
                      "disease": [], "host_taxon": None, "model": None, "taxon": "NCBITaxon:9606"}, sort_keys=True)
    ends = [
        json.dumps({"id": SYNTH_GENE_B, "kind": "gene"}, sort_keys=True),
        json.dumps({"id": SYNTH_DISEASE, "kind": "disease"}, sort_keys=True),
    ]
    ckey = json.dumps(["differs_between", ends, sig, {"type": "two_group", "comparator": {"label": "controls"}}, []])
    base_row = {
        "claim_key": ckey,
        "subject_json": json.dumps({"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"}),
        "predicate": "differs_between",
        "object_json": json.dumps({"kind": "disease", "id": SYNTH_DISEASE, "label": SYNTH_DISEASE_NAME}),
        "direction": "increase", "significance": "significant", "normalised": "difference_or_association",
        "dataset_ids": json.dumps(["GSE1"]), "named_dataset_ids": json.dumps(["GSE1"]),
        "entry_dataset_ids": json.dumps(["GSE1"]), "verification_status": "unverified",
    }
    r_ok = {**base_row, "claim_id": "PMC1.c01", "paper_id": "PMC1", "claim_type": "quantitative_result", "paper_retracted": False}
    r_ret = {
        **base_row, "claim_id": "PMC2.c01", "paper_id": "PMC2", "claim_type": "quantitative_result",
        "paper_retracted": True, "dataset_ids": json.dumps(["GSE2"]),
        "named_dataset_ids": json.dumps(["GSE2"]), "entry_dataset_ids": json.dumps(["GSE2"]),
    }
    r_oq = {
        **base_row, "claim_id": "PMC3.c01", "paper_id": "PMC3", "claim_type": "open_question",
        "paper_retracted": False, "dataset_ids": json.dumps(["GSE3"]),
        "named_dataset_ids": json.dumps(["GSE3"]), "entry_dataset_ids": json.dumps(["GSE3"]),
    }
    assert build_two_paper_edges([r_ok, r_ret], {"PMC1": 2020, "PMC2": 2021}, reg) == []
    assert build_two_paper_edges([r_ok, r_oq], {"PMC1": 2020, "PMC3": 2021}, reg) == []

    # ci_group_links_retracted_counted: retracted papers must not enter edge_finding_papers or later_papers_with_claims.
    _, _, edge_fp = group_claim_links([r_ok, r_ret], reg, repo_root=REPO_ROOT)
    assert edge_fp == {(f"gene:{SYNTH_GENE_B}", "differs_between", f"disease:{SYNTH_DISEASE}"): {"PMC1"}}
    cm_oq_ret = claims_map(
        [{**r_oq, "paper_id": "PMC3", "claim_id": "PMC3.c01"}, {**r_ret, "paper_id": "PMC2", "claim_id": "PMC2.c01"}],
        {"PMC3": 2020, "PMC2": 2024},
        [],
        reg,
    )
    assert cm_oq_ret["links"][0]["later_papers_with_claims"] == 0

    # Retracted paper in compiler + disease_view paths (including comp_retracted_vector_kept):
    papers_ret = tmp_path / "papers_ret_paths"
    _write_two_paper_entry(papers_ret, "PMC0000661", dataset_ids=["GSE_RET_1"])
    p_ret = _write_two_paper_entry(papers_ret, "PMC0000662", dataset_ids=["GSE_RET_2"], retracted=True)
    (p_ret / "links.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.3",
                "paper_id": "PMC0000662",
                "links": [
                    {
                        "claim_id": "PMC0000662.c01",
                        "contrast_id": "c_ret",
                        "link_status": "rubric_confirmed",
                        "link_type": "same_experiment",
                        "variable_match": "exact",
                        "context_match": "exact",
                        "modality_match": "same",
                        "feature_id": SYNTH_MOUSE_OBJ,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    dv_ret = disease_view(SYNTH_DISEASE, papers_ret, views, reg=reg)
    assert dv_ret["n_two_paper_edges"] == 0
    root_ret = _setup_repo_root(tmp_path, papers_ret)
    vdir_ret = tmp_path / "v_ret"
    vdir_ret.mkdir()
    import a4b.compiler as compiler_mod
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    ds_dir = root_ret / "datasets" / "GSE_RET_2"
    (ds_dir / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds_dir / "manifest.yaml").write_text(
        yaml.safe_dump({"dataset_id": "GSE_RET_2", "taxon": MOUSE, "modality": "EFO:0008896"}, sort_keys=False),
        encoding="utf-8",
    )
    (ds_dir / "contrasts" / "c_ret.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "contrast_id": "c_ret",
                "dataset_id": "GSE_RET_2",
                "question_title": "Synthetic retracted contrast",
                "variable": {"kind": "perturbation", "target": SYNTH_MOUSE_OBJ},
                "variable_type": "two_group",
                "group_column": "group",
                "case_value": "case",
                "reference_value": "control",
                "unit_of_replication": "donor",
                "context": {"taxon": MOUSE},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    obs_tbl = pa.Table.from_pandas(
        pd.DataFrame([
            {
                "contrast_id": "c_ret",
                "feature_id": SYNTH_MOUSE_OBJ,
                "feature_type": "molecular_or_trait",
                "model_id": "m0_author",
                "model_status": "estimable",
                "measured": True,
                "effect": 1.5,
                "std_error": 0.2,
                "p_value": 1e-4,
                "q_value": 1e-3,
                "z_stat": 7.5,
                "n_units_case": 3,
                "n_units_ref": 3,
                "n_eff": 3.0,
                "mean_abundance": 5.0,
                "fraction_detected_case": 1.0,
                "fraction_detected_ref": 1.0,
                "hurdle_p_value": 1.0,
                "effect_metric": "log2FC",
                "normalization_method": "log2p1_declared_normalized_counts",
                "normalization_flag": "totals_differ_between_arms",
                "normalization_detail": "synthetic test",
            }
        ])
    )
    pq.write_table(obs_tbl, vdir_ret / "c_ret.parquet")
    captured_recomp: list[dict[Any, Any]] = []
    real_build_tp = compiler_mod.build_two_paper_edges

    def _capture_build_tp(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        captured_recomp.append(dict(kwargs.get("recomputed_by_claim") or {}))
        return real_build_tp(*args, **kwargs)

    monkeypatch.setattr(compiler_mod, "build_two_paper_edges", _capture_build_tp)
    assert compile_map(vdir_ret, tmp_path / "ret.sqlite", repo_root=root_ret)["n_two_paper_edges"] == 0
    assert captured_recomp and not any(pid == "PMC0000662" for pid, _ in captured_recomp[0])

    # ci_claim_dispute_not_propagated & dt_claim_dispute_ignored directly:
    prop_recs = recomputed_records_for_claims(
        [{"paper_id": "P1", "claim_id": "P1.c01", "verification_status": "disputed"}],
        {("P1", "P1.c01"): [{"source": "stage1_data_table", "paper_id": "P1", "claim_id": "P1.c01", "verification_status": "reproduced", "direction_agreement": "agrees"}]},
    )
    assert prop_recs[0]["verification_status"] == "disputed"

    papers_dt_disp = tmp_path / "papers_dt_disp"
    tsv_disp = tmp_path / "disp.tsv"
    tsv_disp.write_text("gene\tlog2FoldChange\tpvalue\tpadj\nSynth_obj\t1.50\t1e-6\t1e-4\n", encoding="utf-8")
    p_disp = _write_two_paper_entry(
        papers_dt_disp,
        "PMC0000668",
        dataset_ids=["GSE_DT_DISP"],
        data_availability={"kind": "supplementary_table", "accession_or_file": "disp.tsv"},
    )
    _attach_stage1_data(
        p_disp,
        "PMC0000668",
        tsv_disp,
        contributor="fakealice",
        contributor_id=6001,
        feature_label="Synth_obj",
        feature_id=SYNTH_MOUSE_OBJ,
        effect_value=1.50,
        direction_agreement="agrees",
        reproduce_by=("fakebob", 6002),
    )
    dt_recs = stage1_claim_evidence_for_dirs(
        [p_disp], repo_root=REPO_ROOT, claim_statuses={"PMC0000668.c01": "disputed"}
    )
    assert dt_recs[("PMC0000668", "PMC0000668.c01")][0]["verification_status"] == "disputed"

    # Bare/underscore/lowercase, descendant, unknown, and UNRESOLVED disease endpoints in disease_view:
    papers_bare = tmp_path / "papers_bare_curie"
    _write_two_paper_entry(papers_bare, "PMC0000669", dataset_ids=["GSE_BARE_1"], disease_in_context=None)
    _write_two_paper_entry(papers_bare, "PMC0000670", dataset_ids=["GSE_BARE_2"], disease_in_context=None)
    bare_edge_template = {
        "key": "k_bare",
        "edge_kind": "two_paper_claim",
        "source": f"gene:{SYNTH_GENE_B}",
        "target": "disease:mondo_9999001",
        "source_label": "SYNTH_GENE_B",
        "target_label": SYNTH_DISEASE_NAME,
        "directed": False,
        "predicate_family": "associated_with",
        "predicate_family_label": "is associated with",
        "context": {},
        "n_claims": 2,
        "n_papers": 2,
        "n_independent_papers": 2,
        "paper_ids": ["PMC0000669", "PMC0000670"],
        "papers": [],
        "directions": ["not_stated"],
        "directions_agree": True,
        "direction_status": "agree",
        "direction_counts": {"not_stated": 2},
        "independence_rule": "different_datasets",
        "shared_authors": [],
        "recomputed_support": {"status": "none", "n_records": 0},
    }
    pnodes = {f"gene:{SYNTH_GENE_B}": {"id": f"gene:{SYNTH_GENE_B}", "key": SYNTH_GENE_B, "kind": "gene", "has_registry_id": True}}

    def _check_endpoint(target_id: str, expected_n: int, view_disease: str = SYNTH_DISEASE) -> None:
        edge = {**bare_edge_template, "target": target_id}
        dv_res = disease_view(
            view_disease,
            papers_bare,
            views,
            reg=reg,
            precomputed_two_paper=[edge],
            precomputed_nodes=pnodes,
        )
        assert dv_res["n_two_paper_edges"] == expected_n, f"target={target_id!r} on {view_disease}"

    # Exact, prefix-free bare, unknown, UNRESOLVED, and non-matching sibling without is_a:
    _check_endpoint("disease:mondo_9999001", 1)
    _check_endpoint("mondo_9999001", 1)
    _check_endpoint(SYNTH_DISEASE, 1)
    _check_endpoint("disease:MONDO:9999999", 0)
    _check_endpoint("disease:UNRESOLVED:mystery_condition", 0)
    _check_endpoint(f"disease:{SYNTH_DISEASE_ALT}", 0)
    _check_endpoint(SYNTH_DISEASE_ALT, 0)

    # With SYNTH_DISEASE_ALT (MONDO:9999002) is_a SYNTH_DISEASE (MONDO:9999001):
    monkeypatch.setattr(
        reg,
        "relations",
        [
            *reg.relations,
            {
                "subject": SYNTH_DISEASE_ALT,
                "predicate": "is_a",
                "object": SYNTH_DISEASE,
                "source": "Synthetic Test",
                "release": "test",
            },
        ],
    )
    _check_endpoint("disease:mondo_9999002", 1)
    _check_endpoint(SYNTH_DISEASE_ALT, 1)
    _check_endpoint(f"disease:{SYNTH_DISEASE}", 0, view_disease=SYNTH_DISEASE_ALT)

    # 2. dv_all_edges_on_every_page: edge for SYNTH_DISEASE must not appear on SYNTH_DISEASE_ALT
    papers_dis = tmp_path / "papers_dis_iso"
    _write_two_paper_entry(papers_dis, "PMC0000663", dataset_ids=["GSE_ISO_1"], disease_in_context=SYNTH_DISEASE)
    _write_two_paper_entry(papers_dis, "PMC0000664", dataset_ids=["GSE_ISO_2"], disease_in_context=SYNTH_DISEASE)
    dv_other = disease_view(SYNTH_DISEASE_ALT, papers_dis, views, reg=reg)
    assert dv_other["n_two_paper_edges"] == 0

    # 3. ci_supported_despite_disagree, ci_supported_despite_disputed, ci_null_not_opposition
    s_mix_disagree = summarize_recomputed_support([
        {"source": "stage1_data_table", "paper_id": "P1", "claim_id": "P1.c1", "verification_status": "reproduced", "direction_agreement": "agrees"},
        {"source": "stage1_data_table", "paper_id": "P2", "claim_id": "P2.c1", "verification_status": "reproduced", "direction_agreement": "disagrees"},
    ])
    assert s_mix_disagree["supported"] is False and s_mix_disagree["status"] == "mixed"

    s_mix_disputed = summarize_recomputed_support([
        {"source": "stage1_data_table", "paper_id": "P1", "claim_id": "P1.c1", "verification_status": "reproduced", "direction_agreement": "agrees"},
        {"source": "stage1_data_table", "paper_id": "P2", "claim_id": "P2.c1", "verification_status": "disputed", "direction_agreement": "agrees"},
    ])
    assert s_mix_disputed["supported"] is False and s_mix_disputed["status"] == "mixed"

    _, _, dir_status, _ = compute_direction_summary(["increase", "null"])
    assert dir_status == "disagree"

    # 4. dt_invalid_data_yaml_read: invalid data.yaml must be excluded, never read.
    bad_data_dir = tmp_path / "papers_bad_data" / "PMC0000" / "PMC0000665"
    bad_data_dir.mkdir(parents=True)
    (bad_data_dir / "data.yaml").write_text("schema_version: 'data-0.1'\npaper_id: 'PMC0000665'\ntables: 'not-a-list'\n", encoding="utf-8")
    excl_dt: list[dict[str, str]] = []
    ev_bad = stage1_claim_evidence_for_dirs([bad_data_dir], repo_root=REPO_ROOT, excluded_out=excl_dt)
    assert ev_bad == {}
    assert len(excl_dt) == 1

    # 5. wb_demo_paper_allowed, wb_unknown_endpoint_allowed, ms_count_check_dropped
    base_cm = {
        "schema_version": "0.1",
        "independence_rules": {
            "different_datasets": "different datasets",
            "different_paper_ids": "different paper IDs",
        },
        "authors": "none",
        "counts": {
            "claims": 0, "nodes": 1, "links": 0, "edge": 0, "claim": 0,
            "two_paper_edges": 1,
            "links_by_independence_rule": {"different_datasets": 0, "different_paper_ids": 0},
            "left_out": 0,
        },
        "nodes": [{"id": "gene:G1", "kind": "gene", "kind_label": "gene", "key": "G1", "label": "G1", "has_registry_id": True, "n_claims": 0, "n_papers": 0}],
        "links": [],
        "two_paper_edges": [{
            "key": "k", "edge_kind": "two_paper_claim", "source": "gene:G1", "target": "gene:G1",
            "source_label": "G1", "target_label": "G1", "directed": True, "predicate_family": "differs_between",
            "predicate_family_label": "differs between groups", "context": {}, "n_claims": 2, "n_papers": 2,
            "n_independent_papers": 2, "paper_ids": ["PMC_DEMO_001", "PMC2"],
            "papers": [
                {"paper_id": "PMC_DEMO_001", "year": 2020, "dataset_ids": ["GSE1"], "claim_ids": ["PMC_DEMO_001.c1"], "directions": ["increase"]},
                {"paper_id": "PMC2", "year": 2021, "dataset_ids": ["GSE2"], "claim_ids": ["PMC2.c1"], "directions": ["increase"]},
            ],
            "directions": ["increase"], "directions_agree": True, "direction_status": "agree",
            "direction_counts": {"increase": 2}, "independence_rule": "different_datasets",
            "shared_authors": [], "recomputed_support": {
                "supported": False, "status": "none", "n_records": 0, "n_agrees": 0, "n_disagrees": 0,
                "n_not_comparable": 0, "n_papers_with_data": 0, "paper_ids": [], "stage1_verification_statuses": [],
            },
        }],
        "left_out": [],
    }
    with pytest.raises(ValueError, match="demo paper"):
        web_build._validate_claims_map_doc(base_cm, REPO_ROOT, "claims_map.json")

    bad_end_cm = json.loads(json.dumps(base_cm))
    bad_end_cm["two_paper_edges"][0]["paper_ids"] = ["PMC1", "PMC2"]
    bad_end_cm["two_paper_edges"][0]["papers"][0]["paper_id"] = "PMC1"
    bad_end_cm["two_paper_edges"][0]["target"] = "gene:UNKNOWN"
    with pytest.raises(ValueError, match="unknown node endpoint"):
        web_build._validate_claims_map_doc(bad_end_cm, REPO_ROOT, "claims_map.json")

    # ms_count_check_dropped: mismatched counts['two_paper_edges'] in map_sqlite
    exp_bad = tmp_path / "exp_ms_bad"
    papers_ms = tmp_path / "papers_ms"
    _write_two_paper_entry(papers_ms, "PMC0000666", dataset_ids=["GSE_MS_1"])
    _write_two_paper_entry(papers_ms, "PMC0000667", dataset_ids=["GSE_MS_2"])
    export_site_data([SYNTH_DISEASE], papers_ms, views, exp_bad, reg=reg, repo_root=REPO_ROOT)
    cm_ms = json.loads((exp_bad / "claims_map.json").read_text(encoding="utf-8"))
    cm_ms["counts"]["two_paper_edges"] = 999
    (exp_bad / "claims_map.json").write_text(json.dumps(cm_ms), encoding="utf-8")
    with pytest.raises(ValueError, match="two_paper_edges count mismatch"):
        build_map_sqlite_release(exp_bad, tmp_path / "rel_bad", papers_root=papers_ms, repo_root=REPO_ROOT, reg=reg)
