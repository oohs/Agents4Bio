"""Extended contrast statistical models and validation for continuous, dose_response, time_course, and multi_level."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import linalg, stats
import statsmodels.api as sm
from statsmodels.stats.multitest import multipletests
import yaml

EXTENDED_VARIABLE_TYPES = frozenset({"continuous", "dose_response", "time_course", "multi_level"})
DOSE_TRANSFORMS = frozenset({"linear", "log1p"})
_LINEAR_COUNT_SCALES = frozenset({"raw_counts", "normalized_counts", "tpm", "cpm"})
MIN_TOTAL_CONTINUOUS_UNITS = 6
MIN_RESIDUAL_DF = 3
MIN_REPLICATES_PER_LEVEL = 3


def parse_strict_numeric(
    series: pd.Series,
    col_name: str,
    sample_ids: pd.Series | None = None,
    *,
    non_negative: bool = False,
) -> pd.Series:
    """Parse numeric predictor/dose/time values into float64, keeping empty/NA as NaN and failing on text, bool, or inf."""
    out = np.full(len(series), np.nan, dtype=float)
    for pos, val in enumerate(series.tolist()):
        sid = f" for sample '{sample_ids.iloc[pos]}'" if sample_ids is not None else ""
        if isinstance(val, (bool, np.bool_)):
            raise ValueError(f"samples_df column '{col_name}' must be numeric, got boolean {val!r}{sid}")
        if val is None or val is pd.NA or val is pd.NaT:
            continue
        if isinstance(val, (float, np.floating)) and np.isnan(val):
            continue
        if isinstance(val, str):
            stripped = val.strip()
            if stripped == "":
                continue
            try:
                num = float(stripped)
            except ValueError as exc:
                raise ValueError(f"samples_df column '{col_name}' has non-numeric value {val!r}{sid}") from exc
        else:
            try:
                num = float(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"samples_df column '{col_name}' has non-numeric value {val!r}{sid}") from exc
        if not np.isfinite(num):
            raise ValueError(f"samples_df column '{col_name}' has non-finite value {val!r}{sid}")
        if non_negative and num < 0.0:
            raise ValueError(f"samples_df column '{col_name}' must be non-negative, got {val!r}{sid}")
        out[pos] = num
    return pd.Series(out, index=series.index, dtype=float)


def resolve_predictor_column(cdoc: dict[str, Any]) -> str:
    """Resolve the active predictor/dose/time column for an extended contrast."""
    vtype = cdoc.get("variable_type")
    if vtype == "time_course":
        return str(cdoc.get("time_column") or cdoc.get("predictor_column") or cdoc["group_column"])
    if vtype in {"continuous", "dose_response"}:
        return str(cdoc.get("predictor_column") or cdoc["group_column"])
    return str(cdoc["group_column"])


def is_two_arm_time_course(cdoc: dict[str, Any]) -> bool:
    """True when a time_course contrast compares two treatment arms over time."""
    if cdoc.get("variable_type") != "time_course":
        return False
    cval = cdoc.get("case_value")
    rval = cdoc.get("reference_value")
    if cval is None or rval is None:
        return False
    return str(cdoc["group_column"]) != resolve_predictor_column(cdoc)


def resolve_multi_level_spec(meta: pd.DataFrame, cdoc: dict[str, Any]) -> tuple[list[str], str, str]:
    """Return (ordered_levels, case_value, reference_value) for a multi_level contrast."""
    gcol = cdoc["group_column"]
    raw_levels = cdoc.get("levels")
    if raw_levels:
        levels = [str(x) for x in raw_levels]
    elif gcol in meta.columns:
        ser = meta[gcol]
        valid = ser.notna() & (ser.astype(str).str.strip() != "")
        levels = sorted(ser.loc[valid].astype(str).unique())
    else:
        levels = []
    has_case = cdoc.get("case_value") is not None
    has_ref = cdoc.get("reference_value") is not None
    if has_case and has_ref:
        return levels, str(cdoc["case_value"]), str(cdoc["reference_value"])
    ref_val = str(cdoc["reference_value"]) if has_ref else ""
    case_val = str(cdoc["case_value"]) if has_case else ""
    return levels, case_val, ref_val


def _is_constant_array(arr: np.ndarray, *, rtol: float = 1e-12) -> bool:
    """True when finite entries of `arr` have zero or floating-point-noise spread relative to scale."""
    vals = np.asarray(arr, dtype=float)
    vals = vals[np.isfinite(vals)]
    if vals.size < 2:
        return True
    ptp = float(np.ptp(vals))
    if ptp <= 0.0:
        return True
    scale = float(np.max(np.abs(vals)))
    return ptp <= rtol * scale


def _doses_match(a: float, b: float, *, rtol: float = 1e-9) -> bool:
    return bool(np.isfinite(a) and np.isfinite(b) and np.isclose(a, b, rtol=rtol, atol=0.0))


def _unique_dose_levels(d_vals: np.ndarray, *, rtol: float = 1e-9) -> tuple[np.ndarray, np.ndarray]:
    """Return sorted unique dose levels and counts using relative tolerance so pM/fM doses stay distinct."""
    vals = np.asarray(d_vals, dtype=float)
    vals = np.sort(vals[np.isfinite(vals)])
    if vals.size == 0:
        return np.empty(0, dtype=float), np.empty(0, dtype=int)
    levels: list[float] = [float(vals[0])]
    counts: list[int] = [1]
    for val in vals[1:]:
        v = float(val)
        if _doses_match(v, levels[-1], rtol=rtol):
            counts[-1] += 1
        else:
            levels.append(v)
            counts.append(1)
    return np.asarray(levels, dtype=float), np.asarray(counts, dtype=int)


def _filter_numeric_levels_mask(raw_series: pd.Series, raw_levels: list[Any], *, rtol: float = 1e-9) -> pd.Series:
    """Boolean mask selecting rows matching `raw_levels` by string or relative float equality without failing on out-of-contrast text."""
    level_strs = {str(lvl).strip() for lvl in raw_levels}
    level_nums: list[float] = []
    for lvl in raw_levels:
        try:
            num = float(lvl)
        except (TypeError, ValueError):
            continue
        if np.isfinite(num):
            level_nums.append(num)
    mask = np.zeros(len(raw_series), dtype=bool)
    for pos, val in enumerate(raw_series.tolist()):
        if isinstance(val, (bool, np.bool_)) or val is None or val is pd.NA or val is pd.NaT:
            continue
        if isinstance(val, (float, np.floating)) and np.isnan(val):
            continue
        s_val = str(val).strip()
        if s_val == "":
            continue
        if s_val in level_strs:
            mask[pos] = True
            continue
        try:
            num = float(s_val) if isinstance(val, str) else float(val)
        except (TypeError, ValueError):
            continue
        if np.isfinite(num) and any(_doses_match(num, ln, rtol=rtol) for ln in level_nums):
            mask[pos] = True
    return pd.Series(mask, index=raw_series.index, dtype=bool)


def _match_dose_level_mask(dose_series: pd.Series, raw_series: pd.Series, level: str) -> pd.Series:
    str_mask = raw_series.astype(str).str.strip() == str(level).strip()
    try:
        target = float(level)
    except (TypeError, ValueError):
        return str_mask
    if not np.isfinite(target):
        return str_mask
    d_arr = dose_series.to_numpy(dtype=float)
    num_mask = np.isfinite(d_arr) & np.isclose(d_arr, target, rtol=1e-9, atol=0.0)
    return pd.Series(num_mask, index=dose_series.index, dtype=bool) | str_mask


def resolve_dose_transform(cdoc: dict[str, Any]) -> str:
    transform = cdoc.get("dose_transform") or "log1p"
    if transform not in DOSE_TRANSFORMS:
        raise ValueError(f"Contrast '{cdoc.get('contrast_id', '?')}': invalid dose_transform {transform!r}")
    return str(transform)


_MISSING_CLUSTER_TOKENS = frozenset({"", "nan", "na", "n/a", "none", "null"})


def detect_time_course_cluster_col(sub: pd.DataFrame, cdoc: dict[str, Any], tcol: str) -> tuple[str | None, bool]:
    """Identify repeated subject/donor column spanning multiple timepoints, and whether replicate_unit_id repeats."""
    if sub.empty or tcol not in sub.columns:
        return None, False
    t_vals = parse_strict_numeric(sub[tcol], tcol, sub["sample_id"] if "sample_id" in sub.columns else None)
    finite = np.isfinite(t_vals)
    if not finite.any():
        return None, False

    if "replicate_unit_id" in sub.columns:
        t_per_rep = t_vals[finite].groupby(sub.loc[finite, "replicate_unit_id"], sort=False).nunique()
        if (t_per_rep > 1).any():
            return "replicate_unit_id", True

    candidate_cols = [col for col in ("donor_pool_id",) if col in sub.columns]

    for col in candidate_cols:
        ser = sub.loc[finite, col]
        stripped = ser.astype(str).str.strip()
        valid = ser.notna() & (~stripped.str.lower().isin(_MISSING_CLUSTER_TOKENS))
        if valid.any():
            if not valid.all():
                n_missing = int((~valid).sum())
                raise ValueError(
                    f"Contrast '{cdoc.get('contrast_id', '?')}': longitudinal subject column '{col}' "
                    f"has missing or blank values on {n_missing} of {len(ser)} contrast samples"
                )
            t_per_donor = t_vals[finite].groupby(stripped, sort=False).nunique()
            if (t_per_donor > 1).any():
                return col, False
    return None, False


def select_contrast_subset(meta: pd.DataFrame, cdoc: dict[str, Any]) -> tuple[pd.DataFrame, pd.Series, str]:
    """Select the subset of rows in `meta` belonging to `cdoc`, returning (sub_df, sub_group_series, case_str)."""
    vtype = cdoc.get("variable_type", "two_group")
    gcol = cdoc["group_column"]
    if vtype in {"two_group", "survival"}:
        case_str, ref_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
        sub = meta[meta[gcol].astype(str).isin([case_str, ref_str])].copy()
        return sub, sub[gcol].astype(str), case_str

    if vtype == "multi_level":
        levels, case_val, _ = resolve_multi_level_spec(meta, cdoc)
        sub = meta[meta[gcol].astype(str).isin(levels)].copy() if gcol in meta.columns else meta.iloc[0:0].copy()
        return sub, sub[gcol].astype(str) if gcol in sub.columns else pd.Series(dtype=str), case_val

    if vtype == "continuous":
        pcol = resolve_predictor_column(cdoc)
        if pcol not in meta.columns:
            return meta.iloc[0:0].copy(), pd.Series(dtype=str), ""
        scope = meta
        raw_levels = cdoc.get("levels")
        if raw_levels and gcol in meta.columns and gcol != pcol:
            scope = meta[meta[gcol].astype(str).isin([str(x) for x in raw_levels])]
        sids = scope["sample_id"] if "sample_id" in scope.columns else None
        vals = parse_strict_numeric(scope[pcol], pcol, sids)
        sub = scope[np.isfinite(vals)].copy()
        return sub, sub[pcol].astype(str), ""

    if vtype == "dose_response":
        dcol = resolve_predictor_column(cdoc)
        if dcol not in meta.columns:
            return meta.iloc[0:0].copy(), pd.Series(dtype=str), ""
        scope = meta
        raw_levels = cdoc.get("levels")
        if raw_levels:
            scope = meta[_filter_numeric_levels_mask(meta[dcol], raw_levels)]
        if scope.empty:
            return scope.copy(), pd.Series(dtype=str), ""
        sids = scope["sample_id"] if "sample_id" in scope.columns else None
        vals = parse_strict_numeric(scope[dcol], dcol, sids, non_negative=True)
        sub = scope[np.isfinite(vals)].copy()
        ref_str = str(cdoc["reference_value"]) if cdoc.get("reference_value") is not None else ""
        case_str = str(cdoc["case_value"]) if cdoc.get("case_value") is not None else ref_str
        return sub, sub[dcol].astype(str), case_str

    if vtype == "time_course":
        tcol = resolve_predictor_column(cdoc)
        if tcol not in meta.columns:
            return meta.iloc[0:0].copy(), pd.Series(dtype=str), ""
        if is_two_arm_time_course(cdoc):
            case_str, ref_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
            scope = meta[meta[gcol].astype(str).isin([case_str, ref_str])]
        else:
            case_str = ""
            raw_levels = cdoc.get("levels")
            if raw_levels:
                if gcol != tcol and gcol in meta.columns:
                    scope = meta[meta[gcol].astype(str).isin([str(x) for x in raw_levels])]
                else:
                    scope = meta[_filter_numeric_levels_mask(meta[tcol], raw_levels)]
            else:
                scope = meta
        if scope.empty:
            return scope.copy(), pd.Series(dtype=str), case_str
        sids = scope["sample_id"] if "sample_id" in scope.columns else None
        t_vals = parse_strict_numeric(scope[tcol], tcol, sids)
        sub = scope[np.isfinite(t_vals)].copy()
        sub_g = sub[gcol].astype(str) if is_two_arm_time_course(cdoc) else sub[tcol].astype(str)
        return sub, sub_g, case_str

    raise ValueError(f"Unsupported variable_type {vtype!r}")


def primary_design_columns(
    sub: pd.DataFrame,
    cdoc: dict[str, Any],
    *,
    scale_for_rank: bool = False,
) -> tuple[list[np.ndarray], list[str]]:
    """Build primary unadjusted design matrix columns and names for `cdoc` on `sub`."""
    n = len(sub)
    ones = np.ones(n, dtype=float)
    vtype = cdoc["variable_type"]
    gcol = cdoc["group_column"]

    def _maybe_scale(arr: np.ndarray) -> np.ndarray:
        if not scale_for_rank or arr.size == 0:
            return arr
        std = float(np.std(arr))
        return (arr - float(np.mean(arr))) / std if std > 0.0 else arr

    if vtype == "continuous":
        pcol = resolve_predictor_column(cdoc)
        x = parse_strict_numeric(sub[pcol], pcol).to_numpy(dtype=float)
        return [ones, _maybe_scale(x)], ["intercept", pcol]

    if vtype == "dose_response":
        dcol = resolve_predictor_column(cdoc)
        dose = parse_strict_numeric(sub[dcol], dcol, non_negative=True).to_numpy(dtype=float)
        transform = resolve_dose_transform(cdoc)
        x = np.log1p(dose) if transform == "log1p" else dose
        return [ones, _maybe_scale(x)], ["intercept", f"{dcol}_{transform}"]

    if vtype == "time_course":
        tcol = resolve_predictor_column(cdoc)
        t_val = parse_strict_numeric(sub[tcol], tcol).to_numpy(dtype=float)
        if is_two_arm_time_course(cdoc):
            case_str = str(cdoc["case_value"])
            is_case = (sub[gcol].astype(str) == case_str).to_numpy(dtype=float)
            inter = is_case * t_val
            return (
                [ones, _maybe_scale(inter), _maybe_scale(is_case), _maybe_scale(t_val)],
                ["intercept", "is_case:time", "is_case", tcol],
            )
        return [ones, _maybe_scale(t_val)], ["intercept", tcol]

    if vtype == "multi_level":
        levels, case_val, ref_val = resolve_multi_level_spec(sub, cdoc)
        sg = sub[gcol].astype(str)
        if not levels:
            return [ones], ["intercept"]
        anchor_ref = ref_val or levels[0]
        first_lvl = case_val or next((lvl for lvl in levels if lvl != anchor_ref), levels[0])
        cols = [ones, (sg == first_lvl).to_numpy(dtype=float)]
        names = ["intercept", f"level_{first_lvl}"]
        for lvl in levels:
            if lvl not in (anchor_ref, first_lvl):
                cols.append((sg == lvl).to_numpy(dtype=float))
                names.append(f"level_{lvl}")
        return cols, names

    raise ValueError(f"primary_design_columns does not handle variable_type {vtype!r}")


def _is_full_rank(X: np.ndarray) -> bool:
    finite_rows = np.all(np.isfinite(X), axis=1)
    if finite_rows.sum() <= X.shape[1]:
        return False
    X_check = X[finite_rows].copy()
    for j in range(1, X_check.shape[1]):
        col = X_check[:, j]
        if _is_constant_array(col):
            return False
        col_std = float(np.std(col))
        if not np.isfinite(col_std) or col_std <= 0.0:
            return False
        X_check[:, j] = (col - float(np.mean(col))) / col_std
    return bool(np.linalg.matrix_rank(X_check) == X_check.shape[1])


def _aggregate_time_course_units(
    raw_df: pd.DataFrame,
    samples_df: pd.DataFrame,
    tcol: str,
    agg: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Aggregate samples by (replicate_unit_id, timepoint) when longitudinal subjects reuse replicate_unit_id."""
    s_df = samples_df.copy().reset_index(drop=True)
    t_vals = parse_strict_numeric(s_df[tcol], tcol, s_df["sample_id"])
    t_keys = [f"{v:.12g}" if np.isfinite(v) else "__NA__" for v in t_vals]
    obs_ids = [f"{uid}__t_{tk}" for uid, tk in zip(s_df["replicate_unit_id"].astype(str), t_keys)]
    s_df["_obs_unit_id"] = obs_ids

    ordered = list(s_df["sample_id"])
    mat = raw_df[ordered]
    groups = s_df.set_index("sample_id")["_obs_unit_id"]
    if agg == "sum":
        pb_mat = mat.T.groupby(groups, sort=False).sum().T
    else:
        pb_mat = mat.T.groupby(groups, sort=False).mean().T

    meta_cols = [c for c in s_df.columns if c not in {"sample_id", "_obs_unit_id"}]
    pb_meta = s_df.groupby("_obs_unit_id", sort=False)[meta_cols].first().reset_index()
    if "depth" in meta_cols:
        depth_num = pd.to_numeric(s_df["depth"], errors="raise")
        has_na = depth_num.isna().groupby(s_df["_obs_unit_id"], sort=False).any()
        pb_d = (
            depth_num.groupby(s_df["_obs_unit_id"], sort=False).sum(min_count=1)
            if agg == "sum"
            else depth_num.groupby(s_df["_obs_unit_id"], sort=False).mean()
        )
        pb_d[has_na] = float("nan")
        pb_meta["depth"] = pb_meta["_obs_unit_id"].map(pb_d).to_numpy(dtype=float)
    pb_meta["sample_id"] = pb_meta["_obs_unit_id"]
    pb_meta = pb_meta.drop(columns=["_obs_unit_id"])
    return pb_mat, pb_meta


