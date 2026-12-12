"""Modular gamification computation and HTML rendering helpers (KAN-253 / KAN-249)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import heapq
import html
import math
from pathlib import Path
import re
import shlex
import statistics
import sys
from typing import Any, Callable


def _ensure_src_on_path() -> None:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    src_str = str(src_dir)
    if src_dir.is_dir() and src_str not in sys.path:
        sys.path.insert(0, src_str)


_ensure_src_on_path()

from a4b._common import (  # noqa: E402
    SAFE_ENTRY_REL_RE,
    collect_paper_first_commit_timestamps,
    safe_entry_rel as _safe_entry_rel,
)

DOMAIN_LEAD_MIN_PAPERS = 3
SHOWDOWN_MIN_CONTRIBUTORS = 3
_SUBSTANTIVE_DIRS = frozenset({"increase", "decrease", "null", "present", "absent"})


def _clip_label(val: Any, max_len: int = 80) -> str:
    clean = " ".join(re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", "" if val is None else str(val)).split())
    if len(clean) <= max_len:
        return clean
    return clean[: max(1, max_len - 3)].rstrip() + "..."


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return singular if n == 1 else (plural or f"{singular}s")


def parse_built_at_epoch(built_at: str | None, fallback_ts: int | None = None) -> int | None:
    """Parse ``built_at`` ('YYYY-MM-DD HH:MM UTC' or ISO-8601) into integer UTC epoch seconds."""
    if not isinstance(built_at, str) or not built_at.strip():
        return fallback_ts
    txt = built_at.strip()
    for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S UTC"):
        try:
            dt = datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass
    try:
        iso_txt = txt[:-1] + "+00:00" if txt.endswith("Z") else txt
        dt = datetime.fromisoformat(iso_txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.astimezone(timezone.utc).timestamp())
    except ValueError:
        return fallback_ts


def compute_rolling_leaderboard_rows(
    contributors_doc: dict[str, Any] | None,
    paper_timestamps: dict[str, int],
    *,
    reference_ts: int | None,
    window_days: int,
    excluded_cf: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Compute rolling window paper/claim/point rows omitting maintainers, sorted by points desc then handle asc."""
    if contributors_doc is None or reference_ts is None or window_days <= 0:
        return []
    cutoff_ts = reference_ts - window_days * 86400
    rows: list[dict[str, Any]] = []
    for prof in contributors_doc.get("contributors", []):
        handle = prof.get("contributor")
        if not isinstance(handle, str) or not handle.strip():
            continue
        if handle.casefold() in excluded_cf:
            continue
        n_papers = 0
        n_claims = 0
        n_points = 0
        for entry in prof.get("entries", []):
            if int(entry.get("claims", 0)) == 0 and int(entry.get("open_questions", 0)) > 0:
                continue
            erel = _safe_entry_rel(entry.get("entry_rel"))
            if erel is None:
                continue
            ts = paper_timestamps.get(erel)
            if ts is None or ts < cutoff_ts or ts > reference_ts:
                continue
            n_papers += 1
            n_claims += int(entry.get("claims", 0))
            n_points += int(entry.get("points", 0))
        if n_papers > 0:
            rows.append(
                {
                    "contributor": handle,
                    "papers": n_papers,
                    "claims": n_claims,
                    "points": n_points,
                }
            )
    rows.sort(key=lambda r: (-r["points"], r["contributor"].casefold()))
    return rows


def _render_window_panel(
    rows: list[dict[str, Any]],
    *,
    window_label: str,
    git_available: bool,
    max_rows: int | None,
    excluded_n: int,
    render_contributor_cell: Callable[[str, int], str],
    compact: bool = False,
) -> str:
    if not git_available:
        return (
            '<div class="progress-surface">'
            "Rolling 7-day and 30-day windows require git commit history (All-Time reflects this export)."
            "</div>"
        )
    if not rows:
        return (
            f'<div class="progress-surface">'
            f"No community paper entries merged in the { _esc(window_label.lower()) }."
            "</div>"
        )
    shown = rows[:max_rows] if max_rows is not None else rows
    body_rows = []
    for rank_idx, r in enumerate(shown, start=1):
        rank_cls = "rank-pill is-top3" if rank_idx <= 3 else "rank-pill"
        rank_html = f'<span class="{rank_cls}">#{rank_idx}</span>'
        who_html = f'<span class="contributor-cell">{rank_html}{render_contributor_cell(r["contributor"], rank_idx)}</span>'
        if compact:
            body_rows.append(
                f"""<tr>
                  <td>{who_html}</td>
                  <td>{int(r['papers']):,}</td>
                  <td><strong>{int(r['points']):,}</strong></td>
                </tr>"""
            )
        else:
            body_rows.append(
                f"""<tr>
                  <td>{who_html}</td>
                  <td>{int(r['papers']):,}</td>
                  <td>{int(r['claims']):,}</td>
                  <td><strong>{int(r['points']):,}</strong></td>
                </tr>"""
            )
    truncated_note = ""
    if max_rows is not None and len(rows) > max_rows:
        truncated_note = (
            f'\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
            f"Showing top {len(shown):,} of {len(rows):,} contributors.</p>"
        )
    maintainer_note = (
        '\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
        "Project maintainer entries are omitted from the leaderboard.</p>"
        if excluded_n > 0
        else ""
    )
    window_note = (
        '\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
        "7-day and 30-day windows count merged paper entries by git commit date; All-Time also includes reviews and data reruns.</p>"
    )
    header_cols = (
        "<th>Contributor</th><th>Papers</th><th>Points</th>"
        if compact
        else "<th>Contributor</th><th>Papers entered</th><th>Claims entered</th><th>Points</th>"
    )
    return f"""
    <div class="table-surface">
      <table class="clean-table">
        <thead>
          <tr>
            {header_cols}
          </tr>
        </thead>
        <tbody>
          {''.join(body_rows)}
        </tbody>
      </table>
    </div>{truncated_note}{window_note}{maintainer_note}
    """


def render_rolling_leaderboard_tabs(
    all_time_html: str,
    *,
    rows_30d: list[dict[str, Any]],
    rows_7d: list[dict[str, Any]],
    git_available: bool,
    max_rows: int | None,
    excluded_n: int,
    render_contributor_cell: Callable[[str, int], str],
    id_prefix: str = "lb",
    compact: bool = False,
) -> str:
    """Wrap the All-Time leaderboard block with Last 30 days and Last 7 days tab panels."""
    panel_30d = _render_window_panel(
        rows_30d,
        window_label="Last 30 days",
        git_available=git_available,
        max_rows=max_rows,
        excluded_n=excluded_n,
        render_contributor_cell=render_contributor_cell,
        compact=compact,
    )
    panel_7d = _render_window_panel(
        rows_7d,
        window_label="Last 7 days",
        git_available=git_available,
        max_rows=max_rows,
        excluded_n=excluded_n,
        render_contributor_cell=render_contributor_cell,
        compact=compact,
    )
    return f"""
    <div class="lb-tabs-row">
      <div class="segmented-bar" role="tablist" aria-label="Leaderboard timeframe" data-lb-tablist="{_esc(id_prefix)}">
        <button type="button" class="seg-tab" role="tab" aria-selected="true" data-lb-tab="all">All-Time</button>
        <button type="button" class="seg-tab" role="tab" aria-selected="false" data-lb-tab="30d">Last 30 days</button>
        <button type="button" class="seg-tab" role="tab" aria-selected="false" data-lb-tab="7d">Last 7 days</button>
      </div>
    </div>
    <div class="lb-panel" role="tabpanel" data-lb-panel="all">
      {all_time_html}
    </div>
    <div class="lb-panel" role="tabpanel" data-lb-panel="30d" hidden>
      {panel_30d}
    </div>
    <div class="lb-panel" role="tabpanel" data-lb-panel="7d" hidden>
      {panel_7d}
    </div>
    """


