"""Stdlib + git only re-verification on fresh main, squash merge, and post-merge dispatch."""

from __future__ import annotations

from pathlib import Path
import sys
import time
from typing import Any

from _paper_gate.common import (
    FileClassification,
    GateError,
    GitHubAPI,
    GitHubHTTPError,
    MERGE_BASE_MODIFIED_ATTEMPTS,
    MERGE_BASE_MODIFIED_BACKOFF_S,
    MERGE_BASE_MODIFIED_TEXT,
    MERGE_RETRY_DEADLINE_S,
    MERGE_STATUS_403,
    MERGE_STATUS_DUP,
    MERGE_VERIFY_ATTEMPTS,
    SHA_RE,
    _git,
    _is_ghost_user,
    _sanitize_merge_detail,
    validate_login,
    validate_sha,
    write_github_output,
)
from _paper_gate.validation import (
    _amendment_identity_problems,
    _amendment_main_side,
    _check_data_provenance_matches_author,
    _confirmation_identity_problems,
    _confirmation_main_side,
    _is_approver,
    _receipt_cap_problem,
    _review_identity_problems,
    _review_main_side,
    _self_reproduction_reason,
    _validate_commits_count,
    check_body_rules,
    check_paper_yaml_line_lengths,
    classify_pr_files,
    extract_data_provenance_stdlib,
    extract_paper_ids_regex,
    fetch_and_verify_blobs,
    find_duplicate_ids_on_main,
    lookup_original_contributor_id,
    parse_approval_comment,
)

class MainRefreshError(GateError):
    """Raised when refreshing the local main checkout fails."""