def collect_extended_missing_samples(cdoc: dict[str, Any], samples_df: pd.DataFrame) -> dict[str, Any] | None:
    """Count and name in-scope rows dropped for missing predictor, dose, time, or un-declared multi_level group."""
    vtype = cdoc.get("variable_type")
    gcol = cdoc["group_column"]
    pcol = resolve_predictor_column(cdoc)
    if vtype == "multi_level":
        if cdoc.get("levels") is None and gcol in samples_df.columns:
            ser = samples_df[gcol]
            is_valid = ser.notna() & (ser.astype(str).str.strip() != "")
            if (~is_valid).any():
                id_col = samples_df["sample_id"] if "sample_id" in samples_df.columns else samples_df.index.to_series()
                missing_ids = [str(x) for x in id_col.loc[~is_valid].tolist()]
                return {
                    "kind": "samples_missing_group",
                    "column": gcol,
                    "n_missing": len(missing_ids),
                    "n_in_scope": len(samples_df),
                    "sample_ids": missing_ids,
                }
        return None

    if pcol not in samples_df.columns:
        return None
    if vtype == "continuous":
        scope = samples_df
        raw_levels = cdoc.get("levels")
        if raw_levels and gcol in samples_df.columns and gcol != pcol:
            scope = samples_df[samples_df[gcol].astype(str).isin([str(x) for x in raw_levels])]
        if scope.empty:
            return None
        sids = scope["sample_id"] if "sample_id" in scope.columns else None
        vals = parse_strict_numeric(scope[pcol], pcol, sids)
    elif vtype == "dose_response":
        raw_levels = cdoc.get("levels")
        scope = samples_df[_filter_numeric_levels_mask(samples_df[pcol], raw_levels)] if raw_levels is not None else samples_df
        if scope.empty:
            return None
        sids = scope["sample_id"] if "sample_id" in scope.columns else None
        vals = parse_strict_numeric(scope[pcol], pcol, sids, non_negative=True)
    elif vtype == "time_course":
        if is_two_arm_time_course(cdoc):
            c_str, r_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
            scope = samples_df[samples_df[gcol].astype(str).isin([c_str, r_str])]
        elif cdoc.get("levels") is not None:
            raw_levels = cdoc["levels"]
            if gcol != pcol and gcol in samples_df.columns:
                scope = samples_df[samples_df[gcol].astype(str).isin([str(x) for x in raw_levels])]
            else:
                scope = samples_df[_filter_numeric_levels_mask(samples_df[pcol], raw_levels)]
        else:
            scope = samples_df
        if scope.empty:
            return None
        sids = scope["sample_id"] if "sample_id" in scope.columns else None
        vals = parse_strict_numeric(scope[pcol], pcol, sids)
    else:
        return None

    missing_mask = ~np.isfinite(vals)
    if not missing_mask.any():
        return None
    id_col = scope["sample_id"] if "sample_id" in scope.columns else scope.index.to_series()
    missing_ids = [str(x) for x in id_col.loc[missing_mask].tolist()]
    return {
        "kind": "samples_missing_predictor",
        "column": pcol,
        "n_missing": len(missing_ids),
        "n_in_scope": len(scope),
        "sample_ids": missing_ids,
    }