LEAD_CURATOR_NODE_KINDS: frozenset[str] = frozenset({"gene", "disease", "drug_or_perturbation"})


def format_find_papers_command(label: str) -> str:
    """Return a single-line ``a4b find-papers`` shell command quoted with ``shlex.quote``."""
    clean = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(label))
    clean = " ".join(clean.split()) or "biology"
    return f"a4b find-papers {shlex.quote(clean)}"


def compute_topic_lead_curators(
    export: dict[str, Any],
    *,
    excluded_cf: frozenset[str] = frozenset(),
    max_leaders_per_topic: int = 3,
    max_topics_per_contributor: int = 5,
    min_lead_papers: int = DOMAIN_LEAD_MIN_PAPERS,
) -> dict[str, Any]:
    """Compute per-gene, per-disease, and per-drug community Lead Curators from ``claims_map``."""
    paper_owner: dict[str, str] = {}
    contributors_doc = export.get("contributors")
    if isinstance(contributors_doc, dict):
        for prof in contributors_doc.get("contributors", []):
            handle = prof.get("contributor")
            if not isinstance(handle, str) or not handle.strip():
                continue
            if handle.casefold() in excluded_cf:
                continue
            for entry in prof.get("entries", []):
                pid = entry.get("paper_id")
                if isinstance(pid, str) and pid:
                    paper_owner[pid] = handle

    claims_map = export.get("claims_map")
    if not isinstance(claims_map, dict) or not paper_owner:
        return {"by_topic_id": {}, "by_disease_id": {}, "top_topics": [], "by_contributor_cf": {}}

    nodes_by_id: dict[str, dict[str, Any]] = {}
    for node in claims_map.get("nodes", []):
        nid = node.get("id")
        label = node.get("label")
        kind = node.get("kind")
        if (
            isinstance(nid, str)
            and isinstance(label, str)
            and label.strip()
            and node.get("has_registry_id") is True
            and kind in LEAD_CURATOR_NODE_KINDS
        ):
            nodes_by_id[nid] = node

    if not nodes_by_id:
        return {"by_topic_id": {}, "by_disease_id": {}, "top_topics": [], "by_contributor_cf": {}}

    # Deduplicate papers and (paper_id, claim_id) pairs across multiple links touching the same node.
    topic_stats: dict[str, dict[str, dict[str, Any]]] = {}
    topic_totals: dict[str, dict[str, set[Any]]] = {}
    for lk in claims_map.get("links", []):
        matched_ids = {lk.get("source"), lk.get("target")} & nodes_by_id.keys()
        if not matched_ids:
            continue
        for p_rec in lk.get("papers", []):
            pid = p_rec.get("paper_id")
            if not isinstance(pid, str):
                continue
            handle = paper_owner.get(pid)
            if handle is None:
                continue
            cf = handle.casefold()
            cids = {
                (pid, str(c.get("claim_id") or idx))
                for idx, c in enumerate(p_rec.get("claims", []))
                if not (isinstance(c, dict) and c.get("claim_type") == "open_question")
            }
            if not cids:
                continue
            for nid in matched_ids:
                by_contrib = topic_stats.setdefault(nid, {})
                st = by_contrib.setdefault(cf, {"handle": handle, "papers": set(), "claims": set()})
                st["papers"].add(pid)
                st["claims"].update(cids)
                tot = topic_totals.setdefault(nid, {"papers": set(), "claims": set()})
                tot["papers"].add(pid)
                tot["claims"].update(cids)

    by_topic_id: dict[str, dict[str, Any]] = {}
    by_disease_id: dict[str, dict[str, Any]] = {}
    by_contributor_cf: dict[str, list[dict[str, Any]]] = {}

    for nid, by_contrib in topic_stats.items():
        node = nodes_by_id[nid]
        ranked = sorted(
            by_contrib.values(),
            key=lambda st: (-len(st["papers"]), -len(st["claims"]), st["handle"].casefold()),
        )
        leaders: list[dict[str, Any]] = []
        for idx, st in enumerate(ranked[:max_leaders_per_topic], start=1):
            qualifies_lead = idx == 1 and len(st["papers"]) >= min_lead_papers
            role = "Domain Lead" if qualifies_lead else ("Top Contributor" if idx == 1 else "Co-Mapper")
            leader_rec = {
                "contributor": st["handle"],
                "rank": idx,
                "role": role,
                "qualifies_domain_lead": qualifies_lead,
                "papers": len(st["papers"]),
                "claims": len(st["claims"]),
            }
            leaders.append(leader_rec)

        tot = topic_totals[nid]
        label = str(node["label"]).strip()
        topic_rec = {
            "id": nid,
            "key": node.get("key") or "",
            "kind": node["kind"],
            "kind_label": node.get("kind_label") or str(node["kind"]).replace("_", " "),
            "label": label,
            "command": format_find_papers_command(label),
            "papers": len(tot["papers"]),
            "claims": len(tot["claims"]),
            "leaders": leaders,
        }
        by_topic_id[nid] = topic_rec
        if node["kind"] == "disease" and isinstance(node.get("key"), str) and node["key"]:
            by_disease_id[node["key"]] = topic_rec
        for leader_rec in leaders:
            cf = leader_rec["contributor"].casefold()
            by_contributor_cf.setdefault(cf, []).append(
                {
                    "id": nid,
                    "kind_label": topic_rec["kind_label"],
                    "label": label,
                    "command": topic_rec["command"],
                    "rank": leader_rec["rank"],
                    "role": leader_rec["role"],
                    "qualifies_domain_lead": leader_rec["qualifies_domain_lead"],
                    "papers": leader_rec["papers"],
                    "claims": leader_rec["claims"],
                }
            )

    top_topics = sorted(
        by_topic_id.values(),
        key=lambda t: (-t["papers"], -t["claims"], t["label"].casefold()),
    )
    for cf, items in list(by_contributor_cf.items()):
        items.sort(key=lambda it: (0 if it["rank"] == 1 else 1, -it["papers"], -it["claims"], it["label"].casefold()))
        by_contributor_cf[cf] = items[:max_topics_per_contributor]

    return {
        "by_topic_id": by_topic_id,
        "by_disease_id": by_disease_id,
        "top_topics": top_topics,
        "by_contributor_cf": by_contributor_cf,
    }


