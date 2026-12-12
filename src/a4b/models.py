"""Trusted Stage-2 statistical harness:
- Count normalization chosen by the data (median-of-ratios or library size), recorded per contrast and checked against a second method
- m0 / m1 / m2 linear models with exact residual-df t-tests, calibrated Gaussian z, and Benjamini-Hochberg FDR
- Replicate-level composite signature/concept scoring (accounts for inter-gene correlation; calibrated under null)
"""

from __future__ import annotations

import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import tempfile
from typing import Any
import warnings
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from pydeseq2.preprocessing import deseq2_norm
from scipy import linalg, stats
import statsmodels.api as sm
from statsmodels.duration.hazard_regression import PHReg
from statsmodels.duration.survfunc import SurvfuncRight, survdiff
from statsmodels.tools.sm_exceptions import ConvergenceWarning
import yaml

from a4b._contrast_models import EXTENDED_VARIABLE_TYPES, run_extended_contrast_models
from a4b.checker import (
    SEX_KNOWN,
    UNMAPPED_FEATURES_FILE,
    _parse_numeric_covariate,
    check_dataset_tables,
    hash_tables,
    load_dataset_docs,
    load_dataset_tables,
    parse_dataset_to_tables,
    remove_unmapped_features_csv,
    resolve_contrast_covariates,
    write_unmapped_features_csv,
)
from a4b.registry import Registry, find_repo_root
from a4b.schema_validator import load_and_validate
from a4b.sdk import pseudobulk


LINEAR_COUNT_SCALES = frozenset({"raw_counts", "normalized_counts", "tpm", "cpm"})
LOG2FC_SCALES = frozenset({"raw_counts", "normalized_counts", "tpm", "cpm", "log2_intensity"})
EFFECT_METRICS = frozenset({"log2FC", "mean_difference", "hedges_g"})
MOR_MIN_FEATURES = 1000
MIN_REPLICATES_PER_GROUP = 3
MAX_UNCHANGED_SHIFT_LOG2 = 0.15
DISAGREE_FACTOR = 2.0
NOT_DEFENSIBLE = "not_defensible"
LOW_N_STATUS = "low_n_descriptive"
LARGE_SHIFT_FLAG = "large_one_way_shift"
LARGE_SHIFT_STATUS = "estimable_normalization_uncertain"
TOTALS_DIFFER_FLAG = "totals_differ_between_arms"


def _size_factors(counts: pd.DataFrame, method: str) -> pd.Series:
    if method == "median_of_ratios":
        clean = counts.loc[counts.notna().all(axis=1)] if counts.isna().any().any() else counts
        _, sf = deseq2_norm(clean.T)
        return pd.Series(sf, index=counts.columns, dtype=float)
    lib_sizes = counts.sum(axis=0)
    return lib_sizes / stats.gmean(lib_sizes)


def _normalize_counts(counts: pd.DataFrame, method: str) -> pd.DataFrame:
    return np.log2(counts.divide(_size_factors(counts, method), axis=1) + 1.0)


def _count_methods(counts: pd.DataFrame) -> tuple[str, str | None, str]:
    """Return (primary method, second method for comparison, reason) for a raw-count matrix."""
    lib_sizes = counts.sum(axis=0)
    n_zero_lib = int((lib_sizes <= 0).sum())
    if counts.shape[0] < 2 or n_zero_lib:
        return NOT_DEFENSIBLE, None, f"{counts.shape[0]} features, {n_zero_lib} samples with zero total count"
    n_pos = int((counts > 0).all(axis=1).sum())
    if n_pos >= MOR_MIN_FEATURES:
        return "median_of_ratios", "library_size", f"{n_pos} features non-zero in every sample"
    alt = "median_of_ratios" if n_pos >= 1 else None
    return "library_size", alt, f"{n_pos} features non-zero in every sample (< {MOR_MIN_FEATURES}): too few to test the median-of-ratios assumption"


def _status_info(method: str, flag: str, detail: str, status: str | None = None) -> dict[str, Any]:
    return {"normalization_method": method, "normalization_flag": flag, "normalization_detail": detail, "status": status}


NOT_RECORDED = _status_info("not_recorded", "not_compared", "matrix was not normalised for a contrast")


def _group_str(meta: pd.DataFrame, group_col: str) -> pd.Series:
    return meta[group_col].where(meta[group_col].notna(), "").astype(str)


def _normalized_counts_info(raw_df: pd.DataFrame, meta: pd.DataFrame, group_col: str, case_val: str, ref_val: str) -> dict[str, Any]:
    """Method for counts the depositor already normalised: log2(x+1) as supplied, plus the case-versus-reference
    ratio of mean column totals. Only case and reference samples enter the ratio, and only features finite in all
    of them. The ratio is computed on the matrix passed in (the replicate-level one). No second model is fitted."""
    g_str = _group_str(meta, group_col)
    case_ids = list(meta.loc[g_str == str(case_val), "sample_id"])
    ref_ids = list(meta.loc[g_str == str(ref_val), "sample_id"])
    arms = raw_df[case_ids + ref_ids]
    complete = arms.loc[np.isfinite(arms.to_numpy(dtype=float)).all(axis=1)]
    n_left_out = len(arms) - len(complete)
    if complete.empty:
        raise ValueError("normalized_counts: no feature is finite in every case and reference sample")
    sample_totals = complete.sum(axis=0)
    bad_samples = [str(sid) for sid, tot in sample_totals.items() if not (tot > 0)]
    if bad_samples:
        raise ValueError(
            f"normalized_counts: sample total over complete features is not positive for samples: {bad_samples}"
        )
    case_total = sample_totals[case_ids].mean()
    ref_total = sample_totals[ref_ids].mean()
    if not (case_total > 0 and ref_total > 0):
        raise ValueError(f"normalized_counts: mean column total is not positive (case {case_total}, reference {ref_total})")
    shift = float(np.log2(case_total / ref_total))
    detail = (
        f"declared scale normalized_counts: values used as supplied, already normalised by the depositor. Column totals "
        f"(mean of replicate-level values, over {len(complete)} features finite in every case and reference sample, {n_left_out} left out) "
        f"differ between the arms by {shift:+.3f} log2"
    )
    if abs(shift) > MAX_UNCHANGED_SHIFT_LOG2:
        detail += (
            f" (limit {MAX_UNCHANGED_SHIFT_LOG2}). If the table were instead scaled to equal totals, every effect would shift by about "
            f"{-shift:+.3f} log2; which is right depends on whether most features are unchanged between the arms."
        )
        info = _status_info("log2p1_declared_normalized_counts", TOTALS_DIFFER_FLAG, detail)
    else:
        info = _status_info("log2p1_declared_normalized_counts", "not_compared", detail + ".")
    info["totals_log2_ratio"] = shift
    return info


def _contrast_normalization(
    raw_df: pd.DataFrame, meta: pd.DataFrame, group_col: str, case_val: str, ref_val: str, declared_scale: str
) -> dict[str, Any]:
    """Choose the normalization once per contrast and return it as the normalization columns plus ``status``.

    "In the contrast" means the samples whose ``group_col`` is the case or the reference value. Samples of other
    arms are never used, not even for size factors. Covariates are columns on those same samples and add none; a
    shared control group is the reference arm and is therefore in. The choice is made once, on the replicate-level
    (pseudobulk) matrix of those samples with the unadjusted case-versus-reference comparison, because the
    replicate is the unit m1 and m2 test and the composition shift belongs to the case-reference difference, not
    to a covariate set. The chosen method is then applied to every model of the contrast (m0 at sample or
    replicate level, m1, m2), so m0 and m1 compare like with like.

    Rule for ``raw_counts`` (other scales: tpm/cpm/normalized_counts get log2(x+1), anything else is used as declared, nothing compared):

    1. Not defensible when the matrix has fewer than 2 features or any sample in the contrast has a zero total count. A single
       self-normalised feature has an effect of exactly 0 by construction, and a zero size factor has no
       meaning. Effects are then emitted as NaN with model_status ``not_estimable_no_defensible_normalization``.
    2. Median-of-ratios (DESeq2) when at least ``MOR_MIN_FEATURES`` = 1000 features are non-zero in every sample,
       with library size as the second method. It assumes most features are unchanged; a curated panel of a few
       dozen or hundred features is usually chosen because its members respond, and below about 1000 features the
       per-contrast check in step 4 is too noisy to tell (null simulations with 1000 genes and 3 replicates per
       group put the densest effect within +/-0.06 log2 of zero).
    3. Library size otherwise, with median-of-ratios as the second method when any feature is non-zero in every
       sample. Library size assumes total output is unchanged, so it is biased by log2(total_case / total_ref);
       the comparison in step 5 shows the size of that bias.
       Library-size factors are scaled to geometric mean 1 (not CPM) so that both methods share the same
       pseudocount and differ only in their size factors.
       Falling back to library-size normalization below 1,000 shared non-zero features is a deliberate departure
       from DESeq2's iterative poscounts fallback: small or sparse curated panels violate the unchanged-bulk
       assumption and make per-contrast mode checks unreliable, whereas iterative poscounts would continue
       absorbing a shared panel shift into the size factors.
    4. When median-of-ratios is primary: the "most features unchanged" assumption is tested on the
       fitted effects. If it holds, the densest point of the per-feature effect distribution (Gaussian KDE mode,
       over features non-zero in every sample of the contrast, so unexpressed rows fitted as exactly 0 cannot
       mask a shift) is the unchanged cluster and sits at 0. A mode further than ``MAX_UNCHANGED_SHIFT_LOG2`` = 0.15 log2 from 0
       means unchanged features carry a bias of that size. Fall back to library size if its mode is within
       0.15. The 0.15 is 2.5x the largest null mode seen in simulation.
       If neither is within 0.15, effects are still emitted, under the method whose mode is closer to 0, with
       normalization_flag ``large_one_way_shift``, model_status ``estimable_normalization_uncertain`` and both
       modes in normalization_detail. Such a shift is often real biology (a master regulator knocked out, a strong
       drug), so it is shown rather than censored. What a reader can conclude from a flagged contrast: the
       ranking of features and the direction of the strongest effects. What a reader cannot conclude: every
       effect is biased toward the direction that re-centres the bulk (by roughly the reported mode), so a
       one-way change is understated and unchanged features appear to move the other way; their p-values are
       inflated, so q < 0.05 calls among weak effects are not trustworthy. Absolute effect sizes need a
       declared reference (spike-ins or reference features), which this rule does not have.
    5. The second method is fitted too. The contrast is flagged ``methods_disagree`` when any
       feature significant under either method (BH q < 0.05) differs between methods by at least 0.15 log2 and
       either changes sign or changes magnitude by ``DISAGREE_FACTOR`` = 2x or more. 2x is the cutoff
       ``classify_model_comparison`` uses for "magnitude_attenuated"; the 0.15 floor keeps tiny but significant
       effects from flagging a contrast whose methods agree to within 11%.
    """
    if declared_scale in {"tpm", "cpm"}:
        return _status_info(f"log2p1_declared_{declared_scale}", "not_compared", f"declared scale {declared_scale} is already depth-normalised")
    if declared_scale == "normalized_counts":
        return _normalized_counts_info(raw_df, meta, group_col, case_val, ref_val)
    if declared_scale != "raw_counts":
        return _status_info("declared_scale_unchanged", "not_compared", f"declared scale {declared_scale} is used as supplied")

    g_str = _group_str(meta, group_col)
    sub_meta = meta[g_str.isin([str(case_val), str(ref_val)])]
    s_ids = list(sub_meta["sample_id"])
    counts = raw_df[s_ids]
    method, alt, reason = _count_methods(counts)
    if method == NOT_DEFENSIBLE:
        return _status_info(NOT_DEFENSIBLE, "no_defensible_method", reason, "not_estimable_no_defensible_normalization")
    if alt is None:
        return _status_info(method, "not_compared", reason)
    sub_g = _group_str(sub_meta, group_col)
    X = np.column_stack([np.ones(len(s_ids)), (sub_g == str(case_val)).to_numpy(dtype=float)])
    fits = {m: _fit_all_features(_normalize_counts(counts, m), s_ids, X) for m in (method, alt)}
    if fits[method]["beta"].notna().sum() < 2:
        return _status_info(method, "not_compared", f"{reason}; fewer than 2 estimable features")

    detail = [reason]
    n_dis, n_sig, offset = _method_disagreement(fits[method], fits[alt])
    large_shift = False
    if method == "median_of_ratios":
        expressed = (counts > 0).all(axis=1)
        shifts = {m: _densest_effect(f["beta"][expressed]) for m, f in fits.items()}
        detail.append("densest effect " + ", ".join(f"{m} {s:+.3f}" for m, s in shifts.items()) + f" log2 (limit {MAX_UNCHANGED_SHIFT_LOG2})")
        usable = [m for m in (method, alt) if abs(shifts[m]) <= MAX_UNCHANGED_SHIFT_LOG2]
        chosen = usable[0] if usable else min((method, alt), key=lambda m: abs(shifts[m]))
        if not usable:
            large_shift = True
            detail.append(f"large one-way shift: no method centres the bulk; effects shown under {chosen}, biased by about {shifts[chosen]:+.3f} log2")
        if chosen != method:
            if usable:
                detail.append(f"fell back from {method}")
            method, alt = alt, method
            offset = -offset
    detail.append(f"{n_dis} of {n_sig} q<0.05 features differ in sign or by >={DISAGREE_FACTOR:g}x under {alt}; median offset {offset:+.3f} log2")
    if large_shift:
        return _status_info(method, LARGE_SHIFT_FLAG, "; ".join(detail), LARGE_SHIFT_STATUS)
    return _status_info(method, "methods_disagree" if n_dis else "methods_agree", "; ".join(detail))


