"""Nightly/local compiler: builds SQLite database, empirical specificity priors, and Question Views.

KAN-105 scope ruling (2026-12-10): verified-only headline filtering (`VERIFIED_STATUSES`) applies to
`compile_map` headline rollups/summaries and `render_question_view`, while `/map/` (`a4b.site.claims_map`,
`a4b_map.sqlite`, and site pages) continues showing all merged claims with verification badges.
"""

from __future__ import annotations

from a4b._sqlite import sqlite3  # must precede pyarrow
from collections.abc import Iterable
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from a4b._common import CHEMBL_ID_RE, normalise_chebi_id, normalise_chembl_id
from a4b.claim_identity import (  # noqa: F401
    CLAIM_EQUIVALENCE_JOBS,
    CLAIM_ID_KINDS,
    CLAIM_NODE_KIND_LABELS,
    CLAIM_NODE_KINDS,
    CLAIM_OPTIONAL_ID_KINDS,
    CLAIM_STRICT_ID_KINDS,
    _attach_label_form_cue,
    _collect_participant_ids,
    _fold_claim_label,
    _is_missing_scalar,
    _is_unresolved_id,
    _resolve_end,
    _resolve_gene_label_ids,
    blind_pass_finding_key,
    build_two_paper_edges,
    claim_end,
    claim_link_key,
    claim_node,
    claim_pair_independence,
    claim_thing,
    claims_equivalent,
    dataset_ids_seen,
    explain_claim_equivalence,
    within_entry_possible_duplicates,
)
from a4b.data_tables import stage1_claim_evidence_for_dirs
from a4b.imports import (
    AGGREGATOR, LAYERS, REQUIRED, SCHEMAS, SOURCE_TIERS, STRICTNESS, load_licence_table, normalise_curie,
    prepare_out_dir, read_regular_file, read_table, strictest, write_bytes_new,
)
from a4b.models import LARGE_SHIFT_STATUS, LOW_N_STATUS
from a4b.normaliser import check_unique_paper_ids, entry_version, read_entry, report, term_of
from a4b.registry import Registry, find_repo_root, validate_prior_value
from a4b.schema_v02 import qualified_id
from a4b.verification import (
    DEFAULT_VERIFICATION_STATUS,
    VERIFICATION_LABELS,
    VERIFICATION_STATUSES,
    resolve_papers_verification_statuses,
)

VERIFIED_STATUSES = frozenset({"machine_verified", "reader_verified"})

PAPER_COLUMNS = ["paper_id", "title", "year", "access_status", "retracted"]
CLAIM_COLUMNS = [
    "claim_id", "paper_id", "subject_json", "predicate", "object_id", "direction",
    "magnitude", "reported_stats_json", "context_id", "backed_by", "quote_or_anchor",
    "verification_status",
]
CONTRAST_COLUMNS = [
    "contrast_id", "dataset_id", "modality", "species", "question_title", "unit_of_replication",
    "donor_pool_id", "shared_control_group_id",
]
SPECIFICITY_STRATA_COLUMNS = [
    "modality", "species", "n_valid_m1_contrasts", "n_independent_groups", "min_contrasts_required",
    "prior_source", "is_placeholder", "n_observations", "n_generic_responder_rows",
]
LINK_COLUMNS = [
    "paper_id", "claim_id", "verification_status", "contrast_id", "link_status", "link_type",
    "variable_match", "context_match", "modality_match", "feature_id", "notes",
    "direction_agreement", "reproduction_status", "reproduction_detail",
]
NORMAL_CLAIM_COLUMNS = [
    "claim_id", "paper_id", "claim_key", "subject_json", "predicate", "object_json", "direction", "significance",
    "claim_type", "normalised", "dataset_ids", "named_dataset_ids", "entry_dataset_ids", "verification_status",
]
METHOD_CLAIM_COLUMNS = [
    "claim_id", "paper_id", "method_label", "method_version", "comparator_label", "comparator_version",
    "comparison_outcome", "task_label", "target_entity_id", "target_entity_label", "assay_ref",
    "significance", "evaluation_split", "split_notes", "is_authors_own_method", "context_id",
    "backed_by", "dataset_count", "quote_or_anchor", "verification_status",
]
METHOD_METRIC_COLUMNS = [
    "claim_id", "paper_id", "metric_index", "name", "higher_is_better", "method_value",
    "comparator_value", "delta", "unit", "uncertainty_json", "p_value_json", "p_adjust_json",
    "read_from_figure", "approximate",
]
HOUSE_MODEL_EVIDENCE_COLUMNS = [
    "claim_id", "paper_id", "setting", "relation", "note",
]
TWO_PAPER_EDGE_COLUMNS = [
    "edge_key", "edge_kind", "source", "target", "source_label", "target_label", "directed",
    "predicate_family", "predicate_family_label", "context_json", "n_claims", "n_papers",
    "n_independent_papers", "paper_ids_json", "papers_json", "directions_json", "directions_agree",
    "direction_status", "direction_counts_json", "independence_rule", "shared_authors_json",
    "recomputed_supported", "recomputed_status", "recomputed_support_json",
]


def _claim_verification_status(
    claim_statuses: dict[str, str],
    paper_id: str,
    claim_id: str,
) -> str:
    qid = qualified_id(paper_id, claim_id)
    status = claim_statuses.get(qid, DEFAULT_VERIFICATION_STATUS)
    if status not in VERIFICATION_STATUSES:
        raise ValueError(f"unknown claim verification status {status!r} for {qid}")
    return status


def _verification_bucket(status: str) -> str:
    if status in VERIFIED_STATUSES:
        return "verified"
    if status == "disputed":
        return "disputed"
    if status == "unverified":
        return "unverified"
    raise ValueError(f"unknown claim verification status {status!r}")


