"""Imported sources as tables: Open Targets raw responses to `assertions`, `evidence` and `levels` Parquet tables.

An imported edge is an assertion by its source at tier T0, never a constraint on the schema. Each row keeps the
source's own relationship name, the original source, the aggregator, the release and a licence layer taken from
`open_targets_sources.tsv`. A source missing from that table is `unreviewed`, which is kept out of the open core.
The tables are checked in code against fixed pyarrow schemas (docs/schema_design_imports.md, choice 9).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import collections
import csv
import hashlib
from importlib import resources
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

from a4b._common import (  # noqa: F401
    BACKBONE_LICENCE_TABLE,
    BACKBONE_SOURCE_LAYERS,
    CHEMBL_ID_RE,
    EVIDENCE_CHANNELS,
    EXCLUDED_SOURCE_LAYERS,
    FORBIDDEN_OPEN_CORE_CHANNELS,
    GO_CHANNEL_BY_CODE,
    GO_CLASSICAL_EXPERIMENTAL,
    GO_CURATED_KNOWLEDGE_CODES,
    GO_ELECTRONIC_CODES,
    GO_EXPERIMENTAL_CODES,
    GO_HTP_EXPERIMENTAL,
    GO_OPEN_CORE_CODES,
    GO_PHYLOGENETIC_CODES,
    JENSEN_CHANNEL_FILES,
    JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST,
    JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST,
    JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST,
    JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST,
    JENSEN_TISSUE_EXPERIMENTS_EXCLUDED,
    JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST,
    JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST,
    LAYERS,
    STRICTNESS,
    VARIANT_ONLY_SOURCES,
    extract_ot_meta_release,
    is_forbidden_backbone_filename,
    load_backbone_sources,
    load_chembl_to_chebi_crosswalk,
    load_open_core_source_table,
    normalise_chebi_id,
    normalise_chembl_id,
    normalise_ot_drug_provider,
    prepare_out_dir,
    read_regular_file,
    releases_equivalent,
    require_open_core_source,
    strictest,
    validate_quarterly_release,
    write_bytes_new,
)
from a4b._sqlite import sqlite3  # noqa: F401  (must precede pyarrow)
from a4b.registry import (
    Registry,
    find_repo_root,
    load_chembl_to_chebi_from_registry_dir,
    validate_chemical_chebi_ids,
)

import pyarrow as pa
import pyarrow.parquet as pq

SOURCE_TIERS = ("T0", "T1", "T2", "T3", "T4")
LICENCE_TABLE = Path(str(resources.files("a4b").joinpath("open_targets_sources.tsv")))
AGGREGATOR = "open_targets"
UNLISTED_LICENCE = "not in the licence table"

_S, _F, _I, _B, _LS = pa.string(), pa.float64(), pa.int64(), pa.bool_(), pa.list_(pa.string())
SCHEMAS: dict[str, pa.Schema] = {
    "assertions": pa.schema([
        ("assertion_id", _S), ("subject_id", _S), ("subject_type", _S), ("subject_name", _S),
        ("object_id", _S), ("object_type", _S), ("object_name", _S),
        ("relationship_type", _S), ("relationship_source", _S), ("tissue_id", _S), ("cell_type_id", _S),
        ("original_source", _S), ("aggregator", _S), ("release", _S), ("score", _F), ("evidence_type", _S),
        ("publication_ids", _LS), ("source_detail", _S), ("source_tier", _S), ("licence", _S), ("licence_layer", _S),
    ]),
    "evidence": pa.schema([
        ("evidence_id", _S), ("assertion_id", _S), ("target_id", _S), ("disease_id", _S), ("evidence_disease_id", _S),
        ("datasource_id", _S), ("datatype_id", _S), ("score", _F), ("publication_ids", _LS), ("study_id", _S),
        ("confidence", _S), ("n_total_for_source", _I), ("n_sampled_for_source", _I),
        ("release", _S), ("source_tier", _S), ("licence", _S), ("licence_layer", _S),
    ]),
    "levels": pa.schema([
        ("level_id", _S), ("feature_id", _S), ("feature_name", _S),
        ("tissue_id", _S), ("tissue_name", _S), ("tissue_from_source", _S),
        ("cell_type_id", _S), ("cell_type_name", _S), ("cell_type_from_source", _S),
        ("value", _F), ("statistic", _S), ("unit", _S), ("datatype_id", _S),
        ("original_source", _S), ("aggregator", _S), ("release", _S), ("source_tier", _S),
        ("licence", _S), ("licence_layer", _S),
    ]),
}
REQUIRED = {
    "assertions": ["assertion_id", "subject_id", "subject_type", "object_id", "object_type", "relationship_source",
                   "original_source", "release", "publication_ids", "source_tier", "licence", "licence_layer"],
    "evidence": ["evidence_id", "assertion_id", "target_id", "disease_id", "datasource_id", "publication_ids",
                 "n_total_for_source", "n_sampled_for_source", "release", "source_tier", "licence", "licence_layer"],
    "levels": ["level_id", "feature_id", "value", "statistic", "unit", "original_source", "aggregator", "release",
               "source_tier", "licence", "licence_layer"],
}
ID_COLUMN = {"assertions": "assertion_id", "evidence": "evidence_id", "levels": "level_id"}

_BACKBONE_ASSERTIONS_SCHEMA = pa.schema([
    *SCHEMAS["assertions"],
    ("evidence_channel", _S),
    ("negated", _B),
    ("upstream_release", _S),
])
BACKBONE_SCHEMAS: dict[str, pa.Schema] = {
    "backbone_assertions": _BACKBONE_ASSERTIONS_SCHEMA,
    "phylogenetic_iba": _BACKBONE_ASSERTIONS_SCHEMA,
    "backbone_levels": pa.schema([
        *SCHEMAS["levels"],
        ("evidence_channel", _S),
        ("upstream_release", _S),
    ]),
    "variant_assertions": pa.schema([
        ("assertion_id", _S), ("variant_id", _S), ("rsid", _S),
        ("subject_id", _S), ("subject_type", _S), ("subject_name", _S),
        ("object_id", _S), ("object_type", _S), ("object_name", _S),
        ("relationship_source", _S), ("study_id", _S), ("project_id", _S),
        ("beta", _F), ("p_value", _F), ("finemapping_method", _S), ("confidence", _S),
        ("biosample_id", _S), ("biosample_name", _S), ("publication_ids", _LS),
        ("original_source", _S), ("aggregator", _S), ("release", _S), ("upstream_release", _S),
        ("evidence_channel", _S), ("source_detail", _S), ("source_tier", _S),
        ("licence", _S), ("licence_layer", _S),
    ]),
}
BACKBONE_REQUIRED: dict[str, list[str]] = {
    "backbone_assertions": [
        *REQUIRED["assertions"], "aggregator", "evidence_channel", "negated", "upstream_release",
    ],
    "phylogenetic_iba": [
        *REQUIRED["assertions"], "aggregator", "evidence_channel", "negated", "upstream_release",
    ],
    "backbone_levels": [*REQUIRED["levels"], "evidence_channel", "upstream_release"],
    "variant_assertions": [
        "assertion_id", "variant_id", "subject_id", "subject_type", "object_id", "object_type",
        "relationship_source", "study_id", "publication_ids", "original_source", "aggregator",
        "release", "upstream_release", "evidence_channel", "source_tier", "licence", "licence_layer",
    ],
}
BACKBONE_ID_COLUMN: dict[str, str] = {
    "backbone_assertions": "assertion_id",
    "phylogenetic_iba": "assertion_id",
    "backbone_levels": "level_id",
    "variant_assertions": "assertion_id",
}
DEDUP_KEY_FIELDS = ("subject_id", "object_id", "relationship_source", "original_source")
_JENSEN_ROOT_TERMS = frozenset({"GO:0005575", "GO:0003674", "GO:0008150", "BTO:0000000"})
_JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST = JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST
_DBGAP_OR_INDIVIDUAL_RE = re.compile(
    r"(?:dbgap|phs000424|(?<![A-Za-z0-9])GTEX-[A-Z0-9]{4,}(?:-[0-9]{4}-SM-[A-Z0-9]+)?(?![A-Za-z0-9]))",
    re.IGNORECASE,
)


def validate_table(table: pa.Table, name: str) -> None:
    """Raise ValueError naming every missing, extra or wrongly typed column, null in a required column, or bad value."""
    expected = SCHEMAS[name]
    have = {f.name: f.type for f in table.schema}
    problems = [f"missing column {f.name!r}" for f in expected if f.name not in have]
    problems += [f"unexpected column {c!r}" for c in have if c not in expected.names]
    problems += [
        f"column {f.name!r} has type {have[f.name]}, expected {f.type}"
        for f in expected if f.name in have and not have[f.name].equals(f.type)
    ]
    if problems:
        raise ValueError(f"{name} table: " + "; ".join(problems))
    for col in REQUIRED[name]:
        if table.column(col).null_count:
            raise ValueError(f"{name} table: column {col!r} has {table.column(col).null_count} nulls")
    layers = set(table.column("licence_layer").to_pylist())
    if layers - set(LAYERS):
        raise ValueError(f"{name} table: unknown licence_layer values {sorted(layers - set(LAYERS))}")
    tiers = set(table.column("source_tier").to_pylist())
    if tiers - set(SOURCE_TIERS):
        raise ValueError(f"{name} table: unknown source_tier values {sorted(tiers - set(SOURCE_TIERS))}")
    ids = table.column(ID_COLUMN[name]).to_pylist()
    if len(ids) != len(set(ids)):
        dup = [k for k, n in collections.Counter(ids).items() if n > 1][:5]
        raise ValueError(f"{name} table: duplicate {ID_COLUMN[name]} values, e.g. {dup}")
    if "publication_ids" in have:
        bad = [i for i, v in zip(ids, table.column("publication_ids").to_pylist()) if any(p is None for p in v)]
        if bad:
            raise ValueError(f"{name} table: publication_ids holds a null item in rows {bad[:10]}")
    if name == "assertions":
        bad = [i for i, d in zip(ids, table.column("source_detail").to_pylist())
               if d is not None and not isinstance(_json_or_none(d), dict)]
        if bad:
            raise ValueError(f"assertions table: source_detail must be absent or a JSON object; rows {bad[:10]}")


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _read_parquet_bytes(data: bytes) -> pa.Table:
    # Copy into a C++-owned Arrow buffer so PyArrow never retains a PyBuffer
    # whose destructor calls PyGILState_Ensure() during interpreter teardown.
    sink = pa.BufferOutputStream()
    sink.write(data)
    return pq.read_table(pa.BufferReader(sink.getvalue()))


def _write_parquet_bytes(table: pa.Table, **kwargs: Any) -> bytes:
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, **kwargs)
    return sink.getvalue().to_pybytes()


def read_table(path: str | Path, name: str) -> pa.Table:
    table = _read_parquet_bytes(read_regular_file(path))
    validate_table(table, name)
    return table


def write_table(table: pa.Table, path: Path, name: str) -> None:
    validate_table(table, name)
    write_bytes_new(path, _write_parquet_bytes(table))


def _validate_jensen_tissues_knowledge(name: str, idx: int, det: Any, ev_type: Any) -> None:
    if not isinstance(det, dict):
        raise ValueError(f"{name} table[{idx}]: jensen_tissues requires source_detail JSON object")
    ch_file = det.get("channel_file")
    if ch_file not in JENSEN_CHANNEL_FILES:
        raise ValueError(
            f"{name} table[{idx}]: jensen_tissues channel_file must be in {sorted(JENSEN_CHANNEL_FILES)}, got {ch_file!r}"
        )
    sdb = det.get("source_db")
    if not isinstance(sdb, str) or sdb not in JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST:
        raise ValueError(f"{name} table[{idx}]: jensen_tissues knowledge source_db {sdb!r} is not allowlisted")
    if not isinstance(ev_type, str) or ev_type not in JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST:
        raise ValueError(f"{name} table[{idx}]: jensen_tissues knowledge evidence_type {ev_type!r} not allowlisted")
    det_ev = det.get("evidence_code")
    if det_ev != ev_type:
        raise ValueError(
            f"{name} table[{idx}]: jensen_tissues knowledge source_detail.evidence_code {det_ev!r} must match evidence_type {ev_type!r}"
        )
    det_codes = det.get("evidence_codes")
    if det_codes is not None and (
        not isinstance(det_codes, list)
        or any(not isinstance(c, str) or c not in JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST for c in det_codes)
    ):
        raise ValueError(f"{name} table[{idx}]: jensen_tissues knowledge evidence_codes holds disallowed code in {det_codes!r}")


def validate_backbone_table(
    table: pa.Table,
    name: str,
    *,
    require_open_core: bool = True,
    sources_table: dict[str, dict[str, str]] | None = None,
) -> None:
    """Validate an extended backbone Parquet table against BACKBONE_SCHEMAS, channel gates, and licence gates."""
    expected = BACKBONE_SCHEMAS[name]
    have = {f.name: f.type for f in table.schema}
    problems = [f"missing column {f.name!r}" for f in expected if f.name not in have]
    problems += [f"unexpected column {c!r}" for c in have if c not in expected.names]
    problems += [
        f"column {f.name!r} has type {have[f.name]}, expected {f.type}"
        for f in expected if f.name in have and not have[f.name].equals(f.type)
    ]
    if problems:
        raise ValueError(f"{name} table: " + "; ".join(problems))
    for col in BACKBONE_REQUIRED[name]:
        if table.column(col).null_count:
            raise ValueError(f"{name} table: column {col!r} has {table.column(col).null_count} nulls")
    layers = set(table.column("licence_layer").to_pylist())
    if layers - set(BACKBONE_SOURCE_LAYERS):
        raise ValueError(f"{name} table: unknown licence_layer values {sorted(layers - set(BACKBONE_SOURCE_LAYERS))}")
    if require_open_core and layers - {"open_core"}:
        raise ValueError(
            f"{name} table: non-open_core licence_layer values {sorted(layers - {'open_core'})} refused"
        )
    tiers = set(table.column("source_tier").to_pylist())
    if tiers - set(SOURCE_TIERS):
        raise ValueError(f"{name} table: unknown source_tier values {sorted(tiers - set(SOURCE_TIERS))}")

    channels = set(table.column("evidence_channel").to_pylist())
    if channels - set(EVIDENCE_CHANNELS):
        raise ValueError(f"{name} table: unknown evidence_channel values {sorted(channels - set(EVIDENCE_CHANNELS))}")
    if require_open_core:
        bad_channels = sorted(channels & FORBIDDEN_OPEN_CORE_CHANNELS)
        if bad_channels:
            raise ValueError(f"{name} table: forbidden open_core evidence_channel(s) {bad_channels} refused")
        if name == "backbone_assertions" and "phylogenetic_iba" in channels:
            raise ValueError(
                "backbone_assertions table: phylogenetic_iba must live in the dedicated phylogenetic_iba table"
            )
        if name == "phylogenetic_iba" and channels - {"phylogenetic_iba"}:
            raise ValueError(
                f"phylogenetic_iba table: unexpected evidence_channel(s) {sorted(channels - {'phylogenetic_iba'})}"
            )

    if require_open_core:
        resolved_sources = load_backbone_sources() if sources_table is None else sources_table
        rows_list = table.to_pylist()
        for idx, r in enumerate(rows_list):
            src = r["original_source"]
            ch = r["evidence_channel"]
            src_meta = require_open_core_source(src, resolved_sources, channel=ch)
            if name != "variant_assertions" and src in VARIANT_ONLY_SOURCES:
                raise ValueError(
                    f"{name} table[{idx}]: variant-only source {src!r} is not allowed in {name}"
                )
            expected_lic = src_meta["licence_as_read"]
            if not expected_lic.strip() or r.get("licence") != expected_lic:
                raise ValueError(
                    f"{name} table[{idx}]: licence {r.get('licence')!r} != registry {expected_lic!r} for {src!r}"
                )
            ev_type = r.get("evidence_type")
            if isinstance(ev_type, str) and ev_type.strip().upper() == "IEA":
                raise ValueError(f"{name} table[{idx}]: evidence_type 'IEA' is forbidden in open_core")
            det_raw = r.get("source_detail")
            det = _json_or_none(det_raw) if isinstance(det_raw, str) else None
            if isinstance(det, dict):
                det_code = det.get("evidence_code")
                if isinstance(det_code, str) and det_code.strip().upper() == "IEA":
                    raise ValueError(f"{name} table[{idx}]: source_detail.evidence_code 'IEA' is forbidden in open_core")
            if src == "goa_human":
                if not isinstance(ev_type, str) or not ev_type:
                    raise ValueError(f"{name} table[{idx}]: goa_human row missing evidence_type")
                if not isinstance(det, dict) or det.get("evidence_code") != ev_type:
                    raise ValueError(
                        f"{name} table[{idx}]: goa_human source_detail.evidence_code must match evidence_type {ev_type!r}"
                    )
                expected_ch = GO_CHANNEL_BY_CODE.get(ev_type)
                if expected_ch is None or expected_ch != ch:
                    raise ValueError(
                        f"{name} table[{idx}]: goa_human evidence code {ev_type!r} requires channel "
                        f"{expected_ch!r}, got {ch!r}"
                    )
                allowed_codes = GO_PHYLOGENETIC_CODES if name == "phylogenetic_iba" else GO_OPEN_CORE_CODES
                if ev_type not in allowed_codes:
                    raise ValueError(f"{name} table[{idx}]: goa_human evidence code {ev_type!r} not allowed in {name}")
                extra_codes = det.get("evidence_codes")
                if extra_codes is not None and (
                    not isinstance(extra_codes, list)
                    or any(not isinstance(c, str) or c not in allowed_codes for c in extra_codes)
                ):
                    raise ValueError(
                        f"{name} table[{idx}]: goa_human source_detail.evidence_codes holds disallowed code in {extra_codes!r}"
                    )
            if src == "jensen_compartments":
                if not isinstance(det, dict):
                    raise ValueError(f"{name} table[{idx}]: jensen_compartments requires source_detail JSON object")
                ch_file = det.get("channel_file")
                if ch_file not in JENSEN_CHANNEL_FILES:
                    raise ValueError(
                        f"{name} table[{idx}]: jensen_compartments channel_file must be in "
                        f"{sorted(JENSEN_CHANNEL_FILES)}, got {ch_file!r}"
                    )
                sdb = det.get("source_db")
                if ch_file == "experiments":
                    if det.get("channel_file") == "experiments":
                        if sdb not in _JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST or ev_type not in _JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST:
                            raise ValueError(
                                f"{name} table[{idx}]: jensen_compartments experiments require HPA allowlist, got {sdb!r}/{ev_type!r}"
                            )
                else:
                    if not isinstance(sdb, str) or sdb not in JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST:
                        raise ValueError(
                            f"{name} table[{idx}]: jensen_compartments knowledge source_db {sdb!r} is not allowlisted"
                        )
                    if not isinstance(ev_type, str) or ev_type not in JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST:
                        raise ValueError(
                            f"{name} table[{idx}]: jensen_compartments knowledge evidence_type {ev_type!r} not allowlisted"
                        )
                    det_ev = det.get("evidence_code")
                    if det_ev != ev_type:
                        raise ValueError(
                            f"{name} table[{idx}]: jensen_compartments knowledge source_detail.evidence_code "
                            f"{det_ev!r} must match evidence_type {ev_type!r}"
                        )
                    det_codes = det.get("evidence_codes")
                    if det_codes is not None and (
                        not isinstance(det_codes, list)
                        or any(not isinstance(c, str) or c not in JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST for c in det_codes)
                    ):
                        raise ValueError(
                            f"{name} table[{idx}]: jensen_compartments knowledge evidence_codes holds disallowed code in {det_codes!r}"
                        )
            if src == "jensen_tissues":
                if name == "backbone_levels":
                    dt = r.get("datatype_id")
                    if dt in JENSEN_TISSUE_EXPERIMENTS_EXCLUDED or dt not in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST:
                        raise ValueError(f"{name} table[{idx}]: jensen_tissues level uses disallowed dataset {dt!r}; refused")
                if isinstance(ev_type, str) and ev_type in JENSEN_TISSUE_EXPERIMENTS_EXCLUDED:
                    raise ValueError(f"{name} table[{idx}]: jensen_tissues uses excluded legacy dataset {ev_type!r}; refused")
                if isinstance(det, dict) and det.get("channel_file") == "experiments":
                    sdb = det.get("source_db")
                    if (
                        ev_type not in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST
                        or (sdb is not None and sdb not in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST)
                    ):
                        raise ValueError(
                            f"{name} table[{idx}]: jensen_tissues experiments require allowlisted source, got {sdb!r}/{ev_type!r}"
                        )
                elif name != "backbone_levels":
                    _validate_jensen_tissues_knowledge(name, idx, det, ev_type)
            for term_col in ("object_id", "tissue_id", "cell_type_id", "biosample_id"):
                tval = r.get(term_col)
                if isinstance(tval, str) and tval.strip() in _JENSEN_ROOT_TERMS:
                    raise ValueError(f"{name} table[{idx}]: {term_col} uses uninformative root term {tval!r}; refused")
            if src == "gtex_v10_eqtl":
                for field, raw_val in r.items():
                    vals = raw_val if isinstance(raw_val, list) else [raw_val]
                    for fval in vals:
                        if isinstance(fval, str) and _DBGAP_OR_INDIVIDUAL_RE.search(fval):
                            raise ValueError(
                                f"{name} table[{idx}]: gtex_v10_eqtl contains prohibited dbGaP/individual token in {field}"
                            )
            if name == "variant_assertions":
                pv = r.get("p_value")
                if pv is not None:
                    if isinstance(pv, bool) or not math.isfinite(float(pv)) or float(pv) < 0.0 or float(pv) > 1.0:
                        raise ValueError(f"{name} table[{idx}]: p_value invalid or out of [0, 1] range: {pv!r}")
                if src == "gwas_catalog":
                    sid_val = r.get("study_id")
                    if not isinstance(sid_val, str) or not re.fullmatch(r"GCST[0-9]+", sid_val, re.IGNORECASE):
                        raise ValueError(f"{name} table[{idx}]: gwas_catalog row missing valid GCST study_id: {sid_val!r}")
            if name == "backbone_assertions" and src == "open_targets":
                if not isinstance(det, dict):
                    raise ValueError(f"{name} table[{idx}]: open_targets row missing JSON object source_detail")
                combines = det.get("combines_datasources")
                if not isinstance(combines, list) or not combines or not all(isinstance(ds, str) for ds in combines):
                    raise ValueError(
                        f"{name} table[{idx}]: open_targets combines_datasources must be a non-empty list[str]"
                    )
                if "open_targets" in combines:
                    raise ValueError(f"{name} table[{idx}]: open_targets combines_datasources cannot reference itself")
                for ds in combines:
                    if ds in VARIANT_ONLY_SOURCES:
                        raise ValueError(f"{name} table[{idx}]: combines_datasources cannot include {ds!r}")
                    require_open_core_source(ds, resolved_sources)

    for num_col in ("score", "value", "beta", "p_value"):
        if num_col in have:
            for idx_n, val in enumerate(table.column(num_col).to_pylist()):
                if val is not None and (isinstance(val, bool) or not math.isfinite(float(val))):
                    raise ValueError(f"{name} table[{idx_n}]: {num_col} is non-finite: {val!r}")
    id_col = BACKBONE_ID_COLUMN[name]
    ids = table.column(id_col).to_pylist()
    if len(ids) != len(set(ids)):
        dup = [k for k, n in collections.Counter(ids).items() if n > 1][:5]
        raise ValueError(f"{name} table: duplicate {id_col} values, e.g. {dup}")
    if "publication_ids" in have:
        bad = [i for i, v in zip(ids, table.column("publication_ids").to_pylist()) if any(p is None for p in v)]
        if bad:
            raise ValueError(f"{name} table: publication_ids holds a null item in rows {bad[:10]}")
    if "source_detail" in have:
        bad = [i for i, d in zip(ids, table.column("source_detail").to_pylist())
               if d is not None and not isinstance(_json_or_none(d), dict)]
        if bad:
            raise ValueError(f"{name} table: source_detail must be absent or a JSON object; rows {bad[:10]}")


def read_backbone_table(
    path: str | Path,
    name: str,
    *,
    require_open_core: bool = True,
    sources_table: dict[str, dict[str, str]] | None = None,
) -> pa.Table:
    if is_forbidden_backbone_filename(path):
        raise ValueError(f"{path}: forbidden backbone filename")
    table = _read_parquet_bytes(read_regular_file(path))
    validate_backbone_table(table, name, require_open_core=require_open_core, sources_table=sources_table)
    return table


def write_backbone_table(
    table: pa.Table,
    path: Path,
    name: str,
    *,
    require_open_core: bool = True,
    sources_table: dict[str, dict[str, str]] | None = None,
    compression: str = "zstd",
) -> None:
    validate_backbone_table(table, name, require_open_core=require_open_core, sources_table=sources_table)
    write_bytes_new(path, _write_parquet_bytes(table, compression=compression))


def deduplicate_assertions(
    rows: list[dict[str, Any]],
    *,
    direct_sources: set[str] | None = None,
    aggregator_sources: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplicate assertions on (subject_id, object_id, relationship_source, original_source).

    When `direct_sources` is provided, rows from `aggregator_sources` (default `{"open_targets",
    "jensen_compartments"}`) whose `(subject_id, object_id)` is already covered by a direct source
    with matching `negated` polarity are suppressed and counted in the returned exclusions list.
    """
    exclusions: list[dict[str, Any]] = []
    agg_set = aggregator_sources if aggregator_sources is not None else {"open_targets", "jensen_compartments"}

    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = collections.OrderedDict()
    for row in rows:
        key = tuple(row[k] for k in DEDUP_KEY_FIELDS)
        grouped.setdefault(key, []).append(row)

    channel_priority = {
        "curated_experimental": 0,
        "high_throughput_experimental": 1,
        "curated_knowledge": 2,
    }
    deduped: list[dict[str, Any]] = []
    dup_examples: list[str] = []
    dup_dropped = 0
    for key, group in grouped.items():
        if len(group) == 1:
            deduped.append(group[0])
            continue
        best = min(group, key=lambda r: channel_priority.get(r.get("evidence_channel") or "", 99))
        first = dict(best)
        merged_pubs = sorted({p for r in group for p in (r.get("publication_ids") or []) if p})
        first["publication_ids"] = merged_pubs
        codes = []
        by_code: dict[str, list[str]] = {}
        for r in group:
            det = _json_or_none(r.get("source_detail") or "") if r.get("source_detail") else None
            if isinstance(det, dict) and det.get("evidence_code"):
                code = det["evidence_code"]
                codes.append(code)
                by_code.setdefault(code, [])
                for p in (r.get("publication_ids") or []):
                    if p and p not in by_code[code]:
                        by_code[code].append(p)
        if len(set(codes)) > 1:
            det0 = _json_or_none(first.get("source_detail") or "") if first.get("source_detail") else {}
            if isinstance(det0, dict):
                det0 = dict(det0)
                det0["evidence_codes"] = sorted(set(codes))
                det0["publications_by_code"] = {k: sorted(v) for k, v in sorted(by_code.items())}
                first["source_detail"] = json.dumps(det0, sort_keys=True)
        n_extra = len(group) - 1
        dup_dropped += n_extra
        if len(dup_examples) < 10:
            dup_examples.append(f"{key[0]}->{key[1]} ({key[2]}, {key[3]}, x{len(group)})")
        deduped.append(first)

    if dup_dropped:
        exclusions.append({
            "table": "backbone_assertions",
            "source": "deduplicate_assertions",
            "reason": "duplicate (subject_id, object_id, relationship_source, original_source) collapsed",
            "count": dup_dropped,
            "examples": dup_examples,
        })

    if not direct_sources:
        return deduped, exclusions

    direct_by_source = {
        (r["original_source"], r["subject_id"], r["object_id"], bool(r.get("negated", False)))
        for r in deduped
        if r["original_source"] in direct_sources and r.get("aggregator") in (None, "", "direct")
    }
    kept: list[dict[str, Any]] = []
    suppressed_by_source: dict[str, list[str]] = collections.defaultdict(list)
    suppressed_counts: collections.Counter[str] = collections.Counter()
    for r in deduped:
        src = r["original_source"]
        neg = bool(r.get("negated", False))
        suppress = False
        if src == "jensen_compartments" and "goa_human" in direct_sources:
            suppress = ("goa_human", r["subject_id"], r["object_id"], neg) in direct_by_source
        elif (
            r.get("aggregator") not in (None, "", "direct")
            and src != "open_targets"
            and src in direct_sources
        ):
            suppress = (src, r["subject_id"], r["object_id"], neg) in direct_by_source
        if suppress:
            suppressed_counts[src] += 1
            if len(suppressed_by_source[src]) < 10:
                suppressed_by_source[src].append(f"{r['subject_id']}->{r['object_id']}")
            continue
        kept.append(r)

    for src in sorted(suppressed_counts):
        exclusions.append({
            "table": "backbone_assertions",
            "source": src,
            "reason": "aggregator row suppressed because direct source covers (subject_id, object_id)",
            "count": suppressed_counts[src],
            "examples": suppressed_by_source[src],
        })
    return kept, exclusions