def render_topic_leads_section(
    topic_leads: dict[str, Any] | None,
    *,
    render_contributor_link: Callable[[str], str],
    max_topics: int = 12,
) -> str:
    """Render community Lead Curators across mapped genes, diseases, and drugs."""
    topics = (topic_leads or {}).get("top_topics", [])[:max_topics]
    if not topics:
        return ""
    cards = []
    for t in topics:
        leaders_html = []
        for ld in t["leaders"]:
            role_cls = "topic-role-pill is-lead" if ld.get("role") == "Domain Lead" else "topic-role-pill"
            leaders_html.append(
                f'<li class="topic-lead-row">'
                f'<span class="{role_cls}">#{ld["rank"]} {_esc(ld["role"])}</span> '
                f'{render_contributor_link(ld["contributor"])} '
                f'<span class="muted">({ld["papers"]:,} {_plural(ld["papers"], "paper")}, {ld["claims"]:,} {_plural(ld["claims"], "claim")})</span>'
                f"</li>"
            )
        cmd = t["command"]
        cards.append(
            f"""<article class="directory-card topic-lead-card">
              <div class="portal-card-head">
                <h3>{_esc(t['label'])}</h3>
                <span class="status-pill">{_esc(t['kind_label'])}</span>
              </div>
              <div class="directory-meta">{t['papers']:,} community {_plural(t['papers'], 'paper')} &middot; {t['claims']:,} {_plural(t['claims'], 'claim')}</div>
              <ul class="topic-lead-list">
                {''.join(leaders_html)}
              </ul>
              <div class="topic-lead-actions">
                <code class="code-id topic-lead-cmd">{_esc(cmd)}</code>
                <button type="button" class="btn-secondary-sm" data-copy-text="{_esc(cmd)}">Copy prompt</button>
              </div>
            </article>"""
        )
    return f"""
    <section id="topic-leads" class="page-section">
      <div class="section-head">
        <h2>Topic, gene &amp; disease Domain Leads</h2>
        <span class="muted" style="font-size:var(--text-sm);">Top community contributors by mapped entity (Domain Lead requires {DOMAIN_LEAD_MIN_PAPERS:,}+ papers at #1); Verified Maintainer unlocks once independent-review agreement is live</span>
      </div>
      <div class="cards-grid topic-leads-grid">
        {''.join(cards)}
      </div>
    </section>
    """


def render_contributor_topics_section(
    handle: str,
    topic_leads: dict[str, Any] | None,
) -> str:
    """Render the topics/genes/diseases a contributor leads or ranks in on their profile page."""
    items = (topic_leads or {}).get("by_contributor_cf", {}).get(handle.casefold(), [])
    if not items:
        return ""
    chips = []
    for it in items:
        role_cls = "topic-role-pill is-lead" if it.get("role") == "Domain Lead" else "topic-role-pill"
        cmd = it["command"]
        chips.append(
            f"""<article class="topic-lead-chip">
              <div class="topic-lead-chip-head">
                <span class="{role_cls}">#{it['rank']} {_esc(it['role'])}</span>
                <span class="muted">{_esc(it['kind_label'])}</span>
              </div>
              <div class="topic-lead-chip-title"><strong>{_esc(it['label'])}</strong></div>
              <div class="muted" style="font-size:var(--text-sm);">{it['papers']:,} {_plural(it['papers'], 'paper')} &middot; {it['claims']:,} {_plural(it['claims'], 'claim')}</div>
              <div class="topic-lead-actions">
                <code class="code-id topic-lead-cmd">{_esc(cmd)}</code>
                <button type="button" class="btn-secondary-sm" data-copy-text="{_esc(cmd)}">Copy prompt</button>
              </div>
            </article>"""
        )
    return f"""
    <section class="page-section" id="focus-topics">
      <div class="section-head">
        <h2>Topics &amp; genes leading on</h2>
        <span class="muted" style="font-size:var(--text-sm);">Mapped canonical entities where {_esc(handle)} ranks in the top 3 community curators</span>
      </div>
      <div class="cards-grid topic-leads-grid">
        {''.join(chips)}
      </div>
    </section>
    """


def render_disease_lead_curators_strip(
    disease_id: str,
    disease_name: str,
    topic_leads: dict[str, Any] | None,
    *,
    render_contributor_link: Callable[[str], str],
) -> str:
    """Render a compact Lead Curators strip inside a disease coverage card."""
    topic = (topic_leads or {}).get("by_disease_id", {}).get(disease_id)
    if topic and topic.get("leaders"):
        parts = [
            f'<span>#{ld["rank"]} {_esc(ld["role"])}: {render_contributor_link(ld["contributor"])} ({ld["papers"]:,})</span>'
            for ld in topic["leaders"]
        ]
        inner = " &middot; ".join(parts)
    else:
        cmd = format_find_papers_command(disease_name)
        inner = (
            f'No Domain Lead yet &mdash; start with <code class="code-id">{_esc(cmd)}</code> '
            f'<button type="button" class="btn-secondary-sm" data-copy-text="{_esc(cmd)}">Copy prompt</button>'
        )
    return f'<div class="disease-curators-strip">{inner}</div>'


def _empty_showdown_bucket(label: str) -> dict[str, Any]:
    return {
        "label": label,
        "papers": 0,
        "contributors": set(),
        "claims": 0,
        "figure_claims": 0,
        "data_papers": 0,
        "reproduced_papers": 0,
        "claim_counts": [],
        "checked_claims": 0,
        "conflicts": 0,
    }


