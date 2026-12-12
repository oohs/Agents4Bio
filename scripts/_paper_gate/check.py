"""Full trusted paper gate check subcommand and staged entry verification."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Any

from _paper_gate.common import (
    ALLOWED_ACCESS_STATUSES,
    CHECK_PAPER_TIMEOUT_S,
    ENTRY_FILES,
    FileClassification,
    GateError,
    GitHubAPI,
    MAX_YAML_DEPTH,
    SHA_RE,
    SITE_EXPORT_TIMEOUT_S,
    _git,
    _is_ghost_user,
    compute_body_hash,
    encode_summary,
    validate_login,
)
from _paper_gate.validation import (
    _amendment_identity_problems,
    _amendment_main_side,
    _check_data_provenance_matches_author,
    _claims_hash_problem,
    _confirmation_identity_problems,
    _confirmation_main_side,
    _cross_check_data_provenance,
    _extract_paper_ids_yaml_safe,
    _is_approver,
    _main_content_sha,
    _receipt_cap_problem,
    _review_identity_problems,
    _review_main_side,
    _self_reproduction_reason,
    _validate_commits_count,
    check_body_rules,
    check_paper_yaml_line_lengths,
    check_soft_limits,
    claims_content_sha256,
    classify_pr_files,
    extract_confirmation_identity_stdlib,
    extract_paper_ids_regex,
    extract_review_identity_stdlib,
    fetch_and_verify_blobs,
    find_duplicate_ids_on_main,
    lookup_original_contributor_id,
    parse_approval_comment,
    scan_raw_bytes,
    yaml_max_depth,
)

def _stage_env(repo_root: Path) -> dict[str, str]:
    allowed_env_keys = (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
    )
    env = {k: os.environ[k] for k in allowed_env_keys if k in os.environ}
    src_dir = repo_root / "src"
    if src_dir.is_dir():
        env["PYTHONPATH"] = str(src_dir)
    return env


def _load_web_build_module(repo_root: Path) -> tuple[Any, Path]:
    """Load web/build.py cleanly without mutating sys.path; fall back to this script's checkout for minimal test repos."""
    build_root = repo_root if (repo_root / "web" / "build.py").is_file() else Path(__file__).resolve().parents[2]
    mod_path = build_root / "web" / "build.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required site builder missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_gate_web_build_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached, build_root
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod, build_root


def _run_site_build_dry_run(
    repo_root: Path,
    export_dir: Path,
    dist_dir: Path,
    release_dir: Path,
) -> None:
    """Dry-run web/build.py's static site builder on the staged export so build-only crashes fail the gate."""
    build_mod, build_root = _load_web_build_module(repo_root)
    meta_path = release_dir / "map_release_meta.json"
    build_mod.build_first_slice(
        export_dir,
        dist_dir,
        repo_root=build_root,
        papers_root=repo_root / "papers",
        map_release_meta=meta_path if meta_path.is_file() else None,
    )