def _normalize_for_contrast(mat_df: pd.DataFrame, declared_scale: str, info: dict[str, Any]) -> pd.DataFrame:
    """Normalise one matrix of the contrast's samples (sample or replicate level) with the contrast's method.

    The method is carried in ``.attrs["normalization"]`` for ``_run_panel_model``. If the method cannot be applied
    at this level (a zero-total sample, or no feature non-zero in every sample for median-of-ratios), this matrix
    is not defensible and says so, rather than switching to another method.
    """
    method = info["normalization_method"]
    if method == "median_of_ratios" or method == "library_size":
        lib_sizes = mat_df.sum(axis=0)
        n_pos = int((mat_df > 0).all(axis=1).sum())
        problem = None
        if (lib_sizes <= 0).any():
            problem = f"{int((lib_sizes <= 0).sum())} samples with zero total count at this level"
        elif method == "median_of_ratios" and n_pos == 0:
            problem = "no feature non-zero in every sample at this level"
        if problem:
            info = _status_info(NOT_DEFENSIBLE, "no_defensible_method", f"{method} was chosen for the contrast, but {problem}", "not_estimable_no_defensible_normalization")
            out = pd.DataFrame(np.nan, index=mat_df.index, columns=mat_df.columns)
        else:
            out = _normalize_counts(mat_df, method)
    elif method == NOT_DEFENSIBLE:
        out = pd.DataFrame(np.nan, index=mat_df.index, columns=mat_df.columns)
    elif method.startswith("log2p1_declared_"):
        out = np.log2(mat_df + 1.0)
    else:
        out = mat_df.copy()
    out.attrs["normalization"] = info
    return out


def _contrast_effect_metric(scale: str, cdoc: dict[str, Any]) -> str:
    """Resolve the contrast's effect_metric from declared_scale and author_model_spec."""
    author_spec = cdoc.get("author_model_spec") or {}
    requested = author_spec.get("effect_metric")
    if scale in LOG2FC_SCALES:
        if requested is not None and requested != "log2FC":
            raise ValueError(
                f"Contrast '{cdoc['contrast_id']}': author_model_spec.effect_metric={requested!r} "
                f"is incompatible with declared_scale={scale!r} (expected 'log2FC')"
            )
        return "log2FC"
    if requested is None:
        return "mean_difference"
    if requested not in {"mean_difference", "hedges_g"}:
        raise ValueError(
            f"Contrast '{cdoc['contrast_id']}': unsupported author_model_spec.effect_metric={requested!r} "
            f"for declared_scale={scale!r} (expected 'mean_difference' or 'hedges_g')"
        )
    return str(requested)


def _fit_all_features(
    expr_df: pd.DataFrame, s_ids: list[str], X: np.ndarray, metric_name: str = "log2FC"
) -> pd.DataFrame:
    """Same result as ``_fit_feature_ols`` / ``_fit_feature_hedges_g`` per feature; complete features run in one batch."""
    Y = expr_df.loc[:, s_ids].to_numpy(dtype=float)
    out = np.full((Y.shape[0], 3), np.nan)
    n, k = X.shape
    batch = np.isfinite(Y).all(axis=1) if (np.isfinite(X).all() and n > k + 1) else np.zeros(Y.shape[0], dtype=bool)
    if batch.any():
        q_mat, r_mat = np.linalg.qr(X)
        Yb = Y[batch].T
        coef = linalg.solve_triangular(r_mat, q_mat.T @ Yb)
        var_factor = float((linalg.solve_triangular(r_mat, np.eye(k))[1] ** 2).sum())
        df_resid = n - k
        rss = ((Yb - X @ coef) ** 2).sum(axis=0)
        se_ols = np.sqrt(rss / df_resid * var_factor)
        is_const = np.std(Yb, axis=0) < 1e-12
        with np.errstate(divide="ignore", invalid="ignore"):
            zero_resid_zero_eff = (~is_const) & (se_ols < 1e-12) & (np.abs(coef[1]) < 1e-12)
            t_stat = np.where(zero_resid_zero_eff, 0.0, coef[1] / se_ols)
            pval = 2.0 * stats.t.sf(np.abs(t_stat), df_resid)
        if metric_name == "hedges_g":
            is_case = X[:, 1] > 0.5
            y1 = Yb[is_case]
            y2 = Yb[~is_case]
            df = n - 2
            sigma = np.sqrt((((y1 - y1.mean(axis=0)) ** 2).sum(axis=0) + ((y2 - y2.mean(axis=0)) ** 2).sum(axis=0)) / df)
            zero_sigma = (~is_const) & (sigma < 1e-12)
            j_corr = 1.0 - 3.0 / (4.0 * df - 1.0)
            n_denom = n
            with np.errstate(divide="ignore", invalid="ignore"):
                d = np.where(zero_resid_zero_eff, 0.0, coef[1] / sigma)
                g = j_corr * d
                se = np.where(
                    zero_resid_zero_eff,
                    0.0,
                    j_corr * np.sqrt((se_ols / sigma) ** 2 + (d ** 2) / (2.0 * n_denom)),
                )
            res = np.column_stack([g, se, pval])
            res[zero_sigma] = [np.nan, np.nan, np.nan]
            res[is_const] = [0.0, np.nan, 1.0]
        else:
            beta_ols = np.where(zero_resid_zero_eff, 0.0, coef[1])
            se_out = np.where(zero_resid_zero_eff, 0.0, se_ols)
            res = np.column_stack([beta_ols, se_out, pval])
            res[is_const] = [0.0, np.nan, 1.0]
        out[batch] = res
    row_fitter = _fit_feature_hedges_g if metric_name == "hedges_g" else _fit_feature_ols
    for i in np.flatnonzero(~batch):
        out[i] = row_fitter(Y[i], X)
    return pd.DataFrame(out, index=expr_df.index, columns=["beta", "se", "p"])


def _densest_effect(beta: pd.Series) -> float:
    """KDE mode of the finite effects. Effects that all agree within 1e-9 log2 (no differential signal, e.g. arms
    that differ only by depth) are a point mass, whose mode is that common value; a KDE cannot be fitted to it."""
    vals = beta.to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    if np.ptp(vals) <= 1e-9:
        return float(np.median(vals))
    grid = np.linspace(np.percentile(vals, 1), np.percentile(vals, 99), 2001)
    return float(grid[np.argmax(stats.gaussian_kde(vals)(grid))])


def _bh(p: pd.Series) -> pd.Series:
    q = pd.Series(np.nan, index=p.index, dtype=float)
    vals = p.to_numpy(dtype=float)
    ok = np.isfinite(vals)
    if ok.any():
        q.iloc[ok] = stats.false_discovery_control(vals[ok], method="bh")
    return q


def _method_disagreement(primary: pd.DataFrame, alt: pd.DataFrame) -> tuple[int, int, float]:
    a, b = primary["beta"], alt["beta"]
    sig = (_bh(primary["p"]) < 0.05) | (_bh(alt["p"]) < 0.05)
    big = np.maximum(a.abs(), b.abs())
    small = np.minimum(a.abs(), b.abs())
    differs = ((np.sign(a) != np.sign(b)) | (small * DISAGREE_FACTOR <= big)) & ((a - b).abs() >= MAX_UNCHANGED_SHIFT_LOG2)
    return int((sig & differs).sum()), int(sig.sum()), float(np.nanmedian(a - b))