def _finalize_showdown_rows(
    buckets: dict[str, dict[str, Any]],
    *,
    agreement_min_checks: int,
    min_contributors: int = SHOWDOWN_MIN_CONTRIBUTORS,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rec in buckets.values():
        if rec["papers"] <= 0:
            continue
        n_contributors = len(rec["contributors"])
        rates_withheld = n_contributors < min_contributors
        claims = int(rec["claims"])
        fig_claims = int(rec["figure_claims"])
        checked = int(rec["checked_claims"])
        conflicts = int(rec["conflicts"])
        fig_pct = None if (rates_withheld or claims <= 0) else round(100.0 * fig_claims / claims, 1)
        med = None if rates_withheld else (float(statistics.median(rec["claim_counts"])) if rec["claim_counts"] else 0.0)
        agree_pct: float | None = None
        if checked >= agreement_min_checks and checked > 0:
            agree_pct = round(100.0 * max(0, checked - conflicts) / checked, 1)
        rows.append(
            {
                "label": rec["label"],
                "papers": int(rec["papers"]),
                "contributors": n_contributors,
                "rates_withheld": rates_withheld,
                "claims": claims,
                "median_claims": med,
                "figure_claims": fig_claims,
                "figure_share_pct": fig_pct,
                "data_papers": int(rec["data_papers"]),
                "reproduced_papers": int(rec["reproduced_papers"]),
                "checked_claims": checked,
                "agreement_pct": agree_pct,
            }
        )
    rows.sort(key=lambda r: (-r["papers"], -r["claims"], r["label"].casefold()))
    return rows


def compute_agent_model_showdown(
    papers_meta: dict[str, Any] | None,
    export: dict[str, Any] | None = None,
    *,
    agreement_min_checks: int = 20,
    min_contributors: int = SHOWDOWN_MIN_CONTRIBUTORS,
    review_stats: dict[str, dict[str, dict[str, int]]] | None = None,
) -> dict[str, Any]:
    """Aggregate paper, claim, figure-reading, data-rerun, and gated agreement metrics by agent and model family."""
    by_paper = (papers_meta or {}).get("by_paper", {})
    if not isinstance(by_paper, dict) or not by_paper:
        return {
            "agents": [],
            "models": [],
            "provenance_papers": 0,
            "agreement_min_checks": agreement_min_checks,
            "min_contributors": min_contributors,
        }

    paper_owner_cf: dict[str, str] = {}
    contributors_doc = (export or {}).get("contributors")
    if isinstance(contributors_doc, dict):
        for prof in contributors_doc.get("contributors", []):
            if not isinstance(prof, dict):
                continue
            handle = prof.get("contributor")
            if not isinstance(handle, str) or not handle.strip():
                continue
            cf = handle.strip().casefold()
            for entry in prof.get("entries", []):
                if isinstance(entry, dict) and isinstance(entry.get("paper_id"), str) and entry["paper_id"]:
                    paper_owner_cf[entry["paper_id"]] = cf

    agent_buckets: dict[str, dict[str, Any]] = {}
    model_buckets: dict[str, dict[str, Any]] = {}
    provenance_papers = 0

    for pid, rec in by_paper.items():
        if not isinstance(rec, dict):
            continue
        if rec.get("in_export_papers") is False or not rec.get("has_provenance"):
            continue
        agent = rec.get("agent_tool")
        model = rec.get("model_family")
        if not isinstance(agent, str) or not agent.strip() or not isinstance(model, str) or not model.strip():
            continue
        provenance_papers += 1
        n_claims = int(rec.get("total_claims", 0))
        n_fig = int(rec.get("figure_claims", 0))
        has_data = 1 if rec.get("has_data") else 0
        has_repro = 1 if rec.get("has_data_reproduced") else 0
        owner_cf = paper_owner_cf.get(pid)
        if owner_cf is None and isinstance(rec.get("contributor"), str) and rec["contributor"].strip():
            owner_cf = rec["contributor"].strip().casefold()

        targets = ((agent_buckets, agent),) if model == "Undisclosed" else ((agent_buckets, agent), (model_buckets, model))
        for buckets, key in targets:
            b = buckets.setdefault(key, _empty_showdown_bucket(key))
            b["papers"] += 1
            if owner_cf:
                b["contributors"].add(owner_cf)
            b["claims"] += n_claims
            b["figure_claims"] += n_fig
            b["data_papers"] += has_data
            b["reproduced_papers"] += has_repro
            b["claim_counts"].append(n_claims)

    for bucket_name, buckets in (("agents", agent_buckets), ("models", model_buckets)):
        for group_label, st in ((review_stats or {}).get(bucket_name) or {}).items():
            if group_label in buckets and isinstance(st, dict):
                buckets[group_label]["checked_claims"] = int(st.get("checked", 0))
                buckets[group_label]["conflicts"] = int(st.get("conflicts", 0))

    return {
        "agents": _finalize_showdown_rows(
            agent_buckets, agreement_min_checks=agreement_min_checks, min_contributors=min_contributors
        ),
        "models": _finalize_showdown_rows(
            model_buckets, agreement_min_checks=agreement_min_checks, min_contributors=min_contributors
        ),
        "provenance_papers": provenance_papers,
        "agreement_min_checks": agreement_min_checks,
        "min_contributors": min_contributors,
    }


def _render_showdown_table(rows: list[dict[str, Any]], *, group_heading: str) -> str:
    body_rows = []
    for r in rows:
        fig_pct = "&mdash;" if r["figure_share_pct"] is None else f"{r['figure_share_pct']:.0f}%"
        if r["median_claims"] is None:
            med = "&mdash;"
        else:
            med = f"{r['median_claims']:.1f}" if r["median_claims"] % 1 else f"{int(r['median_claims'])}"
        agree_str = f"{r['agreement_pct']:.1f}%" if r["agreement_pct"] is not None else "&mdash;"
        data_str = f"{r['data_papers']:,}"
        if r["reproduced_papers"] > 0:
            data_str += f" ({r['reproduced_papers']:,} repro)"
        body_rows.append(
            f"""<tr>
              <td><strong>{_esc(r['label'])}</strong></td>
              <td>{r['papers']:,}</td>
              <td>{int(r.get('contributors', 0)):,}</td>
              <td>{r['claims']:,}</td>
              <td>{med}</td>
              <td>{fig_pct}</td>
              <td>{data_str}</td>
              <td>{agree_str}</td>
            </tr>"""
        )
    return f"""
    <div class="table-surface" style="margin-top:var(--s-2);">
      <table class="clean-table">
        <thead>
          <tr>
            <th>{_esc(group_heading)}</th>
            <th>Papers</th>
            <th>Contributors</th>
            <th>Claims</th>
            <th>Median / paper</th>
            <th>Figure claims</th>
            <th>Data entries</th>
            <th>Review agreement</th>
          </tr>
        </thead>
        <tbody>
          {''.join(body_rows)}
        </tbody>
      </table>
    </div>
    """


def render_agent_model_showdown_section(showdown: dict[str, Any] | None) -> str:
    """Render the Agent & Model Showdown section on ``/points/#models``."""
    if not showdown or int(showdown.get("provenance_papers", 0)) == 0:
        return """
        <section id="models" class="page-section">
          <div class="section-head">
            <h2>Agent &amp; model showdown</h2>
          </div>
          <div class="progress-surface">
            Provenance breakdown activates once exported papers declare <code>provenance.agent</code> and <code>provenance.model</code>.
          </div>
        </section>
        """
    min_checks = int(showdown.get("agreement_min_checks", 20))
    min_contrib = int(showdown.get("min_contributors", SHOWDOWN_MIN_CONTRIBUTORS))
    agents_tbl = _render_showdown_table(showdown.get("agents", []), group_heading="Agent tool")
    models_tbl = _render_showdown_table(showdown.get("models", []), group_heading="Model family")
    return f"""
    <section id="models" class="page-section">
      <div class="section-head">
        <h2>Agent &amp; model showdown</h2>
        <span class="muted" style="font-size:var(--text-sm);">Across {int(showdown['provenance_papers']):,} {_plural(int(showdown['provenance_papers']), 'paper')} with self-reported provenance</span>
      </div>
      {models_tbl}
      {agents_tbl}
      <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">
        Agent and model fields are contributor-declared in <code>paper.yaml</code>. Medians and figure shares show once a row has {min_contrib:,}+ contributors; figure claim share tracks non-abstract evidence (<code>rests_on: figure</code> or <code>both</code>); independent-review agreement appears once {min_checks:,}+ checked claims accumulate per group.
      </p>
    </section>
    """


def _iso_week_index(ts: int) -> int:
    """Return a Monday-anchored continuous integer week index (immune to ISO year-52/53 boundaries)."""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).date()
    monday = dt - timedelta(days=dt.weekday())
    return monday.toordinal() // 7