def _count_by_verification_status(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {status: 0 for status in VERIFICATION_STATUSES}
    for row in rows:
        raw = row.get("verification_status")
        status = DEFAULT_VERIFICATION_STATUS if raw is None else str(raw)
        if status not in counts:
            raise ValueError(f"unknown claim verification status {status!r}")
        counts[status] += 1
    return counts


def _is_mapped_obs(obs_df: pd.DataFrame) -> pd.Series:
    """Boolean mask selecting mapped observations (excluding UNRESOLVED: and mapped=False rows)."""
    fids = obs_df["feature_id"].astype(str)
    mask = ~fids.str.startswith("UNRESOLVED:")
    if "mapped" in obs_df.columns:
        mapped_col = obs_df["mapped"]
        mask = mask & (mapped_col.isna() | mapped_col.astype(bool))
    return mask


def _link_model_comparison(obs_df: pd.DataFrame, contrast_id: str, feature_id: str) -> str:
    if obs_df.empty:
        return "n/a"
    sub = obs_df[
        (obs_df["contrast_id"] == contrast_id)
        & (obs_df["feature_id"] == feature_id)
        & _is_mapped_obs(obs_df)
    ]
    if sub.empty:
        return "n/a"
    by_model = sub.set_index("model_id")
    m0 = by_model.loc["m0_author"] if "m0_author" in by_model.index else None
    m1 = by_model.loc["m1_replicate_adjusted"] if "m1_replicate_adjusted" in by_model.index else None
    if m0 is None or m1 is None or not np.isfinite(float(m0["effect"])):
        return "n/a"
    return classify_model_comparison(
        float(m0["effect"]), float(m0["std_error"]), float(m1["effect"]), float(m1["std_error"])
    )


def _format_claim_line(cl: dict[str, Any], ents_df: pd.DataFrame) -> str:
    oname = ents_df.loc[cl["object_id"], "name"] if cl["object_id"] in ents_df.index else cl["object_id"]
    vstat = cl["verification_status"]
    return (
        f"  - [{cl['claim_id']}] [{vstat}] {cl['predicate']} -> {oname} ({cl['direction']}) "
        f"| Backed by: {cl['backed_by']}"
    )


def _link_row_verification_status(
    lk: Any,
    has_status_col: bool,
    claim_status_by_key: dict[tuple[str, str], str],
) -> str:
    raw = lk.get("verification_status") if has_status_col else None
    raw_present = raw is not None and not (isinstance(raw, float) and math.isnan(raw))
    if raw_present:
        if not isinstance(raw, str) or raw not in VERIFICATION_STATUSES:
            raise ValueError(f"unknown link verification status {raw!r} for {lk['claim_id']}")
    pid = str(lk["paper_id"])
    cid = str(lk["claim_id"])
    claim_st = claim_status_by_key.get(
        (pid, cid),
        claim_status_by_key.get((pid, qualified_id(pid, cid))),
    )
    if claim_st is not None:
        if raw_present and raw != claim_st:
            raise ValueError(
                f"link verification_status {raw!r} disagrees with claim status {claim_st!r} for {pid}/{cid}"
            )
        return claim_st
    if raw_present:
        return raw
    return DEFAULT_VERIFICATION_STATUS


def method_performance_rows(
    entry: dict[str, Any],
    claim_statuses: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Rows of `method_performance_claims` for one entry read by a4b.normaliser.read_entry."""
    rows = []
    for item in entry.get("method_performance_claims", []):
        cl = item["stored"]
        method = cl["method"]
        comp = cl.get("comparator") or {}
        task = cl["task"]
        target = task.get("target_entity") or {}
        row = {
            "claim_id": item["claim_id"],
            "paper_id": entry["paper_id"],
            "method_label": method["label"],
            "method_version": method.get("version"),
            "comparator_label": comp.get("label"),
            "comparator_version": comp.get("version"),
            "comparison_outcome": cl["comparison_outcome"],
            "task_label": task["label"],
            "target_entity_id": target.get("id"),
            "target_entity_label": target.get("label"),
            "assay_ref": task.get("assay_ref"),
            "significance": cl["significance"],
            "evaluation_split": cl["evaluation_split"],
            "split_notes": cl.get("split_notes"),
            "is_authors_own_method": cl.get("is_authors_own_method"),
            "context_id": cl["context_id"],
            "backed_by": ",".join(cl["backed_by"]),
            "dataset_count": cl.get("dataset_count"),
            "quote_or_anchor": cl["locator"].get("quote") or cl["locator"].get("short_anchor") or "",
        }
        if claim_statuses is not None:
            row["verification_status"] = _claim_verification_status(claim_statuses, entry["paper_id"], item["claim_id"])
        rows.append(row)
    return rows


def method_metric_rows(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of `method_performance_metrics` for one entry read by a4b.normaliser.read_entry."""
    rows = []
    for item in entry.get("method_performance_claims", []):
        cl = item["stored"]
        for idx, m in enumerate(cl["metrics"]):
            rows.append({
                "claim_id": item["claim_id"],
                "paper_id": entry["paper_id"],
                "metric_index": idx,
                "name": m["name"],
                "higher_is_better": m["higher_is_better"],
                "method_value": m.get("method_value"),
                "comparator_value": m.get("comparator_value"),
                "delta": m.get("delta"),
                "unit": m.get("unit"),
                "uncertainty_json": json.dumps(m["uncertainty"], sort_keys=True) if m.get("uncertainty") is not None else None,
                "p_value_json": json.dumps(m["p_value"], sort_keys=True) if m.get("p_value") is not None else None,
                "p_adjust_json": json.dumps(m["p_adjust"], sort_keys=True) if m.get("p_adjust") is not None else None,
                "read_from_figure": m.get("read_from_figure"),
                "approximate": m.get("approximate"),
            })
    return rows


def house_model_evidence_rows(entry: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows of `house_model_evidence` for one entry read by a4b.normaliser.read_entry."""
    rows = []
    for item in entry.get("method_performance_claims", []):
        cl = item["stored"]
        for ref in cl.get("house_model_setting_ref") or []:
            rows.append({
                "claim_id": item["claim_id"],
                "paper_id": entry["paper_id"],
                "setting": ref["setting"],
                "relation": ref["relation"],
                "note": ref.get("note"),
            })
    return rows


def normal_claim_rows(
    entry: dict[str, Any],
    seen: list[str],
    claim_statuses: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The rows of `claims_normalised` for one entry read by a4b.normaliser.read_entry, given the dataset IDs seen in
    it (`dataset_ids_seen`).

    dataset_ids is a JSON list of the dataset IDs of the experiments behind the claim, or None when one of those
    experiments names no dataset or a dataset without an ID, so that the data behind the claim are not all known.
    named_dataset_ids lists the dataset IDs that are named behind the claim, all of them or some. entry_dataset_ids
    is `seen`, the same on every row of the entry."""
    used = {x["experiment_id"]: [d.get("dataset_id") for d in x.get("datasets") or []] for x in entry["experiments"]}
    rows = []
    for item in entry["claims"]:
        normal = item["normal"]
        behind = [used[eid] for eid in normal["backed_by"]]
        row = {
            "claim_id": item["claim_id"], "paper_id": entry["paper_id"], "claim_key": item["key"],
            "subject_json": json.dumps(normal["subject"], sort_keys=True),
            "predicate": normal["predicate"],
            "object_json": json.dumps(normal["object"], sort_keys=True),
            "direction": normal["direction"],
            "significance": normal.get("significance"),
            "claim_type": normal["claim_type"],
            "normalised": ",".join(c["kind"] for c in item["changes"]),
            "dataset_ids": json.dumps(sorted({i for ids in behind for i in ids}))
            if all(ids and all(ids) for ids in behind) else None,
            "named_dataset_ids": json.dumps(sorted({i for ids in behind for i in ids if i})),
            "entry_dataset_ids": json.dumps(seen),
        }
        if claim_statuses is not None:
            row["verification_status"] = _claim_verification_status(claim_statuses, entry["paper_id"], item["claim_id"])
        rows.append(row)
    return rows


REPRO_EXACT_REL_TOL = 0.10
REPRO_APPROX_REL_TOL = 0.50
REPRO_SCALE_FLOOR = 1e-6
_REPRO_EPS = 1e-6
_REPRO_ZERO_TOL = 1e-12
_PLAIN_FLOAT_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_UNPAIRED_TWOGROUP_TTEST_RE = re.compile(
    r"^(?:(?:unpaired|two[- ]sample|independent(?:[- ]samples?)?|student(?:'?s)?|ols)[\s_]+){0,2}"
    r"t(?:[-_\s]*test)?$",
    re.IGNORECASE,
)
_LOG2_EFFECT_KEYS = ("log2fc", "log2FC", "log2_fc", "log2_fold_change")
_RAW_DIFF_KEYS = ("mean_diff", "mean_difference")
_OTHER_SCALE_EFFECT_KEYS = frozenset({
    "log_fc",
    "ln_fc",
    "effect",
    "effect_size",
    "beta",
    "mean_beta_difference",
    "cohens_d",
    "cohens_dz",
    "smd",
    "hedges_g",
    "unstandardized_b",
    "slope",
    "fold_change",
    "mean_diff",
    "mean_difference",
    "log2fc",
    "log2FC",
    "log2_fc",
    "log2_fold_change",
})


def _parse_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, (bool, np.bool_)):
        return None
    if isinstance(val, (int, float, np.integer, np.floating)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, str):
        s = val.strip()
        if _PLAIN_FLOAT_RE.fullmatch(s):
            f = float(s)
            return f if math.isfinite(f) else None
    return None


def _is_measured(measured: Any) -> bool:
    if measured is None:
        return True
    if isinstance(measured, (bool, np.bool_)):
        return bool(measured)
    if isinstance(measured, (int, float, np.integer, np.floating)):
        f = float(measured)
        return math.isfinite(f) and f != 0.0
    if isinstance(measured, str):
        return measured.strip().lower() not in {"false", "0", "no", ""}
    return bool(measured)


def _parse_reported_stats(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _apply_claim_sign(val: float, claim_direction: str | None) -> float:
    """Sign an unsigned positive reported value negative when the claim states a decrease."""
    if claim_direction == "decrease" and val > 0.0:
        return -val
    return val


def _extract_claimed_quantity(
    claim_direction: str | None,
    claimed_magnitude: Any,
    stats: dict[str, Any],
    effect_metric: str | None,
) -> tuple[float | None, str | None, str | None]:
    """Return ``(claimed_value, compared_quantity, reason)`` matching only m0's declared scale."""
    if effect_metric == "log2FC":
        for key in _LOG2_EFFECT_KEYS:
            val = _parse_finite_float(stats.get(key))
            if val is not None:
                return _apply_claim_sign(val, claim_direction), "effect", None

        if "fold_change" in stats:
            fc = _parse_finite_float(stats.get("fold_change"))
            if fc is not None and fc > 0.0:
                if claim_direction == "increase" and fc >= 1.0:
                    return math.log2(fc), "effect", None
                if claim_direction == "decrease" and fc <= 1.0:
                    return math.log2(fc), "effect", None
                if claim_direction == "null" and fc == 1.0:
                    return 0.0, "effect", None
                return None, None, "statistics present, not comparable (ambiguous fold_change for claim direction)"
    elif effect_metric in {"mean_difference", "SMD_or_diff"}:
        for key in _RAW_DIFF_KEYS:
            val = _parse_finite_float(stats.get(key))
            if val is not None:
                return _apply_claim_sign(val, claim_direction), "effect", None
    elif effect_metric == "hedges_g":
        val = _parse_finite_float(stats.get("hedges_g"))
        if val is not None:
            return _apply_claim_sign(val, claim_direction), "effect", None

    test_str = str(stats.get("test") or "").strip()
    t_val = _parse_finite_float(stats.get("t_value"))
    stat_val = _parse_finite_float(stats.get("statistic"))
    if test_str and _UNPAIRED_TWOGROUP_TTEST_RE.fullmatch(test_str):
        chosen = t_val if t_val is not None else stat_val
        if chosen is not None:
            return _apply_claim_sign(chosen, claim_direction), "t_statistic", None

    if t_val is not None and not test_str:
        return None, None, "statistics present, not comparable (t_value without named unpaired two-group t-test)"
    if stat_val is not None or t_val is not None:
        if test_str:
            return None, None, f"statistics present, not comparable (test {test_str!r} is not an unpaired two-group t-test)"
        return None, None, "statistics present, not comparable (statistic without named unpaired two-group t-test)"

    mismatched = [k for k in _OTHER_SCALE_EFFECT_KEYS if k in stats]
    if mismatched:
        return None, None, f"statistics present, not comparable (scale {mismatched[0]!r} does not match m0 {effect_metric!r})"
    if stats:
        return None, None, "statistics present, not comparable (no declared-scale effect or unpaired t-statistic)"
    if claimed_magnitude is not None and (not isinstance(claimed_magnitude, str) or claimed_magnitude.strip()):
        return None, None, "statistics present, not comparable (bare magnitude has no declared scale)"
    return None, None, "no quantitative claimed statistics"


def classify_claim_reproduction(
    claim_direction: str | None,
    claimed_magnitude: Any,
    reported_stats: dict[str, Any] | str | None,
    observed_effect: float | None,
    observed_std_error: float | None = None,
    *,
    observed_p_value: float | None = None,
    effect_metric: str | None = None,
    model_status: str | None = None,
    measured: Any = True,
    link_status: str | None = None,
    link_type: str | None = None,
    modality_match: str | None = None,
    context_match: str | None = None,
    test_name: str | None = None,
) -> dict[str, Any]:
    """Compare a claim against same-data ``m0_author`` output using tight numerical tolerances.

    Never uses 95% CI inclusion. Only ``model_status == "estimable"`` rows on exact same-experiment,
    same-modality, exact-context links are judged, and only metrics declared on ``m0``'s scale are compared.
    Returns ``direction_agreement`` in ``{"agrees", "disagrees", "null_vs_claimed", "not_comparable"}`` and
    ``reproduction_status`` in
    ``{"reproduced_exact", "approximate_reconstruction", "not_reproduced", "not_applicable", "not_computable"}``.
    """
    obs_eff = _parse_finite_float(observed_effect)
    obs_se = _parse_finite_float(observed_std_error)
    obs_p = _parse_finite_float(observed_p_value)
    measured_ok = _is_measured(measured)
    model_status_clean = (
        None
        if (model_status is None or (isinstance(model_status, float) and math.isnan(model_status)))
        else str(model_status)
    )
    status_ok = model_status_clean is None or model_status_clean == "estimable"
    m0_estimable = obs_eff is not None and measured_ok and status_ok

    if not m0_estimable:
        dir_agree = "not_comparable"
    elif claim_direction == "increase":
        dir_agree = "null_vs_claimed" if obs_eff == 0.0 else ("agrees" if obs_eff > 0.0 else "disagrees")
    elif claim_direction == "decrease":
        dir_agree = "null_vs_claimed" if obs_eff == 0.0 else ("agrees" if obs_eff < 0.0 else "disagrees")
    elif claim_direction == "null":
        if obs_p is not None and obs_p < 0.05 and abs(obs_eff) > _REPRO_ZERO_TOL:
            dir_agree = "disagrees"
        elif abs(obs_eff) <= _REPRO_ZERO_TOL or (obs_p is not None and obs_p >= 0.05):
            dir_agree = "agrees"
        else:
            dir_agree = "not_comparable"
    else:
        dir_agree = "not_comparable"

    is_proxy = (
        link_status == "proxy_only"
        or (link_type is not None and link_type != "same_experiment")
        or (modality_match is not None and modality_match != "same")
        or (context_match is not None and context_match != "exact")
    )
    if is_proxy:
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_applicable",
            "claimed_value": None,
            "observed_value": obs_eff if m0_estimable else None,
            "compared_quantity": None,
            "detail": (
                f"non-reproduction link ({link_status or 'unknown'}/{link_type or 'unknown'}, "
                f"modality={modality_match or 'unknown'}, context={context_match or 'unknown'})"
            ),
        }

    if not measured_ok:
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_computable",
            "claimed_value": None,
            "observed_value": None,
            "compared_quantity": None,
            "detail": "m0_author feature was not measured",
        }
    if not status_ok:
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_computable",
            "claimed_value": None,
            "observed_value": None,
            "compared_quantity": None,
            "detail": f"m0_author model_status is {model_status_clean!r} (only 'estimable' is judged)",
        }
    if obs_eff is None:
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_computable",
            "claimed_value": None,
            "observed_value": None,
            "compared_quantity": None,
            "detail": "m0_author observation missing or not estimable",
        }

    stats = _parse_reported_stats(reported_stats)
    claimed_val, quantity, reason = _extract_claimed_quantity(claim_direction, claimed_magnitude, stats, effect_metric)
    if claimed_val is None or quantity is None:
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_computable",
            "claimed_value": None,
            "observed_value": obs_eff,
            "compared_quantity": None,
            "detail": reason or "no quantitative claimed statistics",
        }

    if quantity == "t_statistic":
        if effect_metric == "hedges_g":
            return {
                "direction_agreement": dir_agree,
                "reproduction_status": "not_computable",
                "claimed_value": claimed_val,
                "observed_value": None,
                "compared_quantity": quantity,
                "detail": "m0_author effect_metric 'hedges_g' cannot reconstruct OLS t-statistic from effect / std_error",
            }
        if test_name and str(test_name).startswith("ols_multi_level"):
            return {
                "direction_agreement": dir_agree,
                "reproduction_status": "not_computable",
                "claimed_value": claimed_val,
                "observed_value": None,
                "compared_quantity": quantity,
                "detail": (
                    f"m0_author test {test_name!r} pools variance across all levels and cannot reconstruct "
                    "a two-group unpaired t-statistic from effect / std_error"
                ),
            }
        if obs_se is None or obs_se <= 0.0:
            return {
                "direction_agreement": dir_agree,
                "reproduction_status": "not_computable",
                "claimed_value": claimed_val,
                "observed_value": None,
                "compared_quantity": quantity,
                "detail": "m0_author std_error missing or non-positive for t-statistic comparison",
            }
        obs_val = obs_eff / obs_se
    else:
        obs_val = obs_eff

    if dir_agree in ("disagrees", "null_vs_claimed"):
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_reproduced",
            "claimed_value": claimed_val,
            "observed_value": obs_val,
            "compared_quantity": quantity,
            "detail": f"{quantity}: claimed={claimed_val:.4g}, m0={obs_val:.4g} (direction {dir_agree})",
        }

    if claimed_val != 0.0 and (
        obs_val == 0.0 or (claimed_val > 0.0) != (obs_val > 0.0)
    ):
        return {
            "direction_agreement": dir_agree,
            "reproduction_status": "not_reproduced",
            "claimed_value": claimed_val,
            "observed_value": obs_val,
            "compared_quantity": quantity,
            "detail": f"{quantity}: claimed={claimed_val:.4g}, m0={obs_val:.4g} (sign mismatch or zero observed)",
        }

    abs_diff = abs(obs_val - claimed_val)
    denom = abs(claimed_val) if claimed_val != 0.0 else REPRO_SCALE_FLOOR
    rel_diff = abs_diff / denom

    if rel_diff <= REPRO_EXACT_REL_TOL + _REPRO_EPS:
        repro_status = "reproduced_exact"
    elif rel_diff <= REPRO_APPROX_REL_TOL + _REPRO_EPS:
        repro_status = "approximate_reconstruction"
    else:
        repro_status = "not_reproduced"

    return {
        "direction_agreement": dir_agree,
        "reproduction_status": repro_status,
        "claimed_value": claimed_val,
        "observed_value": obs_val,
        "compared_quantity": quantity,
        "detail": f"{quantity}: claimed={claimed_val:.4g}, m0={obs_val:.4g}, abs_diff={abs_diff:.4g}, rel_diff={100.0 * rel_diff:.1f}%",
    }


def _link_reproduction(
    cl: dict[str, Any] | None,
    m0: dict[str, Any] | None,
    lk: Any,
) -> dict[str, Any]:
    if cl is None:
        return {
            "direction_agreement": "not_comparable",
            "reproduction_status": "not_computable",
            "claimed_value": None,
            "observed_value": None,
            "compared_quantity": None,
            "detail": "claim not found in biological claims table (missing or method_performance)",
        }
    m0_row = m0 or {}
    return classify_claim_reproduction(
        cl["direction"],
        cl.get("magnitude"),
        cl.get("reported_stats_json"),
        m0_row.get("effect"),
        m0_row.get("std_error"),
        observed_p_value=m0_row.get("p_value"),
        effect_metric=m0_row.get("effect_metric"),
        model_status=m0_row.get("model_status"),
        measured=m0_row.get("measured"),
        link_status=lk.get("link_status"),
        link_type=lk.get("link_type"),
        modality_match=lk.get("modality_match"),
        context_match=lk.get("context_match"),
        test_name=m0_row.get("test_name"),
    )


def classify_model_comparison(beta_ref: float, se_ref: float, beta_alt: float, se_alt: float) -> str:
    """Separate magnitude shift from precision loss (never call unchanged beta with wider SE 'attenuated')."""
    if not np.isfinite(beta_alt) or not np.isfinite(se_alt):
        return "not_estimable"
    if not np.isfinite(beta_ref) or abs(beta_ref) < 1e-6:
        return "estimable"
    if np.sign(beta_alt) != np.sign(beta_ref):
        return "sign_reversed"

    mag_ratio = abs(beta_alt) / abs(beta_ref)
    alt_excludes_zero = abs(beta_alt) - 1.96 * se_alt > 0

    if alt_excludes_zero and mag_ratio >= 0.65:
        return "holds"
    if not alt_excludes_zero and mag_ratio >= 0.75:
        return "magnitude_preserved_precision_low"
    if mag_ratio < 0.50:
        return "magnitude_attenuated"
    return "partially_attenuated"


MIN_EMPIRICAL_PRIOR_CONTRASTS = 5
DEFAULT_PLACEHOLDER_PRIOR = 0.05
GENERIC_RESPONDER_PRIOR_THRESHOLD = 0.30


_CANONICAL_CURIE_PREFIXES = {
    "ncbitaxon": "NCBITaxon",
    "obi": "OBI",
    "efo": "EFO",
    "clo": "CLO",
    "uberon": "UBERON",
    "mondo": "MONDO",
}


_UNKNOWN_STRATUM_TOKENS = frozenset({"unknown", "na", "n/a"})


def _clean_stratum_value(val: Any) -> str:
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned and cleaned.lower() not in _UNKNOWN_STRATUM_TOKENS:
            return cleaned
    return "unknown"


def _normalise_stratum_label(val: str, *, kind: str, reg: Registry | None = None) -> str:
    cleaned = _clean_stratum_value(val)
    if cleaned == "unknown":
        return "unknown"
    m = re.fullmatch(r"([A-Za-z]+)[:_]([0-9A-Za-z]+)", cleaned)
    if m:
        canon_prefix = _CANONICAL_CURIE_PREFIXES.get(m.group(1).lower())
        if canon_prefix is not None:
            cleaned = f"{canon_prefix}:{m.group(2)}"
    if reg is None:
        return cleaned
    lowered = cleaned.lower()
    term = reg.get(cleaned)
    if term is not None and term.get("type") == kind:
        return str(term["id"])
    res = (
        reg.lookup_taxon(cleaned, limit=20, emit_notices=False)
        if kind == "taxon"
        else reg.lookup(cleaned, kind=kind, limit=20)
    )
    exact: list[str] = []
    for entry in res:
        t = entry if isinstance(entry, dict) else reg.get(entry)
        if t is None:
            continue
        names = [str(t.get("id", "")).lower(), str(t.get("name", "")).lower()] + [
            str(s).lower() for s in t.get("synonyms", [])
        ]
        if lowered in names:
            exact.append(str(t["id"]))
    return exact[0] if len(exact) == 1 else cleaned


