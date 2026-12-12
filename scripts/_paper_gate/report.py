"""Stdlib-only sticky comment rendering, queued comment/job handling, and PR label reporting."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import sys
from typing import Any

from _paper_gate.common import (
    BACKTICK_RUN_RE,
    BODY_HASH_RE,
    GATE_LABELS,
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    GateError,
    GitHubAPI,
    MAX_COMMENT_CHARS,
    MAX_INT_TEXT,
    MENTION_RE,
    MERGE_STATUS_403,
    MERGE_STATUS_DUP,
    MERGE_STATUS_STALE,
    RETRY_STATUSES,
    SHA_RE,
    STICKY_MARKER,
    _parse_iso_utc,
    _sanitize_merge_detail,
    decode_summary,
    validate_output_token,
    validate_pmcid,
    validate_sha,
)

def _safe_fence(text: str) -> str:
    longest = max((len(m.group(0)) for m in BACKTICK_RUN_RE.finditer(text)), default=0)
    return "`" * max(3, longest + 1)


def _break_mentions(text: str) -> str:
    return MENTION_RE.sub("`@`", text)


def _coerce_summary_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if math.isfinite(val) else default
    if isinstance(val, str):
        text = val.strip()
        if len(text) <= MAX_INT_TEXT:
            try:
                return int(text)
            except ValueError:
                return default
    return default


def _coerce_summary_int_list(raw: Any) -> list[int]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            out.append(item)
        elif isinstance(item, float) and math.isfinite(item):
            out.append(int(item))
        elif isinstance(item, str):
            text = item.strip()
            if len(text) <= MAX_INT_TEXT:
                try:
                    out.append(int(text))
                except ValueError:
                    continue
    return out


def _format_completeness_summary(comp: Any) -> str | None:
    """Format a compact, non-quoting completeness summary line for sticky PR comments."""
    if not isinstance(comp, dict) or comp.get("status") != "checked":
        return None
    n_claims = _coerce_summary_int(comp.get("n_claims"))
    n_figures = _coerce_summary_int(comp.get("n_figures"))
    n_tables = _coerce_summary_int(comp.get("n_tables"))
    word_count = _coerce_summary_int(comp.get("word_count"))
    stat_sents = _coerce_summary_int(comp.get("result_stat_sentences"))
    line = (
        f"Completeness: {n_claims} claim(s), {n_figures} main figure(s), "
        f"{n_tables} main table(s), ~{word_count} words, "
        f"{stat_sents} quantitative result sentence(s)"
    )
    uncovered_figs = _coerce_summary_int_list(comp.get("uncovered_figures"))
    uncovered_tabs = _coerce_summary_int_list(comp.get("uncovered_tables"))
    uncovered_bits: list[str] = []
    if uncovered_figs:
        uncovered_bits.append(f"figures {', '.join(str(x) for x in uncovered_figs)}")
    if uncovered_tabs:
        uncovered_bits.append(f"tables {', '.join(str(x) for x in uncovered_tabs)}")
    if uncovered_bits:
        line += f"; uncovered: {'; '.join(uncovered_bits)}"
    raw_sparse = comp.get("sparse_flag")
    sparse_flag = (
        raw_sparse
        if isinstance(raw_sparse, bool)
        else (bool(raw_sparse) if isinstance(raw_sparse, (int, float)) and math.isfinite(raw_sparse) else False)
    )
    if sparse_flag:
        line += " (advisory: sparse entry)"
    return line + "."


def render_sticky_comment(verdict: str, pmcid: str, checked_sha: str, summary: dict[str, Any]) -> str:
    """Render a hardened sticky comment with safe fencing, broken @-mentions, and anchored footer."""
    mode = summary.get("mode") or "entry"
    reasons = [str(r) for r in (summary.get("reasons") or [])]
    merged = summary.get("merged") is True
    raw_body_hash = summary.get("body_hash")
    body_hash = raw_body_hash if isinstance(raw_body_hash, str) and BODY_HASH_RE.fullmatch(raw_body_hash) else None
    merge_403 = summary.get("merge_403") is True
    worker_status = summary.get("worker_status")
    behind_main = summary.get("behind_main") is True or worker_status == "behind_main"
    stale_checker = summary.get("stale_checker") is True
    stale_base = summary.get("stale_base") is True or worker_status == "stale_base"
    no_passed_verdict = summary.get("no_passed_verdict") is True or worker_status == "no_passed_verdict"
    stale_main_sha = summary.get("stale_main_sha")
    pr_number = summary.get("pr_number")
    pr_arg = str(pr_number) if isinstance(pr_number, int) and not isinstance(pr_number, bool) and pr_number > 0 else "<pr-number>"

    if verdict == "merge" and summary.get("post_merge_failed"):
        headline = f"**Merged, but post-merge check failed** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "merge" and merged:
        headline = f"**Paper gate passed and merged** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "merge":
        headline = f"**Paper gate passed** (`{pmcid}`, `{checked_sha[:12]}`)."
    elif verdict == "suggest":
        if mode in ("new", "new_with_data"):
            headline = (
                f"**Entry needs fuller coverage before merge** (`{pmcid}`, `{checked_sha[:12]}`).\n\n"
                "Checks passed, but claim coverage is below 1.00 claims/figure on a multi-figure research paper "
                "with uncovered main figures. Ask your agent to walk through the remaining `## Results` "
                "subsections and extract claims from the uncovered figures and tables, then re-push to this "
                "pull request."
            )
        else:
            headline = (
                f"**Suggestion passed checks** (`{pmcid}`, `{checked_sha[:12]}`).\n\n"
                f"The original contributor (or repository owner) can approve and merge this exact commit by commenting:\n\n"
                f"```text\na4b-approve {checked_sha}\n```"
            )
    elif verdict == "flag":
        headline = f"**Needs owner review** (`{pmcid or 'paper entry'}`, `{checked_sha[:12]}`)."
    elif behind_main:
        headline = f"**Branch behind main** (`{pmcid or 'pull request'}`, `{checked_sha[:12]}`)."
    elif stale_checker or stale_base:
        headline = f"**Paper gate stale against main** (`{pmcid or 'pull request'}`, `{checked_sha[:12]}`)."
    elif no_passed_verdict:
        headline = f"**Paper gate re-check queued** (`{pmcid or 'pull request'}`, `{checked_sha[:12]}`)."
    else:
        headline = f"**Paper gate failed** (`{pmcid or 'pull request'}`, `{checked_sha[:12]}`)."

    prefix_parts = [STICKY_MARKER, headline]
    suffix_parts: list[str] = []
    if merge_403:
        suffix_parts.append(
            f"To update this branch with `main`, run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated. "
            "(HTTP 403 on merge is commonly caused by a fork branch behind `main` across workflow changes, "
            "though 403 can also have other causes such as branch protection or permissions.)"
        )
    elif behind_main:
        suffix_parts.append(
            f"This branch is behind `main`. Run `gh pr update-branch {pr_arg}` or press **Update branch** "
            "on GitHub; the paper gate will re-run automatically once updated."
        )
    if stale_checker or stale_base or no_passed_verdict:
        if stale_checker:
            suffix_parts.append(
                "Main updated in checker, schema, or workflow files since this pull request was checked; "
                "a fresh paper gate check is queued automatically."
            )
        elif stale_base:
            suffix_parts.append(
                "Main updated in an overlapping paper or path (or this branch fell behind main) since this pull request "
                "was checked; a fresh paper gate check is queued automatically."
            )
        else:
            suffix_parts.append(
                "No usable paper gate verdict artifact was found for this commit (e.g., expired or outside the run window); "
                "a fresh paper gate check is queued automatically."
            )
        if isinstance(stale_main_sha, str) and SHA_RE.fullmatch(stale_main_sha):
            suffix_parts.append(f"<!-- a4b-stale-main: {stale_main_sha} -->")
    if summary.get("not_checked"):
        suffix_parts.append(
            "If Europe PMC was temporarily unavailable or a check timed out, the gate retries automatically "
            "(up to 2 retries per 24 hours; retries reset after 24 hours), or close and reopen this pull request to re-run now."
        )
    elif summary.get("retry_status") in RETRY_STATUSES and not merge_403:
        suffix_parts.append(
            "The merge step did not finish for a reason outside this pull request, such as another merge landing first. "
            "The gate retries automatically (up to 2 retries per 24 hours); no action is needed."
        )
    if summary.get("pages_dispatch_failed"):
        suffix_parts.append("Note: automatic site rebuild dispatch failed; the scheduled rebuild will pick up this entry.")
    completeness_line = _format_completeness_summary(summary.get("completeness"))
    if completeness_line:
        suffix_parts.append(completeness_line)

    footer_bits = [f"mode: {mode}", f"sha: {checked_sha}"]
    if body_hash:
        footer_bits.append(f"body: {body_hash}")
    retry_status = "not_checked" if summary.get("not_checked") else summary.get("retry_status")
    if merge_403:
        footer_bits.append(f"status: {MERGE_STATUS_403}")
    elif behind_main:
        footer_bits.append("status: behind_main")
    elif stale_checker:
        footer_bits.append(f"status: {MERGE_STATUS_STALE}")
    elif stale_base:
        footer_bits.append("status: stale_base")
    elif no_passed_verdict:
        footer_bits.append("status: no_passed_verdict")
    elif retry_status in RETRY_STATUSES:
        footer_bits.append(f"status: {retry_status}")
    elif isinstance(worker_status, str) and worker_status in ("merge_conflict", "verification_failed", MERGE_STATUS_DUP):
        footer_bits.append(f"status: {worker_status}")
    footer = "_" + " · ".join(footer_bits) + "_"
    suffix_parts.append(footer)

    prefix_text = "\n\n".join(prefix_parts)
    suffix_text = "\n\n".join(suffix_parts)

    if reasons:
        detail_text = "\n".join(f"- {_break_mentions(r)}" for r in reasons)
        fence = _safe_fence(detail_text)
        # Reserve space for prefix, suffix (including anchored footer), separators, and fence wrapper.
        overhead = len(prefix_text) + len(suffix_text) + 4 + len(fence) * 2 + len("text\n\n")
        budget = MAX_COMMENT_CHARS - overhead
        if budget > 0 and len(detail_text) > budget:
            trunc_marker = "\n...(truncated)"
            keep = max(0, budget - len(trunc_marker))
            detail_text = detail_text[:keep] + trunc_marker
            fence = _safe_fence(detail_text)
        if budget > 0:
            body = f"{prefix_text}\n\n{fence}text\n{detail_text}\n{fence}\n\n{suffix_text}"
        else:
            body = f"{prefix_text}\n\n{suffix_text}"
    else:
        body = f"{prefix_text}\n\n{suffix_text}"

    if len(body) > MAX_COMMENT_CHARS:
        # Preserve the anchored final-line footer even under extreme headline/suffix length.
        keep = max(0, MAX_COMMENT_CHARS - len(footer) - len("\n\n...(truncated)\n\n"))
        body = body[:keep] + "\n\n...(truncated)\n\n" + footer
    return body



QUEUED_MARKER = "<!-- a4b-paper-gate-queued -->"
QUEUED_LABEL = "gate-queued"
QUEUED_BODY = (
    QUEUED_MARKER + "\n"
    "**Paper gate: queued.** This account has many pull requests being checked, so this one waits its turn. "
    "The gate will check it automatically and post the result here. No action is needed, with one exception: "
    "if you closed and reopened this pull request to re-run a check that did not finish, and the same commit and "
    "description were already retried twice in the last 24 hours, push a new commit instead, because the automatic "
    "check does not retry that case again until those 24 hours have passed."
)
QUEUED_DONE_BODY = (
    QUEUED_MARKER + "\n"
    "**Paper gate: checked.** The gate has run on this pull request. See the gate comment for the result."
)


def _is_gate_bot(comment: dict[str, Any]) -> bool:
    user = comment.get("user")
    return (
        isinstance(user, dict)
        and user.get("id") == GITHUB_ACTIONS_BOT_ID
        and user.get("type") == "Bot"
        and user.get("login") == GITHUB_ACTIONS_BOT_LOGIN
        and isinstance(comment.get("body"), str)
        and isinstance(comment.get("id"), int)
    )


def _newest(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest comment by update time, later list position breaking ties."""
    best: tuple[datetime, int] | None = None
    pick: dict[str, Any] | None = None
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    for idx, c in enumerate(comments):
        key = (_parse_iso_utc(c.get("updated_at") or c.get("created_at")) or epoch, idx)
        if best is None or key >= best:
            best, pick = key, c
    return pick


