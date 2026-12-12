"""Disease view: paper claims connected to the imported backbone by rule, plus rows derived from those claims.

Nothing is stored per claim. When the view is built, a claim links to a gene-to-disease assertion for disease D in one
edges view when (a) its subject is a perturbation of a gene G, (b) G is the assertion's gene or a human ortholog of G in
the registry, and (c) its context records D as `disease_state`. A claim whose object is a gene whose human gene is
associated with D, under the same condition (c), gets a separately typed object link. Every link is `proposed` and
every claim `unverified`, since no claim status field exists yet.

Only claims with a subject link (a perturbation that models D through a disease gene) yield "D affects <tissue or cell
type>" rows and regulation rows. Claims that record D but do not link are listed with the reason.

Disease matching uses exact MONDO IDs, unambiguous exact MONDO names, curated seed synonyms, MONDO EXACT
synonyms (never MONDO RELATED/BROAD/NARROW synonyms and never uncurated bare short all-caps abbreviations), or
descendant MONDO terms whose ``is_a`` ancestors in the registry include D. Links resolved only from a free-text
``disease_state`` label carry ``disease_match: "resolved_label"``, and links matched through a descendant disease
carry ``disease_match: "parent_match"`` rather than ``"exact_id"``; both are counted separately from exact-ID
direct links in site export counts. Non-disease states (such as ``healthy``, ``control``, ``baseline``, ``wild-type``,
``normal``, ``uninfected``, ``non-diseased``) never link to any disease.

A version 0.2 entry is read through ``a4b.normaliser``, in the normal form of each claim. Its context records D when
its ``disease_state`` is D or its model's ``models_disease`` holds D. A disease recorded only on the model yields a
tissue or cell type row when the model was delivered in the germline or systemically, and is listed with the reason
otherwise. An association whose two things may be written in either order is read with its perturbation, when one
end alone is a perturbation, as the subject, so it links through the perturbed gene whichever way it was written. An
end that is a perturbation never links as the gene measured. Version 0.2 claims that share a key, a predicate and a
direction form one regulation row.

A version 0.2 claim with no perturbation at either end that states, in its normal form, a difference between groups,
an association (a survival association included) or an occurrence is an observation. When its context records D, it
links with the type ``observed_in_disease`` through each end that is a gene, RNA or protein with a registry gene ID,
to the assertions on that gene or its human orthologs. It carries its direction and significance as normalised, and
never yields a tissue, cell type or regulation row, which come from perturbations only. Claims whose context records
no disease are listed with the reason.

Claims whose context records no disease at all (``disease_state`` absent or a non-disease state such as ``healthy``, and
``models_disease`` empty, and whose object does not name another disease) and whose perturbed gene (or its human
ortholog) matches an associated disease gene with at least one curated genetic source with a positive score
(``score > 0``) in the layer being viewed (``CURATED_GENETIC_SOURCES``; animal-phenotype, text-mining, and zero-score
rows do not qualify) are shown separately under the weaker grade ``gene_only_weaker`` (never mixed into ``links``,
``n_claims_linked``, ``n_claims_linked_resolved_label``, or derived tissue, cell-type, or regulation rows, never
linking a different disease or non-perturbation subject, and checked by the same licence-layer guard).

When ``vectors_dir`` is passed, recomputed contrast vectors and their required ``receipt.json`` are loaded to attach
verdicts under associated genes for both direct and ``gene_only_weaker`` claims.

Normalization uncertainty vs caution flags: only ``model_status == "estimable_normalization_uncertain"`` or
``normalization_flag in {"large_one_way_shift", "no_defensible_method"}`` triggers ``normalisation flagged uncertain``
(yielding ``not testable``). ``totals_differ_between_arms`` (e.g., ``+0.722`` log2 in GSE229552 on
``declared_scale: normalized_counts``) is treated as a visible caution flag rather than ``normalisation flagged
uncertain``, because the counts are already DESeq2 median-of-ratios normalised and equal-totals library-size
sensitivity changes no verdict label.
"""

from __future__ import annotations

import collections
from collections.abc import Mapping
import json
import math
from pathlib import Path
import re
from typing import Any

from a4b.claim_identity import (
    build_two_paper_edges,
    dataset_ids_seen,
    format_recomputed_support_summary,
    format_two_paper_independence_rule,
    format_two_paper_shared_authors,
)
from a4b.compiler import disease_query, normal_claim_rows  # must precede pyarrow
from a4b.data_tables import stage1_claim_evidence_for_dirs
from a4b.imports import LAYERS, STRICTNESS, normalise_curie, strictest
from a4b.normaliser import MODEL_WIDE_DELIVERY, check_unique_paper_ids, entry_version, read_entry, report, view_entry
from a4b.registry import Registry, find_repo_root, is_non_disease_state_label
from a4b.schema_v02 import GENE_KINDS, MIGRATION_MARKER, fixed_list, qualified_id
from a4b.verification import DEFAULT_VERIFICATION_STATUS, resolve_papers_verification_statuses
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

CLAIM_LAYER = "open_core"
CLAIM_VERIFICATION = "unverified"
LINK_STATUS = "proposed"
HUMAN = "NCBITaxon:9606"
DISEASE_MATCH = "exact_id"
DISEASE_MATCH_ALIAS = "resolved_label"
DISEASE_MATCH_PARENT = "parent_match"
_DISEASE_MATCH_PRECEDENCE = {
    DISEASE_MATCH: 0,
    DISEASE_MATCH_ALIAS: 1,
    DISEASE_MATCH_PARENT: 2,
}
DISEASE_CONTEXT_LINK_TYPE = "disease_context"
DISEASE_CONTEXT_GRADE = "disease_state_context"
NO_EFFECT = "studied, no effect found"
GENE_ORDER_BASIS = ("highest score from a single data source in this view (the Open Targets overall score, an aggregate, "
                    "is not used for the order)")
AGGREGATE_SOURCE = "open_targets"
CLAIM_MARKS = ("claim_type", "asserted_strength", "author_certainty")
DISEASE_MATCHING = ("exact MONDO ID, unambiguous exact MONDO/seed disease synonym (resolved_label), or a descendant "
                    "MONDO disease whose is_a ancestors include the disease (parent_match)")
TISSUE_TARGETING = ("not recorded: no structured field says whether the perturbation was confined to this tissue or "
                    "cell type by the experimenter")
PRIMARY_MODEL = "m1_replicate_adjusted"
MODEL_IDS = ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted")
# Only large_one_way_shift / no_defensible_method trigger "normalisation flagged uncertain" -> not testable.
# totals_differ_between_arms (normalized_counts) and methods_disagree are surfaced as caution flags.
UNCERTAIN_NORM_FLAGS = frozenset({"large_one_way_shift", "no_defensible_method"})
WARNING_NORM_FLAGS = frozenset({"totals_differ_between_arms", "methods_disagree", "large_one_way_shift", "no_defensible_method"})
LOW_POWER_MAX_N = 3
BONFERRONI_FAMILY_ALPHA = 0.05
ALPHA_SOURCES = frozenset({"preregistered", "caller_specified", "link_count"})
PREREGISTERED_N_TESTS_BY_CONTRAST: dict[str, int] = {
    "GSE229552.tsc2_mut_vs_wt_nsc": 3,
}
GENE_ONLY_GRADE = "gene_only_weaker"
OBSERVED = "observed_in_disease"
NO_DISEASE = ("the claim's context records no disease (its disease_state is healthy or not given, and no model of it "
              "records models_disease)")
NOT_A_DISEASE = ("healthy", MIGRATION_MARKER)
NO_GENE_OBSERVED = "an observation with no gene, RNA or protein that has a registry gene ID at either end"
# Curated germline genetic gene-disease sources that qualify a gene for the weaker gene_only_weaker attachment
# in the layer being viewed; animal phenotypes (impc), text mining (europepmc), expression, drugs, and somatic-only
# scores do not qualify.
CURATED_GENETIC_SOURCES = frozenset({
    "clingen",
    "eva",
    "gene2phenotype",
    "genomics_england",
    "orphanet",
    "uniprot_literature",
    "uniprot_variants",
})
CONTRAST_TAG_RE = re.compile(r"\[([A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+)\]|^([A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+):")
SEX_CONFOUND_FLAG_RE = re.compile(
    r"confounded_with_contrast\s*\(\s*sex\s+(?:is\s+100%|appears)\s+confounded\s+with\s+([^;)]+)",
    re.IGNORECASE,
)
SEX_CONFOUND_BODY_RE = re.compile(r"confounded_with_contrast\s*\(([^)]+)\)", re.IGNORECASE)
SEX_LEFT_OUT_RE = re.compile(
    r"(\d+\s+of\s+\d+)\s+case and reference samples have no known sex and were left out",
    re.IGNORECASE,
)
SEX_SOFTEN_RE = re.compile(r"\bsex is 100% confounded with\b", re.IGNORECASE)
EXTREME_RANK_RE = re.compile(
    r"\b(?:most(?:\s+\w+){0,2}\s+(?:down|up)[- ]?regulated|among\s+the\s+(?:top|most)|one\s+of\s+the\s+(?:top|most))\b",
    re.IGNORECASE,
)


def load_entries(papers_root: str | Path, reg: Registry | None = None) -> list[dict[str, Any]]:
    """Every paper entry under papers_root, each file checked against its schema; raise on any missing or invalid
    file, on an unsupported schema_version, and on a paper_id carried by two entry folders."""
    root = Path(papers_root)
    paper_files = sorted(root.rglob("paper.yaml"))
    if not paper_files:
        raise FileNotFoundError(f"no paper.yaml under {root}")
    repo = find_repo_root()
    entries = []
    for p in paper_files:
        entry_version(p.parent)
        entries.append(view_entry(p.parent, reg, repo))
    check_unique_paper_ids([e["paper_id"] for e in entries], root)
    return entries


def gene_matches(reg: Registry, gene_id: str) -> dict[str, dict[str, Any]]:
    """Genes an assertion may name for a claim about gene_id, with how each matched: the gene itself, and for a
    non-human gene its human orthologs, one record per target (a record with a relation type wins over a seed record
    without one). Orthologs are not chained. A low-confidence ortholog says so in its grade."""
    same = {gene_id: {"gene_match": "same_gene", "grade": "same_gene"}}
    if reg.get(gene_id).get("taxon") == HUMAN:
        return same
    best: dict[str, dict[str, Any]] = {}
    for r in reg.orthologs_of(gene_id):
        target = reg.get(r["target"])
        if r["predicate"] != "ortholog_of" or target is None or target.get("taxon") != HUMAN:
            continue
        if r["target"] not in best or best[r["target"]].get("relation_type") is None:
            best[r["target"]] = r
    return same | {h: {"gene_match": "ortholog",
                       "grade": f"ortholog_{r.get('relation_type') or 'type_not_given'}"
                                + ("_low_confidence" if r.get("is_high_confidence") is False else ""),
                "relation_type": r.get("relation_type"), "cardinality": r.get("cardinality"),
                "is_high_confidence": r.get("is_high_confidence"), "goc_score": r.get("goc_score"),
                "ortholog_source": r["source"], "ortholog_release": r.get("release")}
            for h, r in sorted(best.items())}


def _gene_term(reg: Registry, term_id: Any) -> dict[str, Any] | None:
    return reg.get(term_id) if isinstance(term_id, str) and reg.exists(term_id, {"gene"}) else None


def _resolved(reg: Registry, value: Any, kind: str) -> bool:
    return isinstance(value, str) and reg.exists(value, {kind})