def load_licence_table(path: str | Path = LICENCE_TABLE) -> dict[str, dict[str, str]]:
    table, _allowed, _forbidden = load_open_core_source_table(path)
    return table


def normalise_curie(raw: str | None) -> str | None:
    """MONDO_0001734 -> MONDO:0001734, UBERON_0000007 -> UBERON:0000007; Ensembl and ChEMBL IDs are unchanged."""
    if raw is None:
        return None
    m = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)_(\w+)", raw)
    return f"{m.group(1)}:{m.group(2)}" if m else raw


def _id(prefix: str, *parts: Any) -> str:
    return prefix + hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()[:20]


class _Licences:
    def __init__(self, table: dict[str, dict[str, str]]):
        self.table = table
        self.unlisted: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)

    def __call__(self, source: str, table_name: str) -> tuple[str, str]:
        row = self.table.get(source)
        if row is None:
            self.unlisted[source][table_name] += 1
            return UNLISTED_LICENCE, "unreviewed"
        return row["licence_as_read"], row["licence_layer"]


_ORIG_REGISTRY_LOAD = Registry.load.__func__


def _reject_nonfinite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant {constant!r} is not allowed")


def _load_raw(raw_dir: Path) -> tuple[dict, dict[str, list[tuple[dict, dict]]]]:
    if raw_dir.is_symlink():
        raise ValueError(f"{raw_dir} is a symlink; refused")
    manifest = json.loads(read_regular_file(raw_dir / "manifest.json"), parse_constant=_reject_nonfinite)
    if not isinstance(manifest, dict):
        raise ValueError(f"{raw_dir / 'manifest.json'} must contain a JSON object")
    by_kind: dict[str, list[tuple[dict, dict]]] = collections.defaultdict(list)
    for req in manifest["requests"]:
        name = req["file"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.json", name) or name.startswith("."):
            raise ValueError(f"manifest names an unsafe file {name!r}")
        data = read_regular_file(raw_dir / name)
        if hashlib.sha256(data).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"{raw_dir / name} does not match the sha256 in the manifest")
        by_kind[req["kind"]].append((req, json.loads(data, parse_constant=_reject_nonfinite)["response"]))
    for kind in ("meta", "associations", "drugs"):
        if not by_kind.get(kind):
            raise ValueError(f"{raw_dir} has no {kind} response")
    for gene in manifest["top_genes"]:
        if not any(r["variables"]["gene"] == gene for r, _ in by_kind["expression"]):
            raise ValueError(f"{raw_dir} has no expression response for top gene {gene}")
    return manifest, by_kind