def _build_contrast_groups(
    contrast_ids: Iterable[str],
    contrast_meta: dict[str, dict[str, Any]] | None,
) -> dict[str, str]:
    """Group contrasts sharing dataset_id, donor_pool_id, or shared_control_group_id."""
    cids = sorted({str(cid) for cid in contrast_ids})
    parent = {cid: cid for cid in cids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    if contrast_meta:
        owners: dict[tuple[str, str], str] = {}
        for cid in cids:
            meta = contrast_meta.get(cid)
            if not meta:
                continue
            for field in ("dataset_id", "donor_pool_id", "shared_control_group_id"):
                raw = meta.get(field)
                if isinstance(raw, str) and raw.strip():
                    key = (field, raw.strip())
                    if key in owners:
                        union(cid, owners[key])
                    else:
                        owners[key] = cid

    return {cid: find(cid) for cid in cids}


def compute_specificity_score(z_stat: np.ndarray | float, prior: np.ndarray | float) -> np.ndarray | float:
    """Compute the non-negative prior-weighted specificity score (NOT a z-score).

    Defined as ``|z_stat| * clip(-log10(clip(prior, 0.01, 0.90)), 0.05, 2.0)``.
    Larger values indicate stronger contrast evidence on features that are rarely
    differentially expressed across independent contrast groups in the same (modality, species) stratum.
    """
    prior_arr = np.asarray(prior, dtype=float)
    penalty = np.clip(-np.log10(np.clip(prior_arr, 0.01, 0.90)), 0.05, 2.0)
    z_arr = np.asarray(z_stat, dtype=float)
    score = np.abs(z_arr) * penalty
    if np.ndim(z_stat) == 0 and np.ndim(prior) == 0:
        return float(score)
    return score


def _score_observations_specificity(
    obs_df: pd.DataFrame,
    contrast_strata: dict[str, tuple[str, str]],
    seed_priors: dict[str, float],
    *,
    prior_overrides: dict[str, float] | None = None,
    contrast_meta: dict[str, dict[str, Any]] | None = None,
) -> tuple[pd.DataFrame, int, list[dict[str, Any]]]:
    """Stratify leave-one-group-out empirical background DE rates by (modality, species) and score observations."""
    validated_seed: dict[str, float] = {
        str(fid): validate_prior_value(val, f"seed_priors[{fid!r}]")
        for fid, val in seed_priors.items()
    }
    validated_overrides: dict[Any, float] = {}
    if prior_overrides:
        for key, val in prior_overrides.items():
            validated_overrides[key] = validate_prior_value(val, f"prior_overrides[{key!r}]")

    out = obs_df.copy()
    cids = out["contrast_id"].astype(str)
    out["modality"] = cids.map(lambda cid: contrast_strata.get(cid, ("unknown", "unknown"))[0])
    out["species"] = cids.map(lambda cid: contrast_strata.get(cid, ("unknown", "unknown"))[1])
    out["modality"] = out["modality"].map(_clean_stratum_value)
    out["species"] = out["species"].map(_clean_stratum_value)

    contrast_group = _build_contrast_groups(cids.unique().tolist(), contrast_meta)

    mapped_mask = _is_mapped_obs(out)
    m1_rows = out["model_id"] == "m1_replicate_adjusted"
    uncertain = out["model_status"] == LARGE_SHIFT_STATUS
    n_uncertain_excluded = int((m1_rows & uncertain).sum())

    measured_ok = (
        out["measured"].fillna(True).astype(bool)
        if "measured" in out.columns
        else pd.Series(True, index=out.index)
    )
    known_stratum = (out["modality"] != "unknown") & (out["species"] != "unknown")
    valid_m1 = out[
        m1_rows
        & known_stratum
        & (out["model_status"] == "estimable")
        & measured_ok
        & mapped_mask
        & out["q_value"].notna()
    ].copy()

    # Leave-one-group-out empirical DE rate per (modality, species, feature_id) using >=5 other independent groups.
    group_rate: dict[tuple[str, str, str, str], float] = {}
    feature_group_sum: dict[tuple[str, str, str], float] = {}
    feature_group_count: dict[tuple[str, str, str], int] = {}
    stratum_valid_contrasts: dict[tuple[str, str], int] = {}
    stratum_independent_groups: dict[tuple[str, str], int] = {}
    if not valid_m1.empty:
        valid_m1["independence_group"] = valid_m1["contrast_id"].astype(str).map(contrast_group)
        stratum_valid_contrasts = (
            valid_m1.groupby(["modality", "species"])["contrast_id"].nunique().to_dict()
        )
        stratum_independent_groups = (
            valid_m1.groupby(["modality", "species"])["independence_group"].nunique().to_dict()
        )
        per_contrast = (
            valid_m1.groupby(["modality", "species", "feature_id", "independence_group", "contrast_id"])["q_value"]
            .min()
            .lt(0.05)
        )
        per_group = per_contrast.groupby(level=[0, 1, 2, 3]).mean()
        for (mod, sp, fid, grp_id), rate in per_group.items():
            f_key = (str(mod), str(sp), str(fid))
            r_val = float(rate)
            group_rate[(str(mod), str(sp), str(fid), str(grp_id))] = r_val
            feature_group_sum[f_key] = feature_group_sum.get(f_key, 0.0) + r_val
            feature_group_count[f_key] = feature_group_count.get(f_key, 0) + 1

    prior_vals = np.empty(len(out), dtype=float)
    prior_sources: list[str] = []
    is_placeholders = np.empty(len(out), dtype=bool)

    for idx, (cid, mod, sp, fid, is_mapped) in enumerate(
        zip(
            cids.tolist(),
            out["modality"].astype(str),
            out["species"].astype(str),
            out["feature_id"].astype(str),
            mapped_mask.tolist(),
        )
    ):
        stratum_key = (mod, sp, fid)
        grp_id = contrast_group.get(cid, cid)
        total_groups = feature_group_count.get(stratum_key, 0)
        own_key = (mod, sp, fid, grp_id)
        if own_key in group_rate:
            other_groups = total_groups - 1
            other_sum = feature_group_sum[stratum_key] - group_rate[own_key]
        else:
            other_groups = total_groups
            other_sum = feature_group_sum.get(stratum_key, 0.0)
        has_empirical = (
            mod != "unknown"
            and sp != "unknown"
            and other_groups >= MIN_EMPIRICAL_PRIOR_CONTRASTS
        )

        if not is_mapped:
            prior_vals[idx] = DEFAULT_PLACEHOLDER_PRIOR
            prior_sources.append("placeholder")
            is_placeholders[idx] = True
        elif stratum_key in validated_overrides:
            prior_vals[idx] = validated_overrides[stratum_key]
            prior_sources.append("override")
            is_placeholders[idx] = True
        elif fid in validated_overrides:
            prior_vals[idx] = validated_overrides[fid]
            prior_sources.append("override")
            is_placeholders[idx] = True
        elif has_empirical:
            prior_vals[idx] = max(0.0, min(1.0, other_sum / other_groups))
            prior_sources.append("empirical_contrasts")
            is_placeholders[idx] = False
        elif fid in validated_seed:
            prior_vals[idx] = validated_seed[fid]
            prior_sources.append("seed_placeholder")
            is_placeholders[idx] = True
        else:
            prior_vals[idx] = DEFAULT_PLACEHOLDER_PRIOR
            prior_sources.append("placeholder")
            is_placeholders[idx] = True

    out["specificity_prior"] = prior_vals.astype(np.float32)
    out["prior_source"] = prior_sources
    out["specificity_is_placeholder"] = is_placeholders
    out["specificity_score"] = np.asarray(
        compute_specificity_score(out["z_stat"].to_numpy(dtype=float), prior_vals),
        dtype=np.float32,
    )
    out["is_generic_responder"] = prior_vals >= GENERIC_RESPONDER_PRIOR_THRESHOLD

    strata_rows: list[dict[str, Any]] = []
    for (mod, sp), grp in out.groupby(["modality", "species"], sort=True):
        n_valid = int(stratum_valid_contrasts.get((str(mod), str(sp)), 0))
        n_ind_groups = int(stratum_independent_groups.get((str(mod), str(sp)), 0))
        mapped_grp = grp[mapped_mask.loc[grp.index]]
        status_grp = mapped_grp if not mapped_grp.empty else grp
        unique_sources = sorted(set(status_grp["prior_source"].astype(str)))
        src = unique_sources[0] if len(unique_sources) == 1 else "mixed"
        strata_rows.append({
            "modality": str(mod),
            "species": str(sp),
            "n_valid_m1_contrasts": n_valid,
            "n_independent_groups": n_ind_groups,
            "min_contrasts_required": MIN_EMPIRICAL_PRIOR_CONTRASTS,
            "prior_source": src,
            "is_placeholder": bool(status_grp["specificity_is_placeholder"].any()),
            "n_observations": int(len(grp)),
            "n_generic_responder_rows": int(grp["is_generic_responder"].sum()),
        })

    return out, n_uncertain_excluded, strata_rows


def compile_map(
    vectors_dir: str | Path,
    out_db_path: str | Path,
    repo_root: Path | None = None,
    prior_overrides: dict[str, float] | None = None,
    include_examples: bool = False,
) -> dict[str, Any]:
    """Compile papers/ and datasets/; the synthetic demo under examples/ is read only when include_examples is set.

    A version 0.2 entry is checked by a4b.schema_v02. Its claims go into `claims` as written and into
    `claims_normalised` in their normal form with their key. What was normalised is counted in the summary and
    written in full beside the database, as <database name>.normalisation.json."""
    root = find_repo_root(repo_root)
    content_roots = [root, root / "examples"] if include_examples else [root]
    reg = Registry.load(root)
    vdir = Path(vectors_dir).resolve()
    db_path = Path(out_db_path).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    papers, claims, links, contrasts = [], [], [], []
    normal_claims, changes, entries_v02, paper_dirs_v02 = [], [], [], []
    method_claims, method_metrics, house_model_ev = [], [], []
    claim_statuses: dict[str, str] = {}
    for r in content_roots:
        papers_dir = r / "papers"
        if papers_dir.is_dir():
            claim_statuses.update(resolve_papers_verification_statuses(papers_dir, repo_root=r))
    for p_yaml in sorted(p for r in content_roots for p in (r / "papers").rglob("paper.yaml")):
        pdir = p_yaml.parent
        entry_version(pdir)
        entry = read_entry(pdir, reg, root)
        paper_dirs_v02.append(pdir)
        papers.append({
            k: bool(entry["paper"].get("retracted", False)) if k == "retracted" else entry["paper"][k]
            for k in PAPER_COLUMNS
        })
        for item in entry["claims"]:
            cl = item["stored"]
            claims.append({
                "claim_id": item["claim_id"], "paper_id": entry["paper_id"],
                "subject_json": json.dumps(cl["subject"]),
                "predicate": cl["predicate"],
                "object_id": term_of(cl["object"]),
                "direction": cl["direction"],
                "magnitude": cl.get("magnitude"),
                "reported_stats_json": (
                    json.dumps(cl["reported_stats"], sort_keys=True)
                    if cl.get("reported_stats") is not None
                    else None
                ),
                "context_id": cl["context_id"],
                "backed_by": ",".join(cl["backed_by"]),
                "quote_or_anchor": cl["locator"].get("quote") or cl["locator"].get("short_anchor") or "",
                "verification_status": _claim_verification_status(claim_statuses, entry["paper_id"], item["claim_id"]),
            })
            changes.append((entry["paper_id"], item["claim_id"], item["changes"]))
        method_claims += method_performance_rows(entry, claim_statuses)
        method_metrics += method_metric_rows(entry)
        house_model_ev += house_model_evidence_rows(entry)
        entries_v02.append(entry)
        links += [{"paper_id": entry["paper_id"], **lk} for lk in entry["links"]]

    dataset_manifests: dict[str, dict[str, Any]] = {}
    for m_yaml in sorted(p for r in content_roots for p in (r / "datasets").rglob("manifest.yaml")):
        mdoc = yaml.safe_load(m_yaml.read_text(encoding="utf-8"))
        if isinstance(mdoc, dict) and mdoc.get("dataset_id"):
            dataset_manifests[str(mdoc["dataset_id"])] = mdoc

    for c_yaml in sorted(p for r in content_roots for p in (r / "datasets").rglob("contrasts/*.yaml")):
        cdoc = yaml.safe_load(c_yaml.read_text(encoding="utf-8"))
        local_manifest_path = c_yaml.parent.parent / "manifest.yaml"
        man = (
            yaml.safe_load(local_manifest_path.read_text(encoding="utf-8"))
            if local_manifest_path.is_file()
            else dataset_manifests.get(str(cdoc["dataset_id"]))
        )
        if not isinstance(man, dict):
            man = dataset_manifests.get(str(cdoc["dataset_id"])) or {}
        modality = _normalise_stratum_label(
            _clean_stratum_value(cdoc.get("modality") or man.get("modality")),
            kind="assay",
            reg=reg,
        )
        ctx = cdoc.get("context") if isinstance(cdoc.get("context"), dict) else {}
        species = _normalise_stratum_label(
            _clean_stratum_value(ctx.get("taxon") or man.get("taxon")),
            kind="taxon",
            reg=reg,
        )
        contrasts.append(
            {
                "contrast_id": cdoc["contrast_id"],
                "dataset_id": cdoc["dataset_id"],
                "modality": modality,
                "species": species,
                "question_title": cdoc["question_title"],
                "unit_of_replication": cdoc["unit_of_replication"],
                "donor_pool_id": cdoc.get("donor_pool_id"),
                "shared_control_group_id": cdoc.get("shared_control_group_id"),
            }
        )
    check_unique_paper_ids([p["paper_id"] for p in papers], root / "papers")
    claim_status_by_key: dict[tuple[str, str], str] = {}
    for cl in claims:
        claim_status_by_key[(cl["paper_id"], cl["claim_id"])] = cl["verification_status"]
        claim_status_by_key[(cl["paper_id"], qualified_id(cl["paper_id"], cl["claim_id"]))] = cl["verification_status"]
    for lk in links:
        lk["verification_status"] = claim_status_by_key.get(
            (lk["paper_id"], lk["claim_id"]),
            claim_status_by_key.get(
                (lk["paper_id"], qualified_id(lk["paper_id"], lk["claim_id"])),
                _claim_verification_status(claim_statuses, lk["paper_id"], lk["claim_id"]),
            ),
        )
    seen = dataset_ids_seen(entries_v02)
    normal_claims = [
        r for entry in entries_v02 for r in normal_claim_rows(entry, seen[entry["paper_id"]], claim_statuses)
    ]

    pq_files = sorted(vdir.rglob("*.parquet"))
    obs_df = pd.concat([pq.read_table(p).to_pandas() for p in pq_files], ignore_index=True) if pq_files else pd.DataFrame()
    n_uncertain_excluded = 0
    specificity_strata: list[dict[str, Any]] = []
    if not obs_df.empty:
        unknown = sorted(set(obs_df["contrast_id"]) - {c["contrast_id"] for c in contrasts})
        if unknown:
            raise ValueError(
                f"Vectors in {vdir} belong to contrasts that are not being compiled: {unknown}. "
                "Remove them, or pass include_examples (--include-examples) if they are demo vectors."
            )
        contrast_strata = {
            str(c["contrast_id"]): (str(c["modality"]), str(c["species"]))
            for c in contrasts
        }
        contrast_meta = {
            str(c["contrast_id"]): {
                "dataset_id": c.get("dataset_id"),
                "donor_pool_id": c.get("donor_pool_id"),
                "shared_control_group_id": c.get("shared_control_group_id"),
            }
            for c in contrasts
        }
        obs_df, n_uncertain_excluded, specificity_strata = _score_observations_specificity(
            obs_df,
            contrast_strata,
            dict(reg.specificity_priors),
            prior_overrides=prior_overrides,
            contrast_meta=contrast_meta,
        )

    retracted_papers = {p["paper_id"] for p in papers if p.get("retracted")}
    claims_by_key = {(c["paper_id"], c["claim_id"]): c for c in claims}
    m0_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    if not obs_df.empty and "model_id" in obs_df.columns:
        m0_rows = obs_df[(obs_df["model_id"] == "m0_author") & _is_mapped_obs(obs_df)]
        for _, mrow in m0_rows.iterrows():
            m0_by_key.setdefault((str(mrow["contrast_id"]), str(mrow["feature_id"])), mrow.to_dict())

    repro_counts: dict[str, int] = {}
    repro_counts_by_bucket: dict[str, dict[str, int]] = {
        "verified": {},
        "unverified": {},
        "disputed": {},
        "retracted": {},
    }
    for lk in links:
        cl = claims_by_key.get((lk["paper_id"], lk["claim_id"]))
        m0 = m0_by_key.get((lk["contrast_id"], lk["feature_id"]))
        repro = _link_reproduction(cl, m0, lk)
        lk["direction_agreement"] = repro["direction_agreement"]
        lk["reproduction_status"] = repro["reproduction_status"]
        lk["reproduction_detail"] = repro["detail"]
        rstatus = repro["reproduction_status"]
        repro_counts[rstatus] = repro_counts.get(rstatus, 0) + 1
        rbucket = (
            "retracted"
            if lk["paper_id"] in retracted_papers
            else _verification_bucket(lk["verification_status"])
        )
        repro_counts_by_bucket[rbucket][rstatus] = repro_counts_by_bucket[rbucket].get(rstatus, 0) + 1

    stage1_excluded: list[dict[str, str]] = []
    recomputed_by_claim = stage1_claim_evidence_for_dirs(
        paper_dirs_v02, repo_root=root, excluded_out=stage1_excluded, claim_statuses=claim_statuses
    )
    for lk in links:
        if lk["paper_id"] in retracted_papers:
            continue
        if lk.get("reproduction_status") == "not_computable" and lk.get("direction_agreement") == "not_comparable":
            continue
        cid = qualified_id(lk["paper_id"], lk["claim_id"])
        recomputed_by_claim.setdefault((lk["paper_id"], cid), []).append({
            "source": "vector_link_reproduction",
            "paper_id": lk["paper_id"],
            "claim_id": cid,
            "verification_status": lk.get("verification_status"),
            "direction_agreement": lk.get("direction_agreement"),
            "reproduction_status": lk.get("reproduction_status"),
        })

    years_by_paper = {p["paper_id"]: p.get("year") for p in papers}
    authors_by_paper = {e["paper_id"]: e["paper"].get("authors") for e in entries_v02}
    normal_claims_for_edges = [
        {**r, "paper_retracted": r["paper_id"] in retracted_papers}
        for r in normal_claims
    ]
    two_paper_edges = build_two_paper_edges(
        normal_claims_for_edges,
        years_by_paper,
        reg,
        authors_by_paper=authors_by_paper,
        recomputed_by_claim=recomputed_by_claim,
        repo_root=root,
    )
    two_paper_edge_rows = [
        {
            "edge_key": e["key"],
            "edge_kind": e["edge_kind"],
            "source": e["source"],
            "target": e["target"],
            "source_label": e["source_label"],
            "target_label": e["target_label"],
            "directed": int(bool(e["directed"])),
            "predicate_family": e["predicate_family"],
            "predicate_family_label": e["predicate_family_label"],
            "context_json": json.dumps(e["context"], sort_keys=True),
            "n_claims": int(e["n_claims"]),
            "n_papers": int(e["n_papers"]),
            "n_independent_papers": int(e["n_independent_papers"]),
            "paper_ids_json": json.dumps(e["paper_ids"]),
            "papers_json": json.dumps(e["papers"], sort_keys=True),
            "directions_json": json.dumps(e["directions"]),
            "directions_agree": int(bool(e["directions_agree"])),
            "direction_status": e["direction_status"],
            "direction_counts_json": json.dumps(e["direction_counts"], sort_keys=True),
            "independence_rule": e["independence_rule"],
            "shared_authors_json": json.dumps(e["shared_authors"]),
            "recomputed_supported": int(bool(e["recomputed_support"]["supported"])),
            "recomputed_status": e["recomputed_support"]["status"],
            "recomputed_support_json": json.dumps(e["recomputed_support"], sort_keys=True),
        }
        for e in two_paper_edges
    ]

    conn = sqlite3.connect(db_path)
    try:
        pd.DataFrame(list(reg.terms.values())).drop(
            columns=["synonyms", "xrefs", "go_annotations"], errors="ignore"
        ).to_sql("entities", conn, index=False)
        pd.DataFrame(reg.relations).to_sql("entity_relations", conn, index=False)
        pd.DataFrame(papers, columns=PAPER_COLUMNS).to_sql("papers", conn, index=False)
        pd.DataFrame(claims, columns=CLAIM_COLUMNS).to_sql(
            "claims", conn, index=False, dtype={"magnitude": "NUMERIC"}
        )
        pd.DataFrame(normal_claims, columns=NORMAL_CLAIM_COLUMNS).to_sql("claims_normalised", conn, index=False)
        pd.DataFrame(two_paper_edge_rows, columns=TWO_PAPER_EDGE_COLUMNS).to_sql(
            "two_paper_edges", conn, index=False
        )
        pd.DataFrame(method_claims, columns=METHOD_CLAIM_COLUMNS).to_sql("method_performance_claims", conn, index=False)
        pd.DataFrame(method_metrics, columns=METHOD_METRIC_COLUMNS).to_sql("method_performance_metrics", conn, index=False)
        pd.DataFrame(house_model_ev, columns=HOUSE_MODEL_EVIDENCE_COLUMNS).to_sql("house_model_evidence", conn, index=False)
        pd.DataFrame(contrasts, columns=CONTRAST_COLUMNS).to_sql("contrasts", conn, index=False)
        pd.DataFrame(links, columns=LINK_COLUMNS).to_sql("links", conn, index=False)
        pd.DataFrame(specificity_strata, columns=SPECIFICITY_STRATA_COLUMNS).to_sql(
            "specificity_strata", conn, index=False
        )
        if not obs_df.empty:
            obs_df.to_sql("observations", conn, index=False)
    finally:
        conn.close()

    normalisation = report(changes)
    report_path = db_path.with_name(db_path.name + ".normalisation.json")
    report_path.write_text(json.dumps(normalisation, indent=2), encoding="utf-8")

    non_retracted_claims = [c for c in claims if c["paper_id"] not in retracted_papers]
    non_retracted_links = [lk for lk in links if lk["paper_id"] not in retracted_papers]
    retracted_claims = [c for c in claims if c["paper_id"] in retracted_papers]
    retracted_links = [lk for lk in links if lk["paper_id"] in retracted_papers]

    claim_counts = _count_by_verification_status(claims)
    link_counts = _count_by_verification_status(links)
    headline_claim_counts = _count_by_verification_status(non_retracted_claims)
    headline_link_counts = _count_by_verification_status(non_retracted_links)
    method_claim_counts = _count_by_verification_status(method_claims)
    n_verified_claims = sum(headline_claim_counts[s] for s in VERIFIED_STATUSES)
    n_verified_links = sum(headline_link_counts[s] for s in VERIFIED_STATUSES)
    n_verified_method_claims = sum(method_claim_counts[s] for s in VERIFIED_STATUSES)
    verified_rubric_links = [
        lk for lk in non_retracted_links
        if lk["verification_status"] in VERIFIED_STATUSES and lk["link_status"] == "rubric_confirmed"
    ]
    verified_model_comparison_counts: dict[str, int] = {}
    for lk in verified_rubric_links:
        cmp_status = _link_model_comparison(obs_df, lk["contrast_id"], lk["feature_id"])
        verified_model_comparison_counts[cmp_status] = verified_model_comparison_counts.get(cmp_status, 0) + 1

    return {
        "db_path": str(db_path),
        "n_papers": len(papers),
        "n_claims": len(claims),
        "n_verified_claims": n_verified_claims,
        "n_unverified_claims": claim_counts["unverified"],
        "n_disputed_claims": claim_counts["disputed"],
        "n_retracted_claims": len(retracted_claims),
        "claims_by_verification_status": claim_counts,
        "n_links": len(links),
        "n_verified_links": n_verified_links,
        "n_unverified_links": link_counts["unverified"],
        "n_disputed_links": link_counts["disputed"],
        "n_retracted_links": len(retracted_links),
        "n_verified_rubric_confirmed_links": len(verified_rubric_links),
        "links_by_verification_status": link_counts,
        "n_method_performance_claims": len(method_claims),
        "n_verified_method_performance_claims": n_verified_method_claims,
        "method_performance_claims_by_verification_status": method_claim_counts,
        "verified_headline": {
            "verified_statuses": sorted(VERIFIED_STATUSES),
            "excludes_retracted": True,
            "n_claims": n_verified_claims,
            "n_papers": len({
                c["paper_id"] for c in non_retracted_claims if c["verification_status"] in VERIFIED_STATUSES
            }),
            "n_links": n_verified_links,
            "n_rubric_confirmed_links": len(verified_rubric_links),
            "claims_by_verification_status": {s: headline_claim_counts[s] for s in ("machine_verified", "reader_verified")},
            "links_by_verification_status": {s: headline_link_counts[s] for s in ("machine_verified", "reader_verified")},
            "model_comparison_counts": verified_model_comparison_counts,
            "link_reproduction_counts": dict(repro_counts_by_bucket["verified"]),
        },
        "n_contrasts": len(contrasts),
        "n_observations": len(obs_df),
        "n_m1_rows_excluded_normalization_uncertain": n_uncertain_excluded,
        "specificity_metric": "specificity_score",
        "specificity_min_contrasts": MIN_EMPIRICAL_PRIOR_CONTRASTS,
        "specificity_strata": specificity_strata,
        "link_reproduction_counts": repro_counts,
        "link_reproduction_counts_by_verification_bucket": repro_counts_by_bucket,
        "n_two_paper_edges": len(two_paper_edges),
        "two_paper_edges_by_direction_status": {
            st: sum(1 for e in two_paper_edges if e["direction_status"] == st)
            for st in ("agree", "disagree", "mixed")
        },
        "n_two_paper_edges_recomputed_supported": sum(
            1 for e in two_paper_edges if e["recomputed_support"]["supported"]
        ),
        "n_two_paper_edges_with_shared_authors": sum(
            1 for e in two_paper_edges if e["shared_authors"]
        ),
        "n_stage1_data_exclusions": len(stage1_excluded),
        "normalisation_report": str(report_path),
        "normalisation": {k: normalisation[k] for k in ("n_claims_read", "n_claims_normalised", "normalised",
                                                        "not_normalised")},
    }


def render_question_view(db_path: str | Path, target_feature_id: str | None = None) -> str:
    """Render a human-readable Question & Sensitivity summary from the compiled SQLite DB.

    KAN-105 scope ruling (2026-12-10): headline sections and rollups count only non-retracted
    claims in `VERIFIED_STATUSES` (`machine_verified`, `reader_verified`), while `/map/` keeps
    showing all merged claims with verification badges.
    """
    conn = sqlite3.connect(db_path)
    try:
        papers_df = pd.read_sql_query("SELECT * FROM papers", conn)
        claims_df = pd.read_sql_query("SELECT * FROM claims", conn)
        links_df = pd.read_sql_query("SELECT * FROM links", conn)
        has_obs = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'").fetchone()
        )
        obs_df = pd.read_sql_query("SELECT * FROM observations", conn) if has_obs else pd.DataFrame()
        ents_df = pd.read_sql_query("SELECT * FROM entities", conn).set_index("id")
    finally:
        conn.close()
    for col in ("effect", "std_error", "p_value", "q_value", "z_stat", "specificity_score", "specificity_prior"):
        if col in obs_df.columns:
            obs_df[col] = pd.to_numeric(obs_df[col], errors="coerce")

    retracted_papers = (
        {str(r["paper_id"]) for _, r in papers_df.iterrows() if bool(r["retracted"])}
        if "retracted" in papers_df.columns
        else set()
    )

    claim_rows: list[dict[str, Any]] = []
    claim_status_by_key: dict[tuple[str, str], str] = {}
    for _, cl in claims_df.iterrows():
        raw_st = cl["verification_status"] if "verification_status" in claims_df.columns else DEFAULT_VERIFICATION_STATUS
        st = DEFAULT_VERIFICATION_STATUS if pd.isna(raw_st) else str(raw_st)
        if st not in VERIFICATION_STATUSES:
            raise ValueError(f"unknown claim verification status {st!r} for {cl['claim_id']}")
        pid = str(cl["paper_id"])
        cid = str(cl["claim_id"])
        claim_status_by_key[(pid, cid)] = st
        claim_status_by_key[(pid, qualified_id(pid, cid))] = st
        if not target_feature_id or cl["object_id"] == target_feature_id:
            row = cl.to_dict()
            row["verification_status"] = st
            claim_rows.append(row)

    has_link_status_col = "verification_status" in links_df.columns
    link_rows_scoped: list[dict[str, Any]] = []
    for _, lk in links_df.iterrows():
        if target_feature_id and lk["feature_id"] != target_feature_id:
            continue
        row = lk.to_dict()
        row["verification_status"] = _link_row_verification_status(
            row, has_link_status_col, claim_status_by_key
        )
        link_rows_scoped.append(row)

    non_retracted_claim_rows = [c for c in claim_rows if str(c["paper_id"]) not in retracted_papers]
    non_retracted_link_rows = [r for r in link_rows_scoped if str(r["paper_id"]) not in retracted_papers]
    retracted_claims = [c for c in claim_rows if str(c["paper_id"]) in retracted_papers]
    retracted_links = [r for r in link_rows_scoped if str(r["paper_id"]) in retracted_papers]

    claim_counts = _count_by_verification_status(non_retracted_claim_rows)
    link_counts = _count_by_verification_status(non_retracted_link_rows)
    n_verified_claims = sum(claim_counts[s] for s in VERIFIED_STATUSES)
    n_verified_links = sum(link_counts[s] for s in VERIFIED_STATUSES)
    n_verified_rubric_links = sum(
        1 for row in non_retracted_link_rows
        if row["verification_status"] in VERIFIED_STATUSES and row["link_status"] == "rubric_confirmed"
    )
    verified_cmp_counts: dict[str, int] = {}
    for row in non_retracted_link_rows:
        if row["verification_status"] in VERIFIED_STATUSES and row["link_status"] == "rubric_confirmed":
            cmp_status = _link_model_comparison(obs_df, row["contrast_id"], row["feature_id"])
            verified_cmp_counts[cmp_status] = verified_cmp_counts.get(cmp_status, 0) + 1

    lines: list[str] = ["=== AGENTS FOR BIOLOGY (Biology, Revisited): COMPILED EVIDENCE & SENSITIVITY VIEW ==="]
    if target_feature_id and target_feature_id in ents_df.index:
        lines.append(f"Focus Entity: {target_feature_id} ({ents_df.loc[target_feature_id, 'name']})")
    lines.append(
        f"Headline Verified Claims (machine_verified + reader_verified): {n_verified_claims} "
        f"(machine_verified={claim_counts['machine_verified']}, reader_verified={claim_counts['reader_verified']})"
    )
    lines.append(
        f"Non-Headline Claims: unverified={claim_counts['unverified']}, disputed={claim_counts['disputed']} "
        f"(total_claims={len(claim_rows)})"
    )
    lines.append(
        f"Link Counts by Claim Status: verified={n_verified_links} "
        f"(machine_verified={link_counts['machine_verified']}, reader_verified={link_counts['reader_verified']}; "
        f"rubric_confirmed_verified={n_verified_rubric_links}), "
        f"unverified={link_counts['unverified']}, disputed={link_counts['disputed']} (total_links={len(link_rows_scoped)})"
    )
    if retracted_claims or retracted_links:
        lines.append(
            f"Retracted Paper Entries (excluded from verified headline): "
            f"claims={len(retracted_claims)}, links={len(retracted_links)}"
        )

    verified_claims = [c for c in non_retracted_claim_rows if c["verification_status"] in VERIFIED_STATUSES]
    unverified_claims = [c for c in non_retracted_claim_rows if c["verification_status"] == "unverified"]
    disputed_claims = [c for c in non_retracted_claim_rows if c["verification_status"] == "disputed"]

    lines.append(f"\n1. VERIFIED HEADLINE CLAIMS (machine_verified / reader_verified only; n={len(verified_claims)}):")
    if not verified_claims:
        lines.append("  (none)")
    for cl in verified_claims:
        oname = ents_df.loc[cl["object_id"], "name"] if cl["object_id"] in ents_df.index else cl["object_id"]
        lines.append(f"  - [{cl['claim_id']}] {cl['predicate']} -> {oname} ({cl['direction']}) | Backed by: {cl['backed_by']}")

    claims_by_key = {
        (str(r["paper_id"]), str(r["claim_id"])): r.to_dict()
        for _, r in claims_df.iterrows()
    }

    lines.append("\n2. MODEL SENSITIVITY & PER-LINK REPRODUCTION STATUS (Only RUBRIC_CONFIRMED count toward public claim rollups):")
    saved_lines = lines
    link_groups: dict[str, list[str]] = {"verified": [], "unverified": [], "disputed": [], "retracted": []}
    verified_repro_counts: dict[str, int] = {}
    pending_bucket: str | None = None
    lines = []
    for _, lk in links_df.iterrows():
        if pending_bucket is not None and lines:
            link_groups[pending_bucket].extend(lines)
            lines.clear()
        if target_feature_id and lk["feature_id"] != target_feature_id:
            continue
        lk_vstatus = _link_row_verification_status(lk, has_link_status_col, claim_status_by_key)
        pending_bucket = (
            "retracted"
            if str(lk["paper_id"]) in retracted_papers
            else _verification_bucket(lk_vstatus)
        )
        if not obs_df.empty:
            sub = obs_df[
                (obs_df["contrast_id"] == lk["contrast_id"])
                & (obs_df["feature_id"] == lk["feature_id"])
                & _is_mapped_obs(obs_df)
            ].set_index("model_id")
        else:
            sub = pd.DataFrame()
        m0 = sub.loc["m0_author"] if (not sub.empty and "m0_author" in sub.index) else None
        m1 = sub.loc["m1_replicate_adjusted"] if (not sub.empty and "m1_replicate_adjusted" in sub.index) else None
        m2 = sub.loc["m2_composition_adjusted"] if (not sub.empty and "m2_composition_adjusted" in sub.index) else None
        status = (
            classify_model_comparison(float(m0["effect"]), float(m0["std_error"]), float(m1["effect"]), float(m1["std_error"]))
            if (m0 is not None and m1 is not None and np.isfinite(m0["effect"]) and np.isfinite(m1["effect"]))
            else ("not_estimable" if (m0 is not None and m1 is not None and np.isfinite(float(m0["effect"]))) else "n/a")
        )
        m0_str = (
            f"{m0['effect']:.2f}±{m0['std_error']:.2f}"
            if (m0 is not None and np.isfinite(m0["effect"]) and np.isfinite(m0["std_error"]))
            else (str(m0["model_status"]) if m0 is not None else "n/a")
        )
        m1_str = (
            f"{m1['effect']:.2f}±{m1['std_error']:.2f} (q={m1['q_value']:.3g}, N={int(m1['n_units_case'])}v{int(m1['n_units_ref'])})"
            if (m1 is not None and pd.notna(m1["n_units_case"]) and pd.notna(m1["n_units_ref"]))
            else (f"{m1['effect']:.2f}±{m1['std_error']:.2f} (q={m1['q_value']:.3g})" if m1 is not None else "n/a")
        )
        m2_str = (
            f"{m2['effect']:.2f}±{m2['std_error']:.2f}"
            if (m2 is not None and np.isfinite(m2["effect"]))
            else (str(m2["model_status"]) if m2 is not None else "n/a")
        )
        m0_str, m1_str, m2_str = (
            f"{txt} [{m['model_status']}]"
            if (m is not None and m["model_status"] in {LARGE_SHIFT_STATUS, LOW_N_STATUS} and np.isfinite(m["effect"]))
            else txt
            for m, txt in ((m0, m0_str), (m1, m1_str), (m2, m2_str))
        )
        cl = claims_by_key.get((str(lk["paper_id"]), str(lk["claim_id"])))
        repro = _link_reproduction(cl, m0.to_dict() if m0 is not None else None, lk)
        raw_dir = lk.get("direction_agreement")
        raw_repro = lk.get("reproduction_status")
        dir_agree = str(raw_dir) if (raw_dir is not None and pd.notna(raw_dir) and str(raw_dir)) else repro["direction_agreement"]
        repro_status = str(raw_repro) if (raw_repro is not None and pd.notna(raw_repro) and str(raw_repro)) else repro["reproduction_status"]
        if pending_bucket == "verified":
            verified_repro_counts[repro_status] = verified_repro_counts.get(repro_status, 0) + 1
        if repro["claimed_value"] is not None and repro["observed_value"] is not None:
            if repro["compared_quantity"] == "t_statistic":
                repro_summary = f"claimed_t={repro['claimed_value']:.2f}, m0_t={repro['observed_value']:.2f}, direction={dir_agree}"
            else:
                repro_summary = f"claimed={repro['claimed_value']:.2f}, m0={repro['observed_value']:.2f}, direction={dir_agree}"
        elif repro_status == "not_applicable":
            repro_summary = f"direction={dir_agree} ({lk.get('link_status')}/{lk.get('link_type')})"
        else:
            repro_summary = f"{repro['detail']}, direction={dir_agree}"
        lines.append(
            f"  - Link [{lk['link_status'].upper()}] {lk['claim_id']} <-> {lk['contrast_id']}:\n"
            f"      m0={m0_str} | m1={m1_str} | m2={m2_str} -> Replicate comparison: [{status}]\n"
            f"      Claim vs m0: {repro_summary} -> Reproduction: [{repro_status}]"
        )
    if pending_bucket is not None and lines:
        link_groups[pending_bucket].extend(lines)
    lines = saved_lines

    rollup_bits = ", ".join(f"{k}={v}" for k, v in sorted(verified_cmp_counts.items())) or "none"
    repro_bits = ", ".join(f"{k}={v}" for k, v in sorted(verified_repro_counts.items())) or "none"
    lines.append(
        f"  Verified headline link rollup (machine_verified/reader_verified + rubric_confirmed): "
        f"n={n_verified_rubric_links} ({rollup_bits}); reproduction (verified links): {repro_bits}"
    )
    lines.extend(link_groups["verified"] or ["  (none)"])

    for label, status_key, cl_subset, lk_lines in (
        ("UNVERIFIED", "unverified", unverified_claims, link_groups["unverified"]),
        ("DISPUTED", "disputed", disputed_claims, link_groups["disputed"]),
    ):
        lines.append(
            f"\n{label} CLAIMS & LINKS ({VERIFICATION_LABELS[status_key]}; excluded from verified headline; "
            f"claims={len(cl_subset)}, links={link_counts[status_key]}):"
        )
        lines.append("  Claims:")
        lines.extend([_format_claim_line(cl, ents_df) for cl in cl_subset] or ["    (none)"])
        lines.append("  Links:")
        lines.extend(lk_lines or ["    (none)"])

    if retracted_claims or retracted_links:
        lines.append(
            f"\nRETRACTED CLAIMS & LINKS (retracted paper; excluded from verified headline; "
            f"claims={len(retracted_claims)}, links={len(retracted_links)}):"
        )
        lines.append("  Claims:")
        lines.extend([_format_claim_line(cl, ents_df) for cl in retracted_claims] or ["    (none)"])
        lines.append("  Links:")
        lines.extend(link_groups["retracted"] or ["    (none)"])

    lines.append("\n3. MEASURED IN DATASET & ABSENT FROM EXTRACTED CLAIMS (FDR q < 0.05):")
    claimed_ids = set(claims_df["object_id"])
    if obs_df.empty:
        return "\n".join(lines)
    m1_obs = obs_df[
        (obs_df["model_id"] == "m1_replicate_adjusted")
        & _is_mapped_obs(obs_df)
        & (~obs_df["feature_id"].isin(claimed_ids))
        & (obs_df["q_value"] < 0.05)
    ].copy()
    withheld = m1_obs["model_status"] == LARGE_SHIFT_STATUS
    if withheld.any():
        lines.append(f"  ({int(withheld.sum())} q < 0.05 hits withheld: their contrasts are {LARGE_SHIFT_STATUS})")
    m1_obs = m1_obs[~withheld]
    m1_obs = m1_obs.sort_values("specificity_score", ascending=False)
    for _, row in m1_obs.head(10).iterrows():
        fid = row["feature_id"]
        fname = ents_df.loc[fid, "name"] if fid in ents_df.index else fid
        tag = "GENERIC_RESPONDER_FLAGGED" if row["is_generic_responder"] else "UNMENTIONED_IN_SOURCE_PAPER"
        prior_src = str(row["prior_source"]) if "prior_source" in row.index and pd.notna(row["prior_source"]) else "placeholder"
        is_placeholder = (
            bool(row["specificity_is_placeholder"])
            if "specificity_is_placeholder" in row.index and pd.notna(row["specificity_is_placeholder"])
            else prior_src != "empirical_contrasts"
        )
        prior_label = f"PLACEHOLDER_PRIOR:{prior_src}" if is_placeholder else f"prior={prior_src}"
        lines.append(
            f"  - {fname} ({fid}) in {row['contrast_id']}: effect={row['effect']:.2f}±{row['std_error']:.2f}, "
            f"q={row['q_value']:.3g}, specificity_score={row['specificity_score']:.2f} [{tag}; {prior_label}]"
        )

    if target_feature_id and target_feature_id in ents_df.index:
        ent_type = ents_df.loc[target_feature_id, "type"]
        if ent_type in SET_TYPES:
            reg = Registry.load(find_repo_root())
            if reg.members_of(target_feature_id, allowed_layers=("open_core",)):
                rollup = compile_set_evidence(target_feature_id, obs_df, reg=reg)
                lines.append("\n4. MEMBER-BACKED SET EVIDENCE ROLL-UP:")
                lines.append(render_set_evidence_view(rollup))

    return "\n".join(lines)


