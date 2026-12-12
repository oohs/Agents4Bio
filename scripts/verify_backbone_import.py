#!/usr/bin/env python3
"""Verify an a4b_backbone_v1 release directory against SHA-256s, licence gates, and channel gates.

Stdlib-only at import time (plus runtime `pyarrow` for Parquet payload verification) so it can run under
`python -I` in CI. Refuses symlinks, hard links, FIFOs/devices, extra SQLite tables/views/triggers,
non-open_core rows, mismatched licences/attributions, forbidden channels (`text_mining`, `electronic_iea`,
`sequence_prediction`), forbidden filenames (`*_textmining_*`, `*_integrated_*`, `*_predictions_*`),
SHA-256 mismatches, and Parquet/SQLite desynchronization.
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from typing import Any

BACKBONE_FORMAT = "a4b_backbone_v1"
EXPECTED_FILES = (
    "a4b_backbone.sqlite",
    "assertions.parquet",
    "levels.parquet",
    "variant_assertions.parquet",
    "phylogenetic_iba.parquet",
    "exclusions.csv",
    "build_summary.json",
    "LICENSE-DATA.md",
)
DATA_TABLE_PAIRS = (
    ("assertions.parquet", "assertions"),
    ("levels.parquet", "levels"),
    ("variant_assertions.parquet", "variant_assertions"),
    ("phylogenetic_iba.parquet", "phylogenetic_iba"),
)
MANIFEST_REQUIRED_KEYS = frozenset({
    "format",
    "layer",
    "release",
    "sources",
    "channels",
    "counts",
    "files",
    "sha256",
})
EVIDENCE_CHANNELS = frozenset({
    "curated_experimental",
    "curated_knowledge",
    "high_throughput_experimental",
    "fine_mapped_qtl",
    "cis_eqtl_summary",
    "gwas_curated_top_hit",
    "baseline_expression",
    "phylogenetic_iba",
    "electronic_iea",
    "text_mining",
    "sequence_prediction",
})
FORBIDDEN_OPEN_CORE_CHANNELS = frozenset({
    "electronic_iea",
    "text_mining",
    "sequence_prediction",
})
FORBIDDEN_FILENAME_RE = re.compile(
    r"(?:^|[_.-])(textmining|integrated|predictions)(?:[_.-]|$)",
    re.IGNORECASE,
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DIGITS_RE = re.compile(r"^[0-9]+$")
MAX_METADATA_BYTES = 20 * 1024 * 1024

BACKBONE_SOURCES_TABLE = Path(__file__).resolve().parents[1] / "src" / "a4b" / "backbone_sources.tsv"
OT_SOURCES_TABLE = Path(__file__).resolve().parents[1] / "src" / "a4b" / "open_targets_sources.tsv"

FORBIDDEN_KNOWN_SOURCES = frozenset({
    "harmonizome",
    "kegg",
    "rummagene",
    "dgidb",
    "jaspar",
    "finngen",
    "genomics_england",
    "cancer_gene_census",
    "gene2phenotype",
    "europepmc",
    "clinical_precedence",
    "tabula_sapiens",
    "pride",
    "ttd",
    "chembl",
})
VARIANT_ONLY_SOURCES = frozenset({"ot_credible_sets_gwas", "ot_credible_sets_eqtl"})
JENSEN_ROOT_TERMS = frozenset({"GO:0005575", "GO:0003674", "GO:0008150", "BTO:0000000"})
JENSEN_CHANNEL_FILES = frozenset({"knowledge", "experiments"})
JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST = frozenset({"HPA", "HPA-RNA", "Human Protein Atlas"})
JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST = frozenset({
    "UniProtKB",
    "UniProtKB-KW",
    "UniProtKB-SubCell",
    "UniProt",
    "GO_Central",
    "Reactome",
    "ComplexPortal",
    "HPA",
    "BHF-UCL",
    "ParkinsonsUK-UCL",
    "ARUK-UCL",
    "SynGO",
    "MGI",
    "RGD",
    "FlyBase",
    "WormBase",
    "ZFIN",
    "SGD",
    "PomBase",
    "Xenbase",
    "dictyBase",
    "HGNC",
    "LIFEdb",
    "NTNU_SB",
    "ProtInc",
    "IntAct",
    "GOC",
})
JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST = frozenset({"HPA", "HPA-RNA", "RNA-seq"})
JENSEN_TISSUE_EXPERIMENTS_EXCLUDED = frozenset({
    "GNF",
    "HPM",
    "Exon array",
    "Cardiac proteome",
    "UniGene",
})
JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST = frozenset({
    "UniProtKB",
    "UniProtKB-RC",
    "UniProt",
    "HPA",
})
MANDATORY_PROVENANCE_SOURCES = frozenset({
    "goa_human",
    "jensen_compartments",
    "jensen_tissues",
    "gwas_catalog",
    "gtex_v10_eqtl",
})
ID_COLUMN_BY_TABLE = {
    "assertions": "assertion_id",
    "levels": "level_id",
    "variant_assertions": "assertion_id",
    "phylogenetic_iba": "assertion_id",
}
_DBGAP_INDIVIDUAL_RE = re.compile(
    r"(?:dbgap|phs000424|(?<![A-Za-z0-9])GTEX-[A-Z0-9]{4,}(?:-[0-9]{4}-SM-[A-Z0-9]+)?(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_GCST_RE = re.compile(r"^GCST[0-9]+$", re.IGNORECASE)
GO_CLASSICAL_EXPERIMENTAL = frozenset({"EXP", "IDA", "IPI", "IMP", "IGI", "IEP"})
GO_HTP_EXPERIMENTAL = frozenset({"HTP", "HDA", "HMP", "HGI", "HEP"})
GO_CURATED_KNOWLEDGE_CODES = frozenset({"TAS", "IC"})
GO_OPEN_CORE_CODES = GO_CLASSICAL_EXPERIMENTAL | GO_HTP_EXPERIMENTAL | GO_CURATED_KNOWLEDGE_CODES
JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST = GO_OPEN_CORE_CODES | frozenset({"CURATED"})
JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST = GO_OPEN_CORE_CODES | frozenset({"CURATED"})
GO_PHYLOGENETIC_CODES = frozenset({"IBA"})
GO_CHANNEL_BY_CODE = {
    **{c: "curated_experimental" for c in GO_CLASSICAL_EXPERIMENTAL},
    **{c: "high_throughput_experimental" for c in GO_HTP_EXPERIMENTAL},
    **{c: "curated_knowledge" for c in GO_CURATED_KNOWLEDGE_CODES},
    **{c: "phylogenetic_iba" for c in GO_PHYLOGENETIC_CODES},
}
REQUIRED_SQLITE_TABLES = frozenset({
    "assertions",
    "levels",
    "variant_assertions",
    "phylogenetic_iba",
    "backbone_meta",
    "source_attributions",
    "exclusions",
})
EXPECTED_SQLITE_MASTER = frozenset({
    ("table", "assertions"),
    ("table", "levels"),
    ("table", "variant_assertions"),
    ("table", "phylogenetic_iba"),
    ("table", "backbone_meta"),
    ("table", "source_attributions"),
    ("table", "exclusions"),
    ("index", "idx_assertions_subj"),
    ("index", "idx_assertions_obj"),
    ("index", "idx_assertions_src"),
    ("index", "idx_assertions_chan"),
    ("index", "idx_levels_feat"),
    ("index", "idx_var_subj"),
    ("index", "idx_var_vid"),
    ("index", "idx_iba_subj"),
    ("index", "sqlite_autoindex_backbone_meta_1"),
    ("index", "sqlite_autoindex_source_attributions_1"),
})
EXPECTED_META_KEYS = frozenset({
    "channels",
    "format",
    "layer",
    "n_assertions",
    "n_levels",
    "n_phylogenetic_iba",
    "n_variant_assertions",
    "release",
    "sources",
})
EXPECTED_PARQUET_FIELDS: dict[str, list[tuple[str, str]]] = {
    "assertions": [
        ("assertion_id", "string"), ("subject_id", "string"), ("subject_type", "string"),
        ("subject_name", "string"), ("object_id", "string"), ("object_type", "string"),
        ("object_name", "string"), ("relationship_type", "string"), ("relationship_source", "string"),
        ("tissue_id", "string"), ("cell_type_id", "string"), ("original_source", "string"),
        ("aggregator", "string"), ("release", "string"), ("score", "double"),
        ("evidence_type", "string"), ("publication_ids", "list<string>"),
        ("source_detail", "string"), ("source_tier", "string"), ("licence", "string"),
        ("licence_layer", "string"), ("evidence_channel", "string"), ("negated", "bool"),
        ("upstream_release", "string"),
    ],
    "levels": [
        ("level_id", "string"), ("feature_id", "string"), ("feature_name", "string"),
        ("tissue_id", "string"), ("tissue_name", "string"), ("tissue_from_source", "string"),
        ("cell_type_id", "string"), ("cell_type_name", "string"), ("cell_type_from_source", "string"),
        ("value", "double"), ("statistic", "string"), ("unit", "string"), ("datatype_id", "string"),
        ("original_source", "string"), ("aggregator", "string"), ("release", "string"),
        ("source_tier", "string"), ("licence", "string"), ("licence_layer", "string"),
        ("evidence_channel", "string"), ("upstream_release", "string"),
    ],
    "variant_assertions": [
        ("assertion_id", "string"), ("variant_id", "string"), ("rsid", "string"),
        ("subject_id", "string"), ("subject_type", "string"), ("subject_name", "string"),
        ("object_id", "string"), ("object_type", "string"), ("object_name", "string"),
        ("relationship_source", "string"), ("study_id", "string"), ("project_id", "string"),
        ("beta", "double"), ("p_value", "double"), ("finemapping_method", "string"),
        ("confidence", "string"), ("biosample_id", "string"), ("biosample_name", "string"),
        ("publication_ids", "list<string>"), ("original_source", "string"),
        ("aggregator", "string"), ("release", "string"), ("upstream_release", "string"),
        ("evidence_channel", "string"), ("source_detail", "string"), ("source_tier", "string"),
        ("licence", "string"), ("licence_layer", "string"),
    ],
}
EXPECTED_PARQUET_FIELDS["phylogenetic_iba"] = EXPECTED_PARQUET_FIELDS["assertions"]
EXPECTED_SQLITE_COLUMNS: dict[str, list[tuple[str, str]]] = {
    tbl: [
        (
            col,
            "REAL" if atype == "double" else "INTEGER" if atype == "bool" else "TEXT",
        )
        for col, atype in fields
    ]
    for tbl, fields in EXPECTED_PARQUET_FIELDS.items()
}
EXPECTED_SQLITE_COLUMNS.update({
    "backbone_meta": [("key", "TEXT"), ("value", "TEXT")],
    "source_attributions": [
        ("source_id", "TEXT"), ("name_on_licence_page", "TEXT"), ("licence_as_read", "TEXT"),
        ("licence_layer", "TEXT"), ("evidence_channel", "TEXT"), ("upstream_url", "TEXT"),
        ("upstream_release", "TEXT"), ("attribution_text", "TEXT"), ("input_sha256", "TEXT"),
        ("input_bytes", "INTEGER"),
    ],
    "exclusions": [
        ("table_name", "TEXT"), ("source", "TEXT"), ("reason", "TEXT"),
        ("count", "INTEGER"), ("examples", "TEXT"),
    ],
})


def _reject_nonfinite(const: str) -> Any:
    raise ValueError(f"non-finite JSON constant {const!r} is not allowed")


def _parse_strict_nonneg_int(val: Any, label: str) -> int:
    if type(val) is int:
        if val < 0:
            raise ValueError(f"{label} must be >= 0, got {val!r}")
        return val
    if isinstance(val, str) and DIGITS_RE.fullmatch(val):
        return int(val)
    raise ValueError(f"{label} must be a non-negative integer, got {val!r}")


def _assert_no_symlink_components(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    abs_p = Path(os.path.abspath(path))
    cur: Path | None = abs_p
    while cur is not None and cur != cur.parent:
        if cur.is_symlink():
            raise ValueError(f"{cur} (parent of {path}) is a symlink; refused")
        cur = cur.parent


def _read_regular_file(path: Path, *, max_bytes: int | None = None) -> bytes:
    _assert_no_symlink_components(path)
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"cannot open {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        if st.st_nlink != 1:
            raise ValueError(f"{path} has nlink={st.st_nlink} (hard links refused)")
        if max_bytes is not None and st.st_size > max_bytes:
            raise ValueError(f"{path} exceeds max_bytes={max_bytes}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read(max_bytes + 1) if max_bytes is not None else fh.read()
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError(f"{path} exceeds max_bytes={max_bytes}")
        return data
    finally:
        os.close(fd)


def _check_forbidden_filename(path_or_name: str | Path) -> None:
    p = Path(path_or_name)
    anchor = p.anchor
    for part in p.parts:
        if not part or part == anchor:
            continue
        if FORBIDDEN_FILENAME_RE.search(part):
            raise ValueError(f"forbidden backbone filename {part!r}; refused")


_OT_DEFAULT_CHANNELS = {
    "expression_atlas": "baseline_expression",
    "gtex": "baseline_expression",
    "DICE": "baseline_expression",
    "tabula_sapiens": "baseline_expression",
    "PRIDE": "baseline_expression",
    "europepmc": "text_mining",
}


def _load_source_sets(
    backbone_tsv: Path = BACKBONE_SOURCES_TABLE,
    ot_tsv: Path = OT_SOURCES_TABLE,
) -> tuple[dict[str, dict[str, str]], set[str]]:
    registry: dict[str, dict[str, str]] = {}
    forbidden: set[str] = set(FORBIDDEN_KNOWN_SOURCES)
    for is_ot, tsv in ((False, backbone_tsv), (True, ot_tsv)):
        if tsv.is_symlink():
            raise ValueError(f"source registry {tsv} is a symlink; refused")
        if not tsv.is_file():
            raise FileNotFoundError(f"required source registry is missing: {tsv}")
        reader = csv.DictReader(_read_regular_file(tsv).decode("utf-8").splitlines(), delimiter="\t")
        if not reader.fieldnames or "source_id" not in reader.fieldnames or "licence_layer" not in reader.fieldnames:
            raise ValueError(f"source registry {tsv} missing required columns")
        if "licence_as_read" not in reader.fieldnames:
            raise ValueError(f"source registry {tsv} missing licence_as_read column")
        for row in reader:
            sid = row["source_id"]
            if not sid:
                raise ValueError(f"source registry {tsv} has empty source_id")
            if not row["licence_as_read"].strip():
                raise ValueError(f"source registry {tsv}: {sid} has blank licence_as_read")
            layer = row["licence_layer"]
            ch = row.get("evidence_channel") or _OT_DEFAULT_CHANNELS.get(sid, "curated_knowledge")
            if not is_ot and layer == "open_core" and not (row.get("attribution_text") or "").strip():
                raise ValueError(f"source registry {tsv}: open_core source {sid} has blank attribution_text")
            if is_ot and sid in registry:
                if registry[sid]["licence_layer"] != layer:
                    raise ValueError(f"conflicting licence_layer for {sid!r}")
                continue
            upstream_url = row.get("upstream_url") or row.get("url") or ""
            attr = row.get("attribution_text") or f"{row['name_on_licence_page']} ({row['licence_as_read']}, {upstream_url})"
            registry[sid] = {
                "source_id": sid,
                "name_on_licence_page": row["name_on_licence_page"],
                "licence_as_read": row["licence_as_read"],
                "licence_layer": layer,
                "evidence_channel": ch,
                "upstream_url": upstream_url,
                "attribution_text": attr,
            }
            if layer != "open_core" or ch in FORBIDDEN_OPEN_CORE_CHANNELS:
                forbidden.add(sid.lower())
    open_core_ids = {s for s, meta in registry.items() if meta["licence_layer"] == "open_core"}
    if not open_core_ids:
        raise ValueError("source registry defines zero open_core sources")
    return registry, forbidden


def _validate_manifest(manifest: Any, release_dir: Path) -> dict[str, Any]:
    mpath = release_dir / "manifest.json"
    if not isinstance(manifest, dict):
        raise ValueError(f"{mpath} must contain a JSON object")
    missing = sorted(MANIFEST_REQUIRED_KEYS - set(manifest))
    extra = sorted(set(manifest) - MANIFEST_REQUIRED_KEYS)
    if missing:
        raise ValueError(f"{mpath} missing required keys: {missing}")
    if extra:
        raise ValueError(f"{mpath} contains unexpected keys: {extra}")
    if manifest["format"] != BACKBONE_FORMAT:
        raise ValueError(f"{mpath} format must be {BACKBONE_FORMAT!r}, got {manifest['format']!r}")
    if manifest["layer"] != "open_core":
        raise ValueError(f"{mpath} layer must be 'open_core', got {manifest['layer']!r}")
    if not isinstance(manifest["release"], str) or not manifest["release"]:
        raise ValueError(f"{mpath} release must be a non-empty string")
    for list_key in ("sources", "channels"):
        vals = manifest[list_key]
        if not isinstance(vals, list) or not all(isinstance(x, str) for x in vals) or vals != sorted(set(vals)):
            raise ValueError(f"{mpath} {list_key} must be a sorted list of unique strings")
    if manifest["files"] != list(EXPECTED_FILES):
        raise ValueError(f"{mpath} files must be {list(EXPECTED_FILES)!r}")
    sha_map = manifest["sha256"]
    if not isinstance(sha_map, dict) or set(sha_map) != set(EXPECTED_FILES):
        raise ValueError(f"{mpath} sha256 keys do not match {list(EXPECTED_FILES)!r}")
    for fname, digest in sha_map.items():
        _check_forbidden_filename(fname)
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise ValueError(f"{mpath} invalid sha256 digest for {fname!r}")
    counts = manifest["counts"]
    if not isinstance(counts, dict) or set(counts) != {"assertions", "levels", "variant_assertions", "phylogenetic_iba"}:
        raise ValueError(f"{mpath} counts keys mismatch")
    for k, v in counts.items():
        if type(v) is not int or v < 0:
            raise ValueError(f"{mpath} counts[{k!r}] must be a non-negative int, got {v!r}")
    return manifest


def _validate_jensen_tissues_knowledge(tbl_name: str, idx: int, det: Any, ev_type: Any) -> None:
    if det is None:
        raise ValueError(f"{tbl_name}[{idx}] jensen_tissues missing source_detail object")
    ch_file = det.get("channel_file")
    if ch_file not in JENSEN_CHANNEL_FILES:
        raise ValueError(
            f"{tbl_name}[{idx}] jensen_tissues channel_file must be in {sorted(JENSEN_CHANNEL_FILES)}, got {ch_file!r}"
        )
    sdb = det.get("source_db")
    if not isinstance(sdb, str) or sdb not in JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST:
        raise ValueError(f"{tbl_name}[{idx}] jensen_tissues knowledge source_db {sdb!r} is not allowlisted")
    if not isinstance(ev_type, str) or ev_type not in JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST:
        raise ValueError(f"{tbl_name}[{idx}] jensen_tissues knowledge evidence_type {ev_type!r} not allowlisted")
    det_ev = det.get("evidence_code")
    if det_ev != ev_type:
        raise ValueError(
            f"{tbl_name}[{idx}] jensen_tissues knowledge source_detail.evidence_code {det_ev!r} must match evidence_type {ev_type!r}"
        )
    det_codes = det.get("evidence_codes")
    if det_codes is not None and (
        not isinstance(det_codes, list)
        or any(not isinstance(c, str) or c not in JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST for c in det_codes)
    ):
        raise ValueError(f"{tbl_name}[{idx}] jensen_tissues knowledge evidence_codes holds disallowed code in {det_codes!r}")


def _validate_data_row(
    tbl_name: str,
    idx: int,
    r: dict[str, Any],
    registry: dict[str, dict[str, str]],
    forbidden_lower: set[str],
    direct_allowed: set[str],
) -> tuple[str, str]:
    if r.get("licence_layer") != "open_core":
        raise ValueError(
            f"{tbl_name}[{idx}] has non-open_core licence_layer={r.get('licence_layer')!r}; refused"
        )
    src = r.get("original_source")
    src_meta = registry.get(src) if isinstance(src, str) else None
    if (
        not isinstance(src, str)
        or src.lower() in forbidden_lower
        or src_meta is None
        or src_meta["licence_layer"] != "open_core"
        or src_meta["evidence_channel"] in FORBIDDEN_OPEN_CORE_CHANNELS
    ):
        raise ValueError(
            f"{tbl_name}[{idx}] uses disallowed or non-open_core source {src!r}; refused"
        )
    if tbl_name != "variant_assertions" and src in VARIANT_ONLY_SOURCES:
        raise ValueError(f"{tbl_name}[{idx}] uses variant-only source {src!r}; refused")
    expected_lic = src_meta["licence_as_read"]
    if not expected_lic.strip() or r.get("licence") != expected_lic:
        raise ValueError(
            f"{tbl_name}[{idx}] licence {r.get('licence')!r} != registry {expected_lic!r} for {src!r}"
        )

    ch = r.get("evidence_channel")
    if ch not in EVIDENCE_CHANNELS:
        raise ValueError(f"{tbl_name}[{idx}] has unknown evidence_channel={ch!r}")
    if ch in FORBIDDEN_OPEN_CORE_CHANNELS:
        raise ValueError(
            f"{tbl_name}[{idx}] uses forbidden open_core evidence_channel={ch!r}; refused"
        )
    if src != "goa_human" and ch != src_meta["evidence_channel"]:
        raise ValueError(
            f"{tbl_name}[{idx}] source {src!r} requires evidence_channel={src_meta['evidence_channel']!r}, got {ch!r}"
        )
    if tbl_name == "assertions" and ch == "phylogenetic_iba":
        raise ValueError(f"assertions[{idx}] mixes phylogenetic_iba into default assertions; refused")
    if tbl_name == "phylogenetic_iba" and ch != "phylogenetic_iba":
        raise ValueError(f"phylogenetic_iba[{idx}] has unexpected channel {ch!r}")

    ev_type = r.get("evidence_type")
    if isinstance(ev_type, str) and ev_type.strip().upper() == "IEA":
        raise ValueError(f"{tbl_name}[{idx}] has forbidden evidence_type 'IEA'")
    det: dict[str, Any] | None = None
    det_raw = r.get("source_detail")
    if det_raw is not None:
        if not isinstance(det_raw, str):
            raise ValueError(f"{tbl_name}[{idx}].source_detail must be a string or null")
        try:
            parsed = json.loads(det_raw, parse_constant=_reject_nonfinite)
        except ValueError as exc:
            raise ValueError(f"{tbl_name}[{idx}].source_detail invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"{tbl_name}[{idx}].source_detail must be a JSON object")
        det = parsed
        det_code = det.get("evidence_code")
        if isinstance(det_code, str) and det_code.strip().upper() == "IEA":
            raise ValueError(f"{tbl_name}[{idx}] source_detail.evidence_code 'IEA' is forbidden")

    if src == "goa_human":
        if not isinstance(ev_type, str) or not ev_type:
            raise ValueError(f"{tbl_name}[{idx}] goa_human row missing evidence_type")
        if det is None or det.get("evidence_code") != ev_type:
            raise ValueError(
                f"{tbl_name}[{idx}] goa_human source_detail.evidence_code must match evidence_type {ev_type!r}"
            )
        expected_ch = GO_CHANNEL_BY_CODE.get(ev_type)
        if expected_ch is None or expected_ch != ch:
            raise ValueError(
                f"{tbl_name}[{idx}] goa_human evidence code {ev_type!r} requires channel {expected_ch!r}, got {ch!r}"
            )
        allowed_codes = GO_PHYLOGENETIC_CODES if tbl_name == "phylogenetic_iba" else GO_OPEN_CORE_CODES
        if ev_type not in allowed_codes:
            raise ValueError(f"{tbl_name}[{idx}] goa_human evidence code {ev_type!r} disallowed in {tbl_name}")
        extra_codes = det.get("evidence_codes")
        if extra_codes is not None and (
            not isinstance(extra_codes, list)
            or any(not isinstance(c, str) or c not in allowed_codes for c in extra_codes)
        ):
            raise ValueError(f"{tbl_name}[{idx}] goa_human evidence_codes holds disallowed code in {extra_codes!r}")

    for num_col in ("score", "value", "beta", "p_value"):
        if num_col in r and r[num_col] is not None:
            if isinstance(r[num_col], bool) or not math.isfinite(float(r[num_col])):
                raise ValueError(f"{tbl_name}[{idx}].{num_col} is non-finite: {r[num_col]!r}")
    for term_col in ("object_id", "tissue_id", "cell_type_id", "biosample_id"):
        tval = r.get(term_col)
        if isinstance(tval, str) and tval.strip() in JENSEN_ROOT_TERMS:
            raise ValueError(f"{tbl_name}[{idx}].{term_col} uses uninformative root term {tval!r}; refused")
    if src == "jensen_compartments":
        if det is None:
            raise ValueError(f"{tbl_name}[{idx}] jensen_compartments missing source_detail object")
        ch_file = det.get("channel_file")
        if ch_file not in JENSEN_CHANNEL_FILES:
            raise ValueError(
                f"{tbl_name}[{idx}] jensen_compartments channel_file must be in {sorted(JENSEN_CHANNEL_FILES)}, got {ch_file!r}"
            )
        sdb = det.get("source_db")
        if ch_file == "experiments":
            if det.get("channel_file") == "experiments":
                if sdb not in JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST or ev_type not in JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST:
                    raise ValueError(
                        f"{tbl_name}[{idx}] jensen_compartments experiments require HPA allowlist, got {sdb!r}/{ev_type!r}"
                    )
        else:
            if not isinstance(sdb, str) or sdb not in JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST:
                raise ValueError(
                    f"{tbl_name}[{idx}] jensen_compartments knowledge source_db {sdb!r} is not allowlisted"
                )
            if not isinstance(ev_type, str) or ev_type not in JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST:
                raise ValueError(
                    f"{tbl_name}[{idx}] jensen_compartments knowledge evidence_type {ev_type!r} not allowlisted"
                )
            det_ev = det.get("evidence_code")
            if det_ev != ev_type:
                raise ValueError(
                    f"{tbl_name}[{idx}] jensen_compartments knowledge source_detail.evidence_code "
                    f"{det_ev!r} must match evidence_type {ev_type!r}"
                )
            det_codes = det.get("evidence_codes")
            if det_codes is not None and (
                not isinstance(det_codes, list)
                or any(not isinstance(c, str) or c not in JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST for c in det_codes)
            ):
                raise ValueError(
                    f"{tbl_name}[{idx}] jensen_compartments knowledge evidence_codes holds disallowed code in {det_codes!r}"
                )
    if src == "jensen_tissues":
        if tbl_name == "levels":
            dt = r.get("datatype_id")
            if dt in JENSEN_TISSUE_EXPERIMENTS_EXCLUDED or dt not in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST:
                raise ValueError(f"{tbl_name}[{idx}] jensen_tissues level uses disallowed dataset {dt!r}; refused")
        if isinstance(ev_type, str) and ev_type in JENSEN_TISSUE_EXPERIMENTS_EXCLUDED:
            raise ValueError(f"{tbl_name}[{idx}] jensen_tissues uses excluded legacy dataset {ev_type!r}; refused")
        if det is not None and det.get("channel_file") == "experiments":
            sdb = det.get("source_db")
            if (
                ev_type not in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST
                or (sdb is not None and sdb not in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST)
            ):
                raise ValueError(
                    f"{tbl_name}[{idx}] jensen_tissues experiments require allowlisted source, got {sdb!r}/{ev_type!r}"
                )
        elif tbl_name != "levels":
            _validate_jensen_tissues_knowledge(tbl_name, idx, det, ev_type)
    if src == "gtex_v10_eqtl":
        for field, raw_val in r.items():
            vals = raw_val if isinstance(raw_val, list) else [raw_val]
            for fval in vals:
                if isinstance(fval, str) and _DBGAP_INDIVIDUAL_RE.search(fval):
                    raise ValueError(
                        f"{tbl_name}[{idx}] gtex_v10_eqtl contains prohibited dbGaP/individual token in {field}"
                    )
    if tbl_name == "variant_assertions":
        pv = r.get("p_value")
        if pv is not None and (float(pv) < 0.0 or float(pv) > 1.0):
            raise ValueError(f"{tbl_name}[{idx}].p_value out of [0, 1] range: {pv!r}")
        if src == "gwas_catalog":
            sid_val = r.get("study_id")
            if not isinstance(sid_val, str) or not _GCST_RE.fullmatch(sid_val):
                raise ValueError(f"{tbl_name}[{idx}] gwas_catalog row missing valid GCST study_id: {sid_val!r}")
    if tbl_name == "assertions" and src == "open_targets":
        if det is None:
            raise ValueError(f"assertions[{idx}] open_targets row missing source_detail object")
        combines = det.get("combines_datasources")
        if not isinstance(combines, list) or not combines or not all(isinstance(ds, str) for ds in combines):
            raise ValueError(
                f"assertions[{idx}] open_targets combines_datasources must be a non-empty list[str]"
            )
        bad_inputs = [
            ds for ds in combines
            if ds.lower() in forbidden_lower or ds in VARIANT_ONLY_SOURCES or ds not in direct_allowed
        ]
        if bad_inputs:
            raise ValueError(f"assertions[{idx}] open_targets combines disallowed sources {bad_inputs}")
    return src, ch


def _canonical_row_tuple(row: dict[str, Any], cols: list[str]) -> tuple[Any, ...]:
    vals: list[Any] = []
    for c in cols:
        v = row[c]
        if c == "publication_ids" and isinstance(v, list):
            v = ";".join(v)
        elif c == "negated" and isinstance(v, bool):
            v = 1 if v else 0
        vals.append(v)
    return tuple(vals)


def _verify_sqlite_payload(
    db_path: Path,
    manifest: dict[str, Any],
    summary: dict[str, Any],
    csv_exclusions: list[tuple[str, ...]],
    registry: dict[str, dict[str, str]],
    forbidden_lower: set[str],
) -> tuple[set[str], set[str], dict[str, tuple[list[str], list[tuple[Any, ...]]]]]:
    allowed_sources = {
        s for s, meta in registry.items()
        if meta["licence_layer"] == "open_core" and meta["evidence_channel"] not in FORBIDDEN_OPEN_CORE_CHANNELS
    }
    direct_allowed = allowed_sources - {"open_targets"} - VARIANT_ONLY_SOURCES
    db_resolved = db_path.resolve(strict=True)
    db_uri = db_resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        db_list = {r[1]: r[2] for r in conn.execute("PRAGMA database_list")}
        main_file = db_list.get("main") or ""
        if not main_file or Path(main_file).resolve(strict=True) != db_resolved or not os.path.samefile(main_file, db_path):
            raise ValueError(f"{db_path}: SQLite opened unexpected database path {main_file!r}")

        all_master = [(r[0], r[1]) for r in conn.execute("SELECT type, name FROM sqlite_master")]
        bad_objs = [(name, typ) for typ, name in all_master if typ in {"view", "trigger"}]
        if bad_objs:
            raise ValueError(f"{db_path} contains disallowed SQLite views/triggers: {bad_objs}")
        tables = {name for typ, name in all_master if typ == "table"}
        missing_tables = sorted(REQUIRED_SQLITE_TABLES - tables)
        if missing_tables:
            raise ValueError(f"{db_path} missing required SQLite tables: {missing_tables}")
        extra_tables = sorted(tables - REQUIRED_SQLITE_TABLES)
        if extra_tables:
            raise ValueError(f"{db_path} contains unexpected SQLite tables: {extra_tables}")
        unexpected_master = sorted(set(all_master) - EXPECTED_SQLITE_MASTER)
        if unexpected_master:
            raise ValueError(f"{db_path} contains unexpected sqlite_master entries: {unexpected_master}")
        missing_master = sorted(EXPECTED_SQLITE_MASTER - set(all_master))
        if missing_master:
            raise ValueError(f"{db_path} missing expected sqlite_master entries: {missing_master}")

        for tbl_name, expected_cols in EXPECTED_SQLITE_COLUMNS.items():
            got_cols = [(r[1], r[2]) for r in conn.execute(f"PRAGMA table_xinfo({tbl_name})")]
            if got_cols != expected_cols:
                raise ValueError(f"{db_path} table {tbl_name} schema {got_cols} != expected {expected_cols}")

        observed_sources: set[str] = set()
        observed_channels: set[str] = set()
        canonical_by_table: dict[str, tuple[list[str], list[tuple[Any, ...]]]] = {}
        for _, tbl_name in DATA_TABLE_PAIRS:
            cur = conn.execute(f"SELECT * FROM {tbl_name}")
            cols = [d[0] for d in cur.description]
            rows = [dict(r) for r in cur]
            if len(rows) != manifest["counts"][tbl_name]:
                raise ValueError(
                    f"{db_path} table {tbl_name} has {len(rows)} rows, manifest says {manifest['counts'][tbl_name]}"
                )
            if len(rows) != summary["rows"].get(tbl_name):
                raise ValueError(
                    f"{db_path} table {tbl_name} count {len(rows)} != build_summary.json {summary['rows'].get(tbl_name)}"
                )
            canon_rows: list[tuple[Any, ...]] = []
            id_col = ID_COLUMN_BY_TABLE[tbl_name]
            seen_ids: set[Any] = set()
            for idx, r in enumerate(rows):
                rid = r.get(id_col)
                if rid in seen_ids:
                    raise ValueError(f"{db_path} table {tbl_name} contains duplicate {id_col} {rid!r}")
                seen_ids.add(rid)
                src, ch = _validate_data_row(tbl_name, idx, r, registry, forbidden_lower, direct_allowed)
                observed_sources.add(src)
                observed_channels.add(ch)
                canon_rows.append(_canonical_row_tuple(r, cols))
            canonical_by_table[tbl_name] = (cols, canon_rows)

        attr_rows = [dict(r) for r in conn.execute("SELECT * FROM source_attributions")]
        attr_by_sid = {r["source_id"]: r for r in attr_rows}
        missing_attr = sorted(observed_sources - set(attr_by_sid))
        if missing_attr:
            raise ValueError(f"{db_path} source_attributions missing active sources: {missing_attr}")
        for sid, arow in attr_by_sid.items():
            smeta = registry.get(sid)
            if smeta is None or smeta["licence_layer"] != "open_core":
                raise ValueError(f"{db_path} source_attributions references disallowed source {sid!r}")
            for field in ("licence_as_read", "licence_layer", "evidence_channel", "upstream_url", "attribution_text"):
                if arow.get(field) != smeta[field]:
                    raise ValueError(
                        f"{db_path} source_attributions[{sid!r}].{field}={arow.get(field)!r} != registry {smeta[field]!r}"
                    )
            sum_inputs = summary.get("inputs")
            has_prov = (
                sid in MANDATORY_PROVENANCE_SOURCES
                or arow.get("input_sha256") is not None
                or arow.get("input_bytes") is not None
                or (isinstance(sum_inputs, dict) and sid in sum_inputs)
            )
            if has_prov:
                in_sha = arow.get("input_sha256")
                in_bytes = arow.get("input_bytes")
                if not isinstance(in_sha, str) or not SHA256_RE.fullmatch(in_sha):
                    raise ValueError(f"{db_path} source_attributions[{sid}] missing valid input_sha256")
                if type(in_bytes) is not int or in_bytes < 0:
                    raise ValueError(f"{db_path} source_attributions[{sid}] missing valid input_bytes")
                if not isinstance(sum_inputs, dict):
                    raise ValueError(f"{db_path} build_summary.json inputs must be a JSON object")
                sum_in = sum_inputs.get(sid)
                if not isinstance(sum_in, dict) or sum_in.get("input_sha256") != in_sha or sum_in.get("input_bytes") != in_bytes:
                    raise ValueError(f"{db_path} source_attributions[{sid}] input provenance mismatches build_summary.json")

        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM backbone_meta")}
        if set(meta) != EXPECTED_META_KEYS:
            raise ValueError(
                f"{db_path} backbone_meta keys {sorted(meta)} != expected {sorted(EXPECTED_META_KEYS)}"
            )
        if meta.get("format") != BACKBONE_FORMAT:
            raise ValueError(f"{db_path} backbone_meta.format={meta.get('format')!r} != {BACKBONE_FORMAT!r}")
        if meta.get("layer") != "open_core":
            raise ValueError(f"{db_path} backbone_meta.layer={meta.get('layer')!r} != 'open_core'")
        if meta.get("release") != manifest["release"]:
            raise ValueError(f"{db_path} backbone_meta.release={meta.get('release')!r} != {manifest['release']!r}")
        meta_sources = sorted(s for s in (meta.get("sources") or "").split(",") if s)
        if meta_sources != manifest["sources"]:
            raise ValueError(f"{db_path} backbone_meta.sources {meta_sources} != manifest.sources {manifest['sources']}")
        meta_channels = sorted(c for c in (meta.get("channels") or "").split(",") if c)
        if meta_channels != manifest["channels"]:
            raise ValueError(
                f"{db_path} backbone_meta.channels {meta_channels} != manifest.channels {manifest['channels']}"
            )
        for tbl_name in ("assertions", "levels", "variant_assertions", "phylogenetic_iba"):
            m_count = _parse_strict_nonneg_int(meta.get(f"n_{tbl_name}"), f"backbone_meta.n_{tbl_name}")
            if m_count != manifest["counts"][tbl_name]:
                raise ValueError(
                    f"{db_path} backbone_meta.n_{tbl_name}={m_count} != manifest {manifest['counts'][tbl_name]}"
                )

        db_exclusions = [
            (str(r["table_name"]), str(r["source"]), str(r["reason"]), str(r["count"]), str(r["examples"]))
            for r in conn.execute("SELECT table_name, source, reason, count, examples FROM exclusions")
        ]
        if sorted(db_exclusions) != sorted(csv_exclusions):
            raise ValueError(f"{db_path} exclusions table does not match exclusions.csv")

        return observed_sources, observed_channels, canonical_by_table
    finally:
        conn.close()


def _verify_parquet_payloads(
    root: Path,
    registry: dict[str, dict[str, str]],
    forbidden_lower: set[str],
    canonical_by_table: dict[str, tuple[list[str], list[tuple[Any, ...]]]],
) -> bool:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise ValueError(
            "pyarrow is required to verify Parquet row payloads and SQLite parity"
        ) from exc

    allowed_sources = {
        s for s, meta in registry.items()
        if meta["licence_layer"] == "open_core" and meta["evidence_channel"] not in FORBIDDEN_OPEN_CORE_CHANNELS
    }
    direct_allowed = allowed_sources - {"open_targets"} - VARIANT_ONLY_SOURCES
    for pq_fname, tbl_name in DATA_TABLE_PAIRS:
        raw_bytes = _read_regular_file(root / pq_fname)
        sink = pa.BufferOutputStream()
        sink.write(raw_bytes)
        abuf = sink.getvalue()
        pq_tbl = pq.read_table(pa.BufferReader(abuf))
        sql_cols, sql_canon = canonical_by_table[tbl_name]
        got_fields = [
            (
                f.name,
                "list<string>" if pa.types.is_list(f.type) and pa.types.is_string(f.type.value_type) else str(f.type),
            )
            for f in pq_tbl.schema
        ]
        if got_fields != EXPECTED_PARQUET_FIELDS[tbl_name]:
            raise ValueError(
                f"{root / pq_fname} schema {got_fields} != expected {EXPECTED_PARQUET_FIELDS[tbl_name]}"
            )
        extra_meta_keys = sorted(set(pq_tbl.schema.metadata or {}) - {b"ARROW:schema"})
        if extra_meta_keys:
            raise ValueError(
                f"{root / pq_fname} contains unexpected Parquet schema metadata keys: {extra_meta_keys}"
            )
        file_meta = pq.read_metadata(pa.BufferReader(abuf)).metadata
        extra_file_meta = sorted(set(file_meta or {}) - {b"ARROW:schema"})
        if extra_file_meta:
            raise ValueError(
                f"{root / pq_fname} contains unexpected Parquet file metadata keys: {extra_file_meta}"
            )
        if pq_tbl.schema.names != sql_cols:
            raise ValueError(
                f"{root / pq_fname} columns {pq_tbl.schema.names} != SQLite {tbl_name} columns {sql_cols}"
            )
        pq_rows = pq_tbl.to_pylist()
        pq_canon: list[tuple[Any, ...]] = []
        id_col = ID_COLUMN_BY_TABLE[tbl_name]
        seen_pq_ids: set[Any] = set()
        for idx, r in enumerate(pq_rows):
            rid = r.get(id_col)
            if rid in seen_pq_ids:
                raise ValueError(f"{root / pq_fname} contains duplicate {id_col} {rid!r}")
            seen_pq_ids.add(rid)
            _validate_data_row(tbl_name, idx, r, registry, forbidden_lower, direct_allowed)
            pq_canon.append(_canonical_row_tuple(r, sql_cols))
        if collections.Counter(pq_canon) != collections.Counter(sql_canon):
            raise ValueError(
                f"{root / pq_fname} row contents do not match SQLite table {tbl_name}"
            )
    return True


def verify_backbone_import(
    release_dir: str | Path,
    *,
    backbone_sources: Path = BACKBONE_SOURCES_TABLE,
    ot_sources: Path = OT_SOURCES_TABLE,
) -> dict[str, Any]:
    """Verify an a4b_backbone_v1 release directory fail-closed."""
    root = Path(release_dir)
    _assert_no_symlink_components(root)
    _check_forbidden_filename(root)
    if not root.exists():
        raise FileNotFoundError(f"{root} does not exist")
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")

    registry, forbidden_lower = _load_source_sets(backbone_sources, ot_sources)
    allowed_sources = {
        s for s, meta in registry.items()
        if meta["licence_layer"] == "open_core" and meta["evidence_channel"] not in FORBIDDEN_OPEN_CORE_CHANNELS
    }

    actual_files: set[str] = set()
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise ValueError(f"{entry} is a symlink; refused")
        if entry.is_dir():
            raise ValueError(f"{entry} is an unexpected subdirectory; refused")
        if entry.name.startswith("."):
            raise ValueError(f"{entry} is an unexpected dot-entry; refused")
        _check_forbidden_filename(entry.name)
        if entry.name != "manifest.json":
            actual_files.add(entry.name)

    manifest_path = root / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"{manifest_path} is missing")
    manifest = _validate_manifest(
        json.loads(_read_regular_file(manifest_path, max_bytes=MAX_METADATA_BYTES).decode("utf-8"),
                   parse_constant=_reject_nonfinite),
        root,
    )

    expected_set = set(EXPECTED_FILES)
    missing = sorted(expected_set - actual_files)
    extra = sorted(actual_files - expected_set)
    if missing:
        raise ValueError(f"{root}: missing expected file(s): {missing}")
    if extra:
        raise ValueError(f"{root}: unexpected extra file(s): {extra}")

    total_bytes = 0
    open_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    for fname in EXPECTED_FILES:
        fpath = root / fname
        if fpath.is_symlink():
            raise ValueError(f"{fpath} is a symlink; refused")
        h = hashlib.sha256()
        try:
            fd = os.open(fpath, open_flags)
        except OSError as exc:
            raise ValueError(f"cannot open {fpath}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"{fpath} is not a regular file; refused")
            if st.st_nlink != 1:
                raise ValueError(f"{fpath} has nlink={st.st_nlink} (hard links refused)")
            with os.fdopen(fd, "rb", closefd=False) as fh:
                head = b""
                tail = b""
                while chunk := fh.read(1 << 20):
                    if not head:
                        head = chunk[:4]
                    tail = (tail + chunk)[-4:]
                    total_bytes += len(chunk)
                    h.update(chunk)
                if fname.endswith(".parquet") and (head != b"PAR1" or tail != b"PAR1"):
                    raise ValueError(f"{fpath} is not a valid Parquet file (missing PAR1 magic bytes)")
        finally:
            os.close(fd)
        actual_sha = h.hexdigest()
        if actual_sha != manifest["sha256"][fname]:
            raise ValueError(f"{fpath}: sha256 mismatch (expected {manifest['sha256'][fname]}, got {actual_sha})")

    for src in manifest["sources"]:
        if src.lower() in forbidden_lower or src not in allowed_sources:
            raise ValueError(f"manifest.json lists disallowed source {src!r}; refused")
    for ch in manifest["channels"]:
        if ch not in EVIDENCE_CHANNELS or ch in FORBIDDEN_OPEN_CORE_CHANNELS:
            raise ValueError(f"manifest.json lists forbidden channel {ch!r}; refused")

    summary = json.loads(
        _read_regular_file(root / "build_summary.json", max_bytes=MAX_METADATA_BYTES).decode("utf-8"),
        parse_constant=_reject_nonfinite,
    )
    if not isinstance(summary, dict) or not isinstance(summary.get("rows"), dict):
        raise ValueError(f"{root / 'build_summary.json'} must contain a JSON object with a 'rows' object")
    if summary.get("inputs") is not None and not isinstance(summary.get("inputs"), dict):
        raise ValueError(f"{root / 'build_summary.json'} inputs must be a JSON object")
    if summary.get("format") != BACKBONE_FORMAT or summary.get("layer") != "open_core":
        raise ValueError(f"{root / 'build_summary.json'} has unexpected format/layer")
    if summary.get("release") != manifest["release"]:
        raise ValueError(
            f"{root / 'build_summary.json'} release {summary.get('release')!r} != manifest {manifest['release']!r}"
        )
    if summary.get("sources") != manifest["sources"]:
        raise ValueError(
            f"{root / 'build_summary.json'} sources {summary.get('sources')!r} != manifest {manifest['sources']!r}"
        )
    if summary.get("channels") != manifest["channels"]:
        raise ValueError(
            f"{root / 'build_summary.json'} channels {summary.get('channels')!r} != manifest {manifest['channels']!r}"
        )

    excl_lines = _read_regular_file(root / "exclusions.csv", max_bytes=MAX_METADATA_BYTES).decode("utf-8").splitlines()
    excl_reader = csv.reader(excl_lines)
    header = next(excl_reader, None)
    if header != ["table", "source", "reason", "count", "examples"]:
        raise ValueError(f"{root / 'exclusions.csv'}: unexpected header {header!r}")
    csv_exclusions: list[tuple[str, ...]] = []
    for row in excl_reader:
        if len(row) != 5 or not DIGITS_RE.fullmatch(row[3]):
            raise ValueError(f"{root / 'exclusions.csv'}: malformed exclusion row {row!r}")
        csv_exclusions.append(tuple(row))

    observed_sources, observed_channels, canonical_by_table = _verify_sqlite_payload(
        root / "a4b_backbone.sqlite", manifest, summary, csv_exclusions, registry, forbidden_lower
    )
    if sorted(observed_sources) != manifest["sources"]:
        raise ValueError(f"manifest.json sources {manifest['sources']} != SQLite sources {sorted(observed_sources)}")
    if sorted(observed_channels) != manifest["channels"]:
        raise ValueError(f"manifest.json channels {manifest['channels']} != SQLite channels {sorted(observed_channels)}")

    parquet_verified = _verify_parquet_payloads(
        root,
        registry,
        forbidden_lower,
        canonical_by_table,
    )

    license_txt = _read_regular_file(root / "LICENSE-DATA.md", max_bytes=MAX_METADATA_BYTES).decode("utf-8")
    for src in observed_sources:
        smeta = registry[src]
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(src)}(?![A-Za-z0-9_])", license_txt):
            raise ValueError(f"{root / 'LICENSE-DATA.md'} does not mention active source {src!r}")
        for req_field in ("licence_as_read", "upstream_url", "attribution_text"):
            req_val = smeta[req_field]
            if not req_val or req_val not in license_txt:
                raise ValueError(
                    f"{root / 'LICENSE-DATA.md'} missing required {req_field} attribution for {src!r}"
                )

    return {
        "release_dir": str(root),
        "format": manifest["format"],
        "layer": manifest["layer"],
        "release": manifest["release"],
        "sources": manifest["sources"],
        "channels": manifest["channels"],
        "counts": manifest["counts"],
        "total_bytes": total_bytes,
        "parquet_verified": parquet_verified,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("release_dir", type=Path, help="Backbone release directory containing a4b_backbone.sqlite and manifest.json")
    ap.add_argument("--json", action="store_true", help="Print verification summary as JSON")
    args = ap.parse_args(argv)
    try:
        summary = verify_backbone_import(args.release_dir)
    except (ValueError, FileNotFoundError, sqlite3.Error, UnicodeDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"Backbone release verified: {summary['release']} ({summary['layer']}, "
            f"sources={','.join(summary['sources'])}, counts={summary['counts']})"
        )
    return 0


if __name__ == "__main__":
    rc = main()
    if "pyarrow" in sys.modules:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(rc)
    sys.exit(rc)