def _collect_raw_slice_sources(by_kind: Mapping[str, list[tuple[dict, dict]]]) -> set[str]:
    sources: set[str] = {"open_targets", "chembl"}
    for _, doc in by_kind.get("associations", ()):
        for r in doc["data"]["disease"]["associatedTargets"]["rows"]:
            for s in r.get("datasourceScores") or ():
                if isinstance(s.get("id"), str) and s["id"].strip():
                    sources.add(s["id"].strip())
    for _, doc in by_kind.get("drugs", ()):
        for cand in doc["data"]["disease"]["drugAndClinicalCandidates"]["rows"]:
            for rep in cand.get("clinicalReports") or ():
                prov = normalise_ot_drug_provider(rep.get("provider"))
                if prov:
                    sources.add(prov)
    for req, doc in by_kind.get("evidence", ()):
        ds = (req.get("variables") or {}).get("ds")
        if isinstance(ds, str) and ds.strip():
            sources.add(ds.strip())
        for e in doc["data"]["disease"]["evidences"]["rows"]:
            if isinstance(e.get("datasourceId"), str) and e["datasourceId"].strip():
                sources.add(e["datasourceId"].strip())
    for _, doc in by_kind.get("expression", ()):
        for x in doc["data"]["target"]["baselineExpression"]["rows"]:
            if isinstance(x.get("datasourceId"), str) and x["datasourceId"].strip():
                sources.add(x["datasourceId"].strip())
    return sources