EXPRESSION_LABEL = (
    "Expression of associated genes in healthy tissue (baseline levels). "
    "This is not a statement that the disease affects these tissues or cell types."
)


def _layer_label(layer: str, licences: list[str]) -> str:
    return f"{layer}: " + ("; ".join(sorted(set(licences))) if licences else "no rows")


def _canonical_source_key(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def _check_contributed_layers(tables: list[pa.Table]) -> None:
    """Refuse a contributed row that declares a less restrictive layer than its source has on import."""
    licences = load_licence_table()
    licences_canon = {_canonical_source_key(k): v for k, v in licences.items()}
    bad = []
    for table in tables:
        for r in table.to_pylist():
            src = r["original_source"]
            src_key = _canonical_source_key(src)
            agg_key = _canonical_source_key(r["aggregator"])
            if src_key in licences_canon:
                required = licences_canon[src_key]["licence_layer"]
            elif agg_key == AGGREGATOR:
                required = "unreviewed"
            else:
                continue
            if STRICTNESS.index(r["licence_layer"]) < STRICTNESS.index(required):
                bad.append(f"{r['assertion_id']} ({src}: declares {r['licence_layer']}, source is {required})")
    if bad:
        raise ValueError(f"{len(bad)} contributed rows declare a less restrictive licence layer than their source: "
                         + "; ".join(bad[:20]))


def compile_edge_views(
    tables_dir: str | Path,
    out_dir: str | Path,
    contributed: list[str | Path] | None = None,
    combine: list[str] | None = None,
) -> dict[str, Any]:
    """Write one SQLite edges view per licence layer (edges_<layer>.sqlite, tables `edges`, `levels`, `view_meta`).

    `contributed` adds the project's own rows in the assertions layout. Rows are only appended: a contributed row
    that contradicts an imported one sits beside it, and an assertion_id used twice is an error. A combined view of
    the layers in `combine` is written only when asked, labelled with the most restrictive layer in it.
    """
    tdir = Path(tables_dir)
    if tdir.is_symlink():
        raise ValueError(f"{tdir} is a symlink; refused")
    assertions = read_table(tdir / "assertions.parquet", "assertions")
    levels = read_table(tdir / "levels.parquet", "levels")
    contrib = [read_table(p, "assertions") for p in (contributed or [])]
    _check_contributed_layers(contrib)
    edges_tbl = pa.concat_tables([assertions] + contrib)
    ids = edges_tbl.column("assertion_id").to_pylist()
    if len(ids) != len(set(ids)):
        raise ValueError("a contributed row reuses an existing assertion_id; rows are appended, never overwritten")
    if combine and set(combine) - set(LAYERS):
        raise ValueError(f"unknown layers to combine: {sorted(set(combine) - set(LAYERS))}")

    edges = edges_tbl.to_pylist()
    for r in edges:
        r["publication_ids"] = ";".join(r["publication_ids"])
    lv = levels.to_pylist()
    views = {f"edges_{layer}.sqlite": [layer] for layer in LAYERS}
    if combine:
        views["edges_combined.sqlite"] = sorted(set(combine), key=LAYERS.index)
    out = prepare_out_dir(out_dir, list(views))

    summary: dict[str, Any] = {"out_dir": str(out), "views": {}}
    for fname, layers in views.items():
        e = [r for r in edges if r["licence_layer"] in layers]
        l = [r for r in lv if r["licence_layer"] in layers]
        present = {r["licence_layer"] for r in e + l}
        top = strictest(present or layers)
        label = _layer_label(top, [r["licence"] for r in e + l if r["licence_layer"] == top])
        meta = [("layers", ",".join(layers)), ("licence_label", label), ("n_edges", str(len(e))),
                ("n_levels", str(len(l))), ("sources", ",".join(sorted({r["original_source"] for r in e + l})))]
        conn = sqlite3.connect(out / fname)
        try:
            for name, schema, rows in (("edges", edges_tbl.schema, e), ("levels", levels.schema, l)):
                cols = schema.names
                sql_types = {f.name: "REAL" if pa.types.is_floating(f.type) else
                             "INTEGER" if pa.types.is_integer(f.type) else "TEXT" for f in schema}
                conn.execute(f"CREATE TABLE {name} (" + ", ".join(f"{c} {sql_types[c]}" for c in cols) + ")")
                conn.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(cols))})",
                                 [tuple(r[c] for c in cols) for r in rows])
            conn.execute("CREATE TABLE view_meta (key TEXT, value TEXT)")
            conn.executemany("INSERT INTO view_meta VALUES (?, ?)", meta)
            conn.commit()
            found = {r[0] for t in ("edges", "levels") for r in conn.execute(f"SELECT DISTINCT licence_layer FROM {t}")}
        finally:
            conn.close()
        if found - set(layers):
            raise RuntimeError(f"{fname} holds rows from layers {sorted(found - set(layers))}")
        summary["views"][fname] = {"layers": layers, "licence_label": label, "n_edges": len(e), "n_levels": len(l)}
    return summary


