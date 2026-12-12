"""Build the self-contained open-licensed SQLite map release bundle (`a4b_map.sqlite`)."""

from __future__ import annotations

from a4b._common import (
    SAFE_ENTRY_REL_RE as _SAFE_ENTRY_REL_RE,
    collect_paper_first_commit_timestamps,
)
from a4b._sqlite import sqlite3
import csv
from datetime import datetime, timezone
import getpass
import hashlib
from importlib import resources
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from typing import Any

from a4b.map_postprocess import postprocess_claims_map
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import qualified_id, safe_yaml_load
from a4b.verification import (
    DEFAULT_VERIFICATION_STATUS,
    resolve_papers_verification_statuses,
    verification_label,
)

OPEN_CORE_LAYER = "open_core"


MAP_SQLITE_FILENAME = "a4b_map.sqlite"
MAP_SQLITE_SHA256_FILENAME = "a4b_map.sqlite.sha256"
MAP_RELEASE_META_FILENAME = "map_release_meta.json"
DEFAULT_RELEASE_TAG = "map-latest"
DEFAULT_GITHUB_REPO = "Harlan144/Agents4Bio"
MAP_SQLITE_SCHEMA_VERSION = "0.3"
DATA_LICENSE_NOTE = "CC BY 4.0 (see LICENSE-DATA.md)"

_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RELEASE_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PMCID_RE = re.compile(r"^PMC\d+$")
_DOI_RE = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._;()/:-]+$")
_MONDO_ID_RE = re.compile(r"^MONDO:\d+$")
_DEMO_PAPER_IDS = {"PMC0000001"}

_GENERIC_RUNTIME_TOKENS = frozenset({"runner", "root", "user", "app", "appuser", "localhost"})


