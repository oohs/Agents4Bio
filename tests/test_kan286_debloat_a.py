"""KAN-286 Cluster 1: shared formatting/URL helpers and git first-commit timestamp collector."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import _common, _formatting, feeds, map_sqlite  # noqa: E402
from a4b.server import fts  # noqa: E402
import web.build as web_build  # noqa: E402
import web.gamification as web_gami  # noqa: E402


def test_formatting_imports_and_web_build_work_without_fastapi() -> None:
    script = (
        "import sys; sys.modules['fastapi'] = None; sys.modules['uvicorn'] = None; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import web.build as wb; "
        "from a4b import _formatting, feeds; "
        "assert wb._safe_https_url('https://agents4bio.com/x') == 'https://agents4bio.com/x'; "
        "assert feeds._safe_https_url('https://agents4bio.com/x') == 'https://agents4bio.com/x'; "
        "assert _formatting.load_node_ids().is_valid_node_id('HGNC:12363')"
    )
    subprocess.run([sys.executable, "-I", "-c", script], check=True)


def test_safe_https_url_and_public_site_url_parity() -> None:
    cases = [
        (None, None),
        (123, None),
        ("", None),
        ("http://agents4bio.com", None),
        ("javascript:alert(1)", None),
        ("https://example.org/a b", None),
        ("https://example.org/a\nb", None),
        ("https://example.org/a\x7fb", None),
        ("  https://example.org/sub/  ", "https://example.org/sub/"),
    ]
    for raw, expected in cases:
        assert _formatting.safe_https_url(raw) == expected
        assert web_build._safe_https_url(raw) == expected
        assert feeds._safe_https_url(raw) == expected

    assert _formatting.public_site_url() == _formatting.PUBLIC_SITE_URL
    assert web_build._public_site_url() == _formatting.PUBLIC_SITE_URL
    assert feeds._public_site_url(None) == _formatting.PUBLIC_SITE_URL
    assert _formatting.public_site_url("https://mirror.example.org/") == "https://mirror.example.org"
    assert web_build._public_site_url("https://mirror.example.org/") == "https://mirror.example.org"
    assert feeds._public_site_url("https://mirror.example.org/") == "https://mirror.example.org"


def test_modality_and_direction_helpers_match_web_and_fts() -> None:
    assert _formatting.node_modality_raw("gene:HGNC:12363") == "gene"
    assert _formatting.node_modality_raw("rna:HGNC:12363") == "rna"
    assert _formatting.node_modality_raw("hgnc:protein:HGNC:12363") == "protein"
    assert _formatting.node_modality_raw("perturbation:knockdown rna:HGNC:12363") == "rna"
    assert _formatting.node_modality_raw("disease:MONDO:0001734") == ""
    assert _formatting.node_modality_raw("unprefixed") == ""

    for nid in ("gene:HGNC:1", "rna:HGNC:1", "protein:HGNC:1", "perturbation:inhibitor protein:HGNC:1"):
        assert _formatting.node_modality_suffix(nid) == web_build._node_modality_suffix(nid)
        assert _formatting.node_modality_suffix(nid) == fts._node_modality_suffix(nid)

    for direction, label in (
        ("increase", "an increase"),
        ("decrease", "a decrease"),
        ("null", "no change"),
        ("", "An Increase"),
        ("other", "custom"),
    ):
        for directed in (True, False):
            expected = _formatting.claim_direction_text(direction, label, directed=directed)
            assert fts._claim_direction_text(direction, label, directed=directed) == expected
            assert web_build._claim_direction_text(
                {"direction": direction, "direction_label": label},
                directed=directed,
            ) == expected


def test_context_and_variant_note_parity_and_edge_cases() -> None:
    labels = {
        "MONDO:0001734": "tuberous sclerosis",
        "UBERON:0002048": "lung",
        "CL:0000182": "hepatocyte",
        "CVCL_0030": "HeLa",
        "CHEBI:9168": "sirolimus",
        "HGNC:12363": "TSC2",
    }
    ctx = {
        "disease": ["MONDO:0001734", "UNRESOLVED:rare subtype"],
        "anatomy": "UBERON:0002048",
        "cell_type": ["CL:0000182"],
        "cell_line": "CVCL_0030",
        "model": [["knockdown", "HGNC:12363", "shRNA #2"], ["overexpression", "UNRESOLVED:", None]],
        "strain_or_population": ["  C57BL/6J   mice ", ""],
        "taxon": "NCBITaxon:9606",
        "host_taxon": "NCBITaxon:10090",
    }
    ctx_txt = _formatting.format_context_summary(ctx, labels)
    assert ctx_txt == web_build._format_context_summary(ctx, labels)
    assert ctx_txt == fts._format_context_summary(ctx, labels)
    assert "human" in ctx_txt
    assert "host: mouse" in ctx_txt
    assert "rare subtype (unresolved)" in ctx_txt
    assert "(unresolved)" in ctx_txt

    # Empty context summary stays distinct from feeds._format_context_summary
    assert _formatting.format_context_summary({}) == "context: general"
    assert feeds._format_context_summary({}) == ""
    assert feeds._format_context_summary({"taxon": "NCBITaxon:9606", "model_system": "mouse"}) == (
        "taxon: NCBITaxon:9606; model: mouse"
    )

    # Complex link variant note parity between web.build and a4b.server.fts
    end_src = {
        "action": "treatment",
        "entity": {
            "id": "CHEBI:9168",
            "label": "sirolimus",
            "form": {
                "modifications": [{"type": "phosphorylation", "residue": "S", "position": 240}],
                "isoform": "isoform 1",
                "relative_to_total": True,
            },
            "taxon": "NCBITaxon:9606",
            "unit": "nM",
            "description": "mTORC1 inhibitor",
        },
        "dose": {"value": 10, "unit": "nM"},
        "time": {"min": 24, "max": 48, "unit": "h"},
        "detail": 0,
        "extra_nested": {"sub": ["a", None, ""]},
    }
    end_tgt = {"label": "cell growth", "unit": "%"}
    comp = {
        "type": "dose_response",
        "dose": {"value": 10, "unit": "nM"},  # deduplicated against end_src dose
        "time": {"label": "overnight"},
        "comparator": {"action": "vehicle_treatment", "entity": {"label": "DMSO"}},
        "adjusted_for": [json.dumps({"action": "knockout", "entity": {"id": "HGNC:12363"}})],
    }
    conds = [
        json.dumps({"role": "in_presence_of", "entity": {"action": "treatment", "entity": {"label": "serum"}}}),
        "UNRESOLVED:hypoxia",
    ]
    key_str = json.dumps(["effect_on", [json.dumps(end_src), json.dumps(end_tgt)], "{}", comp, conds])

    web_note = web_build._link_variant_note({"context": ctx, "key": key_str}, labels)
    fts_note = fts._link_variant_note(key_str, ctx_txt, labels)
    assert web_note == fts_note
    assert "phosphorylation S240" in web_note
    assert "isoform 1" in web_note
    assert "relative to total" in web_note
    assert "detail: 0" in web_note
    assert "dose response" in web_note
    assert "adjusted for knockout of TSC2" in web_note
    assert "in presence of serum" in web_note
    assert "hypoxia (unresolved)" in web_note
    # Comp dose matching end_src dose is omitted, not repeated
    assert web_note.count("10 nM") == 1

    # Strict key mode in web_build raises on malformed JSON, while fts mode degrades to context only
    with pytest.raises(ValueError):
        web_build._link_variant_note({"context": {}, "key": "{not json"})
    assert fts._link_variant_note("{not json", "context: general", labels) == "no cell line, anatomy or model recorded"

    # Long variant notes are shortened identically to <= 600 chars with '...'
    long_cond = json.dumps({"role": "condition", "entity": {"label": "X" * 700}})
    long_key = json.dumps(["effect_on", [], "{}", None, [long_cond]])
    long_web = web_build._link_variant_note({"context": {}, "key": long_key}, labels)
    long_fts = fts._link_variant_note(long_key, "context: general", labels)
    assert long_web == long_fts
    assert len(long_web) <= 600
    assert long_web.endswith("...")

    # parse_pipeline_json passes plain text and malformed JSON through literally
    assert _formatting.parse_pipeline_json("plain text") == "plain text"
    assert _formatting.parse_pipeline_json("{bad json") == "{bad json"
    assert _formatting.parse_pipeline_json('{"a": 1}') == {"a": 1}


def test_collect_paper_first_commit_timestamps_shared_behavior(tmp_path: Path) -> None:
    assert _common.collect_paper_first_commit_timestamps(None) == ({}, False)
    assert _common.collect_paper_first_commit_timestamps(tmp_path / "missing") == ({}, False)

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    assert _common.collect_paper_first_commit_timestamps(non_git) == ({}, False)

    sym_dir = tmp_path / "sym_papers"
    sym_dir.symlink_to(non_git)
    assert _common.collect_paper_first_commit_timestamps(sym_dir) == ({}, False)

    assert _common.safe_entry_rel("papers/PMC10/../evil") is None
    assert _common.safe_entry_rel("./papers/PMC10/PMC1000010") == "papers/PMC10/PMC1000010"

    repo = tmp_path / "repo"
    papers = repo / "papers"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)

    t_first = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    t_second = t_first + timedelta(days=5)
    pdir = papers / "PMC10" / "PMC1000010"
    pdir.mkdir(parents=True)
    (pdir / "paper.yaml").write_text("paper_id: PMC1000010\n", encoding="utf-8")
    env1 = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test-runner",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test-runner",
        "GIT_AUTHOR_DATE": t_first.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "GIT_COMMITTER_DATE": t_first.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env1)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "Add paper"], check=True, env=env1, capture_output=True)

    (pdir / "paper.yaml").write_text("paper_id: PMC1000010\n# updated\n", encoding="utf-8")
    env2 = {
        **env1,
        "GIT_AUTHOR_DATE": t_second.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "GIT_COMMITTER_DATE": t_second.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env2)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "Edit paper"], check=True, env=env2, capture_output=True)

    gami_ts, gami_ok = web_gami.collect_paper_first_commit_timestamps(papers)
    assert gami_ok is True
    assert gami_ts == {"papers/PMC10/PMC1000010": int(t_first.timestamp())}

    sqlite_ts, sqlite_ok = _common.collect_paper_first_commit_timestamps(papers, include_bare_rel=True)
    assert sqlite_ok is True
    assert sqlite_ts == {
        "PMC10/PMC1000010": int(t_first.timestamp()),
        "papers/PMC10/PMC1000010": int(t_first.timestamp()),
    }

    resolved_iso = map_sqlite._resolve_paper_added_at(
        paper_id="PMC1000010",
        year=2020,
        entry_rel=None,
        paper_dir_rel="PMC10/PMC1000010",
        git_timestamps=sqlite_ts,
        built_at_iso="2026-12-12T00:00:00Z",
    )
    assert resolved_iso == "2026-11-01T12:00:00Z"