def _open_view(views_dir: Path, layer: str) -> sqlite3.Connection:
    if layer != "combined" and layer not in LAYERS:
        raise ValueError(f"layer must be one of {LAYERS + ('combined',)}, got {layer!r}")
    if views_dir.is_symlink():
        raise ValueError(f"{views_dir} is a symlink; refused")
    path = views_dir / f"edges_{layer}.sqlite"
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path} is a symlink or not a file; refused")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _drug_source_ids(rows: list[dict[str, Any]], drug: str) -> list[str]:
    found: set[str] = set()
    for r in rows:
        if r["source_detail"] is not None:
            detail = json.loads(r["source_detail"])
            if isinstance(detail, dict) and isinstance(detail.get("source_id"), str) and detail["source_id"]:
                found.add(detail["source_id"])
    if found:
        return sorted(found)
    if CHEMBL_ID_RE.fullmatch(drug):
        return [drug]
    return []


def _drug_source_id(rows: list[dict[str, Any]], drug: str) -> str | None:
    ids = _drug_source_ids(rows, drug)
    return ids[0] if ids else None


def _drug_matches_candidates(drug_entry: dict[str, Any], candidates: set[str]) -> bool:
    if drug_entry["drug_id"] in candidates or drug_entry.get("source_id") in candidates:
        return True
    if any(sid in candidates for sid in drug_entry.get("source_ids") or ()):
        return True
    if any(link.get("source_id") in candidates for link in drug_entry.get("disease_links") or ()):
        return True
    if any(tgt.get("source_id") in candidates for tgt in drug_entry.get("targets") or ()):
        return True
    return False