def compute_contributor_weekly_streaks(
    contributors_doc: dict[str, Any] | None,
    paper_timestamps: dict[str, int],
    *,
    reference_ts: int | None,
    git_available: bool,
) -> dict[str, dict[str, Any]]:
    """Compute current and best consecutive active-week streaks per contributor casefold handle."""
    if not git_available or contributors_doc is None or reference_ts is None:
        return {}
    ref_week = _iso_week_index(reference_ts)
    out: dict[str, dict[str, Any]] = {}
    for prof in contributors_doc.get("contributors", []):
        handle = prof.get("contributor")
        if not isinstance(handle, str) or not handle.strip():
            continue
        weeks_set: set[int] = set()
        for entry in prof.get("entries", []):
            if int(entry.get("claims", 0)) == 0 and int(entry.get("open_questions", 0)) > 0:
                continue
            erel = _safe_entry_rel(entry.get("entry_rel"))
            if erel is None:
                continue
            ts = paper_timestamps.get(erel)
            if ts is None or ts > reference_ts:
                continue
            weeks_set.add(_iso_week_index(ts))
        if not weeks_set:
            out[handle.casefold()] = {
                "contributor": handle,
                "current_streak": 0,
                "best_streak": 0,
                "active_weeks": 0,
                "this_week_done": False,
            }
            continue

        weeks = sorted(weeks_set)
        best = 1
        run = 1
        for i in range(1, len(weeks)):
            if weeks[i] == weeks[i - 1] + 1:
                run += 1
                if run > best:
                    best = run
            else:
                run = 1

        this_week_done = weeks[-1] == ref_week
        if weeks[-1] in (ref_week, ref_week - 1):
            cur = 1
            for i in range(len(weeks) - 1, 0, -1):
                if weeks[i] - 1 == weeks[i - 1]:
                    cur += 1
                else:
                    break
        else:
            cur = 0

        out[handle.casefold()] = {
            "contributor": handle,
            "current_streak": cur,
            "best_streak": best,
            "active_weeks": len(weeks),
            "this_week_done": this_week_done,
        }
    return out


def render_contributor_streak_bar(
    streak_rec: dict[str, Any] | None,
    *,
    git_available: bool,
    top_topic_label: str | None = None,
    top_topic_cmd: str | None = None,
) -> str:
    """Render a neutral multi-week activity summary and copy prompt on a contributor profile."""
    if not git_available or streak_rec is None:
        return ""
    cur = int(streak_rec.get("current_streak", 0))
    if cur < 2:
        return ""
    best = int(streak_rec.get("best_streak", 0))
    active = int(streak_rec.get("active_weeks", 0))

    pill_html = f'<span class="streak-pill is-active">Active {cur:,} weeks in a row</span>'
    meta_txt = f"Best: {best:,} {_plural(best, 'week')} &middot; {active:,} active {_plural(active, 'week')}"
    cmd = top_topic_cmd or "a4b next"
    clipped_topic = _clip_label(top_topic_label, 60) if top_topic_label else ""
    action_label = f"More on {clipped_topic}" if clipped_topic else "Next open paper"
    return f"""
    <section id="weekly-streak" class="page-section" style="padding-top:var(--s-2);">
      <div class="streak-bar">
        <div class="streak-bar-main">
          {pill_html}
          <span class="muted" style="font-size:var(--text-sm);">{meta_txt}</span>
        </div>
        <div class="streak-bar-action">
          <span class="muted" style="font-size:var(--text-sm);">{_esc(action_label)}:</span>
          <code class="code-id topic-lead-cmd">{_esc(cmd)}</code>
          <button type="button" class="btn-secondary-sm" data-copy-text="{_esc(cmd)}">Copy prompt</button>
        </div>
      </div>
    </section>
    """