def _stage_and_check_entry(
    repo_root: Path,
    classification: FileClassification,
    raw_blobs: dict[str, bytes],
) -> tuple[dict[str, Any] | None, list[str]]:
    """Run check-paper, check-data, check_path_leaks, and site export dry-run on staged main copy."""
    import yaml
    from a4b.normaliser import view_entry
    from a4b.paper_check_v02 import _NoAliasLoader
    from a4b.registry import Registry

    # Parse all folder YAML blobs with _NoAliasLoader and check depth <= 12
    docs: dict[str, Any] = {}
    repro_docs: dict[str, Any] = {}
    review_docs: dict[str, Any] = {}
    conf_docs: dict[str, Any] = {}
    for rel, raw in sorted(raw_blobs.items()):
        try:
            doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            return None, [f"{rel}: YAML parse error ({type(exc).__name__}: {exc})"]
        if yaml_max_depth(doc) > MAX_YAML_DEPTH:
            return None, [f"{rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"]
        if rel == "claims.yaml":
            hash_problem = _claims_hash_problem(raw)
            if hash_problem:
                return None, [hash_problem]
        if rel in ENTRY_FILES:
            docs[rel[:-5]] = doc
        elif rel == "data.yaml":
            docs["data"] = doc
        elif rel.startswith("reproductions/"):
            repro_docs[rel] = doc
        elif rel.startswith("reviews/"):
            review_docs[rel] = doc
        elif rel.startswith("confirmations/"):
            conf_docs[rel] = doc
    if repro_docs:
        docs["reproductions"] = repro_docs
    if review_docs:
        docs["reviews"] = review_docs
    if conf_docs:
        docs["confirmations"] = conf_docs

    paper_doc = docs.get("paper")
    if not isinstance(paper_doc, dict):
        return None, ["paper.yaml: must be a YAML mapping"]

    target_dir = repo_root / classification.folder
    backup_dir: Path | None = None
    main_invalid: set[str] = set()
    main_invalid_conf: set[str] = set()
    main_disputed: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="a4b_stage_") as stage_tmp:
        try:
            if target_dir.exists():
                from a4b.confirmations import paper_confirmation_verdicts
                from a4b.reviews import contributor_claim_agreement, review_tally
                from a4b.verification import resolve_papers_verification_statuses

                main_invalid_items: list[dict[str, str]] = []
                main_invalid_conf_items: list[dict[str, str]] = []
                main_history: dict[Path, Any] = {}
                contributor_claim_agreement(
                    repo_root / "papers", only_dirs={target_dir.resolve()}, invalid_reviews=main_invalid_items,
                    history_cache=main_history,
                )
                review_tally(
                    repo_root / "papers", only_dirs={target_dir.resolve()}, invalid_reviews=main_invalid_items,
                    history_cache=main_history,
                )
                paper_confirmation_verdicts(
                    repo_root / "papers",
                    only_dirs={target_dir.resolve()},
                    invalid_confirmations=main_invalid_conf_items,
                )
                main_invalid = {item["path"] for item in main_invalid_items}
                main_invalid_conf = {item["path"] for item in main_invalid_conf_items}
                if classification.kind == "edit":
                    main_statuses = resolve_papers_verification_statuses(
                        repo_root / "papers",
                        repo_root=repo_root,
                        only_dirs={target_dir.resolve()},
                        history_cache=main_history,
                    )
                    main_disputed = {qid for qid, st in main_statuses.items() if st == "disputed"}
                backup_dir = Path(stage_tmp) / "backup"
                shutil.copytree(target_dir, backup_dir)
                shutil.rmtree(target_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            for name in ENTRY_FILES:
                (target_dir / name).write_bytes(raw_blobs[name])

            env = _stage_env(repo_root)

            # 1. a4b check-paper --verify-licence --json (core-touching classes only; stage before data.yaml)
            cp_out: dict[str, Any] = {}
            if classification.kind in ("new", "new_with_data", "edit"):
                try:
                    cp = subprocess.run(
                        [sys.executable, "-I", "-m", "a4b.cli", "check-paper", str(target_dir), "--verify-licence", "--json"],
                        capture_output=True,
                        text=True,
                        timeout=CHECK_PAPER_TIMEOUT_S,
                        env=env,
                        cwd=str(repo_root),
                    )
                except subprocess.TimeoutExpired:
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: check-paper timed out after {CHECK_PAPER_TIMEOUT_S}s"
                    ]

                try:
                    cp_out = json.loads(cp.stdout) if cp.stdout.strip() else {}
                except ValueError:
                    cp_out = {}

                if cp_out.get("result") == "not checked":
                    reason = cp_out.get("reason") or "the paper text could not be fetched"
                    return {"not_checked": True, "docs": docs}, [f"not checked: {reason}"]
                if cp.returncode != 0 or cp_out.get("result") != "passed":
                    errs = [f"{e.get('kind', 'ERR')}: {e.get('message', '')}" for e in (cp_out.get("errors") or [])]
                    if errs:
                        return None, errs
                    detail = ""
                    for stream in (cp.stderr or "", cp.stdout or ""):
                        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
                        if lines:
                            detail = lines[-1][:300]
                            break
                    msg = f"check-paper failed with exit code {cp.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    return None, [msg]
                if cp_out.get("text_source") != "fetched":
                    return None, [f"text_source must be 'fetched', got {cp_out.get('text_source')!r}"]
                if cp_out.get("identity") != "checked against the article's own identifiers":
                    return None, [f"paper identity was not verified: {cp_out.get('identity')!r}"]
                if cp_out.get("licence") not in ("checked against Europe PMC", "checked against the PMC mirror"):
                    return None, [f"paper licence was not verified: {cp_out.get('licence')!r}"]

            # Stage data.yaml, reproductions/*.yaml, reviews/*.yaml and confirmations/*.yaml after check-paper
            if "data.yaml" in raw_blobs:
                (target_dir / "data.yaml").write_bytes(raw_blobs["data.yaml"])
            for rel, raw in sorted(raw_blobs.items()):
                if rel.startswith(("reproductions/", "reviews/", "confirmations/")):
                    dest = target_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw)

            # 2. a4b check-data [--verify-sources] --json whenever data.yaml is present
            cd_out: dict[str, Any] = {}
            if "data.yaml" in raw_blobs:
                verify_sources = classification.kind in ("new_with_data", "data_add", "data_edit")
                cd_cmd = [sys.executable, "-I", "-m", "a4b.cli", "check-data", str(target_dir)]
                if verify_sources:
                    cd_cmd.append("--verify-sources")
                cd_cmd.append("--json")
                try:
                    cd = subprocess.run(
                        cd_cmd,
                        capture_output=True,
                        text=True,
                        timeout=CHECK_PAPER_TIMEOUT_S,
                        env=env,
                        cwd=str(repo_root),
                    )
                except subprocess.TimeoutExpired:
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: check-data timed out after {CHECK_PAPER_TIMEOUT_S}s"
                    ]

                try:
                    cd_out = json.loads(cd.stdout) if cd.stdout.strip() else {}
                except ValueError:
                    cd_out = {}

                if cd_out.get("not_checked") is True:
                    reason = cd_out.get("reason") or "Europe PMC could not be reached for source verification"
                    return {"not_checked": True, "docs": docs, "check_paper": cp_out, "check_data": cd_out}, [f"not checked: {reason}"]
                if cd.returncode != 0 or cd_out.get("passed") is not True:
                    errs = [str(e) for e in (cd_out.get("errors") or [])]
                    if errs:
                        return None, errs
                    detail = ""
                    for stream in (cd.stderr or "", cd.stdout or ""):
                        lines = [ln.strip() for ln in stream.splitlines() if ln.strip()]
                        if lines:
                            detail = lines[-1][:300]
                            break
                    msg = f"check-data failed with exit code {cd.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    return None, [msg]

            # 3. scripts/check_path_leaks.py on all PR-touched files (no tokens in env)
            if not classification.files_by_name:
                raise GateError("classification.files_by_name is unexpectedly empty for path leak scan")
            pr_rel_paths = sorted(classification.files_by_name)
            written_pr_paths = [target_dir / rel for rel in pr_rel_paths]
            leak_script = repo_root / "scripts" / "check_path_leaks.py"
            lp = subprocess.run(
                [sys.executable, "-I", str(leak_script), "--json", "--fail-on-unlisted-skips", *(str(p) for p in written_pr_paths)],
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
                cwd=str(repo_root),
            )
            try:
                lp_out = json.loads(lp.stdout) if lp.stdout.strip() else {}
            except ValueError:
                lp_out = {}
            if (
                lp.returncode != 0
                or lp_out.get("scanned_count") != len(written_pr_paths)
                or lp_out.get("skipped_count") != 0
                or lp_out.get("hits")
            ):
                return None, [
                    f"path leak guard failed (rc={lp.returncode}, scanned={lp_out.get('scanned_count')}, "
                    f"skipped={lp_out.get('skipped_count')}, hits={len(lp_out.get('hits') or [])})"
                ]

            # 4. Dry-run site export: view_entry + export_site_data + SQLite map release build
            export_invalid: list[dict[str, str]] = []
            staged_invalid_conf: list[dict[str, str]] = []

            def _run_site_export_dry_run() -> None:
                from a4b.confirmations import paper_confirmation_verdicts

                reg = Registry.load(repo_root)
                view_entry(target_dir, reg=reg, repo_root=repo_root)
                from a4b.compiler import materialize_open_core_views
                from a4b.diseases import VIEWS_REL, load_disease_curies, load_disease_folders
                from a4b.site import export_site_data

                views_dir = Path(stage_tmp) / "views"
                export_dir = Path(stage_tmp) / "export"
                release_dir = Path(stage_tmp) / "release"
                dist_dir = Path(stage_tmp) / "dist"
                materialize_open_core_views(
                    [repo_root / VIEWS_REL / folder for folder in load_disease_folders(repo_root)], views_dir
                )
                allow_untracked = (
                    {(target_dir / rel).resolve() for rel in classification.files_by_name}
                    if classification.kind == "review_add"
                    else None
                )
                export_summary = export_site_data(
                    load_disease_curies(repo_root),
                    repo_root / "papers",
                    views_dir,
                    export_dir,
                    reg=reg,
                    release_dir=release_dir,
                    repo_root=repo_root,
                    only_dirs={target_dir.resolve()},
                    allow_untracked_reviews=allow_untracked,
                )
                paper_confirmation_verdicts(
                    repo_root / "papers",
                    only_dirs={target_dir.resolve()},
                    invalid_confirmations=staged_invalid_conf,
                )
                _run_site_build_dry_run(repo_root, export_dir, dist_dir, release_dir)
                invalid = (export_summary.get("invalid_reviews") if isinstance(export_summary, dict) else None) or []
                export_invalid[:] = invalid

            if threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer"):
                class _SiteExportTimeout(BaseException):
                    pass

                prev_handler = signal.getsignal(signal.SIGALRM)

                def _on_site_export_alarm(_signum: int, _frame: Any) -> None:
                    raise _SiteExportTimeout()

                signal.signal(signal.SIGALRM, _on_site_export_alarm)
                signal.setitimer(signal.ITIMER_REAL, float(SITE_EXPORT_TIMEOUT_S))
                try:
                    _run_site_export_dry_run()
                except _SiteExportTimeout:
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: site export dry-run timed out after {SITE_EXPORT_TIMEOUT_S}s"
                    ]
                except Exception as exc:
                    return None, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0.0)
                    signal.signal(signal.SIGALRM, prev_handler)
            else:
                worker_err: list[Exception] = []

                def _worker() -> None:
                    try:
                        _run_site_export_dry_run()
                    except Exception as exc:
                        worker_err.append(exc)

                t = threading.Thread(target=_worker, daemon=True)
                t.start()
                t.join(timeout=float(SITE_EXPORT_TIMEOUT_S))
                if t.is_alive():
                    return {"not_checked": True, "docs": docs}, [
                        f"not checked: site export dry-run timed out after {SITE_EXPORT_TIMEOUT_S}s"
                    ]
                if worker_err:
                    exc = worker_err[0]
                    return None, [f"site export dry-run failed ({type(exc).__name__}: {exc})"]

            new_invalid = [item for item in export_invalid if item["path"] not in main_invalid]
            if new_invalid:
                return None, [f"{Path(item['path']).name}: {item['reason']}" for item in new_invalid]
            new_invalid_conf = [item for item in staged_invalid_conf if item["path"] not in main_invalid_conf]
            if new_invalid_conf:
                return None, [f"{Path(item['path']).name}: {item['reason']}" for item in new_invalid_conf]
            existing_invalid = [
                f"{Path(item['path']).name}: {item['reason']}" for item in export_invalid if item["path"] in main_invalid
            ]

            if main_disputed:
                from a4b.verification import resolve_papers_verification_statuses

                # Fresh history_cache: main_history predates the staged claims.yaml edit and would miss newly stale reviews.
                staged_statuses = resolve_papers_verification_statuses(
                    repo_root / "papers",
                    repo_root=repo_root,
                    only_dirs={target_dir.resolve()},
                )
                cleared = sorted(qid for qid in main_disputed if staged_statuses.get(qid) != "disputed")
                if cleared:
                    return None, [
                        f"edit would clear disputed status on {', '.join(cleared)}; "
                        "keep the disputed claim id — a dispute stays until a reader re-reviews"
                    ]

            return {
                "docs": docs, "check_paper": cp_out, "check_data": cd_out,
                "existing_invalid_reviews": existing_invalid,
            }, []
        finally:
            if target_dir.exists():
                shutil.rmtree(target_dir)
            if backup_dir is not None and backup_dir.exists():
                shutil.copytree(backup_dir, target_dir)