def validate_extended_contrast(
    cid: str,
    cdoc: dict[str, Any],
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    scale: str,
    errors: list[str],
    flags: list[str],
    not_run: list[str],
    contrast_covariates: dict[str, dict[str, Any]],
) -> None:
    """Validate Layer-6 design, numeric columns, levels, replicates, and covariates for extended contrast types."""
    from a4b.checker import (
        SEX_KNOWN,
        _check_covariate_collinearity,
        _detect_undeclared_technical_replicates,
        _not_run,
        resolve_contrast_covariates,
    )

    vtype = cdoc["variable_type"]
    gcol = cdoc["group_column"]
    if gcol not in samples_df.columns:
        errors.append(f"Contrast '{cid}' references missing group_column '{gcol}'")
        return

    pcol = resolve_predictor_column(cdoc)
    if pcol not in samples_df.columns:
        errors.append(f"Contrast '{cid}' references missing predictor/time column '{pcol}'")
        return

    marker = cdoc.get("composition_marker_column")
    if marker is not None and marker not in samples_df.columns and marker not in matrix_df.index:
        errors.append(f"Contrast '{cid}': composition_marker_column '{marker}' is neither a samples_df column nor a matrix_df feature")

    # Validate contrast-type specific column & arm definitions before subsetting.
    if vtype == "multi_level":
        raw_levels = cdoc.get("levels")
        if raw_levels is not None:
            if len(raw_levels) < 2 or len(set(map(str, raw_levels))) != len(raw_levels):
                errors.append(f"Contrast '{cid}': multi_level 'levels' must contain at least 2 distinct level names")
                return
            for lvl in raw_levels:
                if not (samples_df[gcol].astype(str) == str(lvl)).any():
                    errors.append(f"Contrast '{cid}': declared level '{lvl}' matches no sample in column '{gcol}'")
                    return
        levels, case_val, ref_val = resolve_multi_level_spec(samples_df, cdoc)
        if len(levels) < 2:
            errors.append(f"Contrast '{cid}': multi_level requires at least 2 non-empty levels in '{gcol}' (got {levels})")
            return
        if (cdoc.get("case_value") is None) != (cdoc.get("reference_value") is None):
            errors.append(f"Contrast '{cid}': multi_level must provide both case_value and reference_value or omit both")
            return
        if cdoc.get("case_value") is not None:
            if case_val == ref_val:
                errors.append(f"Contrast '{cid}': case_value and reference_value must differ (got {case_val!r})")
                return
            for arm_name, arm_val in (("case_value", case_val), ("reference_value", ref_val)):
                if arm_val not in levels:
                    errors.append(f"Contrast '{cid}': {arm_name} '{arm_val}' is not in multi_level levels {levels}")
                    return
                if not (samples_df[gcol].astype(str) == arm_val).any():
                    errors.append(f"Contrast '{cid}': {arm_name} '{arm_val}' matches no sample in column '{gcol}'")
                    return
        else:
            flags.append(
                f"design_note[{cid}]: multi_level_omnibus_only (no case_value/reference_value arms declared; reporting omnibus F only)"
            )
    elif vtype == "continuous":
        scope = samples_df
        raw_levels = cdoc.get("levels")
        if raw_levels and gcol != pcol:
            scope = samples_df[samples_df[gcol].astype(str).isin([str(x) for x in raw_levels])]
        if scope.empty:
            errors.append(f"Contrast '{cid}': no samples match declared levels {raw_levels} in '{gcol}'")
            return
        try:
            vals = parse_strict_numeric(scope[pcol], pcol, scope["sample_id"])
        except ValueError as exc:
            errors.append(f"Contrast '{cid}': {exc}")
            return
        if not np.isfinite(vals).any():
            errors.append(f"Contrast '{cid}': continuous predictor '{pcol}' has no finite numeric values")
            return
    elif vtype == "dose_response":
        if cdoc.get("dose_transform") is not None and cdoc["dose_transform"] not in DOSE_TRANSFORMS:
            errors.append(f"Contrast '{cid}': invalid dose_transform {cdoc['dose_transform']!r}")
            return
        raw_levels = cdoc.get("levels")
        lvl_nums: list[float] = []
        if raw_levels is not None:
            for lvl in raw_levels:
                try:
                    lvl_num = float(lvl)
                except (TypeError, ValueError):
                    errors.append(f"Contrast '{cid}': declared dose level {lvl!r} must be a numeric dose level")
                    return
                if not np.isfinite(lvl_num) or lvl_num < 0.0:
                    errors.append(f"Contrast '{cid}': declared dose level {lvl!r} must be finite and >= 0")
                    return
                lvl_nums.append(lvl_num)
            if len(_unique_dose_levels(np.asarray(lvl_nums, dtype=float))[0]) < 2:
                errors.append(f"Contrast '{cid}': dose_response 'levels' must contain at least 2 distinct dose levels")
                return
            scope = samples_df[_filter_numeric_levels_mask(samples_df[pcol], raw_levels)]
            if scope.empty:
                errors.append(f"Contrast '{cid}': declared dose levels {raw_levels} match no sample in '{pcol}'")
                return
        else:
            scope = samples_df
        try:
            vals = parse_strict_numeric(scope[pcol], pcol, scope["sample_id"], non_negative=True)
        except ValueError as exc:
            errors.append(f"Contrast '{cid}': {exc}")
            return
        if not np.isfinite(vals).any():
            errors.append(f"Contrast '{cid}': dose_response column '{pcol}' has no finite non-negative values")
            return
        if raw_levels is not None:
            for lvl in raw_levels:
                if not _match_dose_level_mask(vals, scope[pcol], str(lvl)).any():
                    errors.append(f"Contrast '{cid}': declared dose level '{lvl}' matches no sample in '{pcol}'")
                    return
        parsed_arms: dict[str, float] = {}
        for arm_name in ("reference_value", "case_value"):
            if cdoc.get(arm_name) is not None:
                try:
                    arm_num = float(cdoc[arm_name])
                except (TypeError, ValueError):
                    errors.append(f"Contrast '{cid}': {arm_name} {cdoc[arm_name]!r} must be a numeric dose level")
                    return
                if not np.isfinite(arm_num) or arm_num < 0.0:
                    errors.append(f"Contrast '{cid}': {arm_name} must be finite and >= 0, got {cdoc[arm_name]!r}")
                    return
                if raw_levels is not None and not any(_doses_match(arm_num, ln) for ln in lvl_nums):
                    errors.append(
                        f"Contrast '{cid}': {arm_name} '{cdoc[arm_name]}' does not belong to declared levels {raw_levels}"
                    )
                    return
                if not _match_dose_level_mask(vals, scope[pcol], str(cdoc[arm_name])).any():
                    errors.append(f"Contrast '{cid}': {arm_name} '{cdoc[arm_name]}' matches no sample in '{pcol}'")
                    return
                parsed_arms[arm_name] = arm_num
        if (
            "case_value" in parsed_arms
            and "reference_value" in parsed_arms
            and _doses_match(parsed_arms["case_value"], parsed_arms["reference_value"])
        ):
            errors.append(
                f"Contrast '{cid}': case_value and reference_value must differ (got {cdoc['case_value']!r})"
            )
            return
    elif vtype == "time_course":
        if (cdoc.get("case_value") is None) != (cdoc.get("reference_value") is None):
            errors.append(f"Contrast '{cid}': time_course must specify both case_value and reference_value or omit both")
            return
        if cdoc.get("case_value") is not None:
            if gcol == pcol:
                errors.append(
                    f"Contrast '{cid}': two-arm time_course requires group_column '{gcol}' distinct from time_column '{pcol}'"
                )
                return
            c_str, r_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
            if c_str == r_str:
                errors.append(f"Contrast '{cid}': case_value and reference_value must differ (got {c_str!r})")
                return
            for arm_name, arm_val in (("case_value", c_str), ("reference_value", r_str)):
                if not (samples_df[gcol].astype(str) == arm_val).any():
                    errors.append(f"Contrast '{cid}': {arm_name} '{arm_val}' matches no sample in column '{gcol}'")
                    return
            scope = samples_df[samples_df[gcol].astype(str).isin([c_str, r_str])]
        elif cdoc.get("levels") is not None:
            raw_levels = cdoc["levels"]
            if gcol != pcol:
                scope = samples_df[samples_df[gcol].astype(str).isin([str(x) for x in raw_levels])]
            else:
                scope = samples_df[_filter_numeric_levels_mask(samples_df[pcol], raw_levels)]
            if scope.empty:
                errors.append(f"Contrast '{cid}': declared time_course levels {raw_levels} match no sample")
                return
        else:
            scope = samples_df
        try:
            t_all = parse_strict_numeric(scope[pcol], pcol, scope["sample_id"])
        except ValueError as exc:
            errors.append(f"Contrast '{cid}': {exc}")
            return
        if not np.isfinite(t_all).any():
            errors.append(f"Contrast '{cid}': time_course column '{pcol}' has no finite numeric values")
            return

    missing_rec = collect_extended_missing_samples(cdoc, samples_df)
    if missing_rec is not None:
        m_ids = missing_rec["sample_ids"]
        preview = ", ".join(m_ids[:20]) + (f" (+{len(m_ids) - 20} more)" if len(m_ids) > 20 else "")
        flags.append(f"design_note[{cid}]: {missing_rec['kind']} ({missing_rec['n_missing']} of {missing_rec['n_in_scope']}: {preview})")

    sub, sub_g, case_str = select_contrast_subset(samples_df, cdoc)
    if sub.empty:
        errors.append(f"Contrast '{cid}': no valid samples remain after filtering for {vtype}")
        return

    try:
        cluster_col, repeated_rep_time = (
            detect_time_course_cluster_col(sub, cdoc, pcol) if vtype == "time_course" else (None, False)
        )
    except ValueError as exc:
        errors.append(str(exc))
        return

    if repeated_rep_time:
        t_sub = parse_strict_numeric(sub[pcol], pcol, sub["sample_id"])
        t_keys = [f"{0.0 if v == 0 else v:.12g}" if np.isfinite(v) else "__NA__" for v in t_sub]
        unit_key = pd.Series(
            [f"{uid}__t_{tk}" for uid, tk in zip(sub["replicate_unit_id"].astype(str), t_keys)],
            index=sub.index,
        )
        unit_label = f"(replicate_unit_id, {pcol})"
    else:
        unit_key = sub["replicate_unit_id"].astype(str)
        unit_label = "replicate_unit_id"

    n_obs_units = int(unit_key.nunique())
    if len(sub) > n_obs_units:
        if cdoc["unit_of_replication"] in {"cell", "well"}:
            errors.append(
                f"Pseudoreplication error in '{cid}': multiple rows share {unit_label}, "
                f"so unit_of_replication cannot be '{cdoc['unit_of_replication']}'"
            )
        if "batch" in sub.columns:
            norm_vals = sub["batch"].where(sub["batch"].notna(), "").astype(str).str.strip()
            bad_units = [
                str(uid)
                for uid, grp in norm_vals.groupby(unit_key, sort=False)
                if grp.nunique() > 1
            ]
            if bad_units:
                errors.append(
                    f"Contrast '{cid}': column 'batch' varies across lanes of {unit_label} {bad_units[:5]}"
                )
        if vtype in {"continuous", "dose_response"}:
            p_vals = parse_strict_numeric(sub[pcol], pcol, sub["sample_id"])
            bad_p = [
                str(uid)
                for uid, grp in p_vals.groupby(unit_key, sort=False)
                if grp.nunique() > 1
            ]
            if bad_p:
                errors.append(
                    f"Contrast '{cid}': predictor column '{pcol}' varies across technical lanes of {unit_label} {bad_p[:5]}"
                )
        if vtype == "time_course" and gcol in sub.columns:
            g_vals = sub[gcol].where(sub[gcol].notna(), "").astype(str).str.strip()
            bad_g = [
                str(uid)
                for uid, grp in g_vals.groupby(unit_key, sort=False)
                if grp.nunique() > 1
            ]
            if bad_g:
                errors.append(
                    f"Contrast '{cid}': group_column '{gcol}' varies across technical lanes of {unit_label} {bad_g[:5]}"
                )

    errs_dup, clone_skip = _detect_undeclared_technical_replicates(sub, matrix_df, scale, gcol)
    errors.extend(errs_dup)
    if clone_skip:
        _not_run(not_run, flags, f"replicate_clone_check[{cid}]", clone_skip)

    # Replicate-level table for count, zero-variance, low_n, and df checks.
    if repeated_rep_time:
        _, rep_sub = _aggregate_time_course_units(matrix_df[list(sub["sample_id"])], sub, pcol, "sum" if scale == "raw_counts" else "mean")
        n_clusters = int(sub["replicate_unit_id"].nunique())
        flags.append(
            f"design_note[{cid}]: longitudinal_repeated_subject (replicate_unit_id spans multiple timepoints in '{pcol}'; "
            f"aggregated per (replicate_unit_id, {pcol}) with cluster-robust SE across {n_clusters} subjects)"
        )
    elif len(sub) > sub["replicate_unit_id"].nunique():
        meta_cols = [c for c in sub.columns if c not in {"sample_id", "replicate_unit_id"}]
        rep_sub = sub.groupby("replicate_unit_id", sort=False)[meta_cols].first().reset_index()
        rep_sub["sample_id"] = rep_sub["replicate_unit_id"]
        if "depth" in sub.columns:
            d_vals = parse_strict_numeric(sub["depth"], "depth", sub["sample_id"])
            has_na = d_vals.isna().groupby(sub["replicate_unit_id"], sort=False).any()
            pb_d = (
                d_vals.groupby(sub["replicate_unit_id"], sort=False).sum(min_count=1)
                if scale == "raw_counts"
                else d_vals.groupby(sub["replicate_unit_id"], sort=False).mean()
            )
            pb_d[has_na] = float("nan")
            rep_sub["depth"] = rep_sub["replicate_unit_id"].map(pb_d).to_numpy(dtype=float)
    else:
        rep_sub = sub.reset_index(drop=True)

    if cluster_col is not None and not repeated_rep_time:
        n_clusters = int(rep_sub[cluster_col].astype(str).nunique())
        flags.append(
            f"design_note[{cid}]: longitudinal_repeated_subject (cluster_col='{cluster_col}', n_clusters={n_clusters}; using cluster-robust SE)"
        )

    # Zero-variance and low-n checks at replicate/cluster level.
    is_low_n = False
    if vtype == "multi_level":
        levels, _, _ = resolve_multi_level_spec(rep_sub, cdoc)
        counts = {lvl: int((rep_sub[gcol].astype(str) == lvl).sum()) for lvl in levels}
        if any(cnt < MIN_REPLICATES_PER_LEVEL for cnt in counts.values()):
            is_low_n = True
            flags.append(f"design_flag[{cid}]: low_n (multi_level replicate counts={counts}; requires >= {MIN_REPLICATES_PER_LEVEL} per level)")
    elif vtype == "continuous":
        x_rep = parse_strict_numeric(rep_sub[pcol], pcol).to_numpy(dtype=float)
        if _is_constant_array(x_rep):
            flags.append(f"design_flag[{cid}]: zero_variance_predictor ('{pcol}' is constant across replicate units)")
        elif len(rep_sub) < MIN_TOTAL_CONTINUOUS_UNITS:
            is_low_n = True
            flags.append(f"design_flag[{cid}]: low_n (n_units={len(rep_sub)} replicate units; continuous requires >= {MIN_TOTAL_CONTINUOUS_UNITS})")
    elif vtype == "dose_response":
        d_rep = parse_strict_numeric(rep_sub[pcol], pcol, non_negative=True).to_numpy(dtype=float)
        unique_doses, dose_counts_arr = _unique_dose_levels(d_rep)
        if len(unique_doses) < 2:
            flags.append(f"design_flag[{cid}]: zero_variance_predictor ('{pcol}' has < 2 distinct dose levels)")
        elif len(rep_sub) < MIN_TOTAL_CONTINUOUS_UNITS or int(dose_counts_arr.min()) < MIN_REPLICATES_PER_LEVEL:
            is_low_n = True
            flags.append(
                f"design_flag[{cid}]: low_n (n_total={len(rep_sub)}, min_dose_n={int(dose_counts_arr.min())}; "
                f"requires >= {MIN_REPLICATES_PER_LEVEL} per dose and >= {MIN_TOTAL_CONTINUOUS_UNITS} total)"
            )
    elif vtype == "time_course":
        t_rep = parse_strict_numeric(rep_sub[pcol], pcol).to_numpy(dtype=float)
        if is_two_arm_time_course(cdoc):
            c_str = str(cdoc["case_value"])
            r_str = str(cdoc["reference_value"])
            c_mask = rep_sub[gcol].astype(str) == c_str
            r_mask = rep_sub[gcol].astype(str) == r_str
            if len(np.unique(t_rep[c_mask])) < 2 or len(np.unique(t_rep[r_mask])) < 2:
                flags.append(f"design_flag[{cid}]: zero_variance_predictor (both arms need >= 2 distinct timepoints in '{pcol}')")
            if cluster_col is not None:
                n_c = int(rep_sub.loc[c_mask, cluster_col].astype(str).nunique())
                n_r = int(rep_sub.loc[r_mask, cluster_col].astype(str).nunique())
            else:
                n_c = int(c_mask.sum())
                n_r = int(r_mask.sum())
            if n_c < MIN_REPLICATES_PER_LEVEL or n_r < MIN_REPLICATES_PER_LEVEL or (n_c + n_r) < MIN_TOTAL_CONTINUOUS_UNITS:
                is_low_n = True
                flags.append(f"design_flag[{cid}]: low_n (n_case={n_c}, n_ref={n_r} independent units)")
        else:
            if len(np.unique(t_rep)) < 2:
                flags.append(f"design_flag[{cid}]: zero_variance_predictor ('{pcol}' has < 2 distinct timepoints)")
            n_indep = int(rep_sub[cluster_col].astype(str).nunique()) if cluster_col is not None else len(rep_sub)
            if n_indep < MIN_TOTAL_CONTINUOUS_UNITS:
                is_low_n = True
                flags.append(f"design_flag[{cid}]: low_n (n_units={n_indep} independent units; requires >= {MIN_TOTAL_CONTINUOUS_UNITS})")

    try:
        included_covs, dropped_covs, cov_notes = resolve_contrast_covariates(samples_df, cdoc)
    except ValueError as exc:
        msg = str(exc)
        if msg not in errors:
            errors.append(msg)
        return

    contrast_covariates[cid] = {"included": included_covs, "dropped": dropped_covs}
    flags.extend(cov_notes)

    base_cols, _ = primary_design_columns(sub, cdoc, scale_for_rank=True)
    if _is_full_rank(np.column_stack(base_cols)):
        flags.extend(_check_covariate_collinearity(sub, sub_g, case_str, cid, gcol, included_covs, base_cols=base_cols))

    if not is_low_n:
        from a4b.checker import _design_cols_for_covariate

        rep_base_cols, _ = primary_design_columns(rep_sub, cdoc, scale_for_rank=True)
        p_m1 = len(rep_base_cols) + sum(len(_design_cols_for_covariate(rep_sub, cov)) for cov in included_covs)
        n_units = len(rep_sub)
        if n_units < p_m1 + MIN_RESIDUAL_DF:
            flags.append(
                f"design_flag[{cid}]: insufficient_df (m1 requires {p_m1} parameters plus >= {MIN_RESIDUAL_DF} residual df "
                f"for {n_units} units; m1/m2 covariates not_estimable)"
            )
        elif cluster_col is not None and (n_clusters <= p_m1 or n_clusters < 3):
            flags.append(
                f"design_flag[{cid}]: insufficient_df (m1 requires > {p_m1} clusters across {n_clusters} clusters; "
                f"m1/m2 covariates not_estimable)"
            )
        elif marker is not None and (
            n_units < p_m1 + 1 + MIN_RESIDUAL_DF
            or (cluster_col is not None and (n_clusters <= p_m1 + 1 or n_clusters < 3))
        ):
            flags.append(
                f"design_flag[{cid}]: insufficient_df (m2 requires {p_m1 + 1} parameters across {n_units} units"
                + (f" / {n_clusters} clusters" if cluster_col is not None else "")
                + "; m2 covariates not_estimable)"
            )

    if "sex" in samples_df.columns and vtype == "multi_level":
        sex_known = sub["sex"].isin(SEX_KNOWN)
        n_no_sex = int((~sex_known).sum())
        sex_ct = pd.crosstab(sub_g.loc[sex_known], sub.loc[sex_known, "sex"])
        if sex_ct.shape[0] >= 2 and sex_ct.shape[1] >= 2 and (sex_ct > 0).sum(axis=0).max() == 1:
            flags.append(
                f"design_flag[{cid}]: confounded_with_contrast (sex is 100% confounded with {gcol}; "
                "effects are reported unadjusted)"
            )
        elif n_no_sex:
            flags.append(f"design_note[{cid}]: sex_incomplete ({n_no_sex} of {len(sub)} contrast samples have no known sex)")