def validate_disallowed_sources(
    disallowed_sources: Iterable[str] | None,
    licence_table: Mapping[str, Any],
    *,
    extra_sources: Iterable[str] = (),
) -> set[str]:
    """Validate disallowed/excluded source names against known Open Targets sources and return lowercased set."""
    if disallowed_sources is None:
        return set()
    known_lower = {str(k).strip().lower() for k in licence_table if str(k).strip()}
    known_lower.update(str(s).strip().lower() for s in extra_sources if str(s).strip())
    disallowed_lower: set[str] = set()
    unknown: list[str] = []
    for raw in disallowed_sources:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"disallowed_sources entries must be non-empty strings, got {raw!r}")
        clean = raw.strip()
        low = clean.lower()
        if low not in known_lower:
            unknown.append(clean)
        else:
            disallowed_lower.add(low)
    if unknown:
        raise ValueError(
            f"unknown source(s) in disallowed_sources / --exclude-sources: {', '.join(sorted(set(unknown)))}"
        )
    return disallowed_lower


def _resolve_drug_crosswalk(
    registry: Any | None,
    chembl_to_chebi: Mapping[str, str] | str | Path | None,
) -> dict[str, str]:
    base: dict[str, str] = {}
    root: Path | None = None
    reg_for_validation: Any | None = registry
    patched_reg: Any | None = None
    if registry is not None:
        if not hasattr(registry, "chembl_to_chebi_map"):
            raise TypeError(f"registry must expose chembl_to_chebi_map(), got {type(registry).__name__}")
        base = dict(registry.chembl_to_chebi_map())
    else:
        if Registry.load.__func__ is not _ORIG_REGISTRY_LOAD:
            patched_reg = Registry.load()
            base = dict(patched_reg.chembl_to_chebi_map())
            reg_for_validation = patched_reg
        else:
            try:
                root = find_repo_root(Path(__file__).resolve())
            except FileNotFoundError:
                base = {}
            else:
                base = load_chembl_to_chebi_from_registry_dir(repo_root=root)

    try:
        if chembl_to_chebi is not None:
            if isinstance(chembl_to_chebi, (str, Path)):
                explicit = load_chembl_to_chebi_crosswalk(chembl_to_chebi)
            elif isinstance(chembl_to_chebi, Mapping):
                explicit = {}
                for raw_k, raw_v in chembl_to_chebi.items():
                    chembl = normalise_chembl_id(raw_k)
                    if not chembl or not CHEMBL_ID_RE.fullmatch(chembl):
                        raise ValueError(f"invalid ChEMBL ID in chembl_to_chebi: {raw_k!r}")
                    chebi = normalise_chebi_id(raw_v)
                    if not chebi:
                        raise ValueError(f"invalid ChEBI ID in chembl_to_chebi for {chembl}: {raw_v!r}")
                    prev = explicit.get(chembl)
                    if prev is not None and prev != chebi:
                        raise ValueError(f"conflicting ChEBI mappings for {chembl}: {prev!r} vs {chebi!r}")
                    if prev is not None:
                        raise ValueError(f"duplicate ChEMBL ID {chembl!r} in chembl_to_chebi")
                    explicit[chembl] = chebi
            else:
                raise TypeError(f"chembl_to_chebi must be a mapping or file path, got {type(chembl_to_chebi).__name__}")
            for chembl, chebi in explicit.items():
                prev = base.get(chembl)
                if prev is not None and prev != chebi:
                    raise ValueError(
                        f"conflicting ChEMBL->ChEBI mappings for {chembl}: {prev!r} vs {chebi!r}"
                    )
                base[chembl] = chebi
            validate_chemical_chebi_ids(
                explicit.values(),
                registry=reg_for_validation,
                repo_root=root,
            )
    finally:
        if patched_reg is not None:
            patched_reg.close()
    return base