def compute_all_contributor_footprints(
    export: dict[str, Any] | None,
    *,
    max_nodes: int = 18,
    target_handle: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract bounded canonical entity subgraphs for all contributors in one O(links) pass."""
    if not export:
        return {}
    target_cf = target_handle.strip().casefold() if isinstance(target_handle, str) and target_handle.strip() else None

    pid_to_cfs_set: dict[str, set[str]] = {}
    contrib_doc = export.get("contributors")
    if isinstance(contrib_doc, dict):
        for prof in contrib_doc.get("contributors", []):
            cname = prof.get("contributor")
            if not isinstance(cname, str) or not cname.strip():
                continue
            cf = cname.strip().casefold()
            if target_cf is not None and cf != target_cf:
                continue
            for entry in prof.get("entries", []):
                pid = entry.get("paper_id")
                if isinstance(pid, str) and pid:
                    pid_to_cfs_set.setdefault(pid, set()).add(cf)
    if not pid_to_cfs_set:
        return {}

    claims_map = export.get("claims_map")
    if not isinstance(claims_map, dict):
        return {}

    nodes_by_id: dict[str, dict[str, Any]] = {}
    for node in claims_map.get("nodes", []):
        nid = node.get("id")
        label = node.get("label")
        kind = node.get("kind")
        if (
            isinstance(nid, str)
            and isinstance(label, str)
            and label.strip()
            and node.get("has_registry_id") is True
            and kind in LEAD_CURATOR_NODE_KINDS
        ):
            nodes_by_id[nid] = node
    if not nodes_by_id:
        return {}

    pid_to_cfs: dict[str, tuple[str, ...]] = {pid: tuple(sorted(cfs)) for pid, cfs in pid_to_cfs_set.items()}
    node_papers_by_cf: dict[str, dict[str, set[str]]] = {}
    node_claims_by_cf: dict[str, dict[str, set[tuple[str, str]]]] = {}
    edge_counts_by_cf: dict[str, dict[tuple[str, str], int]] = {}
    valid_node_keys = nodes_by_id.keys()

    for lk in claims_map.get("links", []):
        src = lk.get("source")
        dst = lk.get("target")
        matched_ids = tuple(nid for nid in (src, dst) if isinstance(nid, str) and nid in valid_node_keys)
        if not matched_ids:
            continue
        touched_cfs: set[str] = set()
        for p_rec in lk.get("papers", []):
            pid = p_rec.get("paper_id")
            if not isinstance(pid, str):
                continue
            cfs = pid_to_cfs.get(pid)
            if not cfs:
                continue
            cids = tuple((pid, str(c.get("claim_id") or idx)) for idx, c in enumerate(p_rec.get("claims", [])))
            for cf in cfs:
                touched_cfs.add(cf)
                np_map = node_papers_by_cf.setdefault(cf, {})
                nc_map = node_claims_by_cf.setdefault(cf, {})
                for nid in matched_ids:
                    np_map.setdefault(nid, set()).add(pid)
                    nc_map.setdefault(nid, set()).update(cids)
        if touched_cfs and isinstance(src, str) and isinstance(dst, str) and src != dst and src in valid_node_keys and dst in valid_node_keys:
            edge_key = (src, dst) if src < dst else (dst, src)
            for cf in touched_cfs:
                ec_map = edge_counts_by_cf.setdefault(cf, {})
                ec_map[edge_key] = ec_map.get(edge_key, 0) + 1

    limit = max(1, max_nodes)
    out: dict[str, dict[str, Any]] = {}
    for cf, np_map in node_papers_by_cf.items():
        nc_map = node_claims_by_cf.get(cf, {})
        ec_map = edge_counts_by_cf.get(cf, {})
        ranked_nids = sorted(
            np_map,
            key=lambda nid: (-len(np_map[nid]), -len(nc_map.get(nid, ())), str(nodes_by_id[nid]["label"]).casefold(), nid),
        )
        selected_nids = ranked_nids[:limit]
        selected_set = set(selected_nids)
        selected_nodes = [
            {
                "id": nid,
                "label": str(nodes_by_id[nid]["label"]).strip(),
                "kind": str(nodes_by_id[nid]["kind"]),
                "papers": len(np_map[nid]),
                "claims": len(nc_map.get(nid, ())),
            }
            for nid in selected_nids
        ]
        selected_edges = [
            {"source": a, "target": b, "weight": w}
            for (a, b), w in sorted(ec_map.items())
            if a in selected_set and b in selected_set
        ]
        out[cf] = {"nodes": selected_nodes, "edges": selected_edges, "total_touched": len(np_map)}
    return out


def compute_contributor_footprint(
    handle: str,
    export: dict[str, Any] | None,
    *,
    max_nodes: int = 18,
) -> dict[str, Any]:
    """Extract a bounded canonical entity subgraph touched by ``handle`` in linear O(links) time."""
    if not export or not isinstance(handle, str) or not handle.strip():
        return {"nodes": [], "edges": [], "total_touched": 0}
    target_cf = handle.strip().casefold()
    res = compute_all_contributor_footprints(export, max_nodes=max_nodes, target_handle=handle)
    return res.get(target_cf, {"nodes": [], "edges": [], "total_touched": 0})


def render_contributor_footprint_svg(
    handle: str,
    export: dict[str, Any] | None,
    *,
    max_nodes: int = 18,
    footprint: dict[str, Any] | None = None,
) -> str:
    """Render an inline concentric SVG map footprint of ``handle``'s top mapped entities."""
    fp = footprint if footprint is not None else compute_contributor_footprint(handle, export, max_nodes=max_nodes)
    nodes = fp["nodes"]
    if not nodes:
        return ""
    edges = fp["edges"]
    total_touched = int(fp["total_touched"])

    coords: dict[str, tuple[float, float]] = {}
    inner_n = min(6, len(nodes))
    outer_n = max(0, len(nodes) - inner_n)
    cx, cy = 210.0, 110.0
    for idx, node in enumerate(nodes):
        if idx < inner_n:
            angle = -math.pi / 2.0 + (2.0 * math.pi * idx / max(1, inner_n))
            rx, ry = (0.0, 0.0) if inner_n == 1 else (86.0, 48.0)
        else:
            o_idx = idx - inner_n
            angle = -math.pi / 2.0 + (2.0 * math.pi * o_idx / max(1, outer_n)) + 0.25
            rx, ry = 158.0, 82.0
        x = cx + rx * math.cos(angle)
        y = cy + ry * math.sin(angle)
        coords[node["id"]] = (x, y)

    lines_svg = []
    for edge in edges:
        x1, y1 = coords[edge["source"]]
        x2, y2 = coords[edge["target"]]
        lines_svg.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="var(--line-hair)" stroke-width="1.3" stroke-opacity="0.9" />'
        )

    circles_svg = []
    for idx, node in enumerate(nodes):
        x, y = coords[node["id"]]
        r = min(11.0, 5.5 + node["papers"] * 1.1)
        kind = node["kind"]
        if kind == "disease":
            stroke_var = "var(--ink-primary)"
        elif kind == "drug_or_perturbation":
            stroke_var = "var(--accent-secondary)"
        else:
            stroke_var = "var(--accent)"
        short_label = node["label"] if len(node["label"]) <= 14 else node["label"][:13] + "..."
        tip = f"{node['label']} ({node['papers']} {_plural(node['papers'], 'paper')}, {node['claims']} {_plural(node['claims'], 'claim')})"
        lbl_svg = ""
        if idx < 10:
            dy = r + 11.0 if y <= cy + 40 else -(r + 5.0)
            lbl_svg = (
                f'<text x="{x:.1f}" y="{y + dy:.1f}" text-anchor="middle" '
                f'font-size="9" fill="var(--ink-secondary)">{_esc(short_label)}</text>'
            )
        circles_svg.append(
            f'<g><title>{_esc(tip)}</title>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="var(--bg-surface)" stroke="{stroke_var}" stroke-width="2.2" />'
            f"{lbl_svg}</g>"
        )

    shown_note = (
        f"Showing top {len(nodes):,} of {total_touched:,} mapped entities"
        if total_touched > len(nodes)
        else f"{total_touched:,} mapped {_plural(total_touched, 'entity', 'entities')} &middot; {len(edges):,} {_plural(len(edges), 'link')}"
    )
    svg_html = (
        f'<svg class="footprint-svg" viewBox="0 0 420 220" width="420" height="220" '
        f'role="img" aria-label="Mapped entities touched by {_esc(handle)}">'
        f"{''.join(lines_svg)}{''.join(circles_svg)}</svg>"
    )
    return f"""
    <section id="map-footprint" class="page-section">
      <div class="section-head">
        <h2>Map footprint</h2>
        <span class="muted" style="font-size:var(--text-sm);">{shown_note}</span>
      </div>
      <div class="footprint-card">
        {svg_html}
        <p class="muted" style="margin:var(--s-1) 0 0;font-size:var(--text-sm);">
          Canonical genes, diseases, and drugs linked across {_esc(handle)}'s exported claims.
        </p>
      </div>
    </section>
    """


def _keep_top_insight(heap: list[tuple[tuple[Any, ...], dict[str, Any]]], item: dict[str, Any], limit: int) -> None:
    """Maintain at most ``limit`` top-ranked insight dicts in O(log limit) time and bounded O(limit) memory."""
    # Negated rank key inside min-heap via inverted numeric scores and link key tiebreaker.
    # Keep deterministic top-K by storing bounded candidates and pruning at 4x limit.
    rank_key = (
        0 if item.get("independent") else 1,
        -int(item["n_papers"]),
        -int(item["n_claims"]),
        item["source_label"].casefold(),
        item["target_label"].casefold(),
        item["key"],
    )
    heap.append((rank_key, item))
    if len(heap) > max(4, limit * 4):
        smallest = heapq.nsmallest(limit, heap, key=lambda pair: pair[0])
        heap[:] = smallest