def refresh_main_checkout(repo_root: Path, remote_url: str, *, allow_local_remote: bool = False) -> None:
    """Fetch fresh refs/heads/main and detach repo_root to it before merge-time checks."""
    cmd = []
    if not allow_local_remote:
        cmd += ["-c", "protocol.file.allow=never"]
    cmd += ["fetch", "--no-tags", "--no-recurse-submodules", remote_url, "refs/heads/main"]
    proc = _git(repo_root, *cmd, check=False, no_lazy_fetch=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise MainRefreshError(f"failed to refresh main checkout: {err[:300]}")
    co = _git(repo_root, "checkout", "--detach", "-q", "FETCH_HEAD", check=False)
    if co.returncode != 0:
        err = co.stderr.decode("utf-8", errors="replace").strip()
        raise MainRefreshError(f"failed to detach main checkout: {err[:300]}")


def _verify_for_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
) -> tuple[FileClassification, str, str, str, dict[str, str | None]]:
    """Re-verify PR, main state, ownership and approval; return (classification, title, message, clone_url, head_ids)."""
    validate_sha(checked_sha)
    clone_url = remote_url or f"https://github.com/{api.repo}.git"
    if refresh_main:
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
    pr = api.get_pr(pr_number)
    if pr.get("state") != "open":
        raise GateError(f"PR #{pr_number} is not open (state={pr.get('state')!r})")
    if pr.get("draft"):
        raise GateError(f"PR #{pr_number} is a draft")
    if (pr.get("base") or {}).get("ref") != "main":
        raise GateError(f"PR #{pr_number} base branch is not main")
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha != checked_sha:
        raise GateError(f"PR #{pr_number} head SHA changed ({head_sha} != {checked_sha})")

    user = pr.get("user") or {}
    author_login = validate_login(user.get("login"))
    author_id = user.get("id")
    if not author_login or not isinstance(author_id, int) or isinstance(author_id, bool) or _is_ghost_user(user):
        raise GateError("PR author login or numeric id is invalid")

    commits_err = _validate_commits_count(pr)
    if commits_err:
        raise GateError(f"PR #{pr_number}: {commits_err}")

    changed_files_count = int(pr.get("changed_files") or 0)
    files = api.list_pr_files(pr_number)
    cls = classify_pr_files(files, changed_files_count, repo_root)
    if cls.kind not in ("new", "edit", "new_with_data", "data_add", "data_edit", "reproduction_add", "review_add", "review_amend", "confirmation_add"):
        raise GateError(f"merge refused: classification is {cls.kind!r} ({'; '.join(cls.reasons)})")
    if event == "issue_comment" and cls.kind in ("new_with_data", "data_add", "reproduction_add", "review_add", "review_amend", "confirmation_add"):
        raise GateError(f"merge refused: {cls.kind} is never merged from an issue_comment event")
    body_problems = check_body_rules(pr.get("body"), cls.pmcid)
    if body_problems:
        raise GateError(f"merge refused: body rules failed ({'; '.join(body_problems)})")

    raw_blobs, fetch_problems = fetch_and_verify_blobs(
        clone_url, pr_number, checked_sha, cls, repo_root, allow_local_remote=allow_local_remote,
    )
    if fetch_problems or raw_blobs is None:
        raise GateError(f"merge refused: blob verification failed ({'; '.join(fetch_problems)})")

    owner = owner_login or api.repo.split("/", 1)[0]
    paper_text = raw_blobs["paper.yaml"].decode("utf-8", errors="replace")
    if cls.kind in ("new", "new_with_data", "edit"):
        line_problems = check_paper_yaml_line_lengths(paper_text)
        if line_problems:
            raise GateError(f"merge refused: {'; '.join(line_problems)}")

    head_ids = extract_paper_ids_regex(paper_text)

    if cls.kind in ("new", "new_with_data"):
        dup_problems = find_duplicate_ids_on_main(repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"))
        if dup_problems:
            raise GateError(f"merge refused: duplicate on fresh main ({'; '.join(dup_problems)})")
        if head_ids.get("contributor") != author_login:
            raise GateError("merge refused: provenance.contributor does not match PR author")
        if cls.kind == "new_with_data":
            data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
            d_probs = _check_data_provenance_matches_author(
                data_prov["paper_id"],
                data_prov["contributor"],
                data_prov["contributor_id"],
                label="data.yaml",
                expected_pmcid=cls.pmcid,
                author_login=author_login,
                author_id=author_id,
            )
            if d_probs:
                raise GateError(f"merge refused: {'; '.join(d_probs)}")
            title = f"Add paper and data {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} with data (PR #{pr_number})."
        else:
            title = f"Add paper {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate merge for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "edit":
        original_contributor_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        main_paper_text = (repo_root / cls.folder / "paper.yaml").read_text(encoding="utf-8", errors="replace")
        main_contributor = extract_paper_ids_regex(main_paper_text).get("contributor")
        is_own_edit = original_contributor_id is not None and author_id == original_contributor_id
        if is_own_edit:
            if head_ids.get("contributor") != author_login:
                raise GateError("merge refused: own edit contributor does not match PR author")
            title = f"Update paper {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate update for {cls.pmcid} (PR #{pr_number})."
        else:
            if head_ids.get("contributor") != main_contributor:
                raise GateError("merge refused: suggestion altered provenance.contributor")
            if event not in ("issue_comment", "workflow_dispatch") or comment_id is None:
                raise GateError("merge refused: suggestion has no approval comment")
            comment = api.get_comment(comment_id)
            ok, why = parse_approval_comment(comment, checked_sha)
            if not ok:
                raise GateError(f"merge refused: approval comment invalid ({why})")
            if not _is_approver(comment, owner, original_contributor_id):
                raise GateError("merge refused: approval commenter is neither original contributor nor owner")
            title = f"Update paper {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved suggestion for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "data_add":
        paper_owner_id = lookup_original_contributor_id(api, repo_root, cls.folder)
        if paper_owner_id is None or author_id != paper_owner_id:
            raise GateError("merge refused: data.yaml may be added automatically only by the paper's contributor")
        data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
        d_probs = _check_data_provenance_matches_author(
            data_prov["paper_id"],
            data_prov["contributor"],
            data_prov["contributor_id"],
            label="data.yaml",
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if d_probs:
            raise GateError(f"merge refused: {'; '.join(d_probs)}")
        title = f"Add data for {cls.pmcid} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} data.yaml (PR #{pr_number})."
    elif cls.kind == "data_edit":
        data_prov = extract_data_provenance_stdlib(raw_blobs["data.yaml"].decode("utf-8"))
        if data_prov["paper_id"] != cls.pmcid:
            raise GateError(f"merge refused: data.yaml paper_id {data_prov['paper_id']!r} != {cls.pmcid!r}")
        main_data_text = (repo_root / cls.folder / "data.yaml").read_text(encoding="utf-8")
        main_data_prov = extract_data_provenance_stdlib(main_data_text)
        main_d_uid = main_data_prov["contributor_id"]
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        is_own_data_edit = data_owner_id is not None and author_id == data_owner_id
        if is_own_data_edit:
            if event == "issue_comment":
                raise GateError("merge refused: an own data_edit is never merged from an issue_comment event")
            d_probs = _check_data_provenance_matches_author(
                data_prov["paper_id"],
                data_prov["contributor"],
                data_prov["contributor_id"],
                label="data.yaml",
                expected_pmcid=cls.pmcid,
                author_login=author_login,
                author_id=author_id,
            )
            if d_probs:
                raise GateError(f"merge refused: {'; '.join(d_probs)}")
            title = f"Update data for {cls.pmcid} (#{pr_number})"
            message = f"Automated trusted paper gate update for {cls.pmcid} data.yaml (PR #{pr_number})."
        else:
            same_prov = (
                data_prov["contributor_id"] == main_data_prov["contributor_id"]
                and isinstance(data_prov["contributor"], str)
                and isinstance(main_data_prov["contributor"], str)
                and data_prov["contributor"].lower() == main_data_prov["contributor"].lower()
            )
            if not same_prov:
                raise GateError("merge refused: third-party data.yaml edit altered provenance")
            if event not in ("issue_comment", "workflow_dispatch") or comment_id is None:
                raise GateError("merge refused: data.yaml suggestion has no approval comment")
            comment = api.get_comment(comment_id)
            ok, why = parse_approval_comment(comment, checked_sha)
            if not ok:
                raise GateError(f"merge refused: approval comment invalid ({why})")
            if not _is_approver(comment, owner, data_owner_id):
                raise GateError("merge refused: approval commenter is neither data.yaml contributor nor owner")
            title = f"Update data for {cls.pmcid} (approved suggestion, #{pr_number})"
            message = f"Automated trusted paper gate merge of approved data.yaml suggestion for {cls.pmcid} (PR #{pr_number})."
    elif cls.kind == "reproduction_add":
        repro_rel = next(iter(cls.files_by_name))
        if Path(repro_rel).stem != author_login.lower():
            raise GateError(f"merge refused: reproduction filename {repro_rel!r} does not match {author_login.lower()!r}")
        repro_prov = extract_data_provenance_stdlib(raw_blobs[repro_rel].decode("utf-8"))
        r_probs = _check_data_provenance_matches_author(
            repro_prov["paper_id"],
            repro_prov["contributor"],
            repro_prov["contributor_id"],
            label=repro_rel,
            expected_pmcid=cls.pmcid,
            author_login=author_login,
            author_id=author_id,
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        main_data_text = (repo_root / cls.folder / "data.yaml").read_text(encoding="utf-8")
        main_data_prov = extract_data_provenance_stdlib(main_data_text)
        main_d_uid = main_data_prov["contributor_id"]
        data_owner_id = main_d_uid if (type(main_d_uid) is int and main_d_uid >= 1) else None
        self_reason = _self_reproduction_reason(
            author_login,
            author_id,
            data_owner_id,
            main_data_prov["contributor"],
            main_d_uid,
        )
        if self_reason:
            raise GateError(f"merge refused: {self_reason}")
        cap_problem = _receipt_cap_problem(repo_root, author_id)
        if cap_problem:
            raise GateError(f"merge refused: {cap_problem}")
        for rel, blob in sorted(raw_blobs.items()):
            if rel == repro_rel or not rel.startswith("reproductions/"):
                continue
            ex_prov = extract_data_provenance_stdlib(blob.decode("utf-8"))
            if ex_prov["contributor_id"] == author_id:
                raise GateError(f"merge refused: duplicate contributor_id {author_id} across reproductions/")
        title = f"Add data reproduction for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} reproduction (PR #{pr_number})."
    elif cls.kind == "review_amend":
        review_rel = next(iter(cls.files_by_name))
        amend_verdict, amend_reasons = _amendment_main_side(repo_root, cls, author_id)
        if amend_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(amend_reasons)}")
        main_verdict, main_reasons, _ = _review_main_side(api, repo_root, cls, author_login, author_id, amend=True)
        if main_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(main_reasons)}")
        r_probs = _amendment_identity_problems(
            (repo_root / cls.folder / review_rel).read_text(encoding="utf-8"), raw_blobs[review_rel].decode("utf-8"),
            label=review_rel, pmcid=cls.pmcid, author_id=author_id,
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        title = f"Amend claim review for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} claim review amendment (PR #{pr_number})."
    elif cls.kind == "confirmation_add":
        conf_rel = next(iter(cls.files_by_name))
        if Path(conf_rel).stem != author_login.lower():
            raise GateError(f"merge refused: confirmation filename {conf_rel!r} does not match {author_login.lower()!r}")
        main_verdict, main_reasons, _ = _confirmation_main_side(api, repo_root, cls, author_login, author_id)
        if main_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(main_reasons)}")
        c_probs = _confirmation_identity_problems(
            raw_blobs[conf_rel].decode("utf-8"), label=conf_rel, pmcid=cls.pmcid,
            author_login=author_login, author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
        )
        if c_probs:
            raise GateError(f"merge refused: {'; '.join(c_probs)}")
        title = f"Add second-reader confirmation for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} second-reader confirmation (PR #{pr_number})."
    else:  # cls.kind == "review_add"
        review_rel = next(iter(cls.files_by_name))
        if Path(review_rel).stem != author_login.lower():
            raise GateError(f"merge refused: review filename {review_rel!r} does not match {author_login.lower()!r}")
        main_verdict, main_reasons, _ = _review_main_side(api, repo_root, cls, author_login, author_id)
        if main_verdict != "ok":
            raise GateError(f"merge refused: {'; '.join(main_reasons)}")
        r_probs = _review_identity_problems(
            raw_blobs[review_rel].decode("utf-8"), label=review_rel, pmcid=cls.pmcid,
            author_login=author_login, author_id=author_id, claims_raw=raw_blobs["claims.yaml"],
        )
        if r_probs:
            raise GateError(f"merge refused: {'; '.join(r_probs)}")
        title = f"Add claim review for {cls.pmcid} by {author_login.lower()} (#{pr_number})"
        message = f"Automated trusted paper gate merge for {cls.pmcid} claim review (PR #{pr_number})."

    return cls, title, message, clone_url, head_ids


def run_merge(
    api: GitHubAPI,
    repo_root: Path,
    pr_number: int,
    checked_sha: str,
    event: str,
    *,
    comment_id: int | None = None,
    remote_url: str | None = None,
    allow_local_remote: bool = False,
    owner_login: str | None = None,
    refresh_main: bool = False,
    github_output: str | Path | None = None,
) -> dict[str, str]:
    """Stdlib + git only merge job: relies on a passing `run_check` on `checked_sha`; re-verifies on fresh main, merges, then rescans for cross-paper duplicates."""
    if hasattr(api, "set_paper_context"):
        api.set_paper_context(f"PR#{pr_number}")
    merge_started = time.monotonic()
    for merge_attempt in range(1, MERGE_BASE_MODIFIED_ATTEMPTS + 1):
        for _ in range(MERGE_VERIFY_ATTEMPTS):
            cls, title, message, clone_url, head_ids = _verify_for_merge(
                api, repo_root, pr_number, checked_sha, event,
                comment_id=comment_id, remote_url=remote_url, allow_local_remote=allow_local_remote,
                owner_login=owner_login, refresh_main=refresh_main,
            )
            verified_main = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
            if not refresh_main:
                break
            refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
            if _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip() == verified_main:
                break
        else:
            raise GateError(f"merge refused: main kept moving during {MERGE_VERIFY_ATTEMPTS} verification attempts")

        if cls.pmcid:
            tracker = getattr(api, "tracker", None)
            if tracker is not None:
                tracker.rekey_paper(f"PR#{pr_number}", cls.pmcid)
                tracker.set_papers_count(1)
            if hasattr(api, "set_paper_context"):
                api.set_paper_context(cls.pmcid)

        pre_merge_main_sha = _git(repo_root, "rev-parse", "HEAD").stdout.decode("ascii").strip()
        try:
            merge_resp = api.merge_pr(pr_number, checked_sha, title, message)
            break
        except GitHubHTTPError as exc:
            if exc.status_code == 403 and not exc.rate_limited:
                print(
                    f"::warning::PR #{pr_number} merge returned HTTP 403 "
                    f"(commonly behind main across workflow changes; update branch and re-run): {exc}",
                    file=sys.stderr,
                )
                return {"merged": "false", "merge_status": MERGE_STATUS_403, "pages_dispatched": "false"}
            if (
                exc.status_code == 405
                and not exc.rate_limited
                and MERGE_BASE_MODIFIED_TEXT in str(exc)
                and refresh_main
                and merge_attempt < MERGE_BASE_MODIFIED_ATTEMPTS
                and time.monotonic() - merge_started < MERGE_RETRY_DEADLINE_S
            ):
                print(
                    f"::warning::PR #{pr_number} merge lost a race to another merge (attempt {merge_attempt}); "
                    "re-verifying on fresh main",
                    file=sys.stderr,
                )
                time.sleep(MERGE_BASE_MODIFIED_BACKOFF_S * merge_attempt + (pr_number % 5) * 0.5)
                continue
            raise
    merge_sha = merge_resp.get("sha")
    if not isinstance(merge_sha, str) or not SHA_RE.fullmatch(merge_sha):
        msg = f"PR #{pr_number} WAS MERGED, but post-merge diff check failed: merge response missing valid sha ({merge_sha!r})"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    merge_commit: dict[str, Any] | None = None
    last_commit_err: GateError | None = None
    for attempt in range(2):
        try:
            merge_commit = api.get_commit(merge_sha)
            break
        except GateError as exc:
            last_commit_err = exc
            if attempt == 0:
                time.sleep(0.5)
    if merge_commit is None:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"could not fetch merge commit ({last_commit_err})"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    commit_files = merge_commit.get("files")
    if not isinstance(commit_files, list) or not commit_files:
        msg = f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: merge commit reported no files"
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    allowed_folder_paths = {str(f.get("filename") or "") for f in cls.files_by_name.values()}
    touched: list[str] = []
    for f in commit_files:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("filename") or "")
        if fname:
            touched.append(fname)
        prev = f.get("previous_filename")
        if isinstance(prev, str) and prev:
            touched.append(prev)
    outside = [p for p in touched if p not in allowed_folder_paths]
    if not touched or outside:
        msg = (
            f"PR #{pr_number} WAS MERGED ({merge_sha}), but post-merge diff check failed: "
            f"touched disallowed path(s) {', '.join(outside[:5]) or 'none'}"
        )
        print(f"::error::{msg}", file=sys.stderr)
        raise GateError(msg)
    parents = [
        p.get("sha")
        for p in (merge_commit.get("parents") or [])
        if isinstance(p, dict) and isinstance(p.get("sha"), str)
    ]
    if parents and parents != [pre_merge_main_sha]:
        print(
            f"::warning::main moved between refresh ({pre_merge_main_sha[:12]}) and merge "
            f"({merge_sha[:12]}, parent={parents[0][:12]}); post-merge diff verified only {cls.folder} was touched.",
            file=sys.stderr,
        )

    if refresh_main and cls.kind in ("new", "new_with_data"):
        refresh_main_checkout(repo_root, clone_url, allow_local_remote=allow_local_remote)
        dup_problems = find_duplicate_ids_on_main(
            repo_root, cls.pmcid, head_ids.get("pmid"), head_ids.get("doi"), exclude_folder=cls.folder,
        )
        if dup_problems:
            if github_output:
                write_github_output(
                    github_output,
                    {
                        "merged": "false",
                        "merge_status": MERGE_STATUS_DUP,
                        "merge_detail": _sanitize_merge_detail("; ".join(dup_problems)),
                        "pages_dispatched": "false",
                    },
                )
            msg = (
                f"PR #{pr_number} WAS MERGED ({merge_sha}), but main now holds a duplicate id "
                f"({'; '.join(dup_problems)}); owner must resolve"
            )
            print(f"::error::{msg}", file=sys.stderr)
            raise GateError(msg)

    dispatched = "false"
    try:
        api.dispatch_pages("main")
        dispatched = "true"
    except GateError as exc:
        dispatched = "false"
        print(
            f"::warning::Pages workflow dispatch failed after merge (scheduled rebuild will recover): {exc}",
            file=sys.stderr,
        )
    if cls.kind in ("new", "new_with_data", "edit"):
        try:
            api.dispatch_trusted_verifications("main", {"paper_ids": cls.pmcid, "reconcile": "true"})
        except GateError as exc:
            print(
                f"::warning::Trusted verifications workflow dispatch failed after merge (scheduled reconcile will recover): {exc}",
                file=sys.stderr,
            )
    return {"merged": "true", "pages_dispatched": dispatched}