def _build_covariate_columns(meta: pd.DataFrame, covariates: list[str]) -> tuple[list[np.ndarray], list[str], str | None]:
    """Encode house-rule and marker covariates identically to `models._build_design_matrix`."""
    from a4b.checker import SEX_KNOWN, _parse_numeric_covariate

    cols: list[np.ndarray] = []
    names: list[str] = []
    for cov in covariates:
        if cov not in meta.columns:
            return [], [], f"missing_covariate:{cov}"
        series = meta[cov]
        if cov == "depth":
            vals = _parse_numeric_covariate(series, "depth")
            if vals.nunique(dropna=True) > 1:
                cols.append(vals.to_numpy(dtype=float))
                names.append(cov)
        elif cov in ("batch", "sex") or not pd.api.types.is_numeric_dtype(series):
            valid = series.isin(SEX_KNOWN) if cov == "sex" else (series.notna() & (series.astype(str).str.strip() != ""))
            levels = sorted(series.loc[valid].astype(str).str.strip().unique())
            if len(levels) > 1:
                cleaned = series.astype(str).str.strip()
                for lvl in levels[1:]:
                    arr = np.full(len(meta), np.nan, dtype=float)
                    v_idx = valid.to_numpy(dtype=bool)
                    arr[v_idx] = (cleaned.to_numpy()[v_idx] == lvl).astype(float)
                    cols.append(arr)
                    names.append(f"{cov}_{lvl}")
        else:
            if series.nunique(dropna=True) > 1:
                cols.append(series.to_numpy(dtype=float))
                names.append(cov)
    return cols, names, None


def _build_extended_design_matrix(
    meta: pd.DataFrame,
    cdoc: dict[str, Any],
    covariates: list[str],
) -> tuple[np.ndarray | None, list[str], str | None, bool]:
    """Return (X, col_names, err_reason, has_zero_var_predictor)."""
    base_cols, base_names = primary_design_columns(meta, cdoc, scale_for_rank=False)
    for j in range(1, len(base_cols)):
        if _is_constant_array(base_cols[j]):
            return None, base_names, "not_estimable_zero_variance", True

    X_base = np.column_stack(base_cols)
    if not _is_full_rank(X_base):
        return None, base_names, "not_estimable_collinear", False

    cov_cols, cov_names, cov_err = _build_covariate_columns(meta, covariates)
    if cov_err is not None:
        return None, base_names, cov_err, False

    all_cols = base_cols + cov_cols
    all_names = base_names + cov_names
    X = np.column_stack(all_cols)
    finite_rows = np.all(np.isfinite(X), axis=1)
    if int(finite_rows.sum()) - X.shape[1] < MIN_RESIDUAL_DF:
        return None, all_names, "insufficient_df_not_estimable", False
    if not _is_full_rank(X):
        return None, all_names, "collinear_not_estimable", False
    return X, all_names, None, False


def _center_scale_design(X: np.ndarray) -> tuple[np.ndarray, float]:
    """Center (when column 0 is intercept) and scale design columns to unit std for numerical conditioning."""
    Z = np.array(X, dtype=float, copy=True)
    has_intercept = Z.shape[1] >= 1 and np.allclose(Z[:, 0], 1.0, rtol=1e-12, atol=1e-12)
    col1_scale = 1.0
    for j in range(1 if has_intercept else 0, Z.shape[1]):
        col = Z[:, j]
        if has_intercept:
            centered = col - float(np.mean(col))
            scale = float(np.std(centered))
            if np.isfinite(scale) and scale > 0.0:
                Z[:, j] = centered / scale
                if j == 1:
                    col1_scale = scale
        else:
            scale = float(np.sqrt(np.mean(col * col)))
            if np.isfinite(scale) and scale > 0.0:
                Z[:, j] = col / scale
                if j == 1:
                    col1_scale = scale
    return Z, col1_scale


def _fit_single_feature_extended(
    y: np.ndarray,
    X: np.ndarray,
    *,
    f_test_cols: list[int] | None = None,
    clusters: np.ndarray | None = None,
    min_total_n: int = 1,
    unit_ids: np.ndarray | None = None,
    group_labels: np.ndarray | None = None,
    expected_groups: list[str] | None = None,
    time_vals: np.ndarray | None = None,
    allow_missing_group_level: bool = False,
) -> tuple[float, float, float, float, float, int, int, str]:
    """Fit one feature against X, returning (beta, se, pval, f_stat, f_pval, df1, df2, status)."""
    mask = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
    n_ok = int(mask.sum())
    k = X.shape[1]
    n_fin_units = len(set(unit_ids[mask])) if unit_ids is not None else n_ok
    if group_labels is not None and expected_groups is not None:
        grp_counts = [
            len(set(unit_ids[mask & (group_labels == grp)])) if unit_ids is not None else int((mask & (group_labels == grp)).sum())
            for grp in expected_groups
        ]
        if allow_missing_group_level:
            if sum(cnt >= 1 for cnt in grp_counts) < 2:
                return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "not_estimable_zero_variance"
            if n_fin_units < min_total_n or any(cnt < MIN_REPLICATES_PER_LEVEL for cnt in grp_counts):
                return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "low_n_descriptive"
        else:
            if any(cnt == 0 for cnt in grp_counts):
                return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "not_estimable_missing_level"
            if time_vals is not None:
                for grp in expected_groups:
                    t_grp = time_vals[mask & (group_labels == grp)]
                    if len(np.unique(t_grp)) < 2:
                        return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "not_estimable_zero_variance"
            if n_fin_units < min_total_n or any(cnt < MIN_REPLICATES_PER_LEVEL for cnt in grp_counts):
                return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "low_n_descriptive"
    if n_ok < min_total_n or n_fin_units < min_total_n or (n_ok - k) < MIN_RESIDUAL_DF:
        return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "low_n_descriptive"
    ym = y[mask]
    Xm = X[mask]
    if _is_constant_array(ym):
        return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "not_estimable_zero_variance"
    if not _is_full_rank(Xm):
        return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "collinear_not_estimable"

    Zm, col1_scale = _center_scale_design(Xm)

    if clusters is not None:
        gm = clusters[mask]
        n_clusters = int(len(np.unique(gm)))
        if n_clusters <= k or n_clusters < 3:
            return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "low_n_descriptive"
        res = sm.OLS(ym, Zm).fit(cov_type="cluster", cov_kwds={"groups": gm}, use_t=True)
        beta = float(res.params[1]) / col1_scale
        se = float(res.bse[1]) / col1_scale
        pval = float(res.pvalues[1])
        if not (np.isfinite(beta) and np.isfinite(se) and se > 0 and np.isfinite(pval)):
            return np.nan, np.nan, np.nan, np.nan, np.nan, 0, 0, "not_estimable"
        return beta, se, pval, np.nan, np.nan, 0, int(n_clusters - 1), "estimable"

    res = sm.OLS(ym, Zm).fit()
    beta = float(res.params[1]) / col1_scale
    se = float(res.bse[1]) / col1_scale
    pval = float(res.pvalues[1])
    f_stat = np.nan
    f_pval = np.nan
    df1 = 0
    df2 = int(n_ok - k)
    if f_test_cols:
        Z_red = np.delete(Zm, f_test_cols, axis=1)
        res_red = sm.OLS(ym, Z_red).fit()
        f_stat_raw, f_pval_raw, df1_raw = res.compare_f_test(res_red)
        f_stat = float(f_stat_raw)
        f_pval = float(f_pval_raw)
        df1 = int(df1_raw)
    return beta, se, pval, f_stat, f_pval, df1, df2, "estimable"