def _finalize_insight_list(heap: list[tuple[tuple[Any, ...], dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    return [pair[1] for pair in heapq.nsmallest(limit, heap, key=lambda pair: pair[0])]


def compute_cross_paper_insights(
    export: dict[str, Any] | None,
    *,
    max_examples_per_kind: int = 5,
) -> dict[str, Any]:
    """Classify claims_map links as unique, corroborated, or cross-paper tensions in one O(links) pass."""
    empty_global = {"unique_count": 0, "corroborated_count": 0, "tension_count": 0, "tensions": [], "corroborated": []}
    if not export:
        return {"global": empty_global, "by_contributor_cf": {}}

    pid_to_cfs_set: dict[str, set[str]] = {}
    contrib_doc = export.get("contributors")
    if isinstance(contrib_doc, dict):
        for prof in contrib_doc.get("contributors", []):
            cname = prof.get("contributor")
            if not isinstance(cname, str) or not cname.strip():
                continue
            cf = cname.strip().casefold()
            for entry in prof.get("entries", []):
                pid = entry.get("paper_id")
                if isinstance(pid, str) and pid:
                    pid_to_cfs_set.setdefault(pid, set()).add(cf)
    pid_to_cfs = {pid: tuple(sorted(cfs)) for pid, cfs in pid_to_cfs_set.items()}

    claims_map = export.get("claims_map")
    if not isinstance(claims_map, dict):
        return {"global": empty_global, "by_contributor_cf": {}}

    node_labels: dict[str, str] = {}
    for node in claims_map.get("nodes", []):
        nid = node.get("id")
        label = node.get("label")
        if isinstance(nid, str) and nid and isinstance(label, str) and label.strip():
            node_labels[nid] = label.strip()

    limit = max(1, max_examples_per_kind)
    g_counts = {"unique": 0, "corroborated": 0, "tension": 0}
    g_heaps: dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]] = {"tension": [], "corroborated": []}

    c_counts: dict[str, dict[str, int]] = {}
    c_peers: dict[str, set[str]] = {}
    c_heaps: dict[str, dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]]] = {}

    for lk in claims_map.get("links", []):
        p_recs = lk.get("papers")
        if not isinstance(p_recs, list) or not p_recs:
            continue
        paper_ids: list[str] = []
        seen_pids: set[str] = set()
        claim_count = 0
        claim_dirs: set[str] = set()
        paper_dirs: dict[str, set[str]] = {}
        has_typed_claims = False
        for p_rec in p_recs:
            if not isinstance(p_rec, dict):
                continue
            pid = p_rec.get("paper_id")
            claims_here = p_rec.get("claims")
            finding_claims_here: list[Any] = []
            if isinstance(claims_here, list):
                for c in claims_here:
                    if isinstance(c, dict) and c.get("claim_type") is not None:
                        has_typed_claims = True
                    if isinstance(c, dict) and c.get("claim_type") == "open_question":
                        continue
                    finding_claims_here.append(c)
            if has_typed_claims and isinstance(claims_here, list) and not finding_claims_here:
                continue
            if isinstance(pid, str) and pid and pid not in seen_pids:
                seen_pids.add(pid)
                paper_ids.append(pid)
            if isinstance(claims_here, list):
                claim_count += len(finding_claims_here)
                for c in finding_claims_here:
                    if isinstance(c, dict) and isinstance(c.get("direction"), str) and c["direction"].strip():
                        d_val = c["direction"].strip()
                        claim_dirs.add(d_val)
                        if isinstance(pid, str) and pid:
                            paper_dirs.setdefault(pid, set()).add(d_val)
        n_papers = len(paper_ids) if has_typed_claims else max(len(paper_ids), int(lk.get("n_papers") or 0))
        if n_papers <= 0:
            continue
        if has_typed_claims:
            directions = sorted(claim_dirs)
        else:
            raw_dirs = lk.get("directions")
            if isinstance(raw_dirs, list) and raw_dirs:
                directions = sorted({str(d).strip() for d in raw_dirs if isinstance(d, str) and d.strip()})
            else:
                directions = sorted(claim_dirs)
        directions_agree = bool(lk["directions_agree"]) if "directions_agree" in lk else (len(directions) <= 1)

        def _papers_oppose(d1: set[str], d2: set[str]) -> bool:
            s1 = d1 & _SUBSTANTIVE_DIRS
            s2 = d2 & _SUBSTANTIVE_DIRS
            if ("increase" in s1 and "decrease" in s2) or ("decrease" in s1 and "increase" in s2):
                return True
            if ("null" in s1 and bool(s2 & {"increase", "decrease"})) or ("null" in s2 and bool(s1 & {"increase", "decrease"})):
                return True
            if ("absent" in s1 and bool(s2 - {"absent"})) or ("absent" in s2 and bool(s1 - {"absent"})):
                return True
            return False

        has_cross_paper_opposition = False
        if not directions_agree and n_papers >= 2:
            if len(paper_dirs) >= 2:
                pids_with_dirs = list(paper_dirs)
                for idx_a in range(len(pids_with_dirs)):
                    da = paper_dirs[pids_with_dirs[idx_a]]
                    for idx_b in range(idx_a + 1, len(pids_with_dirs)):
                        if _papers_oppose(da, paper_dirs[pids_with_dirs[idx_b]]):
                            has_cross_paper_opposition = True
                            break
                    if has_cross_paper_opposition:
                        break
            elif not paper_dirs:
                s_all = set(directions) & _SUBSTANTIVE_DIRS
                if (("increase" in s_all and "decrease" in s_all) or ("null" in s_all and bool(s_all & {"increase", "decrease"}))
                        or ("absent" in s_all and len(s_all) >= 2)):
                    has_cross_paper_opposition = True

        if n_papers >= 2 and has_cross_paper_opposition:
            category = "tension"
        elif n_papers >= 2:
            category = "corroborated"
        else:
            category = "unique"

        src_id = lk.get("source")
        dst_id = lk.get("target")
        src_label = node_labels.get(src_id) if isinstance(src_id, str) else None
        dst_label = node_labels.get(dst_id) if isinstance(dst_id, str) else None
        if not src_label or not dst_label:
            continue
        predicate = str(lk.get("predicate_family_label") or lk.get("predicate_family") or "relates to").strip()
        n_claims = claim_count if has_typed_claims else int(lk.get("n_claims") or claim_count or len(paper_ids))
        link_key = str(lk.get("key") or f"{src_id}:{predicate}:{dst_id}")
        item = {
            "key": link_key,
            "category": category,
            "source_label": src_label,
            "target_label": dst_label,
            "predicate": predicate,
            "directions": directions,
            "n_papers": n_papers,
            "n_claims": n_claims,
            "paper_ids": paper_ids[:5],
            "independent": lk.get("status") == "edge",
            "independence_rule": str(lk.get("independence_rule") or ""),
        }
        g_counts[category] += 1
        if category in g_heaps:
            _keep_top_insight(g_heaps[category], item, limit)

        contributors_here: set[str] = set()
        for pid in paper_ids:
            contributors_here.update(pid_to_cfs.get(pid, ()))
        for cf in contributors_here:
            cnts = c_counts.setdefault(cf, {"unique": 0, "corroborated": 0, "tension": 0})
            cnts[category] += 1
            if category in ("corroborated", "tension") and len(contributors_here) > 1:
                peers = c_peers.setdefault(cf, set())
                for other in contributors_here:
                    if other != cf:
                        peers.add(other)
            heaps = c_heaps.setdefault(cf, {"tension": [], "corroborated": [], "unique": []})
            _keep_top_insight(heaps[category], item, limit)

    by_contributor_cf = {}
    for cf, cnts in c_counts.items():
        heaps = c_heaps[cf]
        by_contributor_cf[cf] = {
            "unique_count": cnts["unique"],
            "corroborated_count": cnts["corroborated"],
            "tension_count": cnts["tension"],
            "peers_count": len(c_peers.get(cf, ())),
            "tensions": _finalize_insight_list(heaps["tension"], limit),
            "corroborated": _finalize_insight_list(heaps["corroborated"], limit),
            "unique": _finalize_insight_list(heaps["unique"], limit),
        }

    return {
        "global": {
            "unique_count": g_counts["unique"],
            "corroborated_count": g_counts["corroborated"],
            "tension_count": g_counts["tension"],
            "tensions": _finalize_insight_list(g_heaps["tension"], limit),
            "corroborated": _finalize_insight_list(g_heaps["corroborated"], limit),
        },
        "by_contributor_cf": by_contributor_cf,
    }