def _drug_query_candidates(drug_id: str, registry: Registry | None = None) -> set[str]:
    candidates: set[str] = {drug_id.strip()}
    norm_chembl = normalise_chembl_id(drug_id)
    if norm_chembl:
        candidates.add(norm_chembl)
    norm_chebi = normalise_chebi_id(drug_id)
    if norm_chebi:
        candidates.add(norm_chebi)
    if registry is not None:
        if norm_chembl:
            mapped = registry.resolve_chembl_to_chebi(norm_chembl)
            if mapped:
                candidates.add(mapped)
        if norm_chebi:
            candidates.update(registry.chebi_to_chembl_ids(norm_chebi))
    return candidates


def _target_row_dict(r: dict[str, Any], gene_ids: set[str] | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "gene_id": r["object_id"],
        "symbol": r["object_name"],
        "action": r["relationship_source"],
        "source": r["original_source"],
        "licence_layer": r["licence_layer"],
        "release": r["release"],
    }
    if gene_ids is not None:
        item["target_associated_in_view"] = r["object_id"] in gene_ids
    if r["source_detail"] is not None:
        detail = json.loads(r["source_detail"])
        if isinstance(detail, dict) and isinstance(detail.get("source_id"), str) and detail["source_id"]:
            item["source_id"] = detail["source_id"]
    return item


def disease_query(
    views_dir: str | Path,
    disease_id: str,
    layer: str = "open_core",
    n_expression_genes: int = 5,
    n_top: int = 5,
    *,
    drug_id: str | None = None,
    registry: Registry | None = None,
) -> dict[str, Any]:
    """Genes associated with a disease, drugs acting on them, and where the top genes are expressed, from one view."""
    disease = normalise_curie(disease_id)
    conn = _open_view(Path(views_dir), layer)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM view_meta")}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges")]
        levels = [dict(r) for r in conn.execute("SELECT * FROM levels")]
    finally:
        conn.close()
    by_score = lambda r: (r["score"] is None, -(r["score"] or 0.0))

    gene_edges: dict[str, list[dict[str, Any]]] = {}
    for r in edges:
        if r["object_id"] == disease and r["subject_type"] == "gene":
            gene_edges.setdefault(r["subject_id"], []).append(r)
    genes = []
    for gene, rows in gene_edges.items():
        scores = [r["score"] for r in rows if r["score"] is not None]
        overall = [r["score"] for r in rows if r["original_source"] == "open_targets" and r["score"] is not None]
        genes.append({
            "gene_id": gene,
            "symbol": rows[0]["subject_name"],
            "rank_score": overall[0] if overall else (max(scores) if scores else None),
            "rank_basis": "open_targets overall score" if overall else "highest source score in this view",
            "edges": [{"source": r["original_source"], "relationship_source": r["relationship_source"],
                       "relationship_type": r["relationship_type"], "score": r["score"], "release": r["release"],
                       "source_tier": r["source_tier"], "licence_layer": r["licence_layer"]}
                      for r in sorted(rows, key=by_score)],
        })
    genes.sort(key=lambda g: (g["rank_score"] is None, -(g["rank_score"] or 0.0), g["gene_id"]))
    gene_ids = {g["gene_id"] for g in genes}

    dd = [r for r in edges if r["object_id"] == disease and r["subject_type"] == "drug"]
    linked = {r["subject_id"] for r in dd}
    dt = [r for r in edges if r["subject_type"] == "drug" and r["object_type"] == "gene"
          and (r["subject_id"] in linked or r["object_id"] in gene_ids)]
    drugs = []
    for drug in sorted(linked | {r["subject_id"] for r in dt}):
        links = [r for r in dd if r["subject_id"] == drug]
        targets = [r for r in dt if r["subject_id"] == drug]
        all_drug_rows = links + targets
        src_ids = _drug_source_ids(all_drug_rows, drug)
        drugs.append({
            "drug_id": drug,
            "source_id": src_ids[0] if src_ids else None,
            "source_ids": src_ids,
            "name": all_drug_rows[0]["subject_name"],
            "disease_links": [_disease_link(r) for r in links],
            "targets": [_target_row_dict(r, gene_ids) for r in targets],
        })
    if drug_id is not None:
        candidates = _drug_query_candidates(drug_id, registry=registry)
        drugs = [d for d in drugs if _drug_matches_candidates(d, candidates)]

    def top(rows: list[dict[str, Any]], cell: bool) -> list[dict[str, Any]]:
        out = []
        for r in sorted(rows, key=lambda r: -r["value"])[:n_top]:
            item = {"tissue_id": r["tissue_id"], "tissue": r["tissue_name"] or r["tissue_from_source"],
                    "tissue_from_source": r["tissue_from_source"], "value": r["value"]}
            if cell:
                item.update(cell_type_id=r["cell_type_id"], cell_type=r["cell_type_name"] or r["cell_type_from_source"])
            out.append(item)
        return out

    levels_by_gene: dict[str, list[dict[str, Any]]] = {}
    for r in levels:
        levels_by_gene.setdefault(r["feature_id"], []).append(r)
    expression = []
    for gene in [g["gene_id"] for g in genes if g["gene_id"] in levels_by_gene][:n_expression_genes]:
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in levels_by_gene[gene]:
            groups.setdefault((r["original_source"], r["unit"]), []).append(r)
        by_source = []
        for (src, unit), rows in sorted(groups.items()):
            has_cell = [r["cell_type_id"] is not None or r["cell_type_from_source"] is not None for r in rows]
            cell_rows = [r for r, c in zip(rows, has_cell) if c]
            tissue_rows = [r for r, c in zip(rows, has_cell) if not c]
            by_source.append({"source": src, "unit": unit, "licence_layer": rows[0]["licence_layer"], "n_rows": len(rows),
                              "top_tissues": top(tissue_rows, False), "top_cell_types": top(cell_rows, True)})
        expression.append({"gene_id": gene, "symbol": levels_by_gene[gene][0]["feature_name"], "by_source": by_source})

    return {
        "disease_id": disease,
        "view": layer,
        "layers": meta["layers"].split(","),
        "licence_label": meta["licence_label"],
        "genes": genes,
        "drugs": drugs,
        "expression_label": EXPRESSION_LABEL,
        "expression": expression,
    }


def drug_query(
    views_dir: str | Path,
    drug_id: str,
    layer: str = "open_core",
    *,
    registry: Registry | None = None,
) -> dict[str, Any]:
    """Resolve a ChEBI or ChEMBL drug ID against one edges view, returning matching drug edges and provenance."""
    conn = _open_view(Path(views_dir), layer)
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM view_meta")}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges WHERE subject_type = 'drug'")]
    finally:
        conn.close()

    candidates = _drug_query_candidates(drug_id, registry=registry)
    matched_drugs: set[str] = set()
    for r in edges:
        if r["subject_id"] in candidates or any(sid in candidates for sid in _drug_source_ids([r], r["subject_id"])):
            matched_drugs.add(r["subject_id"])

    by_drug: dict[str, list[dict[str, Any]]] = {}
    for r in edges:
        if r["subject_id"] in matched_drugs:
            by_drug.setdefault(r["subject_id"], []).append(r)

    drugs = []
    for did in sorted(by_drug):
        rows = by_drug[did]
        dd = [r for r in rows if r["object_type"] == "disease"]
        dt = [r for r in rows if r["object_type"] == "gene"]
        src_ids = _drug_source_ids(rows, did)
        drugs.append({
            "drug_id": did,
            "source_id": src_ids[0] if src_ids else None,
            "source_ids": src_ids,
            "name": rows[0]["subject_name"],
            "disease_links": [{**_disease_link(r), "disease_id": r["object_id"], "release": r["release"]} for r in dd],
            "targets": [_target_row_dict(r) for r in dt],
        })
    return {
        "query": drug_id,
        "view": layer,
        "layers": meta["layers"].split(","),
        "licence_label": meta["licence_label"],
        "drugs": drugs,
    }


def _disease_link(r: dict[str, Any]) -> dict[str, Any]:
    detail = json.loads(r["source_detail"]) if r["source_detail"] is not None else None
    stages = detail.get("clinicalStages") if isinstance(detail, dict) else None
    if not (isinstance(stages, list) and stages and all(isinstance(s, str) for s in stages)):
        stages = None
    out: dict[str, Any] = {
        "source": r["original_source"],
        "detail": detail,
        "clinical_stages": stages,
        "licence_layer": r["licence_layer"],
        "release": r["release"],
    }
    if isinstance(detail, dict) and isinstance(detail.get("source_id"), str) and detail["source_id"]:
        out["source_id"] = detail["source_id"]
    return out


def _render_link(link: dict[str, Any]) -> str:
    if link["detail"] is None:
        return f"{link['source']} (no detail given)"
    if link["clinical_stages"] is not None:
        return f"{link['source']} ({'/'.join(link['clinical_stages'])})"
    return f"{link['source']} (no clinical stage given; detail: {json.dumps(link['detail'], sort_keys=True)})"


def render_disease_query(result: dict[str, Any], n_genes: int = 10) -> str:
    fmt = lambda v: "n/a" if v is None else f"{v:.3f}"
    lines = [f"=== {result['disease_id']} in view '{result['view']}' ({result['licence_label']}) ==="]
    lines.append(f"\n1. GENES ASSOCIATED WITH THE DISEASE: {len(result['genes'])} (top {n_genes})")
    for g in result["genes"][:n_genes]:
        srcs = ", ".join(f"{e['source']}={fmt(e['score'])}"
                         + (f" [{e['relationship_type']}]" if e["relationship_type"] else "") for e in g["edges"])
        release = ",".join(sorted({e["release"] for e in g["edges"]}))
        lines.append(f"  - {g['symbol'] or 'no symbol given'} ({g['gene_id']}) rank={fmt(g['rank_score'])} by {g['rank_basis']}, "
                     f"release={release}: {srcs}")
    lines.append(f"\n2. DRUGS ACTING ON THESE GENES OR LINKED TO THE DISEASE: {len(result['drugs'])}")
    for d in result["drugs"]:
        links = ", ".join(_render_link(l) for l in d["disease_links"])
        tg = ", ".join(f"{t['action']} {t['symbol'] or t['gene_id']}" + ("" if t["target_associated_in_view"] else " (not associated in this view)")
                       for t in d["targets"])
        src_ids = d.get("source_ids") or ([d["source_id"]] if d.get("source_id") else [])
        extra_ids = [sid for sid in src_ids if sid != d["drug_id"]]
        id_label = (
            f"{d['drug_id']}, source {', '.join(extra_ids)}"
            if extra_ids
            else d["drug_id"]
        )
        lines.append(f"  - {d['name'] or 'no name given'} ({id_label}): disease links [{links or 'none in this view'}]; targets [{tg or 'none in this view'}]")
    lines.append(f"\n3. {result['expression_label']}")
    for g in result["expression"]:
        lines.append(f"  {g['symbol'] or 'no symbol given'} ({g['gene_id']}):")
        for s in g["by_source"]:
            tis = ", ".join(f"{t['tissue']} ({t['tissue_from_source']}) {t['value']:.4g}" for t in s["top_tissues"]) or "none"
            cel = ", ".join(f"{t['cell_type']}" + (f" in {t['tissue']}" if t["tissue"] else " (no tissue given)")
                            + f" {t['value']:.4g}" for t in s["top_cell_types"]) or "none"
            lines.append(f"    {s['source']} [{s['unit']}], {s['n_rows']} rows. Tissues: {tis}. Cell types: {cel}")
    return "\n".join(lines)


OPEN_CORE_VIEWS_FORMAT = "open_core_views_v1"
OPEN_CORE_VIEW_FILES = ("edges_open_core.json", "levels_open_core.json", "view_meta.json")
OPEN_CORE_VIEWS_LICENSE = (
    "per-source open_core terms (see view_meta.licence_label and LICENSE-DATA.md)"
)
OPEN_CORE_MANIFEST_KEYS = frozenset({
    "format",
    "disease_id",
    "release",
    "layer",
    "license",
    "sources",
    "n_edges",
    "n_levels",
    "files",
    "sha256",
})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CURIE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*:[A-Za-z0-9]+$")
_RELEASE_RE = re.compile(r"^[0-9]{2}\.[0-9]{2}(?:\.[0-9]+)?$")
_DIGITS_RE = re.compile(r"^[0-9]+$")


def _reject_nonfinite(const: str) -> Any:
    raise ValueError(f"non-finite JSON constant {const!r} is not allowed")


def _parse_strict_nonneg_int(val: Any, label: str) -> int:
    if type(val) is int:
        if val < 0:
            raise ValueError(f"{label} must be >= 0, got {val!r}")
        return val
    if isinstance(val, str) and _DIGITS_RE.fullmatch(val):
        return int(val)
    raise ValueError(f"{label} must be a non-negative integer, got {val!r}")


def _open_core_allowed_sources() -> set[str]:
    table = load_licence_table()
    return {sid for sid, row in table.items() if row["licence_layer"] == "open_core"}


def _validate_open_core_manifest(manifest: Any, manifest_path: Path) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ValueError(f"{manifest_path} must contain a JSON object")
    missing_keys = sorted(OPEN_CORE_MANIFEST_KEYS - set(manifest))
    extra_keys = sorted(set(manifest) - OPEN_CORE_MANIFEST_KEYS)
    if missing_keys:
        raise ValueError(f"{manifest_path} missing required key(s): {missing_keys}")
    if extra_keys:
        raise ValueError(f"{manifest_path} contains unexpected top-level key(s): {extra_keys}")
    if manifest["format"] != OPEN_CORE_VIEWS_FORMAT:
        raise ValueError(f"{manifest_path} format must be {OPEN_CORE_VIEWS_FORMAT!r}, got {manifest['format']!r}")
    if manifest["layer"] != "open_core":
        raise ValueError(f"{manifest_path} layer must be 'open_core', got {manifest['layer']!r}")
    if manifest["license"] != OPEN_CORE_VIEWS_LICENSE:
        raise ValueError(
            f"{manifest_path} license must be {OPEN_CORE_VIEWS_LICENSE!r}, got {manifest['license']!r}"
        )
    disease_id = manifest["disease_id"]
    if not isinstance(disease_id, str) or not _CURIE_RE.fullmatch(disease_id):
        raise ValueError(f"{manifest_path} disease_id must be a valid CURIE (e.g. 'MONDO:0001734'), got {disease_id!r}")
    release = manifest["release"]
    if not isinstance(release, str) or not _RELEASE_RE.fullmatch(release):
        raise ValueError(f"{manifest_path} release must match YY.MM[.patch], got {release!r}")
    for count_key in ("n_edges", "n_levels"):
        val = manifest[count_key]
        if type(val) is not int or val < 0:
            raise ValueError(f"{manifest_path} {count_key} must be a non-negative int, got {val!r}")
    sources = manifest["sources"]
    if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources) or sources != sorted(set(sources)):
        raise ValueError(f"{manifest_path} sources must be a sorted list of unique strings")
    if manifest["files"] != list(OPEN_CORE_VIEW_FILES):
        raise ValueError(f"{manifest_path} files must be {list(OPEN_CORE_VIEW_FILES)!r}")
    sha_map = manifest["sha256"]
    if not isinstance(sha_map, dict) or set(sha_map) != set(OPEN_CORE_VIEW_FILES):
        raise ValueError(f"{manifest_path} sha256 keys must be {sorted(OPEN_CORE_VIEW_FILES)}")
    for name in OPEN_CORE_VIEW_FILES:
        digest = sha_map[name]
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ValueError(f"{manifest_path} has invalid sha256 for {name!r}")
    return manifest