def _text_or_none(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _loosest(layers) -> str:
    return min(layers, key=STRICTNESS.index)


def _float_or_none(val: Any) -> float | None:
    if val is None or pd.isna(val):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _int_or_none(val: Any) -> int | None:
    if val is None or pd.isna(val):
        return None
    return int(val)


def _resolve_context_disease_state(
    state: Any,
    reg: Registry | None,
    cache: dict[str, tuple[str | None, str | None, str | None]] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve context.disease_state to (mondo_id, match_kind, raw_label) or (None, None, None).

    Negative-control labels (healthy, normal, control, baseline, wild-type, none, uninfected, non-diseased, etc.)
    always return (None, None, None). Unresolved free-text labels match only via unambiguous exact MONDO name,
    curated seed synonym, or MONDO EXACT synonym resolution (never RELATED synonyms or bare short abbreviations).
    """
    if not isinstance(state, str) or is_non_disease_state_label(state):
        return None, None, None
    if cache is not None and state in cache:
        return cache[state]
    result = _resolve_context_disease_state_uncached(state, reg)
    if cache is not None:
        cache[state] = result
    return result


def _resolve_context_disease_state_uncached(
    state: str, reg: Registry | None
) -> tuple[str | None, str | None, str | None]:
    text = state.strip()
    if text.startswith("UNRESOLVED:"):
        raw_label = text[len("UNRESOLVED:"):].strip()
        if is_non_disease_state_label(raw_label) or reg is None:
            return None, None, None
        term = reg.resolve_disease_label(raw_label)
        if term is not None:
            return term["id"], DISEASE_MATCH_ALIAS, raw_label
        return None, None, None
    norm = normalise_curie(text)
    if reg is not None and reg.exists(norm, {"disease"}):
        return norm, DISEASE_MATCH, None
    if reg is not None:
        term = reg.resolve_disease_label(text)
        if term is not None:
            return term["id"], DISEASE_MATCH_ALIAS, text
    return None, None, None


def _diseases_recorded(
    ctx: dict[str, Any],
    reg: Registry | None = None,
    cache: dict[str, tuple[str | None, str | None, str | None]] | None = None,
) -> list[Any]:
    """The diseases a context records, each once. Healthy, control, baseline and non-diseased states are excluded."""
    out: list[Any] = []
    state = ctx.get("disease_state")
    if isinstance(state, str):
        if not is_non_disease_state_label(state):
            resolved_id, match_kind, _ = _resolve_context_disease_state(state, reg, cache)
            out.append(resolved_id if (resolved_id and match_kind == DISEASE_MATCH_ALIAS) else state)
    elif state and state not in NOT_A_DISEASE:
        out.append(state)
    for v in ctx.get("models_disease", ()):
        if v and v not in NOT_A_DISEASE and not (isinstance(v, str) and is_non_disease_state_label(v)):
            out.append(v)
    return list(dict.fromkeys(out))


def _records(values: list[Any], disease: str) -> bool:
    return any(isinstance(v, str) and normalise_curie(v) == disease for v in values)


def _disease_ancestor_ids(
    reg: Registry | None,
    disease_id: str,
    cache: dict[str, frozenset[str]],
) -> frozenset[str]:
    if reg is None:
        return frozenset()
    cached = cache.get(disease_id)
    if cached is not None:
        return cached
    anc = frozenset(row["id"] for row in reg.ancestors_of(disease_id, relations=("is_a",)))
    cache[disease_id] = anc
    return anc


def _match_disease_id(
    candidate_id: str | None,
    target_disease: str,
    reg: Registry | None,
    ancestor_cache: dict[str, frozenset[str]],
    *,
    via_alias: bool = False,
) -> str | None:
    if candidate_id is None:
        return None
    if candidate_id == target_disease:
        return DISEASE_MATCH_ALIAS if via_alias else DISEASE_MATCH
    if target_disease in _disease_ancestor_ids(reg, candidate_id, ancestor_cache):
        return DISEASE_MATCH_PARENT
    return None


def _match_context_diseases(
    ctx: dict[str, Any],
    target_disease: str,
    reg: Registry | None,
    ds_cache: dict[str, tuple[str | None, str | None, str | None]],
    ancestor_cache: dict[str, frozenset[str]],
) -> dict[str, Any]:
    state = ctx.get("disease_state")
    ds_id, ds_raw_kind, ds_raw_label = _resolve_context_disease_state(state, reg, ds_cache)
    ds_match_kind = _match_disease_id(
        ds_id,
        target_disease,
        reg,
        ancestor_cache,
        via_alias=(ds_raw_kind == DISEASE_MATCH_ALIAS),
    )
    md_list = list(ctx.get("models_disease", ()))
    md_direct = _records(md_list, target_disease)
    md_parent_id: str | None = None
    if not md_direct and reg is not None:
        for val in md_list:
            if isinstance(val, str) and not is_non_disease_state_label(val):
                norm_val = normalise_curie(val)
                if (
                    norm_val != target_disease
                    and reg.exists(norm_val, {"disease"})
                    and target_disease in _disease_ancestor_ids(reg, norm_val, ancestor_cache)
                ):
                    md_parent_id = norm_val
                    break
    md_match_kind = DISEASE_MATCH if md_direct else (DISEASE_MATCH_PARENT if md_parent_id else None)
    recorded = _diseases_recorded(ctx, reg, ds_cache)
    rec_direct = _records(recorded, target_disease)
    candidates = [k for k in (ds_match_kind, md_match_kind) if k is not None]
    claim_match = min(candidates, key=lambda k: _DISEASE_MATCH_PRECEDENCE[k]) if candidates else None
    matched_child_id = None
    if claim_match == DISEASE_MATCH_PARENT:
        matched_child_id = ds_id if ds_match_kind == DISEASE_MATCH_PARENT else md_parent_id
    return {
        "state": state,
        "recorded": recorded,
        "ds_id": ds_id,
        "ds_match_kind": ds_match_kind,
        "ds_raw_label": ds_raw_label,
        "ds_matches": ds_match_kind is not None,
        "md_matches": md_match_kind is not None,
        "rec_direct": rec_direct,
        "claim_match": claim_match,
        "matched_child_id": matched_child_id,
    }


def _no_effect(claim: dict[str, Any]) -> bool:
    """A claim that reports the gene's perturbation was studied and changed nothing."""
    return claim["predicate"] == "no_effect_on" or claim["direction"] == "null"


def _qualifier_key(value: Any) -> tuple:
    if isinstance(value, dict):
        return ("dict", tuple((_qualifier_key(k), _qualifier_key(v))
                              for k, v in sorted(value.items(), key=lambda kv: (type(kv[0]).__name__, str(kv[0])))))
    if isinstance(value, list):
        return ("list", tuple(_qualifier_key(v) for v in value))
    return (type(value).__name__, repr(value))


def _is_extreme_rank_claim(claim: dict[str, Any], link: dict[str, Any]) -> bool:
    quals = claim.get("qualifiers")
    if isinstance(quals, dict) and quals.get("extreme_rank"):
        return True
    loc = claim.get("locator")
    quote = loc.get("quote") if isinstance(loc, dict) else None
    notes = link.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValueError(f"link notes must be a string or null, got {type(notes).__name__}")
    return any(isinstance(text, str) and EXTREME_RANK_RE.search(text) for text in (quote, notes))


def _format_p_short(p_val: float) -> str:
    return f"{p_val:.4f}" if p_val >= 0.001 else f"{p_val:.2g}"


def _test_description(n_case: int | None, n_ref: int | None) -> str:
    if n_case is not None and n_ref is not None and (n_case + n_ref - 2) > 0:
        return f"two-sided pooled-variance t, df {n_case + n_ref - 2}, n {n_case} vs {n_ref}"
    return "two-sided pooled-variance t"


def _claim_context_summary(entry: dict[str, Any], claim: dict[str, Any], reg: Registry | None) -> dict[str, Any]:
    ctx = entry["contexts"].get(claim["context_id"]) or {}
    assays: list[str] = []
    for eid in claim.get("backed_by", []):
        exp = entry["experiments"].get(eid)
        if not exp:
            continue
        assay_id = exp.get("assay")
        if isinstance(assay_id, str) and assay_id:
            term = reg.get(assay_id) if (reg is not None and not assay_id.startswith("UNRESOLVED:")) else None
            label = f"{term['name']} ({assay_id})" if term else assay_id
            if label not in assays:
                assays.append(label)
    model_system = ctx.get("model_system") if isinstance(ctx.get("model_system"), str) else None
    age_or_stage = ctx.get("age_or_stage") if isinstance(ctx.get("age_or_stage"), str) else None
    quals = claim.get("qualifiers") if isinstance(claim.get("qualifiers"), dict) else {}
    qualifier_context = None
    for k in ("cell_population", "assay_level"):
        val = quals.get(k)
        if isinstance(val, str) and val.strip():
            qualifier_context = val.strip()
            break
    return {
        "context_id": claim.get("context_id"),
        "model_system": model_system,
        "age_or_stage": age_or_stage,
        "assays": assays,
        "qualifier_context": qualifier_context,
    }


def _is_sex_confound_flag(flag: str) -> bool:
    if SEX_CONFOUND_FLAG_RE.search(flag):
        return True
    m_body = SEX_CONFOUND_BODY_RE.search(flag)
    return bool(m_body and re.search(r"\bsex\b", m_body.group(1), re.IGNORECASE))


def _sex_caveat_and_sanitized_flags(receipt_flags: list[str]) -> tuple[str | None, list[str]]:
    validated: list[str] = []
    for raw_flag in receipt_flags:
        if not isinstance(raw_flag, str):
            raise ValueError(f"receipt flag must be a string, got {type(raw_flag).__name__}")
        validated.append(raw_flag)
    confound_flag = next((f for f in validated if _is_sex_confound_flag(f)), None)
    if confound_flag is None:
        return None, validated
    inferred = "inferred from expression" in confound_flag.lower()
    sanitized: list[str] = []
    for flag in validated:
        if inferred and ("confounded_with_contrast" in flag or "batch_collinear" in flag):
            flag = SEX_SOFTEN_RE.sub("sex appears confounded with", flag)
        sanitized.append(flag)
    sanitized_confound = next(f for f in sanitized if _is_sex_confound_flag(f))
    m_group = SEX_CONFOUND_FLAG_RE.search(sanitized_confound)
    m_left = SEX_LEFT_OUT_RE.search(sanitized_confound)
    left_out = f"{m_left.group(1)} left out" if m_left else None
    if m_group:
        group = m_group.group(1).strip()
        if inferred:
            details = ["sex inferred from expression"] + ([left_out] if left_out else [])
            caveat = f"appears confounded with {group} ({'; '.join(details)})"
        else:
            caveat = f"100% confounded with {group}" + (f" ({left_out})" if left_out else "")
    else:
        m_body = SEX_CONFOUND_BODY_RE.search(sanitized_confound)
        if not m_body:
            raise ValueError(f"cannot parse sex confound flag: {sanitized_confound!r}")
        body = m_body.group(1).strip()
        caveat = (
            f"{body} (sex inferred from expression)"
            if inferred and "inferred from expression" not in body.lower()
            else body
        )
    return caveat, sanitized


def _load_contrast_bundle(
    vectors_root: Path,
    contrast_id: str,
    cache: dict[str, tuple[pd.DataFrame | None, list[str]]],
) -> tuple[pd.DataFrame | None, list[str]]:
    if contrast_id in cache:
        return cache[contrast_id]
    ds_id = contrast_id.split(".", 1)[0]
    candidates = [
        vectors_root / f"{contrast_id}.parquet",
        vectors_root / ds_id / f"{contrast_id}.parquet",
    ]
    pq_path = next((p for p in candidates if p.is_file()), None)
    if pq_path is None:
        matches = sorted(vectors_root.rglob(f"{contrast_id}.parquet"))
        pq_path = matches[0] if matches else None
    if pq_path is None:
        cache[contrast_id] = (None, [])
        return None, []
    receipt_path = pq_path.parent / "receipt.json"
    if not receipt_path.is_file():
        raise FileNotFoundError(
            f"receipt.json is missing beside {pq_path}; refusing to report verdicts without design and anomaly flags"
        )
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"receipt.json at {receipt_path} is unreadable: {exc}") from exc
    if not isinstance(receipt, dict) or not isinstance(receipt.get("soft_flags"), list):
        raise ValueError(f"receipt.json at {receipt_path} must be a JSON object containing a 'soft_flags' list")
    for key in ("info", "contrast_covariates", "tables_sha256"):
        if key in receipt and receipt[key] is not None and not isinstance(receipt[key], dict):
            raise ValueError(f"receipt.json at {receipt_path}: {key!r} must be a JSON object, got {type(receipt[key]).__name__}")
    for key in ("dataset_id", "registry_version"):
        if key in receipt and receipt[key] is not None and not isinstance(receipt[key], str):
            raise ValueError(f"receipt.json at {receipt_path}: {key!r} must be a string, got {type(receipt[key]).__name__}")
    raw_vfiles = receipt.get("vector_files")
    if raw_vfiles is not None and (not isinstance(raw_vfiles, list) or any(not isinstance(vf, str) for vf in raw_vfiles)):
        raise ValueError(f"receipt.json at {receipt_path}: 'vector_files' must be a list of strings")
    if "image_digest" in receipt and receipt["image_digest"] is not None:
        digest = receipt["image_digest"]
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"receipt.json at {receipt_path}: 'image_digest' must be sha256:<64 hex> or null")
    for key in ("python_version", "unmapped_features_file"):
        if key in receipt and receipt[key] is not None:
            val = receipt[key]
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"receipt.json at {receipt_path}: {key!r} must be a non-empty string")
    if "package_versions" in receipt and receipt["package_versions"] is not None:
        pkg_vers = receipt["package_versions"]
        if not isinstance(pkg_vers, dict) or any(
            not isinstance(k, str) or not k or not isinstance(v, str) or not v for k, v in pkg_vers.items()
        ):
            raise ValueError(f"receipt.json at {receipt_path}: 'package_versions' must map package names to version strings")
    df = pq.read_table(pq_path).to_pandas()
    receipt_flags: list[str] = []
    other_contrasts = {
        Path(vf).stem for vf in (raw_vfiles or []) if Path(vf).stem != contrast_id
    }
    for flag in receipt["soft_flags"]:
        if not isinstance(flag, str):
            raise ValueError(f"receipt.json at {receipt_path}: every entry in 'soft_flags' must be a string")
        if contrast_id in flag:
            receipt_flags.append(flag)
            continue
        m_tag = CONTRAST_TAG_RE.search(flag)
        tagged_cid = (m_tag.group(1) or m_tag.group(2)) if m_tag else None
        if tagged_cid and tagged_cid != contrast_id:
            continue
        if any(oc in flag for oc in other_contrasts):
            continue
        receipt_flags.append(flag)
    cache[contrast_id] = (df, receipt_flags)
    return df, receipt_flags