def _select_normalization(
    expr_df: pd.DataFrame, s_ids: list[str], X: np.ndarray | None, metric_name: str = "log2FC"
) -> tuple[pd.DataFrame | None, dict[str, Any]]:
    """Fit with the contrast's normalization; fits are None when the design or the normalization is not usable."""
    info = expr_df.attrs.get("normalization", NOT_RECORDED)
    if X is None or info["normalization_method"] == NOT_DEFENSIBLE:
        return None, info
    return _fit_all_features(expr_df, s_ids, X, metric_name=metric_name), info


def _finite_mean(vals: np.ndarray) -> float:
    finite = vals[np.isfinite(vals)]
    return float(finite.mean()) if finite.size else np.nan


def _descriptive_diff(case_vals: np.ndarray, ref_vals: np.ndarray) -> float:
    """Return mean(case) - mean(ref) over finite values, or NaN if either arm has none."""
    c_mean = _finite_mean(case_vals)
    r_mean = _finite_mean(ref_vals)
    if np.isfinite(c_mean) and np.isfinite(r_mean):
        return float(c_mean - r_mean)
    return np.nan


def _pvalue_to_calibrated_z(beta: float, pval: float) -> float:
    """Convert exact two-sided t-test p-value into a tail-calibrated standard normal z-score."""
    if not (np.isfinite(beta) and np.isfinite(pval)):
        return np.nan
    p_clipped = float(np.clip(pval, 1e-300, 1.0))
    if p_clipped >= 1.0:
        return 0.0
    sign = 1.0 if beta >= 0 else -1.0
    return float(sign * stats.norm.isf(p_clipped / 2.0))


def _fit_feature_ols(y: np.ndarray, X: np.ndarray) -> tuple[float, float, float]:
    """Fit OLS on finite values and return (beta_group, se_group, exact_t_pvalue) for column 1."""
    mask = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
    if mask.sum() <= X.shape[1] + 1:
        return np.nan, np.nan, np.nan
    ym = y[mask]
    Xm = X[mask]
    if np.linalg.matrix_rank(Xm) < Xm.shape[1]:
        return np.nan, np.nan, np.nan
    if np.nanstd(ym) < 1e-12:
        return 0.0, np.nan, 1.0
    res = sm.OLS(ym, Xm).fit()
    if float(res.bse[1]) < 1e-12 and abs(float(res.params[1])) < 1e-12:
        return 0.0, 0.0, 1.0
    return float(res.params[1]), float(res.bse[1]), float(res.pvalues[1])


def _pooled_group_sd(y1: np.ndarray, y2: np.ndarray) -> float:
    """Return unadjusted pooled within-group SD across two arms."""
    df = len(y1) + len(y2) - 2
    ss1 = float(np.sum((y1 - np.mean(y1)) ** 2))
    ss2 = float(np.sum((y2 - np.mean(y2)) ** 2))
    return float(np.sqrt((ss1 + ss2) / df))


def _feature_non_estimable_status(y: np.ndarray, X: np.ndarray, metric_name: str) -> str:
    """Explain why a measured feature returned NaN when contrast design and normalization are valid."""
    mask = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
    if mask.sum() <= X.shape[1] + 1:
        return "insufficient_df_not_estimable"
    Xm = X[mask]
    if np.linalg.matrix_rank(Xm) < Xm.shape[1]:
        return "collinear_not_estimable"
    if metric_name == "hedges_g":
        return "not_estimable_zero_variance"
    return "not_estimable"


def _fit_feature_hedges_g(y: np.ndarray, X: np.ndarray) -> tuple[float, float, float]:
    """Compute small-sample-corrected Hedges' g, SE(g), and two-sided t-test p-value for column 1."""
    mask = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
    if mask.sum() <= X.shape[1] + 1:
        return np.nan, np.nan, np.nan
    ym = y[mask]
    Xm = X[mask]
    if np.linalg.matrix_rank(Xm) < Xm.shape[1]:
        return np.nan, np.nan, np.nan
    if np.nanstd(ym) < 1e-12:
        return 0.0, np.nan, 1.0
    if Xm.shape[1] == 2:
        is_case = Xm[:, 1] > 0.5
        y1 = ym[is_case]
        y2 = ym[~is_case]
        n1, n2 = len(y1), len(y2)
        df = n1 + n2 - 2
        ss1 = float(np.sum((y1 - np.mean(y1)) ** 2))
        ss2 = float(np.sum((y2 - np.mean(y2)) ** 2))
        sigma = float(np.sqrt((ss1 + ss2) / df))
        if sigma < 1e-12:
            return np.nan, np.nan, np.nan
        d = float(np.mean(y1) - np.mean(y2)) / sigma
        var_factor = (n1 + n2) / (n1 * n2)
        n_denom = n1 + n2
        se_ols = sigma * float(np.sqrt(var_factor))
        pval = float(2.0 * stats.t.sf(abs(float(np.mean(y1) - np.mean(y2)) / se_ols), df))
    else:
        is_case = Xm[:, 1] > 0.5
        df = len(ym) - 2
        sigma = _pooled_group_sd(ym[is_case], ym[~is_case])
        if sigma < 1e-12:
            return np.nan, np.nan, np.nan
        res = sm.OLS(ym, Xm).fit()
        if float(res.bse[1]) < 1e-12 and abs(float(res.params[1])) < 1e-12:
            return 0.0, 0.0, 1.0
        d = float(res.params[1]) / sigma
        var_factor = (float(res.bse[1]) / sigma) ** 2
        n_denom = len(ym)
        pval = float(res.pvalues[1])
    j_corr = 1.0 - 3.0 / (4.0 * df - 1.0)
    g = j_corr * d
    se_g = j_corr * float(np.sqrt(var_factor + (d ** 2) / (2.0 * n_denom)))
    return float(g), float(se_g), float(pval)


def _build_design_matrix(meta: pd.DataFrame, group_col: str, case_val: str, covariates: list[str]) -> tuple[np.ndarray | None, str | None]:
    df = pd.DataFrame({"intercept": 1.0, "is_case": (_group_str(meta, group_col) == str(case_val)).astype(float)}, index=meta.index)
    for cov in covariates:
        if cov not in meta.columns:
            return None, f"missing_covariate:{cov}"
        series = meta[cov]
        if cov == "depth":
            vals = _parse_numeric_covariate(series, "depth")
            if vals.nunique(dropna=True) > 1:
                df[cov] = vals
        elif cov in ("batch", "sex") or not pd.api.types.is_numeric_dtype(series):
            valid = series.isin(SEX_KNOWN) if cov == "sex" else (series.notna() & (series.astype(str).str.strip() != ""))
            levels = sorted(series.loc[valid].astype(str).str.strip().unique())
            if len(levels) > 1:
                cleaned = series.astype(str).str.strip()
                for lvl in levels[1:]:
                    col = pd.Series(np.nan, index=meta.index, dtype=float)
                    col.loc[valid] = (cleaned.loc[valid] == lvl).astype(float)
                    df[f"{cov}_{lvl}"] = col
        else:
            if series.nunique(dropna=True) > 1:
                df[cov] = series.astype(float)
    X = df.to_numpy(dtype=float)
    finite_rows = np.all(np.isfinite(X), axis=1)
    if finite_rows.sum() <= X.shape[1] + 1:
        return None, "insufficient_df_not_estimable"
    X_check = X[finite_rows].copy()
    for j in range(1, X_check.shape[1]):
        col_std = float(np.std(X_check[:, j]))
        if col_std > 0:
            X_check[:, j] = (X_check[:, j] - float(np.mean(X_check[:, j]))) / col_std
    if np.linalg.matrix_rank(X_check) < X_check.shape[1]:
        return None, "collinear_not_estimable"
    return X, None