def _load_leak_matcher(repo_root: Path) -> Any:
    script = repo_root / "scripts" / "check_path_leaks.py"
    if script.is_symlink() or not script.is_file():
        raise FileNotFoundError(f"required path-leak guard not found at {script}")
    mod_name = "_a4b_check_path_leaks"
    mod = sys.modules.get(mod_name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(mod_name, script)
        if spec is None or spec.loader is None:
            raise ImportError(f"unable to load {script}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
    return mod._match_text


def _runtime_forbidden_tokens() -> list[str]:
    tokens: list[str] = []
    candidates = [
        os.environ.get("USER", ""),
        os.environ.get("LOGNAME", ""),
    ]
    try:
        candidates.append(getpass.getuser())
    except Exception:
        pass
    try:
        host = socket.gethostname()
        candidates.append(host)
        if "." in host:
            candidates.append(host.split(".", 1)[0])
    except Exception:
        pass
    try:
        home_path = Path.home()
        home_str = str(home_path)
        if home_str and home_str != "/" and home_path.name.casefold() not in _GENERIC_RUNTIME_TOKENS:
            candidates.append(home_str)
    except Exception:
        pass
    for raw in candidates:
        val = (raw or "").strip()
        if len(val) >= 4 and val.casefold() not in _GENERIC_RUNTIME_TOKENS:
            tokens.append(val)
    return list(dict.fromkeys(tokens))


def _assert_no_private_strings(
    value: Any,
    where: str,
    extra_tokens: list[str] | None = None,
    leak_matcher: Any | None = None,
) -> None:
    """Fail loudly if an absolute filesystem path, local account name, or hostname appears."""
    if value is None or isinstance(value, (bool, int, float)):
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_private_strings(k, f"{where}.<key>", extra_tokens, leak_matcher)
            _assert_no_private_strings(v, f"{where}.{k}", extra_tokens, leak_matcher)
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_private_strings(item, f"{where}[{idx}]", extra_tokens, leak_matcher)
        return
    text = str(value)
    matcher = leak_matcher if leak_matcher is not None else _load_leak_matcher(find_repo_root())
    hit = matcher(text, None)
    if hit is not None:
        rule, snippet = hit
        raise ValueError(f"private filesystem path or identifier leaked into {where} ({rule}): {snippet!r}")
    tokens = extra_tokens if extra_tokens is not None else _runtime_forbidden_tokens()
    lower = text.casefold()
    for tok in tokens:
        if "/" in tok or "\\" in tok:
            if tok.casefold() in lower:
                raise ValueError(f"local home path leaked into {where}")
        elif re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", text, flags=re.IGNORECASE):
            raise ValueError(f"local account/host identifier leaked into {where}")


def _safe_contributor_handle(val: Any, where: str) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"{where}: contributor handle must be a string, got {type(val).__name__}")
    handle = val.strip()
    if not handle:
        return None
    if not handle.isprintable():
        raise ValueError(f"{where}: unsafe contributor handle {handle!r}")
    return handle


def _resolve_build_commit(repo_root: Path | None, explicit: str | None) -> str:
    if explicit is not None:
        clean = explicit.strip()
        if clean == "unknown":
            return "unknown"
        if _SHORT_SHA_RE.fullmatch(clean):
            return clean[:7].lower()
        raise ValueError(f"invalid build_commit {explicit!r}; expected 7-40 hex chars or 'unknown'")

    if repo_root is not None and (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if _SHORT_SHA_RE.fullmatch(sha):
                return sha[:7].lower()

    env_sha = (os.environ.get("GITHUB_SHA") or "").strip()
    if _SHORT_SHA_RE.fullmatch(env_sha):
        return env_sha[:7].lower()
    raise ValueError("cannot determine build_commit: pass --build-commit, set GITHUB_SHA, or run in a git checkout")


def _utc_timestamp_iso(built_at: str | None, repo_root: Path | None = None) -> str:
    if built_at:
        clean = built_at.strip()
        if not clean:
            raise ValueError("built_at must not be blank")
        return clean
    if repo_root is not None and (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "show", "-s", "--format=%ct", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            ts = int(proc.stdout.strip())
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    epoch = (os.environ.get("SOURCE_DATE_EPOCH") or "").strip()
    if epoch.isdigit():
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    raise ValueError("cannot determine deterministic built_at: pass --built-at, set SOURCE_DATE_EPOCH, or run in a git checkout")


def _check_safe_release_dir(release_dir: Path, repo_root: Path, export_dir: Path) -> None:
    if release_dir.is_symlink():
        raise ValueError(f"refusing to write release bundle into symlink {release_dir}")
    resolved = release_dir.resolve()
    exp_resolved = export_dir.resolve()
    if resolved == exp_resolved:
        raise ValueError(f"release_dir must be separate from export_dir ({resolved})")
    if (resolved / ".a4b_site_build").exists():
        raise ValueError(f"refusing to write release bundle into published site directory {resolved}")

    repo_resolved = repo_root.resolve()
    forbidden = {
        Path("/").resolve(),
        repo_resolved,
        (repo_resolved / "src").resolve(),
        (repo_resolved / "web").resolve(),
        (repo_resolved / "docs").resolve(),
        (repo_resolved / "tests").resolve(),
        (repo_resolved / "papers").resolve(),
        (repo_resolved / "registry").resolve(),
        (repo_resolved / "schema").resolve(),
        (repo_resolved / "imports").resolve(),
        (repo_resolved / "examples").resolve(),
        (repo_resolved / "scripts").resolve(),
        (repo_resolved / ".github").resolve(),
    }
    if resolved in forbidden:
        raise ValueError(f"refusing to write release bundle into protected directory {resolved}")
    for protected in forbidden:
        if protected != Path("/").resolve() and protected != repo_resolved and protected in resolved.parents:
            raise ValueError(f"refusing to write release bundle inside protected directory {protected}")


def _ctx_list(ctx: dict[str, Any], key: str) -> list[str]:
    val = ctx.get(key)
    if isinstance(val, str):
        return [val] if val else []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if x is not None]
    return []


def _namespace_for_registry_id(registry_id: str | None) -> str | None:
    if not registry_id:
        return None
    if ":" in registry_id:
        return registry_id.split(":", 1)[0]
    if registry_id.startswith("ENS"):
        return "Ensembl"
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json_no_symlink(path: Path, label: str) -> Any:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"required {label} missing or is a symlink: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _paper_extras_from_doc(
    doc: dict[str, Any],
    *,
    stored_schema_version: str | None = None,
) -> dict[str, Any]:
    raw_version = stored_schema_version if stored_schema_version is not None else doc.get("schema_version")
    return {
        "doi": doc.get("doi") if isinstance(doc.get("doi"), str) else None,
        "pmid": str(doc["pmid"]) if doc.get("pmid") is not None else None,
        "pmcid": doc.get("pmcid") if isinstance(doc.get("pmcid"), str) else None,
        "schema_version": str(raw_version) if raw_version is not None else None,
        "access_status": doc.get("access_status") if isinstance(doc.get("access_status"), str) else None,
        "license": doc.get("license") if isinstance(doc.get("license"), str) else None,
    }


def _read_paper_extras(
    papers_root: Path | None,
    paper_ids: set[str],
    excluded_folders: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read public paper metadata (doi/pmid/pmcid/schema_version/access_status/license) from `papers_root`."""
    if papers_root is None or not papers_root.is_dir() or not paper_ids:
        return {}

    excluded = excluded_folders or set()
    extras: dict[str, dict[str, Any]] = {}
    for p_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_folder = p_yaml.parent.relative_to(papers_root).as_posix()
        if rel_folder in excluded:
            continue
        if p_yaml.is_symlink() or not p_yaml.is_file():
            raise ValueError(f"paper.yaml must be a regular file, not a symlink: {p_yaml}")
        doc = safe_yaml_load(p_yaml.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError(f"{p_yaml} must parse as a YAML mapping")
        pid = doc.get("paper_id")
        if not isinstance(pid, str) or pid not in paper_ids:
            continue
        extras[pid] = _paper_extras_from_doc(doc)
    return extras


def _maybe_load_registry(repo_root: Path, reg: Registry | None) -> Registry | None:
    if reg is not None:
        return reg
    env_idx = os.environ.get("A4B_REGISTRY_INDEX")
    default_idx = repo_root / "registry" / "build" / "registry_v1.sqlite"
    if (env_idx and Path(env_idx).is_file()) or default_idx.is_file():
        return Registry.load(repo_root)
    return None


def _open_core_sources(repo_root: Path) -> dict[str, dict[str, str]]:
    tsv_path = repo_root / "src" / "a4b" / "open_targets_sources.tsv"
    if not tsv_path.is_file():
        tsv_path = Path(str(resources.files("a4b").joinpath("open_targets_sources.tsv")))
    with tsv_path.open("r", encoding="utf-8", newline="") as fh:
        return {row["source_id"]: row for row in csv.DictReader(fh, delimiter="\t") if row.get("source_id")}


def _require_open_core_source(
    src_id: str,
    layer: Any,
    licence_table: dict[str, dict[str, str]],
    where: str,
) -> None:
    if layer != OPEN_CORE_LAYER:
        raise ValueError(f"non-open source row in {where}: {layer!r}")
    if src_id not in licence_table:
        raise ValueError(f"unknown source {src_id!r} in {where} missing from open_targets_sources.tsv")
    if licence_table[src_id]["licence_layer"] != OPEN_CORE_LAYER:
        raise ValueError(f"restricted/non-open source {src_id!r} in {where} cannot enter open_targets_derived")


def _read_method_perf_rows_from_papers_root(
    papers_root: Path | None,
    paper_ids: set[str],
    excluded_folders: set[str] | None = None,
    claim_statuses: dict[str, str] | None = None,
) -> list[tuple[Any, ...]]:
    if papers_root is None or not papers_root.is_dir():
        return []
    import yaml

    excluded = excluded_folders or set()
    statuses = claim_statuses or {}
    rows: list[tuple[Any, ...]] = []
    for p_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_folder = p_yaml.parent.relative_to(papers_root).as_posix()
        if rel_folder in excluded:
            continue
        if p_yaml.is_symlink() or not p_yaml.is_file():
            raise ValueError(f"paper.yaml must be a regular file, not a symlink: {p_yaml}")
        p_doc = yaml.safe_load(p_yaml.read_text(encoding="utf-8"))
        if not isinstance(p_doc, dict):
            raise ValueError(f"{p_yaml} must parse as a YAML mapping")
        pid = p_doc.get("paper_id")
        if not isinstance(pid, str) or pid not in paper_ids:
            continue
        pdir = p_yaml.parent
        c_yaml = pdir / "claims.yaml"
        if c_yaml.is_symlink() or not c_yaml.is_file():
            raise ValueError(f"claims.yaml must be a regular file, not a symlink: {c_yaml}")
        c_doc = yaml.safe_load(c_yaml.read_text(encoding="utf-8"))
        if not isinstance(c_doc, dict):
            raise ValueError(f"{c_yaml} must parse as a YAML mapping")
        for cl in c_doc.get("claims") or []:
            if not isinstance(cl, dict) or cl.get("claim_kind") != "method_performance":
                continue
            cid = str(cl["claim_id"])
            qual_id = cid if cid.startswith(f"{pid}.") or cid.startswith(f"{pid}:") else f"{pid}.{cid}"
            vstat = statuses.get(qualified_id(pid, cid), statuses.get(qual_id, DEFAULT_VERIFICATION_STATUS))
            method = cl.get("method") or {}
            comp = cl.get("comparator") or {}
            task = cl.get("task") or {}
            target = task.get("target_entity") or {}
            rows.append(
                (
                    qual_id,
                    pid,
                    str(method.get("label") or ""),
                    method.get("version"),
                    comp.get("label"),
                    comp.get("version"),
                    str(cl.get("comparison_outcome") or ""),
                    str(task.get("label") or ""),
                    target.get("id"),
                    target.get("label"),
                    task.get("assay_ref"),
                    str(cl.get("significance") or ""),
                    str(cl.get("evaluation_split") or ""),
                    str(cl.get("context_id") or ""),
                    cl.get("dataset_count"),
                    vstat,
                    verification_label(vstat),
                )
            )
    return rows


def _resolve_paper_added_at(
    *,
    paper_id: str,
    year: Any,
    entry_rel: str | None,
    paper_dir_rel: str | None,
    git_timestamps: dict[str, int],
    built_at_iso: str,
) -> str:
    for candidate in (entry_rel, paper_dir_rel, f"papers/{paper_dir_rel}" if paper_dir_rel else None):
        if candidate and candidate in git_timestamps:
            return datetime.fromtimestamp(git_timestamps[candidate], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(year, int) and not isinstance(year, bool) and 1 <= year <= 9999:
        return f"{year:04d}-01-01T00:00:00Z"
    return built_at_iso


def _clean_opt_text(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = " ".join(val.split()).strip()
    return cleaned or None


def _project_claim_feed_meta(
    claim_obj: dict[str, Any],
    design_by_exp: dict[str, str],
) -> tuple[str | None, str | None, str | None]:
    """Allowlisted quote-free projection of claim locator and study design."""
    raw_loc = claim_obj.get("locator")
    loc_section: str | None = None
    loc_fig: str | None = None
    if isinstance(raw_loc, dict):
        loc_section = _clean_opt_text(raw_loc.get("section"))
        loc_fig = _clean_opt_text(raw_loc.get("figure_or_table"))
    designs: set[str] = set()
    for exp_id in claim_obj.get("backed_by") or ():
        if isinstance(exp_id, str):
            design = design_by_exp.get(exp_id)
            if design:
                designs.add(design)
    study_design = ", ".join(sorted(designs)) if designs else None
    return (loc_section, loc_fig, study_design)


def _read_claim_feed_meta_from_papers_root(
    papers_root: Path | None,
    paper_ids: set[str],
    excluded_folders: set[str] | None = None,
) -> dict[str, tuple[str | None, str | None, str | None]]:
    if papers_root is None or not papers_root.is_dir() or not paper_ids:
        return {}
    excluded = excluded_folders or set()
    out: dict[str, tuple[str | None, str | None, str | None]] = {}
    for p_yaml in sorted(papers_root.rglob("paper.yaml")):
        rel_folder = p_yaml.parent.relative_to(papers_root).as_posix()
        if rel_folder in excluded:
            continue
        if p_yaml.is_symlink() or not p_yaml.is_file():
            raise ValueError(f"paper.yaml must be a regular file, not a symlink: {p_yaml}")
        p_doc = safe_yaml_load(p_yaml.read_text(encoding="utf-8"))
        if not isinstance(p_doc, dict):
            raise ValueError(f"{p_yaml} must parse as a YAML mapping")
        pid = p_doc.get("paper_id")
        if not isinstance(pid, str) or pid not in paper_ids:
            continue
        pdir = p_yaml.parent
        design_by_exp: dict[str, str] = {}
        e_yaml = pdir / "experiments.yaml"
        if e_yaml.is_symlink():
            raise ValueError(f"experiments.yaml must be a regular file, not a symlink: {e_yaml}")
        if e_yaml.is_file():
            e_doc = safe_yaml_load(e_yaml.read_text(encoding="utf-8"))
            if isinstance(e_doc, dict):
                for exp in e_doc.get("experiments") or ():
                    if isinstance(exp, dict) and isinstance(exp.get("experiment_id"), str):
                        d_val = _clean_opt_text(exp.get("design"))
                        if d_val:
                            design_by_exp[exp["experiment_id"]] = d_val
        c_yaml = pdir / "claims.yaml"
        if c_yaml.is_symlink():
            raise ValueError(f"claims.yaml must be a regular file, not a symlink: {c_yaml}")
        if c_yaml.is_file():
            c_doc = safe_yaml_load(c_yaml.read_text(encoding="utf-8"))
            if isinstance(c_doc, dict):
                for cl in c_doc.get("claims") or ():
                    if not isinstance(cl, dict) or cl.get("claim_kind") == "method_performance":
                        continue
                    raw_cid = cl.get("claim_id")
                    if not isinstance(raw_cid, str) or not raw_cid.strip():
                        continue
                    cid = raw_cid.strip()
                    qual_id = cid if cid.startswith(f"{pid}.") or cid.startswith(f"{pid}:") else f"{pid}.{cid}"
                    out[qual_id] = _project_claim_feed_meta(cl, design_by_exp)
    return out


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE meta (
            schema_version TEXT NOT NULL,
            built_at TEXT NOT NULL,
            build_commit TEXT NOT NULL,
            paper_count INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            node_count INTEGER NOT NULL,
            link_count INTEGER NOT NULL,
            edge_count INTEGER NOT NULL,
            single_claim_link_count INTEGER NOT NULL,
            method_performance_claim_count INTEGER NOT NULL,
            open_targets_row_count INTEGER NOT NULL,
            license TEXT NOT NULL
        );

        CREATE TABLE papers (
            paper_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            journal TEXT,
            year INTEGER,
            doi TEXT,
            pmid TEXT,
            pmcid TEXT,
            url TEXT,
            schema_version TEXT,
            access_status TEXT,
            license TEXT,
            retracted INTEGER NOT NULL,
            contributor_handle TEXT,
            entry_rel TEXT,
            claim_count INTEGER NOT NULL,
            added_at TEXT
        );

        CREATE TABLE nodes (
            node_id TEXT PRIMARY KEY,
            registry_id TEXT,
            label TEXT NOT NULL,
            kind TEXT NOT NULL,
            kind_label TEXT NOT NULL,
            namespace TEXT,
            taxon TEXT,
            has_registry_id INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            registry_source TEXT,
            registry_type TEXT
        );

        CREATE TABLE links (
            link_id INTEGER PRIMARY KEY,
            link_key TEXT NOT NULL UNIQUE,
            source_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            directed INTEGER NOT NULL,
            predicate_family TEXT NOT NULL,
            predicate_family_label TEXT NOT NULL,
            status TEXT NOT NULL,
            direction_consensus TEXT NOT NULL,
            directions_agree INTEGER NOT NULL,
            directions_json TEXT NOT NULL,
            independence_rule TEXT NOT NULL,
            claim_count INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            supporting_papers TEXT NOT NULL,
            context_json TEXT NOT NULL
        );

        CREATE TABLE claims (
            claim_id TEXT PRIMARY KEY,
            paper_id TEXT NOT NULL,
            claim_kind TEXT NOT NULL,
            claim_type TEXT NOT NULL,
            subject_id TEXT NOT NULL,
            predicate TEXT NOT NULL,
            predicate_label TEXT NOT NULL,
            predicate_family TEXT NOT NULL,
            direction TEXT NOT NULL,
            direction_label TEXT NOT NULL,
            object_id TEXT NOT NULL,
            significance TEXT,
            significance_label TEXT NOT NULL,
            link_key TEXT NOT NULL,
            taxon TEXT,
            disease_context TEXT,
            tissue_context TEXT,
            cell_type_context TEXT,
            context_json TEXT NOT NULL,
            dataset_ids_json TEXT,
            evidence_summary TEXT,
            verification_status TEXT NOT NULL,
            verification_status_label TEXT NOT NULL,
            locator_section TEXT,
            locator_figure_or_table TEXT,
            study_design TEXT
        );

        CREATE TABLE claim_diseases (
            claim_id TEXT NOT NULL,
            disease_id TEXT NOT NULL,
            PRIMARY KEY (claim_id, disease_id)
        );

        CREATE TABLE method_performance_claims (
            claim_id TEXT PRIMARY KEY,
            paper_id TEXT NOT NULL,
            method_label TEXT NOT NULL,
            method_version TEXT,
            comparator_label TEXT,
            comparator_version TEXT,
            comparison_outcome TEXT NOT NULL,
            task_label TEXT NOT NULL,
            target_entity_id TEXT,
            target_entity_label TEXT,
            assay_ref TEXT,
            significance TEXT NOT NULL,
            evaluation_split TEXT NOT NULL,
            context_id TEXT NOT NULL,
            dataset_count INTEGER,
            verification_status TEXT NOT NULL,
            verification_status_label TEXT NOT NULL
        );

        CREATE TABLE open_targets_derived (
            row_id INTEGER PRIMARY KEY,
            disease_id TEXT NOT NULL,
            disease_name TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            entity_label TEXT NOT NULL,
            target_gene_id TEXT,
            relationship_type TEXT,
            source TEXT NOT NULL,
            source_name TEXT NOT NULL,
            licence TEXT NOT NULL,
            licence_layer TEXT NOT NULL,
            score REAL,
            release TEXT,
            rank INTEGER
        );

        CREATE TABLE node_clusters (
            cluster_id TEXT PRIMARY KEY,
            layer TEXT NOT NULL,
            canonical_label TEXT NOT NULL,
            registry_id TEXT,
            member_count INTEGER NOT NULL,
            paper_count INTEGER NOT NULL
        );

        CREATE TABLE node_cluster_members (
            cluster_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            member_role TEXT NOT NULL,
            PRIMARY KEY (cluster_id, node_id)
        );

        CREATE TABLE link_bundles (
            bundle_id TEXT PRIMARY KEY,
            layer TEXT NOT NULL,
            source_cluster_id TEXT NOT NULL,
            target_cluster_id TEXT NOT NULL,
            predicate_family TEXT NOT NULL,
            directed INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            strict_link_count INTEGER NOT NULL,
            context_agreement TEXT NOT NULL,
            modality_discordant INTEGER NOT NULL,
            context_diff_json TEXT NOT NULL
        );

        CREATE TABLE link_bundle_members (
            bundle_id TEXT NOT NULL,
            link_key TEXT NOT NULL,
            PRIMARY KEY (bundle_id, link_key)
        );

        CREATE TABLE unresolved_term_candidates (
            kind TEXT NOT NULL,
            canonical_label TEXT NOT NULL,
            sample_label TEXT NOT NULL,
            paper_count INTEGER NOT NULL,
            occurrence_count INTEGER NOT NULL,
            suggested_action TEXT NOT NULL,
            PRIMARY KEY (kind, canonical_label)
        );

        CREATE TABLE two_paper_edges (
            edge_key TEXT PRIMARY KEY,
            edge_kind TEXT NOT NULL,
            source_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            source_label TEXT NOT NULL,
            target_label TEXT NOT NULL,
            directed INTEGER NOT NULL,
            predicate_family TEXT NOT NULL,
            predicate_family_label TEXT NOT NULL,
            context_json TEXT NOT NULL,
            claim_count INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            independent_paper_count INTEGER NOT NULL,
            paper_ids_json TEXT NOT NULL,
            papers_json TEXT NOT NULL,
            directions_json TEXT NOT NULL,
            directions_agree INTEGER NOT NULL,
            direction_status TEXT NOT NULL,
            direction_counts_json TEXT NOT NULL,
            independence_rule TEXT NOT NULL,
            shared_authors_json TEXT NOT NULL,
            recomputed_supported INTEGER NOT NULL,
            recomputed_status TEXT NOT NULL,
            recomputed_support_json TEXT NOT NULL
        );

        CREATE INDEX idx_claims_subject ON claims(subject_id);
        CREATE INDEX idx_claims_object ON claims(object_id);
        CREATE INDEX idx_claims_paper ON claims(paper_id);
        CREATE INDEX idx_claims_predicate ON claims(predicate);
        CREATE INDEX idx_claims_link_key ON claims(link_key);
        CREATE INDEX idx_claims_claim_type ON claims(claim_type);
        CREATE INDEX idx_claims_verification_status ON claims(verification_status);
        CREATE INDEX idx_claims_disease_ctx ON claims(disease_context);
        CREATE INDEX idx_papers_added_at ON papers(added_at DESC, paper_id ASC);
        CREATE INDEX idx_claim_diseases_disease ON claim_diseases(disease_id, claim_id);
        CREATE INDEX idx_links_source ON links(source_id);
        CREATE INDEX idx_links_target ON links(target_id);
        CREATE INDEX idx_links_status ON links(status);
        CREATE INDEX idx_nodes_label ON nodes(label);
        CREATE INDEX idx_nodes_registry_id ON nodes(registry_id);
        CREATE INDEX idx_nodes_kind ON nodes(kind);
        CREATE INDEX idx_ot_disease_entity ON open_targets_derived(disease_id, entity_id);
        CREATE INDEX idx_mp_claims_paper ON method_performance_claims(paper_id);
        CREATE INDEX idx_node_clusters_layer ON node_clusters(layer, registry_id);
        CREATE INDEX idx_node_cluster_members_node ON node_cluster_members(node_id, cluster_id);
        CREATE INDEX idx_link_bundles_layer_src ON link_bundles(layer, source_cluster_id);
        CREATE INDEX idx_link_bundles_layer_tgt ON link_bundles(layer, target_cluster_id);
        CREATE INDEX idx_link_bundle_members_key ON link_bundle_members(link_key);
        CREATE INDEX idx_unresolved_rank ON unresolved_term_candidates(paper_count DESC, occurrence_count DESC);
        CREATE INDEX idx_two_paper_edges_src ON two_paper_edges(source_id);
        CREATE INDEX idx_two_paper_edges_tgt ON two_paper_edges(target_id);
        CREATE INDEX idx_two_paper_edges_dir_status ON two_paper_edges(direction_status);
        """
    )


def build_map_sqlite_release(
    export_dir: str | Path,
    release_dir: str | Path,
    *,
    papers_root: str | Path | None = None,
    repo_root: str | Path | None = None,
    reg: Registry | None = None,
    v02_entries: list[dict[str, Any]] | None = None,
    claim_statuses: dict[str, str] | None = None,
    built_at: str | None = None,
    build_commit: str | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
    release_tag: str = DEFAULT_RELEASE_TAG,
) -> dict[str, Any]:
    """Compile open-licensed site export data into `a4b_map.sqlite` and release metadata."""
    exp_path = Path(export_dir)
    if exp_path.is_symlink() or not exp_path.is_dir():
        raise FileNotFoundError(f"export_dir not found or is a symlink: {exp_path}")
    root = find_repo_root(Path(repo_root) if repo_root else None)
    rel_path = Path(release_dir)
    _check_safe_release_dir(rel_path, root, exp_path)

    clean_repo = (github_repo or DEFAULT_GITHUB_REPO).strip()
    if not _GITHUB_REPO_RE.fullmatch(clean_repo):
        raise ValueError(f"invalid github_repo {github_repo!r}")
    clean_tag = (release_tag or DEFAULT_RELEASE_TAG).strip()
    if not _RELEASE_TAG_RE.fullmatch(clean_tag):
        raise ValueError(f"invalid release_tag {release_tag!r}")

    license_src = root / "LICENSE-DATA.md"
    if license_src.is_symlink() or not license_src.is_file():
        raise FileNotFoundError(f"required LICENSE-DATA.md not found at {license_src}")

    index_doc = _load_json_no_symlink(exp_path / "index.json", "index.json")
    build_info = index_doc.get("build") or {}
    if build_info.get("share_alike") is not False or build_info.get("layers") != [OPEN_CORE_LAYER]:
        raise ValueError(
            "a4b_map.sqlite must contain only open_core data (build.share_alike=false, layers=['open_core'])"
        )

    cm_name = index_doc.get("claims_map")
    if not isinstance(cm_name, str) or not cm_name:
        raise ValueError("index.json does not declare claims_map.json")
    cm_doc = _load_json_no_symlink(exp_path / cm_name, cm_name)

    disease_docs: list[dict[str, Any]] = []
    for item in index_doc.get("diseases") or []:
        fname = item.get("file")
        if not isinstance(fname, str):
            raise ValueError("invalid disease entry in index.json")
        d_doc = _load_json_no_symlink(exp_path / fname, fname)
        if d_doc.get("build", {}).get("share_alike") is not False or d_doc.get("build", {}).get("layers") != [OPEN_CORE_LAYER]:
            raise ValueError(f"{fname} contains non-open layers; refused")
        disease_docs.append(d_doc)

    contrib_by_pid: dict[str, dict[str, Any]] = {}
    contrib_name = index_doc.get("contributors")
    if isinstance(contrib_name, str) and (exp_path / contrib_name).exists():
        contrib_doc = _load_json_no_symlink(exp_path / contrib_name, contrib_name)
        for prof in contrib_doc.get("contributors") or []:
            handle = prof.get("contributor")
            for entry in prof.get("entries") or []:
                contrib_by_pid[entry["paper_id"]] = {
                    "contributor": handle,
                    "entry_rel": entry.get("entry_rel"),
                }

    papers_by_id: dict[str, dict[str, Any]] = {}
    for d_doc in disease_docs:
        for p in d_doc.get("papers") or []:
            pid = str(p["paper_id"])
            if pid in _DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"demo paper {pid!r} must never enter a4b_map.sqlite")
            papers_by_id.setdefault(pid, dict(p))

    excluded_folders = {
        str(item["folder"])
        for item in (index_doc.get("excluded_entries") or [])
        if isinstance(item, dict) and isinstance(item.get("folder"), str)
    }
    papers_root_path = Path(papers_root) if papers_root is not None else None
    extras_by_pid: dict[str, dict[str, Any]] = {}
    target_pids = set(papers_by_id)
    if v02_entries is not None:
        for entry in v02_entries:
            pid = entry.get("paper_id")
            p_doc = entry.get("paper")
            if isinstance(pid, str) and pid in target_pids and isinstance(p_doc, dict):
                stored_ver = entry.get("stored_schema_version")
                extras_by_pid[pid] = _paper_extras_from_doc(
                    p_doc,
                    stored_schema_version=str(stored_ver) if stored_ver is not None else None,
                )
    remaining_pids = target_pids - set(extras_by_pid)
    if remaining_pids:
        extras_by_pid.update(
            _read_paper_extras(papers_root_path, remaining_pids, excluded_folders=excluded_folders)
        )

    loaded_reg = _maybe_load_registry(root, reg)
    licence_table = _open_core_sources(root)
    resolved_statuses: dict[str, str] = dict(claim_statuses or {})
    if claim_statuses is None and papers_root_path is not None and papers_root_path.is_dir():
        resolved_statuses.update(
            resolve_papers_verification_statuses(papers_root_path, v02_entries, repo_root=root)
        )
    forbidden_tokens = _runtime_forbidden_tokens()
    leak_matcher = _load_leak_matcher(root)

    stamp = _utc_timestamp_iso(built_at, root)
    commit = _resolve_build_commit(root, build_commit)
    git_timestamps, _ = collect_paper_first_commit_timestamps(papers_root_path, include_bare_rel=True)
    paper_dir_rels: dict[str, str] = {}
    claim_feed_meta: dict[str, tuple[str | None, str | None, str | None]] = {}
    covered_claim_meta_pids: set[str] = set()
    if v02_entries is not None:
        for entry in v02_entries:
            pid = entry.get("paper_id")
            if not isinstance(pid, str) or pid not in target_pids:
                continue
            covered_claim_meta_pids.add(pid)
            raw_dir = entry.get("dir")
            if isinstance(raw_dir, str) and papers_root_path is not None:
                try:
                    paper_dir_rels[pid] = Path(raw_dir).resolve().relative_to(papers_root_path.resolve()).as_posix()
                except ValueError:
                    pass
            design_by_exp: dict[str, str] = {}
            for exp in entry.get("experiments") or ():
                if isinstance(exp, dict) and isinstance(exp.get("experiment_id"), str):
                    d_val = _clean_opt_text(exp.get("design"))
                    if d_val:
                        design_by_exp[exp["experiment_id"]] = d_val
            for item in entry.get("claims") or ():
                if not isinstance(item, dict) or not isinstance(item.get("claim_id"), str):
                    continue
                claim_obj = item.get("stored") or item.get("normal") or {}
                if isinstance(claim_obj, dict):
                    claim_feed_meta[item["claim_id"]] = _project_claim_feed_meta(claim_obj, design_by_exp)
    missing_meta_pids = target_pids - covered_claim_meta_pids
    if missing_meta_pids:
        claim_feed_meta.update(
            _read_claim_feed_meta_from_papers_root(
                papers_root_path, missing_meta_pids, excluded_folders=excluded_folders
            )
        )

    # 1. Papers rows
    paper_rows: list[tuple[Any, ...]] = []
    for pid in sorted(papers_by_id):
        p = papers_by_id[pid]
        ext = extras_by_pid.get(pid, {})
        c_info = contrib_by_pid.get(pid, {})
        raw_contrib = p.get("contributor") if p.get("contributor") is not None else c_info.get("contributor")
        handle = _safe_contributor_handle(raw_contrib, f"papers[{pid}].contributor")
        entry_rel = p.get("entry_rel") or c_info.get("entry_rel")
        if entry_rel is not None and not _SAFE_ENTRY_REL_RE.fullmatch(str(entry_rel)):
            raise ValueError(f"unsafe entry_rel {entry_rel!r} for {pid}")
        url = p.get("url")
        pmcid = ext.get("pmcid") or (pid if _PMCID_RE.fullmatch(pid) else None)
        doi = ext.get("doi")
        if doi is None and isinstance(url, str) and url.startswith("https://doi.org/"):
            cand_doi = url[len("https://doi.org/") :]
            if _DOI_RE.fullmatch(cand_doi):
                doi = cand_doi
        added_at = _resolve_paper_added_at(
            paper_id=pid,
            year=p.get("year"),
            entry_rel=str(entry_rel) if entry_rel is not None else None,
            paper_dir_rel=paper_dir_rels.get(pid),
            git_timestamps=git_timestamps,
            built_at_iso=stamp,
        )
        row = (
            pid,
            str(p["title"]),
            p.get("journal"),
            p.get("year"),
            doi,
            ext.get("pmid"),
            pmcid,
            url,
            ext.get("schema_version"),
            ext.get("access_status"),
            ext.get("license") or p.get("licence"),
            1 if p.get("retracted") else 0,
            handle,
            entry_rel,
            int(p["claims_in_paper"]),
            added_at,
        )
        _assert_no_private_strings(row, f"papers[{pid}]", forbidden_tokens, leak_matcher=leak_matcher)
        paper_rows.append(row)

    # 2. Nodes rows (only nodes actually in the map)
    node_rows: list[tuple[Any, ...]] = []
    node_reg_by_id: dict[str, str | None] = {}
    for n in sorted(cm_doc["nodes"], key=lambda item: item["id"]):
        has_reg = bool(n["has_registry_id"])
        raw_key = str(n["key"])
        if has_reg and str(n["id"]).startswith("perturbation:") and " " in raw_key:
            target_part = raw_key.split(" ", 1)[1]
            reg_id = target_part.split(":", 1)[1] if ":" in target_part else target_part
        else:
            reg_id = raw_key if has_reg else None
        node_reg_by_id[str(n["id"])] = reg_id
        term = loaded_reg.get(reg_id) if (loaded_reg is not None and reg_id) else None
        row = (
            str(n["id"]),
            reg_id,
            str(n["label"]),
            str(n["kind"]),
            str(n["kind_label"]),
            _namespace_for_registry_id(reg_id),
            term.get("taxon") if term else None,
            1 if has_reg else 0,
            int(n["n_claims"]),
            int(n["n_papers"]),
            term.get("source") if term else None,
            term.get("type") if term else None,
        )
        _assert_no_private_strings(row, f"nodes[{n['id']}]", forbidden_tokens, leak_matcher=leak_matcher)
        node_rows.append(row)

    # 3. Links and biological claims rows (matching claims_map.json counts)
    link_rows: list[tuple[Any, ...]] = []
    claim_rows: list[tuple[Any, ...]] = []
    claim_disease_pairs: set[tuple[str, str]] = set()
    sorted_links = sorted(cm_doc["links"], key=lambda lk: lk["key"])
    for idx, lk in enumerate(sorted_links, start=1):
        directions = list(lk["directions"])
        consensus = directions[0] if lk["directions_agree"] else "disagree"
        ctx = lk["context"] if isinstance(lk["context"], dict) else {}
        ctx_json = json.dumps(ctx, ensure_ascii=False, sort_keys=True)
        supporting = [
            str(p["paper_id"])
            for p in lk["papers"]
            if any(not (isinstance(c, dict) and c.get("claim_type") == "open_question") for c in p.get("claims") or ())
        ]
        for pid in supporting:
            if pid in _DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"demo paper {pid!r} in claims_map link")

        l_row = (
            idx,
            str(lk["key"]),
            str(lk["source"]),
            str(lk["target"]),
            1 if lk["directed"] else 0,
            str(lk["predicate_family"]),
            str(lk["predicate_family_label"]),
            str(lk["status"]),
            str(consensus),
            1 if lk["directions_agree"] else 0,
            json.dumps(directions, ensure_ascii=False),
            str(lk["independence_rule"]),
            int(lk["n_claims"]),
            int(lk["n_papers"]),
            json.dumps(supporting, ensure_ascii=False),
            ctx_json,
        )
        _assert_no_private_strings(l_row, f"links[{idx}]", forbidden_tokens, leak_matcher=leak_matcher)
        link_rows.append(l_row)

        taxon = ctx.get("taxon") if isinstance(ctx.get("taxon"), str) else None
        disease_vals = _ctx_list(ctx, "disease")
        diseases_ctx = ", ".join(disease_vals) or None
        tissues_ctx = ", ".join(_ctx_list(ctx, "anatomy")) or None
        cells_ctx = ", ".join(_ctx_list(ctx, "cell_type")) or None

        for p in lk["papers"]:
            pid = str(p["paper_id"])
            ds_json = json.dumps(p["dataset_ids"], ensure_ascii=False) if p["dataset_ids"] is not None else None
            for cl in p["claims"]:
                cid = str(cl["claim_id"])
                ev_summary = None
                vstat = str(
                    cl.get("verification_status")
                    or resolved_statuses.get(qualified_id(pid, cid), resolved_statuses.get(cid, DEFAULT_VERIFICATION_STATUS))
                )
                vlabel = str(cl.get("verification_status_label") or verification_label(vstat))
                loc_sec, loc_fig, study_design = claim_feed_meta.get(cid, (None, None, None))
                c_row = (
                    cid,
                    pid,
                    "biological",
                    str(cl.get("claim_type") or "finding"),
                    str(lk["source"]),
                    str(cl["predicate"]),
                    str(cl["predicate_label"]),
                    str(lk["predicate_family"]),
                    str(cl["direction"]),
                    str(cl["direction_label"]),
                    str(lk["target"]),
                    cl.get("significance"),
                    str(cl["significance_label"]),
                    str(lk["key"]),
                    taxon,
                    diseases_ctx,
                    tissues_ctx,
                    cells_ctx,
                    ctx_json,
                    ds_json,
                    ev_summary,
                    vstat,
                    vlabel,
                    loc_sec,
                    loc_fig,
                    study_design,
                )
                _assert_no_private_strings(c_row, f"claims[{cid}]", forbidden_tokens, leak_matcher=leak_matcher)
                claim_rows.append(c_row)
                for end_id in (str(lk["source"]), str(lk["target"])):
                    end_reg = node_reg_by_id.get(end_id)
                    if end_reg and _MONDO_ID_RE.fullmatch(end_reg):
                        claim_disease_pairs.add((cid, end_reg))
                for d_ctx in disease_vals:
                    if _MONDO_ID_RE.fullmatch(d_ctx):
                        claim_disease_pairs.add((cid, d_ctx))

    claim_rows.sort(key=lambda r: r[0])
    claim_disease_rows = sorted(claim_disease_pairs)
    for cd_row in claim_disease_rows:
        _assert_no_private_strings(cd_row, f"claim_diseases[{cd_row[0]}]", forbidden_tokens, leak_matcher=leak_matcher)

    # 4. Separate method_performance claims (Format 0.3), keeping biological claims clean
    mp_rows: list[tuple[Any, ...]] = []
    if v02_entries is not None:
        for entry in v02_entries:
            pid = entry["paper_id"]
            if pid not in papers_by_id:
                continue
            for item in entry.get("method_performance_claims") or []:
                st = item["stored"]
                method = st["method"]
                comp = st.get("comparator") or {}
                task = st["task"]
                target = task.get("target_entity") or {}
                mcid = item["claim_id"]
                vstat = resolved_statuses.get(qualified_id(pid, mcid), resolved_statuses.get(mcid, DEFAULT_VERIFICATION_STATUS))
                m_row = (
                    mcid,
                    pid,
                    method["label"],
                    method.get("version"),
                    comp.get("label"),
                    comp.get("version"),
                    st["comparison_outcome"],
                    task["label"],
                    target.get("id"),
                    target.get("label"),
                    task.get("assay_ref"),
                    st["significance"],
                    st["evaluation_split"],
                    st["context_id"],
                    st.get("dataset_count"),
                    vstat,
                    verification_label(vstat),
                )
                _assert_no_private_strings(m_row, f"method_performance_claims[{item['claim_id']}]", forbidden_tokens, leak_matcher=leak_matcher)
                mp_rows.append(m_row)
    else:
        for m_row in _read_method_perf_rows_from_papers_root(
            papers_root_path, set(papers_by_id), excluded_folders=excluded_folders, claim_statuses=resolved_statuses
        ):
            _assert_no_private_strings(m_row, f"method_performance_claims[{m_row[0]}]", forbidden_tokens, leak_matcher=leak_matcher)
            mp_rows.append(m_row)
    mp_rows.sort(key=lambda r: r[0])

    # 5. Derived open-licensed Open Targets rows ONLY (never restricted/share_alike/unreviewed; fail closed on unknown)
    ot_candidates: list[tuple[Any, ...]] = []
    for d_doc in disease_docs:
        did = str(d_doc["disease"]["id"])
        dname = str(d_doc["disease"]["name"])
        for g in d_doc.get("genes") or []:
            if not g.get("in_open_sources"):
                continue
            gid = str(g["gene_id"])
            gsym = str(g["symbol"])
            rank = g.get("rank")
            for src in g.get("sources") or []:
                src_id = str(src["source"])
                _require_open_core_source(src_id, src.get("layer"), licence_table, f"{did} gene {gid}")
                ot_candidates.append(
                    (
                        did,
                        dname,
                        "gene",
                        gid,
                        gsym,
                        None,
                        src.get("relationship_type") or "associated_with_disease",
                        src_id,
                        str(src["source_name"]),
                        str(src["licence"]),
                        OPEN_CORE_LAYER,
                        float(src["score"]) if src.get("score") is not None else None,
                        src.get("release"),
                        int(rank) if rank is not None else None,
                    )
                )
        for d in d_doc.get("drugs") or []:
            if not d.get("in_open_sources"):
                continue
            drug_id = str(d["drug_id"])
            drug_name = str(d["name"])
            for dl in d.get("disease_links") or []:
                src_id = str(dl["source"])
                _require_open_core_source(src_id, dl.get("layer"), licence_table, f"{did} drug {drug_id} disease_links")
                ot_candidates.append(
                    (
                        did,
                        dname,
                        "drug",
                        drug_id,
                        drug_name,
                        None,
                        "drug_disease",
                        src_id,
                        str(dl["source_name"]),
                        str(dl["licence"]),
                        OPEN_CORE_LAYER,
                        None,
                        None,
                        None,
                    )
                )
            for tgt in d.get("targets") or []:
                src_id = str(tgt["source"])
                _require_open_core_source(src_id, tgt.get("layer"), licence_table, f"{did} drug {drug_id} targets")
                ot_candidates.append(
                    (
                        did,
                        dname,
                        "drug_target",
                        drug_id,
                        drug_name,
                        str(tgt["gene_id"]),
                        str(tgt.get("action") or "target"),
                        src_id,
                        str(tgt["source_name"]),
                        str(tgt["licence"]),
                        OPEN_CORE_LAYER,
                        None,
                        None,
                        None,
                    )
                )

    ot_candidates.sort(key=lambda r: (r[0], r[2], r[3], r[5] or "", r[6] or "", r[7]))
    ot_rows: list[tuple[Any, ...]] = []
    for idx, cand in enumerate(ot_candidates, start=1):
        row = (idx, *cand)
        _assert_no_private_strings(row, f"open_targets_derived[{idx}]", forbidden_tokens, leak_matcher=leak_matcher)
        ot_rows.append(row)

    # 6. Layered post-processing tables (quote-free: node_clusters, link_bundles, unresolved_term_candidates)
    postproc = postprocess_claims_map(
        cm_doc,
        reg=loaded_reg,
        repo_root=root,
        v02_entries=v02_entries,
        papers_root=papers_root_path,
        allowed_paper_ids=target_pids,
        excluded_folders=excluded_folders,
    )
    node_cluster_rows: list[tuple[Any, ...]] = []
    node_cluster_member_rows: list[tuple[str, str, str]] = []
    for layer_name in ("L1", "L2", "L2_ortholog"):
        layer_data = postproc["layers"][layer_name]
        for nc in layer_data["node_clusters"]:
            row = (
                str(nc["cluster_id"]),
                str(nc["layer"]),
                str(nc["canonical_label"]),
                str(nc["registry_id"]) if nc.get("registry_id") is not None else None,
                int(nc["member_count"]),
                int(nc["paper_count"]),
            )
            _assert_no_private_strings(row, f"node_clusters[{nc['cluster_id']}]", forbidden_tokens, leak_matcher=leak_matcher)
            node_cluster_rows.append(row)
        for m_row in layer_data["node_cluster_members"]:
            _assert_no_private_strings(m_row, f"node_cluster_members[{m_row[0]}]", forbidden_tokens, leak_matcher=leak_matcher)
            node_cluster_member_rows.append((str(m_row[0]), str(m_row[1]), str(m_row[2])))

    for nc in postproc["concept_groups"]["node_clusters"]:
        row = (
            str(nc["cluster_id"]),
            str(nc["layer"]),
            str(nc["canonical_label"]),
            None,
            int(nc["member_count"]),
            int(nc["paper_count"]),
        )
        _assert_no_private_strings(row, f"node_clusters[{nc['cluster_id']}]", forbidden_tokens, leak_matcher=leak_matcher)
        node_cluster_rows.append(row)
    for m_row in postproc["concept_groups"]["node_cluster_members"]:
        _assert_no_private_strings(m_row, f"node_cluster_members[{m_row[0]}]", forbidden_tokens, leak_matcher=leak_matcher)
        node_cluster_member_rows.append((str(m_row[0]), str(m_row[1]), str(m_row[2])))

    link_bundle_rows: list[tuple[Any, ...]] = []
    link_bundle_member_rows: list[tuple[str, str]] = []
    for layer_name in ("L1", "L2", "L2_ortholog", "L3"):
        layer_data = postproc["layers"][layer_name]
        for lb in layer_data["link_bundles"]:
            row = (
                str(lb["bundle_id"]),
                str(lb["layer"]),
                str(lb["source_cluster_id"]),
                str(lb["target_cluster_id"]),
                str(lb["predicate_family"]),
                int(lb["directed"]),
                int(lb["paper_count"]),
                int(lb["claim_count"]),
                int(lb["strict_link_count"]),
                str(lb["context_agreement"]),
                int(lb["modality_discordant"]),
                str(lb["context_diff_json"]),
            )
            _assert_no_private_strings(row, f"link_bundles[{lb['bundle_id']}]", forbidden_tokens, leak_matcher=leak_matcher)
            link_bundle_rows.append(row)
        for bm_row in layer_data["link_bundle_members"]:
            _assert_no_private_strings(bm_row, f"link_bundle_members[{bm_row[0]}]", forbidden_tokens, leak_matcher=leak_matcher)
            link_bundle_member_rows.append((str(bm_row[0]), str(bm_row[1])))

    unresolved_rows: list[tuple[Any, ...]] = []
    for uc in postproc["unresolved_candidates"]:
        row = (
            str(uc["kind"]),
            str(uc["canonical_label"]),
            str(uc["sample_label"]),
            int(uc["paper_count"]),
            int(uc["occurrence_count"]),
            str(uc["suggested_action"]),
        )
        _assert_no_private_strings(row, f"unresolved_term_candidates[{uc['kind']}:{uc['canonical_label']}]", forbidden_tokens, leak_matcher=leak_matcher)
        unresolved_rows.append(row)

    two_paper_edge_rows: list[tuple[Any, ...]] = []
    for tpe in cm_doc.get("two_paper_edges") or ():
        recomp = tpe.get("recomputed_support") or {}
        row = (
            str(tpe["key"]),
            str(tpe["edge_kind"]),
            str(tpe["source"]),
            str(tpe["target"]),
            str(tpe["source_label"]),
            str(tpe["target_label"]),
            int(bool(tpe["directed"])),
            str(tpe["predicate_family"]),
            str(tpe["predicate_family_label"]),
            json.dumps(tpe["context"], sort_keys=True),
            int(tpe["n_claims"]),
            int(tpe["n_papers"]),
            int(tpe["n_independent_papers"]),
            json.dumps(tpe["paper_ids"]),
            json.dumps(tpe["papers"], sort_keys=True),
            json.dumps(tpe["directions"]),
            int(bool(tpe["directions_agree"])),
            str(tpe["direction_status"]),
            json.dumps(tpe["direction_counts"], sort_keys=True),
            str(tpe["independence_rule"]),
            json.dumps(tpe.get("shared_authors") or ()),
            int(bool(recomp.get("supported", False))),
            str(recomp.get("status", "none")),
            json.dumps(recomp, sort_keys=True),
        )
        _assert_no_private_strings(row, f"two_paper_edges[{tpe['key']}]", forbidden_tokens, leak_matcher=leak_matcher)
        two_paper_edge_rows.append(row)

    counts = cm_doc["counts"]
    if len(claim_rows) != int(counts["claims"]):
        raise ValueError(f"claim count mismatch: built {len(claim_rows)} vs claims_map {counts['claims']}")
    if len(node_rows) != int(counts["nodes"]):
        raise ValueError(f"node count mismatch: built {len(node_rows)} vs claims_map {counts['nodes']}")
    if len(link_rows) != int(counts["links"]):
        raise ValueError(f"link count mismatch: built {len(link_rows)} vs claims_map {counts['links']}")
    if "two_paper_edges" in counts and len(two_paper_edge_rows) != int(counts["two_paper_edges"]):
        raise ValueError(
            f"two_paper_edges count mismatch: built {len(two_paper_edge_rows)} vs claims_map {counts['two_paper_edges']}"
        )

    meta_row = (
        MAP_SQLITE_SCHEMA_VERSION,
        stamp,
        commit,
        len(paper_rows),
        len(claim_rows),
        len(node_rows),
        len(link_rows),
        int(counts["edge"]),
        int(counts["claim"]),
        len(mp_rows),
        len(ot_rows),
        DATA_LICENSE_NOTE,
    )
    _assert_no_private_strings(meta_row, "meta", forbidden_tokens, leak_matcher=leak_matcher)

    rel_path.mkdir(parents=True, exist_ok=True)
    db_dest = rel_path / MAP_SQLITE_FILENAME
    sha_dest = rel_path / MAP_SQLITE_SHA256_FILENAME
    lic_dest = rel_path / "LICENSE-DATA.md"
    meta_dest = rel_path / MAP_RELEASE_META_FILENAME

    with tempfile.TemporaryDirectory(prefix="a4b_map_sqlite_") as tmp_dir:
        tmp_db = Path(tmp_dir) / MAP_SQLITE_FILENAME
        conn = sqlite3.connect(tmp_db)
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = NORMAL")
            _create_schema(conn)
            conn.execute("INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", meta_row)
            conn.executemany("INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", paper_rows)
            conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", node_rows)
            conn.executemany("INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", link_rows)
            conn.executemany("INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", claim_rows)
            conn.executemany("INSERT INTO claim_diseases VALUES (?,?)", claim_disease_rows)
            conn.executemany("INSERT INTO method_performance_claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", mp_rows)
            conn.executemany("INSERT INTO open_targets_derived VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ot_rows)
            conn.executemany("INSERT INTO node_clusters VALUES (?,?,?,?,?,?)", node_cluster_rows)
            conn.executemany("INSERT INTO node_cluster_members VALUES (?,?,?)", node_cluster_member_rows)
            conn.executemany("INSERT INTO link_bundles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", link_bundle_rows)
            conn.executemany("INSERT INTO link_bundle_members VALUES (?,?)", link_bundle_member_rows)
            conn.executemany("INSERT INTO unresolved_term_candidates VALUES (?,?,?,?,?,?)", unresolved_rows)
            conn.executemany(
                "INSERT INTO two_paper_edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                two_paper_edge_rows,
            )
            conn.commit()
            conn.execute("VACUUM")
        finally:
            conn.close()
        shutil.copyfile(tmp_db, db_dest)

    sha256_hex = _sha256_file(db_dest)
    size_bytes = db_dest.stat().st_size
    sha_dest.write_text(f"{sha256_hex}  {MAP_SQLITE_FILENAME}\n", encoding="utf-8")
    shutil.copyfile(license_src, lic_dest)

    download_url = f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{MAP_SQLITE_FILENAME}"
    sha256_url = f"https://github.com/{clean_repo}/releases/download/{clean_tag}/{MAP_SQLITE_SHA256_FILENAME}"
    release_meta = {
        "schema_version": MAP_SQLITE_SCHEMA_VERSION,
        "filename": MAP_SQLITE_FILENAME,
        "sha256_filename": MAP_SQLITE_SHA256_FILENAME,
        "sha256": sha256_hex,
        "size_bytes": size_bytes,
        "built_at": stamp,
        "build_commit": commit,
        "paper_count": len(paper_rows),
        "claim_count": len(claim_rows),
        "node_count": len(node_rows),
        "link_count": len(link_rows),
        "edge_count": int(counts["edge"]),
        "single_claim_link_count": int(counts["claim"]),
        "method_performance_claim_count": len(mp_rows),
        "open_targets_row_count": len(ot_rows),
        "license": DATA_LICENSE_NOTE,
        "release_tag": clean_tag,
        "download_url": download_url,
        "sha256_url": sha256_url,
    }
    _assert_no_private_strings(release_meta, MAP_RELEASE_META_FILENAME, forbidden_tokens, leak_matcher=leak_matcher)
    meta_dest.write_text(json.dumps(release_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        **release_meta,
        "release_dir": str(rel_path),
        "sqlite_path": str(db_dest),
        "sha256_path": str(sha_dest),
        "license_path": str(lic_dest),
        "meta_path": str(meta_dest),
    }
