"""KAN-301: continuous, dose_response, time_course, and multi_level contrast models."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest
from scipy import stats
import statsmodels.api as sm
from statsmodels.stats.multitest import multipletests
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = REPO_ROOT / "examples"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b._contrast_models import parse_strict_numeric  # noqa: E402
from a4b.checker import check_dataset_dir, check_dataset_tables, hash_tables, parse_dataset_to_tables  # noqa: E402
from a4b.compiler import classify_claim_reproduction  # noqa: E402
from a4b.models import LOW_N_STATUS, run_dataset_models, run_models_from_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402


SYN_PARSE = """from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "samples.tsv")
    counts = sdk.read_tsv(input_dir, "matrix.tsv").set_index("feature_id")
    return samples_df, counts[list(samples_df["sample_id"])]
"""


def _make_dataset(
    tmp_path: Path,
    dataset_id: str,
    contrast_name: str,
    samples: pd.DataFrame,
    matrix: pd.DataFrame,
    contrast_doc: dict,
    *,
    declared_scale: str = "log2_intensity",
    manifest_extra: dict | None = None,
) -> tuple[Path, Path]:
    root = tmp_path / f"repo_{dataset_id}"
    root.mkdir(parents=True, exist_ok=True)
    for shared in ("registry", "schema", "concepts", "signatures"):
        dst = root / shared
        if not dst.exists():
            dst.symlink_to((EXAMPLES_ROOT / shared).resolve())

    ds = root / "datasets" / dataset_id
    (ds / "fixtures").mkdir(parents=True, exist_ok=True)
    (ds / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds / "parse.py").write_text(SYN_PARSE, encoding="utf-8")

    samples.to_csv(ds / "fixtures" / "samples.tsv", sep="\t", index=False)
    matrix.rename_axis("feature_id").reset_index().to_csv(ds / "fixtures" / "matrix.tsv", sep="\t", index=False)

    sources = []
    for fname in ("samples.tsv", "matrix.tsv"):
        raw = (ds / "fixtures" / fname).read_bytes()
        sources.append(
            {
                "url": None,
                "local_name": fname,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
            }
        )

    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": dataset_id,
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0001271",
        "declared_scale": declared_scale,
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": len(samples),
        "sources": sources,
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    if "sex" in samples.columns:
        manifest["sex_evidence"] = "paper_text"
    if manifest_extra:
        manifest.update(manifest_extra)
    (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    (ds / "contrasts" / f"{contrast_name}.yaml").write_text(yaml.safe_dump(contrast_doc, sort_keys=False), encoding="utf-8")
    return root, ds


def _base_contrast(dataset_id: str, contrast_name: str, variable_type: str, group_column: str, **extra) -> dict:
    doc = {
        "schema_version": "0.1",
        "contrast_id": f"{dataset_id}.{contrast_name}",
        "dataset_id": dataset_id,
        "question_title": f"Test {variable_type} contrast",
        "variable": {"kind": "treatment"},
        "variable_type": variable_type,
        "group_column": group_column,
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090", "anatomy": "UBERON:0002107", "model_system": "animal_in_vivo"},
    }
    doc.update(extra)
    return doc


def _build_cov_exog(samples: pd.DataFrame) -> np.ndarray:
    cols = []
    if "batch" in samples.columns:
        levels = sorted(samples["batch"].astype(str).str.strip().unique())
        for lvl in levels[1:]:
            cols.append((samples["batch"].astype(str).str.strip() == lvl).to_numpy(dtype=float))
    if "sex" in samples.columns:
        levels = sorted(samples["sex"].astype(str).str.strip().unique())
        for lvl in levels[1:]:
            cols.append((samples["sex"].astype(str).str.strip() == lvl).to_numpy(dtype=float))
    if "depth" in samples.columns:
        cols.append(samples["depth"].to_numpy(dtype=float))
    return np.column_stack(cols) if cols else np.empty((len(samples), 0), dtype=float)


def test_schema_validation_for_all_contrast_types() -> None:
    c_cont = _base_contrast("D1", "age", "continuous", "age_months")
    assert load_and_validate(c_cont, "contrast.schema.json", REPO_ROOT) == []
    assert load_and_validate({**c_cont, "predictor_column": "age_wk"}, "contrast.schema.json", REPO_ROOT) == []
    assert load_and_validate({**c_cont, "unknown_extra": 1}, "contrast.schema.json", REPO_ROOT) != []

    c_dose = _base_contrast("D1", "dose", "dose_response", "dose_mg", dose_transform="log1p", reference_value="0")
    assert load_and_validate(c_dose, "contrast.schema.json", REPO_ROOT) == []
    assert load_and_validate({**c_dose, "dose_transform": "bad"}, "contrast.schema.json", REPO_ROOT) != []

    c_time = _base_contrast("D1", "tc", "time_course", "treatment", time_column="day", case_value="trt", reference_value="veh")
    assert load_and_validate(c_time, "contrast.schema.json", REPO_ROOT) == []

    c_ml = _base_contrast(
        "D1", "ml", "multi_level", "genotype", levels=["WT", "HET", "KO"], case_value="KO", reference_value="WT"
    )
    assert load_and_validate(c_ml, "contrast.schema.json", REPO_ROOT) == []
    assert load_and_validate({**c_ml, "levels": ["only_one"]}, "contrast.schema.json", REPO_ROOT) != []


def test_continuous_ols_parity_covariates_spearman_and_edge_guards(tmp_path: Path) -> None:
    rng = np.random.default_rng(101)
    n = 16
    sids = [f"M{i:02d}" for i in range(n)]
    age = np.linspace(2.0, 17.0, n)
    batch = ["B1", "B1", "B2", "B2"] * 4
    sex = ["female", "male"] * 8
    depth = np.linspace(1e6, 2e6, n) + rng.normal(0, 3e4, n)
    comp = rng.normal(5.0, 0.7, n)

    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "group": ["cohort"] * n,
            "age_months": age,
            "batch": batch,
            "sex": sex,
            "depth": depth,
            "comp_marker": comp,
        }
    )

    fids = ["ENSMUSG00000042406", "ENSMUSG00000025902", "UNRESOLVED:trait_bmi", "UNRESOLVED:const_feat", "UNRESOLVED:ushape"]
    cov_exog = _build_cov_exog(samples)
    y0 = 4.0 + 0.35 * age + 0.8 * cov_exog[:, 0] - 0.5 * cov_exog[:, 1] + 1e-6 * depth + rng.normal(0, 0.25, n)
    y1 = 6.0 - 0.20 * age + 0.4 * cov_exog[:, 0] + rng.normal(0, 0.3, n)
    y2 = 10.0 + 0.15 * age + 0.6 * comp + rng.normal(0, 0.2, n)
    y3 = np.full(n, 3.5)  # Zero-variance outcome
    # Non-monotonic feature where OLS slope is slightly negative due to extreme outlier at age=2, while Spearman is positive
    y4 = np.linspace(1.0, 5.0, n)
    y4[0] = 40.0
    mat = pd.DataFrame([y0, y1, y2, y3, y4], index=fids, columns=sids)

    cdoc = _base_contrast(
        "CONT01",
        "age_slope",
        "continuous",
        "group",
        predictor_column="age_months",
        composition_marker_column="comp_marker",
    )
    root, ds = _make_dataset(tmp_path, "CONT01", "age_slope", samples, mat, cdoc)

    # Step-1 -> Step-2 split (parse.py deleted before Step 2)
    tables_dir = tmp_path / "tables_cont"
    out_dir = tmp_path / "out_cont"
    parse_dataset_to_tables(ds, tables_dir, repo_root=root, execute_untrusted=True)
    (ds / "parse.py").unlink()
    receipt = run_models_from_tables(ds, tables_dir, out_dir, hash_tables(tables_dir), repo_root=root)

    assert receipt["contrast_covariates"]["CONT01.age_slope"]["included"] == ["batch", "sex", "depth"]
    assert any("spearman_sensitivity_divergence" in f for f in receipt["soft_flags"])

    obs = pd.read_parquet(out_dir / "CONT01.age_slope.parquet")
    assert set(obs["model_id"]) == {"m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"}
    assert "unmapped_features_file" in receipt

    mol_m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    assert bool(mol_m1.loc["ENSMUSG00000042406", "mapped"]) is True
    assert bool(mol_m1.loc["UNRESOLVED:trait_bmi", "mapped"]) is False
    assert mol_m1.loc["UNRESOLVED:const_feat", "model_status"] == "not_estimable_zero_variance"
    assert pd.isna(mol_m1.loc["UNRESOLVED:const_feat", "effect"])
    assert bool(mol_m1.loc["UNRESOLVED:ushape", "spearman_diverges"]) is True

    # Exact OLS & BH FDR parity for m0, m1, m2
    X_m0 = np.column_stack([np.ones(n), age])
    X_m1 = np.column_stack([np.ones(n), age, cov_exog])
    X_m2 = np.column_stack([np.ones(n), age, cov_exog, comp])
    for mid, X_ref in (("m0_author", X_m0), ("m1_replicate_adjusted", X_m1), ("m2_composition_adjusted", X_m2)):
        sub = obs[(obs["model_id"] == mid) & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
        ref_p = {}
        for fid in ("ENSMUSG00000042406", "ENSMUSG00000025902", "UNRESOLVED:trait_bmi", "UNRESOLVED:ushape"):
            res = sm.OLS(mat.loc[fid].to_numpy(dtype=float), X_ref).fit()
            assert abs(float(sub.loc[fid, "effect"]) - float(res.params[1])) < 1e-9
            assert abs(float(sub.loc[fid, "std_error"]) - float(res.bse[1])) < 1e-9
            assert abs(float(sub.loc[fid, "p_value"]) - float(res.pvalues[1])) < 1e-9
            ref_p[fid] = float(res.pvalues[1])
        _, expected_q, _, _ = multipletests([ref_p[k] for k in ref_p], method="fdr_bh")
        for fid, q_exp in zip(ref_p, expected_q):
            assert abs(float(sub.loc[fid, "q_value"]) - float(q_exp)) < 1e-9

    # Zero-variance predictor handled loudly without crashing
    bad_samples = samples.copy()
    bad_samples["age_months"] = 5.0
    root_zv, ds_zv = _make_dataset(
        tmp_path, "CONT_ZV", "age_zv", bad_samples, mat, {**cdoc, "contrast_id": "CONT_ZV.age_zv", "dataset_id": "CONT_ZV"}
    )
    out_zv = tmp_path / "out_zv"
    rec_zv = run_dataset_models(ds_zv, out_zv, repo_root=root_zv, execute_untrusted=True)
    assert any("zero_variance_predictor" in f for f in rec_zv["soft_flags"])
    obs_zv = pd.read_parquet(out_zv / "CONT_ZV.age_zv.parquet")
    assert set(obs_zv.loc[obs_zv["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"not_estimable_zero_variance"}
    assert obs_zv["effect"].isna().all()


def test_continuous_low_n_and_df_lt_3_descriptive_fallback(tmp_path: Path) -> None:
    # 5 replicates (< 6) -> low_n_descriptive
    sids = [f"U{i}" for i in range(5)]
    x = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "x": x})
    y = 2.0 + 1.5 * x
    mat = pd.DataFrame([y], index=["ENSMUSG00000042406"], columns=sids)
    cdoc = _base_contrast("LOWCONT", "c", "continuous", "x")
    root, ds = _make_dataset(tmp_path, "LOWCONT", "c", samples, mat, cdoc, declared_scale="phenotype_measurements")
    out = tmp_path / "out_low_cont"
    rec = run_dataset_models(ds, out, repo_root=root, execute_untrusted=True)
    assert any("low_n" in f for f in rec["soft_flags"])
    obs = pd.read_parquet(out / "LOWCONT.c.parquet")
    for mid in ("m0_author", "m1_replicate_adjusted"):
        row = obs[obs["model_id"] == mid].iloc[0]
        assert row["model_status"] == LOW_N_STATUS
        assert float(row["effect"]) == pytest.approx(1.5, abs=1e-9)
        assert pd.isna(row["p_value"]) and pd.isna(row["q_value"]) and pd.isna(row["std_error"])

    # 6 replicates with 3 batch levels + depth -> k=5 -> df=1 < 3 in m1 -> descriptive slope fallback!
    sids6 = [f"V{i}" for i in range(6)]
    x6 = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    samples6 = pd.DataFrame(
        {
            "sample_id": sids6,
            "replicate_unit_id": sids6,
            "x": x6,
            "batch": ["B1", "B2", "B3", "B1", "B2", "B3"],
            "depth": [1.0, 1.4, 0.9, 1.8, 1.2, 1.6],
        }
    )
    mat6 = pd.DataFrame([1.0 + 2.0 * x6 + np.array([0.1, -0.1, 0.2, -0.2, 0.1, -0.1])], index=["ENSMUSG00000042406"], columns=sids6)
    cdoc6 = _base_contrast("DFCONT", "c", "continuous", "x")
    root6, ds6 = _make_dataset(tmp_path, "DFCONT", "c", samples6, mat6, cdoc6, declared_scale="phenotype_measurements")
    out6 = tmp_path / "out_df_cont"
    rec6 = run_dataset_models(ds6, out6, repo_root=root6, execute_untrusted=True)
    assert any("insufficient_df" in f for f in rec6["soft_flags"])
    obs6 = pd.read_parquet(out6 / "DFCONT.c.parquet").set_index("model_id")
    assert obs6.loc["m0_author", "model_status"] == "estimable"
    assert np.isfinite(float(obs6.loc["m0_author", "p_value"]))
    assert obs6.loc["m1_replicate_adjusted", "model_status"] == LOW_N_STATUS
    assert pd.isna(obs6.loc["m1_replicate_adjusted", "p_value"])
    assert np.isfinite(float(obs6.loc["m1_replicate_adjusted", "effect"]))


def test_dose_response_log1p_linear_and_anova_f_parity(tmp_path: Path) -> None:
    rng = np.random.default_rng(202)
    doses = np.repeat([0.0, 1.0, 10.0, 100.0], 4)
    n = len(doses)
    sids = [f"D{i:02d}" for i in range(n)]
    batch = ["B1", "B2", "B1", "B2"] * 4
    depth = np.linspace(1.0, 2.5, n)
    samples = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "dose": doses, "batch": batch, "depth": depth}
    )
    x_log = np.log1p(doses)
    cov = np.column_stack([(np.array(batch) == "B2").astype(float), depth])
    y0 = 2.0 + 0.75 * x_log + 0.5 * cov[:, 0] + 0.3 * depth + rng.normal(0, 0.2, n)
    y1 = 5.0 - 0.40 * x_log - 0.2 * cov[:, 0] + rng.normal(0, 0.2, n)
    mat = pd.DataFrame([y0, y1], index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids)

    for transform in ("log1p", "linear"):
        did = f"DOSE_{transform.upper()}"
        cdoc = _base_contrast(
            did,
            "resp",
            "dose_response",
            "dose",
            dose_transform=transform,
            reference_value="0",
            case_value="100",
        )
        root, ds = _make_dataset(tmp_path, did, "resp", samples, mat, cdoc)
        out = tmp_path / f"out_{did}"
        run_dataset_models(ds, out, repo_root=root, execute_untrusted=True)
        obs = pd.read_parquet(out / f"{did}.resp.parquet")
        m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")

        x_tr = np.log1p(doses) if transform == "log1p" else doses
        X_trend = np.column_stack([np.ones(n), x_tr, cov])
        X_anova_full = np.column_stack(
            [np.ones(n), (doses == 1.0).astype(float), (doses == 10.0).astype(float), (doses == 100.0).astype(float), cov]
        )
        X_anova_red = np.column_stack([np.ones(n), cov])

        for fid in ("ENSMUSG00000042406", "ENSMUSG00000025902"):
            y = mat.loc[fid].to_numpy(dtype=float)
            res_t = sm.OLS(y, X_trend).fit()
            f_stat, f_p, df1 = sm.OLS(y, X_anova_full).fit().compare_f_test(sm.OLS(y, X_anova_red).fit())
            assert m1.loc[fid, "test_name"] == f"dose_trend_{transform}_ols_and_anova_f_vs_ref"
            assert m1.loc[fid, "dose_transform"] == transform
            assert abs(float(m1.loc[fid, "effect"]) - float(res_t.params[1])) < 1e-9
            assert abs(float(m1.loc[fid, "std_error"]) - float(res_t.bse[1])) < 1e-9
            assert abs(float(m1.loc[fid, "p_value"]) - float(res_t.pvalues[1])) < 1e-9
            assert abs(float(m1.loc[fid, "omnibus_f_stat"]) - float(f_stat)) < 1e-9
            assert abs(float(m1.loc[fid, "omnibus_p_value"]) - float(f_p)) < 1e-9
            assert int(m1.loc[fid, "omnibus_df1"]) == int(df1)

    # Low-n (< 3 per dose) -> descriptive
    low_idx = [0, 1, 4, 5, 6, 8, 9, 10]  # dose 0 has only 2 replicates
    s_low = samples.iloc[low_idx].reset_index(drop=True)
    m_low = mat[list(s_low["sample_id"])]
    cdoc_low = _base_contrast("DOSELOW", "resp", "dose_response", "dose", reference_value="0")
    root_l, ds_l = _make_dataset(tmp_path, "DOSELOW", "resp", s_low, m_low, cdoc_low)
    out_l = tmp_path / "out_doselow"
    rec_l = run_dataset_models(ds_l, out_l, repo_root=root_l, execute_untrusted=True)
    assert any("low_n" in f for f in rec_l["soft_flags"])
    obs_l = pd.read_parquet(out_l / "DOSELOW.resp.parquet")
    assert set(obs_l.loc[obs_l["model_id"] == "m1_replicate_adjusted", "model_status"]) == {LOW_N_STATUS}
    assert obs_l["p_value"].isna().all() and obs_l["omnibus_p_value"].isna().all()


def test_time_course_two_arm_single_arm_and_clustered_longitudinal(tmp_path: Path) -> None:
    rng = np.random.default_rng(303)
    # 1. Cross-sectional two-arm treatment-by-time interaction
    times = np.tile([0.0, 2.0, 4.0, 6.0], 4)
    arms = np.repeat(["treated", "control"], 8)
    sids = [f"T{i:02d}" for i in range(len(times))]
    batch = ["B1", "B2"] * 8
    samples_2 = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "treatment": arms, "day": times, "batch": batch}
    )
    is_case = (arms == "treated").astype(float)
    inter = is_case * times
    is_b2 = (np.array(batch) == "B2").astype(float)
    y0 = 3.0 + 0.5 * is_case + 0.2 * times + 0.9 * inter + 0.4 * is_b2 + rng.normal(0, 0.2, len(times))
    y1 = 4.0 - 0.1 * times - 0.6 * inter + rng.normal(0, 0.2, len(times))
    mat_2 = pd.DataFrame([y0, y1], index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids)

    cdoc_2 = _base_contrast(
        "TC2", "inter", "time_course", "treatment", time_column="day", case_value="treated", reference_value="control"
    )
    root_2, ds_2 = _make_dataset(tmp_path, "TC2", "inter", samples_2, mat_2, cdoc_2)
    out_2 = tmp_path / "out_tc2"
    run_dataset_models(ds_2, out_2, repo_root=root_2, execute_untrusted=True)
    obs_2 = pd.read_parquet(out_2 / "TC2.inter.parquet")
    m1_2 = obs_2[(obs_2["model_id"] == "m1_replicate_adjusted") & (obs_2["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    X_ref_2 = np.column_stack([np.ones(len(times)), inter, is_case, times, is_b2])
    for fid in ("ENSMUSG00000042406", "ENSMUSG00000025902"):
        res = sm.OLS(mat_2.loc[fid].to_numpy(dtype=float), X_ref_2).fit()
        assert m1_2.loc[fid, "effect_metric"] == "time_interaction_slope"
        assert m1_2.loc[fid, "test_name"] == "ols_time_interaction_t_two_sided"
        assert bool(m1_2.loc[fid, "cluster_robust_se"]) is False
        assert abs(float(m1_2.loc[fid, "effect"]) - float(res.params[1])) < 1e-9
        assert abs(float(m1_2.loc[fid, "std_error"]) - float(res.bse[1])) < 1e-9
        assert abs(float(m1_2.loc[fid, "p_value"]) - float(res.pvalues[1])) < 1e-9

    # 2. Longitudinal single-arm repeated subject with donor_pool_id column -> cluster-robust SE
    n_subj = 6
    tp = np.array([0.0, 2.0, 4.0])
    donors = np.repeat([f"D{i}" for i in range(n_subj)], len(tp))
    t_long = np.tile(tp, n_subj)
    sids_l = [f"L{i:02d}" for i in range(len(donors))]
    subj_eff = np.repeat(rng.normal(0, 1.2, n_subj), len(tp))
    y_long = 2.0 + 0.8 * t_long + subj_eff + rng.normal(0, 0.15, len(donors))
    samples_l = pd.DataFrame(
        {"sample_id": sids_l, "replicate_unit_id": sids_l, "donor_pool_id": donors, "day": t_long}
    )
    mat_l = pd.DataFrame([y_long], index=["ENSMUSG00000042406"], columns=sids_l)
    cdoc_l = _base_contrast("TCLONG", "slope", "time_course", "day", time_column="day")
    root_l, ds_l = _make_dataset(tmp_path, "TCLONG", "slope", samples_l, mat_l, cdoc_l)
    out_l = tmp_path / "out_tclong"
    rec_l = run_dataset_models(ds_l, out_l, repo_root=root_l, execute_untrusted=True)
    assert any("longitudinal_repeated_subject" in f for f in rec_l["soft_flags"])

    obs_l = pd.read_parquet(out_l / "TCLONG.slope.parquet")
    m1_l = obs_l[(obs_l["model_id"] == "m1_replicate_adjusted") & (obs_l["feature_type"] == "molecular_or_trait")].iloc[0]
    res_cl = sm.OLS(y_long, np.column_stack([np.ones(len(t_long)), t_long])).fit(
        cov_type="cluster", cov_kwds={"groups": donors}, use_t=True
    )
    assert m1_l["effect_metric"] == "time_slope"
    assert m1_l["test_name"] == "ols_time_slope_cluster_t_two_sided"
    assert bool(m1_l["cluster_robust_se"]) is True
    assert abs(float(m1_l["effect"]) - float(res_cl.params[1])) < 1e-9
    assert abs(float(m1_l["std_error"]) - float(res_cl.bse[1])) < 1e-9
    assert abs(float(m1_l["p_value"]) - float(res_cl.pvalues[1])) < 1e-9

    # 3. Repeated replicate_unit_id across timepoints with only 2 subjects -> low_n_descriptive
    s_rep2 = pd.DataFrame(
        {
            "sample_id": [f"R{i}" for i in range(8)],
            "replicate_unit_id": ["SUBJ1"] * 4 + ["SUBJ2"] * 4,
            "day": [0.0, 1.0, 2.0, 3.0, 0.0, 1.0, 2.0, 3.0],
        }
    )
    m_rep2 = pd.DataFrame([np.arange(8, dtype=float)], index=["ENSMUSG00000042406"], columns=list(s_rep2["sample_id"]))
    cdoc_r2 = _base_contrast("TCREP2", "slope", "time_course", "day", time_column="day")
    root_r2, ds_r2 = _make_dataset(tmp_path, "TCREP2", "slope", s_rep2, m_rep2, cdoc_r2)
    out_r2 = tmp_path / "out_tcrep2"
    rec_r2 = run_dataset_models(ds_r2, out_r2, repo_root=root_r2, execute_untrusted=True)
    assert any("low_n" in f for f in rec_r2["soft_flags"])
    assert any("longitudinal_repeated_subject" in f for f in rec_r2["soft_flags"])
    obs_r2 = pd.read_parquet(out_r2 / "TCREP2.slope.parquet")
    assert set(obs_r2.loc[obs_r2["model_id"] == "m1_replicate_adjusted", "model_status"]) == {LOW_N_STATUS}


def test_multi_level_anova_and_pairwise_contrast_parity(tmp_path: Path) -> None:
    rng = np.random.default_rng(404)
    geno = np.repeat(["WT", "HET", "KO"], 5)
    n = len(geno)
    sids = [f"G{i:02d}" for i in range(n)]
    batch = ["B1", "B2", "B1", "B2", "B1"] * 3
    sex = ["female", "female", "male", "male", "female"] * 3
    samples = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "genotype": geno, "batch": batch, "sex": sex}
    )
    is_ko = (geno == "KO").astype(float)
    is_het = (geno == "HET").astype(float)
    cov = _build_cov_exog(samples)
    y0 = 5.0 + 1.4 * is_ko + 0.6 * is_het + 0.5 * cov[:, 0] - 0.3 * cov[:, 1] + rng.normal(0, 0.25, n)
    y1 = 8.0 - 0.9 * is_ko - 0.1 * is_het + rng.normal(0, 0.25, n)
    mat = pd.DataFrame([y0, y1], index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids)

    cdoc = _base_contrast(
        "ML01", "geno", "multi_level", "genotype", levels=["WT", "HET", "KO"], case_value="KO", reference_value="WT"
    )
    root, ds = _make_dataset(tmp_path, "ML01", "geno", samples, mat, cdoc)
    out = tmp_path / "out_ml"
    run_dataset_models(ds, out, repo_root=root, execute_untrusted=True)

    obs = pd.read_parquet(out / "ML01.geno.parquet")
    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    X_full = np.column_stack([np.ones(n), is_ko, is_het, cov])
    X_red = np.column_stack([np.ones(n), cov])
    for fid in ("ENSMUSG00000042406", "ENSMUSG00000025902"):
        y = mat.loc[fid].to_numpy(dtype=float)
        res = sm.OLS(y, X_full).fit()
        f_stat, f_p, df1 = res.compare_f_test(sm.OLS(y, X_red).fit())
        assert m1.loc[fid, "effect_metric"] == "log2FC"
        assert m1.loc[fid, "test_name"] == "ols_multi_level_contrast_and_anova_f"
        assert abs(float(m1.loc[fid, "effect"]) - float(res.params[1])) < 1e-9
        assert abs(float(m1.loc[fid, "std_error"]) - float(res.bse[1])) < 1e-9
        assert abs(float(m1.loc[fid, "p_value"]) - float(res.pvalues[1])) < 1e-9
        assert abs(float(m1.loc[fid, "omnibus_f_stat"]) - float(f_stat)) < 1e-9
        assert abs(float(m1.loc[fid, "omnibus_p_value"]) - float(f_p)) < 1e-9
        assert int(m1.loc[fid, "omnibus_df1"]) == int(df1)

    # Low-n when one level has < 3 replicate units -> descriptive diff, NaN p & omnibus
    keep_idx = [0, 1, 2, 3, 5, 6, 10, 11, 12, 13]  # HET has only 2 units
    s_low = samples.iloc[keep_idx].reset_index(drop=True)
    m_low = mat[list(s_low["sample_id"])]
    root_l, ds_l = _make_dataset(
        tmp_path,
        "MLLOW",
        "geno",
        s_low,
        m_low,
        {**cdoc, "contrast_id": "MLLOW.geno", "dataset_id": "MLLOW"},
    )
    out_l = tmp_path / "out_mllow"
    rec_l = run_dataset_models(ds_l, out_l, repo_root=root_l, execute_untrusted=True)
    assert any("low_n" in f for f in rec_l["soft_flags"])
    obs_l = pd.read_parquet(out_l / "MLLOW.geno.parquet")
    assert set(obs_l.loc[obs_l["model_id"] == "m1_replicate_adjusted", "model_status"]) == {LOW_N_STATUS}
    assert obs_l["p_value"].isna().all() and obs_l["omnibus_p_value"].isna().all()


def test_checker_validation_and_raw_counts_on_extended_contrasts(tmp_path: Path) -> None:
    reg = Registry.load(EXAMPLES_ROOT)
    man = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "CHK301",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0001271",
        "declared_scale": "phenotype_measurements",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": 6,
        "sources": [{"url": None, "local_name": "a.tsv", "sha256": "0" * 64, "bytes": 1}],
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    sids = [f"S{i}" for i in range(6)]
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "dose": [0.0, 0.0, 1.0, 1.0, 10.0, 10.0],
            "grp": ["A", "A", "A", "A", "A", "A"],
            "x": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        }
    )
    mat = pd.DataFrame([np.linspace(1.0, 6.0, 6)], index=["ENSMUSG00000042406"], columns=sids)

    # Negative dose fails loudly
    neg_samples = samples.copy()
    neg_samples.loc[0, "dose"] = -1.0
    res_neg, _ = check_dataset_tables(
        man, [_base_contrast("CHK301", "d", "dose_response", "dose")], neg_samples, mat, reg
    )
    assert not res_neg.passed and any("non-negative" in e for e in res_neg.hard_errors)

    # Non-numeric continuous predictor fails loudly
    bad_x = samples.copy()
    bad_x["x"] = ["1", "2", "bad", "4", "5", "6"]
    res_x, _ = check_dataset_tables(
        man, [_base_contrast("CHK301", "c", "continuous", "x")], bad_x, mat, reg
    )
    assert not res_x.passed and any("non-numeric" in e for e in res_x.hard_errors)

    # Multi-level with < 2 distinct levels fails loudly
    res_ml, _ = check_dataset_tables(
        man, [_base_contrast("CHK301", "m", "multi_level", "grp")], samples, mat, reg
    )
    assert not res_ml.passed and any("at least 2" in e for e in res_ml.hard_errors)

    # Raw counts scale runs library_size normalization cleanly on continuous contrast
    rng = np.random.default_rng(505)
    n = 8
    sids_rc = [f"R{i}" for i in range(n)]
    x_rc = np.linspace(0.0, 7.0, n)
    s_rc = pd.DataFrame({"sample_id": sids_rc, "replicate_unit_id": sids_rc, "x": x_rc})
    base_counts = rng.integers(50, 500, size=(10, n))
    base_counts[0] = np.round(50 * np.exp(0.3 * x_rc)).astype(int)
    fids_rc = [
        "ENSMUSG00000042406",
        "ENSMUSG00000025902",
        "ENSMUSG00000029580",
        "ENSMUSG00000051951",
        "ENSMUSG00000033845",
        "ENSMUSG00000025903",
        "ENSMUSG00000033813",
        "ENSMUSG00000002459",
        "ENSMUSG00000033793",
        "ENSMUSG00000025907",
    ]
    mat_rc = pd.DataFrame(base_counts, index=fids_rc, columns=sids_rc)
    cdoc_rc = _base_contrast("RAWCONT", "c", "continuous", "x")
    root_rc, ds_rc = _make_dataset(
        tmp_path, "RAWCONT", "c", s_rc, mat_rc, cdoc_rc, declared_scale="raw_counts"
    )
    out_rc = tmp_path / "out_rawcont"
    run_dataset_models(ds_rc, out_rc, repo_root=root_rc, execute_untrusted=True)
    obs_rc = pd.read_parquet(out_rc / "RAWCONT.c.parquet")
    m1_rc = obs_rc[obs_rc["model_id"] == "m1_replicate_adjusted"]
    assert set(m1_rc["normalization_method"]) == {"library_size"}
    assert set(m1_rc["model_status"]) == {"estimable"}


def test_b1_time_course_missing_donor_pool_id_fails_and_none_allowed(tmp_path: Path) -> None:
    rng = np.random.default_rng(601)
    reg = Registry.load(EXAMPLES_ROOT)
    sids = [f"N{i:02d}" for i in range(12)]
    days = [0.0, 2.0, 0.0, 2.0, 4.0, 0.0, 2.0, 4.0, 0.0, 2.0, 4.0, 0.0]
    y = 1.0 + 0.5 * np.array(days) + rng.normal(0, 0.1, 12)
    mat = pd.DataFrame([y], index=["ENSMUSG00000042406"], columns=sids)

    # Partially missing/blank donor_pool_id must fail loudly instead of pooling into "nan"
    s_partial = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "donor_pool_id": ["D1", "D1", "D2", "D2", "D3", "D4", "D5", np.nan, np.nan, np.nan, "", ""],
            "day": days,
        }
    )
    cdoc = _base_contrast("B1BAD", "tc", "time_course", "day", time_column="day")
    root_bad, ds_bad = _make_dataset(tmp_path, "B1BAD", "tc", s_partial, mat, cdoc)
    man_bad = yaml.safe_load((ds_bad / "manifest.yaml").read_text(encoding="utf-8"))
    res_bad, _ = check_dataset_tables(man_bad, [cdoc], s_partial, mat, reg)
    assert not res_bad.passed
    assert any("donor_pool_id" in e for e in res_bad.hard_errors)
    with pytest.raises(ValueError, match="donor_pool_id"):
        run_dataset_models(ds_bad, tmp_path / "out_b1bad", repo_root=root_bad, execute_untrusted=True)

    # Omitted or all-empty donor_pool_id works cleanly without clustering
    s_none = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "donor_pool_id": [None] * 12, "day": days})
    cdoc_ok = _base_contrast("B1OK", "tc", "time_course", "day", time_column="day", donor_pool_id=None)
    root_ok, ds_ok = _make_dataset(tmp_path, "B1OK", "tc", s_none, mat, cdoc_ok)
    run_dataset_models(ds_ok, tmp_path / "out_b1ok", repo_root=root_ok, execute_untrusted=True)
    obs_ok = pd.read_parquet(tmp_path / "out_b1ok" / "B1OK.tc.parquet")
    m1_ok = obs_ok[obs_ok["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
    assert set(m1_ok["model_status"]) == {"estimable"}
    assert set(m1_ok["cluster_robust_se"]) == {False}


def test_b2_integer_group_labels_normalized_counts_and_two_group(tmp_path: Path) -> None:
    rng = np.random.default_rng(602)
    n = 12
    sids = [f"M{i:02d}" for i in range(n)]
    mat = pd.DataFrame(
        rng.uniform(50.0, 500.0, size=(4, n)),
        index=["ENSMUSG00000042406", "ENSMUSG00000025902", "ENSMUSG00000029580", "ENSMUSG00000051951"],
        columns=sids,
    )

    # multi_level with integer group codes
    s_ml = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "geno_code": np.repeat([0, 1, 2], 4)})
    c_ml = _base_contrast("B2ML", "ml", "multi_level", "geno_code", levels=["0", "1", "2"], case_value="2", reference_value="0")
    root_ml, ds_ml = _make_dataset(tmp_path, "B2ML", "ml", s_ml, mat, c_ml, declared_scale="normalized_counts")
    run_dataset_models(ds_ml, tmp_path / "out_b2ml", repo_root=root_ml, execute_untrusted=True)
    obs_ml = pd.read_parquet(tmp_path / "out_b2ml" / "B2ML.ml.parquet")
    assert set(obs_ml.loc[obs_ml["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}

    # two-arm time_course with integer group codes
    s_tc = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "arm": np.repeat([0, 1], 6), "day": np.tile([0.0, 2.0, 4.0], 4)}
    )
    c_tc = _base_contrast("B2TC", "tc", "time_course", "arm", time_column="day", case_value="1", reference_value="0")
    root_tc, ds_tc = _make_dataset(tmp_path, "B2TC", "tc", s_tc, mat, c_tc, declared_scale="normalized_counts")
    run_dataset_models(ds_tc, tmp_path / "out_b2tc", repo_root=root_tc, execute_untrusted=True)
    obs_tc = pd.read_parquet(tmp_path / "out_b2tc" / "B2TC.tc.parquet")
    assert set(obs_tc.loc[obs_tc["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}

    # two_group with integer group codes
    c_tg = _base_contrast("B2TG", "tg", "two_group", "arm", case_value="1", reference_value="0")
    root_tg, ds_tg = _make_dataset(tmp_path, "B2TG", "tg", s_tc, mat, c_tg, declared_scale="normalized_counts")
    run_dataset_models(ds_tg, tmp_path / "out_b2tg", repo_root=root_tg, execute_untrusted=True)
    obs_tg = pd.read_parquet(tmp_path / "out_b2tg" / "B2TG.tg.parquet")
    assert set(obs_tg.loc[obs_tg["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}


def test_b3_dose_response_requires_arms_in_levels(tmp_path: Path) -> None:
    rng = np.random.default_rng(603)
    reg = Registry.load(EXAMPLES_ROOT)
    doses = np.repeat([0.0, 1.0, 10.0, 100.0], 3)
    sids = [f"D{i:02d}" for i in range(len(doses))]
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "dose": doses})
    mat = pd.DataFrame([2.0 + 0.5 * np.log1p(doses) + rng.normal(0, 0.05, len(doses))], index=["ENSMUSG00000042406"], columns=sids)

    c_bad_ref = _base_contrast("B3REF", "d", "dose_response", "dose", levels=["1", "10", "100"], reference_value="0")
    _, ds_bad = _make_dataset(tmp_path, "B3REF", "d", samples, mat, c_bad_ref)
    man = yaml.safe_load((ds_bad / "manifest.yaml").read_text(encoding="utf-8"))
    res_ref, _ = check_dataset_tables(man, [c_bad_ref], samples, mat, reg)
    assert not res_ref.passed and any("reference_value" in e and "levels" in e for e in res_ref.hard_errors)

    c_bad_case = _base_contrast("B3CASE", "d", "dose_response", "dose", levels=["0", "1", "10"], reference_value="0", case_value="100")
    res_case, _ = check_dataset_tables({**man, "dataset_id": "B3CASE"}, [c_bad_case], samples, mat, reg)
    assert not res_case.passed and any("case_value" in e and "levels" in e for e in res_case.hard_errors)

    c_ok = _base_contrast("B3OK", "d", "dose_response", "dose", levels=["0", "1", "10"], reference_value="0", case_value="10")
    root_ok, ds_ok = _make_dataset(tmp_path, "B3OK", "d", samples, mat, c_ok)
    run_dataset_models(ds_ok, tmp_path / "out_b3ok", repo_root=root_ok, execute_untrusted=True)
    obs = pd.read_parquet(tmp_path / "out_b3ok" / "B3OK.d.parquet")
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].iloc[0]
    assert m1["model_status"] == "estimable"
    assert int(m1["omnibus_df1"]) == 2
    assert np.isfinite(float(m1["omnibus_f_stat"])) and np.isfinite(float(m1["omnibus_p_value"]))


def test_b4_picomolar_femtomolar_doses_and_tiny_continuous_scales(tmp_path: Path) -> None:
    rng = np.random.default_rng(604)
    for tag, doses in (("PM", [0.0, 1e-12, 1e-11, 1e-10]), ("FM", [0.0, 1e-15, 1e-14, 1e-13])):
        d_arr = np.repeat(doses, 3)
        sids = [f"{tag}{i:02d}" for i in range(len(d_arr))]
        samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "dose": d_arr})
        y = 3.0 + (0.8 / max(doses)) * d_arr + rng.normal(0, 0.05, len(d_arr))
        mat = pd.DataFrame([y], index=["ENSMUSG00000042406"], columns=sids)
        cdoc = _base_contrast(f"B4{tag}", "d", "dose_response", "dose", dose_transform="linear", reference_value="0")
        root, ds = _make_dataset(tmp_path, f"B4{tag}", "d", samples, mat, cdoc)
        run_dataset_models(ds, tmp_path / f"out_{tag}", repo_root=root, execute_untrusted=True)
        obs = pd.read_parquet(tmp_path / f"out_{tag}" / f"B4{tag}.d.parquet")
        m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].iloc[0]
        assert m1["model_status"] == "estimable"
        assert int(m1["omnibus_df1"]) == 3
        assert np.isfinite(float(m1["omnibus_f_stat"]))

    # Tiny continuous predictor [0, 1e-13] must be estimable and match scaled OLS
    n = 12
    sids_c = [f"C{i:02d}" for i in range(n)]
    x_tiny = np.linspace(0.0, 1e-13, n)
    y_tiny = 5.0 + 1e13 * x_tiny + rng.normal(0, 0.02, n)
    s_tiny = pd.DataFrame({"sample_id": sids_c, "replicate_unit_id": sids_c, "x": x_tiny})
    m_tiny = pd.DataFrame([y_tiny], index=["ENSMUSG00000042406"], columns=sids_c)
    root_t, ds_t = _make_dataset(tmp_path, "B4TINY", "c", s_tiny, m_tiny, _base_contrast("B4TINY", "c", "continuous", "x"))
    run_dataset_models(ds_t, tmp_path / "out_b4tiny", repo_root=root_t, execute_untrusted=True)
    m1_t = pd.read_parquet(tmp_path / "out_b4tiny" / "B4TINY.c.parquet")
    m1_t = m1_t[m1_t["model_id"] == "m1_replicate_adjusted"].iloc[0]
    x_sc = (x_tiny - np.mean(x_tiny)) / np.std(x_tiny)
    res_sc = sm.OLS(y_tiny, np.column_stack([np.ones(n), x_sc])).fit()
    assert m1_t["model_status"] == "estimable"
    assert float(m1_t["effect"]) == pytest.approx(float(res_sc.params[1]) / float(np.std(x_tiny)), rel=1e-9)
    assert float(m1_t["p_value"]) == pytest.approx(float(res_sc.pvalues[1]), rel=1e-9)

    # Constant predictor within floating-point noise (1.0 + 1e-15) still flagged as zero variance
    s_const = pd.DataFrame({"sample_id": sids_c, "replicate_unit_id": sids_c, "x": 1.0 + np.linspace(0.0, 1e-15, n)})
    root_k, ds_k = _make_dataset(tmp_path, "B4CONST", "c", s_const, m_tiny, _base_contrast("B4CONST", "c", "continuous", "x"))
    rec_k = run_dataset_models(ds_k, tmp_path / "out_b4const", repo_root=root_k, execute_untrusted=True)
    assert any("zero_variance_predictor" in f for f in rec_k["soft_flags"])
    obs_k = pd.read_parquet(tmp_path / "out_b4const" / "B4CONST.c.parquet")
    m1_k = obs_k[obs_k["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
    assert set(m1_k["model_status"]) == {"not_estimable_zero_variance"}


def test_b5_multicontrast_out_of_contrast_text_and_negative_dose(tmp_path: Path) -> None:
    rng = np.random.default_rng(605)
    sids = [f"S{i:02d}" for i in range(25)]
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "arm": ["A"] * 3 + ["B"] * 3 + ["trt"] * 5 + ["ctl"] * 5 + ["dose_arm"] * 9,
            "day": ["baseline"] * 6 + ["0", "2", "4", "6", "8", "0", "2", "4", "6", "8"] + ["not_tc"] * 9,
            "dose": ["N/A"] * 6 + [-1.0] * 10 + [0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 10.0, 10.0, 10.0],
        }
    )
    mat = pd.DataFrame([rng.normal(5.0, 0.5, len(sids))], index=["ENSMUSG00000042406"], columns=sids)
    c1 = _base_contrast("B5MC", "c1", "two_group", "arm", case_value="A", reference_value="B")
    c2 = _base_contrast("B5MC", "c2", "time_course", "arm", time_column="day", case_value="trt", reference_value="ctl")
    c3 = _base_contrast("B5MC", "c3", "dose_response", "dose", levels=["0", "1", "10"], reference_value="0")
    root, ds = _make_dataset(tmp_path, "B5MC", "c1", samples, mat, c1)
    (ds / "contrasts" / "c2.yaml").write_text(yaml.safe_dump(c2, sort_keys=False), encoding="utf-8")
    (ds / "contrasts" / "c3.yaml").write_text(yaml.safe_dump(c3, sort_keys=False), encoding="utf-8")
    run_dataset_models(ds, tmp_path / "out_b5", repo_root=root, execute_untrusted=True)
    for cname in ("c1", "c2", "c3"):
        obs = pd.read_parquet(tmp_path / "out_b5" / f"B5MC.{cname}.parquet")
        assert set(obs.loc[obs["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}


def test_f1_signature_insufficient_df_and_dose_response_anova(tmp_path: Path) -> None:
    rng = np.random.default_rng(606)
    # 1. Signature & molecular rows align on insufficient_df_not_estimable -> LOW_N_STATUS with descriptive effect
    sids6 = [f"V{i}" for i in range(6)]
    x6 = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    s6 = pd.DataFrame(
        {
            "sample_id": sids6,
            "replicate_unit_id": sids6,
            "x": x6,
            "batch": ["B1", "B2", "B3", "B1", "B2", "B3"],
            "depth": [1.0, 1.4, 0.9, 1.8, 1.2, 1.6],
        }
    )
    m6 = pd.DataFrame(
        [1.0 + 2.0 * x6 + rng.normal(0, 0.05, 6), 3.0 - 1.0 * x6 + rng.normal(0, 0.05, 6)],
        index=["ENSMUSG00000042406", "ENSMUSG00000025902"],
        columns=sids6,
    )
    root_s, ds_s = _make_dataset(
        tmp_path, "F1SIG", "c", s6, m6, _base_contrast("F1SIG", "c", "continuous", "x"), declared_scale="phenotype_measurements"
    )
    sig_dir = root_s / "signatures"
    sig_dir.unlink()
    sig_dir.mkdir()
    (sig_dir / "sig_test.yaml").write_text(
        yaml.safe_dump(
            {
                "signature_id": "SIG_F1",
                "members": [
                    {"feature_id": "ENSMUSG00000042406", "weight": 1.0},
                    {"feature_id": "ENSMUSG00000025902", "weight": -1.0},
                ],
            }
        ),
        encoding="utf-8",
    )
    run_dataset_models(ds_s, tmp_path / "out_f1s", repo_root=root_s, execute_untrusted=True)
    obs_s = pd.read_parquet(tmp_path / "out_f1s" / "F1SIG.c.parquet")
    m1_s = obs_s[obs_s["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")
    assert set(m1_s["model_status"]) == {LOW_N_STATUS}
    assert np.isfinite(float(m1_s.loc["SIG_F1", "effect"]))
    assert pd.isna(m1_s.loc["SIG_F1", "p_value"]) and pd.isna(m1_s.loc["SIG_F1", "q_value"])
    assert m1_s.loc["SIG_F1", "covariates_included"] == "[]"

    # 2. dose_response signature emits omnibus ANOVA F stats matching sm.OLS
    doses = np.repeat([0.0, 1.0, 10.0, 100.0], 3)
    sids_d = [f"D{i:02d}" for i in range(len(doses))]
    s_d = pd.DataFrame({"sample_id": sids_d, "replicate_unit_id": sids_d, "dose": doses})
    y0 = 2.0 + 0.7 * np.log1p(doses) + rng.normal(0, 0.05, len(doses))
    y1 = 4.0 - 0.3 * np.log1p(doses) + rng.normal(0, 0.05, len(doses))
    m_d = pd.DataFrame([y0, y1], index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids_d)
    root_d, ds_d = _make_dataset(
        tmp_path, "F1DOSE", "d", s_d, m_d, _base_contrast("F1DOSE", "d", "dose_response", "dose", reference_value="0")
    )
    (root_d / "signatures").unlink()
    (root_d / "signatures").symlink_to(sig_dir)
    run_dataset_models(ds_d, tmp_path / "out_f1d", repo_root=root_d, execute_untrusted=True)
    obs_d = pd.read_parquet(tmp_path / "out_f1d" / "F1DOSE.d.parquet")
    sig_d = obs_d[(obs_d["model_id"] == "m1_replicate_adjusted") & (obs_d["feature_id"] == "SIG_F1")].iloc[0]
    comp = 0.5 * (y0 - y1)
    X_full = np.column_stack([np.ones(len(doses)), (doses == 1.0).astype(float), (doses == 10.0).astype(float), (doses == 100.0).astype(float)])
    f_exp, p_exp, df1_exp = sm.OLS(comp, X_full).fit().compare_f_test(sm.OLS(comp, np.ones((len(doses), 1))).fit())
    assert int(sig_d["omnibus_df1"]) == int(df1_exp) == 3
    assert float(sig_d["omnibus_f_stat"]) == pytest.approx(float(f_exp), rel=1e-9)
    assert float(sig_d["omnibus_p_value"]) == pytest.approx(float(p_exp), rel=1e-9)


def test_f2_repeated_rep_time_batch_consistency_and_n_clusters_df(tmp_path: Path) -> None:
    rng = np.random.default_rng(607)
    reg = Registry.load(EXAMPLES_ROOT)
    # 1. repeated_rep_time with varying batch across technical lanes sharing (replicate_unit_id, day)
    s_rl = pd.DataFrame(
        {
            "sample_id": [f"RL{i:02d}" for i in range(24)],
            "replicate_unit_id": np.repeat([f"U{i}" for i in range(6)], 4),
            "day": np.tile([0.0, 0.0, 2.0, 2.0], 6),
            "batch": ["B1", "B2"] * 12,
        }
    )
    m_rl = pd.DataFrame([rng.normal(5.0, 0.5, 24)], index=["ENSMUSG00000042406"], columns=list(s_rl["sample_id"]))
    c_rl = _base_contrast("F2RL", "tc", "time_course", "day", time_column="day")
    _, ds_rl = _make_dataset(tmp_path, "F2RL", "tc", s_rl, m_rl, c_rl)
    man_rl = yaml.safe_load((ds_rl / "manifest.yaml").read_text(encoding="utf-8"))
    res_rl, _ = check_dataset_tables(man_rl, [c_rl], s_rl, m_rl, reg)
    assert not res_rl.passed and any("batch" in e for e in res_rl.hard_errors)

    # 2. Longitudinal two-arm with n_clusters == p_m1 == 6 -> insufficient_df flag emitted
    s_k6 = pd.DataFrame(
        {
            "sample_id": [f"K{i:02d}" for i in range(24)],
            "replicate_unit_id": [f"K{i:02d}" for i in range(24)],
            "donor_pool_id": np.repeat([f"D{i}" for i in range(6)], 4),
            "treatment": np.repeat(["trt", "ctl"], 12),
            "day": np.tile([0.0, 2.0, 4.0, 6.0], 6),
            "batch": np.repeat(["B1", "B2", "B1", "B2", "B1", "B2"], 4),
            "sex": np.repeat(["female", "male", "female", "male", "male", "female"], 4),
        }
    )
    y_k6 = 2.0 + 0.5 * (s_k6["treatment"] == "trt").to_numpy(dtype=float) * s_k6["day"].to_numpy() + rng.normal(0, 0.2, 24)
    m_k6 = pd.DataFrame([y_k6], index=["ENSMUSG00000042406"], columns=list(s_k6["sample_id"]))
    c_k6 = _base_contrast("F2K6", "tc", "time_course", "treatment", time_column="day", case_value="trt", reference_value="ctl")
    root_k6, ds_k6 = _make_dataset(tmp_path, "F2K6", "tc", s_k6, m_k6, c_k6)
    rec_k6 = run_dataset_models(ds_k6, tmp_path / "out_f2k6", repo_root=root_k6, execute_untrusted=True)
    assert any("insufficient_df" in f for f in rec_k6["soft_flags"])
    obs_k6 = pd.read_parquet(tmp_path / "out_f2k6" / "F2K6.tc.parquet").set_index("model_id")
    assert obs_k6.loc["m0_author", "model_status"] == "estimable"
    assert obs_k6.loc["m1_replicate_adjusted", "model_status"] == LOW_N_STATUS


def test_f3_schema_requires_arms_for_two_group_and_survival() -> None:
    tg_missing = _base_contrast("D1", "tg", "two_group", "treatment")
    assert load_and_validate(tg_missing, "contrast.schema.json", REPO_ROOT) != []
    assert load_and_validate({**tg_missing, "case_value": None, "reference_value": "ctl"}, "contrast.schema.json", REPO_ROOT) != []
    assert load_and_validate({**tg_missing, "case_value": "trt", "reference_value": "ctl"}, "contrast.schema.json", REPO_ROOT) == []

    surv_missing = _base_contrast("D1", "sv", "survival", "treatment", case_value="trt")
    assert load_and_validate(surv_missing, "contrast.schema.json", REPO_ROOT) != []
    assert load_and_validate({**surv_missing, "reference_value": "ctl"}, "contrast.schema.json", REPO_ROOT) == []


def test_f4_single_feature_extreme_scale_ratio_matches_scaled_ols(tmp_path: Path) -> None:
    rng = np.random.default_rng(608)
    n = 12
    sids = [f"S{i:02d}" for i in range(n)]
    x = np.linspace(0.0, 1e-6, n)
    depth = np.linspace(1e7, 2e7, n) + rng.normal(0, 1e4, n)
    y_full = 5.0 + 1e5 * x + 1e-7 * depth + rng.normal(0, 0.05, n)
    y_partial = y_full.copy()
    y_partial[3] = np.nan  # forces _fit_single_feature_extended path
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "x": x, "depth": depth})
    mat = pd.DataFrame([y_full, y_partial], index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids)
    root, ds = _make_dataset(tmp_path, "F4SC", "c", samples, mat, _base_contrast("F4SC", "c", "continuous", "x"))
    run_dataset_models(ds, tmp_path / "out_f4", repo_root=root, execute_untrusted=True)
    obs = pd.read_parquet(tmp_path / "out_f4" / "F4SC.c.parquet")
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")

    mask = np.isfinite(y_partial)
    xm = (x[mask] - np.mean(x[mask])) / np.std(x[mask])
    dm = (depth[mask] - np.mean(depth[mask])) / np.std(depth[mask])
    res_sc = sm.OLS(y_partial[mask], np.column_stack([np.ones(mask.sum()), xm, dm])).fit()
    assert float(m1.loc["ENSMUSG00000025902", "effect"]) == pytest.approx(float(res_sc.params[1]) / float(np.std(x[mask])), rel=1e-9)
    assert float(m1.loc["ENSMUSG00000025902", "p_value"]) == pytest.approx(float(res_sc.pvalues[1]), rel=1e-9)

    # Clustered longitudinal path through _fit_single_feature_extended with extreme scale ratio
    donors = np.repeat([f"D{i}" for i in range(6)], 3)
    sids_cl = [f"L{i:02d}" for i in range(18)]
    t_cl = np.tile([0.0, 1e-6, 2e-6], 6)
    d_cl = np.linspace(1e7, 2e7, 18) + rng.normal(0, 1e4, 18)
    y_cl = 4.0 + 1e5 * t_cl + 1e-7 * d_cl + rng.normal(0, 0.05, 18)
    s_cl = pd.DataFrame({"sample_id": sids_cl, "replicate_unit_id": sids_cl, "donor_pool_id": donors, "day": t_cl, "depth": d_cl})
    m_cl = pd.DataFrame([y_cl], index=["ENSMUSG00000042406"], columns=sids_cl)
    root_cl, ds_cl = _make_dataset(
        tmp_path, "F4CL", "tc", s_cl, m_cl, _base_contrast("F4CL", "tc", "time_course", "day", time_column="day")
    )
    run_dataset_models(ds_cl, tmp_path / "out_f4cl", repo_root=root_cl, execute_untrusted=True)
    m1_cl = pd.read_parquet(tmp_path / "out_f4cl" / "F4CL.tc.parquet")
    m1_cl = m1_cl[m1_cl["model_id"] == "m1_replicate_adjusted"].iloc[0]
    t_sc = (t_cl - np.mean(t_cl)) / np.std(t_cl)
    d_sc = (d_cl - np.mean(d_cl)) / np.std(d_cl)
    res_cl_sc = sm.OLS(y_cl, np.column_stack([np.ones(18), t_sc, d_sc])).fit(
        cov_type="cluster", cov_kwds={"groups": donors}, use_t=True
    )
    assert float(m1_cl["effect"]) == pytest.approx(float(res_cl_sc.params[1]) / float(np.std(t_cl)), rel=1e-9)
    assert float(m1_cl["p_value"]) == pytest.approx(float(res_cl_sc.pvalues[1]), rel=1e-9)


def test_f5_multi_level_raw_counts_large_one_way_shift(tmp_path: Path) -> None:
    rng = np.random.default_rng(609)
    n_genes = 1100
    fids = [f"ENSMUSG{i:011d}" for i in range(n_genes)]
    geno = np.repeat(["WT", "HET", "KO"], 3)
    sids = [f"G{i:02d}" for i in range(len(geno))]
    batch = ["B1", "B2", "B3"] * 3
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "genotype": geno, "batch": batch})

    counts = rng.integers(80, 120, size=(n_genes, len(geno))).astype(float)
    # 40% of genes increase by spread 1.5..4.0 log2 in KO while 60% stay unchanged -> neither method centres unchanged bulk within 0.15 log2
    up_lfc = rng.uniform(1.5, 4.0, size=440)
    counts[:440, geno == "KO"] *= (2.0 ** up_lfc)[:, None]
    counts[:440, geno == "HET"] *= (2.0 ** (0.5 * up_lfc))[:, None]
    mat = pd.DataFrame(np.round(counts), index=fids, columns=sids)

    cdoc = _base_contrast("F5SHIFT", "ml", "multi_level", "genotype", levels=["WT", "HET", "KO"], case_value="KO", reference_value="WT")
    root, ds = _make_dataset(tmp_path, "F5SHIFT", "ml", samples, mat, cdoc, declared_scale="raw_counts")
    run_dataset_models(ds, tmp_path / "out_f5", repo_root=root, execute_untrusted=True)
    obs = pd.read_parquet(tmp_path / "out_f5" / "F5SHIFT.ml.parquet")
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"]
    assert set(m1["normalization_flag"]) == {"large_one_way_shift"}
    assert set(m1["model_status"]) == {"estimable_normalization_uncertain"}
    assert set(m1["covariates_included"]) == {'["batch"]'}


def test_r2_b1_technical_replicates_across_extended_types(tmp_path: Path) -> None:
    rng = np.random.default_rng(701)
    reg = Registry.load(EXAMPLES_ROOT)

    # 1. continuous with 6 biological replicate units x 2 technical lanes = 12 samples
    sids_6x2 = [f"C{i:02d}" for i in range(12)]
    reps_6x2 = np.repeat([f"U{i}" for i in range(6)], 2)
    x_6x2 = np.repeat([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], 2)
    s_cont = pd.DataFrame({"sample_id": sids_6x2, "replicate_unit_id": reps_6x2, "x": x_6x2, "batch": np.repeat(["B1", "B2"], 6)})
    m_cont = pd.DataFrame([2.0 + 0.5 * x_6x2 + rng.normal(0, 0.05, 12)], index=["ENSMUSG00000042406"], columns=sids_6x2)
    c_cont = _base_contrast("R2C", "c", "continuous", "x")
    root_c, ds_c = _make_dataset(tmp_path, "R2C", "c", s_cont, m_cont, c_cont)
    run_dataset_models(ds_c, tmp_path / "out_r2c", repo_root=root_c, execute_untrusted=True)
    obs_c = pd.read_parquet(tmp_path / "out_r2c" / "R2C.c.parquet")
    m1_c = obs_c[obs_c["model_id"] == "m1_replicate_adjusted"].iloc[0]
    assert m1_c["model_status"] == "estimable"
    assert int(m1_c["n_units_total"]) == 6

    # Varying predictor across technical lanes still fails loudly without crashing
    s_cont_bad = s_cont.copy()
    s_cont_bad["x"] = [1.0, 2.0] * 6
    res_c_bad, _ = check_dataset_tables(yaml.safe_load((ds_c / "manifest.yaml").read_text()), [c_cont], s_cont_bad, m_cont, reg)
    assert not res_c_bad.passed and any("varies across technical lanes" in e for e in res_c_bad.hard_errors)

    # 2. dose_response with 9 biological replicate units (3 per dose) x 2 technical lanes = 18 samples
    sids_9x2 = [f"D{i:02d}" for i in range(18)]
    reps_9x2 = np.repeat([f"DU{i}" for i in range(9)], 2)
    doses_9x2 = np.repeat([0.0, 1.0, 10.0], 6)
    s_dose = pd.DataFrame({"sample_id": sids_9x2, "replicate_unit_id": reps_9x2, "dose": doses_9x2})
    m_dose = pd.DataFrame([3.0 + 0.4 * np.log1p(doses_9x2) + rng.normal(0, 0.05, 18)], index=["ENSMUSG00000042406"], columns=sids_9x2)
    c_dose = _base_contrast("R2D", "d", "dose_response", "dose", reference_value="0")
    root_d, ds_d = _make_dataset(tmp_path, "R2D", "d", s_dose, m_dose, c_dose)
    run_dataset_models(ds_d, tmp_path / "out_r2d", repo_root=root_d, execute_untrusted=True)
    obs_d = pd.read_parquet(tmp_path / "out_r2d" / "R2D.d.parquet")
    m1_d = obs_d[obs_d["model_id"] == "m1_replicate_adjusted"].iloc[0]
    assert m1_d["model_status"] == "estimable"
    assert int(m1_d["n_units_total"]) == 9 and int(m1_d["omnibus_df1"]) == 2

    # 3. multi_level with 9 biological replicate units (3 per level) x 2 technical lanes = 18 samples
    geno_9x2 = np.repeat(["WT", "HET", "KO"], 6)
    s_ml = pd.DataFrame({"sample_id": sids_9x2, "replicate_unit_id": reps_9x2, "geno": geno_9x2})
    m_ml = pd.DataFrame([4.0 + 0.8 * (geno_9x2 == "KO") + rng.normal(0, 0.05, 18)], index=["ENSMUSG00000042406"], columns=sids_9x2)
    c_ml = _base_contrast("R2M", "ml", "multi_level", "geno", levels=["WT", "HET", "KO"], case_value="KO", reference_value="WT")
    root_m, ds_m = _make_dataset(tmp_path, "R2M", "ml", s_ml, m_ml, c_ml)
    run_dataset_models(ds_m, tmp_path / "out_r2m", repo_root=root_m, execute_untrusted=True)
    obs_m = pd.read_parquet(tmp_path / "out_r2m" / "R2M.ml.parquet")
    m1_m = obs_m[obs_m["model_id"] == "m1_replicate_adjusted"].iloc[0]
    assert m1_m["model_status"] == "estimable"
    assert int(m1_m["n_units_total"]) == 9 and int(m1_m["omnibus_df1"]) == 2

    # 4. time_course with donor_pool_id and technical lanes per (donor, timepoint) replicate_unit_id
    n_subj = 6
    sids_tc = [f"T{i:02d}" for i in range(n_subj * 2 * 2)]
    reps_tc = np.repeat([f"TU{i}" for i in range(n_subj * 2)], 2)
    donors_tc = np.repeat([f"D{i}" for i in range(n_subj)], 4)
    days_tc = np.repeat(np.tile([0.0, 2.0], n_subj), 2)
    s_tc = pd.DataFrame({"sample_id": sids_tc, "replicate_unit_id": reps_tc, "donor_pool_id": donors_tc, "day": days_tc})
    m_tc = pd.DataFrame([1.0 + 0.6 * days_tc + rng.normal(0, 0.05, len(sids_tc))], index=["ENSMUSG00000042406"], columns=sids_tc)
    c_tc = _base_contrast("R2T", "tc", "time_course", "day", time_column="day")
    root_t, ds_t = _make_dataset(tmp_path, "R2T", "tc", s_tc, m_tc, c_tc)
    run_dataset_models(ds_t, tmp_path / "out_r2t", repo_root=root_t, execute_untrusted=True)
    obs_t = pd.read_parquet(tmp_path / "out_r2t" / "R2T.tc.parquet")
    m1_t = obs_t[obs_t["model_id"] == "m1_replicate_adjusted"].iloc[0]
    assert m1_t["model_status"] == "estimable"
    assert int(m1_t["n_units_total"]) == 12
    assert bool(m1_t["cluster_robust_se"]) is True


def test_r2_f1_time_course_group_column_lane_consistency(tmp_path: Path) -> None:
    rng = np.random.default_rng(702)
    reg = Registry.load(EXAMPLES_ROOT)
    s_arm = pd.DataFrame(
        {
            "sample_id": [f"TA{i:02d}" for i in range(24)],
            "replicate_unit_id": np.repeat([f"U{i}" for i in range(6)], 4),
            "day": np.tile([0.0, 0.0, 2.0, 2.0], 6),
            "treatment": ["trt", "ctl"] * 12,
        }
    )
    m_arm = pd.DataFrame([rng.normal(5.0, 0.5, 24)], index=["ENSMUSG00000042406"], columns=list(s_arm["sample_id"]))
    c_arm = _base_contrast("R2TA", "tc", "time_course", "treatment", time_column="day", case_value="trt", reference_value="ctl")
    _, ds_arm = _make_dataset(tmp_path, "R2TA", "tc", s_arm, m_arm, c_arm)
    res_arm, _ = check_dataset_tables(yaml.safe_load((ds_arm / "manifest.yaml").read_text()), [c_arm], s_arm, m_arm, reg)
    assert not res_arm.passed
    assert any("group_column 'treatment'" in e for e in res_arm.hard_errors)


def test_r2_f2_donor_pool_id_sentinel_strings_fail_loudly(tmp_path: Path) -> None:
    rng = np.random.default_rng(703)
    reg = Registry.load(EXAMPLES_ROOT)
    sids = [f"S{i:02d}" for i in range(12)]
    days = [0.0, 2.0] * 6
    s_df = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "donor_pool_id": ["D1", "D1", "D2", "D2", "D3", "D3", "nan", "NaN", "NA", "none", "n/a", "NULL"],
            "day": days,
        }
    )
    m_df = pd.DataFrame([rng.normal(5.0, 0.2, 12)], index=["ENSMUSG00000042406"], columns=sids)
    cdoc = _base_contrast("R2SENT", "tc", "time_course", "day", time_column="day")
    _, ds = _make_dataset(tmp_path, "R2SENT", "tc", s_df, m_df, cdoc)
    res, _ = check_dataset_tables(yaml.safe_load((ds / "manifest.yaml").read_text()), [cdoc], s_df, m_df, reg)
    assert not res.passed and any("donor_pool_id" in e for e in res.hard_errors)


def test_r4_b2_missing_predictor_and_group_samples_flagged_and_recorded(tmp_path: Path) -> None:
    rng = np.random.default_rng(801)
    sids = [f"S{i:02d}" for i in range(12)]
    x = np.linspace(1.0, 12.0, 12).astype(object)
    x[[1, 4, 7]] = ""
    mat = pd.DataFrame(rng.normal(5.0, 1.0, (2, 12)), index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids)

    s_cont = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "grp": "c", "x": x})
    c_cont = _base_contrast("R4B2C", "c", "continuous", "grp", predictor_column="x")
    root_c, ds_c = _make_dataset(tmp_path, "R4B2C", "c", s_cont, mat, c_cont)
    rec_c = run_dataset_models(ds_c, tmp_path / "out_r4b2c", repo_root=root_c, execute_untrusted=True)
    assert any(
        "design_note[R4B2C.c]: samples_missing_predictor (3 of 12:" in f and "S01" in f and "S04" in f and "S07" in f
        for f in rec_c["soft_flags"]
    )
    assert rec_c["info"]["extended_missing_samples"]["R4B2C.c"]["n_missing"] == 3
    assert rec_c["info"]["extended_missing_samples"]["R4B2C.c"]["sample_ids"] == ["S01", "S04", "S07"]

    s_tc = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "day": x})
    c_tc = _base_contrast("R4B2T", "tc", "time_course", "day", time_column="day")
    root_t, ds_t = _make_dataset(tmp_path, "R4B2T", "tc", s_tc, mat, c_tc)
    rec_t = run_dataset_models(ds_t, tmp_path / "out_r4b2t", repo_root=root_t, execute_untrusted=True)
    assert any("design_note[R4B2T.tc]: samples_missing_predictor (3 of 12:" in f for f in rec_t["soft_flags"])

    geno = ["WT"] * 4 + ["HET"] * 3 + ["KO"] * 4 + [""]
    s_ml = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "geno": geno})
    c_ml = _base_contrast("R4B2M", "ml", "multi_level", "geno", case_value="KO", reference_value="WT")
    root_m, ds_m = _make_dataset(tmp_path, "R4B2M", "ml", s_ml, mat, c_ml)
    rec_m = run_dataset_models(ds_m, tmp_path / "out_r4b2m", repo_root=root_m, execute_untrusted=True)
    assert any("design_note[R4B2M.ml]: samples_missing_group (1 of 12: S11)" in f for f in rec_m["soft_flags"])


def test_r4_b3_f3_multi_level_omnibus_only_and_t_stat_guard(tmp_path: Path) -> None:
    rng = np.random.default_rng(802)
    geno = np.repeat(["WT", "HET", "KO"], 4)
    sids = [f"G{i:02d}" for i in range(12)]
    batch = ["B1", "B2"] * 6
    y0 = 5.0 + 1.1 * (geno == "KO") + 0.5 * (geno == "HET") + 0.3 * (np.array(batch) == "B2") + rng.normal(0, 0.2, 12)
    y1 = rng.normal(4.0, 0.5, 12)
    mat = pd.DataFrame([y0, y1], index=["ENSMUSG00000042406", "ENSMUSG00000025902"], columns=sids)
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "geno": geno, "batch": batch})

    cdoc = _base_contrast("R4B3", "ml", "multi_level", "geno")
    root, ds = _make_dataset(tmp_path, "R4B3", "ml", samples, mat, cdoc)
    rec = run_dataset_models(ds, tmp_path / "out_r4b3", repo_root=root, execute_untrusted=True)
    assert any("multi_level_omnibus_only" in f for f in rec["soft_flags"])

    obs = pd.read_parquet(tmp_path / "out_r4b3" / "R4B3.ml.parquet")
    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    assert set(m1["model_status"]) == {"omnibus_only"}
    assert set(m1["test_name"]) == {"ols_multi_level_anova_f"}
    assert set(m1["covariates_included"]) == {'["batch"]'}
    assert m1["effect"].isna().all() and m1["std_error"].isna().all()
    assert m1["p_value"].isna().all() and m1["q_value"].isna().all() and m1["z_stat"].isna().all()

    X_full = np.column_stack([np.ones(12), (geno == "KO").astype(float), (geno == "HET").astype(float), (np.array(batch) == "B2").astype(float)])
    X_red = np.column_stack([np.ones(12), (np.array(batch) == "B2").astype(float)])
    f_exp, p_exp, df1_exp = sm.OLS(y0, X_full).fit().compare_f_test(sm.OLS(y0, X_red).fit())
    assert float(m1.loc["ENSMUSG00000042406", "omnibus_f_stat"]) == pytest.approx(float(f_exp), rel=1e-9)
    assert float(m1.loc["ENSMUSG00000042406", "omnibus_p_value"]) == pytest.approx(float(p_exp), rel=1e-9)
    assert int(m1.loc["ENSMUSG00000042406", "omnibus_df1"]) == int(df1_exp) == 2

    repro_omni = classify_claim_reproduction(
        "increase",
        None,
        {"log2fc": 1.1},
        float(m1.loc["ENSMUSG00000042406", "effect"]),
        float(m1.loc["ENSMUSG00000042406", "std_error"]),
        observed_p_value=float(m1.loc["ENSMUSG00000042406", "p_value"]),
        effect_metric=str(m1.loc["ENSMUSG00000042406", "effect_metric"]),
        model_status=str(m1.loc["ENSMUSG00000042406", "model_status"]),
        measured=True,
        link_status="verified",
        link_type="same_experiment",
        modality_match="same",
        context_match="exact",
        test_name=str(m1.loc["ENSMUSG00000042406", "test_name"]),
    )
    assert repro_omni["direction_agreement"] == "not_comparable"
    assert repro_omni["reproduction_status"] == "not_computable"

    # F3: pairwise multi_level skips unpaired t-statistic reconstruction while keeping log2FC effect comparison
    repro_t = classify_claim_reproduction(
        "increase",
        None,
        {"test": "unpaired t-test", "t_value": 4.2},
        1.1,
        0.25,
        observed_p_value=0.002,
        effect_metric="log2FC",
        model_status="estimable",
        measured=True,
        link_status="verified",
        link_type="same_experiment",
        modality_match="same",
        context_match="exact",
        test_name="ols_multi_level_contrast_and_anova_f",
    )
    assert repro_t["reproduction_status"] == "not_computable"
    assert "pools variance" in repro_t["detail"]


def test_r4_b4_f6_per_feature_low_n_and_missing_level(tmp_path: Path) -> None:
    rng = np.random.default_rng(803)
    sids = [f"F{i:02d}" for i in range(12)]
    geno = np.repeat(["WT", "HET", "KO"], 4)
    y_low = rng.normal(5.0, 0.4, 12)
    y_low[[8, 9, 10]] = np.nan  # KO has 1 finite unit
    y_miss = rng.normal(5.0, 0.4, 12)
    y_miss[4:8] = np.nan  # HET has 0 finite units
    y_full = rng.normal(5.0, 0.4, 12)
    mat_ml = pd.DataFrame(
        [y_low, y_miss, y_full],
        index=["ENSMUSG00000042406", "ENSMUSG00000025902", "ENSMUSG00000029580"],
        columns=sids,
    )
    s_ml = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "geno": geno})
    c_ml = _base_contrast("R4B4ML", "ml", "multi_level", "geno", case_value="KO", reference_value="WT")
    root_m, ds_m = _make_dataset(tmp_path, "R4B4ML", "ml", s_ml, mat_ml, c_ml)
    run_dataset_models(ds_m, tmp_path / "out_r4b4ml", repo_root=root_m, execute_untrusted=True)
    m1_m = pd.read_parquet(tmp_path / "out_r4b4ml" / "R4B4ML.ml.parquet")
    m1_m = m1_m[m1_m["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")
    assert m1_m.loc["ENSMUSG00000042406", "model_status"] == LOW_N_STATUS
    assert pd.isna(m1_m.loc["ENSMUSG00000042406", "p_value"])
    assert np.isfinite(float(m1_m.loc["ENSMUSG00000042406", "effect"]))
    assert m1_m.loc["ENSMUSG00000025902", "model_status"] == "not_estimable_missing_level"
    assert pd.isna(m1_m.loc["ENSMUSG00000025902", "effect"])
    assert m1_m.loc["ENSMUSG00000029580", "model_status"] == "estimable"

    # dose_response per-feature low-n
    dose = np.repeat([0.0, 1.0, 10.0], 4)
    s_d = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "dose": dose})
    c_d = _base_contrast("R4B4D", "d", "dose_response", "dose", reference_value="0")
    root_d, ds_d = _make_dataset(tmp_path, "R4B4D", "d", s_d, mat_ml.iloc[[0, 2]], c_d)
    run_dataset_models(ds_d, tmp_path / "out_r4b4d", repo_root=root_d, execute_untrusted=True)
    m1_d = pd.read_parquet(tmp_path / "out_r4b4d" / "R4B4D.d.parquet")
    m1_d = m1_d[m1_d["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")
    assert m1_d.loc["ENSMUSG00000042406", "model_status"] == LOW_N_STATUS
    assert pd.isna(m1_d.loc["ENSMUSG00000042406", "p_value"]) and pd.isna(m1_d.loc["ENSMUSG00000042406", "omnibus_p_value"])
    assert m1_d.loc["ENSMUSG00000029580", "model_status"] == "estimable"

    # two-arm time_course per-feature low-n (2 finite units across 2 timepoints in trt -> descriptive interaction slope)
    arm = np.repeat(["trt", "ctl"], 6)
    day = np.tile([0.0, 2.0, 4.0], 4)
    y_tc_low = rng.normal(5.0, 0.3, 12)
    y_tc_low[0:4] = np.nan  # trt has 2 finite units at day 2.0 and 4.0 (< 3)
    mat_tc = pd.DataFrame([y_tc_low, y_full], index=["ENSMUSG00000042406", "ENSMUSG00000029580"], columns=sids)
    s_tc = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "arm": arm, "day": day})
    c_tc = _base_contrast("R4B4TC", "tc", "time_course", "arm", time_column="day", case_value="trt", reference_value="ctl")
    root_t, ds_t = _make_dataset(tmp_path, "R4B4TC", "tc", s_tc, mat_tc, c_tc)
    run_dataset_models(ds_t, tmp_path / "out_r4b4tc", repo_root=root_t, execute_untrusted=True)
    m1_t = pd.read_parquet(tmp_path / "out_r4b4tc" / "R4B4TC.tc.parquet")
    m1_t = m1_t[m1_t["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")
    assert m1_t.loc["ENSMUSG00000042406", "model_status"] == LOW_N_STATUS
    assert pd.isna(m1_t.loc["ENSMUSG00000042406", "p_value"])
    assert m1_t.loc["ENSMUSG00000029580", "model_status"] == "estimable"


def test_r4_f4_f7_f8_author_cell_donor_lookup_and_dose_target_float(tmp_path: Path) -> None:
    rng = np.random.default_rng(804)
    reg = Registry.load(EXAMPLES_ROOT)
    n = 12
    sids = [f"A{i:02d}" for i in range(n)]
    doses = np.repeat([0.0, 1.0, 10.0, 100.0], 3)
    y_target = np.repeat([8.0, 7.5, 7.0, 6.0], 3) + rng.normal(0, 0.05, n)
    s_d = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "dose": doses})
    mat_d = pd.DataFrame([y_target], index=["ENSMUSG00000042406"], columns=sids)

    # F4: author_model_spec.unit == "cell" on extended contrast emits author_model_not_reproduced
    c_cell = _base_contrast(
        "R4F4", "d", "dose_response", "dose", reference_value="0", author_model_spec={"unit": "cell"}
    )
    root_c, ds_c = _make_dataset(tmp_path, "R4F4", "d", s_d, mat_d, c_cell)
    rec_c = run_dataset_models(ds_c, tmp_path / "out_r4f4", repo_root=root_c, execute_untrusted=True)
    assert any("author_model_not_reproduced" in f for f in rec_c["soft_flags"])
    obs_c = pd.read_parquet(tmp_path / "out_r4f4" / "R4F4.d.parquet")
    assert set(obs_c.loc[obs_c["model_id"] == "m0_author", "model_status"]) == {"not_reproduced_per_cell"}
    assert obs_c.loc[obs_c["model_id"] == "m0_author", "effect"].isna().all()
    assert set(obs_c.loc[obs_c["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}

    # F8: float dose "100.0" matches case_value "100" in perturbation_target check
    c_pert = _base_contrast(
        "R4F8",
        "d",
        "dose_response",
        "dose",
        reference_value="0",
        case_value="100",
        variable={"kind": "knockdown", "target": "ENSMUSG00000042406"},
    )
    _, ds_p = _make_dataset(tmp_path, "R4F8", "d", s_d, mat_d, c_pert)
    man_p = yaml.safe_load((ds_p / "manifest.yaml").read_text(encoding="utf-8"))
    res_p, _ = check_dataset_tables(man_p, [c_pert], s_d, mat_d, reg)
    assert not any("perturbation_target" in nr for nr in res_p.not_run)

    # F7: cdoc["donor_pool_id"] is a pool ID value, not a column name lookup
    days = np.tile([0.0, 2.0, 4.0], 4)
    s_dp = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "cohort_tag": np.repeat(["P1", "P2"], 6), "day": days}
    )
    c_dp = _base_contrast("R4F7", "tc", "time_course", "day", time_column="day", donor_pool_id="cohort_tag")
    root_dp, ds_dp = _make_dataset(tmp_path, "R4F7", "tc", s_dp, mat_d, c_dp)
    run_dataset_models(ds_dp, tmp_path / "out_r4f7", repo_root=root_dp, execute_untrusted=True)
    obs_dp = pd.read_parquet(tmp_path / "out_r4f7" / "R4F7.tc.parquet")
    assert set(obs_dp.loc[obs_dp["model_id"] == "m1_replicate_adjusted", "cluster_robust_se"]) == {False}


def test_r4_f9_mutant_killers(tmp_path: Path) -> None:
    rng = np.random.default_rng(805)
    reg = Registry.load(EXAMPLES_ROOT)

    # 1. dose_transform_default_linear: omitted dose_transform defaults to log1p
    doses = np.repeat([0.0, 1.0, 10.0, 100.0], 3)
    sids_d = [f"D{i:02d}" for i in range(len(doses))]
    s_d = pd.DataFrame({"sample_id": sids_d, "replicate_unit_id": sids_d, "dose": doses})
    y_d = 2.0 + 0.8 * np.log1p(doses) + rng.normal(0, 0.05, len(doses))
    m_d = pd.DataFrame([y_d], index=["ENSMUSG00000042406"], columns=sids_d)
    c_def = _base_contrast("R4M1", "d", "dose_response", "dose", reference_value="0")
    root_d, ds_d = _make_dataset(tmp_path, "R4M1", "d", s_d, m_d, c_def)
    run_dataset_models(ds_d, tmp_path / "out_r4m1", repo_root=root_d, execute_untrusted=True)
    m1_d = pd.read_parquet(tmp_path / "out_r4m1" / "R4M1.d.parquet")
    m1_d = m1_d[m1_d["model_id"] == "m1_replicate_adjusted"].iloc[0]
    res_log1p = sm.OLS(y_d, np.column_stack([np.ones(len(doses)), np.log1p(doses)])).fit()
    assert m1_d["dose_transform"] == "log1p"
    assert m1_d["effect_metric"] == "dose_slope_log1p"
    assert float(m1_d["effect"]) == pytest.approx(float(res_log1p.params[1]), rel=1e-9)

    # 2. pseudorep_cell_allowed: repeated replicate_unit_id with unit_of_replication in {"cell", "well"} fails loudly
    s_rep = pd.DataFrame(
        {"sample_id": [f"P{i}" for i in range(6)], "replicate_unit_id": ["U0", "U0", "U1", "U2", "U3", "U4"], "x": [1.0, 1.0, 2.0, 3.0, 4.0, 5.0]}
    )
    m_rep = pd.DataFrame([np.arange(6, dtype=float)], index=["ENSMUSG00000042406"], columns=list(s_rep["sample_id"]))
    for unit_kind in ("cell", "well"):
        c_cell = _base_contrast(f"R4M2{unit_kind}", "c", "continuous", "x", unit_of_replication=unit_kind)
        _, ds_cell = _make_dataset(
            tmp_path,
            f"R4M2{unit_kind}",
            "c",
            s_rep,
            m_rep,
            c_cell,
            manifest_extra={"unit_of_replication": unit_kind},
        )
        man_cell = yaml.safe_load((ds_cell / "manifest.yaml").read_text(encoding="utf-8"))
        res_cell, _ = check_dataset_tables(man_cell, [c_cell], s_rep, m_rep, reg)
        assert not res_cell.passed and any("Pseudoreplication error" in e for e in res_cell.hard_errors)

    # 3. aggregate_mean_for_counts: longitudinal raw_counts with unequal lanes per (unit, time) sums rather than averages
    unit_list, day_list, sid_list = [], [], []
    lane_counts = []
    idx = 0
    for u in range(6):
        for t_val, n_lanes in ((0.0, 2), (2.0, 1), (4.0, 1)):
            for _ in range(n_lanes):
                sid_list.append(f"L{idx:02d}")
                unit_list.append(f"U{u}")
                day_list.append(t_val)
                lane_counts.append((u, t_val, n_lanes))
                idx += 1
    n_lanes_tot = len(sid_list)
    fids_rc = [
        "ENSMUSG00000042406",
        "ENSMUSG00000025902",
        "ENSMUSG00000029580",
        "ENSMUSG00000051951",
        "ENSMUSG00000033845",
        "ENSMUSG00000025903",
    ]
    mat_arr = np.zeros((len(fids_rc), n_lanes_tot), dtype=int)
    for j, (_, t_val, n_lanes) in enumerate(lane_counts):
        base = rng.integers(100, 300, size=len(fids_rc))
        # Target total counts per (unit, time): gene 0 increases with time; split across lanes when n_lanes == 2
        base[0] = int(round(100 * np.exp(0.4 * t_val)))
        mat_arr[:, j] = np.maximum(1, base // n_lanes)
    s_rc = pd.DataFrame({"sample_id": sid_list, "replicate_unit_id": unit_list, "day": day_list})
    m_rc = pd.DataFrame(mat_arr, index=fids_rc, columns=sid_list)
    c_rc = _base_contrast("R4M3", "tc", "time_course", "day", time_column="day")
    root_rc, ds_rc = _make_dataset(tmp_path, "R4M3", "tc", s_rc, m_rc, c_rc, declared_scale="raw_counts")
    run_dataset_models(ds_rc, tmp_path / "out_r4m3", repo_root=root_rc, execute_untrusted=True)
    obs_rc = pd.read_parquet(tmp_path / "out_r4m3" / "R4M3.tc.parquet")
    m1_rc = obs_rc[(obs_rc["model_id"] == "m1_replicate_adjusted") & (obs_rc["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    # Verify exact parity with summing raw counts per (replicate_unit_id, day)
    from a4b.models import _normalize_counts

    pb_keys = [f"{u}__{d}" for u, d in zip(unit_list, day_list)]
    pb_raw = m_rc.T.groupby(pb_keys, sort=False).sum().T
    pb_expr = _normalize_counts(pb_raw, "library_size")
    pb_days = np.array([float(k.split("__")[1]) for k in pb_raw.columns])
    pb_units = np.array([k.split("__")[0] for k in pb_raw.columns])
    res_rc = sm.OLS(pb_expr.loc["ENSMUSG00000042406"].to_numpy(), np.column_stack([np.ones(len(pb_days)), pb_days])).fit(
        cov_type="cluster", cov_kwds={"groups": pb_units}, use_t=True
    )
    assert float(m1_rc.loc["ENSMUSG00000042406", "effect"]) == pytest.approx(float(res_rc.params[1]), rel=1e-9)

    # 4. strict_numeric_allows_inf: inf predictor fails loudly
    with pytest.raises(ValueError, match="non-finite"):
        parse_strict_numeric(pd.Series([1.0, np.inf, 3.0]), "x")
    s_inf = pd.DataFrame({"sample_id": [f"I{i}" for i in range(6)], "replicate_unit_id": [f"I{i}" for i in range(6)], "x": [1.0, 2.0, np.inf, 4.0, 5.0, 6.0]})
    m_inf = pd.DataFrame([np.arange(6, dtype=float)], index=["ENSMUSG00000042406"], columns=list(s_inf["sample_id"]))
    c_inf = _base_contrast("R4M4", "c", "continuous", "x")
    _, ds_inf = _make_dataset(tmp_path, "R4M4", "c", s_inf, m_inf, c_inf)
    man_inf = yaml.safe_load((ds_inf / "manifest.yaml").read_text(encoding="utf-8"))
    res_inf, _ = check_dataset_tables(man_inf, [c_inf], s_inf, m_inf, reg)
    assert not res_inf.passed and any("non-finite" in e for e in res_inf.hard_errors)