def _run_panel_model(
    expr_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    meta: pd.DataFrame,
    contrast_id: str,
    model_id: str,
    group_col: str,
    case_val: str,
    ref_val: str,
    covariates: list[str],
    metric_name: str,
    repo_root: Path,
    unmapped_fids: frozenset[str] | set[str] = frozenset(),
    *,
    covariates_included: list[str] | None = None,
    dropped_covariates: dict[str, str] | None = None,
    declared_scale: str | None = None,
) -> pd.DataFrame:
    if metric_name not in EFFECT_METRICS:
        raise ValueError(f"Unsupported effect_metric {metric_name!r}; expected one of {sorted(EFFECT_METRICS)}")

    g_str = _group_str(meta, group_col)
    sub_meta = meta[g_str.isin([str(case_val), str(ref_val)])].copy().reset_index(drop=True)
    sub_g = _group_str(sub_meta, group_col)
    s_ids = list(sub_meta["sample_id"])
    case_ids = list(sub_meta.loc[sub_g == str(case_val), "sample_id"])
    ref_ids = list(sub_meta.loc[sub_g == str(ref_val), "sample_id"])
    n_case = len(case_ids)
    n_ref = len(ref_ids)
    n_eff = (4.0 * n_case * n_ref) / max(n_case + n_ref, 1)

    if "replicate_unit_id" in sub_meta.columns:
        rep_n_case = int(sub_meta.loc[sub_g == str(case_val), "replicate_unit_id"].nunique())
        rep_n_ref = int(sub_meta.loc[sub_g == str(ref_val), "replicate_unit_id"].nunique())
    else:
        rep_n_case = n_case
        rep_n_ref = n_ref
    is_low_n = rep_n_case < MIN_REPLICATES_PER_GROUP or rep_n_ref < MIN_REPLICATES_PER_GROUP

    if is_low_n:
        info = expr_df.attrs.get("normalization", NOT_RECORDED)
        X = None
        fits = None
        err_reason = info["status"] if info["normalization_method"] == NOT_DEFENSIBLE else LOW_N_STATUS
    else:
        X, err_reason = _build_design_matrix(sub_meta, group_col, case_val, covariates)
        fits, info = _select_normalization(expr_df, s_ids, X, metric_name=metric_name)
        if fits is None and X is not None:
            X, err_reason = None, info["status"]
        elif err_reason is None:
            err_reason = info["status"]
    row_metric = "mean_difference" if (is_low_n and err_reason == LOW_N_STATUS and metric_name == "hedges_g") else metric_name
    norm_info = {k: info[k] for k in ("normalization_method", "normalization_flag", "normalization_detail")}
    use_positive_detection = (
        declared_scale in LINEAR_COUNT_SCALES
        if declared_scale is not None
        else (metric_name == "log2FC" and info.get("normalization_method") != "declared_scale_unchanged")
    )
    if "replicate_unit_id" in sub_meta.columns:
        case_units = sub_meta.loc[sub_g == str(case_val), "replicate_unit_id"].to_numpy()
        ref_units = sub_meta.loc[sub_g == str(ref_val), "replicate_unit_id"].to_numpy()
    else:
        case_units = None
        ref_units = None
    rows: list[dict[str, Any]] = []

    for fid in expr_df.index:
        raw_row = raw_df.loc[fid, s_ids].to_numpy(dtype=float)
        c_raw = raw_df.loc[fid, case_ids].to_numpy(dtype=float)
        r_raw = raw_df.loc[fid, ref_ids].to_numpy(dtype=float)

        if use_positive_detection:
            det_c = float(np.mean(np.isfinite(c_raw) & (c_raw > 0)))
            det_r = float(np.mean(np.isfinite(r_raw) & (r_raw > 0)))
            measured = bool(np.any(np.isfinite(raw_row)))
        else:
            det_c = float(np.mean(np.isfinite(c_raw)))
            det_r = float(np.mean(np.isfinite(r_raw)))
            measured = bool((det_c + det_r) > 0)

        row_status = err_reason or "estimable"
        feature_low_n = False
        if is_low_n:
            hurdle_p = np.nan
            if not measured or err_reason != LOW_N_STATUS:
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
            else:
                beta = _descriptive_diff(
                    expr_df.loc[fid, case_ids].to_numpy(dtype=float),
                    expr_df.loc[fid, ref_ids].to_numpy(dtype=float),
                )
                se, pval, z_cal = np.nan, np.nan, np.nan
        else:
            n_det_c = int(round(det_c * n_case))
            n_det_r = int(round(det_r * n_ref))
            _, hurdle_p = stats.fisher_exact([[n_det_c, n_case - n_det_c], [n_det_r, n_ref - n_det_r]])

            if X is None or not measured:
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
            else:
                c_expr = expr_df.loc[fid, case_ids].to_numpy(dtype=float)
                r_expr = expr_df.loc[fid, ref_ids].to_numpy(dtype=float)
                c_fin = np.isfinite(c_expr)
                r_fin = np.isfinite(r_expr)
                n_fin_case = len(set(case_units[c_fin])) if case_units is not None else int(c_fin.sum())
                n_fin_ref = len(set(ref_units[r_fin])) if ref_units is not None else int(r_fin.sum())
                if (
                    err_reason is None
                    and metric_name != "hedges_g"
                    and n_fin_case >= 1
                    and n_fin_ref >= 1
                    and (n_fin_case < MIN_REPLICATES_PER_GROUP or n_fin_ref < MIN_REPLICATES_PER_GROUP)
                ):
                    feature_low_n = True
                    row_status = LOW_N_STATUS
                    beta = _descriptive_diff(c_expr, r_expr)
                    se, pval, z_cal = np.nan, np.nan, np.nan
                else:
                    beta, se, pval = fits.loc[fid, ["beta", "se", "p"]].to_numpy(dtype=float)
                    z_cal = _pvalue_to_calibrated_z(beta, pval)
                    if err_reason is None and not np.isfinite(beta):
                        row_status = _feature_non_estimable_status(
                            expr_df.loc[fid, s_ids].to_numpy(dtype=float), X, row_metric
                        )

        fid_str = str(fid)
        rows.append(
            {
                "contrast_id": contrast_id,
                "model_id": model_id,
                "model_status": row_status,
                "feature_id": fid_str,
                "feature_type": "molecular_or_trait",
                "effect": np.float32(beta),
                "effect_metric": row_metric,
                "std_error": np.float32(se),
                "p_value": np.float32(pval),
                "q_value": np.float32(np.nan),
                "z_stat": np.float32(z_cal),
                "n_units_case": np.int32(n_case),
                "n_units_ref": np.int32(n_ref),
                "n_eff": np.float32(n_eff),
                "mean_abundance": np.float32(_finite_mean(expr_df.loc[fid, s_ids].to_numpy(dtype=float))),
                "fraction_detected_case": np.float32(det_c),
                "fraction_detected_ref": np.float32(det_r),
                "hurdle_p_value": np.float32(hurdle_p),
                "measured": measured,
                "mapped": not fid_str.startswith("UNRESOLVED:") and fid_str not in unmapped_fids,
                "covariates_included": json.dumps(covariates if covariates_included is None else covariates_included),
                "covariates_dropped": json.dumps(dropped_covariates or {}, sort_keys=True),
                **norm_info,
            }
        )
        if is_low_n or feature_low_n or X is None or not measured or not np.isfinite(beta):
            rows[-1]["covariates_included"] = json.dumps([])

    out_df = pd.DataFrame(rows)

    # Benjamini-Hochberg FDR across all measured molecular/trait features in this contrast & model
    out_df["q_value"] = _bh(out_df["p_value"]).astype(np.float32)

    # Replicate-level signature & concept scoring (preserves inter-gene correlation across replicates!)
    active_covs = covariates if covariates_included is None else covariates_included
    out_df = _score_signatures_replicate_level(
        out_df, expr_df, s_ids, case_ids, is_low_n, X, err_reason, repo_root, active_covs, row_metric
    )
    return out_df


def _score_signatures_replicate_level(
    obs_df: pd.DataFrame,
    expr_df: pd.DataFrame,
    s_ids: list[str],
    case_ids: list[str],
    is_low_n: bool,
    X: np.ndarray | None,
    err_reason: str | None,
    repo_root: Path,
    active_covs: list[str] | None = None,
    metric_name: str = "log2FC",
) -> pd.DataFrame:
    """Fit the linear model directly on each replicate's composite signature score.
    Unlike naive per-gene Stouffer z-aggregation, testing the sample-level composite score
    automatically accounts for inter-gene covariance across replicates and achieves exact Type I error.
    """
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

    extra_rows: list[dict[str, Any]] = []
    template = obs_df.iloc[0].to_dict()
    case_set = set(case_ids)
    case_mask = np.array([sid in case_set for sid in s_ids], dtype=bool)

    for sig in sigs:
        members = sig.get("members", [])
        present = [m for m in members if m["feature_id"] in expr_df.index]
        if len(present) / max(len(members), 1) < 0.5:
            continue

        mat = expr_df.loc[[m["feature_id"] for m in present], s_ids].to_numpy(dtype=float)
        weights = np.array([float(m["weight"]) for m in present], dtype=float)

        # Weighted mean expression per replicate on the log2 scale -> preserves log2FC units & inter-gene covariance!
        composite_score = np.sum(mat * weights[:, None], axis=0) / np.sum(np.abs(weights))

        sig_status = err_reason or "estimable"
        if is_low_n:
            if err_reason == LOW_N_STATUS:
                beta = _descriptive_diff(composite_score[case_mask], composite_score[~case_mask])
            else:
                beta = np.nan
            se, pval, z_cal = np.nan, np.nan, np.nan
        elif X is None:
            beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
        else:
            sig_fitter = _fit_feature_hedges_g if metric_name == "hedges_g" else _fit_feature_ols
            beta, se, pval = sig_fitter(composite_score, X)
            z_cal = _pvalue_to_calibrated_z(beta, pval)
            if err_reason is None and not np.isfinite(beta):
                sig_status = _feature_non_estimable_status(composite_score, X, metric_name)

        targets = [("signature", sig["signature_id"])]
        for def_id in sig_to_defs.get(sig["signature_id"], []):
            targets.append(("operational_definition", def_id))

        for ftype, fid in targets:
            row = dict(template)
            sig_covs = [] if (is_low_n or X is None or not np.isfinite(beta)) else (active_covs or [])
            row.update(
                {
                    "model_status": sig_status,
                    "feature_id": fid,
                    "feature_type": ftype,
                    "effect": np.float32(beta),
                    "effect_metric": metric_name,
                    "std_error": np.float32(se),
                    "p_value": np.float32(pval),
                    "q_value": np.float32(np.nan) if is_low_n else np.float32(pval),  # Pre-registered single signature/concept hypothesis
                    "z_stat": np.float32(z_cal),
                    "mean_abundance": np.float32(_finite_mean(composite_score)),
                    "fraction_detected_case": np.float32(1.0),
                    "fraction_detected_ref": np.float32(1.0),
                    "hurdle_p_value": np.float32(np.nan) if is_low_n else np.float32(1.0),
                    "measured": True,
                    "mapped": True,
                    "covariates_included": json.dumps(sig_covs),
                }
            )
            extra_rows.append(row)

    if extra_rows:
        return pd.concat([obs_df, pd.DataFrame(extra_rows)], ignore_index=True)
    return obs_df


def run_dataset_models(
    dataset_dir: str | Path,
    out_dir: str | Path,
    input_dir: str | Path | None = None,
    repo_root: Path | None = None,
    execute_untrusted: bool = False,
    inside_container: bool = False,
) -> dict[str, Any]:
    """Single command: step 1 (parse to tables) then step 2 (checks and models) in one process."""
    if inside_container:
        root = find_repo_root(repo_root or Path(dataset_dir).resolve())
        resolve_container_digest(root, inside_container=True)
    with tempfile.TemporaryDirectory(prefix="a4b_tables_") as tables_dir:
        parse_dataset_to_tables(
            dataset_dir, tables_dir, input_dir=input_dir, repo_root=repo_root, execute_untrusted=execute_untrusted
        )
        trusted_sha256 = hash_tables(tables_dir)
        return run_models_from_tables(
            dataset_dir,
            tables_dir,
            out_dir,
            trusted_sha256,
            repo_root=repo_root,
            inside_container=inside_container,
        )