def _fit_batch_ols_extended(
    expr_df: pd.DataFrame,
    s_ids: list[str],
    X: np.ndarray,
    *,
    f_test_cols: list[int] | None = None,
    clusters: np.ndarray | None = None,
    min_total_n: int = 1,
    unit_ids: np.ndarray | None = None,
    group_labels: np.ndarray | None = None,
    expected_groups: list[str] | None = None,
    time_vals: np.ndarray | None = None,
    allow_missing_group_level: bool = False,
) -> pd.DataFrame:
    """Exact OLS parity across all features, vectorized via QR for complete non-clustered features."""
    Y = expr_df.loc[:, s_ids].to_numpy(dtype=float)
    n_feat = Y.shape[0]
    betas = np.full(n_feat, np.nan, dtype=float)
    ses = np.full(n_feat, np.nan, dtype=float)
    pvals = np.full(n_feat, np.nan, dtype=float)
    f_stats = np.full(n_feat, np.nan, dtype=float)
    f_pvals = np.full(n_feat, np.nan, dtype=float)
    df1s = np.zeros(n_feat, dtype=np.int32)
    df2s = np.zeros(n_feat, dtype=np.int32)
    statuses = ["not_estimable"] * n_feat

    n, k = X.shape
    can_batch = clusters is None and np.isfinite(X).all() and n >= min_total_n and (n - k) >= MIN_RESIDUAL_DF
    batch = np.isfinite(Y).all(axis=1) if can_batch else np.zeros(n_feat, dtype=bool)
    if batch.any():
        Yb = Y[batch].T
        y_ptp = np.ptp(Yb, axis=0)
        y_scale = np.max(np.abs(Yb), axis=0)
        is_const = (y_ptp <= 0.0) | (y_ptp <= 1e-12 * y_scale)
        non_const = ~is_const
        if non_const.any():
            Yc = Yb[:, non_const]
            Z, col1_scale = _center_scale_design(X)
            q_mat, r_mat = np.linalg.qr(Z)
            coef = linalg.solve_triangular(r_mat, q_mat.T @ Yc)
            var_factor = float((linalg.solve_triangular(r_mat, np.eye(k))[1] ** 2).sum())
            df_resid = n - k
            rss_full = ((Yc - Z @ coef) ** 2).sum(axis=0)
            se_z = np.sqrt(rss_full / df_resid * var_factor)
            with np.errstate(divide="ignore", invalid="ignore"):
                t_vals = np.abs(coef[1] / se_z)
                p_ols = 2.0 * stats.t.sf(t_vals, df_resid)

            b_idx = np.flatnonzero(batch)[non_const]
            betas[b_idx] = coef[1] / col1_scale
            ses[b_idx] = se_z / col1_scale
            pvals[b_idx] = p_ols
            df2s[b_idx] = df_resid
            for idx in b_idx:
                statuses[idx] = "estimable"

            if f_test_cols:
                Z_red = np.delete(Z, f_test_cols, axis=1)
                q_red, r_red = np.linalg.qr(Z_red)
                coef_red = linalg.solve_triangular(r_red, q_red.T @ Yc)
                rss_red = ((Yc - Z_red @ coef_red) ** 2).sum(axis=0)
                df1 = len(f_test_cols)
                with np.errstate(divide="ignore", invalid="ignore"):
                    f_vals = ((rss_red - rss_full) / df1) / (rss_full / df_resid)
                    f_p = stats.f.sf(f_vals, df1, df_resid)
                f_stats[b_idx] = f_vals
                f_pvals[b_idx] = f_p
                df1s[b_idx] = df1

        for idx in np.flatnonzero(batch)[is_const]:
            statuses[idx] = "not_estimable_zero_variance"

    for i in np.flatnonzero(~batch):
        b, s, p, fs, fp, d1, d2, st = _fit_single_feature_extended(
            Y[i],
            X,
            f_test_cols=f_test_cols,
            clusters=clusters,
            min_total_n=min_total_n,
            unit_ids=unit_ids,
            group_labels=group_labels,
            expected_groups=expected_groups,
            time_vals=time_vals,
            allow_missing_group_level=allow_missing_group_level,
        )
        betas[i], ses[i], pvals[i] = b, s, p
        f_stats[i], f_pvals[i] = fs, fp
        df1s[i], df2s[i] = d1, d2
        statuses[i] = st

    return pd.DataFrame(
        {
            "beta": betas,
            "se": ses,
            "p": pvals,
            "f_stat": f_stats,
            "f_p": f_pvals,
            "df1": df1s,
            "df2": df2s,
            "status": statuses,
        },
        index=expr_df.index,
    )


def _descriptive_slope(y: np.ndarray, x: np.ndarray) -> float:
    """Unadjusted OLS slope across finite observations when >= 2 distinct predictor values exist."""
    mask = np.isfinite(y) & np.isfinite(x)
    if mask.sum() < 2:
        return np.nan
    xm = x[mask]
    ym = y[mask]
    if _is_constant_array(xm):
        return np.nan
    if _is_constant_array(ym):
        return 0.0
    xc = xm - float(np.mean(xm))
    denom = float(np.dot(xc, xc))
    if denom <= 0.0:
        return np.nan
    return float(np.dot(xc, ym - float(np.mean(ym))) / denom)


def _descriptive_interaction_slope(y: np.ndarray, is_case: np.ndarray, time_val: np.ndarray) -> float:
    mask = np.isfinite(y) & np.isfinite(is_case) & np.isfinite(time_val)
    if mask.sum() < 4:
        return np.nan
    ym = y[mask]
    cm = is_case[mask] > 0.5
    tm = time_val[mask]
    b_case = _descriptive_slope(ym[cm], tm[cm])
    b_ref = _descriptive_slope(ym[~cm], tm[~cm])
    if np.isfinite(b_case) and np.isfinite(b_ref):
        return float(b_case - b_ref)
    return np.nan


def _compute_descriptive_effect(
    y_vec: np.ndarray,
    vtype: str,
    cdoc: dict[str, Any],
    base_cols: list[np.ndarray],
    case_mask: np.ndarray,
    ref_mask: np.ndarray,
) -> float:
    from a4b.models import _descriptive_diff

    if vtype == "multi_level":
        return _descriptive_diff(y_vec[case_mask], y_vec[ref_mask])
    if vtype == "time_course" and is_two_arm_time_course(cdoc):
        return _descriptive_interaction_slope(y_vec, base_cols[2], base_cols[3])
    return _descriptive_slope(y_vec, base_cols[1])


def _spearman_sensitivity(x: np.ndarray, y: np.ndarray, ols_beta: float, ols_p: float) -> tuple[float, float, bool]:
    mask = np.isfinite(x) & np.isfinite(y)
    if mask.sum() < 3:
        return np.nan, np.nan, False
    xm, ym = x[mask], y[mask]
    if _is_constant_array(xm) or _is_constant_array(ym):
        return np.nan, np.nan, False
    rho, sp_p = stats.spearmanr(xm, ym)
    rho_f, sp_p_f = float(rho), float(sp_p)
    if not (np.isfinite(rho_f) and np.isfinite(sp_p_f) and np.isfinite(ols_beta) and np.isfinite(ols_p)):
        return rho_f, sp_p_f, False
    sign_flip = (ols_beta * rho_f < 0) and (ols_p < 0.05 or sp_p_f < 0.05 or abs(rho_f) >= 0.5)
    sig_mismatch = (ols_p < 0.01 and sp_p_f > 0.20) or (sp_p_f < 0.01 and ols_p > 0.20)
    return rho_f, sp_p_f, bool(sign_flip or sig_mismatch)


def _contrast_normalization_extended(
    raw_df: pd.DataFrame,
    meta: pd.DataFrame,
    s_ids: list[str],
    cdoc: dict[str, Any],
    declared_scale: str,
) -> dict[str, Any]:
    """Select normalization for an extended contrast reusing the trusted count/scale rules."""
    from a4b.models import (
        DISAGREE_FACTOR,
        LARGE_SHIFT_FLAG,
        LARGE_SHIFT_STATUS,
        MAX_UNCHANGED_SHIFT_LOG2,
        NOT_DEFENSIBLE,
        _count_methods,
        _densest_effect,
        _method_disagreement,
        _normalize_counts,
        _normalized_counts_info,
        _status_info,
    )

    vtype = cdoc["variable_type"]
    gcol = cdoc["group_column"]

    if declared_scale in {"tpm", "cpm"}:
        return _status_info(
            f"log2p1_declared_{declared_scale}",
            "not_compared",
            f"declared scale {declared_scale} is already depth-normalised",
        )
    if declared_scale == "normalized_counts":
        sub_meta = meta[meta["sample_id"].isin(s_ids)]
        arms = raw_df[s_ids]
        complete = arms.loc[np.isfinite(arms.to_numpy(dtype=float)).all(axis=1)]
        if complete.empty:
            raise ValueError("normalized_counts: no feature is finite in every contrast sample")
        sample_totals = complete.sum(axis=0)
        bad_samples = [str(sid) for sid, tot in sample_totals.items() if not (tot > 0)]
        if bad_samples:
            raise ValueError(f"normalized_counts: sample total over complete features is not positive for samples: {bad_samples}")
        if vtype == "multi_level" or is_two_arm_time_course(cdoc):
            _, case_val, ref_val = (
                resolve_multi_level_spec(sub_meta, cdoc)
                if vtype == "multi_level"
                else ([], str(cdoc["case_value"]), str(cdoc["reference_value"]))
            )
            if case_val and ref_val:
                return _normalized_counts_info(raw_df, sub_meta, gcol, case_val, ref_val)
        return _status_info(
            "log2p1_declared_normalized_counts",
            "not_compared",
            f"declared scale normalized_counts: values used as supplied over {len(complete)} finite features.",
        )
    if declared_scale != "raw_counts":
        return _status_info("declared_scale_unchanged", "not_compared", f"declared scale {declared_scale} is used as supplied")

    counts = raw_df[s_ids]
    method, alt, reason = _count_methods(counts)
    if method == NOT_DEFENSIBLE:
        return _status_info(NOT_DEFENSIBLE, "no_defensible_method", reason, "not_estimable_no_defensible_normalization")
    if alt is None:
        return _status_info(method, "not_compared", reason)

    sub_meta = meta[meta["sample_id"].isin(s_ids)].reset_index(drop=True)
    base_cols, _ = primary_design_columns(sub_meta, cdoc, scale_for_rank=False)
    # Normalize continuous/dose/time range to [0, 1] when checking log2 method disagreement.
    X_cmp_cols = [base_cols[0]]
    for col in base_cols[1:]:
        ptp = float(np.ptp(col))
        X_cmp_cols.append((col - float(np.min(col))) / ptp if ptp > 0.0 else col)
    X_cmp = np.column_stack(X_cmp_cols)
    if not _is_full_rank(X_cmp) or len(s_ids) - X_cmp.shape[1] < MIN_RESIDUAL_DF:
        return _status_info(method, "not_compared", reason)

    f_cols = list(range(1, X_cmp.shape[1])) if vtype == "multi_level" else None
    fits = {
        m: _fit_batch_ols_extended(_normalize_counts(counts, m), s_ids, X_cmp, f_test_cols=f_cols)[["beta", "se", "p"]]
        for m in (method, alt)
    }
    if fits[method]["beta"].notna().sum() < 2:
        return _status_info(method, "not_compared", f"{reason}; fewer than 2 estimable features")
    n_dis, n_sig, offset = _method_disagreement(fits[method], fits[alt])
    detail = [reason]
    large_shift = False
    if vtype == "multi_level" and method == "median_of_ratios":
        expressed = (counts > 0).all(axis=1)
        shifts = {m: _densest_effect(f["beta"][expressed]) for m, f in fits.items()}
        detail.append(
            "densest effect "
            + ", ".join(f"{m} {s:+.3f}" for m, s in shifts.items())
            + f" log2 (limit {MAX_UNCHANGED_SHIFT_LOG2})"
        )
        usable = [m for m in (method, alt) if abs(shifts[m]) <= MAX_UNCHANGED_SHIFT_LOG2]
        chosen = usable[0] if usable else min((method, alt), key=lambda m: abs(shifts[m]))
        if not usable:
            large_shift = True
            detail.append(
                f"large one-way shift: no method centres the bulk; effects shown under {chosen}, biased by about {shifts[chosen]:+.3f} log2"
            )
        if chosen != method:
            if usable:
                detail.append(f"fell back from {method}")
            method, alt = alt, method
            offset = -offset
    detail.append(
        f"{n_dis} of {n_sig} q<0.05 features differ in sign or by >={DISAGREE_FACTOR:g}x under {alt}; median offset {offset:+.3f} log2"
    )
    if large_shift:
        return _status_info(method, LARGE_SHIFT_FLAG, "; ".join(detail), LARGE_SHIFT_STATUS)
    return _status_info(method, "methods_disagree" if n_dis else "methods_agree", "; ".join(detail))