def _check_typed_value(table_name: str, idx: int, col: str, val: Any, ftype: pa.DataType, required: bool) -> None:
    if val is None:
        if required:
            raise ValueError(f"{table_name}[{idx}].{col} is required and cannot be null")
        return
    if pa.types.is_floating(ftype):
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            raise ValueError(f"{table_name}[{idx}].{col} must be a finite number, got {val!r}")
        if table_name == "edges" and col == "score" and not (0.0 <= float(val) <= 1.0):
            raise ValueError(f"{table_name}[{idx}].score out of [0, 1] bounds: {val!r}")
        if table_name == "levels" and col == "value" and float(val) < 0.0:
            raise ValueError(f"{table_name}[{idx}].value must be >= 0, got {val!r}")
        return
    if pa.types.is_integer(ftype):
        if type(val) is not int:
            raise ValueError(f"{table_name}[{idx}].{col} must be an integer, got {val!r}")
        return
    if not isinstance(val, str):
        raise ValueError(f"{table_name}[{idx}].{col} must be a string, got {type(val).__name__}")


def _check_open_core_rows(
    edges: list[dict[str, Any]],
    levels: list[dict[str, Any]],
    view_meta: dict[str, Any],
    allowed_sources: set[str],
    *,
    manifest: dict[str, Any] | None = None,
) -> None:
    if view_meta.get("layers") != "open_core":
        raise ValueError(f"view_meta layers must be 'open_core', got {view_meta.get('layers')!r}")
    if _parse_strict_nonneg_int(view_meta.get("n_edges"), "view_meta.n_edges") != len(edges):
        raise ValueError(f"view_meta n_edges={view_meta.get('n_edges')!r} != {len(edges)}")
    if _parse_strict_nonneg_int(view_meta.get("n_levels"), "view_meta.n_levels") != len(levels):
        raise ValueError(f"view_meta n_levels={view_meta.get('n_levels')!r} != {len(levels)}")
    if manifest is not None:
        if manifest["n_edges"] != len(edges):
            raise ValueError(f"manifest n_edges={manifest['n_edges']} != {len(edges)}")
        if manifest["n_levels"] != len(levels):
            raise ValueError(f"manifest n_levels={manifest['n_levels']} != {len(levels)}")

    specs = (
        ("edges", edges, SCHEMAS["assertions"], set(REQUIRED["assertions"]), "assertion_id"),
        ("levels", levels, SCHEMAS["levels"], set(REQUIRED["levels"]), "level_id"),
    )
    direct_allowed = allowed_sources - {"open_targets"}
    for table_name, rows, schema, required_cols, id_col in specs:
        expected_cols = schema.names
        expected_set = set(expected_cols)
        col_types = {f.name: f.type for f in schema}
        seen_ids: set[str] = set()
        for idx, row in enumerate(rows):
            if not isinstance(row, dict) or set(row) != expected_set:
                raise ValueError(f"{table_name}[{idx}] columns do not match schema {expected_cols}")
            for col in expected_cols:
                _check_typed_value(table_name, idx, col, row[col], col_types[col], col in required_cols)
            row_id = row[id_col]
            if row_id in seen_ids:
                raise ValueError(f"{table_name}[{idx}] duplicate {id_col}={row_id!r}")
            seen_ids.add(row_id)
            if row["source_tier"] not in SOURCE_TIERS:
                raise ValueError(f"{table_name}[{idx}] unknown source_tier={row['source_tier']!r}")
            if row["licence_layer"] != "open_core":
                raise ValueError(
                    f"{table_name}[{idx}] has non-open_core licence_layer={row['licence_layer']!r}; refused"
                )
            src = row["original_source"]
            if src not in allowed_sources:
                raise ValueError(
                    f"{table_name}[{idx}] uses disallowed or unreviewed original_source={src!r}; refused"
                )
            if table_name == "edges":
                detail_raw = row["source_detail"]
                if detail_raw is not None:
                    try:
                        detail = json.loads(detail_raw, parse_constant=_reject_nonfinite)
                    except ValueError as exc:
                        raise ValueError(f"edges[{idx}].source_detail is invalid JSON: {exc}") from exc
                    if not isinstance(detail, dict):
                        raise ValueError(f"edges[{idx}].source_detail must decode to a JSON object")
                else:
                    detail = None
                if src == "open_targets":
                    if not isinstance(detail, dict) or not isinstance(detail.get("combines_datasources"), list):
                        raise ValueError(f"edges[{idx}] open_targets row missing combines_datasources list")
                    combines = detail["combines_datasources"]
                    if not combines or not all(isinstance(ds, str) for ds in combines):
                        raise ValueError(f"edges[{idx}] open_targets combines_datasources must be a non-empty list[str]")
                    bad_inputs = [ds for ds in combines if ds not in direct_allowed]
                    if bad_inputs:
                        raise ValueError(
                            f"edges[{idx}] open_targets combines_datasources includes non-open_core source(s): {bad_inputs}"
                        )

    meta_sources = [s for s in str(view_meta.get("sources") or "").split(",") if s]
    bad_meta = [s for s in meta_sources if s not in allowed_sources]
    if bad_meta:
        raise ValueError(f"view_meta sources includes non-open_core source(s): {bad_meta}")
    row_sources = sorted({r["original_source"] for r in edges + levels})
    if sorted(meta_sources) != row_sources:
        raise ValueError(f"view_meta sources {sorted(meta_sources)} != row sources {row_sources}")
    if manifest is not None and manifest["sources"] != row_sources:
        raise ValueError(f"manifest sources {manifest['sources']} != row sources {row_sources}")


def _create_edges_sqlite(
    db_path: Path,
    edges: list[dict[str, Any]],
    levels: list[dict[str, Any]],
    view_meta: dict[str, Any],
) -> None:
    meta_rows = [(str(k), str(v)) for k, v in view_meta.items()]
    conn = sqlite3.connect(db_path)
    try:
        for name, schema, rows in (("edges", SCHEMAS["assertions"], edges), ("levels", SCHEMAS["levels"], levels)):
            cols = schema.names
            sql_types = {
                f.name: "REAL" if pa.types.is_floating(f.type)
                else "INTEGER" if pa.types.is_integer(f.type) else "TEXT"
                for f in schema
            }
            conn.execute(f"CREATE TABLE {name} (" + ", ".join(f"{c} {sql_types[c]}" for c in cols) + ")")
            conn.executemany(
                f"INSERT INTO {name} VALUES ({', '.join('?' * len(cols))})",
                [tuple(r[c] for c in cols) for r in rows],
            )
        conn.execute("CREATE TABLE view_meta (key TEXT, value TEXT)")
        conn.executemany("INSERT INTO view_meta VALUES (?, ?)", meta_rows)
        conn.commit()
        found = {r[0] for t in ("edges", "levels") for r in conn.execute(f"SELECT DISTINCT licence_layer FROM {t}")}
    finally:
        conn.close()
    if found - {"open_core"}:
        raise RuntimeError(f"{db_path.name} holds rows from layers {sorted(found - {'open_core'})}")


