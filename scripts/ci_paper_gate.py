#!/usr/bin/env python3
"""Trusted paper gate for Agents for Biology (KAN-187).

Subcommands:
  preflight  Stdlib-only early filter for issue_comment approval events.
  pushbound  Stdlib-only per-account bound on pull_request_target runs, before the gate job starts.
  queue      Stdlib-only queued-PR labelling/commenting and sweep dispatch.
  check      Full trusted paper check (runs in `gate` job on code from main).
  merge      Stdlib + git only re-verification, squash merge, and Pages dispatch.
  report     Stdlib-only label update and hardened sticky comment.

Implementation lives in stdlib-importable internal modules under `scripts/_paper_gate/`.
This entry point re-exports all top-level symbols for backwards compatibility.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Ensure scripts/ is importable under `python3 -I` (isolated mode) and spec_from_file_location.
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.append(_SCRIPTS_DIR)

from _paper_gate import check as _check  # noqa: E402
from _paper_gate import common as _common  # noqa: E402
from _paper_gate import merge as _merge  # noqa: E402
from _paper_gate import preflight as _preflight  # noqa: E402
from _paper_gate import report as _report  # noqa: E402
from _paper_gate import telemetry as _telemetry  # noqa: E402
from _paper_gate import validation as _validation  # noqa: E402

from _paper_gate.common import (  # noqa: E402
    ACTIVE_RUN_STATUSES,
    ALLOWED_ACCESS_STATUSES,
    API_TIMEOUT_S,
    APPROVE_RE,
    B64_RE,
    BACKTICK_RUN_RE,
    BODY_BLOCKED_RE,
    BODY_HASH_RE,
    BODY_PAPER_RE,
    CHECK_PAPER_TIMEOUT_S,
    CHECKED_CLAIMS_RE,
    COMMENT_TRIGGER_MAX_PER_ACTOR_PER_HOUR,
    CONFIRMATION_AUTO_MERGE,
    CONFIRMATION_MAX_FILES,
    CONFIRMATION_PATH_RE,
    CONFIRMATION_REL_RE,
    CONFIRMATION_SLOTS,
    DATA_AUTO_MERGE,
    DATA_PATH_RE,
    DATA_RECEIPT_CAP_PER_DAY,
    DATA_RECEIPT_WINDOW_HOURS,
    ENTRY_FILES,
    FileClassification,
    GATE_CONCURRENCY_WINDOW_MINUTES,
    GATE_LABELS,
    GHOST_USER_ID,
    GHOST_USER_LOGIN,
    GIT_TIMEOUT_S,
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    GateError,
    GitHubAPI,
    GitHubHTTPError,
    LOGIN_RE,
    MAX_CITATIONS,
    MAX_CLAIMS,
    MAX_COMMENT_CHARS,
    MAX_CONCURRENT_GATES_PER_AUTHOR,
    MAX_CONFIRMATION_YAML_BYTES,
    MAX_DATA_YAML_BYTES,
    MAX_FETCH_BLOB_BYTES,
    MAX_FILE_BYTES,
    MAX_INT_TEXT,
    MAX_MERGE_DETAIL_CHARS,
    MAX_PAPER_YAML_LINE_CHARS,
    MAX_PR_BODY_CHARS,
    MAX_PR_COMMITS,
    MAX_PR_FILES,
    MAX_RECEIPTS_SCANNED,
    MAX_REPRO_YAML_BYTES,
    MAX_REPRODUCTION_FILES,
    MAX_REVIEW_YAML_BYTES,
    MAX_STRING_CHARS,
    MAX_SUMMARY_B64_BYTES,
    MAX_YAML_DEPTH,
    MENTION_RE,
    MERGE_BASE_MODIFIED_ATTEMPTS,
    MERGE_BASE_MODIFIED_BACKOFF_S,
    MERGE_BASE_MODIFIED_TEXT,
    MERGE_RETRY_DEADLINE_S,
    MERGE_STATUS_403,
    MERGE_STATUS_DUP,
    MERGE_STATUS_STALE,
    MERGE_VERIFY_ATTEMPTS,
    PAPER_PATH_RE,
    PMCID_RE,
    PUSH_RUNS_PER_PAGE,
    PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR,
    REPO_RE,
    REPRO_PATH_RE,
    REPRO_REL_RE,
    REPRODUCTION_AUTO_MERGE,
    RETRY_STATUSES,
    REVIEW_AUTO_MERGE,
    REVIEW_MAX_AMENDMENTS,
    REVIEW_MAX_FILES,
    REVIEW_PATH_RE,
    REVIEW_REL_RE,
    REVIEW_SLOTS,
    SHA_RE,
    SITE_EXPORT_TIMEOUT_S,
    STALE_MAIN_MARKER_RE,
    STICKY_MARKER,
    TRIGGER_RATE_WINDOW_HOURS,
    USER_AGENT,
    VALID_VERDICTS,
    _HEX64_RE,
    _RUN_PR_RE,
    _YAML_SCALAR_RE,
    _git,
    _is_ghost_user,
    _parse_iso_utc,
    _sanitize_merge_detail,
    compute_body_hash,
    decode_summary,
    encode_summary,
    validate_login,
    validate_nonneg_int,
    validate_output_token,
    validate_pmcid,
    validate_positive_int,
    validate_repo,
    validate_sha,
    write_github_output,
)
from _paper_gate.telemetry import RateLimitTracker, flush_tracker_outputs  # noqa: E402
from _paper_gate.validation import (  # noqa: E402
    FORBIDDEN_EXTRA_CODEPOINTS,
    FORBIDDEN_UNICODE_CATEGORIES,
    _CONTENT_SHA_HINTS,
    _REVIEW_RAW_CHANGE_RE,
    _YAML_FORBIDDEN_START_CHARS,
    _YAML_SPECIAL_PLAIN_RE,
    _amendment_identity_problems,
    _amendment_main_side,
    _canonical_yaml_value,
    _check_data_provenance_matches_author,
    _claims_hash_problem,
    _claims_sort_key,
    _claims_sorted,
    _confirmation_identity_problems,
    _confirmation_main_side,
    _cross_check_data_provenance,
    _extract_paper_ids_yaml,
    _extract_paper_ids_yaml_safe,
    _extract_reader_identity_stdlib,
    _fresh_confirmation_count,
    _fresh_login_dir_count,
    _fresh_review_count,
    _is_approver,
    _ls_tree_folder,
    _main_content_sha,
    _match_entry_path,
    _max_string_len,
    _norm_doi,
    _parse_review_changes_raw,
    _parse_yaml_scalar_stdlib,
    _reader_identity_problems,
    _receipt_cap_problem,
    _review_amendment_count,
    _review_identity_problems,
    _review_main_side,
    _review_text_is_fresh,
    _scan_quoted_end_stdlib,
    _self_reproduction_reason,
    _split_mapping_line_stdlib,
    _strip_yaml_comment_stdlib,
    _top_level_scalar,
    _unquote_yaml_key_stdlib,
    _validate_commits_count,
    _validate_rel_in_folder,
    _validate_single_line_value_stdlib,
    check_body_rules,
    check_paper_yaml_line_lengths,
    check_soft_limits,
    claims_content_sha256,
    classify_pr_files,
    count_receipts_by_id,
    extract_confirmation_identity_stdlib,
    extract_data_provenance_stdlib,
    extract_paper_ids_regex,
    extract_review_identity_stdlib,
    fetch_and_verify_blobs,
    find_duplicate_ids_on_main,
    lookup_original_contributor_id,
    parse_approval_comment,
    scan_raw_bytes,
    set_checked_claims,
    yaml_max_depth,
)
from _paper_gate.preflight import (  # noqa: E402
    _comment_rate_exceeded,
    _extract_run_pr_number,
    _filter_recent_runs,
    _gates_ahead,
    _list_pushed_runs,
    _push_rate_exceeded,
    _run_sort_key,
    run_preflight,
    run_pushbound,
)
from _paper_gate.check import (  # noqa: E402
    _amendment_content_problems,
    _check_confirmation_on_staged_copy,
    _check_review_on_staged_copy,
    _confirmation_content_problems,
    _cross_check_confirmation_identity,
    _cross_check_reader_identity,
    _cross_check_review_identity,
    _load_web_build_module,
    _main_data_is_replaceable_junk,
    _review_content_problems,
    _run_site_build_dry_run,
    _stage_and_check_entry,
    _stage_env,
    run_check,
)
from _paper_gate.merge import (  # noqa: E402
    MainRefreshError,
    _verify_for_merge,
    refresh_main_checkout,
    run_merge,
)
from _paper_gate.report import (  # noqa: E402
    QUEUED_BODY,
    QUEUED_DONE_BODY,
    QUEUED_LABEL,
    QUEUED_MARKER,
    _break_mentions,
    _coerce_summary_int,
    _coerce_summary_int_list,
    _find_queued_comment,
    _find_sticky_comment,
    _format_completeness_summary,
    _is_gate_bot,
    _newest,
    _safe_fence,
    render_sticky_comment,
    run_queue_job,
    run_queued_comment,
    run_report,
)

_SUBMODULES: tuple[types.ModuleType, ...] = (
    _common,
    _validation,
    _preflight,
    _check,
    _merge,
    _report,
)


def _build_symbol_modules() -> dict[str, tuple[types.ModuleType, ...]]:
    owners: dict[str, list[types.ModuleType]] = {}
    for mod in _SUBMODULES:
        for name in mod.__dict__:
            if not (name.startswith("__") and name.endswith("__")):
                owners.setdefault(name, []).append(mod)
    return {name: tuple(mods) for name, mods in owners.items()}


_SYMBOL_MODULES = _build_symbol_modules()


class _GateFacadeModule(types.ModuleType):
    """Propagate facade attribute patches (e.g. pytest monkeypatch) to owning submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for mod in _SYMBOL_MODULES.get(name, ()):
            setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for mod in _SYMBOL_MODULES.get(name, ()):
            if hasattr(mod, name):
                delattr(mod, name)


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci_paper_gate.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--repo", required=True)
    p_pre.add_argument("--pr", required=True)
    p_pre.add_argument("--comment-id", required=True)
    p_pre.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_pre.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_pb = sub.add_parser("pushbound")
    p_pb.add_argument("--repo", required=True)
    p_pb.add_argument("--actor", required=True)
    p_pb.add_argument("--author-id", required=True)
    p_pb.add_argument("--queued", required=True, choices=("true", "false"))
    p_pb.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_pb.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_q = sub.add_parser("queue")
    p_q.add_argument("--repo", required=True)
    p_q.add_argument("--pr", required=True)
    p_q.add_argument("--refused", required=True, choices=("true", "false"))
    p_q.add_argument("--comments", required=True)
    p_q.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_chk = sub.add_parser("check")
    p_chk.add_argument("--repo", required=True)
    p_chk.add_argument("--pr", required=True)
    p_chk.add_argument("--event", required=True, choices=("pull_request_target", "issue_comment", "workflow_dispatch"))
    p_chk.add_argument("--expected-sha", default=None)
    p_chk.add_argument("--comment-id", default=None)
    p_chk.add_argument("--repo-root", type=Path, default=Path("."))
    p_chk.add_argument("--verdict-out", default=os.environ.get("A4B_VERDICT_OUT"))
    p_chk.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_chk.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_mrg = sub.add_parser("merge")
    p_mrg.add_argument("--repo", required=True)
    p_mrg.add_argument("--pr", required=True)
    p_mrg.add_argument("--checked-sha", required=True)
    p_mrg.add_argument("--event", required=True, choices=("pull_request_target", "issue_comment", "workflow_dispatch"))
    p_mrg.add_argument("--comment-id", default=None)
    p_mrg.add_argument("--repo-root", type=Path, default=Path("."))
    p_mrg.add_argument("--refresh-main", action="store_true")
    p_mrg.add_argument("--checked-claims", default="")
    p_mrg.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    p_mrg.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    p_rep = sub.add_parser("report")
    p_rep.add_argument("--repo", required=True)
    p_rep.add_argument("--pr", required=True)
    p_rep.add_argument("--verdict", required=True)
    p_rep.add_argument("--checked-sha", required=True)
    p_rep.add_argument("--pmcid", default="")
    p_rep.add_argument("--summary-b64", required=True)
    p_rep.add_argument("--merge-result", default="")
    p_rep.add_argument("--merge-status", default="")
    p_rep.add_argument("--merge-detail", default="")
    p_rep.add_argument("--pages-dispatched", default="")
    p_rep.add_argument("--metrics-out", default=os.environ.get("A4B_METRICS_OUT"))

    args = parser.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN")
    api = GitHubAPI(args.repo, token=token)
    tracker = getattr(api, "tracker", None)
    job_label = "gate" if args.cmd == "check" else args.cmd
    if tracker is not None:
        tracker.job_name = job_label

    try:
        if args.cmd == "pushbound":
            author_id = validate_positive_int(args.author_id, "author_id")
            ok = run_pushbound(api, args.actor, author_id=author_id)
            write_github_output(
                args.github_output,
                {"proceed": "true" if ok else "false", "skip_queue": "true" if not ok and args.queued == "true" else "false"},
            )
            return 0

        pr_num = validate_positive_int(args.pr, "pr")

        if args.cmd == "queue":
            run_queue_job(api, pr_num, args.refused == "true", validate_nonneg_int(args.comments, "comments"))
            return 0

        if args.cmd == "preflight":
            cid = validate_positive_int(args.comment_id, "comment_id")
            event_payload: dict[str, Any] | None = None
            event_path = os.environ.get("GITHUB_EVENT_PATH")
            if event_path and Path(event_path).is_file():
                try:
                    loaded = json.loads(Path(event_path).read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        event_payload = loaded
                except (OSError, ValueError):
                    event_payload = None
            ok = run_preflight(api, pr_num, cid, event_payload=event_payload)
            write_github_output(args.github_output, {"proceed": "true" if ok else "false"})
            return 0

        if args.cmd == "check":
            exp_sha = validate_sha(args.expected_sha) if args.expected_sha else None
            cid = validate_positive_int(args.comment_id, "comment_id") if args.comment_id else None
            verdict_out = Path(args.verdict_out) if args.verdict_out else None
            out = run_check(
                api, args.repo_root.resolve(), pr_num, args.event,
                expected_sha=exp_sha, comment_id=cid, verdict_out=verdict_out,
            )
            if out is None:
                return 0
            write_github_output(args.github_output, out)
            return 1 if out["verdict"] == "fail" else 0

        if args.cmd == "merge":
            cid = validate_positive_int(args.comment_id, "comment_id") if args.comment_id else None
            set_checked_claims(args.checked_claims)
            out = run_merge(
                api, args.repo_root.resolve(), pr_num, args.checked_sha, args.event,
                comment_id=cid, refresh_main=args.refresh_main,
                github_output=args.github_output,
            )
            write_github_output(args.github_output, out)
            return 0 if out.get("merged") == "true" else 1

        if args.cmd == "report":
            run_report(
                api,
                pr_num,
                args.verdict,
                args.checked_sha,
                args.pmcid,
                args.summary_b64,
                merge_result=args.merge_result,
                merge_status=args.merge_status,
                merge_detail=args.merge_detail,
                pages_dispatched=args.pages_dispatched,
            )
            return 0

        return 2
    finally:
        if tracker is not None and (args.metrics_out or os.environ.get("GITHUB_STEP_SUMMARY")):
            flush_tracker_outputs(tracker, metrics_out=args.metrics_out)


_self_mod = sys.modules.get(__name__)
if _self_mod is not None and isinstance(_self_mod, types.ModuleType):
    _self_mod.__class__ = _GateFacadeModule


if __name__ == "__main__":
    sys.exit(main())