def _score_extended_signatures(
    obs_df: pd.DataFrame,
    expr_df: pd.DataFrame,
    meta: pd.DataFrame,
    cdoc: dict[str, Any],
    s_ids: list[str],
    X: np.ndarray | None,
    err_reason: str | None,
    is_low_n: bool,
    has_zero_var: bool,
    repo_root: Path,
    active_covs: list[str],
    f_test_cols: list[int] | None,
    clusters: np.ndarray | None,
    min_total_n: int,
    case_ids: list[str],
    ref_ids: list[str],
    *,
    X_anova: np.ndarray | None = None,
    anova_f_test_cols: list[int] | None = None,
    omnibus_only: bool = False,
    unit_ids: np.ndarray | None = None,
    group_labels: np.ndarray | None = None,
    expected_groups: list[str] | None = None,
    time_vals: np.ndarray | None = None,
    allow_missing_group_level: bool = False,
) -> pd.DataFrame:
    from a4b.models import LARGE_SHIFT_STATUS, LOW_N_STATUS, _finite_mean, _pvalue_to_calibrated_z

    sig_dir = repo_root / "signatures"
    concept_dir = repo_root / "concepts"
    if not sig_dir.exists() or obs_df.empty:
        return obs_df

    sigs = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(sig_dir.glob("*.yaml"))]
    concepts = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(concept_dir.glob("*.yaml"))] if concept_dir.exists() else []
    sig_to_defs: dict[str, list[str]] = {}
    for c in concepts:
        for d in c.get("definitions", []):
            if d.get("signature_ref"):
                sig_to_defs.setdefault(d["signature_ref"], []).append(d["definition_id"])

    vtype = cdoc["variable_type"]
    template = obs_df.iloc[0].to_dict()
    case_set = set(case_ids)
    ref_set = set(ref_ids)
    case_mask = np.array([sid in case_set for sid in s_ids], dtype=bool)
    ref_mask = np.array([sid in ref_set for sid in s_ids], dtype=bool)
    base_cols, _ = primary_design_columns(meta, cdoc, scale_for_rank=False)

    extra_rows: list[dict[str, Any]] = []
    for sig in sigs:
        members = sig.get("members", [])
        present = [m for m in members if m["feature_id"] in expr_df.index]
        if len(present) / max(len(members), 1) < 0.5:
            continue
        mat = expr_df.loc[[m["feature_id"] for m in present], s_ids].to_numpy(dtype=float)
        weights = np.array([float(m["weight"]) for m in present], dtype=float)
        composite = np.sum(mat * weights[:, None], axis=0) / np.sum(np.abs(weights))

        sig_status = err_reason or "estimable"
        f_stat = f_pval = np.nan
        df1, df2 = 0, 0
        sp_rho = sp_p = np.nan
        sp_div = False

        if has_zero_var:
            beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
        elif is_low_n:
            if err_reason == LOW_N_STATUS and not omnibus_only:
                beta = _compute_descriptive_effect(composite, vtype, cdoc, base_cols, case_mask, ref_mask)
            else:
                beta = np.nan
            se, pval, z_cal = np.nan, np.nan, np.nan
        elif X is None:
            if err_reason == "insufficient_df_not_estimable":
                sig_status = LOW_N_STATUS
                beta = np.nan if omnibus_only else _compute_descriptive_effect(composite, vtype, cdoc, base_cols, case_mask, ref_mask)
            else:
                beta = np.nan
            se, pval, z_cal = np.nan, np.nan, np.nan
        else:
            beta, se, pval, f_stat, f_pval, df1, df2, fit_status = _fit_single_feature_extended(
                composite,
                X,
                f_test_cols=f_test_cols,
                clusters=clusters,
                min_total_n=min_total_n,
                unit_ids=unit_ids,
                group_labels=group_labels,
                expected_groups=expected_groups,
                time_vals=time_vals,
                allow_missing_group_level=allow_missing_group_level,
            )
            if fit_status == LOW_N_STATUS:
                sig_status = LOW_N_STATUS
                beta = np.nan if omnibus_only else _compute_descriptive_effect(composite, vtype, cdoc, base_cols, case_mask, ref_mask)
                se, pval, z_cal = np.nan, np.nan, np.nan
            elif fit_status != "estimable":
                sig_status = fit_status
                z_cal = np.nan
            elif omnibus_only:
                sig_status = err_reason or "omnibus_only"
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
            else:
                z_cal = _pvalue_to_calibrated_z(beta, pval)
                if X_anova is not None and anova_f_test_cols:
                    _, _, _, a_f, a_p, a_d1, a_d2, a_st = _fit_single_feature_extended(
                        composite,
                        X_anova,
                        f_test_cols=anova_f_test_cols,
                        clusters=None,
                        min_total_n=min_total_n,
                        unit_ids=unit_ids,
                        group_labels=group_labels,
                        expected_groups=expected_groups,
                        allow_missing_group_level=allow_missing_group_level,
                    )
                    if a_st == "estimable":
                        f_stat, f_pval, df1, df2 = a_f, a_p, a_d1, a_d2
            if vtype == "continuous" and fit_status == "estimable":
                sp_rho, sp_p, sp_div = _spearman_sensitivity(base_cols[1], composite, beta, pval)

        targets = [("signature", sig["signature_id"])]
        for def_id in sig_to_defs.get(sig["signature_id"], []):
            targets.append(("operational_definition", def_id))
        is_descriptive = is_low_n or sig_status == LOW_N_STATUS
        for ftype, fid in targets:
            row = dict(template)
            sig_covs = (
                []
                if (
                    is_descriptive
                    or has_zero_var
                    or X is None
                    or (not np.isfinite(beta) and not (omnibus_only and np.isfinite(f_stat)))
                    or sig_status not in ("estimable", "omnibus_only", LARGE_SHIFT_STATUS)
                )
                else active_covs
            )
            row.update(
                {
                    "model_status": sig_status,
                    "feature_id": fid,
                    "feature_type": ftype,
                    "effect": np.float64(beta),
                    "std_error": np.float64(se),
                    "p_value": np.float64(pval),
                    "q_value": np.float64(np.nan) if (is_descriptive or has_zero_var or not np.isfinite(pval)) else np.float64(pval),
                    "z_stat": np.float64(z_cal),
                    "mean_abundance": np.float32(_finite_mean(composite)),
                    "fraction_detected_case": np.float32(1.0),
                    "fraction_detected_ref": np.float32(1.0) if ref_ids else np.float32(np.nan),
                    "hurdle_p_value": np.float32(np.nan) if (is_descriptive or not ref_ids) else np.float32(1.0),
                    "measured": True,
                    "mapped": True,
                    "covariates_included": json.dumps(sig_covs),
                    "omnibus_f_stat": np.float64(f_stat),
                    "omnibus_p_value": np.float64(f_pval),
                    "omnibus_q_value": np.float64(f_pval) if np.isfinite(f_pval) else np.float64(np.nan),
                    "omnibus_df1": np.int32(df1),
                    "omnibus_df2": np.int32(df2),
                    "spearman_rho": np.float64(sp_rho),
                    "spearman_p_value": np.float64(sp_p),
                    "spearman_diverges": bool(sp_div),
                }
            )
            extra_rows.append(row)

    if extra_rows:
        return pd.concat([obs_df, pd.DataFrame(extra_rows)], ignore_index=True)
    return obs_df