def _find_sticky_comment(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _newest([c for c in comments if _is_gate_bot(c) and STICKY_MARKER in c["body"]])


def _find_queued_comment(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    return _newest(
        [c for c in comments if _is_gate_bot(c) and c["body"].startswith(QUEUED_MARKER) and STICKY_MARKER not in c["body"]]
    )


def run_queued_comment(api: GitHubAPI, pr_number: int, comments_total: int | None = None) -> str:
    """Post or edit the single queued comment on a pull request the push bound refused."""
    existing = _find_queued_comment(api.list_issue_comments(pr_number, comments_total))
    if existing is None:
        api.create_comment(pr_number, QUEUED_BODY)
        return "created"
    if existing["body"] != QUEUED_BODY:
        api.update_comment(existing["id"], QUEUED_BODY)
        return "updated"
    return "unchanged"


def run_queue_job(api: GitHubAPI, pr_number: int, refused: bool, comments_total: int | None = None) -> bool:
    """After a gate run or a refused push: label and comment the held PR, then start the sweep. True if it dispatched.

    The label goes first. If that call fails, the job warns and returns without reading comments or starting the sweep,
    so a missing label costs one call per refused push and the sweep's own schedule picks the PR up. A comment call that
    fails after the label call succeeded warns and still starts the sweep; the label then skips later refusals."""
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")
    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(1)
    changed = True
    if refused:
        try:
            api.add_labels(pr_number, [QUEUED_LABEL])
        except GateError as exc:
            print(f"::warning::PR #{pr_number}: could not add the gate-queued label: {exc}", file=sys.stderr)
            return False
        try:
            changed = run_queued_comment(api, pr_number, comments_total) != "unchanged"
        except GateError as exc:
            print(f"::warning::PR #{pr_number}: could not post or edit the queued comment: {exc}", file=sys.stderr)
    if refused and not changed:
        return False
    api.dispatch_sweep("main")
    return True



def run_report(
    api: GitHubAPI,
    pr_number: int,
    verdict: str,
    checked_sha: str,
    pmcid: str,
    summary_b64: str,
    *,
    merge_result: str = "",
    merge_status: str = "",
    merge_detail: str = "",
    pages_dispatched: str = "",
) -> None:
    """Update labels and sticky comment for the checked head SHA."""
    validate_output_token("verdict", verdict)
    validate_sha(checked_sha)
    if pmcid:
        validate_pmcid(pmcid)
    if verdict == "tooling":
        return

    if hasattr(api, "set_paper_context"):
        api.set_paper_context(pmcid or f"PR#{pr_number}")
    tracker = getattr(api, "tracker", None)
    if tracker is not None:
        tracker.set_papers_count(1 if pmcid else 0)

    pr = api.get_pr(pr_number)
    current_head = (pr.get("head") or {}).get("sha")
    if pr.get("state") == "open" and current_head != checked_sha:
        return

    summary = decode_summary(summary_b64)
    summary.setdefault("pr_number", pr_number)
    effective_verdict = verdict
    pr_is_merged = bool(pr.get("merged") or pr.get("merged_at"))
    if verdict == "merge":
        if merge_result == "success":
            summary["merged"] = True
            if pages_dispatched == "false":
                summary["pages_dispatch_failed"] = True
        elif merge_result and merge_result != "skipped":
            if pr_is_merged:
                summary["merged"] = True
                summary["post_merge_failed"] = True
                if merge_status == MERGE_STATUS_DUP:
                    safe_detail = _sanitize_merge_detail(merge_detail) if merge_detail else "see merge job log"
                    summary.setdefault("reasons", []).append(
                        f"pull request was merged, but main now holds a duplicate id ({safe_detail}); owner must resolve"
                    )
                else:
                    summary.setdefault("reasons", []).append(
                        f"pull request was merged, but the post-merge check failed (result={merge_result})"
                    )
            elif merge_status == MERGE_STATUS_403:
                effective_verdict = "fail"
                summary["merge_403"] = True
                summary.setdefault("reasons", []).append(
                    f"merge returned HTTP 403; sync with main (`gh pr update-branch {pr_number}` or press Update branch) "
                    "and note 403 can also have other causes"
                )
            else:
                effective_verdict = "fail"
                summary["retry_status"] = "merge_cancelled" if merge_result == "cancelled" else "merge_failed"
                summary.setdefault("reasons", []).append(f"merge job did not succeed (result={merge_result})")

    desired_label: str | None = {
        "merge": "checked",
        "suggest": "suggestion",
        "flag": "needs-owner",
        "fail": None,
    }[effective_verdict]
    if pr_is_merged and merge_status == MERGE_STATUS_DUP:
        desired_label = "needs-owner"

    existing_labels = set(api.list_issue_labels(pr_number))
    for lb in GATE_LABELS:
        if lb in existing_labels and lb != desired_label:
            api.remove_label(pr_number, lb)
    if desired_label and desired_label not in existing_labels:
        api.add_labels(pr_number, [desired_label])

    comment_body = render_sticky_comment(effective_verdict, pmcid, checked_sha, summary)
    total = pr.get("comments")
    if isinstance(total, int) and not isinstance(total, bool) and total > 100:
        existing_comments = api.list_issue_comments(pr_number, total)
    else:
        existing_comments = api.list_issue_comments(pr_number)
    sticky = _find_sticky_comment(existing_comments)
    if sticky and isinstance(sticky.get("id"), int):
        api.update_comment(sticky["id"], comment_body)
    else:
        api.create_comment(pr_number, comment_body)
    queued = _find_queued_comment([c for c in existing_comments if c is not sticky])
    if queued is not None and queued["body"] != QUEUED_DONE_BODY:
        api.update_comment(queued["id"], QUEUED_DONE_BODY)
    if QUEUED_LABEL in existing_labels:
        api.remove_label(pr_number, QUEUED_LABEL)