def export_open_core_views(
    views_dir: str | Path,
    out_dir: str | Path,
    *,
    disease_id: str,
    release: str,
) -> dict[str, Any]:
    """Export strictly open_core rows from edges_open_core.sqlite into plain-text UTF-8 JSON files."""
    norm_disease = normalise_curie(disease_id)
    if not isinstance(norm_disease, str) or not _CURIE_RE.fullmatch(norm_disease):
        raise ValueError(f"disease_id must be a valid CURIE, got {disease_id!r}")
    if not isinstance(release, str) or not _RELEASE_RE.fullmatch(release):
        raise ValueError(f"release must match YY.MM[.patch], got {release!r}")

    conn = _open_view(Path(views_dir), "open_core")
    conn.row_factory = sqlite3.Row
    try:
        view_meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM view_meta ORDER BY key")}
        edges = [dict(r) for r in conn.execute("SELECT * FROM edges ORDER BY rowid")]
        levels = [dict(r) for r in conn.execute("SELECT * FROM levels ORDER BY rowid")]
    finally:
        conn.close()

    allowed = _open_core_allowed_sources()
    _check_open_core_rows(edges, levels, view_meta, allowed)

    out = prepare_out_dir(out_dir, [*OPEN_CORE_VIEW_FILES, "manifest.json"])
    payloads = {
        "edges_open_core.json": json.dumps(edges, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n",
        "levels_open_core.json": json.dumps(levels, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n",
        "view_meta.json": json.dumps(view_meta, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n",
    }
    sha_map: dict[str, str] = {}
    for name in OPEN_CORE_VIEW_FILES:
        raw = payloads[name].encode("utf-8")
        write_bytes_new(out / name, raw)
        sha_map[name] = hashlib.sha256(raw).hexdigest()

    manifest = {
        "format": OPEN_CORE_VIEWS_FORMAT,
        "disease_id": norm_disease,
        "release": release,
        "layer": "open_core",
        "license": OPEN_CORE_VIEWS_LICENSE,
        "sources": sorted({r["original_source"] for r in edges + levels}),
        "n_edges": len(edges),
        "n_levels": len(levels),
        "files": list(OPEN_CORE_VIEW_FILES),
        "sha256": sha_map,
    }
    write_bytes_new(
        out / "manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=1, allow_nan=False) + "\n").encode("utf-8"),
    )
    return {
        "out_dir": str(out),
        "disease_id": norm_disease,
        "release": release,
        "layer": "open_core",
        "n_edges": len(edges),
        "n_levels": len(levels),
        "sources": manifest["sources"],
    }


def _load_open_core_view(src_dir: str | Path) -> tuple[dict[str, Any], list[Any], list[Any], dict[str, Any]]:
    """Read and fully check one stored open-core views folder: (manifest, edges, levels, view_meta)."""
    src = Path(src_dir)
    if src.is_symlink():
        raise ValueError(f"{src} is a symlink; refused")
    if not src.is_dir():
        raise FileNotFoundError(f"{src} is not a directory")

    manifest_path = src / "manifest.json"
    manifest_raw = read_regular_file(manifest_path).decode("utf-8")
    manifest = _validate_open_core_manifest(
        json.loads(manifest_raw, parse_constant=_reject_nonfinite),
        manifest_path,
    )
    expected_names = set(OPEN_CORE_VIEW_FILES)
    sha_map = manifest["sha256"]

    actual_files: set[str] = set()
    for entry in sorted(src.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            raise ValueError(f"{entry} is a symlink; refused")
        if entry.is_dir():
            raise ValueError(f"{entry} is an unexpected subdirectory")
        if entry.name != "manifest.json":
            actual_files.add(entry.name)
    if actual_files != expected_names:
        raise ValueError(f"{src} entries {sorted(actual_files)} != expected {sorted(expected_names)}")

    parsed: dict[str, Any] = {}
    for name in OPEN_CORE_VIEW_FILES:
        digest = sha_map[name]
        raw = read_regular_file(src / name)
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != digest:
            raise ValueError(f"{src / name}: sha256 mismatch (expected {digest}, got {actual_sha})")
        parsed[name] = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonfinite)

    edges = parsed["edges_open_core.json"]
    levels = parsed["levels_open_core.json"]
    view_meta = parsed["view_meta.json"]
    if not isinstance(edges, list) or not isinstance(levels, list) or not isinstance(view_meta, dict):
        raise ValueError(f"{src} view JSON payloads have invalid types")

    _check_open_core_rows(edges, levels, view_meta, _open_core_allowed_sources(), manifest=manifest)

    return manifest, edges, levels, view_meta


def _merge_rows(table: str, id_col: str, per_view: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for rows in per_view:
        for row in rows:
            seen = merged.setdefault(row[id_col], row)
            if seen != row:
                raise ValueError(f"{table} {id_col}={row[id_col]!r} appears in two views with different content")
    return list(merged.values())


def materialize_open_core_views(src_dirs: str | Path | list[str | Path], out_views_dir: str | Path) -> dict[str, Any]:
    """Build ephemeral edges_open_core.sqlite from one or more verified plain-text open-core JSON views.

    Every folder is checked on its own. Rows shared between diseases (same id, same content) are kept once."""
    srcs = [src_dirs] if isinstance(src_dirs, (str, Path)) else list(src_dirs)
    if not srcs:
        raise ValueError("give at least one views folder")
    views = [_load_open_core_view(src) for src in srcs]
    disease_ids = [m["disease_id"] for m, *_ in views]
    if len(set(disease_ids)) != len(disease_ids):
        raise ValueError(f"views folders hold the same disease more than once: {sorted(disease_ids)}")
    releases = {m["release"] for m, *_ in views}
    if len(releases) != 1:
        raise ValueError(f"views folders come from different releases: {sorted(releases)}")
    if len(views) == 1:
        manifest, edges, levels, view_meta = views[0]
    else:
        manifest = views[0][0]
        edges = _merge_rows("edges", "assertion_id", [v[1] for v in views])
        levels = _merge_rows("levels", "level_id", [v[2] for v in views])
        rows = edges + levels
        view_meta = {
            "layers": "open_core",
            "licence_label": _layer_label("open_core", [r["licence"] for r in rows]),
            "n_edges": str(len(edges)),
            "n_levels": str(len(levels)),
            "sources": ",".join(sorted({r["original_source"] for r in rows})),
        }

    out = prepare_out_dir(out_views_dir, ["edges_open_core.sqlite"])
    _create_edges_sqlite(out / "edges_open_core.sqlite", edges, levels, view_meta)
    return {
        "out_dir": str(out),
        **({"disease_id": manifest["disease_id"]} if len(views) == 1 else {"disease_ids": disease_ids}),
        "release": manifest["release"],
        "layer": "open_core",
        "views": {
            "edges_open_core.sqlite": {
                "layers": ["open_core"],
                "licence_label": view_meta.get("licence_label"),
                "n_edges": len(edges),
                "n_levels": len(levels),
            }
        },
    }


SET_TYPES = frozenset({"complex", "protein_family", "pathway_or_process", "cellular_component"})
REPLICATE_ROLLUP_MODELS = ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted")
UNCERTAIN_NORM_FLAGS = frozenset({"large_one_way_shift", "no_defensible_method"})
_ROLE_PRIORITY = {
    "subunit": 0,
    "partof": 1,
    "isa": 2,
    "pathway_member": 3,
    "annotated_gene": 4,
    "paralog_subunit": 5,
    "transitive_annotated_gene": 6,
    "transitive_partof": 7,
    "transitive_isa": 8,
}


def _load_observations_input(observations: pd.DataFrame | str | Path) -> pd.DataFrame:
    if isinstance(observations, pd.DataFrame):
        return observations.copy()
    path = Path(observations)
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    if path.is_dir():
        pq_files = sorted(path.rglob("*.parquet"))
        for p in pq_files:
            if p.is_symlink():
                raise ValueError(f"{p} is a symlink; refused")
        return pd.concat([pq.read_table(p).to_pandas() for p in pq_files], ignore_index=True) if pq_files else pd.DataFrame()
    if not path.is_file():
        raise FileNotFoundError(f"{path} does not exist")
    if path.suffix == ".parquet":
        return pq.read_table(path).to_pandas()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return pd.read_sql_query("SELECT * FROM observations", conn) if "observations" in tables else pd.DataFrame()
    finally:
        conn.close()


def compile_set_evidence(
    set_id: str,
    observations: pd.DataFrame | str | Path,
    reg: Registry | None = None,
    *,
    contrast_id: str | None = None,
    model_id: str = "m1_replicate_adjusted",
    allowed_layers: Iterable[str] = ("open_core",),
    member_source: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compile member-backed recomputed evidence for a set (`complex`, `protein_family`, `pathway_or_process`,
    `cellular_component`).

    Enforces three rules:
    1. Recomputed replicate-level observations only (`m0_author`, `m1_replicate_adjusted`, `m2_composition_adjusted`);
       `author_reported_summary` rows are never mixed into set roll-ups and are counted separately.
    2. Non-human measured genes (mouse, rat, zebrafish, fly, worm, ...) map to canonical human set members via
       Ensembl Compara orthologs in `Registry`.
    3. Every contrast reports `n_measured_members`, `n_unmeasured_members`, `n_total_members`, `completeness`, and
       names the unmeasured members explicitly so 1 measured subunit is never presented as a whole complex.
    """
    layers = tuple(dict.fromkeys(allowed_layers))
    if not layers or set(layers) - set(LAYERS):
        raise ValueError(f"allowed_layers must be a non-empty subset of {LAYERS}, got {layers!r}")
    if model_id not in REPLICATE_ROLLUP_MODELS:
        raise ValueError(
            f"Set roll-ups use recomputed replicate-level observations only ({REPLICATE_ROLLUP_MODELS}); "
            f"got model_id={model_id!r}"
        )

    reg_inst = reg if reg is not None else Registry.load(find_repo_root(repo_root))
    term = reg_inst.get(set_id)
    if term is None:
        raise KeyError(f"Set ID {set_id!r} is not in the registry")
    if term["type"] not in SET_TYPES:
        raise ValueError(f"{set_id!r} has registry type {term['type']!r}, expected one of {sorted(SET_TYPES)}")
    set_layer = term.get("licence_layer", "open_core")
    if set_layer not in layers:
        raise PermissionError(
            f"Set {set_id!r} has licence_layer {set_layer!r}, which is excluded by allowed_layers={layers}"
        )

    raw_members = reg_inst.members_of(set_id, allowed_layers=layers)
    if member_source is not None:
        raw_members = [m for m in raw_members if m["source"] == member_source]

    canonical: dict[str, dict[str, Any]] = {}
    member_sources: set[str] = set()
    for m in raw_members:
        hgid = m["human_gene_id"]
        member_sources.add(m["source"])
        prev = canonical.get(hgid)
        if prev is None or _ROLE_PRIORITY.get(m["member_role"], 99) < _ROLE_PRIORITY.get(prev["member_role"], 99):
            canonical[hgid] = {
                "human_gene_id": hgid,
                "human_symbol": m["human_symbol"],
                "member_role": m["member_role"],
                "stoichiometry": m["stoichiometry"],
                "source": m["source"],
                "release": m["release"],
                "licence_layer": m["licence_layer"],
            }
    n_total = len(canonical)

    obs_df = _load_observations_input(observations)
    n_author_excluded = 0
    n_uncertain_withheld = 0
    n_nonfinite_dropped = 0
    by_contrast: list[dict[str, Any]] = []

    if not obs_df.empty and n_total > 0:
        required_cols = {"contrast_id", "model_id", "feature_id", "effect", "p_value"}
        missing_cols = sorted(required_cols - set(obs_df.columns))
        if missing_cols:
            raise ValueError(f"observations missing required columns: {missing_cols}")

        if contrast_id is not None:
            obs_df = obs_df[obs_df["contrast_id"] == contrast_id].copy()

        if not obs_df.empty:
            dup_mask = obs_df.duplicated(subset=["contrast_id", "model_id", "feature_id"], keep=False)
            if dup_mask.any():
                sample = obs_df.loc[dup_mask, ["contrast_id", "model_id", "feature_id"]].iloc[0]
                raise ValueError(
                    f"Duplicate observation rows for (contrast_id={sample['contrast_id']!r}, "
                    f"model_id={sample['model_id']!r}, feature_id={sample['feature_id']!r})"
                )

        # Resolve distinct feature_ids against canonical human set members first so non-member rows never
        # inflate set-level author_summary or normalization_uncertain counts.
        feature_map: dict[str, list[tuple[str, str, dict[str, Any] | None]]] = {}
        ref_taxon = reg_inst.reference_taxon()
        for fid in sorted(set(obs_df["feature_id"].astype(str))):
            if fid in canonical:
                feature_map[fid] = [(fid, "same_gene", None)]
                continue
            fterm = reg_inst.get(fid)
            if fterm is None or fterm.get("type") != "gene" or fterm.get("taxon") == ref_taxon:
                continue
            by_hgid: dict[str, tuple[str, str, dict[str, Any] | None]] = {}
            for ort in reg_inst.orthologs_of(fid):
                if ort.get("predicate") == "ortholog_of" and ort["target"] in canonical:
                    hgid = ort["target"]
                    prev = by_hgid.get(hgid)
                    if prev is None or (
                        prev[2] is not None
                        and prev[2].get("relation_type") is None
                        and ort.get("relation_type") is not None
                    ):
                        by_hgid[hgid] = (hgid, "ortholog", ort)
            if by_hgid:
                feature_map[fid] = [by_hgid[k] for k in sorted(by_hgid)]

        obs_df = obs_df[obs_df["feature_id"].astype(str).isin(feature_map)].copy()

        is_author = obs_df["model_id"] == "author_reported_summary"
        if "observation_kind" in obs_df.columns:
            is_author = is_author | (obs_df["observation_kind"] == "author_summary")
        if "source_tier" in obs_df.columns:
            is_author = is_author | (obs_df["source_tier"] == "author_summary")
        n_author_excluded = int(is_author.sum())
        obs_df = obs_df[~is_author]

        obs_df = obs_df[obs_df["model_id"] == model_id]
        if "measured" in obs_df.columns:
            obs_df = obs_df[obs_df["measured"].fillna(False).astype(bool)]

        is_uncertain = pd.Series(False, index=obs_df.index)
        if "model_status" in obs_df.columns:
            is_uncertain = is_uncertain | (obs_df["model_status"] == LARGE_SHIFT_STATUS)
        if "normalization_flag" in obs_df.columns:
            is_uncertain = is_uncertain | obs_df["normalization_flag"].isin(UNCERTAIN_NORM_FLAGS)
        n_uncertain_withheld = int(is_uncertain.sum())
        obs_df = obs_df[~is_uncertain]

        for cid, grp in obs_df.groupby("contrast_id", sort=True):
            measured_rows: list[dict[str, Any]] = []
            non_estimable_rows: list[dict[str, Any]] = []
            measured_human_ids: set[str] = set()
            for _, r in grp.iterrows():
                fid = str(r["feature_id"])
                if fid not in feature_map:
                    continue
                eff = float(r["effect"])
                pval = float(r["p_value"])
                fterm = reg_inst.get(fid)
                fsym = fterm["name"] if fterm else fid
                ftax = fterm.get("taxon") if fterm else None
                if not (np.isfinite(eff) and np.isfinite(pval)):
                    n_nonfinite_dropped += 1
                    for hgid, match_kind, _ort in feature_map[fid]:
                        non_estimable_rows.append(
                            {
                                "human_gene_id": hgid,
                                "human_symbol": canonical[hgid]["human_symbol"],
                                "feature_id": fid,
                                "feature_symbol": fsym,
                                "gene_match": match_kind,
                                "reason": "non_finite_effect_or_p_value",
                            }
                        )
                    continue
                se = float(r["std_error"]) if "std_error" in r and pd.notna(r["std_error"]) else float("nan")
                qval = float(r["q_value"]) if "q_value" in r and pd.notna(r["q_value"]) else float("nan")
                for hgid, match_kind, ort in feature_map[fid]:
                    cm = canonical[hgid]
                    measured_human_ids.add(hgid)
                    direction = "up" if eff > 0 else ("down" if eff < 0 else "zero")
                    sig = bool(np.isfinite(qval) and qval < 0.05)
                    measured_rows.append(
                        {
                            "human_gene_id": hgid,
                            "human_symbol": cm["human_symbol"],
                            "member_role": cm["member_role"],
                            "stoichiometry": cm["stoichiometry"],
                            "feature_id": fid,
                            "feature_symbol": fsym,
                            "feature_taxon": ftax,
                            "gene_match": match_kind,
                            "ortholog_relation_type": ort.get("relation_type") if ort else None,
                            "is_high_confidence_ortholog": ort.get("is_high_confidence") if ort else None,
                            "effect": eff,
                            "effect_metric": str(r.get("effect_metric", "")),
                            "std_error": se,
                            "p_value": pval,
                            "q_value": qval,
                            "n_units_case": int(r.get("n_units_case", 0)),
                            "n_units_ref": int(r.get("n_units_ref", 0)),
                            "direction": direction,
                            "significant_q05": sig,
                        }
                    )
            if not measured_rows and contrast_id is None:
                continue
            measured_rows.sort(key=lambda x: (x["human_symbol"], x["feature_id"]))
            non_estimable_rows.sort(key=lambda x: (x["human_symbol"], x["feature_id"]))
            n_meas = len(measured_human_ids)
            n_meas_features = len({m["feature_id"] for m in measured_rows})
            n_unmeas = n_total - n_meas
            completeness = "complete" if n_meas == n_total else ("partial" if n_meas > 0 else "none")
            unmeasured = [canonical[hgid] for hgid in sorted(canonical, key=lambda g: canonical[g]["human_symbol"])
                          if hgid not in measured_human_ids]

            rows_by_hgid: dict[str, list[dict[str, Any]]] = {}
            for m in measured_rows:
                rows_by_hgid.setdefault(m["human_gene_id"], []).append(m)

            member_medians: list[float] = []
            n_sig = 0
            n_up = 0
            n_down = 0
            n_discordant = 0
            for hgid in sorted(rows_by_hgid):
                mrows = rows_by_hgid[hgid]
                member_medians.append(float(np.median([m["effect"] for m in mrows])))
                sig_rows = [m for m in mrows if m["significant_q05"]]
                if sig_rows:
                    n_sig += 1
                    has_up = any(m["effect"] > 0 for m in sig_rows)
                    has_down = any(m["effect"] < 0 for m in sig_rows)
                    if has_up and has_down:
                        n_discordant += 1
                    elif has_up:
                        n_up += 1
                    elif has_down:
                        n_down += 1

            by_contrast.append(
                {
                    "contrast_id": str(cid),
                    "model_id": model_id,
                    "n_total_members": n_total,
                    "n_measured_members": n_meas,
                    "n_measured_features": n_meas_features,
                    "n_unmeasured_members": n_unmeas,
                    "n_non_estimable_rows": len(non_estimable_rows),
                    "coverage_fraction": n_meas / n_total,
                    "completeness": completeness,
                    "n_significant_q05": n_sig,
                    "n_up_q05": n_up,
                    "n_down_q05": n_down,
                    "n_discordant_q05": n_discordant,
                    "median_effect_measured": float(np.median(member_medians)) if member_medians else None,
                    "measured_members": measured_rows,
                    "non_estimable_members": non_estimable_rows,
                    "unmeasured_members": unmeasured,
                }
            )

    equiv_ids = [e["id"] for e in reg_inst.equivalents_of(set_id, allowed_layers=layers)]
    return {
        "set_id": set_id,
        "set_name": term["name"],
        "set_type": term["type"],
        "set_source": term.get("source"),
        "equivalent_set_ids": equiv_ids,
        "licence_layer": set_layer,
        "allowed_layers": list(layers),
        "model_id": model_id,
        "member_sources": sorted(member_sources),
        "n_total_members": n_total,
        "n_author_summary_rows_excluded": n_author_excluded,
        "n_normalization_uncertain_rows_withheld": n_uncertain_withheld,
        "n_nonfinite_member_rows_dropped": n_nonfinite_dropped,
        "by_contrast": by_contrast,
    }


def render_set_evidence_view(rollup: dict[str, Any], max_unmeasured_listed: int = 25) -> str:
    """Format a `compile_set_evidence` dictionary into a transparent member-level summary."""
    lines = [
        f"Set: {rollup['set_id']} ({rollup['set_name']}) | type={rollup['set_type']} | "
        f"canonical_members={rollup['n_total_members']} | model={rollup['model_id']} | "
        f"layers={','.join(rollup['allowed_layers'])}"
    ]
    if rollup.get("equivalent_set_ids"):
        lines.append(f"  Linked set IDs: {', '.join(rollup['equivalent_set_ids'])}")
    if rollup["n_author_summary_rows_excluded"]:
        lines.append(
            f"  Note: {rollup['n_author_summary_rows_excluded']} author_reported_summary rows excluded "
            "(roll-ups use recomputed replicate-level observations only)."
        )
    if rollup["n_normalization_uncertain_rows_withheld"]:
        lines.append(
            f"  Note: {rollup['n_normalization_uncertain_rows_withheld']} {LARGE_SHIFT_STATUS} rows withheld."
        )
    if rollup.get("n_nonfinite_member_rows_dropped"):
        lines.append(
            f"  Note: {rollup['n_nonfinite_member_rows_dropped']} non-finite member rows excluded (not estimable)."
        )
    if not rollup["by_contrast"]:
        lines.append("  No recomputed member observations in the supplied contrasts.")
        return "\n".join(lines)

    for c in rollup["by_contrast"]:
        feat_note = (
            f" across {c['n_measured_features']} ortholog features"
            if c.get("n_measured_features", c["n_measured_members"]) != c["n_measured_members"]
            else ""
        )
        disc_note = f", {c['n_discordant_q05']} discordant" if c.get("n_discordant_q05", 0) else ""
        lines.append(
            f"  Contrast {c['contrast_id']} [{c['completeness'].upper()}]: "
            f"{c['n_measured_members']}/{c['n_total_members']} canonical members measured{feat_note} "
            f"({c['n_unmeasured_members']} unmeasured; coverage={c['coverage_fraction']:.1%}; "
            f"q<0.05: {c['n_significant_q05']} [{c['n_up_q05']} up, {c['n_down_q05']} down{disc_note}])"
        )
        for m in c["measured_members"]:
            via = (
                f" -> {m['human_symbol']} ({m['human_gene_id']}, {m['ortholog_relation_type']})"
                if m["gene_match"] == "ortholog"
                else ""
            )
            stoich = f", stoich={m['stoichiometry']}" if m["stoichiometry"] else ""
            se_txt = f"±{m['std_error']:.2f}" if np.isfinite(m["std_error"]) else ""
            lines.append(
                f"    - {m['feature_symbol']} ({m['feature_id']}){via} [{m['member_role']}{stoich}]: "
                f"effect={m['effect']:.2f}{se_txt} {m['effect_metric']}, p={m['p_value']:.3g}, "
                f"q={m['q_value']:.3g}, N={m['n_units_case']}v{m['n_units_ref']}"
            )
        if c.get("non_estimable_members"):
            ne_shown = [f"{u['feature_symbol']} ({u['feature_id']})" for u in c["non_estimable_members"][:max_unmeasured_listed]]
            lines.append(f"    Non-estimable ({len(c['non_estimable_members'])}): {', '.join(ne_shown)}")
        if c["unmeasured_members"]:
            shown = [f"{u['human_symbol']} ({u['human_gene_id']})" for u in c["unmeasured_members"][:max_unmeasured_listed]]
            extra = len(c["unmeasured_members"]) - len(shown)
            tail = f", ... (+{extra} more)" if extra > 0 else ""
            lines.append(f"    Unmeasured ({c['n_unmeasured_members']}): {', '.join(shown)}{tail}")
    return "\n".join(lines)