def _run_extended_panel(
    expr_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    meta: pd.DataFrame,
    cdoc: dict[str, Any],
    model_id: str,
    covariates: list[str],
    scale: str,
    repo_root: Path,
    unmapped_fids: frozenset[str],
    *,
    covariates_included: list[str] | None = None,
    dropped_covariates: dict[str, str] | None = None,
    is_low_n_units: bool = False,
    cluster_col: str | None = None,
) -> pd.DataFrame:
    from a4b.models import (
        LARGE_SHIFT_STATUS,
        LOW_N_STATUS,
        NOT_DEFENSIBLE,
        NOT_RECORDED,
        _contrast_effect_metric,
        _finite_mean,
        _pvalue_to_calibrated_z,
    )

    cid = cdoc["contrast_id"]
    vtype = cdoc["variable_type"]
    gcol = cdoc["group_column"]
    pcol = resolve_predictor_column(cdoc)
    sub_meta, _, _ = select_contrast_subset(meta, cdoc)
    sub_meta = sub_meta.reset_index(drop=True)
    s_ids = list(sub_meta["sample_id"])
    n_total = len(s_ids)

    # Metric & test_name resolution
    author_spec = cdoc.get("author_model_spec") or {}
    omnibus_only = False
    if vtype == "multi_level":
        if author_spec.get("effect_metric") == "hedges_g":
            raise ValueError(f"Contrast '{cid}': hedges_g is only supported for two_group contrasts")
        levels, case_val, ref_val = resolve_multi_level_spec(sub_meta, cdoc)
        omnibus_only = not (case_val and ref_val)
        if omnibus_only:
            metric_name = "omnibus_f"
            case_ids = list(s_ids)
            ref_ids = []
            n_case, n_ref = n_total, 0
            n_eff = float(n_total)
            test_name = "ols_multi_level_anova_f"
        else:
            metric_name = _contrast_effect_metric(scale, cdoc)
            case_ids = list(sub_meta.loc[sub_meta[gcol].astype(str) == case_val, "sample_id"])
            ref_ids = list(sub_meta.loc[sub_meta[gcol].astype(str) == ref_val, "sample_id"])
            n_case, n_ref = len(case_ids), len(ref_ids)
            n_eff = (4.0 * n_case * n_ref) / max(n_case + n_ref, 1)
            test_name = "ols_multi_level_contrast_and_anova_f"
        f_test_cols = list(range(1, len(levels)))
        min_total_n = 2 * len(levels)
        dose_transform_val = ""
    elif vtype == "dose_response":
        if author_spec.get("effect_metric") == "hedges_g":
            raise ValueError(f"Contrast '{cid}': hedges_g is only supported for two_group contrasts")
        dose_transform_val = resolve_dose_transform(cdoc)
        metric_name = f"dose_slope_{dose_transform_val}"
        d_vals = parse_strict_numeric(sub_meta[pcol], pcol, non_negative=True)
        unique_doses, _ = _unique_dose_levels(d_vals.to_numpy(dtype=float))
        ref_str = str(cdoc["reference_value"]) if cdoc.get("reference_value") is not None else repr(float(unique_doses[0]))
        ref_mask = _match_dose_level_mask(d_vals, sub_meta[pcol], ref_str)
        ref_ids = list(sub_meta.loc[ref_mask, "sample_id"])
        if cdoc.get("case_value") is not None:
            case_mask = _match_dose_level_mask(d_vals, sub_meta[pcol], str(cdoc["case_value"]))
            case_ids = list(sub_meta.loc[case_mask, "sample_id"])
        else:
            case_ids = list(sub_meta.loc[~ref_mask, "sample_id"])
        n_case, n_ref = len(case_ids), len(ref_ids)
        n_eff = float(n_total)
        f_test_cols = None
        min_total_n = MIN_TOTAL_CONTINUOUS_UNITS
        test_name = f"dose_trend_{dose_transform_val}_ols_and_anova_f_vs_ref"
    elif vtype == "time_course":
        if author_spec.get("effect_metric") == "hedges_g":
            raise ValueError(f"Contrast '{cid}': hedges_g is only supported for two_group contrasts")
        dose_transform_val = ""
        two_arm = is_two_arm_time_course(cdoc)
        if two_arm:
            c_str, r_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
            case_ids = list(sub_meta.loc[sub_meta[gcol].astype(str) == c_str, "sample_id"])
            ref_ids = list(sub_meta.loc[sub_meta[gcol].astype(str) == r_str, "sample_id"])
            n_case, n_ref = len(case_ids), len(ref_ids)
            n_eff = (4.0 * n_case * n_ref) / max(n_case + n_ref, 1)
            metric_name = "time_interaction_slope"
            test_name = "ols_time_interaction_cluster_t_two_sided" if cluster_col else "ols_time_interaction_t_two_sided"
            min_total_n = MIN_TOTAL_CONTINUOUS_UNITS
        else:
            case_ids = list(s_ids)
            ref_ids = []
            n_case, n_ref = n_total, 0
            n_eff = float(n_total)
            metric_name = "time_slope"
            test_name = "ols_time_slope_cluster_t_two_sided" if cluster_col else "ols_time_slope_t_two_sided"
            min_total_n = MIN_TOTAL_CONTINUOUS_UNITS
        f_test_cols = None
    else:  # continuous
        if author_spec.get("effect_metric") == "hedges_g":
            raise ValueError(f"Contrast '{cid}': hedges_g is only supported for two_group contrasts")
        dose_transform_val = ""
        case_ids = list(s_ids)
        ref_ids = []
        n_case, n_ref = n_total, 0
        n_eff = float(n_total)
        metric_name = "slope_per_unit"
        test_name = "ols_slope_t_two_sided"
        f_test_cols = None
        min_total_n = MIN_TOTAL_CONTINUOUS_UNITS

    clusters = sub_meta[cluster_col].astype(str).to_numpy() if cluster_col else None
    indep_col = cluster_col or ("replicate_unit_id" if "replicate_unit_id" in sub_meta.columns else "sample_id")
    unit_ids_arr = sub_meta[indep_col].astype(str).to_numpy()
    group_labels_arr: np.ndarray | None = None
    expected_groups: list[str] | None = None
    time_vals_arr: np.ndarray | None = None
    allow_missing_group_level = vtype == "dose_response"
    if vtype == "multi_level":
        group_labels_arr = sub_meta[gcol].astype(str).to_numpy()
        expected_groups = list(levels)
    elif vtype == "dose_response":
        d_arr_grp = parse_strict_numeric(sub_meta[pcol], pcol, non_negative=True).to_numpy(dtype=float)
        unique_doses_grp, _ = _unique_dose_levels(d_arr_grp)
        dose_idx = np.full(len(d_arr_grp), -1, dtype=int)
        for pos, dv in enumerate(d_arr_grp):
            for j, du in enumerate(unique_doses_grp):
                if _doses_match(float(dv), float(du)):
                    dose_idx[pos] = j
                    break
        group_labels_arr = np.array([f"dose_{j}" for j in dose_idx], dtype=object)
        expected_groups = [f"dose_{j}" for j in range(len(unique_doses_grp))]
    elif vtype == "time_course" and is_two_arm_time_course(cdoc):
        group_labels_arr = sub_meta[gcol].astype(str).to_numpy()
        expected_groups = [str(cdoc["case_value"]), str(cdoc["reference_value"])]
        time_vals_arr = parse_strict_numeric(sub_meta[pcol], pcol).to_numpy(dtype=float)

    info = expr_df.attrs.get("normalization", NOT_RECORDED)
    norm_bad = info["normalization_method"] == NOT_DEFENSIBLE

    base_cols, _ = primary_design_columns(sub_meta, cdoc, scale_for_rank=False)
    has_zero_var = any(_is_constant_array(col) for col in base_cols[1:])
    if vtype == "time_course" and is_two_arm_time_course(cdoc) and not has_zero_var:
        t_arr = base_cols[3]
        c_arr = base_cols[2] > 0.5
        if len(np.unique(t_arr[c_arr])) < 2 or len(np.unique(t_arr[~c_arr])) < 2:
            has_zero_var = True

    if norm_bad:
        X = None
        err_reason = info["status"]
        fits = None
    elif has_zero_var:
        X = None
        err_reason = "not_estimable_zero_variance"
        fits = None
    elif is_low_n_units:
        X = None
        err_reason = LOW_N_STATUS
        fits = None
    else:
        X, _, err_reason, has_zero_var = _build_extended_design_matrix(sub_meta, cdoc, covariates)
        if err_reason is None:
            err_reason = info["status"]
        fits = (
            _fit_batch_ols_extended(
                expr_df,
                s_ids,
                X,
                f_test_cols=f_test_cols,
                clusters=clusters,
                min_total_n=min_total_n,
                unit_ids=unit_ids_arr,
                group_labels=group_labels_arr,
                expected_groups=expected_groups,
                time_vals=time_vals_arr,
                allow_missing_group_level=allow_missing_group_level,
            )
            if X is not None
            else None
        )

    # For dose_response, also fit discrete-level ANOVA F-test across dose levels vs reference_value.
    anova_fits: pd.DataFrame | None = None
    X_anova: np.ndarray | None = None
    anova_f_test_cols: list[int] | None = None
    if vtype == "dose_response" and not norm_bad and not has_zero_var and not is_low_n_units and X is not None:
        d_vals = parse_strict_numeric(sub_meta[pcol], pcol, non_negative=True)
        d_arr = d_vals.to_numpy(dtype=float)
        unique_doses, _ = _unique_dose_levels(d_arr)
        ref_str = str(cdoc["reference_value"]) if cdoc.get("reference_value") is not None else repr(float(unique_doses[0]))
        ref_num = float(ref_str)
        lvl_cols = [
            (np.isfinite(d_arr) & np.isclose(d_arr, d_lvl, rtol=1e-9, atol=0.0)).astype(float)
            for d_lvl in unique_doses
            if not _doses_match(float(d_lvl), ref_num)
        ]
        if lvl_cols:
            cov_cols, _, cov_err = _build_covariate_columns(sub_meta, covariates)
            if cov_err is None:
                X_anova_cand = np.column_stack([np.ones(n_total, dtype=float), *lvl_cols, *cov_cols])
                if _is_full_rank(X_anova_cand) and int(np.all(np.isfinite(X_anova_cand), axis=1).sum()) - X_anova_cand.shape[1] >= 1:
                    X_anova = X_anova_cand
                    anova_f_test_cols = list(range(1, 1 + len(lvl_cols)))
                    # Reuse _fit_batch_ols_extended with f_test_cols for discrete dose levels.
                    anova_fits = _fit_batch_ols_extended(
                        expr_df,
                        s_ids,
                        X_anova,
                        f_test_cols=anova_f_test_cols,
                        clusters=None,
                        min_total_n=min_total_n,
                        unit_ids=unit_ids_arr,
                        group_labels=group_labels_arr,
                        expected_groups=expected_groups,
                        allow_missing_group_level=True,
                    )

    use_positive_detection = scale in _LINEAR_COUNT_SCALES
    norm_info = {k: info[k] for k in ("normalization_method", "normalization_flag", "normalization_detail")}
    rows: list[dict[str, Any]] = []

    for fid in expr_df.index:
        raw_row = raw_df.loc[fid, s_ids].to_numpy(dtype=float)
        c_raw = raw_df.loc[fid, case_ids].to_numpy(dtype=float)
        if use_positive_detection:
            det_c = float(np.mean(np.isfinite(c_raw) & (c_raw > 0)))
            measured = bool(np.any(np.isfinite(raw_row)))
        else:
            det_c = float(np.mean(np.isfinite(c_raw)))
            measured = bool(np.any(np.isfinite(raw_row)))

        if ref_ids:
            r_raw = raw_df.loc[fid, ref_ids].to_numpy(dtype=float)
            det_r = float(np.mean(np.isfinite(r_raw) & (r_raw > 0))) if use_positive_detection else float(np.mean(np.isfinite(r_raw)))
        else:
            det_r = np.nan

        y_vec = expr_df.loc[fid, s_ids].to_numpy(dtype=float)
        row_status = err_reason or "estimable"
        f_stat = np.nan
        f_pval = np.nan
        df1, df2 = 0, 0
        sp_rho, sp_p, sp_div = np.nan, np.nan, False
        hurdle_p = np.nan
        case_mask = np.array([sid in set(case_ids) for sid in s_ids], dtype=bool)
        ref_mask = np.array([sid in set(ref_ids) for sid in s_ids], dtype=bool)

        if norm_bad or has_zero_var or not measured:
            beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
        elif is_low_n_units:
            beta = np.nan if omnibus_only else _compute_descriptive_effect(y_vec, vtype, cdoc, base_cols, case_mask, ref_mask)
            se, pval, z_cal = np.nan, np.nan, np.nan
        elif X is None or fits is None:
            # Per-contrast insufficient_df when covariates exhaust df -> descriptive slope fallback if df < 3
            if err_reason == "insufficient_df_not_estimable":
                row_status = LOW_N_STATUS
                beta = np.nan if omnibus_only else _compute_descriptive_effect(y_vec, vtype, cdoc, base_cols, case_mask, ref_mask)
                se, pval, z_cal = np.nan, np.nan, np.nan
            else:
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
        else:
            fit_row = fits.loc[fid]
            fit_status = str(fit_row["status"])
            if fit_status == LOW_N_STATUS:
                row_status = LOW_N_STATUS
                beta = np.nan if omnibus_only else _compute_descriptive_effect(y_vec, vtype, cdoc, base_cols, case_mask, ref_mask)
                se, pval, z_cal = np.nan, np.nan, np.nan
            elif fit_status != "estimable":
                row_status = fit_status
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
            else:
                f_stat = float(fit_row["f_stat"])
                f_pval = float(fit_row["f_p"])
                df1 = int(fit_row["df1"])
                df2 = int(fit_row["df2"])
                if omnibus_only:
                    row_status = err_reason or "omnibus_only"
                    beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
                else:
                    beta = float(fit_row["beta"])
                    se = float(fit_row["se"])
                    pval = float(fit_row["p"])
                    z_cal = _pvalue_to_calibrated_z(beta, pval)
                if anova_fits is not None and anova_fits.loc[fid, "status"] == "estimable":
                    f_stat = float(anova_fits.loc[fid, "f_stat"])
                    f_pval = float(anova_fits.loc[fid, "f_p"])
                    df1 = int(anova_fits.loc[fid, "df1"])
                    df2 = int(anova_fits.loc[fid, "df2"])
                if vtype == "continuous":
                    sp_rho, sp_p, sp_div = _spearman_sensitivity(base_cols[1], y_vec, beta, pval)
                if ref_ids:
                    n_det_c = int(round(det_c * n_case))
                    n_det_r = int(round(det_r * n_ref))
                    _, hurdle_p = stats.fisher_exact([[n_det_c, n_case - n_det_c], [n_det_r, n_ref - n_det_r]])

        fid_str = str(fid)
        row_covs = covariates if covariates_included is None else covariates_included
        if row_status not in ("estimable", "omnibus_only", LARGE_SHIFT_STATUS) or (
            not np.isfinite(beta) and not (omnibus_only and np.isfinite(f_stat))
        ):
            row_covs = []
        rows.append(
            {
                "contrast_id": cid,
                "model_id": model_id,
                "model_status": row_status,
                "feature_id": fid_str,
                "feature_type": "molecular_or_trait",
                "effect": np.float64(beta),
                "effect_metric": metric_name,
                "std_error": np.float64(se),
                "p_value": np.float64(pval),
                "q_value": np.float64(np.nan),
                "z_stat": np.float64(z_cal),
                "test_name": test_name,
                "n_units_case": np.int32(n_case),
                "n_units_ref": np.int32(n_ref),
                "n_units_total": np.int32(n_total),
                "n_eff": np.float32(n_eff),
                "mean_abundance": np.float32(_finite_mean(y_vec)),
                "fraction_detected_case": np.float32(det_c),
                "fraction_detected_ref": np.float32(det_r),
                "hurdle_p_value": np.float32(hurdle_p),
                "measured": measured,
                "mapped": not fid_str.startswith("UNRESOLVED:") and fid_str not in unmapped_fids,
                "covariates_included": json.dumps(row_covs),
                "covariates_dropped": json.dumps(dropped_covariates or {}, sort_keys=True),
                "omnibus_f_stat": np.float64(f_stat),
                "omnibus_p_value": np.float64(f_pval),
                "omnibus_q_value": np.float64(np.nan),
                "omnibus_df1": np.int32(df1),
                "omnibus_df2": np.int32(df2),
                "spearman_rho": np.float64(sp_rho),
                "spearman_p_value": np.float64(sp_p),
                "spearman_diverges": bool(sp_div),
                "dose_transform": dose_transform_val,
                "cluster_robust_se": bool(cluster_col is not None),
                **norm_info,
            }
        )

    out_df = pd.DataFrame(rows)
    valid_p = out_df["p_value"].notna()
    if valid_p.sum() >= 1:
        _, qvals, _, _ = multipletests(out_df.loc[valid_p, "p_value"].to_numpy(dtype=float), method="fdr_bh")
        out_df.loc[valid_p, "q_value"] = qvals.astype(np.float64)

    valid_fp = out_df["omnibus_p_value"].notna()
    if valid_fp.sum() >= 1:
        _, fqvals, _, _ = multipletests(out_df.loc[valid_fp, "omnibus_p_value"].to_numpy(dtype=float), method="fdr_bh")
        out_df.loc[valid_fp, "omnibus_q_value"] = fqvals.astype(np.float64)

    active_covs = covariates if covariates_included is None else covariates_included
    out_df = _score_extended_signatures(
        out_df,
        expr_df,
        sub_meta,
        cdoc,
        s_ids,
        X,
        err_reason,
        is_low_n_units,
        has_zero_var,
        repo_root,
        active_covs,
        f_test_cols,
        clusters,
        min_total_n,
        case_ids,
        ref_ids,
        X_anova=X_anova,
        anova_f_test_cols=anova_f_test_cols,
        omnibus_only=omnibus_only,
        unit_ids=unit_ids_arr,
        group_labels=group_labels_arr,
        expected_groups=expected_groups,
        time_vals=time_vals_arr,
        allow_missing_group_level=allow_missing_group_level,
    )
    return out_df