def run_models_from_tables(
    dataset_dir: str | Path,
    tables_dir: str | Path,
    out_dir: str | Path,
    trusted_sha256: dict[str, str],
    repo_root: Path | None = None,
    inside_container: bool = False,
) -> dict[str, Any]:
    """Step 2 (trusted): validate the step-1 tables against `trusted_sha256` (hashed by trusted code, not step 1), run the data checks and m0/m1/m2 models, write Parquet vectors
    and receipt.json. Imports no contributor code; parse.py is not read."""
    ddir = Path(dataset_dir).resolve()
    root = find_repo_root(repo_root or ddir)
    if inside_container:
        resolve_container_digest(root, inside_container=True)
    if not (ddir / "manifest.yaml").is_file():
        raise ValueError(f"Missing manifest.yaml in {ddir}")

    samples_df, matrix_df, record = load_dataset_tables(tables_dir, ddir, trusted_sha256)
    manifest, contrast_docs, doc_errors = load_dataset_docs(ddir, root)
    if doc_errors:
        raise ValueError(f"Dataset failed checker hard gates: {doc_errors}")
    if record["dataset_id"] != manifest["dataset_id"]:
        raise ValueError(f"Tables were written for dataset {record['dataset_id']!r}, not {manifest['dataset_id']!r}")

    check_res, loaded = check_dataset_tables(manifest, contrast_docs, samples_df, matrix_df, Registry.load(root))
    if not check_res.passed or loaded is None:
        raise ValueError(f"Dataset failed checker hard gates: {check_res.hard_errors}")

    if Path(out_dir).is_symlink():
        raise ValueError(f"Refusing output directory that is a symlink: {out_dir}")
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    samples_df, matrix_df = loaded
    unmapped_fids = frozenset(check_res.info.get("unmapped_features", ()))
    scale = manifest["declared_scale"]

    agg_mode = "sum" if scale == "raw_counts" else "mean"
    survival_feature_ids = {
        col
        for c in contrast_docs
        if c.get("variable_type") == "survival"
        for col in (c.get("time_column", "time"), c.get("event_column", "event"))
    }
    has_non_survival = any(c.get("variable_type") != "survival" for c in contrast_docs)
    if has_non_survival:
        non_surv_matrix_df = (
            matrix_df.drop(index=[fid for fid in survival_feature_ids if fid in matrix_df.index])
            if survival_feature_ids
            else matrix_df
        )
        if non_surv_matrix_df.empty:
            raise ValueError(
                "Dataset has non-survival contrast(s) but matrix_df contains only survival rows "
                f"({sorted(survival_feature_ids)}), leaving no non-survival features to model"
            )
        rep_raw_df, rep_meta_df = pseudobulk(non_surv_matrix_df, samples_df, replicate_col="replicate_unit_id", agg=agg_mode)
    else:
        non_surv_matrix_df = matrix_df
        rep_raw_df, rep_meta_df = matrix_df, samples_df

    emitted_files: list[str] = []
    model_flags: list[str] = []
    contrast_covariates: dict[str, dict[str, Any]] = {}
    sample_covs_by_cid = check_res.info.get("sample_contrast_covariates", {})
    for cf in sorted((ddir / "contrasts").glob("*.yaml")):
        cdoc = yaml.safe_load(cf.read_text(encoding="utf-8"))
        cid = cdoc["contrast_id"]
        if cdoc.get("variable_type") == "survival":
            combined, surv_flags, cov_summary = _run_survival_contrast_models(cdoc, samples_df, matrix_df, check_res)
            model_flags.extend(surv_flags)
            contrast_covariates[cid] = cov_summary
            pq_file = out_path / f"{cid}.parquet"
            pq.write_table(pa.Table.from_pandas(combined, preserve_index=False), pq_file, compression="zstd")
            emitted_files.append(pq_file.name)
            continue
        if cdoc.get("variable_type") in EXTENDED_VARIABLE_TYPES:
            combined, ext_flags, cov_summary = run_extended_contrast_models(
                cdoc,
                samples_df,
                non_surv_matrix_df,
                rep_raw_df,
                rep_meta_df,
                scale,
                root,
                unmapped_fids,
                sample_covs_by_cid,
            )
            model_flags.extend(ext_flags)
            contrast_covariates[cid] = cov_summary
            pq_file = out_path / f"{cid}.parquet"
            pq.write_table(pa.Table.from_pandas(combined, preserve_index=False), pq_file, compression="zstd")
            emitted_files.append(pq_file.name)
            continue
        gcol = cdoc["group_column"]
        cval = cdoc["case_value"]
        rval = cdoc["reference_value"]
        metric_name = _contrast_effect_metric(scale, cdoc)

        norm = _contrast_normalization(rep_raw_df, rep_meta_df, gcol, cval, rval, scale)
        if norm["normalization_flag"] == TOTALS_DIFFER_FLAG:
            model_flags.append(f"{cid}: {TOTALS_DIFFER_FLAG}, log2(mean column total case / reference) {norm['totals_log2_ratio']:+.3f}")
        rep_g = _group_str(rep_meta_df, gcol)
        rep_ids = list(rep_meta_df.loc[rep_g.isin([str(cval), str(rval)]), "sample_id"])
        rep_expr_df = _normalize_for_contrast(rep_raw_df[rep_ids], scale, norm)

        sample_dropped = sample_covs_by_cid.get(cid, {}).get("dropped", {})
        merged_drops = {**sample_dropped, **(cdoc.get("dropped_covariates") or {})}
        covs, dropped_covs, _ = resolve_contrast_covariates(
            rep_meta_df,
            {**cdoc, "dropped_covariates": merged_drops},
            verify_declared=False,
        )
        contrast_covariates[cid] = {"included": covs, "dropped": dropped_covs}
        m1_df = _run_panel_model(
            rep_expr_df,
            rep_raw_df,
            rep_meta_df,
            cid,
            "m1_replicate_adjusted",
            gcol,
            cval,
            rval,
            covs,
            metric_name,
            root,
            unmapped_fids,
            dropped_covariates=dropped_covs,
            declared_scale=scale,
        )

        author_unit = cdoc.get("author_model_spec", {}).get("unit", "replicate")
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
                "n_eff",
                "mean_abundance",
                "fraction_detected_case",
                "fraction_detected_ref",
                "hurdle_p_value",
            ):
                m0_df[col] = np.float32(np.nan)
            for col in ("n_units_case", "n_units_ref"):
                m0_df[col] = pd.array([pd.NA] * len(m0_df), dtype="Int32")
            m0_df["measured"] = pd.array([pd.NA] * len(m0_df), dtype="boolean")
            m0_df["covariates_included"] = json.dumps([])
            m0_df["covariates_dropped"] = json.dumps({}, sort_keys=True)
            for col in ("effect_metric", "normalization_method", "normalization_flag", "normalization_detail"):
                m0_df[col] = None
        elif author_unit == "sample":
            smp_g = _group_str(samples_df, gcol)
            sample_ids = list(samples_df.loc[smp_g.isin([str(cval), str(rval)]), "sample_id"])
            sample_expr_df = _normalize_for_contrast(non_surv_matrix_df[sample_ids], scale, norm)
            m0_df = _run_panel_model(sample_expr_df, non_surv_matrix_df, samples_df, cid, "m0_author", gcol, cval, rval, [], metric_name, root, unmapped_fids, declared_scale=scale)
        else:
            m0_df = _run_panel_model(rep_expr_df, rep_raw_df, rep_meta_df, cid, "m0_author", gcol, cval, rval, [], metric_name, root, unmapped_fids, declared_scale=scale)

        comp_col = cdoc.get("composition_marker_column")
        if comp_col and comp_col in rep_expr_df.index:
            rep_meta_m2 = rep_meta_df.copy()
            rep_meta_m2["_comp_marker"] = rep_meta_m2["sample_id"].map(rep_expr_df.loc[comp_col]).to_numpy(dtype=float)
            m2_df = _run_panel_model(
                rep_expr_df,
                rep_raw_df,
                rep_meta_m2,
                cid,
                "m2_composition_adjusted",
                gcol,
                cval,
                rval,
                [*covs, "_comp_marker"],
                metric_name,
                root,
                unmapped_fids,
                covariates_included=[*covs, comp_col],
                dropped_covariates=dropped_covs,
                declared_scale=scale,
            )
        elif comp_col and comp_col in rep_meta_df.columns:
            m2_df = _run_panel_model(
                rep_expr_df,
                rep_raw_df,
                rep_meta_df,
                cid,
                "m2_composition_adjusted",
                gcol,
                cval,
                rval,
                [*covs, comp_col],
                metric_name,
                root,
                unmapped_fids,
                dropped_covariates=dropped_covs,
                declared_scale=scale,
            )
        else:
            m2_df = m1_df.copy()
            m2_df["model_id"] = "m2_composition_adjusted"
            m2_df["model_status"] = "not_estimable_no_marker"
            m2_df["covariates_included"] = json.dumps([])
            for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
                m2_df[col] = np.float32(np.nan)

        combined = pd.concat([m0_df, m1_df, m2_df], ignore_index=True)
        pq_file = out_path / f"{cid}.parquet"
        pq.write_table(pa.Table.from_pandas(combined, preserve_index=False), pq_file, compression="zstd")
        emitted_files.append(pq_file.name)

    info = dict(check_res.info)
    receipt = {
        "dataset_id": manifest["dataset_id"],
        "registry_version": manifest["registry_version"],
        "soft_flags": [*check_res.soft_flags, *model_flags],
        "info": info,
        "contrast_covariates": contrast_covariates,
        "vector_files": emitted_files,
        "tables_sha256": trusted_sha256,
        "image_digest": resolve_container_digest(root),
        "python_version": platform.python_version(),
        "package_versions": collect_package_versions(),
    }
    if info.get("n_unmapped_features", 0) > 0:
        write_unmapped_features_csv(out_path, manifest["dataset_id"], info["unmapped_features"])
        info["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
        receipt["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
    else:
        remove_unmapped_features_csv(out_path)
    schema_errors = load_and_validate(receipt, "receipt.schema.json", root)
    if schema_errors:
        raise ValueError(f"Generated receipt failed schema validation: {schema_errors}")
    (out_path / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return receipt


CONTAINER_DIGEST_ENV = "A4B_CONTAINER_DIGEST"
CONTAINER_IMAGE_ENV = "A4B_CONTAINER_IMAGE"
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE_REF_DIGEST_RE = re.compile(r"^\S+@(sha256:[0-9a-f]{64})$")
_PEP503_NORM_RE = re.compile(r"[-_.]+")


def parse_sandbox_image_ref(def_path: Path) -> tuple[str, str]:
    """Return (image_ref, sha256_digest) from an Apptainer .def file; fail if unpinned."""
    from a4b._common import read_regular_file

    text = read_regular_file(def_path, max_bytes=256 * 1024).decode("utf-8")
    headers: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("%"):
            break
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    if headers.get("bootstrap", "").lower() != "docker":
        raise ValueError(f"{def_path}: expected 'Bootstrap: docker', got {headers.get('bootstrap')!r}")
    image_ref = headers.get("from", "")
    match = _IMAGE_REF_DIGEST_RE.fullmatch(image_ref)
    if not match:
        raise ValueError(f"{def_path}: 'From:' must be pinned by @sha256:<64 hex>, got {image_ref!r}")
    return image_ref, match.group(1)


def _normalize_digest_value(raw: str, source: str) -> str:
    val = raw.strip()
    if _SHA256_DIGEST_RE.fullmatch(val):
        return val
    match = _IMAGE_REF_DIGEST_RE.fullmatch(val)
    if match:
        return match.group(1)
    raise ValueError(f"{source} must be a sha256:<64 hex> digest or image@sha256:... reference, got {raw!r}")


def _is_inside_container() -> bool:
    return bool(
        os.environ.get("APPTAINER_CONTAINER")
        or os.environ.get("SINGULARITY_CONTAINER")
        or Path("/.singularity.d").exists()
        or Path("/.dockerenv").exists()
    )


def resolve_container_digest(
    repo_root: Path | None = None,
    *,
    inside_container: bool = False,
) -> str | None:
    """Resolve and verify the active container image digest from baked-in container env vars."""
    if not _is_inside_container():
        if inside_container:
            raise ValueError(
                "Run marked --inside-container, but no Apptainer/Singularity/Docker container runtime was detected"
            )
        return None
    raw_digest = os.environ.get(CONTAINER_DIGEST_ENV, "").strip()
    raw_image = os.environ.get(CONTAINER_IMAGE_ENV, "").strip()
    digest_val = _normalize_digest_value(raw_digest, CONTAINER_DIGEST_ENV) if raw_digest else None
    image_val = _normalize_digest_value(raw_image, CONTAINER_IMAGE_ENV) if raw_image else None
    if digest_val and image_val and digest_val != image_val:
        raise ValueError(f"{CONTAINER_DIGEST_ENV} ({digest_val}) disagrees with {CONTAINER_IMAGE_ENV} ({image_val})")
    resolved = digest_val or image_val
    if resolved is None:
        if inside_container:
            raise ValueError(
                f"Run marked --inside-container, but neither {CONTAINER_DIGEST_ENV} nor {CONTAINER_IMAGE_ENV} is set"
            )
        return None
    if repo_root is not None:
        def_path = Path(repo_root) / "hpc" / "a4b_sandbox.def"
        if def_path.exists() or def_path.is_symlink():
            _, shipped_digest = parse_sandbox_image_ref(def_path)
            if resolved != shipped_digest:
                raise ValueError(f"Active container digest {resolved} disagrees with {def_path} ({shipped_digest})")
    return resolved


def collect_package_versions() -> dict[str, str]:
    """Return sorted PEP 503-normalized installed package versions in the active Python environment."""
    versions: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        key = _PEP503_NORM_RE.sub("-", name).lower()
        ver = str(dist.version or "").strip()
        if key not in versions and ver:
            versions[key] = ver
    return {k: versions[k] for k in sorted(versions)}


SURVIVAL_TIES_ALLOWED = ("breslow", "efron")
_COX_ABS_LOGHR_SEPARATION_LIMIT = 15.0
_COX_SE_SEPARATION_LIMIT = 50.0


def _validate_survival_arrays(
    time: Any, event: Any, is_treated: Any
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    t_list = list(time)
    e_list = list(event)
    g_list = list(is_treated)
    if not t_list or not (len(t_list) == len(e_list) == len(g_list)):
        raise ValueError(
            f"Survival inputs must be non-empty and equal length (got {len(t_list)}, {len(e_list)}, {len(g_list)})"
        )
    t_out: list[float] = []
    e_out: list[int] = []
    g_out: list[float] = []
    for idx, (tv, ev, gv) in enumerate(zip(t_list, e_list, g_list)):
        if isinstance(tv, (bool, np.bool_)):
            raise ValueError(f"Survival time at index {idx} must be numeric, not bool")
        ft = float(tv)
        if not np.isfinite(ft) or ft < 0.0:
            raise ValueError(f"Survival time at index {idx} must be finite and >= 0, got {tv!r}")
        if isinstance(ev, (bool, np.bool_)):
            raise ValueError(f"Survival event at index {idx} must be binary 0/1, not bool")
        fe = float(ev)
        if not np.isfinite(fe) or fe not in (0.0, 1.0):
            raise ValueError(f"Survival event at index {idx} must be binary 0/1, got {ev!r}")
        if isinstance(gv, (bool, np.bool_)):
            fg = 1.0 if bool(gv) else 0.0
        else:
            fg = float(gv)
            if not np.isfinite(fg) or fg not in (0.0, 1.0):
                raise ValueError(f"Survival group indicator at index {idx} must be binary 0/1, got {gv!r}")
        t_out.append(ft)
        e_out.append(int(fe))
        g_out.append(fg)

    t_arr = np.asarray(t_out, dtype=float)
    e_arr = np.asarray(e_out, dtype=int)
    g_arr = np.asarray(g_out, dtype=float)
    if int((g_arr == 1.0).sum()) == 0 or int((g_arr == 0.0).sum()) == 0:
        raise ValueError("Survival contrast must contain at least one unit in both treated and control arms")
    return t_arr, e_arr, g_arr


def _km_rmst(sf: SurvfuncRight, tau: float) -> float:
    t_prev = 0.0
    s_prev = 1.0
    area = 0.0
    for t_i, s_i in zip(sf.surv_times, sf.surv_prob):
        tf = float(t_i)
        if tf >= tau:
            break
        area += s_prev * (tf - t_prev)
        t_prev = tf
        s_prev = float(s_i)
    if tau > t_prev:
        area += s_prev * (tau - t_prev)
    return float(area)


def _km_median(sf: SurvfuncRight) -> float:
    """Compute KM median matching R survival::survfit (midpoint of plateau when S(t) == 0.5)."""
    times = np.asarray(sf.surv_times, dtype=float)
    surv = np.asarray(sf.surv_prob, dtype=float)
    tol = float(np.finfo(float).eps ** 0.5)
    keep = np.isfinite(surv) & (surv < 0.5 + tol)
    if not np.any(keep):
        return float(np.nan)
    t_keep = times[keep]
    s_keep = surv[keep]
    if abs(s_keep[0] - 0.5) < tol and np.any(s_keep < s_keep[0] - tol):
        next_idx = int(np.argmax(s_keep < s_keep[0] - tol))
        return float(0.5 * (t_keep[0] + t_keep[next_idx]))
    return float(t_keep[0])


def _has_zero_logrank_variance(t_arr: np.ndarray, e_arr: np.ndarray, g_arr: np.ndarray) -> bool:
    """Return True when the two-arm log-rank hypergeometric variance is zero."""
    event_times = np.unique(t_arr[e_arr == 1])
    if event_times.size == 0:
        return True
    total_var = 0.0
    for t_val in event_times:
        at_risk = t_arr >= t_val
        n_j = int(at_risk.sum())
        if n_j <= 1:
            continue
        n1_j = int((at_risk & (g_arr == 1.0)).sum())
        n0_j = n_j - n1_j
        d_j = int(((t_arr == t_val) & (e_arr == 1)).sum())
        total_var += (n1_j * n0_j * d_j * (n_j - d_j)) / ((n_j * n_j) * (n_j - 1))
    return not np.isfinite(total_var) or total_var <= 0.0


def fit_kaplan_meier_and_logrank(
    time: Any,
    event: Any,
    is_treated: Any,
    *,
    tau: float | None = None,
) -> dict[str, Any]:
    """Compute Kaplan-Meier survival summaries (median and RMST) per arm and a two-sided log-rank test."""
    t_arr, e_arr, g_arr = _validate_survival_arrays(time, event, is_treated)
    trt = g_arr == 1.0
    ctl = ~trt
    t_trt, e_trt = t_arr[trt], e_arr[trt]
    t_ctl, e_ctl = t_arr[ctl], e_arr[ctl]

    sf_trt = SurvfuncRight(t_trt, e_trt)
    sf_ctl = SurvfuncRight(t_ctl, e_ctl)
    tau_val = min(float(np.max(t_trt)), float(np.max(t_ctl))) if tau is None else float(tau)
    if not np.isfinite(tau_val) or tau_val < 0.0:
        raise ValueError(f"RMST tau must be finite and >= 0, got {tau!r}")

    rmst_trt = _km_rmst(sf_trt, tau_val)
    rmst_ctl = _km_rmst(sf_ctl, tau_val)

    ev_trt = int(e_trt.sum())
    ev_ctl = int(e_ctl.sum())
    if ev_trt + ev_ctl == 0:
        lr_stat, lr_p, lr_status = np.nan, np.nan, "not_estimable_no_events"
    elif _has_zero_logrank_variance(t_arr, e_arr, g_arr):
        lr_stat, lr_p, lr_status = np.nan, np.nan, "not_estimable_zero_variance"
    else:
        try:
            with np.errstate(divide="ignore", invalid="ignore"):
                stat, pval = survdiff(t_arr, e_arr, g_arr)
        except np.linalg.LinAlgError:
            lr_stat, lr_p, lr_status = np.nan, np.nan, "not_estimable_zero_variance"
        else:
            if np.isfinite(stat) and np.isfinite(pval):
                lr_stat, lr_p, lr_status = float(stat), float(pval), "estimable"
            else:
                lr_stat, lr_p, lr_status = np.nan, np.nan, "not_estimable_zero_variance"

    return {
        "n_treated": int(trt.sum()),
        "n_control": int(ctl.sum()),
        "events_treated": ev_trt,
        "events_control": ev_ctl,
        "median_treated": _km_median(sf_trt),
        "median_control": _km_median(sf_ctl),
        "rmst_treated": rmst_trt,
        "rmst_control": rmst_ctl,
        "rmst_diff": float(rmst_trt - rmst_ctl),
        "rmst_tau": tau_val,
        "logrank_stat": lr_stat,
        "logrank_p_value": lr_p,
        "logrank_status": lr_status,
        "test_name": "log_rank_two_sided",
        "km_treated": {
            "times": [float(x) for x in sf_trt.surv_times],
            "surv_prob": [float(x) for x in sf_trt.surv_prob],
        },
        "km_control": {
            "times": [float(x) for x in sf_ctl.surv_times],
            "surv_prob": [float(x) for x in sf_ctl.surv_prob],
        },
    }


def _parse_survival_covariate_column(
    series: pd.Series, col_name: str
) -> tuple[str, np.ndarray | pd.Series, np.ndarray]:
    """Parse one survival covariate column into ('numeric' | 'categorical', data, valid_mask)."""
    if col_name == "depth":
        vals = _parse_numeric_covariate(series, "depth").to_numpy(dtype=float)
        return "numeric", vals, np.isfinite(vals)
    if col_name in ("batch", "sex"):
        if col_name == "sex":
            valid = series.isin(SEX_KNOWN).to_numpy(dtype=bool)
        else:
            valid = (series.notna() & (series.astype(str).str.strip() != "")).to_numpy(dtype=bool)
        cleaned = series.astype(str).str.strip().reset_index(drop=True)
        return "categorical", cleaned, valid
    if pd.api.types.is_bool_dtype(series):
        vals = series.astype(float).to_numpy(dtype=float)
        return "numeric", vals, np.isfinite(vals)
    if pd.api.types.is_numeric_dtype(series):
        vals = pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)
        return "numeric", vals, np.isfinite(vals)
    if isinstance(series.dtype, pd.CategoricalDtype):
        valid = (series.notna() & (series.astype(str).str.strip() != "")).to_numpy(dtype=bool)
        cleaned = series.astype(str).str.strip().reset_index(drop=True)
        return "categorical", cleaned, valid

    try:
        vals = _parse_numeric_covariate(series, col_name).to_numpy(dtype=float)
        return "numeric", vals, np.isfinite(vals)
    except ValueError as exc:
        for val in series.tolist():
            if val is None or val is pd.NA or val is pd.NaT:
                continue
            if isinstance(val, (bool, np.bool_)):
                raise ValueError(f"Survival covariate '{col_name}' mixes boolean value {val!r}") from exc
            if isinstance(val, (int, float, np.integer, np.floating)):
                if not (isinstance(val, (float, np.floating)) and np.isnan(val)):
                    raise ValueError(
                        f"Survival covariate '{col_name}' contains malformed numeric values"
                    ) from exc
            elif isinstance(val, str):
                stripped = val.strip()
                if stripped == "":
                    continue
                try:
                    float(stripped)
                except ValueError:
                    continue
                raise ValueError(
                    f"Survival covariate '{col_name}' contains mixed or non-finite numeric strings"
                ) from exc
        valid = (series.notna() & (series.astype(str).str.strip() != "")).to_numpy(dtype=bool)
        cleaned = series.astype(str).str.strip().reset_index(drop=True)
        return "categorical", cleaned, valid


def fit_cox_ph(
    time: Any,
    event: Any,
    is_treated: Any,
    covariates: pd.DataFrame | None = None,
    *,
    ties: str = "breslow",
) -> dict[str, Any]:
    """Fit a Cox Proportional Hazards model via `statsmodels.duration.hazard_regression.PHReg`.

    Returns `effect = log_HR`, its standard error, two-sided Wald p-value and 95% CI, exact counts
    and events per arm, and fails gracefully to `not_estimable_*` under 0-event arms, separation,
    collinearity, or non-convergence instead of returning bogus `inf`/`nan` estimates.
    """
    if ties not in SURVIVAL_TIES_ALLOWED:
        raise ValueError(f"Unsupported Cox PH ties method {ties!r}; expected one of {SURVIVAL_TIES_ALLOWED}")
    t_arr, e_arr, g_arr = _validate_survival_arrays(time, event, is_treated)

    dropped_covariates: dict[str, str] = {}
    complete = np.ones(len(t_arr), dtype=bool)
    active_parsed: list[tuple[str, str, np.ndarray | pd.Series, np.ndarray]] = []
    if covariates is not None and covariates.shape[1] > 0:
        if len(covariates) != len(t_arr):
            raise ValueError(
                f"Survival covariates length ({len(covariates)}) must match survival arrays ({len(t_arr)})"
            )
        for col_name in covariates.columns:
            cname = str(col_name)
            kind, data, valid = _parse_survival_covariate_column(covariates[col_name], cname)
            if not valid.any():
                dropped_covariates[cname] = "not_measured: all values missing"
                continue
            complete &= valid
            active_parsed.append((cname, kind, data, valid))

    t_fit, e_fit, g_fit = t_arr[complete], e_arr[complete], g_arr[complete]

    encoded_cols: list[np.ndarray] = []
    used_covs: list[str] = []
    for cname, kind, data, valid in active_parsed:
        if kind == "numeric":
            vals = data[complete]
            if vals.size == 0 or np.ptp(vals) <= 0.0 or float(np.std(vals)) <= 1e-15 * max(1.0, float(np.mean(np.abs(vals)))):
                was_const = np.ptp(data[valid]) <= 0.0
                dropped_covariates[cname] = (
                    "constant: single unique value"
                    if was_const
                    else "constant: single unique value after complete-case filtering"
                )
                continue
            encoded_cols.append(vals)
            used_covs.append(cname)
        else:
            sub_vals = data.iloc[complete].to_numpy()
            levels = sorted(set(sub_vals.tolist()))
            if len(levels) <= 1:
                all_levels = sorted(set(data.iloc[valid].to_numpy().tolist()))
                dropped_covariates[cname] = (
                    "constant: single unique value"
                    if len(all_levels) <= 1
                    else "constant: single unique value after complete-case filtering"
                )
                continue
            for lvl in levels[1:]:
                encoded_cols.append((sub_vals == lvl).astype(float))
            used_covs.append(cname)

    exog_fit = np.column_stack([g_fit, *encoded_cols]) if encoded_cols else g_fit[:, None]

    trt_mask = g_fit == 1.0
    ctl_mask = ~trt_mask
    n_trt = int(trt_mask.sum())
    n_ctl = int(ctl_mask.sum())
    ev_trt = int(e_fit[trt_mask].sum())
    ev_ctl = int(e_fit[ctl_mask].sum())

    def _not_estimable(status: str) -> dict[str, Any]:
        return {
            "status": status,
            "effect": np.nan,
            "log_hr": np.nan,
            "hr": np.nan,
            "std_error": np.nan,
            "p_value": np.nan,
            "wald_z": np.nan,
            "ci_low": np.nan,
            "ci_high": np.nan,
            "test_name": f"cox_ph_wald_two_sided_{ties}",
            "ties": ties,
            "n_treated": n_trt,
            "n_control": n_ctl,
            "events_treated": ev_trt,
            "events_control": ev_ctl,
            "covariates_included": [],
            "covariates_dropped": dropped_covariates,
        }

    if n_trt == 0 or n_ctl == 0:
        return _not_estimable("not_estimable_empty_arm")
    if ev_trt == 0 and ev_ctl == 0:
        return _not_estimable("not_estimable_no_events")
    if ev_trt == 0 or ev_ctl == 0:
        return _not_estimable("not_estimable_zero_events_arm")
    if len(t_fit) <= exog_fit.shape[1] + 1:
        return _not_estimable("not_estimable_insufficient_df")

    X_centered = np.column_stack([np.ones(len(exog_fit), dtype=float), exog_fit])
    for j in range(1, X_centered.shape[1]):
        col = X_centered[:, j]
        col_std = float(np.std(col))
        if not np.isfinite(col_std) or col_std <= 0.0:
            return _not_estimable("not_estimable_collinear")
        X_centered[:, j] = (col - float(np.mean(col))) / col_std
    if np.linalg.matrix_rank(X_centered) < X_centered.shape[1]:
        return _not_estimable("not_estimable_collinear")
    if _has_zero_logrank_variance(t_fit, e_fit, g_fit):
        return _not_estimable("not_estimable_zero_variance")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ConvergenceWarning)
        warnings.simplefilter("always", RuntimeWarning)
        try:
            res = PHReg(t_fit, exog_fit, status=e_fit, ties=ties).fit()
        except (np.linalg.LinAlgError, ValueError, AttributeError, FloatingPointError):
            return _not_estimable("not_estimable_cox_separation")

    if any(issubclass(w.category, ConvergenceWarning) for w in caught):
        return _not_estimable("not_estimable_cox_nonconvergent")
    if any(issubclass(w.category, RuntimeWarning) for w in caught):
        return _not_estimable("not_estimable_cox_separation")

    params = np.asarray(res.params, dtype=float)
    bse = np.asarray(res.bse, dtype=float)
    if not np.all(np.isfinite(params)) or not np.all(np.isfinite(bse)) or np.any(bse <= 0.0):
        return _not_estimable("not_estimable_cox_separation")

    beta = float(params[0])
    se = float(bse[0])
    if abs(beta) > _COX_ABS_LOGHR_SEPARATION_LIMIT or se > _COX_SE_SEPARATION_LIMIT:
        return _not_estimable("not_estimable_cox_separation")

    wald_z = float(beta / se)
    p_value = float(2.0 * stats.norm.sf(abs(wald_z)))
    z_crit = float(stats.norm.ppf(0.975))
    return {
        "status": "estimable",
        "effect": beta,
        "log_hr": beta,
        "hr": float(np.exp(beta)),
        "std_error": se,
        "p_value": p_value,
        "wald_z": wald_z,
        "ci_low": float(beta - z_crit * se),
        "ci_high": float(beta + z_crit * se),
        "test_name": f"cox_ph_wald_two_sided_{ties}",
        "ties": ties,
        "n_treated": n_trt,
        "n_control": n_ctl,
        "events_treated": ev_trt,
        "events_control": ev_ctl,
        "covariates_included": used_covs,
        "covariates_dropped": dropped_covariates,
    }


def fit_survival_contrast(
    time: Any,
    event: Any,
    is_treated: Any,
    covariates: pd.DataFrame | None = None,
    *,
    ties: str = "breslow",
    tau: float | None = None,
) -> dict[str, Any]:
    """Run Kaplan-Meier + two-sided log-rank test and Cox PH model for a two-arm survival contrast."""
    km_lr = fit_kaplan_meier_and_logrank(time, event, is_treated, tau=tau)
    cox = fit_cox_ph(time, event, is_treated, covariates=covariates, ties=ties)
    return {**km_lr, "cox": cox}


def _extract_survival_frame(
    cdoc: dict[str, Any],
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    unit_level: bool,
) -> pd.DataFrame:
    gcol = cdoc["group_column"]
    cval = str(cdoc["case_value"])
    rval = str(cdoc["reference_value"])
    time_col = cdoc.get("time_column", "time")
    event_col = cdoc.get("event_column", "event")
    sub = samples_df[samples_df[gcol].astype(str).isin([cval, rval])].copy().reset_index(drop=True)
    if time_col not in sub.columns:
        sub[time_col] = sub["sample_id"].map(matrix_df.loc[time_col]).to_numpy(dtype=float)
    if event_col not in sub.columns:
        sub[event_col] = sub["sample_id"].map(matrix_df.loc[event_col]).to_numpy(dtype=float)
    if unit_level and sub["replicate_unit_id"].duplicated().any():
        agg_df = sub.groupby("replicate_unit_id", sort=False).first().reset_index()
        if "depth" in sub.columns:
            d_vals = _parse_numeric_covariate(sub["depth"], "depth")
            has_na = d_vals.isna().groupby(sub["replicate_unit_id"], sort=False).any()
            pb_d = d_vals.groupby(sub["replicate_unit_id"], sort=False).mean()
            pb_d[has_na] = float("nan")
            agg_df["depth"] = agg_df["replicate_unit_id"].map(pb_d).to_numpy(dtype=float)
        sub = agg_df
    return sub


def _build_survival_row(
    cid: str,
    model_id: str,
    feature_id: str,
    km_lr: dict[str, Any],
    cox: dict[str, Any],
    *,
    is_low_n: bool,
    author_test: str | None,
    animal_ids_present: bool,
    design_note: str | None,
    norm_detail: str,
    dropped_covariates: dict[str, str] | None = None,
) -> dict[str, Any]:
    use_logrank_p = model_id == "m0_author" and author_test == "log_rank"
    if is_low_n:
        status = LOW_N_STATUS
        effect = np.nan
        se = np.nan
        pval = np.nan
        qval = np.nan
        z_cal = np.nan
        ci_low = np.nan
        ci_high = np.nan
        test_name = "log_rank_two_sided" if use_logrank_p else cox["test_name"]
    else:
        status = cox["status"]
        effect = cox["log_hr"]
        se = cox["std_error"]
        ci_low = cox["ci_low"]
        ci_high = cox["ci_high"]
        if use_logrank_p:
            test_name = "log_rank_two_sided"
            pval = km_lr["logrank_p_value"] if status == "estimable" else np.nan
            z_cal = _pvalue_to_calibrated_z(effect, pval) if status == "estimable" else np.nan
        else:
            test_name = cox["test_name"]
            pval = cox["p_value"]
            z_cal = _pvalue_to_calibrated_z(effect, pval) if status == "estimable" else np.nan
        qval = pval if np.isfinite(pval) else np.nan

    covs_included = [] if (is_low_n or status != "estimable") else cox["covariates_included"]
    n_trt = cox["n_treated"]
    n_ctl = cox["n_control"]
    n_eff = (4.0 * n_trt * n_ctl) / max(n_trt + n_ctl, 1)
    return {
        "contrast_id": cid,
        "model_id": model_id,
        "model_status": status,
        "feature_id": feature_id,
        "feature_type": "survival",
        "effect": np.float64(effect),
        "effect_metric": "log_HR",
        "std_error": np.float64(se),
        "p_value": np.float64(pval),
        "q_value": np.float64(qval),
        "z_stat": np.float64(z_cal),
        "ci_low": np.float64(ci_low),
        "ci_high": np.float64(ci_high),
        "test_name": test_name,
        "ties": cox["ties"],
        "n_units_case": np.int32(n_trt),
        "n_units_ref": np.int32(n_ctl),
        "n_treated": np.int32(n_trt),
        "n_control": np.int32(n_ctl),
        "events_treated": np.int32(cox["events_treated"]),
        "events_control": np.int32(cox["events_control"]),
        "n_eff": np.float32(n_eff),
        "logrank_stat": np.float64(km_lr["logrank_stat"]),
        "logrank_p_value": np.float64(km_lr["logrank_p_value"]),
        "logrank_status": km_lr["logrank_status"],
        "median_treated": np.float64(km_lr["median_treated"]),
        "median_control": np.float64(km_lr["median_control"]),
        "rmst_treated": np.float64(km_lr["rmst_treated"]),
        "rmst_control": np.float64(km_lr["rmst_control"]),
        "rmst_tau": np.float64(km_lr["rmst_tau"]),
        "mean_abundance": np.float32(np.nan),
        "fraction_detected_case": np.float32(cox["events_treated"] / max(n_trt, 1)),
        "fraction_detected_ref": np.float32(cox["events_control"] / max(n_ctl, 1)),
        "hurdle_p_value": np.float32(np.nan),
        "measured": True,
        "animal_ids_present": bool(animal_ids_present),
        "covariates_included": json.dumps(covs_included),
        "covariates_dropped": json.dumps(dropped_covariates or {}, sort_keys=True),
        "design_note": design_note or "",
        "normalization_method": "survival_time_to_event",
        "normalization_flag": "not_compared",
        "normalization_detail": norm_detail,
    }


def _run_survival_contrast_models(
    cdoc: dict[str, Any],
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    check_res: Any,
) -> tuple[pd.DataFrame, list[str], dict[str, Any]]:
    cid = cdoc["contrast_id"]
    gcol = cdoc["group_column"]
    cval = str(cdoc["case_value"])
    rval = str(cdoc["reference_value"])
    time_col = cdoc.get("time_column", "time")
    event_col = cdoc.get("event_column", "event")
    ties = cdoc.get("ties", "breslow")
    feature_id = cdoc.get("outcome_feature_id", "survival")
    author_spec = cdoc.get("author_model_spec") or {}
    requested_metric = author_spec.get("effect_metric")
    if requested_metric is not None:
        raise ValueError(
            f"Survival contrast '{cid}': author_model_spec.effect_metric={requested_metric!r} "
            "is not allowed for survival contrasts (survival contrasts always report 'log_HR')"
        )
    author_unit = author_spec.get("unit", "replicate")
    author_test = author_spec.get("test")

    surv_meta = check_res.info.get("survival_contrasts", {}).get(cid, {})
    animal_ids_present = bool(surv_meta.get("animal_ids_present", True))
    design_note = surv_meta.get("design_note")

    unit_df = _extract_survival_frame(cdoc, samples_df, matrix_df, unit_level=True)
    unit_trt = (unit_df[gcol].astype(str) == cval).to_numpy(dtype=bool)
    is_low_n_units = (
        int(unit_trt.sum()) < MIN_REPLICATES_PER_GROUP
        or int((~unit_trt).sum()) < MIN_REPLICATES_PER_GROUP
    )

    if author_unit == "sample":
        m0_df_in = _extract_survival_frame(cdoc, samples_df, matrix_df, unit_level=False)
    else:
        m0_df_in = unit_df
    m0_trt = (m0_df_in[gcol].astype(str) == cval).to_numpy(dtype=bool)
    m0_km = fit_kaplan_meier_and_logrank(m0_df_in[time_col], m0_df_in[event_col], m0_trt)
    m0_cox = fit_cox_ph(m0_df_in[time_col], m0_df_in[event_col], m0_trt, ties=ties)

    norm_detail = (
        f"survival contrast ({ties} ties); "
        + ("per-animal records" if animal_ids_present else design_note or "animal IDs absent")
    )
    m0_row = _build_survival_row(
        cid,
        "m0_author",
        feature_id,
        m0_km,
        m0_cox,
        is_low_n=is_low_n_units,
        author_test=author_test,
        animal_ids_present=animal_ids_present,
        design_note=design_note,
        norm_detail=norm_detail,
    )

    sample_covs_by_cid = check_res.info.get("sample_contrast_covariates", {})
    sample_dropped = sample_covs_by_cid.get(cid, {}).get("dropped", {})
    merged_drops = {**sample_dropped, **(cdoc.get("dropped_covariates") or {})}
    covs, dropped_covs, _ = resolve_contrast_covariates(
        unit_df.assign(sample_id=unit_df["replicate_unit_id"]),
        {**cdoc, "dropped_covariates": merged_drops},
        verify_declared=False,
    )
    if not animal_ids_present:
        for cov in covs:
            dropped_covs[cov] = "not_measured: animal IDs absent (cannot adjust per-animal covariates)"
        covs = []

    m1_cov_df = unit_df[covs] if covs else None
    m1_km = fit_kaplan_meier_and_logrank(unit_df[time_col], unit_df[event_col], unit_trt)
    m1_cox = fit_cox_ph(unit_df[time_col], unit_df[event_col], unit_trt, covariates=m1_cov_df, ties=ties)
    m1_dropped = {**dropped_covs, **m1_cox.get("covariates_dropped", {})}
    m1_row = _build_survival_row(
        cid,
        "m1_replicate_adjusted",
        feature_id,
        m1_km,
        m1_cox,
        is_low_n=is_low_n_units,
        author_test=author_test,
        animal_ids_present=animal_ids_present,
        design_note=design_note,
        norm_detail=norm_detail,
        dropped_covariates=m1_dropped,
    )

    comp_col = cdoc.get("composition_marker_column")
    if animal_ids_present and comp_col and (comp_col in unit_df.columns or comp_col in matrix_df.index):
        m2_df_in = unit_df.copy()
        if comp_col not in m2_df_in.columns:
            sub_contrast = samples_df[samples_df[gcol].astype(str).isin([cval, rval])]
            marker_vals = pd.to_numeric(sub_contrast["sample_id"].map(matrix_df.loc[comp_col]), errors="coerce")
            unit_marker = marker_vals.groupby(sub_contrast["replicate_unit_id"], sort=False).mean()
            m2_df_in[comp_col] = m2_df_in["replicate_unit_id"].map(unit_marker).to_numpy(dtype=float)
        m2_cov_cols = covs if comp_col in covs else [*covs, comp_col]
        m2_cox = fit_cox_ph(
            m2_df_in[time_col],
            m2_df_in[event_col],
            unit_trt,
            covariates=m2_df_in[m2_cov_cols],
            ties=ties,
        )
        m2_dropped = {**dropped_covs, **m2_cox.get("covariates_dropped", {})}
        m2_row = _build_survival_row(
            cid,
            "m2_composition_adjusted",
            feature_id,
            m1_km,
            m2_cox,
            is_low_n=is_low_n_units,
            author_test=author_test,
            animal_ids_present=animal_ids_present,
            design_note=design_note,
            norm_detail=norm_detail,
            dropped_covariates=m2_dropped,
        )
    else:
        m2_row = dict(m1_row)
        m2_row["model_id"] = "m2_composition_adjusted"
        m2_row["model_status"] = "not_estimable_no_marker"
        m2_row["covariates_included"] = json.dumps([])
        m2_row["covariates_dropped"] = json.dumps(dropped_covs, sort_keys=True)
        for col in ("effect", "std_error", "p_value", "q_value", "z_stat", "ci_low", "ci_high"):
            m2_row[col] = np.float64(np.nan)

    model_flags: list[str] = []
    if not is_low_n_units and m1_cox["status"] != "estimable":
        model_flags.append(f"{cid}: cox_ph {m1_cox['status']} (log_rank={m1_km['logrank_status']})")
    cov_summary = {"included": covs, "dropped": dropped_covs}
    return pd.DataFrame([m0_row, m1_row, m2_row]), model_flags, cov_summary