def _extract_drug_id(drug: dict[str, Any], idx: int) -> tuple[str, str]:
    if "id" in drug:
        raw_id = drug["id"]
    elif "chemblId" in drug:
        raw_id = drug["chemblId"]
    elif "moleculeId" in drug:
        raw_id = drug["moleculeId"]
    else:
        raise ValueError(f"drugAndClinicalCandidates.rows[{idx}].drug missing id/chemblId/moleculeId")
    if not isinstance(raw_id, str) or not raw_id or raw_id != raw_id.strip():
        raise ValueError(f"drugAndClinicalCandidates.rows[{idx}].drug has invalid id {raw_id!r}")
    norm_id = normalise_chembl_id(raw_id)
    if not norm_id:
        raise ValueError(f"drugAndClinicalCandidates.rows[{idx}].drug has empty id {raw_id!r}")
    return raw_id, norm_id


def build_open_targets_tables(
    raw_dir: str | Path,
    out_dir: str | Path,
    licence_table: str | Path = LICENCE_TABLE,
    *,
    registry: Any | None = None,
    chembl_to_chebi: Mapping[str, str] | str | Path | None = None,
    disallowed_sources: Iterable[str] | None = None,
    release_override: str | None = None,
) -> dict[str, Any]:
    """Turn one fetched slice into assertions/evidence/levels Parquet tables; return and write a summary."""
    raw = Path(raw_dir)
    manifest, by_kind = _load_raw(raw)
    raw_release = manifest["release"]
    if not isinstance(raw_release, str) or not raw_release.strip():
        raise ValueError(f"{raw / 'manifest.json'}: missing valid release string")
    meta_req, meta_resp = by_kind["meta"][0]
    meta_rel = extract_ot_meta_release(meta_resp, label=f"{raw / meta_req['file']}")
    norm_raw_match = re.fullmatch(r"([0-9]{4}|[0-9]{2})[.-]([0-9]{1,2})(?:\.([0-9]+))?", raw_release.strip())
    if not norm_raw_match:
        raise ValueError(f"{raw / 'manifest.json'}: invalid release string {raw_release!r}")
    norm_raw_rel = (
        f"{norm_raw_match.group(1)}.{norm_raw_match.group(2).zfill(2)}"
        + (f".{norm_raw_match.group(3)}" if norm_raw_match.group(3) else "")
    )
    validate_quarterly_release(norm_raw_rel)
    if not releases_equivalent(norm_raw_rel, meta_rel):
        raise ValueError(
            f"{raw}: manifest release {raw_release!r} does not match meta.json dataVersion {meta_rel!r}"
        )
    if release_override is not None:
        clean_release = validate_quarterly_release(release_override)
        if not releases_equivalent(clean_release, raw_release):
            raise ValueError(
                f"release mismatch: requested release {clean_release!r} != raw manifest release {raw_release!r}"
            )
        release = clean_release
    else:
        release = raw_release

    drug_crosswalk = _resolve_drug_crosswalk(registry, chembl_to_chebi)
    lic_table = load_licence_table(licence_table)
    disallowed_lower = validate_disallowed_sources(
        disallowed_sources,
        lic_table,
        extra_sources=_collect_raw_slice_sources(by_kind),
    )

    out = prepare_out_dir(out_dir, ["assertions.parquet", "evidence.parquet", "levels.parquet",
                                    "build_summary.json", "exclusions.csv"])
    lic = _Licences(lic_table)
    disease_id = normalise_curie(manifest["disease_id"])
    exclusions: list[dict[str, Any]] = []
    disallowed_counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
    disallowed_examples: dict[tuple[str, str, str], list[str]] = collections.defaultdict(list)
    excluded_by_disallowed_source: collections.Counter[str] = collections.Counter()

    def record_disallowed(table: str, source: str, reason: str, example: str) -> None:
        key = (table, source, reason)
        disallowed_counts[key] += 1
        excluded_by_disallowed_source[source] += 1
        if len(disallowed_examples[key]) < 10:
            disallowed_examples[key].append(example)

    def exclude(table: str, reason: str, items: list[str], count: int | None = None, *, source: str = AGGREGATOR) -> None:
        if items:
            exclusions.append({"table": table, "source": source, "reason": reason, "count": len(items) if count is None else count,
                               "examples": items[:10]})

    def assertion(**kw: Any) -> dict[str, Any]:
        row = {name: None for name in SCHEMAS["assertions"].names}
        row.update({"aggregator": AGGREGATOR, "release": release, "source_tier": "T0", "publication_ids": [], **kw})
        row["assertion_id"] = _id("ot-a-", release, row["original_source"], row["subject_id"],
                                  row["relationship_source"], row["object_id"], row["source_detail"])
        return row

    evidence_docs = by_kind.get("evidence", [])
    datatype_of: dict[str, str] = {}
    for _, doc in evidence_docs:
        for e in doc["data"]["disease"]["evidences"]["rows"]:
            datatype_of.setdefault(e["datasourceId"], e["datatypeId"])

    assoc_pages = [doc["data"]["disease"] for _, doc in by_kind["associations"]]
    disease_name = assoc_pages[0]["name"]
    assoc_rows = [r for page in assoc_pages for r in page["associatedTargets"]["rows"]]
    if len(assoc_rows) != assoc_pages[0]["associatedTargets"]["count"]:
        raise ValueError(f"associations: {len(assoc_rows)} rows for count {assoc_pages[0]['associatedTargets']['count']}")
    if len({r["target"]["id"] for r in assoc_rows}) != len(assoc_rows):
        raise ValueError("associations: a target appears twice")

    assertions: list[dict[str, Any]] = []
    source_assertion: dict[tuple[str, str], str] = {}
    gene_names: dict[str, str] = {}
    n_datatype_scores = 0
    for r in assoc_rows:
        gene, symbol = r["target"]["id"], r["target"]["approvedSymbol"]
        gene_names[gene] = symbol
        if not isinstance(r.get("datasourceScores"), list) or not r["datasourceScores"]:
            raise ValueError(f"associations: target {gene} ({symbol}) has empty datasourceScores")
        common = dict(subject_id=gene, subject_type="gene", subject_name=symbol,
                      object_id=disease_id, object_type="disease", object_name=disease_name)
        layers = []
        kept_sources: list[str] = []
        dropped_disallowed_inputs: list[str] = []
        for s in r["datasourceScores"]:
            sid = s["id"]
            if sid.lower() in disallowed_lower:
                record_disallowed("assertions", sid, f"disallowed source {sid!r} excluded", f"{gene} ({symbol})")
                dropped_disallowed_inputs.append(sid)
                continue
            licence, layer = lic(sid, "assertions")
            layers.append(layer)
            kept_sources.append(sid)
            row = assertion(**common, relationship_source="associatedTargets.datasourceScores",
                            original_source=sid, score=float(s["score"]), evidence_type=datatype_of.get(sid),
                            licence=licence, licence_layer=layer)
            source_assertion[(gene, sid)] = row["assertion_id"]
            assertions.append(row)
        sources = sorted(kept_sources)
        if "open_targets" in disallowed_lower:
            record_disallowed("assertions", "open_targets", "disallowed source 'open_targets' excluded", f"{gene} ({symbol})")
        elif dropped_disallowed_inputs:
            record_disallowed(
                "assertions",
                "open_targets",
                f"overall score excluded because input source(s) {sorted(set(dropped_disallowed_inputs))} are disallowed",
                f"{gene} ({symbol})",
            )
        elif sources:
            assertions.append(assertion(
                **common, relationship_source="associatedTargets.score", original_source="open_targets",
                score=float(r["score"]), evidence_type="overall",
                source_detail=json.dumps({"combines_datasources": sources}),
                licence=(
                    "Open Targets overall association score, released by Open Targets under CC0 1.0. "
                    "Computed from all Open Targets sources, including some whose own terms differ."
                ),
                licence_layer=strictest(layers),
            ))
        n_datatype_scores += len(r["datatypeScores"])
    exclude("assertions", "association datatype scores not imported (aggregates of the per-source rows)",
            ["datatypeScores of every associated target"] if n_datatype_scores else [], count=n_datatype_scores)

    drug_doc = by_kind["drugs"][0][1]["data"]["disease"]["drugAndClinicalCandidates"]
    no_target, no_report = [], []
    drug_id_mapping: dict[str, str] = {}
    seen_drug_ids: set[str] = set()
    for idx, cand in enumerate(drug_doc["rows"]):
        drug = cand["drug"]
        raw_drug_id, chembl_id = _extract_drug_id(drug, idx)
        chebi_id = drug_crosswalk.get(chembl_id) if CHEMBL_ID_RE.fullmatch(chembl_id) else None
        canonical_drug_id = chebi_id or chembl_id
        mapped_provenance = {"source_id": chembl_id} if (chebi_id is not None or raw_drug_id != canonical_drug_id) else {}
        candidate_emitted = False

        dcommon = dict(subject_id=canonical_drug_id, subject_type="drug", subject_name=drug["name"])
        by_provider: dict[str, list[dict]] = collections.defaultdict(list)
        for rep in cand["clinicalReports"]:
            by_provider[normalise_ot_drug_provider(rep.get("provider"))].append(rep)
        if not by_provider:
            no_report.append(canonical_drug_id)
        for provider, reps in sorted(by_provider.items()):
            if provider.lower() in disallowed_lower:
                record_disallowed(
                    "assertions",
                    provider,
                    f"disallowed source {provider!r} excluded",
                    f"{canonical_drug_id} ({chembl_id})",
                )
                continue
            licence, layer = lic(provider, "assertions")
            detail: dict[str, Any] = {
                "clinicalStages": sorted({r["clinicalStage"] for r in reps}),
                "reportIds": sorted(r["id"] for r in reps),
                "reportSources": sorted({r["source"] for r in reps}),
                **mapped_provenance,
            }
            assertions.append(assertion(
                **dcommon, object_id=disease_id, object_type="disease", object_name=disease_name,
                relationship_source="drugAndClinicalCandidates.clinicalReports", original_source=provider,
                evidence_type="clinical", source_detail=json.dumps(detail), licence=licence, licence_layer=layer,
            ))
            candidate_emitted = True
        moa_rows = (drug.get("mechanismsOfAction") or {}).get("rows") or []
        if not any(m["targets"] for m in moa_rows):
            no_target.append(f"{canonical_drug_id} {drug['name']}")
        for m in moa_rows:
            if "chembl" in disallowed_lower:
                for t in m["targets"]:
                    record_disallowed(
                        "assertions",
                        "chembl",
                        "disallowed source 'chembl' excluded",
                        f"{canonical_drug_id} ({chembl_id}) -> {t['id']}",
                    )
                continue
            pmids = sorted({i for ref in (m["references"] or []) if ref["source"] == "PubMed" for i in ref["ids"] if i})
            licence, layer = lic("chembl", "assertions")
            moa_detail = {
                "mechanismOfAction": m["mechanismOfAction"],
                "actionType": m["actionType"],
                **mapped_provenance,
            }
            for t in m["targets"]:
                gene_names.setdefault(t["id"], t["approvedSymbol"])
                assertions.append(assertion(
                    **dcommon, object_id=t["id"], object_type="gene", object_name=t["approvedSymbol"],
                    relationship_source=m["actionType"] or "mechanismOfAction", original_source="chembl",
                    evidence_type="mechanism_of_action", publication_ids=pmids,
                    source_detail=json.dumps(moa_detail),
                    licence=licence, licence_layer=layer,
                ))
                candidate_emitted = True
        if candidate_emitted:
            seen_drug_ids.add(canonical_drug_id)
            if chebi_id is not None:
                drug_id_mapping[chembl_id] = chebi_id
    mapped_drug_ids = seen_drug_ids & set(drug_id_mapping.values())
    unmapped_drug_ids = seen_drug_ids - mapped_drug_ids
    exclude("assertions", "drug candidate has no mechanism-of-action target, so no drug-to-gene row", no_target)
    exclude("assertions", "drug candidate has no clinical report, so no drug-to-disease row", no_report)

    evidence: list[dict[str, Any]] = []
    empty_pmids = []
    for req, doc in evidence_docs:
        gene, ds = req["variables"]["gene"], req["variables"]["ds"]
        ev = doc["data"]["disease"]["evidences"]
        if ds.lower() in disallowed_lower:
            for e in ev["rows"]:
                record_disallowed(
                    "evidence",
                    ds,
                    f"disallowed source {ds!r} excluded",
                    f"{gene}/{ds}:{e['id']}",
                )
            continue
        if (gene, ds) not in source_assertion:
            raise ValueError(f"evidence for {gene}/{ds} has no matching association row")
        licence, layer = lic(ds, "evidence")
        for e in ev["rows"]:
            if e["datasourceId"] != ds:
                raise ValueError(f"evidence {e['id']} is from {e['datasourceId']}, requested {ds}")
            lit = e["literature"] or []
            if any(not p for p in lit):
                empty_pmids.append(e["id"])
            evidence.append({
                "evidence_id": e["id"], "assertion_id": source_assertion[(gene, ds)], "target_id": gene,
                "disease_id": disease_id, "evidence_disease_id": normalise_curie(e["diseaseFromSourceMappedId"]),
                "datasource_id": ds, "datatype_id": e["datatypeId"],
                "score": None if e["score"] is None else float(e["score"]),
                "publication_ids": [p for p in lit if p], "study_id": e["studyId"], "confidence": e["confidence"],
                "n_total_for_source": int(ev["count"]), "n_sampled_for_source": len(ev["rows"]),
                "release": release, "source_tier": "T0", "licence": licence, "licence_layer": layer,
            })
    exclude("evidence", "empty publication ID strings removed from these records", empty_pmids)

    levels: list[dict[str, Any]] = []
    no_median, no_ontology_id = [], 0
    expr_by_gene: dict[str, list[tuple[str, dict]]] = collections.defaultdict(list)
    for req, doc in by_kind.get("expression", []):
        expr_by_gene[req["variables"]["gene"]].append((req["file"], doc["data"]["target"]))
    for gene, pages in expr_by_gene.items():
        rows = [(f, i, row) for f, t in pages for i, row in enumerate(t["baselineExpression"]["rows"])]
        if len(rows) != pages[0][1]["baselineExpression"]["count"]:
            raise ValueError(f"expression {gene}: {len(rows)} rows for count {pages[0][1]['baselineExpression']['count']}")
        symbol = pages[0][1]["approvedSymbol"]
        for f, i, x in rows:
            ds_id = x["datasourceId"]
            if ds_id.lower() in disallowed_lower:
                record_disallowed("levels", ds_id, f"disallowed source {ds_id!r} excluded", f"{gene} {ds_id}")
                continue
            if x["median"] is None:
                no_median.append(f"{gene} {ds_id} {x['tissueBiosampleFromSource']}")
                continue
            tissue, cell = x["tissueBiosample"] or {}, x["celltypeBiosample"] or {}
            if not tissue and not cell:
                no_ontology_id += 1
            licence, layer = lic(ds_id, "levels")
            levels.append({
                "level_id": _id("ot-l-", release, f, i), "feature_id": gene, "feature_name": symbol,
                "tissue_id": normalise_curie(tissue.get("biosampleId")), "tissue_name": tissue.get("biosampleName"),
                "tissue_from_source": x["tissueBiosampleFromSource"],
                "cell_type_id": normalise_curie(cell.get("biosampleId")), "cell_type_name": cell.get("biosampleName"),
                "cell_type_from_source": x["celltypeBiosampleFromSource"],
                "value": float(x["median"]), "statistic": "median", "unit": x["unit"], "datatype_id": x["datatypeId"],
                "original_source": ds_id, "aggregator": AGGREGATOR, "release": release,
                "source_tier": "T0", "licence": licence, "licence_layer": layer,
            })
    exclude("levels", "expression row has no median value", no_median)
    for (tbl, _src, reason), cnt in sorted(disallowed_counts.items()):
        exclusions.append({
            "table": tbl,
            "source": _src,
            "reason": reason,
            "count": cnt,
            "examples": disallowed_examples[(tbl, _src, reason)],
        })

    tables = {
        "assertions": pa.Table.from_pylist(assertions, schema=SCHEMAS["assertions"]),
        "evidence": pa.Table.from_pylist(evidence, schema=SCHEMAS["evidence"]),
        "levels": pa.Table.from_pylist(levels, schema=SCHEMAS["levels"]),
    }
    for name, table in tables.items():
        validate_table(table, name)
    for name, table in tables.items():
        write_table(table, out / f"{name}.parquet", name)

    unreviewed: dict[str, dict[str, int]] = collections.defaultdict(dict)
    for name, table in tables.items():
        src_col = "datasource_id" if name == "evidence" else "original_source"
        for src, layer in zip(table.column(src_col).to_pylist(), table.column("licence_layer").to_pylist()):
            if layer == "unreviewed" and src != "open_targets":
                unreviewed[src][name] = unreviewed[src].get(name, 0) + 1
    summary = {
        "raw_dir": str(raw),
        "disease_id": disease_id,
        "release": release,
        "api_version": manifest["api_version"],
        "rows": {n: t.num_rows for n, t in tables.items()},
        "bytes": {n: (out / f"{n}.parquet").stat().st_size for n in tables},
        "rows_by_layer": {n: dict(collections.Counter(t.column("licence_layer").to_pylist())) for n, t in tables.items()},
        "unreviewed_sources": {k: unreviewed[k] for k in sorted(unreviewed)},
        "open_targets_overall_rows_by_layer": dict(collections.Counter(
            r["licence_layer"] for r in assertions if r["original_source"] == "open_targets")),
        "sources_not_in_licence_table": {k: dict(v) for k, v in sorted(lic.unlisted.items())},
        "excluded_disallowed_sources": {k: excluded_by_disallowed_source[k] for k in sorted(excluded_by_disallowed_source)},
        "drugs_total": len(seen_drug_ids),
        "drugs_mapped_to_chebi": len(mapped_drug_ids),
        "drugs_unmapped_kept_as_chembl": len(unmapped_drug_ids),
        "drug_id_mapping": {k: drug_id_mapping[k] for k in sorted(drug_id_mapping)},
        "levels_without_tissue_or_cell_type_id": no_ontology_id,
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode())
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["table", "reason", "count", "examples"])
    for e in exclusions:
        w.writerow([e["table"], e["reason"], e["count"], "; ".join(e["examples"])])
    write_bytes_new(out / "exclusions.csv", buf.getvalue().encode())
    return summary