def _main_data_is_replaceable_junk(repo_root: Path, folder: str) -> bool:
    src_dir = str(repo_root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from a4b.data_tables import check_data_entry

    schema_root = repo_root if (repo_root / "schema" / "data_v0.1").is_dir() else None
    res = check_data_entry(repo_root / folder, repo_root=schema_root)
    return any(
        isinstance(st, dict) and st.get("replaceable_junk") is True
        for st in (res.get("verification_status") or {}).values()
    )



def _cross_check_reader_identity(
    raw_bytes: bytes, parsed_doc: Any, *, label: str, extractor: Any
) -> list[str]:
    """Fail closed if PyYAML (_NoAliasLoader) and the stdlib parser disagree on identity fields."""
    if not isinstance(parsed_doc, dict):
        return [f"{label} must be a YAML mapping"]
    prov = parsed_doc.get("provenance")
    if not isinstance(prov, dict):
        return [f"{label} must contain a provenance mapping"]
    py = {
        "paper_id": parsed_doc.get("paper_id"),
        "reviewer": prov.get("reviewer"),
        "reviewer_id": prov.get("reviewer_id"),
        "claims_sha256": parsed_doc.get("claims_sha256"),
        "claims_content_sha256": parsed_doc.get("claims_content_sha256"),
    }
    for key, want in (
        ("paper_id", str), ("reviewer", str), ("reviewer_id", int), ("claims_sha256", str), ("claims_content_sha256", str),
    ):
        if type(py[key]) is not want:
            return [f"{label} {key} must be a {want.__name__}, got {type(py[key]).__name__}"]
    try:
        std = extractor(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, GateError) as exc:
        return [f"{label} stdlib parser refused YAML: {exc}"]
    if std != py:
        return [f"{label} identity parser mismatch between PyYAML and stdlib parser (PyYAML={py!r}, stdlib={std!r})"]
    return []


def _cross_check_review_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    return _cross_check_reader_identity(raw_bytes, parsed_doc, label=label, extractor=extract_review_identity_stdlib)



def _amendment_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], repo_root: Path, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the amended review safely, hold it to the landed one, then run every check a new review passes."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    review_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[review_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
        old_text = (repo_root / cls.folder / review_rel).read_text(encoding="utf-8")
        old_doc = yaml.load(old_text, Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{review_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{review_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_review_identity(raw, doc, label=review_rel)
    if problems:
        return problems, False
    problems = _amendment_identity_problems(old_text, raw.decode("utf-8"), label=review_rel, pmcid=cls.pmcid, author_id=author_id)
    claims_raw = raw_blobs["claims.yaml"]
    try:
        content = _main_content_sha(claims_raw)
    except GateError as exc:
        problems.append(f"cannot check the claims hashes: {exc}")
    else:
        if doc["claims_sha256"] != hashlib.sha256(claims_raw).hexdigest() or doc["claims_content_sha256"] != content:
            problems.append("the entry changed after the review: the claims hashes no longer match the claims.yaml on main")

    def claim_ids(d: Any) -> set[str] | None:
        verdicts = d.get("verdicts") if isinstance(d, dict) else None
        if not isinstance(verdicts, list) or not all(isinstance(v, dict) and isinstance(v.get("claim_id"), str) for v in verdicts):
            return None
        return {v["claim_id"] for v in verdicts}

    new_ids, old_ids = claim_ids(doc), claim_ids(old_doc)
    if new_ids is None:
        problems.append(f"{review_rel}: verdicts must be a list of mappings that each name a claim_id")
    elif old_ids is not None and new_ids != old_ids:
        problems.append(
            f"an amendment cannot change the set of claim ids: added {sorted(new_ids - old_ids)}, removed {sorted(old_ids - new_ids)}"
        )
    if problems:
        return problems, False
    return _check_review_on_staged_copy(cls, raw_blobs, bound_id)


def _cross_check_confirmation_identity(raw_bytes: bytes, parsed_doc: Any, *, label: str) -> list[str]:
    return _cross_check_reader_identity(
        raw_bytes, parsed_doc, label=label, extractor=extract_confirmation_identity_stdlib
    )


def _check_confirmation_on_staged_copy(
    cls: FileClassification, raw_blobs: dict[str, bytes], contributor_id: int | None,
) -> tuple[list[str], bool]:
    """Run check_confirmation (plus KAN-268 copy check when non-reuse text can be fetched). Returns (problems, not_checked)."""
    import yaml
    from a4b.confirmations import check_confirmation
    from a4b.paper_check_v02 import _NoAliasLoader, check_entry

    conf_rel = next(iter(cls.files_by_name))
    with tempfile.TemporaryDirectory(prefix="a4b_conf_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        problems = check_confirmation(
            folder, folder / conf_rel, contributor_id=contributor_id, require_task_coverage=True
        )
        if problems:
            return problems, False
        paper_doc = yaml.load(raw_blobs["paper.yaml"].decode("utf-8"), Loader=_NoAliasLoader)
        access = paper_doc.get("access_status") if isinstance(paper_doc, dict) else None
        if access == "free_to_read_no_reuse":
            cp_out = check_entry(folder, fetch=True)
            if cp_out.get("result") == "not checked":
                reason = cp_out.get("reason") or "the paper text could not be fetched"
                return [f"not checked: {reason}"], True
            if cp_out.get("result") == "refused":
                return [
                    f"{e.get('kind', 'ERR')}: {e.get('message', '')}"
                    for e in (cp_out.get("errors") or [])
                ], False
    return [], False


def _confirmation_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], author_login: str, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the confirmation safely, bind its identity to the event, then validate confirmation + KAN-268 bounds."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    conf_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[conf_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{conf_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{conf_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_confirmation_identity(raw, doc, label=conf_rel)
    problems += _confirmation_identity_problems(
        raw.decode("utf-8"), label=conf_rel, pmcid=cls.pmcid, author_login=author_login,
        author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
    )
    if problems:
        return problems, False
    return _check_confirmation_on_staged_copy(cls, raw_blobs, bound_id)


def _check_review_on_staged_copy(
    cls: FileClassification, raw_blobs: dict[str, bytes], contributor_id: int | None,
) -> tuple[list[str], bool]:
    """Run check_review with quote verification on a copy of main's folder plus the new review. Returns (problems, not_checked)."""
    from a4b.paper_text import NoFullText, PaperTextError
    from a4b.reviews import check_review

    review_rel = next(iter(cls.files_by_name))
    with tempfile.TemporaryDirectory(prefix="a4b_review_") as tmp:
        folder = Path(tmp) / "papers" / cls.shard / cls.pmcid
        for rel, raw in raw_blobs.items():
            dest = folder / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        try:
            problems = check_review(folder, folder / review_rel, contributor_id=contributor_id, verify_quotes=True)
        except NoFullText as exc:
            return [f"No full text is available for {cls.pmcid} (PMC mirror or Europe PMC), so the quotes cannot be verified: {exc}"], False
        except PaperTextError as exc:
            return [f"not checked: quotes could not be verified ({exc})"], True
    return problems, False


def _review_content_problems(
    cls: FileClassification, raw_blobs: dict[str, bytes], author_login: str, author_id: int, bound_id: int | None,
) -> tuple[list[str], bool]:
    """Parse the review safely, bind its identity to the event, then run check_review. Returns (problems, not_checked)."""
    import yaml
    from a4b.paper_check_v02 import _NoAliasLoader

    review_rel = next(iter(cls.files_by_name))
    raw = raw_blobs[review_rel]
    try:
        doc = yaml.load(raw.decode("utf-8"), Loader=_NoAliasLoader)
    except Exception as exc:
        return [f"{review_rel}: YAML parse error ({type(exc).__name__}: {exc})"], False
    if yaml_max_depth(doc) > MAX_YAML_DEPTH:
        return [f"{review_rel}: YAML nesting depth exceeds {MAX_YAML_DEPTH}"], False
    problems = _cross_check_review_identity(raw, doc, label=review_rel)
    problems += _review_identity_problems(
        raw.decode("utf-8"), label=review_rel, pmcid=cls.pmcid, author_login=author_login,
        author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
    )
    if problems:
        return problems, False
    return _check_review_on_staged_copy(cls, raw_blobs, bound_id)


def run_check(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    event: str,
    *,
    expected_sha: str | None = None,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    stage_runner: Any = None,
    verdict_out: Path | None = None,
) -> dict[str, str] | None:
    """Run the full `gate` check. Returns validated output dict, or None if run should exit quietly."""
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open" or pr.get("draft"):
        return None
    head_sha = (pr.get("head") or {}).get("sha")
    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        raise GateError(f"invalid PR head SHA: {head_sha!r}")
    if expected_sha and head_sha != expected_sha:
        return None

    body_hash = compute_body_hash(pr.get("body"))
    checked_claims: list[str] = []

    def result(
        verdict: str, pmcid: str, reasons: list[str], mode: str = "entry", **extra: Any
    ) -> dict[str, str]:
        summary = {"verdict": verdict, "mode": mode, "pmcid": pmcid, "reasons": reasons, "body_hash": body_hash, **extra}
        out = {
            "verdict": verdict,
            "checked_sha": head_sha,
            "pmcid": pmcid,
            "summary_b64": encode_summary(summary),
        }
        if checked_claims:
            out["claims_hash"] = checked_claims[0]
        if verdict_out is not None and verdict != "tooling":
            checker_main_sha: str | None = None
            if (repo_root / ".git").exists():
                head_proc = _git(repo_root, "rev-parse", "HEAD", check=False)
                if head_proc.returncode == 0:
                    cand_main = head_proc.stdout.decode("ascii", errors="replace").strip()
                    if SHA_RE.fullmatch(cand_main):
                        checker_main_sha = cand_main
            artifact_payload = {
                "schema_version": 2,
                "pr_number": pr_number,
                "checked_sha": head_sha,
                "checker_main_sha": checker_main_sha,
                "verdict": verdict,
                "mode": mode,
                "pmcid": pmcid,
                "body_hash": body_hash,
                "event": event,
                "approval_comment_id": comment_id if (approved_by_comment and comment_id is not None) else None,
                "claims_hash": checked_claims[0] if checked_claims else "",
                "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reasons": reasons,
            }
            verdict_out.parent.mkdir(parents=True, exist_ok=True)
            verdict_out.write_text(json.dumps(artifact_payload, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        return out

    base_ref = (pr.get("base") or {}).get("ref")
    if base_ref != "main":
        return result("fail", "", [f"pull request base branch is {base_ref!r}, must be 'main'"])

    user = pr.get("user") or {}
    author_login = validate_login(user.get("login"))
    author_id = user.get("id")
    if not author_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
        return result("fail", "", ["pull request author login or numeric id is invalid"])

    owner = owner_login or api.repo.split("/", 1)[0]
    commits_err = _validate_commits_count(pr)
    if commits_err:
        return result("fail", "", [commits_err])

    approval_comment: dict[str, Any] | None = None
    if event == "issue_comment" or (event == "workflow_dispatch" and comment_id is not None):
        if comment_id is None:
            return None
        approval_comment = api.get_comment(comment_id)
        ok, _ = parse_approval_comment(approval_comment, head_sha)
        if not ok:
            if event == "issue_comment":
                return None
            approval_comment = None

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    cls = classify_pr_files(files, changed_files_count, repo_root)
    tracker = getattr(api, "tracker", None)
    if cls.pmcid:
        if tracker is not None:
            tracker.rekey_paper(f"PR#{pr_number}", cls.pmcid)
            tracker.set_papers_count(1)
        if hasattr(api, "set_paper_context"):
            api.set_paper_context(cls.pmcid)
    else:
        if hasattr(api, "set_paper_context"):
            api.set_paper_context(None)
        if tracker is not None:
            tracker.per_paper.pop(f"PR#{pr_number}", None)
            tracker.set_papers_count(0)
    if cls.kind in ("tooling", "flag", "fail"):
        return result(cls.kind, cls.pmcid, cls.reasons, mode=cls.kind)

    is_suggestion = False
    approved_by_comment = False
    original_contributor_id: int | None = None
    main_contributor: str | None = None
    data_owner_id: int | None = None
    is_own_data_edit = False
    main_data_doc: Any = None
    main_data_xcheck_errs: list[str] = []

    if cls.kind == "edit":
        original_contributor_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        main_paper_text = (repo_root / cls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
        main_contributor = _extract_paper_ids_yaml_safe(main_paper_text, f"{cls.folder}/paper.yaml").get("contributor")
        if original_contributor_id is None or author_id != original_contributor_id:
            is_suggestion = True
            if event in ("issue_comment", "workflow_dispatch") and approval_comment is not None:
                if not _is_approver(approval_comment, owner, original_contributor_id):
                    if event == "issue_comment":
                        return None
                else:
                    approved_by_comment = True
        elif event == "issue_comment":
            return None
    elif cls.kind == "data_edit":
        import yaml
        from a4b.paper_check_v02 import _NoAliasLoader

        main_data_bytes = (repo_root / cls.folder / "data.yaml").read_bytes()
        try:
            main_data_doc = yaml.load(main_data_bytes.decode("utf-8"), Loader=_NoAliasLoader)
        except Exception as exc:
            raise GateError(f"main {cls.folder}/data.yaml is invalid YAML: {exc}") from exc
        main_data_xcheck_errs = _cross_check_data_provenance(
            main_data_bytes, main_data_doc, label=f"{cls.folder}/data.yaml (main)"
        )
        main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
        main_d_uid = main_d_prov.get("contributor_id")
        data_owner_id = (
            main_d_uid
            if (not main_data_xcheck_errs and type(main_d_uid) is int and main_d_uid >= 1)
            else None
        )
        is_own_data_edit = data_owner_id is not None and author_id == data_owner_id
        if is_own_data_edit:
            if event == "issue_comment":
                return None
        elif event in ("issue_comment", "workflow_dispatch") and approval_comment is not None:
            if not _is_approver(approval_comment, owner, data_owner_id):
                if event == "issue_comment":
                    return None
            else:
                approved_by_comment = True
    elif event == "issue_comment":
        # new, new_with_data, data_add, reproduction_add, review_add, and confirmation_add are never approved via issue_comment.
        return None

    if cls.kind == "data_add":
        paper_owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        if paper_owner_id is None or author_id != paper_owner_id:
            return result(
                "flag", cls.pmcid,
                ["data.yaml may be added automatically only by the paper's contributor; owner review"],
                mode=cls.kind,
            )

    if cls.kind == "reproduction_add":
        repro_rel = next(iter(cls.files_by_name))
        repro_stem = Path(repro_rel).stem
        if repro_stem != author_login.lower():
            return result(
                "fail",
                cls.pmcid,
                [f"reproduction filename {repro_rel!r} must match pull request author {author_login.lower()!r}"],
                mode=cls.kind,
            )

    review_bound_id: int | None = None
    main_review_flags: list[str] = []
    if cls.kind == "review_add":
        review_rel = next(iter(cls.files_by_name))
        if Path(review_rel).stem != author_login.lower():
            return result(
                "fail",
                cls.pmcid,
                [f"review filename {review_rel!r} must match pull request author {author_login.lower()!r}"],
                mode=cls.kind,
            )
        main_verdict, main_reasons, review_bound_id = _review_main_side(api, repo_root, cls, author_login, author_id)
        if main_verdict == "fail":
            return result(main_verdict, cls.pmcid, main_reasons, mode=cls.kind)
        main_review_flags = main_reasons if main_verdict == "flag" else []

    conf_bound_id: int | None = None
    main_confirm_flags: list[str] = []
    if cls.kind == "confirmation_add":
        conf_rel = next(iter(cls.files_by_name))
        if Path(conf_rel).stem != author_login.lower():
            return result(
                "fail",
                cls.pmcid,
                [f"confirmation filename {conf_rel!r} must match pull request author {author_login.lower()!r}"],
                mode=cls.kind,
            )
        main_verdict, main_reasons, conf_bound_id = _confirmation_main_side(api, repo_root, cls, author_login, author_id)
        if main_verdict == "fail":
            return result(main_verdict, cls.pmcid, main_reasons, mode=cls.kind)
        main_confirm_flags = main_reasons if main_verdict == "flag" else []

    if cls.kind == "review_amend":
        amend_verdict, amend_reasons = _amendment_main_side(repo_root, cls, author_id)
        if amend_verdict != "ok":
            return result(amend_verdict, cls.pmcid, amend_reasons, mode=cls.kind)
        main_verdict, main_reasons, review_bound_id = _review_main_side(
            api, repo_root, cls, author_login, author_id, amend=True,
        )
        if main_verdict == "fail":
            return result(main_verdict, cls.pmcid, main_reasons, mode=cls.kind)
        main_review_flags = main_reasons if main_verdict == "flag" else []

    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, head_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        return result("fail", cls.pmcid, fetch_problems, mode=cls.kind)

    byte_problems: list[str] = []
    for rel, raw in sorted(raw_blobs.items()):
        byte_problems.extend(scan_raw_bytes(rel, raw))
    if byte_problems:
        return result("fail", cls.pmcid, byte_problems, mode=cls.kind)

    paper_text = raw_blobs["paper.yaml"].decode("utf-8")
    if cls.kind in ("new", "new_with_data", "edit"):
        line_problems = check_paper_yaml_line_lengths(paper_text)
        if line_problems:
            return result("fail", cls.pmcid, line_problems, mode=cls.kind)

    if cls.kind in ("new", "new_with_data", "edit") and "claims.yaml" in raw_blobs:
        hash_problem = _claims_hash_problem(raw_blobs["claims.yaml"])
        if hash_problem:
            return result("fail", cls.pmcid, [hash_problem], mode=cls.kind)

    if cls.kind in ("new", "new_with_data"):
        head_ids = extract_paper_ids_regex(paper_text)
        dup_problems = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"), use_yaml=True,
        )
        if dup_problems:
            return result("fail", cls.pmcid, dup_problems, mode=cls.kind)

    if cls.kind == "review_add":
        review_problems, review_not_checked = _review_content_problems(
            cls, raw_blobs, author_login, author_id, review_bound_id
        )
        if review_problems:
            return result("fail", cls.pmcid, review_problems, mode=cls.kind, not_checked=review_not_checked)
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims.append(f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}")

    if cls.kind == "review_amend":
        review_problems, review_not_checked = _amendment_content_problems(cls, raw_blobs, repo_root, author_id, review_bound_id)
        if review_problems:
            return result("fail", cls.pmcid, review_problems, mode=cls.kind, not_checked=review_not_checked)
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims.append(f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}")

    if cls.kind == "confirmation_add":
        conf_problems, conf_not_checked = _confirmation_content_problems(
            cls, raw_blobs, author_login, author_id, conf_bound_id
        )
        if conf_problems:
            return result("fail", cls.pmcid, conf_problems, mode=cls.kind, not_checked=conf_not_checked)
        claims_blob = raw_blobs["claims.yaml"]
        checked_claims.append(f"{hashlib.sha256(claims_blob).hexdigest()}:{claims_content_sha256(claims_blob)}")

    runner = stage_runner or _stage_and_check_entry
    stage_out, stage_problems = runner(repo_root, cls, raw_blobs)
    if stage_problems:
        not_checked = bool(stage_out and stage_out.get("not_checked"))
        return result("fail", cls.pmcid, stage_problems, mode=cls.kind, not_checked=not_checked)

    for line in (stage_out or {}).get("existing_invalid_reviews") or []:
        print(f"note: review already invalid on main, not caused by this pull request: {line}", file=sys.stderr)
    docs = (stage_out or {}).get("docs") or {}
    paper_doc = docs.get("paper") or {}
    data_doc = docs.get("data") or {}
    repro_docs = docs.get("reproductions") or {}
    review_flag_reasons: list[str] = []

    if cls.kind in ("new", "new_with_data"):
        parsed_pmid = str(paper_doc.get("pmid")) if paper_doc.get("pmid") is not None else None
        parsed_doi = str(paper_doc.get("doi")) if paper_doc.get("doi") is not None else None
        parsed_dups = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, parsed_pmid, parsed_doi, use_yaml=True,
        )
        if parsed_dups:
            return result("fail", cls.pmcid, parsed_dups, mode=cls.kind)

    meta_problems: list[str] = []
    if cls.kind in ("new", "new_with_data", "edit"):
        if paper_doc.get("schema_version") != "0.4":
            meta_problems.append(f"schema_version must be '0.4', got {paper_doc.get('schema_version')!r}")
        for doc_key in ("experiments", "claims"):
            sub_doc = docs.get(doc_key)
            if isinstance(sub_doc, dict) and sub_doc.get("schema_version") != "0.4":
                meta_problems.append(
                    f"{doc_key}.yaml schema_version must be '0.4', got {sub_doc.get('schema_version')!r} "
                    "(mixed older/0.4 folders are refused; rewrite the whole folder as '0.4')"
                )
        if paper_doc.get("paper_id") != cls.pmcid or paper_doc.get("pmcid") != cls.pmcid:
            meta_problems.append(f"paper_id and pmcid must both equal {cls.pmcid!r}")
        if paper_doc.get("access_status") not in ALLOWED_ACCESS_STATUSES:
            meta_problems.append(f"access_status must be one of {list(ALLOWED_ACCESS_STATUSES)}")
        prov = paper_doc.get("provenance")
        if not isinstance(prov, dict):
            meta_problems.append("paper.yaml must contain a provenance mapping")
            contributor = None
        else:
            contributor = prov.get("contributor")
            if not isinstance(contributor, str) or not contributor or contributor == "demo_seed":
                meta_problems.append("provenance.contributor must be a valid GitHub login and not 'demo_seed'")
        if contributor is not None:
            if is_suggestion:
                if contributor != main_contributor:
                    meta_problems.append(
                        f"suggestion must leave provenance.contributor unchanged ({main_contributor!r}), got {contributor!r}"
                    )
            else:
                if contributor != author_login:
                    meta_problems.append(
                        f"provenance.contributor {contributor!r} must equal pull request author {author_login!r}"
                    )

    replaceable_junk_reasons: list[str] = []
    if cls.kind in ("new_with_data", "data_add", "data_edit"):
        if not isinstance(data_doc, dict):
            meta_problems.append("data.yaml must be a YAML mapping")
        else:
            meta_problems.extend(
                _cross_check_data_provenance(raw_blobs["data.yaml"], data_doc, label="data.yaml")
            )
            d_prov = data_doc.get("provenance") if isinstance(data_doc.get("provenance"), dict) else {}
            d_contrib = d_prov.get("contributor")
            d_uid = d_prov.get("contributor_id")
            if cls.kind in ("new_with_data", "data_add") or is_own_data_edit:
                meta_problems.extend(
                    _check_data_provenance_matches_author(
                        data_doc.get("paper_id"),
                        d_contrib,
                        d_uid,
                        label="data.yaml",
                        expected_pmcid=cls.pmcid,
                        author_login=author_login,
                        author_id=author_id,
                    )
                )
            else:
                meta_problems.extend(main_data_xcheck_errs)
                main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
                main_d_contrib = main_d_prov.get("contributor")
                main_d_uid = main_d_prov.get("contributor_id")
                if data_doc.get("paper_id") != cls.pmcid:
                    meta_problems.append(f"data.yaml paper_id {data_doc.get('paper_id')!r} must equal {cls.pmcid!r}")
                same_prov = (
                    not isinstance(d_uid, bool)
                    and d_uid == main_d_uid
                    and isinstance(d_contrib, str)
                    and isinstance(main_d_contrib, str)
                    and d_contrib.lower() == main_d_contrib.lower()
                )
                if same_prov:
                    is_suggestion = True
                else:
                    author_matches = not _check_data_provenance_matches_author(
                        data_doc.get("paper_id"),
                        d_contrib,
                        d_uid,
                        label="data.yaml",
                        expected_pmcid=cls.pmcid,
                        author_login=author_login,
                        author_id=author_id,
                    )
                    if author_matches and _main_data_is_replaceable_junk(repo_root, cls.folder):
                        replaceable_junk_reasons.append(
                            f"data.yaml replacement for replaceable_junk entry by {author_login} requires owner review"
                        )
                    else:
                        meta_problems.append(
                            "third-party data.yaml edit must keep original provenance (as a suggestion) "
                            "unless the main entry is flagged replaceable_junk"
                        )

    if cls.kind == "reproduction_add":
        import yaml
        from a4b.paper_check_v02 import _NoAliasLoader

        repro_rel = next(iter(cls.files_by_name))
        repro_doc = repro_docs.get(repro_rel)
        if not isinstance(repro_doc, dict):
            meta_problems.append(f"{repro_rel} must be a YAML mapping")
        else:
            meta_problems.extend(
                _cross_check_data_provenance(raw_blobs[repro_rel], repro_doc, label=repro_rel)
            )
            r_prov = repro_doc.get("provenance") if isinstance(repro_doc.get("provenance"), dict) else {}
            meta_problems.extend(
                _check_data_provenance_matches_author(
                    repro_doc.get("paper_id"),
                    r_prov.get("contributor"),
                    r_prov.get("contributor_id"),
                    label=repro_rel,
                    expected_pmcid=cls.pmcid,
                    author_login=author_login,
                    author_id=author_id,
                )
            )
        try:
            main_data_bytes = (repo_root / cls.folder / "data.yaml").read_bytes()
            main_data_doc = yaml.load(main_data_bytes.decode("utf-8"), Loader=_NoAliasLoader)
        except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
            raise GateError(f"main {cls.folder}/data.yaml is invalid YAML: {exc}") from exc
        meta_problems.extend(
            _cross_check_data_provenance(main_data_bytes, main_data_doc, label=f"{cls.folder}/data.yaml (main)")
        )
        main_d_prov = (main_data_doc.get("provenance") or {}) if isinstance(main_data_doc, dict) else {}
        main_d_uid = main_d_prov.get("contributor_id")
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        self_reason = _self_reproduction_reason(
            author_login,
            author_id,
            data_owner_id,
            main_d_prov.get("contributor"),
            main_d_uid,
        )
        if self_reason:
            meta_problems.append(self_reason)
        for existing_rel, existing_doc in sorted(repro_docs.items()):
            if existing_rel == repro_rel or not isinstance(existing_doc, dict):
                continue
            meta_problems.extend(
                _cross_check_data_provenance(raw_blobs[existing_rel], existing_doc, label=existing_rel)
            )
            ex_uid = (existing_doc.get("provenance") or {}).get("contributor_id")
            if not isinstance(ex_uid, bool) and ex_uid == author_id:
                meta_problems.append(
                    f"duplicate reproduction by contributor_id {author_id} (already in {existing_rel})"
                )

    if cls.kind == "edit" and "paper.yaml" in cls.files_by_name and paper_doc.get("access_status") != "open_access_reuse":
        import yaml
        from a4b.paper_check_v02 import _NoAliasLoader

        main_folder = repo_root / cls.folder
        stored_reviews = (main_folder / "reviews").is_dir() and any((main_folder / "reviews").glob("*.yaml"))
        try:
            main_paper = yaml.load((main_folder / "paper.yaml").read_text(encoding="utf-8"), Loader=_NoAliasLoader)
        except Exception:
            was_open = True
        else:
            was_open = not isinstance(main_paper, dict) or main_paper.get("access_status") == "open_access_reuse"
        if stored_reviews and was_open:
            review_flag_reasons.append(
                f"access_status changes from open_access_reuse to {paper_doc.get('access_status')!r} on a paper whose reviews store quotes; owner review"
            )

    if cls.kind in ("review_add", "review_amend"):
        if paper_doc.get("access_status") != "open_access_reuse" and not any("access_status" in r for r in main_review_flags):
            review_flag_reasons.append(
                f"access_status is {paper_doc.get('access_status')!r}; only open_access_reuse papers take reviews"
            )

    if cls.kind == "confirmation_add":
        if paper_doc.get("access_status") not in ("free_to_read_no_reuse", "closed_access") and not any("access_status" in r for r in main_confirm_flags):
            review_flag_reasons.append(
                f"access_status is {paper_doc.get('access_status')!r}; confirmations are for paywalled or non-reuse papers; owner review"
            )

    if meta_problems:
        return result("fail", cls.pmcid, meta_problems, mode="suggestion" if is_suggestion else cls.kind)

    if cls.kind == "reproduction_add":
        cap_problem = _receipt_cap_problem(repo_root, author_id)
        if cap_problem:
            return result("fail", cls.pmcid, [cap_problem], mode=cls.kind)

    if cls.kind in ("new_with_data", "data_add", "data_edit"):
        orphaned = ((stage_out or {}).get("check_data") or {}).get("orphaned_claims") or []
        if orphaned:
            claim_ids = sorted({str(o.get("claim_id") or "") for o in orphaned if isinstance(o, dict)})
            return result(
                "fail", cls.pmcid, [f"claim_evidence names claim_id(s) not in claims.yaml: {', '.join(claim_ids)}"],
                mode="suggestion" if is_suggestion else cls.kind,
            )

    cp_out = (stage_out or {}).get("check_paper") or {}
    completeness = cp_out.get("completeness") if isinstance(cp_out, dict) else None
    completeness_summary: dict[str, Any] | None = None
    if isinstance(completeness, dict) and completeness.get("status") == "checked":
        completeness_summary = {
            "status": "checked",
            "n_claims": int(completeness.get("n_claims") or 0),
            "n_figures": int(completeness.get("n_figures") or 0),
            "n_tables": int(completeness.get("n_tables") or 0),
            "word_count": int(completeness.get("word_count") or 0),
            "result_stat_sentences": int(completeness.get("result_stat_sentences") or 0),
            "uncovered_figures": [int(x) for x in (completeness.get("uncovered_figures") or [])],
            "uncovered_tables": [int(x) for x in (completeness.get("uncovered_tables") or [])],
            "claims_per_figure": completeness.get("claims_per_figure"),
            "sparse_flag": bool(completeness.get("sparse_flag")),
            "severe_sparse_flag": bool(completeness.get("severe_sparse_flag")),
        }

    # Soft limits, orphaned claims, replaceable_junk replacement, & body rules -> flag
    flag_reasons = (
        check_soft_limits(raw_blobs, docs, classification=cls)
        + check_body_rules(pr.get("body"), cls.pmcid)
        + replaceable_junk_reasons
        + main_review_flags
        + main_confirm_flags
        + review_flag_reasons
    )
    if cls.kind == "edit" and "claims.yaml" in cls.files_by_name and "data.yaml" in raw_blobs:
        cd_out = (stage_out or {}).get("check_data") or {}
        orphaned = cd_out.get("orphaned_claims") or []
        if orphaned:
            claim_ids = sorted({str(o.get("claim_id") or "") for o in orphaned if isinstance(o, dict) and o.get("claim_id")})
            flag_reasons.append(
                f"editing claims.yaml orphaned {len(orphaned)} claim_evidence row(s) in data.yaml: "
                f"{', '.join(claim_ids) or 'unknown'}"
            )

    extra_summary: dict[str, Any] = {}
    if completeness_summary is not None:
        extra_summary["completeness"] = completeness_summary

    mode = "suggestion" if is_suggestion else cls.kind
    if flag_reasons:
        return result("flag", cls.pmcid, flag_reasons, mode=mode, **extra_summary)
    if is_suggestion and not approved_by_comment:
        return result(
            "suggest", cls.pmcid, ["passed all checks; awaiting contributor or owner approval"],
            mode="suggestion", **extra_summary,
        )
    if (
        cls.kind in ("new", "new_with_data")
        and paper_doc.get("kind") == "research"
        and completeness_summary is not None
        and completeness_summary.get("severe_sparse_flag")
    ):
        n_claims = completeness_summary["n_claims"]
        n_figures = completeness_summary["n_figures"]
        n_tables = completeness_summary["n_tables"]
        word_count = completeness_summary["word_count"]
        cpf = completeness_summary.get("claims_per_figure")
        if isinstance(cpf, (int, float)) and not isinstance(cpf, bool) and math.isfinite(cpf):
            cpf_text = f"{cpf:.2f}"
        elif n_figures > 0:
            cpf_text = f"{n_claims / n_figures:.2f}"
        else:
            cpf_text = "n/a"
        uncovered_figs = completeness_summary["uncovered_figures"]
        uncovered_tabs = completeness_summary["uncovered_tables"]
        suggest_reasons = [
            f"entry reports {n_claims} claim(s) across {n_figures} main figure(s) "
            f"({cpf_text} claims/figure, below 1.00), {n_tables} main table(s), and ~{word_count} words",
        ]
        if uncovered_figs:
            suggest_reasons.append(f"uncovered main figure(s): {', '.join(str(x) for x in uncovered_figs)}")
        if uncovered_tabs:
            suggest_reasons.append(f"uncovered main table(s): {', '.join(str(x) for x in uncovered_tabs)}")
        suggest_reasons.append(
            "please ask your agent to read the remaining Results subsections and extract claims from the "
            "uncovered main figures and tables (or note why a figure/table has no extractable claims) "
            "before re-pushing"
        )
        return result("suggest", cls.pmcid, suggest_reasons, mode=mode, **extra_summary)
    return result("merge", cls.pmcid, [], mode=mode, **extra_summary)