def _render_insight_items(items: list[dict[str, Any]], *, max_items: int = 3) -> str:
    rows = []
    for it in items[:max_items]:
        dirs = " vs ".join(it["directions"]) if len(it["directions"]) > 1 else (it["directions"][0] if it["directions"] else "reported")
        pids = ", ".join(it["paper_ids"][:3])
        extra = f" (+{len(it['paper_ids']) - 3})" if len(it["paper_ids"]) > 3 else ""
        indep = ""
        if it.get("independent") and it["category"] == "corroborated":
            if it.get("independence_rule") == "different_datasets":
                indep = " &middot; independent datasets"
            else:
                indep = " &middot; distinct papers"
        src_lbl = _clip_label(it["source_label"], 80)
        dst_lbl = _clip_label(it["target_label"], 80)
        pred_lbl = _clip_label(it["predicate"], 80)
        rows.append(
            f'<li class="insights-item">'
            f'<strong>{_esc(src_lbl)}</strong> &rarr; <strong>{_esc(dst_lbl)}</strong> '
            f'<span class="muted">({_esc(pred_lbl)} &middot; {_esc(dirs)} across {int(it["n_papers"]):,} '
            f'{_plural(int(it["n_papers"]), "paper")}{indep})</span> '
            f'<span class="code-id">{_esc(pids)}{_esc(extra)}</span>'
            f"</li>"
        )
    return "".join(rows)


def render_contributor_insights_section(
    handle: str,
    insights_rec: dict[str, Any] | None,
    *,
    top_topic_label: str | None = None,
    top_topic_cmd: str | None = None,
) -> str:
    """Render neutral cross-paper link overlap summary on ``/contributors/<slug>/``."""
    if not insights_rec:
        return ""
    u_cnt = int(insights_rec.get("unique_count", 0))
    c_cnt = int(insights_rec.get("corroborated_count", 0))
    t_cnt = int(insights_rec.get("tension_count", 0))
    total = u_cnt + c_cnt + t_cnt
    if total == 0:
        return ""
    peers_cnt = int(insights_rec.get("peers_count", 0))
    summary_parts = [
        f"<strong>{u_cnt:,}</strong> single-paper {_plural(u_cnt, 'link')}",
        f"<strong>{c_cnt:,}</strong> mapped by 2+ papers",
        f"<strong>{t_cnt:,}</strong> with differing directions",
    ]
    if peers_cnt > 0:
        summary_parts.append(f"overlapping with <strong>{peers_cnt:,}</strong> other {_plural(peers_cnt, 'contributor')}")

    blocks = []
    if insights_rec.get("tensions"):
        blocks.append(
            f'<div class="insights-group"><h3>Directions differ (declared, not reviewed) ({t_cnt:,})</h3>'
            f'<ul class="insights-list">{_render_insight_items(insights_rec["tensions"])}</ul></div>'
        )
    if insights_rec.get("corroborated"):
        blocks.append(
            f'<div class="insights-group"><h3>Mapped by 2+ papers ({c_cnt:,})</h3>'
            f'<ul class="insights-list">{_render_insight_items(insights_rec["corroborated"])}</ul></div>'
        )
    if insights_rec.get("unique"):
        blocks.append(
            f'<div class="insights-group"><h3>Single-paper links ({u_cnt:,})</h3>'
            f'<ul class="insights-list">{_render_insight_items(insights_rec["unique"])}</ul></div>'
        )

    focus_note = ""
    if top_topic_cmd:
        clipped_topic = _clip_label(top_topic_label, 60) if top_topic_label else "this focus"
        focus_note = (
            f'<div class="insights-focus-hint">'
            f'<span class="muted">Explore {_esc(clipped_topic)}:</span> '
            f'<code class="code-id topic-lead-cmd">{_esc(top_topic_cmd)}</code> '
            f'<button type="button" class="btn-secondary-sm" data-copy-text="{_esc(top_topic_cmd)}">Copy</button>'
            f"</div>"
        )

    return f"""
    <section id="cross-paper-insights" class="page-section">
      <div class="section-head">
        <h2>Cross-paper link overlap</h2>
        <span class="muted" style="font-size:var(--text-sm);">{total:,} mapped {_plural(total, 'link')} touched by {_esc(handle)} &middot; declared claims, not yet reviewed</span>
      </div>
      <div class="insights-summary">{' &middot; '.join(summary_parts)}</div>
      <div class="insights-grid">{''.join(blocks)}</div>
      {focus_note}
    </section>
    """


def render_notable_cross_paper_section(global_insights: dict[str, Any] | None) -> str:
    """Render site-wide multi-paper link overlap and differing-direction links on ``/points/``."""
    if not global_insights:
        return ""
    u_cnt = int(global_insights.get("unique_count", 0))
    c_cnt = int(global_insights.get("corroborated_count", 0))
    t_cnt = int(global_insights.get("tension_count", 0))
    if (u_cnt + c_cnt + t_cnt) == 0:
        return ""
    blocks = []
    if global_insights.get("tensions"):
        blocks.append(
            f'<div class="insights-group"><h3>Directions differ (declared, not reviewed) ({t_cnt:,})</h3>'
            f'<ul class="insights-list">{_render_insight_items(global_insights["tensions"], max_items=5)}</ul></div>'
        )
    if global_insights.get("corroborated"):
        blocks.append(
            f'<div class="insights-group"><h3>Mapped by 2+ papers ({c_cnt:,})</h3>'
            f'<ul class="insights-list">{_render_insight_items(global_insights["corroborated"], max_items=5)}</ul></div>'
        )
    body = "".join(blocks) or (
        f'<p class="muted" style="font-size:var(--text-sm);margin:var(--s-1) 0 0;">'
        f"{u_cnt:,} single-paper mapped {_plural(u_cnt, 'link')} so far; multi-paper links appear here once two or more papers map the same claim pair.</p>"
    )
    return f"""
    <section id="cross-paper-findings" class="page-section">
      <div class="section-head">
        <h2>Multi-paper link overlap</h2>
        <span class="muted" style="font-size:var(--text-sm);">{c_cnt:,} mapped by 2+ papers &middot; {t_cnt:,} with differing directions &middot; {u_cnt:,} single-paper (declared, not yet reviewed)</span>
      </div>
      <div class="insights-grid">{body}</div>
    </section>
    """
