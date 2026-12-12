"""Quote-free Atom 1.0 feed generation for static builds and the lab server (KAN-264)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any
import unicodedata
from urllib.parse import quote as url_quote
from xml.sax.saxutils import escape as xml_escape

from a4b._formatting import (
    PUBLIC_SITE_URL,
    load_node_ids as _load_node_ids,
    public_site_url as _public_site_url,
    safe_https_url as _safe_https_url,
)
from a4b._sqlite import sqlite3

FEED_MAX_ENTRIES = 50
SQLITE_TIMEOUT_MS = 250
ATOM_CONTENT_TYPE = "application/atom+xml; charset=utf-8"
CACHE_CONTROL_PUBLIC = "public, max-age=300"
ENTITY_CURIE_MAX_LEN = 64

_node_ids = _load_node_ids()

PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
MONDO_RE = re.compile(r"^MONDO:[0-9]{7}$")
ENTITY_CURIE_RE = re.compile(
    r"^(?:"
    + "|".join(p.pattern[1:-1] for p in _node_ids._STRICT_ONTOLOGY_PATTERNS)
    + "|"
    + _node_ids._BARE_REGISTRY_ID_RE.pattern[1:-1]
    + r")$"
)
DEMO_PAPER_IDS = frozenset({"PMC0000001"})

_XML_DISALLOWED_CTRL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
_XML_DISALLOWED_CATEGORIES = frozenset({"Cc", "Cs", "Cn"})
_BUILT_AT_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$"
)
_TAG_DATE = "2026"
_TAG_HOST = "agents4bio.com"


class FeedError(Exception):
    """Base error for feed validation, lookup, and query failures."""


class InvalidFeedIdError(FeedError):
    """Raised when a feed identifier fails strict syntax validation."""


class FeedNotFoundError(FeedError):
    """Raised when a valid feed identifier does not exist in the map database."""


class FeedTimeoutError(FeedError):
    """Raised when SQLite query execution exceeds the feed deadline."""


@dataclass(frozen=True)
class FeedEntry:
    entry_id: str
    title: str
    link_href: str
    updated: str
    published: str | None
    author_name: str
    categories: tuple[str, ...]
    summary: str
    sort_key: tuple[str, str, str]


def _strip_xml_disallowed(raw: str) -> str:
    """Remove XML-disallowed control characters, surrogates (`Cs`), and noncharacters/unassigned (`Cn`)."""
    if raw.isascii() and not _XML_DISALLOWED_CTRL_RE.search(raw):
        return raw
    out: list[str] = []
    for ch in raw:
        if ch in ("\t", "\n", "\r"):
            out.append(ch)
            continue
        cp = ord(ch)
        if (
            cp < 0x20
            or cp == 0x7F
            or (0xD800 <= cp <= 0xDFFF)
            or (cp & 0xFFFE) == 0xFFFE
            or (0xFDD0 <= cp <= 0xFDEF)
        ):
            continue
        if unicodedata.category(ch) in _XML_DISALLOWED_CATEGORIES:
            continue
        out.append(ch)
    return "".join(out)


def _xml_text(value: Any) -> str:
    """Strip XML-illegal characters and escape XML entities without CDATA."""
    raw = "" if value is None else str(value)
    cleaned = _strip_xml_disallowed(raw)
    return xml_escape(cleaned, {'"': "&quot;", "'": "&apos;"})


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    cleaned = _strip_xml_disallowed(str(value))
    return " ".join(cleaned.split()).strip()


def _is_demo_paper(paper_id: str) -> bool:
    return paper_id in DEMO_PAPER_IDS or paper_id.startswith("PMC_DEMO")


def validate_pmcid(raw: str) -> str:
    """Validate a PMCID route parameter against `^PMC[0-9]{1,12}$`."""
    if not isinstance(raw, str) or not raw.isascii() or not PMCID_RE.fullmatch(raw):
        raise InvalidFeedIdError("invalid feed identifier")
    return raw


def validate_mondo_id(raw: str) -> str:
    """Validate a MONDO disease ID route parameter against `^MONDO:[0-9]{7}$`."""
    if not isinstance(raw, str) or not raw.isascii() or not MONDO_RE.fullmatch(raw):
        raise InvalidFeedIdError("invalid feed identifier")
    return raw


def validate_entity_curie(raw: str) -> str:
    """Validate an entity CURIE or canonical registry identifier against `node_ids` grammar."""
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > ENTITY_CURIE_MAX_LEN
        or not raw.isascii()
        or _node_ids.has_unsafe_text_chars(raw)
        or ".." in raw
        or "/" in raw
        or "\\" in raw
        or ";" in raw
        or "'" in raw
        or '"' in raw
        or not _node_ids._is_valid_registry_or_key(raw, allow_gene_set_source=False)
    ):
        raise InvalidFeedIdError("invalid feed identifier")
    return raw


def compute_feed_etag(build_commit: str, route_key: str) -> str:
    """Compute a deterministic strong ETag from `build_commit` and `route_key`."""
    clean_commit = re.sub(r"[^A-Za-z0-9._-]", "", (build_commit or "unknown").strip()) or "unknown"
    digest = hashlib.sha256(route_key.encode("utf-8")).hexdigest()[:12]
    return f'"a4b-{clean_commit}-{digest}"'


def etag_matches(if_none_match: str | None, current_etag: str) -> bool:
    """Return True if an `If-None-Match` header contains `*` or `current_etag` (strong or weak)."""
    if not if_none_match:
        return False
    for part in if_none_match.split(","):
        token = part.strip()
        if not token:
            continue
        if token == "*" or token == current_etag or token == f"W/{current_etag}":
            return True
    return False


def _parse_utc_datetime(raw: str | None) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    txt = raw.strip()
    for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S UTC"):
        try:
            return datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    if _BUILT_AT_ISO_RE.fullmatch(txt):
        iso_txt = txt[:-1] + "+00:00" if txt.endswith("Z") else txt
        try:
            return datetime.fromisoformat(iso_txt).astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _published_iso(year: Any) -> str | None:
    if isinstance(year, int) and not isinstance(year, bool) and 1 <= year <= 9999:
        return f"{year:04d}-01-01T00:00:00Z"
    return None


def _format_rfc3339_utc(
    ts_val: str | None,
    *,
    year: Any = None,
    fallback: str | None = None,
) -> str:
    parsed = _parse_utc_datetime(ts_val)
    if parsed is not None:
        return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
    yr_iso = _published_iso(year)
    if yr_iso is not None:
        return yr_iso
    fb_parsed = _parse_utc_datetime(fallback)
    if fb_parsed is not None:
        return fb_parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
    return "1970-01-01T00:00:00Z"


def _epoch_to_iso(epoch: int | None) -> str | None:
    if not isinstance(epoch, int) or isinstance(epoch, bool):
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tag_uri(path: str) -> str:
    return f"tag:{_TAG_HOST},{_TAG_DATE}:{path}"


def _open_ro_sqlite(db_path: Path, *, timeout_ms: int = SQLITE_TIMEOUT_MS) -> sqlite3.Connection:
    resolved = db_path.resolve(strict=True)
    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    if timeout_ms >= 0:
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        step = 1 if timeout_ms <= 0 else 500

        def _progress() -> int:
            return 1 if time.monotonic() >= deadline else 0

        conn.set_progress_handler(_progress, step)
    return conn


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _handle_sqlite_op_error(exc: sqlite3.OperationalError) -> None:
    if "interrupt" in str(exc).lower():
        raise FeedTimeoutError("feed query timed out") from exc
    raise exc


def read_build_commit(db_path: Path, *, timeout_ms: int = SQLITE_TIMEOUT_MS) -> tuple[str, str]:
    """Read `(build_commit, built_at)` from `meta` in `a4b_map.sqlite`."""
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        row = conn.execute("SELECT build_commit, built_at FROM meta").fetchone()
        if row is None:
            raise ValueError("missing meta row in a4b_map.sqlite")
        return str(row["build_commit"]), str(row["built_at"])
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def _render_atom_feed(
    *,
    feed_id: str,
    title: str,
    subtitle: str,
    self_url: str,
    alt_url: str,
    fallback_updated: str,
    entries: list[FeedEntry],
    max_entries: int = FEED_MAX_ENTRIES,
) -> bytes:
    ordered = sorted(entries, key=lambda item: item.sort_key, reverse=True)[:max_entries]
    feed_updated = ordered[0].updated if ordered else fallback_updated

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"  <id>{_xml_text(feed_id)}</id>",
        f"  <title>{_xml_text(title)}</title>",
        f"  <subtitle>{_xml_text(subtitle)}</subtitle>",
        f"  <updated>{_xml_text(feed_updated)}</updated>",
        f'  <link rel="self" type="application/atom+xml" href="{_xml_text(self_url)}" />',
        f'  <link rel="alternate" type="text/html" href="{_xml_text(alt_url)}" />',
        "  <generator>Agents for Biology</generator>",
    ]
    for ent in ordered:
        lines.extend(
            [
                "  <entry>",
                f"    <id>{_xml_text(ent.entry_id)}</id>",
                f"    <title>{_xml_text(ent.title)}</title>",
                f'    <link rel="alternate" type="text/html" href="{_xml_text(ent.link_href)}" />',
            ]
        )
        if ent.published is not None:
            lines.append(f"    <published>{_xml_text(ent.published)}</published>")
        lines.extend(
            [
                f"    <updated>{_xml_text(ent.updated)}</updated>",
                "    <author>",
                f"      <name>{_xml_text(ent.author_name)}</name>",
                "    </author>",
            ]
        )
        for cat in ent.categories:
            lines.append(f'    <category term="{_xml_text(cat)}" />')
        lines.extend(
            [
                f'    <summary type="text">{_xml_text(ent.summary)}</summary>',
                "  </entry>",
            ]
        )
    lines.append("</feed>")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _format_context_summary(ctx: dict[str, Any] | None) -> str:
    if not isinstance(ctx, dict) or not ctx:
        return ""
    parts: list[str] = []
    taxon = _clean_text(ctx.get("taxon"))
    if taxon:
        parts.append(f"taxon: {taxon}")
    for key, label in (
        ("disease", "disease"),
        ("anatomy", "anatomy"),
        ("cell_type", "cell type"),
        ("model_system", "model"),
    ):
        val = ctx.get(key)
        if isinstance(val, list) and val:
            cleaned = [c for c in (_clean_text(x) for x in val) if c]
            if cleaned:
                parts.append(f"{label}: {', '.join(cleaned)}")
        elif isinstance(val, str):
            c = _clean_text(val)
            if c:
                parts.append(f"{label}: {c}")
    return "; ".join(parts)


def _extract_mondo_ids(
    *,
    ctx: dict[str, Any] | None = None,
    subject_reg: str | None = None,
    object_reg: str | None = None,
) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for cand in (subject_reg, object_reg):
        if isinstance(cand, str) and MONDO_RE.fullmatch(cand) and cand not in seen:
            seen.add(cand)
            found.append(cand)
    if isinstance(ctx, dict):
        raw_dis = ctx.get("disease")
        dis_items = (
            (raw_dis,)
            if isinstance(raw_dis, str)
            else (raw_dis if isinstance(raw_dis, (list, tuple)) else ())
        )
        for item in dis_items:
            if isinstance(item, str) and MONDO_RE.fullmatch(item) and item not in seen:
                seen.add(item)
                found.append(item)
    return found


def _node_display(label: str, reg_id: str | None) -> str:
    clean_lbl = _clean_text(label) or "entity"
    clean_reg = _clean_text(reg_id)
    if clean_reg:
        return f"{clean_lbl} ({clean_reg})"
    return clean_lbl


def _build_paper_entry(
    *,
    paper_id: str,
    title: str,
    journal: str | None,
    year: Any,
    claim_count: int,
    retracted: bool,
    licence: str | None,
    contributor: str | None,
    doi: str | None,
    updated_iso: str,
    site_base: str,
) -> FeedEntry:
    clean_title = _clean_text(title) or paper_id
    clean_journal = _clean_text(journal)
    clean_lic = _clean_text(licence)
    clean_contrib = _clean_text(contributor)
    clean_doi = _clean_text(doi)
    yr_str = f" ({year})" if isinstance(year, int) and not isinstance(year, bool) else ""
    retract_prefix = "[Retracted] " if retracted else ""
    entry_title = f"{retract_prefix}[Paper] {paper_id}: {clean_title}{yr_str}"
    paper_link = f"{site_base}/paper/?id={url_quote(paper_id, safe='')}"
    map_link = f"{site_base}/map/?q={url_quote(paper_id, safe='')}"

    summary_lines = [
        f"Paper: {paper_id}",
        f"Title: {clean_title}",
    ]
    if clean_journal and yr_str:
        summary_lines.append(f"Journal: {clean_journal} ({year})")
    elif clean_journal:
        summary_lines.append(f"Journal: {clean_journal}")
    elif yr_str:
        summary_lines.append(f"Year: {year}")
    summary_lines.append(f"Biological claims: {int(claim_count)}")
    if clean_lic:
        summary_lines.append(f"Licence: {clean_lic}")
    if clean_doi:
        summary_lines.append(f"DOI: {clean_doi}")
    if clean_contrib:
        summary_lines.append(f"Contributor: {clean_contrib}")
    if retracted:
        summary_lines.append("Status: retracted")
    summary_lines.append(f"Paper viewer: {paper_link}")
    summary_lines.append(f"Claims map: {map_link}")

    cats = ["kind:paper"]
    if retracted:
        cats.append("status:retracted")

    return FeedEntry(
        entry_id=_tag_uri(f"paper/{paper_id}"),
        title=entry_title,
        link_href=paper_link,
        updated=updated_iso,
        published=_published_iso(year),
        author_name="Agents for Biology",
        categories=tuple(cats),
        summary="\n".join(summary_lines),
        sort_key=(updated_iso, paper_id, f"paper:{paper_id}"),
    )


def _build_edge_entry(
    *,
    link_key: str,
    source_label: str,
    source_reg: str | None,
    target_label: str,
    target_reg: str | None,
    predicate_family_label: str,
    directions_agree: bool,
    directions: list[str],
    independence_rule: str,
    n_papers: int,
    n_claims: int,
    supporting_papers: list[str],
    ctx: dict[str, Any] | None,
    updated_iso: str,
    published_iso: str | None,
    site_base: str,
) -> FeedEntry:
    src_disp = _node_display(source_label, source_reg)
    tgt_disp = _node_display(target_label, target_reg)
    pred_lbl = _clean_text(predicate_family_label) or "relates to"
    consensus_word = "agrees" if directions_agree else "disagrees"
    dir_txt = ", ".join(_clean_text(d) for d in directions if _clean_text(d)) or "not_reported"
    edge_digest = hashlib.sha256(link_key.encode("utf-8")).hexdigest()[:16]

    entry_title = (
        f"[Edge · {consensus_word}] {src_disp} {pred_lbl} {tgt_disp} "
        f"({int(n_papers)} papers, {int(n_claims)} claims)"
    )
    query_token = source_reg or _clean_text(source_label) or supporting_papers[0]
    map_link = f"{site_base}/map/?q={url_quote(query_token, safe='')}"

    summary_lines = [
        f"Edge: {src_disp} -> {tgt_disp}",
        f"Relation: {pred_lbl}",
        f"Consensus: {consensus_word} ({dir_txt})",
        f"Evidence: {int(n_papers)} independent papers, {int(n_claims)} claims",
        f"Independence rule: {_clean_text(independence_rule)}",
        f"Supporting papers: {', '.join(supporting_papers)}",
    ]
    ctx_txt = _format_context_summary(ctx)
    if ctx_txt:
        summary_lines.append(f"Context: {ctx_txt}")
    summary_lines.append(f"Claims map: {map_link}")
    for mondo_id in _extract_mondo_ids(ctx=ctx, subject_reg=source_reg, object_reg=target_reg):
        summary_lines.append(f"Disease page: {site_base}/disease/?id={url_quote(mondo_id, safe='')}")

    cats = ["status:edge", f"consensus:{'agree' if directions_agree else 'disagree'}"]
    if directions_agree and directions:
        cats.append(f"direction:{_clean_text(directions[0])}")
    if independence_rule:
        cats.append(f"rule:{_clean_text(independence_rule)}")

    newest_paper = max(supporting_papers) if supporting_papers else ""
    return FeedEntry(
        entry_id=_tag_uri(f"edge/{edge_digest}"),
        title=entry_title,
        link_href=map_link,
        updated=updated_iso,
        published=published_iso,
        author_name="Agents for Biology",
        categories=tuple(cats),
        summary="\n".join(summary_lines),
        sort_key=(updated_iso, newest_paper, f"edge:{edge_digest}"),
    )


def build_all_feed_xml_from_export(
    export: dict[str, Any],
    *,
    built_at: str,
    paper_timestamps: dict[str, int] | None = None,
    site_url: str = PUBLIC_SITE_URL,
) -> bytes:
    """Build `/feeds/all.xml` Atom 1.0 XML deterministically from a checked site export."""
    site_base = _public_site_url(site_url)
    built_iso = _format_rfc3339_utc(built_at)
    ts_map = paper_timestamps or {}

    entries: list[FeedEntry] = []
    paper_updated_by_id: dict[str, str] = {}
    paper_year_by_id: dict[str, int | None] = {}

    for p in export.get("papers") or ():
        pid = str(p.get("paper_id") or "").strip()
        if not pid or _is_demo_paper(pid):
            continue
        entry_rel = _clean_text(p.get("entry_rel"))
        ts_epoch = ts_map.get(entry_rel) if entry_rel else None
        if ts_epoch is None and entry_rel and entry_rel.startswith("papers/"):
            ts_epoch = ts_map.get(entry_rel[len("papers/") :])
        year = p.get("year")
        updated_iso = _epoch_to_iso(ts_epoch) or _format_rfc3339_utc(None, year=year, fallback=built_iso)
        paper_updated_by_id[pid] = updated_iso
        paper_year_by_id[pid] = year if isinstance(year, int) and not isinstance(year, bool) else None

        entries.append(
            _build_paper_entry(
                paper_id=pid,
                title=str(p.get("title") or pid),
                journal=p.get("journal"),
                year=year,
                claim_count=int(p.get("claims_in_paper") or 0),
                retracted=bool(p.get("retracted")),
                licence=p.get("licence") or p.get("license"),
                contributor=p.get("contributor"),
                doi=p.get("doi"),
                updated_iso=updated_iso,
                site_base=site_base,
            )
        )

    cm = export.get("claims_map")
    if isinstance(cm, dict):
        nodes_by_id = {str(n["id"]): n for n in cm.get("nodes") or ()}
        for lk in cm.get("links") or ():
            if lk.get("status") != "edge":
                continue
            supporting = [
                str(p["paper_id"])
                for p in lk.get("papers") or ()
                if p.get("paper_id") and not _is_demo_paper(str(p["paper_id"]))
            ]
            if not supporting:
                continue
            src_node = nodes_by_id.get(str(lk["source"]), {})
            tgt_node = nodes_by_id.get(str(lk["target"]), {})
            src_reg = _node_registry_id(src_node)
            tgt_reg = _node_registry_id(tgt_node)

            edge_updated = max(paper_updated_by_id.get(pid, built_iso) for pid in supporting)
            years = [paper_year_by_id[pid] for pid in supporting if paper_year_by_id.get(pid) is not None]
            pub_iso = _published_iso(min(years)) if years else None

            entries.append(
                _build_edge_entry(
                    link_key=str(lk["key"]),
                    source_label=str(src_node.get("label") or lk["source"]),
                    source_reg=src_reg,
                    target_label=str(tgt_node.get("label") or lk["target"]),
                    target_reg=tgt_reg,
                    predicate_family_label=str(lk.get("predicate_family_label") or lk.get("predicate_family") or ""),
                    directions_agree=bool(lk.get("directions_agree")),
                    directions=[str(d) for d in lk.get("directions") or ()],
                    independence_rule=str(lk.get("independence_rule") or ""),
                    n_papers=int(lk.get("n_papers") or len(supporting)),
                    n_claims=int(lk.get("n_claims") or 0),
                    supporting_papers=sorted(supporting),
                    ctx=lk.get("context") if isinstance(lk.get("context"), dict) else None,
                    updated_iso=edge_updated,
                    published_iso=pub_iso,
                    site_base=site_base,
                )
            )

    return _render_atom_feed(
        feed_id=_tag_uri("feed/all"),
        title="Agents for Biology — All Updates",
        subtitle="Newly entered papers and multi-paper biological claim edges (quote-free metadata).",
        self_url=f"{site_base}/feeds/all.xml",
        alt_url=f"{site_base}/live/",
        fallback_updated=built_iso,
        entries=entries,
    )


def _node_registry_id(node: dict[str, Any]) -> str | None:
    if not node.get("has_registry_id"):
        return None
    raw_key = str(node.get("key") or "")
    nid = str(node.get("id") or "")
    if nid.startswith("perturbation:") and " " in raw_key:
        target_part = raw_key.split(" ", 1)[1]
        return target_part.split(":", 1)[1] if ":" in target_part else target_part
    return raw_key or None


def build_all_feed_xml_from_sqlite(
    db_path: Path,
    *,
    site_url: str = PUBLIC_SITE_URL,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> bytes:
    """Build `/feeds/all.xml` Atom 1.0 XML from `a4b_map.sqlite` (fallback when static XML is absent)."""
    site_base = _public_site_url(site_url)
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        meta = conn.execute("SELECT built_at FROM meta").fetchone()
        built_iso = _format_rfc3339_utc(meta["built_at"] if meta else None)
        paper_cols = _table_columns(conn, "papers")
        added_expr = "added_at" if "added_at" in paper_cols else "NULL AS added_at"

        entries: list[FeedEntry] = []
        paper_updated_by_id: dict[str, str] = {}
        paper_year_by_id: dict[str, int | None] = {}

        for row in conn.execute(
            f"SELECT paper_id, title, journal, year, doi, license, retracted, contributor_handle, claim_count, {added_expr} FROM papers"
        ):
            pid = str(row["paper_id"])
            if _is_demo_paper(pid):
                continue
            updated_iso = _format_rfc3339_utc(row["added_at"], year=row["year"], fallback=built_iso)
            paper_updated_by_id[pid] = updated_iso
            paper_year_by_id[pid] = row["year"] if isinstance(row["year"], int) else None
            entries.append(
                _build_paper_entry(
                    paper_id=pid,
                    title=str(row["title"]),
                    journal=row["journal"],
                    year=row["year"],
                    claim_count=int(row["claim_count"]),
                    retracted=bool(row["retracted"]),
                    licence=row["license"],
                    contributor=row["contributor_handle"],
                    doi=row["doi"],
                    updated_iso=updated_iso,
                    site_base=site_base,
                )
            )

        nodes_by_id = {
            str(r["node_id"]): (str(r["label"]), r["registry_id"])
            for r in conn.execute("SELECT node_id, label, registry_id FROM nodes")
        }
        for lk in conn.execute(
            """
            SELECT link_key, source_id, target_id, predicate_family_label, directions_agree,
                   directions_json, independence_rule, claim_count, paper_count,
                   supporting_papers, context_json
            FROM links
            WHERE status = 'edge'
            """
        ):
            supporting = [
                str(pid)
                for pid in json.loads(lk["supporting_papers"])
                if not _is_demo_paper(str(pid))
            ]
            if not supporting:
                continue
            src_lbl, src_reg = nodes_by_id.get(str(lk["source_id"]), (str(lk["source_id"]), None))
            tgt_lbl, tgt_reg = nodes_by_id.get(str(lk["target_id"]), (str(lk["target_id"]), None))
            ctx = json.loads(lk["context_json"]) if lk["context_json"] else {}
            directions = [str(d) for d in json.loads(lk["directions_json"])]
            edge_updated = max(paper_updated_by_id.get(pid, built_iso) for pid in supporting)
            years = [paper_year_by_id[pid] for pid in supporting if paper_year_by_id.get(pid) is not None]
            pub_iso = _published_iso(min(years)) if years else None

            entries.append(
                _build_edge_entry(
                    link_key=str(lk["link_key"]),
                    source_label=src_lbl,
                    source_reg=src_reg,
                    target_label=tgt_lbl,
                    target_reg=tgt_reg,
                    predicate_family_label=str(lk["predicate_family_label"]),
                    directions_agree=bool(lk["directions_agree"]),
                    directions=directions,
                    independence_rule=str(lk["independence_rule"]),
                    n_papers=int(lk["paper_count"]),
                    n_claims=int(lk["claim_count"]),
                    supporting_papers=sorted(supporting),
                    ctx=ctx if isinstance(ctx, dict) else None,
                    updated_iso=edge_updated,
                    published_iso=pub_iso,
                    site_base=site_base,
                )
            )

        return _render_atom_feed(
            feed_id=_tag_uri("feed/all"),
            title="Agents for Biology — All Updates",
            subtitle="Newly entered papers and multi-paper biological claim edges (quote-free metadata).",
            self_url=f"{site_base}/feeds/all.xml",
            alt_url=f"{site_base}/live/",
            fallback_updated=built_iso,
            entries=entries,
        )
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def _claim_row_to_entry(
    row: sqlite3.Row,
    *,
    built_iso: str,
    site_base: str,
    title_prefix: str,
    entry_id: str,
    extra_categories: tuple[str, ...] = (),
    title_suffix: str = "",
) -> FeedEntry:
    pid = str(row["paper_id"])
    cid = str(row["claim_id"])
    src_disp = _node_display(str(row["src_label"]), row["src_reg"])
    tgt_disp = _node_display(str(row["tgt_label"]), row["tgt_reg"])
    pred_lbl = _clean_text(row["predicate_label"]) or _clean_text(row["predicate"])
    dir_lbl = _clean_text(row["direction_label"]) or _clean_text(row["direction"])
    year = row["year"]
    yr_str = f" ({year})" if isinstance(year, int) and not isinstance(year, bool) else ""
    link_status = str(row["link_status"] or "claim")
    directions_agree = bool(row["directions_agree"])
    status_tag = "Edge · agrees" if (link_status == "edge" and directions_agree) else (
        "Edge · conflicts" if link_status == "edge" else (
            "Claim · conflicts" if not directions_agree else "Claim"
        )
    )
    prefix = title_prefix or status_tag
    entry_title = f"[{prefix}] {src_disp} {pred_lbl} {tgt_disp} ({dir_lbl}) — {pid}{yr_str}{title_suffix}"

    updated_iso = _format_rfc3339_utc(row["added_at"], year=year, fallback=built_iso)
    paper_link = f"{site_base}/paper/?id={url_quote(pid, safe='')}"
    map_query = row["src_reg"] or row["tgt_reg"] or pid
    map_link = f"{site_base}/map/?q={url_quote(str(map_query), safe='')}"

    ctx: dict[str, Any] = {}
    if row["context_json"]:
        try:
            parsed_ctx = json.loads(row["context_json"])
            if isinstance(parsed_ctx, dict):
                ctx = parsed_ctx
        except ValueError:
            ctx = {}

    summary_lines = [
        f"Claim ID: {cid}",
        f"Statement: {src_disp} {pred_lbl} {tgt_disp}",
        f"Direction: {dir_lbl}",
        f"Link status: {link_status} ({'agrees' if directions_agree else 'directions disagree'}; rule: {_clean_text(row['independence_rule'])})",
        f"Significance: {_clean_text(row['significance_label'])}",
    ]
    if row["study_design"]:
        summary_lines.append(f"Study design: {_clean_text(row['study_design'])}")
    ctx_txt = _format_context_summary(ctx)
    if ctx_txt:
        summary_lines.append(f"Context: {ctx_txt}")
    loc_parts = [p for p in (_clean_text(row["locator_section"]), _clean_text(row["locator_figure_or_table"])) if p]
    if loc_parts:
        summary_lines.append(f"Locator: {' · '.join(loc_parts)}")

    cit_bits = [pid]
    if row["paper_title"]:
        cit_bits.append(_clean_text(row["paper_title"]))
    if row["journal"]:
        cit_bits.append(_clean_text(row["journal"]))
    if isinstance(year, int) and not isinstance(year, bool):
        cit_bits.append(str(year))
    if row["doi"]:
        cit_bits.append(f"doi:{_clean_text(row['doi'])}")
    if row["license"]:
        cit_bits.append(_clean_text(row["license"]))
    summary_lines.append(f"Paper: {' · '.join(cit_bits)}")
    if row["retracted"]:
        summary_lines.append("Paper status: retracted")
    summary_lines.append(f"Paper viewer: {paper_link}")
    summary_lines.append(f"Claims map: {map_link}")
    for mondo_id in _extract_mondo_ids(ctx=ctx, subject_reg=row["src_reg"], object_reg=row["tgt_reg"]):
        summary_lines.append(f"Disease page: {site_base}/disease/?id={url_quote(mondo_id, safe='')}")

    cats = [
        f"status:{link_status}",
        f"direction:{_clean_text(row['direction'])}",
        f"consensus:{'agree' if directions_agree else 'disagree'}",
        f"kind:{_clean_text(row['claim_kind'])}",
    ]
    if row["significance"]:
        cats.append(f"significance:{_clean_text(row['significance'])}")
    if row["study_design"]:
        cats.append(f"design:{_clean_text(row['study_design'])}")
    if row["retracted"]:
        cats.append("paper:retracted")
    cats.extend(extra_categories)

    return FeedEntry(
        entry_id=entry_id,
        title=entry_title,
        link_href=paper_link,
        updated=updated_iso,
        published=_published_iso(year),
        author_name="Agents for Biology",
        categories=tuple(dict.fromkeys(cats)),
        summary="\n".join(summary_lines),
        sort_key=(updated_iso, pid, cid),
    )


def _sort_ts_sql(paper_cols: set[str]) -> str:
    year_expr = (
        "CASE WHEN typeof(p.year) = 'integer' AND p.year BETWEEN 1 AND 9999 "
        "THEN printf('%04d-01-01T00:00:00Z', p.year) ELSE ? END"
    )
    if "added_at" in paper_cols:
        return f"COALESCE(NULLIF(p.added_at, ''), {year_expr})"
    return year_expr


def _claim_select_sql(conn: sqlite3.Connection) -> str:
    paper_cols = _table_columns(conn, "papers")
    claim_cols = _table_columns(conn, "claims")
    added_expr = "p.added_at AS added_at" if "added_at" in paper_cols else "NULL AS added_at"
    loc_sec_expr = "c.locator_section AS locator_section" if "locator_section" in claim_cols else "NULL AS locator_section"
    loc_fig_expr = (
        "c.locator_figure_or_table AS locator_figure_or_table"
        if "locator_figure_or_table" in claim_cols
        else "NULL AS locator_figure_or_table"
    )
    design_expr = "c.study_design AS study_design" if "study_design" in claim_cols else "NULL AS study_design"
    return f"""
        SELECT
            c.claim_id,
            c.paper_id,
            c.claim_kind,
            c.subject_id,
            c.predicate,
            c.predicate_label,
            c.direction,
            c.direction_label,
            c.object_id,
            c.significance,
            c.significance_label,
            c.link_key,
            c.context_json,
            {loc_sec_expr},
            {loc_fig_expr},
            {design_expr},
            ns.label AS src_label,
            ns.registry_id AS src_reg,
            nt.label AS tgt_label,
            nt.registry_id AS tgt_reg,
            l.status AS link_status,
            l.directions_agree AS directions_agree,
            l.independence_rule AS independence_rule,
            p.title AS paper_title,
            p.journal AS journal,
            p.year AS year,
            p.doi AS doi,
            p.license AS license,
            p.retracted AS retracted,
            {added_expr}
        FROM claims c
        JOIN papers p ON p.paper_id = c.paper_id
        JOIN links l ON l.link_key = c.link_key
        JOIN nodes ns ON ns.node_id = c.subject_id
        JOIN nodes nt ON nt.node_id = c.object_id
    """


def _fetch_entity_node_rows(conn: sqlite3.Connection, clean_curie: str) -> list[sqlite3.Row]:
    node_rows = conn.execute(
        """
        SELECT node_id, label, kind_label
        FROM nodes
        WHERE registry_id = ?
        ORDER BY CASE WHEN node_id LIKE 'perturbation:%' THEN 1 ELSE 0 END, node_id
        """,
        (clean_curie,),
    ).fetchall()
    if not node_rows:
        raise FeedNotFoundError("feed target not found")
    return node_rows


def entity_feed_exists(
    db_path: Path,
    curie: str,
    *,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> None:
    """Verify that `curie` exists in `nodes` (raises `FeedNotFoundError` if absent)."""
    clean_curie = validate_entity_curie(curie)
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        row = conn.execute(
            "SELECT 1 FROM nodes WHERE registry_id = ? LIMIT 1",
            (clean_curie,),
        ).fetchone()
        if row is None:
            raise FeedNotFoundError("feed target not found")
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def build_entity_feed_xml(
    db_path: Path,
    curie: str,
    *,
    site_url: str = PUBLIC_SITE_URL,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> bytes:
    """Build `/feeds/entity/<curie>.xml` Atom 1.0 XML from `a4b_map.sqlite`."""
    clean_curie = validate_entity_curie(curie)
    site_base = _public_site_url(site_url)
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        node_rows = _fetch_entity_node_rows(conn, clean_curie)

        meta = conn.execute("SELECT built_at FROM meta").fetchone()
        built_iso = _format_rfc3339_utc(meta["built_at"] if meta else None)
        node_ids = [str(r["node_id"]) for r in node_rows]
        entity_label = _clean_text(node_rows[0]["label"]) or clean_curie
        placeholders = ",".join("?" for _ in node_ids)
        select_sql = _claim_select_sql(conn)
        sort_ts_expr = _sort_ts_sql(_table_columns(conn, "papers"))
        rows = conn.execute(
            f"""
            WITH matched_claims(claim_id, paper_id) AS (
                SELECT claim_id, paper_id FROM claims
                WHERE subject_id IN ({placeholders})
                  AND paper_id != 'PMC0000001' AND paper_id NOT LIKE 'PMC_DEMO%'
                UNION
                SELECT claim_id, paper_id FROM claims
                WHERE object_id IN ({placeholders})
                  AND paper_id != 'PMC0000001' AND paper_id NOT LIKE 'PMC_DEMO%'
            ),
            top_claims(claim_id) AS (
                SELECT mc.claim_id
                FROM matched_claims mc
                JOIN papers p ON p.paper_id = mc.paper_id
                ORDER BY {sort_ts_expr} DESC, mc.paper_id DESC, mc.claim_id DESC
                LIMIT ?
            )
            {select_sql}
            JOIN top_claims tc ON tc.claim_id = c.claim_id
            """,
            [*node_ids, *node_ids, built_iso, FEED_MAX_ENTRIES],
        ).fetchall()

        entries: list[FeedEntry] = []
        for row in rows:
            pid = str(row["paper_id"])
            if _is_demo_paper(pid):
                continue
            entries.append(
                _claim_row_to_entry(
                    row,
                    built_iso=built_iso,
                    site_base=site_base,
                    title_prefix="",
                    entry_id=_tag_uri(f"claim/{row['claim_id']}"),
                )
            )

        return _render_atom_feed(
            feed_id=_tag_uri(f"feed/entity/{clean_curie}"),
            title=f"Agents for Biology — Entity: {entity_label} ({clean_curie})",
            subtitle=f"Structured biological claims involving {entity_label} ({clean_curie}).",
            self_url=f"{site_base}/feeds/entity/{clean_curie}.xml",
            alt_url=f"{site_base}/map/?q={url_quote(clean_curie, safe='')}",
            fallback_updated=built_iso,
            entries=entries,
        )
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def paper_feed_exists(
    db_path: Path,
    pmcid: str,
    *,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> None:
    """Verify that non-demo `pmcid` exists in `papers` (raises `FeedNotFoundError` if absent)."""
    clean_pmcid = validate_pmcid(pmcid)
    if _is_demo_paper(clean_pmcid):
        raise FeedNotFoundError("feed target not found")
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        row = conn.execute(
            "SELECT 1 FROM papers WHERE paper_id = ? OR pmcid = ? LIMIT 1",
            (clean_pmcid, clean_pmcid),
        ).fetchone()
        if row is None:
            raise FeedNotFoundError("feed target not found")
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def build_paper_feed_xml(
    db_path: Path,
    pmcid: str,
    *,
    site_url: str = PUBLIC_SITE_URL,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> bytes:
    """Build `/feeds/paper/<pmcid>.xml` watched-paper Atom 1.0 XML from `a4b_map.sqlite`."""
    clean_pmcid = validate_pmcid(pmcid)
    if _is_demo_paper(clean_pmcid):
        raise FeedNotFoundError("feed target not found")

    site_base = _public_site_url(site_url)
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        paper_cols = _table_columns(conn, "papers")
        added_expr = "added_at" if "added_at" in paper_cols else "NULL AS added_at"
        paper_row = conn.execute(
            f"""
            SELECT paper_id, title, journal, year, doi, pmcid, license, retracted, {added_expr}
            FROM papers
            WHERE paper_id = ? OR pmcid = ?
            LIMIT 1
            """,
            (clean_pmcid, clean_pmcid),
        ).fetchone()
        if paper_row is None:
            raise FeedNotFoundError("feed target not found")

        watched_pid = str(paper_row["paper_id"])
        meta = conn.execute("SELECT built_at FROM meta").fetchone()
        built_iso = _format_rfc3339_utc(meta["built_at"] if meta else None)

        watched_claims = conn.execute(
            """
            SELECT c.link_key, c.direction,
                   ns.node_id AS src_id, ns.has_registry_id AS src_has_reg, ns.registry_id AS src_reg,
                   nt.node_id AS tgt_id, nt.has_registry_id AS tgt_has_reg, nt.registry_id AS tgt_reg
            FROM claims c
            JOIN nodes ns ON ns.node_id = c.subject_id
            JOIN nodes nt ON nt.node_id = c.object_id
            WHERE c.paper_id = ?
            """,
            (watched_pid,),
        ).fetchall()

        link_dirs: dict[str, set[str]] = {}
        canon_node_ids: set[str] = set()
        canon_reg_ids: set[str] = set()
        for wc in watched_claims:
            link_dirs.setdefault(str(wc["link_key"]), set()).add(str(wc["direction"]))
            if wc["src_has_reg"]:
                canon_node_ids.add(str(wc["src_id"]))
                if wc["src_reg"]:
                    canon_reg_ids.add(str(wc["src_reg"]))
            if wc["tgt_has_reg"]:
                canon_node_ids.add(str(wc["tgt_id"]))
                if wc["tgt_reg"]:
                    canon_reg_ids.add(str(wc["tgt_reg"]))

        entries: list[FeedEntry] = []
        if paper_row["retracted"]:
            retract_updated = _format_rfc3339_utc(
                paper_row["added_at"], year=paper_row["year"], fallback=built_iso
            )
            paper_url = f"{site_base}/paper/?id={url_quote(clean_pmcid, safe='')}"
            entries.append(
                FeedEntry(
                    entry_id=_tag_uri(f"watch/{clean_pmcid}/status/retracted"),
                    title=f"[Retracted] {clean_pmcid} — {_clean_text(paper_row['title'])}",
                    link_href=paper_url,
                    updated=retract_updated,
                    published=_published_iso(paper_row["year"]),
                    author_name="Agents for Biology",
                    categories=("status:retracted", "watch:status_update"),
                    summary=(
                        f"Watched paper {clean_pmcid} is marked as retracted in the corpus.\n"
                        f"Title: {_clean_text(paper_row['title'])}\n"
                        f"Paper viewer: {paper_url}"
                    ),
                    sort_key=(retract_updated, clean_pmcid, f"watch:{clean_pmcid}:retracted"),
                )
            )

        if canon_reg_ids:
            rids = sorted(canon_reg_ids)
            r_ph = ",".join("?" for _ in rids)
            for nr in conn.execute(
                f"SELECT node_id FROM nodes WHERE registry_id IN ({r_ph})",
                rids,
            ):
                canon_node_ids.add(str(nr["node_id"]))

        union_branches: list[str] = []
        params: list[Any] = []
        if link_dirs:
            lks = sorted(link_dirs)
            l_ph = ",".join("?" for _ in lks)
            union_branches.append(
                f"SELECT claim_id, paper_id FROM claims "
                f"WHERE link_key IN ({l_ph}) AND paper_id != ? "
                f"AND paper_id != 'PMC0000001' AND paper_id NOT LIKE 'PMC_DEMO%'"
            )
            params.extend(lks)
            params.append(watched_pid)
        if canon_node_ids:
            nids = sorted(canon_node_ids)
            n_ph = ",".join("?" for _ in nids)
            union_branches.append(
                f"SELECT claim_id, paper_id FROM claims "
                f"WHERE subject_id IN ({n_ph}) AND paper_id != ? "
                f"AND paper_id != 'PMC0000001' AND paper_id NOT LIKE 'PMC_DEMO%'"
            )
            params.extend(nids)
            params.append(watched_pid)
            union_branches.append(
                f"SELECT claim_id, paper_id FROM claims "
                f"WHERE object_id IN ({n_ph}) AND paper_id != ? "
                f"AND paper_id != 'PMC0000001' AND paper_id NOT LIKE 'PMC_DEMO%'"
            )
            params.extend(nids)
            params.append(watched_pid)

        if union_branches:
            select_sql = _claim_select_sql(conn)
            sort_ts_expr = _sort_ts_sql(paper_cols)
            cte_sql = "\n                UNION\n                ".join(union_branches)
            rows = conn.execute(
                f"""
                WITH matched_claims(claim_id, paper_id) AS (
                    {cte_sql}
                ),
                top_claims(claim_id) AS (
                    SELECT mc.claim_id
                    FROM matched_claims mc
                    JOIN papers p ON p.paper_id = mc.paper_id
                    ORDER BY {sort_ts_expr} DESC, mc.paper_id DESC, mc.claim_id DESC
                    LIMIT ?
                )
                {select_sql}
                JOIN top_claims tc ON tc.claim_id = c.claim_id
                WHERE c.paper_id != ?
                """,
                [*params, built_iso, FEED_MAX_ENTRIES, watched_pid],
            ).fetchall()
            for row in rows:
                other_pid = str(row["paper_id"])
                if _is_demo_paper(other_pid):
                    continue
                lk_key = str(row["link_key"])
                if lk_key in link_dirs:
                    watched_dirs = link_dirs[lk_key]
                    other_dir = str(row["direction"])
                    if any(wd != other_dir for wd in watched_dirs):
                        rel_kind = "conflicts"
                        prefix = "Conflict"
                    else:
                        rel_kind = "corroborates"
                        prefix = "Corroborates"
                    suffix = f" vs watched {clean_pmcid}"
                else:
                    rel_kind = "related_claim"
                    prefix = "Related claim"
                    suffix = f" (shared entity with {clean_pmcid})"
                entries.append(
                    _claim_row_to_entry(
                        row,
                        built_iso=built_iso,
                        site_base=site_base,
                        title_prefix=prefix,
                        entry_id=_tag_uri(f"watch/{clean_pmcid}/{row['claim_id']}"),
                        extra_categories=(f"watch:{rel_kind}",),
                        title_suffix=suffix,
                    )
                )

        return _render_atom_feed(
            feed_id=_tag_uri(f"feed/paper/{clean_pmcid}"),
            title=f"Agents for Biology — Watching {clean_pmcid}",
            subtitle=f"Cross-paper corroborations, conflicts, and status updates for {clean_pmcid}.",
            self_url=f"{site_base}/feeds/paper/{clean_pmcid}.xml",
            alt_url=f"{site_base}/paper/?id={url_quote(clean_pmcid, safe='')}",
            fallback_updated=built_iso,
            entries=entries,
        )
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def _resolve_disease_target(conn: sqlite3.Connection, clean_mondo: str) -> tuple[bool, str]:
    has_claim_diseases = _has_table(conn, "claim_diseases")
    node_row = conn.execute(
        "SELECT label FROM nodes WHERE registry_id = ? LIMIT 1",
        (clean_mondo,),
    ).fetchone()
    ot_row = conn.execute(
        "SELECT disease_name FROM open_targets_derived WHERE disease_id = ? LIMIT 1",
        (clean_mondo,),
    ).fetchone()
    if has_claim_diseases:
        cd_row = conn.execute(
            "SELECT 1 FROM claim_diseases WHERE disease_id = ? LIMIT 1",
            (clean_mondo,),
        ).fetchone()
    else:
        cd_row = conn.execute(
            "SELECT 1 FROM claims WHERE disease_context LIKE ? LIMIT 1",
            (f"%{clean_mondo}%",),
        ).fetchone()

    if node_row is None and ot_row is None and cd_row is None:
        raise FeedNotFoundError("feed target not found")

    disease_name = (
        _clean_text(node_row["label"])
        if node_row is not None
        else (_clean_text(ot_row["disease_name"]) if ot_row is not None else clean_mondo)
    ) or clean_mondo
    return has_claim_diseases, disease_name


def disease_feed_exists(
    db_path: Path,
    mondo_id: str,
    *,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> None:
    """Verify that `mondo_id` exists in `nodes`, `open_targets_derived`, or claims (raises `FeedNotFoundError` if absent)."""
    clean_mondo = validate_mondo_id(mondo_id)
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        _resolve_disease_target(conn, clean_mondo)
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


def build_disease_feed_xml(
    db_path: Path,
    mondo_id: str,
    *,
    site_url: str = PUBLIC_SITE_URL,
    timeout_ms: int = SQLITE_TIMEOUT_MS,
) -> bytes:
    """Build `/feeds/disease/<mondo_id>.xml` Atom 1.0 XML from `a4b_map.sqlite`."""
    clean_mondo = validate_mondo_id(mondo_id)
    site_base = _public_site_url(site_url)
    conn = _open_ro_sqlite(db_path, timeout_ms=timeout_ms)
    try:
        has_claim_diseases, disease_name = _resolve_disease_target(conn, clean_mondo)

        meta = conn.execute("SELECT built_at FROM meta").fetchone()
        built_iso = _format_rfc3339_utc(meta["built_at"] if meta else None)

        select_sql = _claim_select_sql(conn)
        sort_ts_expr = _sort_ts_sql(_table_columns(conn, "papers"))
        if has_claim_diseases:
            rows = conn.execute(
                f"""
                WITH top_claims(claim_id) AS (
                    SELECT c.claim_id
                    FROM claim_diseases cd
                    JOIN claims c ON c.claim_id = cd.claim_id
                    JOIN papers p ON p.paper_id = c.paper_id
                    WHERE cd.disease_id = ?
                      AND c.paper_id != 'PMC0000001' AND c.paper_id NOT LIKE 'PMC_DEMO%'
                    ORDER BY {sort_ts_expr} DESC, c.paper_id DESC, c.claim_id DESC
                    LIMIT ?
                )
                {select_sql}
                JOIN top_claims tc ON tc.claim_id = c.claim_id
                """,
                (clean_mondo, built_iso, FEED_MAX_ENTRIES),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                {select_sql}
                WHERE (ns.registry_id = ?
                   OR nt.registry_id = ?
                   OR c.disease_context LIKE ?)
                  AND c.paper_id != 'PMC0000001' AND c.paper_id NOT LIKE 'PMC_DEMO%'
                ORDER BY {sort_ts_expr} DESC, c.paper_id DESC, c.claim_id DESC
                LIMIT ?
                """,
                (clean_mondo, clean_mondo, f"%{clean_mondo}%", built_iso, FEED_MAX_ENTRIES),
            ).fetchall()

        entries: list[FeedEntry] = []
        for row in rows:
            pid = str(row["paper_id"])
            if _is_demo_paper(pid):
                continue
            entries.append(
                _claim_row_to_entry(
                    row,
                    built_iso=built_iso,
                    site_base=site_base,
                    title_prefix="",
                    entry_id=_tag_uri(f"claim/{row['claim_id']}"),
                )
            )

        return _render_atom_feed(
            feed_id=_tag_uri(f"feed/disease/{clean_mondo}"),
            title=f"Agents for Biology — Disease: {disease_name} ({clean_mondo})",
            subtitle=f"Structured biological claims linked to {disease_name} ({clean_mondo}).",
            self_url=f"{site_base}/feeds/disease/{clean_mondo}.xml",
            alt_url=f"{site_base}/disease/?id={url_quote(clean_mondo, safe='')}",
            fallback_updated=built_iso,
            entries=entries,
        )
    except sqlite3.OperationalError as exc:
        _handle_sqlite_op_error(exc)
        raise
    finally:
        conn.close()


__all__ = [
    "ATOM_CONTENT_TYPE",
    "CACHE_CONTROL_PUBLIC",
    "DEMO_PAPER_IDS",
    "ENTITY_CURIE_MAX_LEN",
    "ENTITY_CURIE_RE",
    "FEED_MAX_ENTRIES",
    "FeedEntry",
    "FeedError",
    "FeedNotFoundError",
    "FeedTimeoutError",
    "InvalidFeedIdError",
    "MONDO_RE",
    "PMCID_RE",
    "PUBLIC_SITE_URL",
    "SQLITE_TIMEOUT_MS",
    "build_all_feed_xml_from_export",
    "build_all_feed_xml_from_sqlite",
    "build_disease_feed_xml",
    "build_entity_feed_xml",
    "build_paper_feed_xml",
    "compute_feed_etag",
    "disease_feed_exists",
    "entity_feed_exists",
    "etag_matches",
    "paper_feed_exists",
    "read_build_commit",
    "validate_entity_curie",
    "validate_mondo_id",
    "validate_pmcid",
]