def run_extended_contrast_models(
    cdoc: dict[str, Any],
    samples_df: pd.DataFrame,
    non_surv_matrix_df: pd.DataFrame,
    rep_raw_df: pd.DataFrame,
    rep_meta_df: pd.DataFrame,
    scale: str,
    repo_root: Path,
    unmapped_fids: frozenset[str],
    sample_covs_by_cid: dict[str, dict[str, Any]],
) -> tuple[pd.DataFrame, list[str], dict[str, Any]]:
    """Run m0_author / m1_replicate_adjusted / m2_composition_adjusted for continuous, dose_response, time_course, multi_level."""
    from a4b.checker import resolve_contrast_covariates
    from a4b.models import TOTALS_DIFFER_FLAG, _normalize_for_contrast

    cid = cdoc["contrast_id"]
    vtype = cdoc["variable_type"]
    gcol = cdoc["group_column"]
    pcol = resolve_predictor_column(cdoc)
    agg_mode = "sum" if scale == "raw_counts" else "mean"

    # For longitudinal time_course where replicate_unit_id spans multiple timepoints, use (unit, time) observations.
    if vtype == "time_course":
        sub_samples, _, _ = select_contrast_subset(samples_df, cdoc)
        cluster_col, repeated_rep_time = detect_time_course_cluster_col(sub_samples, cdoc, pcol)
    else:
        sub_samples = samples_df
        cluster_col, repeated_rep_time = None, False
    if repeated_rep_time:
        unit_raw_df, unit_meta_df = _aggregate_time_course_units(non_surv_matrix_df, sub_samples, pcol, agg_mode)
    else:
        unit_raw_df, unit_meta_df = rep_raw_df, rep_meta_df

    sub_unit_meta, _, _ = select_contrast_subset(unit_meta_df, cdoc)
    rep_ids = list(sub_unit_meta["sample_id"])

    # Compute low_n at independent unit level so m0_author respects KAN-56 replicate counts too.
    is_low_n_units = False
    if vtype == "multi_level":
        levels, _, _ = resolve_multi_level_spec(sub_unit_meta, cdoc)
        is_low_n_units = any((sub_unit_meta[gcol].astype(str) == lvl).sum() < MIN_REPLICATES_PER_LEVEL for lvl in levels)
    elif vtype == "continuous":
        is_low_n_units = len(sub_unit_meta) < MIN_TOTAL_CONTINUOUS_UNITS
    elif vtype == "dose_response":
        d_vals = parse_strict_numeric(sub_unit_meta[pcol], pcol, non_negative=True).to_numpy(dtype=float)
        _, cnts = _unique_dose_levels(d_vals)
        is_low_n_units = len(sub_unit_meta) < MIN_TOTAL_CONTINUOUS_UNITS or int(cnts.min()) < MIN_REPLICATES_PER_LEVEL
    elif vtype == "time_course":
        if is_two_arm_time_course(cdoc):
            c_mask = sub_unit_meta[gcol].astype(str) == str(cdoc["case_value"])
            r_mask = sub_unit_meta[gcol].astype(str) == str(cdoc["reference_value"])
            if cluster_col is not None:
                n_c = int(sub_unit_meta.loc[c_mask, cluster_col].astype(str).nunique())
                n_r = int(sub_unit_meta.loc[r_mask, cluster_col].astype(str).nunique())
            else:
                n_c = int(c_mask.sum())
                n_r = int(r_mask.sum())
            is_low_n_units = n_c < MIN_REPLICATES_PER_LEVEL or n_r < MIN_REPLICATES_PER_LEVEL or (n_c + n_r) < MIN_TOTAL_CONTINUOUS_UNITS
        else:
            n_indep = int(sub_unit_meta[cluster_col].astype(str).nunique()) if cluster_col is not None else len(sub_unit_meta)
            is_low_n_units = n_indep < MIN_TOTAL_CONTINUOUS_UNITS

    model_flags: list[str] = []
    norm = _contrast_normalization_extended(unit_raw_df, sub_unit_meta, rep_ids, cdoc, scale)
    if norm["normalization_flag"] == TOTALS_DIFFER_FLAG:
        model_flags.append(f"{cid}: {TOTALS_DIFFER_FLAG}, log2(mean column total case / reference) {norm['totals_log2_ratio']:+.3f}")
    rep_expr_df = _normalize_for_contrast(unit_raw_df[rep_ids], scale, norm)

    sample_dropped = sample_covs_by_cid.get(cid, {}).get("dropped", {})
    merged_drops = {**sample_dropped, **(cdoc.get("dropped_covariates") or {})}
    covs, dropped_covs, _ = resolve_contrast_covariates(
        unit_meta_df,
        {**cdoc, "dropped_covariates": merged_drops},
        verify_declared=False,
    )
    cov_summary = {"included": covs, "dropped": dropped_covs}

    m1_df = _run_extended_panel(
        rep_expr_df,
        unit_raw_df,
        unit_meta_df,
        cdoc,
        "m1_replicate_adjusted",
        covs,
        scale,
        repo_root,
        unmapped_fids,
        dropped_covariates=dropped_covs,
        is_low_n_units=is_low_n_units,
        cluster_col=cluster_col,
    )

    author_unit = (cdoc.get("author_model_spec") or {}).get("unit", "replicate")
    if author_unit == "cell" and cdoc.get("unit_of_replication") != "cell":
        model_flags.append(
            f"{cid}: author_model_not_reproduced (author_model_spec.unit='cell'; per-cell model is not run on replicate-level pseudobulk counts)"
        )
        m0_df = m1_df.copy()
        m0_df["model_id"] = "m0_author"
        m0_df["model_status"] = "not_reproduced_per_cell"
        for col in (
            "effect",
            "std_error",
            "p_value",
            "q_value",
            "z_stat",
            "omnibus_f_stat",
            "omnibus_p_value",
            "omnibus_q_value",
            "spearman_rho",
            "spearman_p_value",
        ):
            m0_df[col] = np.float64(np.nan)
        for col in ("n_eff", "mean_abundance", "fraction_detected_case", "fraction_detected_ref", "hurdle_p_value"):
            m0_df[col] = np.float32(np.nan)
        for col in ("omnibus_df1", "omnibus_df2"):
            m0_df[col] = np.int32(0)
        for col in ("n_units_case", "n_units_ref", "n_units_total"):
            m0_df[col] = pd.array([pd.NA] * len(m0_df), dtype="Int32")
        m0_df["measured"] = pd.array([pd.NA] * len(m0_df), dtype="boolean")
        m0_df["spearman_diverges"] = False
        m0_df["cluster_robust_se"] = False
        m0_df["covariates_included"] = json.dumps([])
        m0_df["covariates_dropped"] = json.dumps({}, sort_keys=True)
        for col in (
            "effect_metric",
            "normalization_method",
            "normalization_flag",
            "normalization_detail",
            "test_name",
            "dose_transform",
        ):
            m0_df[col] = None
    elif author_unit == "sample":
        sub_sample_meta, _, _ = select_contrast_subset(samples_df, cdoc)
        sample_ids = list(sub_sample_meta["sample_id"])
        sample_expr_df = _normalize_for_contrast(non_surv_matrix_df[sample_ids], scale, norm)
        sample_cluster = cluster_col
        m0_df = _run_extended_panel(
            sample_expr_df,
            non_surv_matrix_df,
            samples_df,
            cdoc,
            "m0_author",
            [],
            scale,
            repo_root,
            unmapped_fids,
            is_low_n_units=is_low_n_units,
            cluster_col=sample_cluster,
        )
    else:
        m0_df = _run_extended_panel(
            rep_expr_df,
            unit_raw_df,
            unit_meta_df,
            cdoc,
            "m0_author",
            [],
            scale,
            repo_root,
            unmapped_fids,
            is_low_n_units=is_low_n_units,
            cluster_col=cluster_col,
        )

    if vtype == "continuous" and not m1_df.empty:
        n_div = int(m1_df.loc[m1_df["feature_type"] == "molecular_or_trait", "spearman_diverges"].sum())
        if n_div > 0:
            model_flags.append(f"{cid}: spearman_sensitivity_divergence ({n_div} feature(s) diverge between OLS slope and Spearman rho)")

    comp_col = cdoc.get("composition_marker_column")
    if comp_col and comp_col in rep_expr_df.index:
        rep_meta_m2 = unit_meta_df.copy()
        rep_meta_m2["_comp_marker"] = rep_meta_m2["sample_id"].map(rep_expr_df.loc[comp_col]).to_numpy(dtype=float)
        m2_df = _run_extended_panel(
            rep_expr_df,
            unit_raw_df,
            rep_meta_m2,
            cdoc,
            "m2_composition_adjusted",
            [*covs, "_comp_marker"],
            scale,
            repo_root,
            unmapped_fids,
            covariates_included=[*covs, comp_col],
            dropped_covariates=dropped_covs,
            is_low_n_units=is_low_n_units,
            cluster_col=cluster_col,
        )
    elif comp_col and comp_col in unit_meta_df.columns:
        m2_df = _run_extended_panel(
            rep_expr_df,
            unit_raw_df,
            unit_meta_df,
            cdoc,
            "m2_composition_adjusted",
            [*covs, comp_col],
            scale,
            repo_root,
            unmapped_fids,
            dropped_covariates=dropped_covs,
            is_low_n_units=is_low_n_units,
            cluster_col=cluster_col,
        )
    else:
        m2_df = m1_df.copy()
        m2_df["model_id"] = "m2_composition_adjusted"
        m2_df["model_status"] = "not_estimable_no_marker"
        m2_df["covariates_included"] = json.dumps([])
        for col in (
            "effect",
            "std_error",
            "p_value",
            "q_value",
            "z_stat",
            "omnibus_f_stat",
            "omnibus_p_value",
            "omnibus_q_value",
            "spearman_rho",
            "spearman_p_value",
        ):
            m2_df[col] = np.float64(np.nan)
        m2_df["spearman_diverges"] = False

    combined = pd.concat([m0_df, m1_df, m2_df], ignore_index=True)
    return combined, model_flags, cov_summary