def classify_recomputed_link(
    claim: dict[str, Any],
    link: dict[str, Any],
    contrast_df: pd.DataFrame | None,
    receipt_flags: list[str],
    n_bonferroni_tests: int,
    reg: Registry | None = None,
    alpha_source: str = "link_count",
    claim_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one claim-to-contrast link under the fixed agreement rule.

    Only ``model_status == "estimable_normalization_uncertain"`` or
    ``normalization_flag in {"large_one_way_shift", "no_defensible_method"}`` yields ``not testable``
    (``normalisation flagged uncertain``). ``totals_differ_between_arms`` is carried as a caution flag without
    blocking testability because equal-totals library-size sensitivity leaves every linked verdict unchanged.
    """
    if alpha_source not in ALPHA_SOURCES:
        raise ValueError(f"alpha_source must be one of {sorted(ALPHA_SOURCES)}, got {alpha_source!r}")
    contrast_id = link["contrast_id"]
    if not isinstance(contrast_id, str) or not contrast_id:
        raise ValueError(f"link contrast_id must be a non-empty string, got {contrast_id!r}")
    raw_fid = link.get("feature_id")
    if raw_fid is not None and not isinstance(raw_fid, str):
        raise ValueError(f"link feature_id must be a string or null, got {type(raw_fid).__name__}")
    feature_id = raw_fid or (claim.get("object") or {}).get("id") or ""
    feature_term = (
        reg.get(feature_id)
        if (reg is not None and isinstance(feature_id, str) and not feature_id.startswith("UNRESOLVED:"))
        else None
    )
    feature_name = feature_term["name"] if feature_term else None
    direction = claim.get("direction")
    is_proxy = link.get("link_status") == "proxy_only" or link.get("link_type") == "proxy"
    n_tests = int(n_bonferroni_tests)
    if isinstance(n_bonferroni_tests, bool) or n_tests < 1:
        raise ValueError(f"n_bonferroni_tests must be >= 1, got {n_bonferroni_tests!r}")
    alpha = BONFERRONI_FAMILY_ALPHA / n_tests

    models: dict[str, dict[str, Any]] = {}
    n_case: int | None = None
    n_ref: int | None = None
    effect_metric: str | None = None
    norm_method: str | None = None
    norm_flag: str | None = None
    m1_row: dict[str, Any] | None = None

    if contrast_df is not None and not contrast_df.empty:
        # Contrast-level sample counts (for low-power reporting even when the feature is missing or unmapped)
        m1_all = contrast_df[contrast_df["model_id"] == PRIMARY_MODEL]
        ref_slice = m1_all if not m1_all.empty else contrast_df
        n_case = _int_or_none(ref_slice["n_units_case"].iloc[0]) if "n_units_case" in ref_slice.columns else None
        n_ref = _int_or_none(ref_slice["n_units_ref"].iloc[0]) if "n_units_ref" in ref_slice.columns else None
        if "effect_metric" in ref_slice.columns and pd.notna(ref_slice["effect_metric"].iloc[0]):
            effect_metric = str(ref_slice["effect_metric"].iloc[0])
        if "normalization_method" in ref_slice.columns and pd.notna(ref_slice["normalization_method"].iloc[0]):
            norm_method = str(ref_slice["normalization_method"].iloc[0])
        if "normalization_flag" in ref_slice.columns and pd.notna(ref_slice["normalization_flag"].iloc[0]):
            norm_flag = str(ref_slice["normalization_flag"].iloc[0])

        if isinstance(feature_id, str) and feature_id and not feature_id.startswith("UNRESOLVED:"):
            fsub = contrast_df[contrast_df["feature_id"] == feature_id]
            for mid in MODEL_IDS:
                msub = fsub[fsub["model_id"] == mid]
                if msub.empty:
                    models[mid] = {
                        "model_status": "missing", "effect": None, "std_error": None,
                        "p_value": None, "q_value": None, "n_case": n_case, "n_ref": n_ref,
                    }
                    continue
                row = msub.iloc[0].to_dict()
                if mid == PRIMARY_MODEL:
                    m1_row = row
                    n_case = _int_or_none(row.get("n_units_case"))
                    n_ref = _int_or_none(row.get("n_units_ref"))
                    if row.get("effect_metric") is not None and not pd.isna(row.get("effect_metric")):
                        effect_metric = str(row["effect_metric"])
                    if row.get("normalization_method") is not None and not pd.isna(row.get("normalization_method")):
                        norm_method = str(row["normalization_method"])
                    if row.get("normalization_flag") is not None and not pd.isna(row.get("normalization_flag")):
                        norm_flag = str(row["normalization_flag"])
                models[mid] = {
                    "model_status": str(row.get("model_status", "missing")),
                    "effect": _float_or_none(row.get("effect")),
                    "std_error": _float_or_none(row.get("std_error")),
                    "p_value": _float_or_none(row.get("p_value")),
                    "q_value": _float_or_none(row.get("q_value")),
                    "n_case": _int_or_none(row.get("n_units_case")),
                    "n_ref": _int_or_none(row.get("n_units_ref")),
                }
        else:
            for mid in MODEL_IDS:
                models[mid] = {
                    "model_status": "missing", "effect": None, "std_error": None,
                    "p_value": None, "q_value": None, "n_case": n_case, "n_ref": n_ref,
                }
    else:
        for mid in MODEL_IDS:
            models[mid] = {
                "model_status": "missing", "effect": None, "std_error": None,
                "p_value": None, "q_value": None, "n_case": None, "n_ref": None,
            }

    sex_caveat, flags = _sex_caveat_and_sanitized_flags(list(receipt_flags))
    if norm_flag in WARNING_NORM_FLAGS and not any(norm_flag in f for f in flags):
        flags.append(f"{contrast_id}: {norm_flag}")

    test_name = _test_description(n_case, n_ref)
    low_power_note = (
        f"low-powered (n={n_case} vs {n_ref})"
        if (n_case is not None and n_ref is not None and min(n_case, n_ref) <= LOW_POWER_MAX_N)
        else None
    )

    not_testable_reason: str | None = None
    if contrast_df is None:
        not_testable_reason = f"contrast {contrast_id!r} vectors not found"
    elif not isinstance(feature_id, str) or not feature_id or feature_id.startswith("UNRESOLVED:"):
        not_testable_reason = f"feature_id {feature_id!r} is unmapped"
    elif m1_row is None:
        not_testable_reason = f"feature {feature_id!r} missing from contrast {contrast_id!r}"
    elif m1_row.get("mapped") is not None and not pd.isna(m1_row.get("mapped")) and not bool(m1_row.get("mapped")):
        not_testable_reason = f"feature_id {feature_id!r} is unmapped"
    elif direction not in {"increase", "decrease"}:
        not_testable_reason = f"claim direction {direction!r} is not directional"
    elif m1_row.get("measured") is False:
        not_testable_reason = f"feature {feature_id!r} was not measured in contrast {contrast_id!r}"
    elif str(m1_row.get("model_status")) == "estimable_normalization_uncertain" or norm_flag in UNCERTAIN_NORM_FLAGS:
        not_testable_reason = f"normalization flagged uncertain ({norm_flag or m1_row.get('model_status')})"
    elif str(m1_row.get("model_status")) != "estimable":
        not_testable_reason = f"primary model {PRIMARY_MODEL} status is {m1_row.get('model_status')!r}"
    elif not effect_metric or effect_metric == "not_testable":
        not_testable_reason = f"scale/metric {effect_metric!r} is not testable"
    elif effect_metric == "log_HR":
        not_testable_reason = (
            "effect_metric 'log_HR' measures hazard ratio and is not direction-testable in disease view"
        )
    elif models[PRIMARY_MODEL]["effect"] is None or models[PRIMARY_MODEL]["p_value"] is None:
        not_testable_reason = f"primary model {PRIMARY_MODEL} effect or p_value is not finite"

    rank_check: dict[str, Any] | None = None
    directional_label: str
    if not_testable_reason is not None:
        directional_label = "not testable"
        base_label = "not testable"
    else:
        m1_eff = models[PRIMARY_MODEL]["effect"]
        m1_p = models[PRIMARY_MODEL]["p_value"]
        assert m1_eff is not None and m1_p is not None

        estimable_signs = [
            (1 if models[mid]["effect"] > 0 else (-1 if models[mid]["effect"] < 0 else 0))
            for mid in MODEL_IDS
            if models[mid]["model_status"] == "estimable" and models[mid]["effect"] is not None
        ]
        if len(estimable_signs) >= 2 and len(set(estimable_signs)) > 1:
            directional_label = "model-dependent"
        else:
            expected_sign = 1 if direction == "increase" else -1
            m1_sign = 1 if m1_eff > 0 else (-1 if m1_eff < 0 else 0)
            if m1_sign == expected_sign:
                directional_label = (
                    "agrees" if m1_p < alpha else "same direction, not distinguishable from zero at this sample size"
                )
            elif m1_sign == -expected_sign and m1_p < alpha:
                directional_label = "opposite direction"
            else:
                directional_label = "no support"

        base_label = directional_label
        if _is_extreme_rank_claim(claim, link) and contrast_df is not None:
            est_mask = (contrast_df["model_id"] == PRIMARY_MODEL) & (contrast_df["model_status"] == "estimable")
            if "feature_type" in contrast_df.columns:
                est_mask = est_mask & (contrast_df["feature_type"] == "molecular_or_trait")
            eff_vals = contrast_df.loc[est_mask, "effect"].to_numpy(dtype=float)
            eff_vals = eff_vals[np.isfinite(eff_vals)]
            if eff_vals.size > 0:
                if direction == "decrease":
                    rank = int((eff_vals < m1_eff).sum()) + 1
                    tail = "most_negative"
                else:
                    rank = int((eff_vals > m1_eff).sum()) + 1
                    tail = "most_positive"
                pct = 100.0 * rank / int(eff_vals.size)
                status = "recovered" if pct <= 1.0 else ("partly" if pct <= 5.0 else "not recovered")
                rank_check = {
                    "tail": tail,
                    "rank": rank,
                    "n_estimable": int(eff_vals.size),
                    "percentile": round(pct, 4),
                    "status": status,
                }
                if directional_label == "agrees":
                    p_short = _format_p_short(m1_p)
                    if status == "not recovered":
                        base_label = f"not recovered (direction matches, p {p_short}, {test_name})"
                    elif status == "partly":
                        base_label = f"partly recovered (direction matches, p {p_short}, {test_name})"

    agreement_label = f"proxy: {base_label}" if is_proxy else base_label
    return {
        "claim_id": claim["claim_id"],
        "contrast_id": contrast_id,
        "feature_id": feature_id,
        "feature_name": feature_name,
        "claim_direction": direction,
        "link_status": link.get("link_status"),
        "link_type": link.get("link_type"),
        "context_match": link.get("context_match"),
        "modality_match": link.get("modality_match"),
        "claim_context": claim_context,
        "is_proxy": is_proxy,
        "primary_model": PRIMARY_MODEL,
        "test_sidedness": "two-sided",
        "test_name": test_name,
        "alpha": alpha,
        "alpha_source": alpha_source,
        "n_bonferroni_tests": n_tests,
        "n_case": n_case,
        "n_ref": n_ref,
        "effect_metric": effect_metric,
        "models": models,
        "directional_label": directional_label,
        "base_agreement_label": base_label,
        "agreement_label": agreement_label,
        "not_testable_reason": not_testable_reason,
        "rank_check": rank_check,
        "low_power_note": low_power_note,
        "sex_caveat": sex_caveat,
        "normalization_method": norm_method,
        "normalization_flag": norm_flag,
        "receipt_flags": flags,
    }


def disease_view(
    disease_id: str, papers_root: str | Path, views_dir: str | Path, layer: str = "open_core",
    reg: Registry | None = None, vectors_dir: str | Path | None = None,
    preregistered_n_tests: int | dict[str, int] | None = None,
    entries: list[dict[str, Any]] | None = None,
    claim_statuses: dict[str, str] | None = None,
    v02_entries: list[dict[str, Any]] | None = None,
    recomputed_by_claim: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    precomputed_two_paper: Sequence[Mapping[str, Any]] | None = None,
    precomputed_nodes: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The five-part disease view from one edges view and the paper entries under papers_root."""
    reg = reg or Registry.load()
    disease = normalise_curie(disease_id)
    if not reg.exists(disease, {"disease"}):
        raise ValueError(f"{disease_id} is not a disease in the registry")
    if preregistered_n_tests is not None:
        if isinstance(preregistered_n_tests, bool) or not isinstance(preregistered_n_tests, (int, dict)):
            raise ValueError(f"preregistered_n_tests must be a positive integer or mapping, got {preregistered_n_tests!r}")
        if isinstance(preregistered_n_tests, int) and preregistered_n_tests < 1:
            raise ValueError(f"preregistered_n_tests must be a positive integer or mapping, got {preregistered_n_tests!r}")
        if isinstance(preregistered_n_tests, dict):
            for k, v in preregistered_n_tests.items():
                if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                    raise ValueError(f"preregistered_n_tests[{k!r}] must be a positive integer, got {v!r}")
    vectors_root: Path | None = None
    if vectors_dir is not None:
        vectors_root = Path(vectors_dir)
        if not vectors_root.is_dir():
            raise FileNotFoundError(f"vectors_dir does not exist: {vectors_dir}")
    q = disease_query(views_dir, disease, layer=layer)
    view_layers = q["layers"]
    for g in q["genes"]:
        for e in g["edges"]:
            if e["licence_layer"] not in view_layers:
                raise ValueError(f"gene row for {g['gene_id']} from {e['source']} is in layer {e['licence_layer']}, "
                                 f"outside view {layer} ({view_layers})")
    for d in q["drugs"]:
        for row in d["targets"] + d["disease_links"]:
            if row["licence_layer"] not in view_layers:
                raise ValueError(f"drug row for {d['drug_id']} from {row['source']} is in layer {row['licence_layer']}, "
                                 f"outside view {layer} ({view_layers})")
    associated = {g["gene_id"]: g for g in q["genes"]}
    if entries is None:
        entries = load_entries(papers_root, reg)
    resolved_statuses = (
        claim_statuses if claim_statuses is not None else resolve_papers_verification_statuses(papers_root, entries)
    )

    def status_of(paper_id: str, claim_id: str) -> str:
        return resolved_statuses.get(
            qualified_id(paper_id, claim_id),
            resolved_statuses.get(claim_id, DEFAULT_VERIFICATION_STATUS),
        )

    def row_verification(items: list[tuple[dict[str, Any], dict[str, Any]]]) -> str:
        seen = {status_of(e["paper_id"], c["claim_id"]) for e, c in items}
        if not seen:
            return CLAIM_VERIFICATION
        if "disputed" in seen:
            return "disputed"
        return next(iter(seen)) if len(seen) == 1 else "mixed"

    links: list[dict[str, Any]] = []
    disease_context_links: list[dict[str, Any]] = []
    disease_values: collections.Counter = collections.Counter()
    under_disease: list[tuple[dict, dict, dict]] = []
    not_linked: list[dict[str, Any]] = []
    without_disease: list[dict[str, Any]] = []
    observed_ids: set[str] = set()
    observed_predicates = {*fixed_list("association_predicates"), "differs_between", "occurs_in"}
    entry_problems: list[dict[str, Any]] = []
    n_claims = 0
    claim_ids = [c["claim_id"] for e in entries for c in e["claims"]]
    if len(claim_ids) != len(set(claim_ids)):
        raise ValueError(f"claim_id used twice: {sorted(k for k, n in collections.Counter(claim_ids).items() if n > 1)}")

    def problem(entry: dict, claim: dict, field: str, found: Any, text: str) -> None:
        entry_problems.append({"claim_id": claim["claim_id"], "paper_id": entry["paper_id"], "field": field,
                               "found": repr(found), "problem": text})

    def make_links(
        link_type: str,
        entry: dict,
        claim: dict,
        gene: dict,
        matches: dict,
        *,
        disease_match: str = DISEASE_MATCH,
    ) -> list[dict[str, Any]]:
        out = []
        for human, match in matches.items():
            for e in associated[human]["edges"]:
                row_layer = strictest([CLAIM_LAYER, e["licence_layer"]])
                if row_layer not in view_layers:
                    raise RuntimeError(f"link layer {row_layer} is outside view {layer} ({view_layers})")
                out.append({
                    "link_type": link_type, "status": LINK_STATUS, "claim_id": claim["claim_id"],
                    "paper_id": entry["paper_id"], "claim_gene_id": gene["id"], "claim_gene_name": gene["name"],
                    "human_gene_id": human, "human_gene_symbol": associated[human]["symbol"], **match,
                    "disease_id": disease, "disease_match": disease_match,
                    "assertion": {k: e[k] for k in ("source", "relationship_source", "relationship_type", "score",
                                                    "release", "source_tier", "licence_layer")},
                    "claim_layer": CLAIM_LAYER, "licence_layer": row_layer,
                    "claim_verification": status_of(entry["paper_id"], claim["claim_id"]),
                    **{k: claim[k] for k in CLAIM_MARKS},
                    "predicate": claim["predicate"], "direction": claim["direction"],
                    "significance": claim.get("significance"),
                })
        return out

    def observe(entry: dict, claim: dict, *, disease_match: str = DISEASE_MATCH) -> str | None:
        """Link an observation through its genes; the reason when it meets no edge."""
        genes = {g["id"]: g for g in (_gene_term(reg, end.get("id")) for end in (claim["subject"], claim["object"])
                                      if end["type"] in GENE_KINDS) if g is not None}
        if not genes:
            return NO_GENE_OBSERVED
        found = []
        for gene in genes.values():
            matches = {h: m for h, m in gene_matches(reg, gene["id"]).items() if h in associated}
            found += make_links(OBSERVED, entry, claim, gene, matches, disease_match=disease_match)
        if not found:
            names = ", ".join(f"{g['name']} ({g['id']})" for g in genes.values())
            return (f"an observation on {names}: neither these genes nor their human orthologs are associated with "
                    f"{disease} in view {layer!r}")
        links.extend(found)
        observed_ids.add(claim["claim_id"])
        return None

    def add_disease_context_link(
        entry: dict, claim: dict, match_kind: str, raw_label: str | None
    ) -> None:
        disease_context_links.append({
            "link_type": DISEASE_CONTEXT_LINK_TYPE,
            "grade": DISEASE_CONTEXT_GRADE,
            "status": LINK_STATUS,
            "claim_id": claim["claim_id"],
            "paper_id": entry["paper_id"],
            "disease_id": disease,
            "disease_match": match_kind,
            "matched_label": raw_label,
            "claim_layer": CLAIM_LAYER,
            "licence_layer": CLAIM_LAYER,
            "claim_verification": status_of(entry["paper_id"], claim["claim_id"]),
            **{k: claim[k] for k in CLAIM_MARKS},
            "predicate": claim["predicate"],
            "direction": claim["direction"],
            "significance": claim.get("significance"),
        })

    open_questions: list[dict[str, Any]] = []
    seen_open_question_ids: set[str] = set()
    ds_cache: dict[str, tuple[str | None, str | None, str | None]] = {}
    ancestor_cache: dict[str, frozenset[str]] = {}
    for entry in entries:
        for claim in entry["claims"]:
            n_claims += 1
            cid = claim["claim_id"]
            for eid in claim["backed_by"]:
                if eid not in entry["experiments"]:
                    problem(entry, claim, "backed_by", eid, "not defined in experiments.yaml")
            ctx = entry["contexts"].get(claim["context_id"])
            if ctx is None:
                problem(entry, claim, "context_id", claim["context_id"], "not defined in experiments.yaml; claim not used")
                continue
            ctx_match = _match_context_diseases(ctx, disease, reg, ds_cache, ancestor_cache)
            state = ctx_match["state"]
            ds_id = ctx_match["ds_id"]
            ds_match_kind = ctx_match["ds_match_kind"]
            ds_raw_label = ctx_match["ds_raw_label"]
            ds_matches = ctx_match["ds_matches"]
            md_matches = ctx_match["md_matches"]
            recorded = ctx_match["recorded"]
            if claim.get("claim_type") == "open_question":
                subj_obj_ids = {claim["subject"].get("id"), claim["object"].get("id"), claim["subject"].get("target"), claim["object"].get("target")}
                if (ds_matches or md_matches or ctx_match["rec_direct"] or disease in subj_obj_ids) and cid not in seen_open_question_ids:
                    seen_open_question_ids.add(cid)
                    open_questions.append({
                        "claim_id": cid,
                        "paper_id": entry["paper_id"],
                        "subject": claim["subject"],
                        "predicate": claim["predicate"],
                        "object": claim["object"],
                        "direction": claim["direction"],
                        "context_id": claim["context_id"],
                        "claim_type": claim["claim_type"],
                        "asserted_strength": claim["asserted_strength"],
                        "author_certainty": claim["author_certainty"],
                        "notes": claim.get("notes"),
                    })
                continue
            for value in recorded or [state if state in NOT_A_DISEASE else "none recorded"]:
                disease_values[value] += 1
            if not recorded:
                without_disease.append({"claim_id": cid, "paper_id": entry["paper_id"], "reason": NO_DISEASE})
            claim_disease_match = ctx_match["claim_match"]
            if claim_disease_match is None:
                continue
            under_disease.append((entry, claim, ctx))
            links_before = len(links)
            ds_ctx_label = ds_raw_label or (ds_id if ds_match_kind == DISEASE_MATCH_PARENT else None)

            subj = claim["subject"]
            if ("key" in claim and claim["predicate"] in observed_predicates
                    and "perturbation" not in (subj["type"], claim["object"]["type"])):
                reason = observe(entry, claim, disease_match=claim_disease_match)
                if reason:
                    not_linked.append({"claim_id": cid, "paper_id": entry["paper_id"], "reason": reason})
                    if ds_matches:
                        add_disease_context_link(entry, claim, ds_match_kind, ds_ctx_label)
                continue
            for end in (claim["object"], subj) if claim.get("either_order") else (claim["object"],):
                if end["type"] == "perturbation":
                    continue
                obj_gene = _gene_term(reg, end.get("id"))
                if obj_gene is not None:
                    matches = {h: m for h, m in gene_matches(reg, obj_gene["id"]).items() if h in associated}
                    links += make_links("object_gene_associated", entry, claim, obj_gene, matches, disease_match=claim_disease_match)

            reason = None
            if subj["type"] != "perturbation":
                reason = f"subject type is {subj['type']!r}, not a perturbation"
            elif not subj.get("target"):
                reason = "perturbation subject has no target"
            elif _gene_term(reg, subj["target"]) is None:
                reason = f"perturbation target {subj['target']!r} is not a gene in the registry"
            else:
                gene = _gene_term(reg, subj["target"])
                candidates = gene_matches(reg, gene["id"])
                matches = {h: m for h, m in candidates.items() if h in associated}
                if not matches and len(candidates) == 1 and gene.get("taxon") != HUMAN:
                    reason = (f"{gene['name']} ({gene['id']}) has no human ortholog in the registry and is not itself "
                              f"associated with {disease} in view {layer!r}")
                elif not matches:
                    reason = (f"none of {', '.join(candidates)} (the gene {gene['name']} and its human orthologs) is "
                              f"associated with {disease} in view {layer!r}")
                else:
                    links += make_links("subject_perturbation", entry, claim, gene, matches, disease_match=claim_disease_match)
            if reason:
                not_linked.append({"claim_id": cid, "paper_id": entry["paper_id"], "reason": reason})
            if ds_matches and len(links) == links_before:
                add_disease_context_link(entry, claim, ds_match_kind, ds_ctx_label)

    subject_links: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for lk in links:
        if lk["link_type"] == "subject_perturbation":
            subject_links[lk["claim_id"]].append(lk)
    linked = [(e, c, x) for e, c, x in under_disease if c["claim_id"] in subject_links]

    # Free-form fields the rows use must be text or absent; any other value is reported and kept out of its rows.
    no_regulation_row = set()
    for entry, claim, _ in linked:
        for field, value in (("subject.kind", claim["subject"].get("kind")), ("object.type", claim["object"]["type"]),
                             ("object.id", claim["object"]["id"])):
            if not _text_or_none(value):
                problem(entry, claim, field, value, "not text; claim left out of the regulation rows")
                no_regulation_row.add(claim["claim_id"])
        for eid in claim["backed_by"]:
            method = (entry["experiments"].get(eid, {}).get("variable") or {}).get("method")
            if not _text_or_none(method):
                problem(entry, claim, f"experiment {eid} variable.method", method, "not text; shown as not given")

    def delivery(entry: dict, claim: dict, ctx: dict) -> dict[str, Any]:
        exps = []
        for eid in claim["backed_by"]:
            exp = entry["experiments"].get(eid)
            method = (exp.get("variable") or {}).get("method") if exp else None
            exps.append({"experiment_id": eid, "defined": exp is not None,
                         "variable": exp.get("variable") if exp else None,
                         "method": method if isinstance(method, str) else None})
        kind = claim["subject"].get("kind")
        return {"claim_id": claim["claim_id"], "perturbation_kind": kind if isinstance(kind, str) else None,
                "model_system": ctx["model_system"], "experiments": exps}

    def _aggregate_disease_match(lks: list[dict[str, Any]]) -> str:
        row_matches = {lk["disease_match"] for lk in lks}
        if len(row_matches) == 1:
            return next(iter(row_matches))
        return "mixed"

    affects: dict[str, list[dict[str, Any]]] = {"tissue": [], "cell_type": []}
    no_effect: dict[str, list[dict[str, Any]]] = {"tissue": [], "cell_type": []}
    unresolved: dict[str, list[dict[str, Any]]] = {"tissue": [], "cell_type": []}
    for kind, field, reg_type in (("tissue", "anatomy", "anatomy"), ("cell_type", "cell_type", "cell_type")):
        groups: dict[tuple[bool, str], list[tuple[dict, dict, dict]]] = collections.defaultdict(list)
        for entry, claim, ctx in linked:
            ds_resolved_id, ds_resolved_kind, _ = _resolve_context_disease_state(ctx.get("disease_state"), reg, ds_cache)
            ds_ctx_matched = _match_disease_id(
                ds_resolved_id,
                disease,
                reg,
                ancestor_cache,
                via_alias=(ds_resolved_kind == DISEASE_MATCH_ALIAS),
            ) is not None
            if not ds_ctx_matched and ctx["model_delivery"] not in MODEL_WIDE_DELIVERY:
                unresolved[kind].append({
                    "claim_id": claim["claim_id"], "paper_id": entry["paper_id"], "value": None,
                    "model_delivery": ctx["model_delivery"],
                    "reason": f"the disease is recorded on a model delivered {ctx['model_delivery']}, and a row needs "
                              f"{' or '.join(MODEL_WIDE_DELIVERY)} delivery"})
                continue
            recorded = ctx.get(field)
            for value in dict.fromkeys(recorded or [None]) if isinstance(recorded, list) else [recorded]:
                if _resolved(reg, value, reg_type):
                    groups[(_no_effect(claim), value)].append((entry, claim, ctx))
                else:
                    unresolved[kind].append({"claim_id": claim["claim_id"], "paper_id": entry["paper_id"],
                                             "value": value if value else None,
                                             "reason": "none recorded" if not value else f"not a registry {reg_type} ID"})
        for (studied_only, term_id), rows in sorted(groups.items()):
            lks = [lk for _, c, _ in rows for lk in subject_links[c["claim_id"]]]
            row_disease_match = _aggregate_disease_match(lks)
            (no_effect if studied_only else affects)[kind].append({
                "disease_id": disease, "relation": NO_EFFECT if studied_only else "affects", "kind": kind,
                "term_id": term_id,
                "term_name": reg.get(term_id)["name"], "claim_ids": [c["claim_id"] for _, c, _ in rows],
                "n_claims": len(rows), "n_papers": len({e["paper_id"] for e, _, _ in rows}),
                "verification": row_verification([(e, c) for e, c, _ in rows]), "disease_match": row_disease_match,
                "gene_grades": sorted({lk["grade"] for lk in lks}),
                "licence_layer": _loosest(lk["licence_layer"] for lk in lks),
                "delivery": [delivery(e, c, x) for e, c, x in rows], "tissue_targeting": TISSUE_TARGETING,
            })

    reg_groups: dict[tuple, list[tuple[dict, dict]]] = collections.defaultdict(list)
    for entry, claim, _ in linked:
        if claim["claim_id"] in no_regulation_row:
            continue
        subj, obj = claim["subject"], claim["object"]
        key = ((claim["key"], claim["predicate"], claim["direction"]) if "key" in claim else
               (subj["target"], subj.get("kind"), claim["predicate"], obj["type"], obj["id"], claim["direction"],
                _qualifier_key(claim.get("qualifiers") or {})))
        reg_groups[key].append((entry, claim))
    regulation = []
    for rows in reg_groups.values():
        first = rows[0][1]
        obj_id = first["object"]["id"]
        lks = [lk for _, c in rows for lk in subject_links[c["claim_id"]]]
        obj_term = reg.get(obj_id) if isinstance(obj_id, str) else None
        regulation.append({
            "perturbed_gene_id": first["subject"]["target"], "perturbed_gene_name": lks[0]["claim_gene_name"],
            "perturbation_kind": first["subject"].get("kind"),
            "disease_genes": sorted({lk["human_gene_symbol"] or lk["human_gene_id"] for lk in lks}),
            "predicate": first["predicate"], "object_type": first["object"]["type"], "object_id": obj_id,
            "object_name": obj_term["name"] if obj_term else None, "direction": first["direction"],
            "qualifiers": rows[0][1].get("qualifiers") or {}, "studied_no_effect": _no_effect(rows[0][1]),
            "claim_ids": [c["claim_id"] for _, c in rows], "n_papers": len({e["paper_id"] for e, _ in rows}),
            "verification": row_verification(rows), "disease_match": _aggregate_disease_match(lks),
            "gene_grades": sorted({lk["grade"] for lk in lks}),
            "licence_layer": _loosest(lk["licence_layer"] for lk in lks),
        })

    claim_lookup: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    paper_links_by_claim: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    bonferroni_counts: collections.Counter[tuple[str, str]] = collections.Counter()
    for entry in entries:
        for claim in entry["claims"]:
            claim_lookup[claim["claim_id"]] = (entry, claim)
        for lk in entry.get("links", []):
            paper_links_by_claim[lk["claim_id"]].append(lk)
            bonferroni_counts[(entry["paper_id"], lk["contrast_id"])] += 1

    contrast_cache: dict[str, tuple[pd.DataFrame | None, list[str]]] = {}

    def _resolve_n_tests(paper_id: str, contrast_id: str) -> tuple[int, str]:
        if contrast_id in PREREGISTERED_N_TESTS_BY_CONTRAST:
            pinned = PREREGISTERED_N_TESTS_BY_CONTRAST[contrast_id]
            caller_n = (
                preregistered_n_tests
                if isinstance(preregistered_n_tests, int)
                else (preregistered_n_tests.get(contrast_id) if isinstance(preregistered_n_tests, dict) else None)
            )
            if caller_n is not None and caller_n != pinned:
                raise ValueError(
                    f"contrast {contrast_id!r} has pinned pre-registered test count {pinned}; "
                    f"refusing conflicting override {caller_n}"
                )
            return pinned, "preregistered"
        if isinstance(preregistered_n_tests, int):
            return preregistered_n_tests, "caller_specified"
        if isinstance(preregistered_n_tests, dict) and contrast_id in preregistered_n_tests:
            return preregistered_n_tests[contrast_id], "caller_specified"
        return bonferroni_counts[(paper_id, contrast_id)], "link_count"

    def eval_claim_evidence(claim_id: str) -> list[dict[str, Any]]:
        if vectors_root is None:
            return []
        data_links = paper_links_by_claim.get(claim_id, [])
        if not data_links:
            return []
        entry, claim = claim_lookup[claim_id]
        claim_ctx = _claim_context_summary(entry, claim, reg)
        out_ev: list[dict[str, Any]] = []
        for dlk in data_links:
            n_tests, alpha_source = _resolve_n_tests(entry["paper_id"], dlk["contrast_id"])
            cdf, rflags = _load_contrast_bundle(vectors_root, dlk["contrast_id"], contrast_cache)
            out_ev.append(
                classify_recomputed_link(
                    claim, dlk, cdf, rflags, n_tests, reg=reg, alpha_source=alpha_source,
                    claim_context=claim_ctx,
                )
            )
        return out_ev

    def _object_names_other_disease(claim: dict[str, Any]) -> bool:
        obj = claim.get("object") or {}
        obj_id = obj.get("id")
        if obj.get("type") == "disease":
            resolved_id, _, _ = _resolve_context_disease_state(obj_id, reg, ds_cache)
            return resolved_id != disease
        if isinstance(obj_id, str) and not is_non_disease_state_label(obj_id):
            norm = normalise_curie(obj_id)
            if reg.exists(norm, {"disease"}) and norm != disease:
                return True
        return False

    gene_only_by_gene: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    gene_only_links: list[dict[str, Any]] = []
    gene_only_claim_ids: set[str] = set()
    excluded_gene_only_claims: list[dict[str, Any]] = []
    for entry in entries:
        for claim in entry["claims"]:
            if claim.get("claim_type") == "open_question":
                continue
            cid = claim["claim_id"]
            ctx = entry["contexts"].get(claim["context_id"])
            if ctx is None:
                continue
            if _diseases_recorded(ctx, reg, ds_cache) or _object_names_other_disease(claim):
                continue
            subj = claim["subject"]
            if subj["type"] != "perturbation" or not subj.get("target"):
                continue
            gene = _gene_term(reg, subj["target"])
            if gene is None:
                continue
            matches = {h: m for h, m in gene_matches(reg, gene["id"]).items() if h in associated}
            if not matches:
                continue
            curated_matches = {
                h: (
                    m,
                    [
                        e for e in associated[h]["edges"]
                        if e["source"] in CURATED_GENETIC_SOURCES and (e.get("score") or 0) > 0
                    ],
                )
                for h, m in matches.items()
            }
            for human, (_, curated_edges) in curated_matches.items():
                if not curated_edges:
                    excluded_gene_only_claims.append({
                        "claim_id": cid,
                        "paper_id": entry["paper_id"],
                        "gene_id": human,
                        "symbol": associated[human]["symbol"],
                        "sources": [e["source"] for e in associated[human]["edges"]],
                        "reason": "no curated genetic source in view",
                    })
            curated_matches = {h: pair for h, pair in curated_matches.items() if pair[1]}
            if not curated_matches:
                continue
            ev_rows = eval_claim_evidence(cid) if vectors_root is not None else []
            gene_only_claim_ids.add(cid)
            for human, (match, curated_edges) in curated_matches.items():
                row_layers_set: set[str] = set()
                for e in curated_edges:
                    row_layer = strictest([CLAIM_LAYER, e["licence_layer"]])
                    if row_layer not in view_layers:
                        raise RuntimeError(f"link layer {row_layer} is outside view {layer} ({view_layers})")
                    row_layers_set.add(row_layer)
                row_layers = sorted(row_layers_set, key=LAYERS.index)
                item: dict[str, Any] = {
                    "claim_id": cid,
                    "paper_id": entry["paper_id"],
                    "link_type": "subject_perturbation",
                    "disease_link": GENE_ONLY_GRADE,
                    "disease_match": GENE_ONLY_GRADE,
                    "status": LINK_STATUS,
                    "grade": match["grade"],
                    "claim_gene_id": gene["id"],
                    "claim_gene_name": gene["name"],
                    "human_gene_id": human,
                    "human_gene_symbol": associated[human]["symbol"],
                    "claim_verification": status_of(entry["paper_id"], cid),
                    **{k: claim[k] for k in CLAIM_MARKS},
                    "predicate": claim["predicate"],
                    "direction": claim["direction"],
                    "significance": claim.get("significance"),
                    "sources": [e["source"] for e in curated_edges],
                    "licence_layers": row_layers,
                }
                if vectors_root is not None:
                    item["recomputed_evidence"] = ev_rows
                gene_only_by_gene[human].append(item)
                gene_only_links.append(item)

    by_gene: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for lk in links:
        by_gene[lk["human_gene_id"]].append(lk)
    genes = []
    n_recomputed_links = 0
    for g in q["genes"]:
        claims_under: dict[tuple, dict[str, Any]] = {}
        for lk in by_gene.get(g["gene_id"], []):
            item = claims_under.setdefault((lk["claim_id"], lk["link_type"]), {
                "claim_id": lk["claim_id"], "paper_id": lk["paper_id"], "link_type": lk["link_type"],
                "status": LINK_STATUS, "grade": lk["grade"], "claim_gene_id": lk["claim_gene_id"],
                "disease_match": lk["disease_match"],
                "claim_verification": lk["claim_verification"], **{k: lk[k] for k in CLAIM_MARKS},
                "direction": lk["direction"], "significance": lk["significance"],
                "sources": [], "licence_layers": []})
            if _DISEASE_MATCH_PRECEDENCE.get(lk["disease_match"], 99) < _DISEASE_MATCH_PRECEDENCE.get(item["disease_match"], 99):
                item["disease_match"] = lk["disease_match"]
            item["sources"].append(lk["assertion"]["source"])
            item["licence_layers"] = sorted(set(item["licence_layers"]) | {lk["licence_layer"]}, key=LAYERS.index)
        single = [e for e in g["edges"] if e["source"] != AGGREGATE_SOURCE and e["score"] is not None]
        best = max(single, key=lambda e: e["score"]) if single else None
        gene_row = {**{k: v for k, v in g.items() if k not in ("rank_score", "rank_basis")},
                    "order_score": best["score"] if best else None, "order_source": best["source"] if best else None,
                    "linked_claims": list(claims_under.values())}
        gene_only = gene_only_by_gene.get(g["gene_id"], [])
        if vectors_root is not None:
            for item in gene_row["linked_claims"]:
                ev = eval_claim_evidence(item["claim_id"])
                item["recomputed_evidence"] = ev
                n_recomputed_links += len(ev)
            gene_row["gene_only_linked_claims"] = gene_only
            n_recomputed_links += sum(len(item["recomputed_evidence"]) for item in gene_only)
        elif gene_only:
            gene_row["gene_only_linked_claims"] = gene_only
        genes.append(gene_row)
    genes.sort(key=lambda g: (g["order_score"] is None, -(g["order_score"] or 0.0), g["gene_id"]))

    drugs = [d for d in q["drugs"] if d["targets"]]
    drugs_without_target = [
        {
            "drug_id": d["drug_id"],
            **({"source_id": d["source_id"]} if d.get("source_id") else {}),
            **({"source_ids": d["source_ids"]} if d.get("source_ids") else {}),
            "name": d["name"],
            "disease_links": d["disease_links"],
        }
        for d in q["drugs"]
        if not d["targets"]
    ]

    other_views = {}
    for other in LAYERS + ("combined",):
        if other != layer and (Path(views_dir) / f"edges_{other}.sqlite").is_file():
            oq = disease_query(views_dir, disease, layer=other)
            other_views[other] = {"genes_associated": len(oq["genes"]),
                                  "drug_to_gene_rows": sum(len(d["targets"]) for d in oq["drugs"])}

    def elsewhere(key: str) -> str:
        found = {k: v[key] for k, v in other_views.items() if v[key]}
        return ("; the same query finds some in other views in this folder: "
                + ", ".join(f"{k} {n}" for k, n in found.items()) if found
                else "; the same query finds none in any other view in this folder")

    n_under = len(under_disease)
    if not n_under:
        claims_reason = (f"no claim's context records {disease} as its disease ({DISEASE_MATCHING}); "
                         f"disease values seen: {dict(disease_values)}")
    elif not linked:
        claims_reason = (f"{n_under} claims record {disease} but none has a subject link to a gene associated with it "
                         f"in view {layer!r} (see claims_not_linked)")
    else:
        claims_reason = None

    def part(rows: list, layers_of: list[str], empty: str | None, **extra) -> dict[str, Any]:
        return {"rows": rows, "answered_by_layers": sorted(set(layers_of), key=LAYERS.index),
                "empty_reason": None if rows else empty, **extra}

    def affects_part(kind: str, what: str) -> dict[str, Any]:
        n_effect = sum(not _no_effect(c) for _, c, _ in linked)
        reason = claims_reason or (
            f"{len(linked)} linked claims, all reporting no effect (see studied_no_effect)" if not n_effect
            else f"{n_effect} linked claims reporting an effect, none with a resolved {what} (see unresolved.{kind})")
        return part(affects[kind], [r["licence_layer"] for r in affects[kind] + no_effect[kind]], reason,
                    studied_no_effect=no_effect[kind])

    parts = {
        "tissues_affected": affects_part("tissue", "anatomy"),
        "cell_types_affected": affects_part("cell_type", "cell type"),
        "genes_associated": part(genes, [e["licence_layer"] for g in genes for e in g["edges"]],
                                 f"no gene-to-disease assertion for {disease} in view {layer!r}"
                                 + elsewhere("genes_associated"), order_basis=GENE_ORDER_BASIS,
                                 n_without_order_score=sum(g["order_score"] is None for g in genes)),
        "genes_regulating": part(regulation, [r["licence_layer"] for r in regulation], claims_reason),
        "drugs": part(drugs, [t["licence_layer"] for d in drugs for t in d["targets"]],
                      f"no drug-to-gene target row for a drug linked to {disease} or one of its genes in view "
                      f"{layer!r}" + elsewhere("drug_to_gene_rows")),
    }
    link_verifs = {lk["claim_verification"] for lk in links}
    top_verif = next(iter(link_verifs)) if len(link_verifs) == 1 else ("mixed" if link_verifs else CLAIM_VERIFICATION)
    n_claims_linked_exact = sum(
        1 for _, c, _ in linked
        if any(lk["disease_match"] == DISEASE_MATCH for lk in subject_links[c["claim_id"]])
    )
    n_claims_linked_resolved_label = sum(
        1 for _, c, _ in linked
        if not any(lk["disease_match"] == DISEASE_MATCH for lk in subject_links[c["claim_id"]])
        and any(lk["disease_match"] == DISEASE_MATCH_ALIAS for lk in subject_links[c["claim_id"]])
    )
    n_claims_linked_parent_match = len(linked) - n_claims_linked_exact - n_claims_linked_resolved_label
    repo = find_repo_root()
    raw_by_pid: dict[str, dict[str, Any]] = {}
    if v02_entries is not None:
        raw_v02_entries = list(v02_entries)
    else:
        entry_ids = {e["paper_id"] for e in entries}
        for e in entries:
            edir = e.get("dir")
            if edir and (Path(edir) / "paper.yaml").is_file():
                entry_version(Path(edir))
                raw_entry = read_entry(Path(edir), reg, repo)
                raw_by_pid[raw_entry["paper_id"]] = raw_entry
        papers_path = Path(papers_root)
        if papers_path.is_dir():
            for p_yaml in sorted(papers_path.rglob("paper.yaml")):
                entry_version(p_yaml.parent)
                raw_entry = read_entry(p_yaml.parent, reg, repo)
                if raw_entry["paper_id"] in entry_ids and raw_entry["paper_id"] not in raw_by_pid:
                    raw_by_pid[raw_entry["paper_id"]] = raw_entry
        raw_v02_entries = [raw_by_pid[pid] for pid in sorted(raw_by_pid)]

    recomputed_map: dict[tuple[str, str], list[dict[str, Any]]] = (
        {k: list(v) for k, v in recomputed_by_claim.items()}
        if recomputed_by_claim is not None
        else {}
    )
    if recomputed_by_claim is None and raw_v02_entries:
        s1_dirs = [Path(e["dir"]) for e in raw_v02_entries if e.get("dir") and Path(e["dir"]).is_dir()]
        for k, recs in stage1_claim_evidence_for_dirs(s1_dirs, repo_root=repo, claim_statuses=resolved_statuses).items():
            recomputed_map.setdefault(k, []).extend(recs)
    if vectors_root is not None:
        for re_entry in raw_v02_entries:
            pid = re_entry["paper_id"]
            for item in re_entry["claims"]:
                cid = item["claim_id"]
                if cid not in claim_lookup:
                    continue
                for ev in eval_claim_evidence(cid):
                    dlabel = ev["directional_label"]
                    if dlabel == "agrees":
                        dag = "agrees"
                    elif dlabel == "opposite direction":
                        dag = "disagrees"
                    elif dlabel == "no support":
                        dag = "null_vs_claimed"
                    else:
                        dag = "not_comparable"
                    recomputed_map.setdefault((pid, cid), []).append({
                        "source": "vector_link_reproduction",
                        "paper_id": pid,
                        "claim_id": cid,
                        "contrast_id": ev["contrast_id"],
                        "verification_status": status_of(pid, cid),
                        "direction_agreement": dag,
                        "directional_label": dlabel,
                    })

    under_disease_claim_ids = {c["claim_id"] for _, c, _ in under_disease}
    disease_two_paper_edges: list[dict[str, Any]] = []
    if raw_v02_entries:
        def _edge_matches_imported(src: str, tgt: str, nodes: Any) -> bool:
            for nid in (src, tgt):
                node_obj = nodes.get(nid) if isinstance(nodes, Mapping) else None
                cand = (
                    str(node_obj["key"])
                    if isinstance(node_obj, Mapping)
                    and node_obj.get("has_registry_id")
                    and node_obj.get("kind") == "gene"
                    else (nid.split(":", 1)[1] if nid.startswith(("gene:", "rna:", "protein:")) else nid)
                )
                if cand in associated:
                    return True
                if reg.exists(cand, {"gene"}) and any(h in associated for h in gene_matches(reg, cand)):
                    return True
            return False

        def _matches_disease_endpoint(node_id: str) -> bool:
            if node_id == disease:
                return True
            if node_id.startswith((
                "gene:", "rna:", "protein:", "cell_type:", "tissue:",
                "measured_outcome:", "gene_set:", "drug_or_perturbation:",
                "other:", "perturbation:",
            )):
                return False
            raw_curie = node_id[len("disease:"):] if node_id.startswith("disease:") else node_id
            norm_curie = normalise_curie(raw_curie)
            if not isinstance(norm_curie, str) or not norm_curie:
                return False
            if norm_curie.casefold() == disease.casefold():
                return True
            if reg is None:
                return False
            cand: str | None = None
            if reg.exists(norm_curie, {"disease"}):
                cand = norm_curie
            elif ":" in norm_curie:
                pfx, local = norm_curie.split(":", 1)
                upper_curie = f"{pfx.upper()}:{local}"
                if reg.exists(upper_curie, {"disease"}):
                    cand = upper_curie
            if cand is None:
                cand = _resolve_context_disease_state(raw_curie, reg, ds_cache)[0]
            if cand is not None:
                return _match_disease_id(cand, disease, reg, ancestor_cache) is not None
            return False

        if precomputed_two_paper is not None and vectors_root is None and precomputed_nodes is not None:
            all_two_paper = [
                {
                    **edge,
                    "matches_imported_edge": _edge_matches_imported(
                        str(edge["source"]), str(edge["target"]), precomputed_nodes
                    ),
                }
                for edge in precomputed_two_paper
            ]
        else:
            seen_ds = dataset_ids_seen(raw_v02_entries)
            years_by_paper = {e["paper_id"]: e["paper"].get("year") for e in raw_v02_entries}
            authors_by_paper = {e["paper_id"]: e["paper"].get("authors") for e in raw_v02_entries}
            retracted_pids = {e["paper_id"] for e in raw_v02_entries if e["paper"].get("retracted")}
            normal_rows = [
                {
                    **r,
                    "paper_retracted": r["paper_id"] in retracted_pids,
                    "verification_status": status_of(r["paper_id"], r["claim_id"]),
                }
                for e in raw_v02_entries
                for r in normal_claim_rows(e, seen_ds[e["paper_id"]])
            ]
            all_two_paper = build_two_paper_edges(
                normal_rows,
                years_by_paper,
                reg,
                authors_by_paper=authors_by_paper,
                recomputed_by_claim=recomputed_map,
                imported_checker=_edge_matches_imported,
                repo_root=repo,
            )
        for edge in all_two_paper:
            ctx_diseases = edge["context"].get("disease") or []
            matches_ctx = any(
                _match_disease_id(
                    _resolve_context_disease_state(d, reg, ds_cache)[0],
                    disease,
                    reg,
                    ancestor_cache,
                )
                is not None
                for d in ctx_diseases
            )
            matches_end = _matches_disease_endpoint(edge["source"]) or _matches_disease_endpoint(edge["target"])
            edge_cids = {cid for p in edge["papers"] for cid in p["claim_ids"]}
            if matches_ctx or matches_end or (edge_cids & under_disease_claim_ids):
                disease_two_paper_edges.append(edge)

    out = {
        "disease_id": disease, "disease_name": reg.get(disease)["name"], "view": layer, "layers": view_layers,
        "licence_label": q["licence_label"], "disease_matching": DISEASE_MATCHING,
        "claim_layer": CLAIM_LAYER, "claim_verification": top_verif, "link_status": LINK_STATUS,
        "n_papers": len(entries), "n_claims": n_claims, "disease_values_seen": dict(disease_values),
        "n_claims_recording_disease": n_under, "n_claims_linked": len(linked),
        "n_claims_linked_exact": n_claims_linked_exact,
        "n_claims_linked_resolved_label": n_claims_linked_resolved_label,
        "n_claims_linked_parent_match": n_claims_linked_parent_match,
        "n_claims_observed": len(observed_ids),
        "n_claims_disease_context": len(disease_context_links),
        "n_gene_only_claims": len(gene_only_claim_ids),
        "n_excluded_gene_only_claims": len(excluded_gene_only_claims),
        "n_two_paper_edges": len(disease_two_paper_edges),
        "parts": parts, "n_drugs_on_associated_genes": sum(
            any(t["target_associated_in_view"] for t in d["targets"]) for d in drugs),
        "drugs_linked_without_target": drugs_without_target, "links": links,
        "disease_context_links": disease_context_links,
        "gene_only_links": gene_only_links,
        "two_paper_edges": disease_two_paper_edges,
        "excluded_gene_only_claims": excluded_gene_only_claims,
        "claims_not_linked": not_linked, "unresolved": unresolved, "entry_problems": entry_problems,
        "claims_without_disease": [c for c in without_disease if c["claim_id"] not in gene_only_claim_ids],
        "open_questions": open_questions,
        "other_views": other_views,
        "normalisation": report([c for e in entries for c in e.get("changes", [])]),
    }
    if vectors_root is not None:
        out["recomputed_vectors_loaded"] = True
        out["n_recomputed_links"] = n_recomputed_links
    return out


def _format_model_entry(short: str, m: dict[str, Any]) -> str:
    if m["model_status"] != "estimable" or m["effect"] is None:
        return f"{short}={m['model_status']}"
    se_str = f"{m['std_error']:.3f}" if m["std_error"] is not None else "NA"
    p_str = f"{m['p_value']:.4g}" if m["p_value"] is not None else "NA"
    test_str = _test_description(m["n_case"], m["n_ref"])
    return f"{short}={m['effect']:+.3f} (SE={se_str}, p={p_str}, {test_str})"


def _render_recomputed_lines(ev_list: list[dict[str, Any]], indent: str = "        ") -> list[str]:
    out: list[str] = []
    for ev in ev_list:
        feat = f"{ev['feature_name']} ({ev['feature_id']})" if ev["feature_name"] else ev["feature_id"]
        out.append(
            f"{indent}recomputed [{ev['contrast_id']}] {feat} "
            f"(claimed {ev['claim_direction']}, link {ev['link_status']}/{ev['link_type']}):"
        )
        ctx = ev.get("claim_context")
        if isinstance(ctx, dict):
            ctx_bits: list[str] = []
            if ctx.get("assays"):
                ctx_bits.append(", ".join(ctx["assays"]))
            if ctx.get("model_system"):
                ctx_bits.append(ctx["model_system"])
            if ctx.get("age_or_stage"):
                ctx_bits.append(ctx["age_or_stage"])
            if ctx.get("qualifier_context"):
                ctx_bits.append(ctx["qualifier_context"])
            if ctx_bits:
                match_parts = []
                if ev.get("context_match"):
                    match_parts.append(f"context_match={ev['context_match']}")
                if ev.get("modality_match"):
                    match_parts.append(f"modality_match={ev['modality_match']}")
                match_suffix = ""
                if match_parts:
                    prefix = "proxy: " if ev.get("is_proxy") else ""
                    match_suffix = f" [{prefix}{', '.join(match_parts)}]"
                out.append(f"{indent}  claim context: {', '.join(ctx_bits)}{match_suffix}")
        verdict_bits = [f"verdict: {ev['agreement_label']}"]
        if ev["low_power_note"]:
            verdict_bits.append(ev["low_power_note"])
        alpha_src = ev.get("alpha_source")
        if alpha_src == "preregistered":
            verdict_bits.append(
                f"pre-registered alpha={ev['alpha']:.4g} (0.05/{ev['n_bonferroni_tests']}, two-sided pooled-variance t)"
            )
        elif alpha_src == "caller_specified":
            verdict_bits.append(
                f"caller-specified alpha={ev['alpha']:.4g} (0.05/{ev['n_bonferroni_tests']}, two-sided pooled-variance t)"
            )
        else:
            n_t = ev["n_bonferroni_tests"]
            claim_word = "linked claim" if n_t == 1 else "linked claims"
            verdict_bits.append(
                f"alpha={ev['alpha']:.4g} (0.05/{n_t}, post-hoc over {n_t} {claim_word}, two-sided pooled-variance t)"
            )
        if ev["rank_check"]:
            rc = ev["rank_check"]
            tail_label = rc["tail"].replace("_", " ")
            verdict_bits.append(
                f"rank check: {rc['status']} ({tail_label} {rc['percentile']:.2f}%, rank {rc['rank']}/{rc['n_estimable']})"
            )
        if ev.get("sex_caveat"):
            verdict_bits.append(f"sex caveat: {ev['sex_caveat']}")
        if ev["not_testable_reason"]:
            verdict_bits.append(f"reason: {ev['not_testable_reason']}")
        out.append(f"{indent}  " + " | ".join(verdict_bits))

        metric = ev["effect_metric"] or "effect"
        m_parts = [
            _format_model_entry(short, ev["models"][mid])
            for short, mid in (("m0", "m0_author"), ("m1", "m1_replicate_adjusted"), ("m2", "m2_composition_adjusted"))
        ]
        out.append(f"{indent}  models ({metric}): " + "; ".join(m_parts))
        if ev["receipt_flags"]:
            out.append(f"{indent}  flags: " + "; ".join(ev["receipt_flags"]))
    return out


def render_disease_view(result: dict[str, Any], n_genes: int = 10) -> str:
    p = result["parts"]
    claims_summary = (
        f"Claims: {result['n_claims']} in {result['n_papers']} papers; {result['n_claims_recording_disease']} "
        f"record this disease, {result['n_claims_linked']} link to it through a perturbed gene, "
        f"{result['n_claims_observed']} as an observation on a gene associated with it ({OBSERVED}: measured in "
        f"patients, samples or models with the disease, not an experiment on the gene)."
    )
    if result.get("n_claims_linked_parent_match"):
        claims_summary += (
            f" Parent-disease matches ({DISEASE_MATCH_PARENT}): {result['n_claims_linked_parent_match']}."
        )
    if result.get("n_claims_disease_context"):
        claims_summary += (
            f" Disease-context claims ({DISEASE_CONTEXT_GRADE}, via context.disease_state without a direct "
            f"disease-gene link): {result['n_claims_disease_context']}."
        )
    if result.get("recomputed_vectors_loaded") or result.get("n_gene_only_claims") or result.get("n_excluded_gene_only_claims"):
        excl_n = result.get("n_excluded_gene_only_claims", 0)
        excl_bit = f" Excluded by curated-genetic rule: {excl_n}." if excl_n else ""
        claims_summary += (
            f" Gene-only weaker-grade claims ({GENE_ONLY_GRADE}) attached under curated-genetic disease genes: "
            f"{result.get('n_gene_only_claims', 0)} (no disease recorded on context).{excl_bit}"
        )
    claims_summary += f" Disease values seen: {result['disease_values_seen']}."
    norm = result["normalisation"]
    if norm["n_claims_read"]:
        claims_summary += (
            f" Version 0.2 claims read: {norm['n_claims_read']}, {norm['n_claims_normalised']} put into normal form "
            f"({', '.join(f'{k} {n}' for k, n in norm['normalised'].items())}); left as written: "
            f"{', '.join(f'{k} {n}' for k, n in norm['not_normalised'].items())}."
        )
    lines = [f"=== {result['disease_name']} ({result['disease_id']}) in view '{result['view']}' "
             f"({result['licence_label']}) ===",
             claims_summary,
             f"Every link is {result['link_status']} and every claim {result['claim_verification']}. "
             f"Disease matching: {result['disease_matching']}."]

    def header(n: int, title: str, key: str) -> None:
        layers = ", ".join(p[key]["answered_by_layers"]) or "none"
        lines.append(f"\n{n}. {title}: {len(p[key]['rows'])} (answered by layers: {layers})")
        if p[key]["empty_reason"]:
            lines.append(f"  Empty in this view: {p[key]['empty_reason']}")

    def delivery(d: dict[str, Any]) -> str:
        methods = "; ".join(f"{x['experiment_id']} method: {x['method'] or 'not given'}"
                            + ("" if x["defined"] else " (experiment not defined)") for x in d["experiments"])
        return f"{d['claim_id']} [{d['perturbation_kind'] or 'kind not given'}, {d['model_system']}; {methods}]"

    for n, title, kind, key in ((1, "TISSUES AFFECTED", "tissue", "tissues_affected"),
                                (2, "CELL TYPES AFFECTED", "cell_type", "cell_types_affected")):
        header(n, title, key)
        for label, rows in (("", p[key]["rows"]), (f"{NO_EFFECT}: ", p[key]["studied_no_effect"])):
            for r in rows:
                match_bit = (
                    f", disease match {r['disease_match']}"
                    if r.get("disease_match") and r["disease_match"] != DISEASE_MATCH
                    else ""
                )
                lines.append(f"  - {label}{r['term_name']} ({r['term_id']}): {r['n_claims']} claims in {r['n_papers']} "
                             f"papers {r['claim_ids']}, {r['verification']}, gene match {', '.join(r['gene_grades'])}, "
                             f"layer {r['licence_layer']}{match_bit}")
                lines.append(f"      delivery: {'; '.join(delivery(d) for d in r['delivery'])}")
                lines.append(f"      tissue targeting: {r['tissue_targeting']}")
        if result["unresolved"][kind]:
            lines.append(f"  No row for {len(result['unresolved'][kind])} linked claims: "
                         + ", ".join(f"{u['claim_id']} ({u['value'] or 'none'}: {u['reason']})"
                                     for u in result["unresolved"][kind]))

    header(3, "GENES ASSOCIATED WITH THE DISEASE (backbone)", "genes_associated")
    genes = p["genes_associated"]["rows"]
    shown = [g for i, g in enumerate(genes) if i < n_genes or g["linked_claims"] or g.get("gene_only_linked_claims")]
    if genes:
        lines.append(f"  Ordered by {p['genes_associated']['order_basis']}"
                     + (f"; {p['genes_associated']['n_without_order_score']} genes have no such score and come last"
                        if p["genes_associated"]["n_without_order_score"] else ""))
    if len(shown) < len(genes):
        lines.append(f"  (top {n_genes} and every gene with linked claims; {len(genes) - len(shown)} more in --json)")
    for g in shown:
        srcs = ", ".join(f"{e['source']} ({e['licence_layer']})" for e in g["edges"])
        score = "no score" if g["order_score"] is None else f"{g['order_score']:.3f} from {g['order_source']}"
        gene_only_list = g.get("gene_only_linked_claims", [])
        claim_counts = ""
        if gene_only_list:
            claim_counts = f" [claims: {len(g['linked_claims'])} exact, {len(gene_only_list)} {GENE_ONLY_GRADE}]"
        lines.append(f"  - {g['symbol'] or 'no symbol given'} ({g['gene_id']}, {score}): {srcs}{claim_counts}")
        for c in g["linked_claims"]:
            match_bit = (
                f", {c['disease_match']}"
                if c.get("disease_match") and c["disease_match"] != DISEASE_MATCH
                else ""
            )
            lines.append(f"      claim {c['claim_id']} [{c['link_type']}, {c['status']}, {c['grade']}{match_bit}, "
                         f"{c['claim_verification']}, via {c['claim_gene_id']}, layer {'/'.join(c['licence_layers'])}; "
                         f"{c['claim_type']}, {c['asserted_strength']}, {c['author_certainty']}"
                         + (f"; direction {c['direction']}, significance {c['significance'] or 'not recorded'}"
                            if c["link_type"] == OBSERVED else "") + "]")
            if c.get("recomputed_evidence"):
                lines.extend(_render_recomputed_lines(c["recomputed_evidence"], indent="        "))
        for c in g.get("gene_only_linked_claims", []):
            lines.append(
                f"      claim {c['claim_id']} [{c['link_type']}, {c['disease_link']} (no disease recorded on context), "
                f"{c['status']}, {c['grade']}, {c['claim_verification']}, via {c['claim_gene_id']}, "
                f"layer {'/'.join(c['licence_layers'])}; "
                f"{c['claim_type']}, {c['asserted_strength']}, {c['author_certainty']}]"
            )
            if c.get("recomputed_evidence"):
                lines.extend(_render_recomputed_lines(c["recomputed_evidence"], indent="        "))

    header(4, "GENES REGULATING (what the disease gene's perturbation does, from claims)", "genes_regulating")
    for r in p["genes_regulating"]["rows"]:
        match_bit = (
            f", {r['disease_match']}"
            if r.get("disease_match") and r["disease_match"] != DISEASE_MATCH
            else ""
        )
        lines.append(f"  - {r['perturbation_kind'] or 'perturbation (kind not given)'} of {r['perturbed_gene_name']} "
                     f"({r['perturbed_gene_id']}; disease gene {', '.join(r['disease_genes'])}, {', '.join(r['gene_grades'])}{match_bit}) "
                     f"{r['predicate']} {r['object_name'] or r['object_id'] or 'no object id given'} "
                     f"({r['object_type']}), direction {r['direction']}"
                     + (f", qualifiers {r['qualifiers']}" if r["qualifiers"] else "")
                     + (f" [{NO_EFFECT}]" if r["studied_no_effect"] else "")
                     + f": {r['claim_ids']}, {r['verification']}")

    header(5, "DRUGS ACTING ON THESE GENES OR LINKED TO THE DISEASE, WITH TARGETS (backbone)", "drugs")
    if p["drugs"]["rows"]:
        lines.append(f"  {result['n_drugs_on_associated_genes']} act on a gene associated with the disease in this view")
    for d in p["drugs"]["rows"]:
        tg = ", ".join(f"{t['action']} {t['symbol'] or t['gene_id']} ({t['licence_layer']}"
                       + ("" if t["target_associated_in_view"] else ", gene not associated in this view") + ")"
                       for t in d["targets"])
        dl = ", ".join(sorted({l["source"] for l in d["disease_links"]})) or "none in this view"
        src_ids = d.get("source_ids") or ([d["source_id"]] if d.get("source_id") else [])
        extra_ids = [sid for sid in src_ids if sid != d["drug_id"]]
        id_label = (
            f"{d['drug_id']}, source {', '.join(extra_ids)}"
            if extra_ids
            else d["drug_id"]
        )
        lines.append(f"  - {d['name'] or 'no name given'} ({id_label}): targets [{tg}]; disease links [{dl}]")
    if result["drugs_linked_without_target"]:
        def _nolink_id_label(d: dict[str, Any]) -> str:
            sids = [sid for sid in (d.get("source_ids") or ([d["source_id"]] if d.get("source_id") else [])) if sid != d["drug_id"]]
            return f"{d['drug_id']}, source {', '.join(sids)}" if sids else d["drug_id"]

        lines.append(f"  Linked to the disease with no target row in this view: "
                     + ", ".join(f"{d['name']} ({_nolink_id_label(d)}; disease links "
                                 f"{', '.join(sorted({l['source'] for l in d['disease_links']}))})"
                                 for d in result["drugs_linked_without_target"]))

    if result.get("two_paper_edges"):
        tp_edges = result["two_paper_edges"]
        lines.append(f"\nTWO-PAPER EDGES ({len(tp_edges)}; paper-derived, separate from imported backbone)")
        for e in tp_edges:
            arrow = "->" if e["directed"] else "<->"
            recomp_txt = format_recomputed_support_summary(e.get("recomputed_support"))
            authors_txt = format_two_paper_shared_authors(e)
            rule_txt = format_two_paper_independence_rule(e.get("independence_rule"))
            lines.append(
                f"  - {e['source_label']} ({e['source']}) {arrow} {e['target_label']} ({e['target']}) "
                f"[{e['predicate_family']}] | {e['n_independent_papers']} independent papers "
                f"({', '.join(e['paper_ids'])}) | rule: {rule_txt} | "
                f"direction: {e['direction_status']} ({', '.join(e['directions'])}) | "
                f"{recomp_txt} | shared authors: {authors_txt}"
            )
    if result.get("open_questions"):
        lines.append(f"\nOPEN QUESTIONS ({len(result['open_questions'])})")
        for oq in result["open_questions"]:
            subj = oq["subject"].get("label") or oq["subject"].get("target") or oq["subject"].get("id") or "subject"
            obj = oq["object"].get("label") or oq["object"].get("target") or oq["object"].get("id") or "object"
            lines.append(f"  - [{oq['claim_id']}] ({oq['paper_id']}) {subj} {oq['predicate']} {obj} [not_stated]")
    if result["claims_not_linked"]:
        lines.append(f"\nClaims recording the disease but not linked: {len(result['claims_not_linked'])}")
        lines += [f"  - {c['claim_id']}: {c['reason']}" for c in result["claims_not_linked"]]
    if result["claims_without_disease"]:
        lines.append(f"\nClaims left out because {NO_DISEASE}: {len(result['claims_without_disease'])}")
        lines.append("  " + ", ".join(c["claim_id"] for c in result["claims_without_disease"]))
    if result.get("excluded_gene_only_claims"):
        excl = result["excluded_gene_only_claims"]
        lines.append(f"\nGene-only claims excluded by curated-genetic rule: {len(excl)}")
        for e in excl:
            gene_label = f"{e['symbol']} ({e['gene_id']})" if e.get("symbol") else e["gene_id"]
            lines.append(f"  - {e['claim_id']} on {gene_label} [sources: {', '.join(e['sources'])}]: {e['reason']}")
    if result["entry_problems"]:
        lines.append(f"\nEntry problems: {len(result['entry_problems'])}")
        lines += [f"  - {c['claim_id']} {c['field']} = {c['found']}: {c['problem']}" for c in result["entry_problems"]]
    return "\n".join(lines)
