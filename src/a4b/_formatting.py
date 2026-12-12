"""Shared claim/context/entity/variant formatting and URL helpers."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from typing import Any

PUBLIC_SITE_URL = "https://agents4bio.com"

COMMON_TAXON_LABELS: dict[str, str] = {
    "NCBITaxon:9606": "human",
    "NCBITaxon:10090": "mouse",
    "NCBITaxon:10116": "rat",
    "NCBITaxon:4896": "S. pombe",
    "NCBITaxon:4932": "S. cerevisiae",
    "NCBITaxon:7227": "D. melanogaster",
    "NCBITaxon:6239": "C. elegans",
    "NCBITaxon:7955": "zebrafish",
    "NCBITaxon:562": "E. coli",
}

KNOWN_RAW_NODE_KINDS: frozenset[str] = frozenset(
    {
        "perturbation",
        "gene",
        "rna",
        "protein",
        "chemical",
        "disease",
        "anatomy",
        "cell_type",
        "phenotype",
        "organism",
        "complex",
        "variant",
        "cell_line",
        "exposure",
        "pathway_or_process",
        "cellular_component",
        "gene_set",
        "measured_outcome",
        "other",
    }
)
GENE_MODALITY_ORDER = ("gene", "rna", "protein")
MODALITY_DISPLAY = {"gene": "gene", "rna": "RNA", "protein": "protein"}
UNDIRECTED_CLAIM_DIRECTIONS = {
    "increase": "positive correlation",
    "decrease": "negative correlation",
    "null": "no association",
}
UNDIRECTED_LABEL_FALLBACKS = {
    "an increase": "positive correlation",
    "increase": "positive correlation",
    "a decrease": "negative correlation",
    "decrease": "negative correlation",
    "no change": "no association",
    "null": "no association",
}


def load_node_ids() -> Any:
    """Load `a4b.server.node_ids` without importing `a4b.server` (avoids FastAPI dependency)."""
    mod = sys.modules.get("a4b.server.node_ids")
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parent / "server" / "node_ids.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location("a4b.server.node_ids", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load node_ids helpers from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["a4b.server.node_ids"] = mod
        spec.loader.exec_module(mod)
        return mod
    import a4b.server.node_ids as node_ids_mod

    return node_ids_mod


def safe_https_url(url: Any) -> str | None:
    """Return stripped `https://` URL without whitespace or control characters, else None."""
    if not isinstance(url, str):
        return None
    clean = url.strip()
    if not clean.startswith("https://"):
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        return None
    return clean


def public_site_url(site_url: str | None = None) -> str:
    """Return normalized public `https://` site base URL without a trailing slash."""
    safe = safe_https_url(site_url)
    return safe.rstrip("/") if safe else PUBLIC_SITE_URL


def node_modality_raw(node_id: str) -> str:
    """Extract raw gene/RNA/protein modality from a node ID or perturbation node ID."""
    first, sep, rest = str(node_id).partition(":")
    if not sep:
        return ""
    if first in KNOWN_RAW_NODE_KINDS:
        raw_kind, raw_key = first, rest
    else:
        raw_kind, sep2, raw_key = rest.partition(":")
        if not sep2:
            return ""
    if raw_kind in ("gene", "rna", "protein"):
        return raw_kind
    if raw_kind == "perturbation":
        _, sp, target_part = raw_key.partition(" ")
        if sp and ":" in target_part:
            target_kind = target_part.split(":", 1)[0]
            if target_kind in ("gene", "rna", "protein"):
                return target_kind
    return ""


def node_modality_suffix(node_id: str) -> str:
    """Return `'RNA'` or `'protein'` when a node represents an RNA/protein modality."""
    raw = node_modality_raw(node_id)
    return MODALITY_DISPLAY[raw] if raw in ("rna", "protein") else ""


def claim_direction_text(direction: Any, direction_label: Any, *, directed: bool) -> str:
    """Format claim direction text for directed vs undirected links."""
    lbl = str(direction_label or "")
    if directed:
        return lbl
    raw = str(direction or "").strip()
    if raw in UNDIRECTED_CLAIM_DIRECTIONS:
        return UNDIRECTED_CLAIM_DIRECTIONS[raw]
    return UNDIRECTED_LABEL_FALLBACKS.get(lbl.strip().lower(), lbl)


def shorten(txt: str, limit: int = 24) -> str:
    """Truncate text to `limit` characters, appending `'...'` when shortened."""
    s = str(txt)
    return s if len(s) <= limit else (s[: limit - 3].rstrip() + "...")


def resolve_ctx_label(val: Any, labels: dict[str, str] | None = None) -> str:
    """Resolve a context/entity ID or unresolved marker to its human-readable label."""
    s = str(val or "").strip()
    if not s:
        return ""
    if s.startswith("UNRESOLVED:"):
        raw = s.split(":", 1)[1].strip()
        return f"{raw} (unresolved)" if raw else "(unresolved)"
    if s in COMMON_TAXON_LABELS:
        return COMMON_TAXON_LABELS[s]
    if labels and s in labels:
        return labels[s]
    return s


def format_model_perturbation(item: Any, labels: dict[str, str] | None = None) -> str:
    """Format a model perturbation tuple/list or scalar entry."""
    if isinstance(item, (list, tuple)):
        action = str(item[0] if len(item) > 0 and item[0] is not None else "").replace("_", " ").strip()
        entity = resolve_ctx_label(item[1] if len(item) > 1 else "", labels)
        detail = str(item[2] if len(item) > 2 and item[2] is not None else "").strip()
        head = " ".join(part for part in (entity, action) if part)
        return f"{head} ({detail})" if head and detail else (head or detail)
    return resolve_ctx_label(item, labels)


def format_context_summary(ctx: dict[str, Any], labels: dict[str, str] | None = None) -> str:
    """Format a structured claim/link context dictionary into a `·`-separated summary."""
    parts: list[str] = []
    for key, label in (
        ("disease", "disease"),
        ("anatomy", "anatomy"),
        ("cell_type", "cell type"),
        ("cell_line", "cell line"),
        ("model", ""),
        ("strain_or_population", ""),
        ("taxon", ""),
        ("host_taxon", "host"),
    ):
        val = ctx.get(key)
        if key == "model" and isinstance(val, list) and val:
            formatted = [p for p in (format_model_perturbation(x, labels) for x in val) if p]
            if formatted:
                parts.append(", ".join(formatted))
        elif key == "strain_or_population":
            if isinstance(val, list):
                items = [" ".join(str(x).split()).strip() for x in val if isinstance(x, str) and str(x).strip()]
                if items:
                    parts.append(", ".join(items))
            elif isinstance(val, str) and val.strip():
                parts.append(" ".join(val.split()).strip())
        elif isinstance(val, list) and val:
            items = [p for p in (resolve_ctx_label(x, labels) for x in val) if p]
            if items:
                txt = ", ".join(items)
                parts.append(f"{label}: {txt}" if label else txt)
        elif isinstance(val, str) and val.strip():
            txt = resolve_ctx_label(val, labels)
            if txt:
                parts.append(f"{label}: {txt}" if label else txt)
    return " \u00b7 ".join(parts) if parts else "context: general"


def parse_pipeline_json(val: Any) -> Any:
    """Decode JSON strings emitted by the claim-key pipeline without parsing contributor free text."""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if not s.startswith(("{", "[")):
        return val
    try:
        return json.loads(s)
    except (ValueError, RecursionError):
        return val


def extract_entity_label(obj: Any, labels: dict[str, str] | None = None) -> str:
    """Extract and resolve the primary label from an entity descriptor or nested wrapper."""
    if not isinstance(obj, dict):
        return resolve_ctx_label(obj, labels)
    if "entity" in obj and isinstance(obj["entity"], dict) and not (obj.get("label") or obj.get("id")):
        return extract_entity_label(obj["entity"], labels)
    eid = str(obj.get("id") or "").strip()
    if eid:
        resolved = resolve_ctx_label(eid, labels)
        if resolved != eid or not obj.get("label"):
            return resolved
    return resolve_ctx_label(obj.get("label") or eid or "", labels)


def format_quantity(qty: Any) -> str:
    """Format a structured quantity dict (label, min-max, or value + unit) or scalar."""
    if isinstance(qty, dict):
        if qty.get("label"):
            return str(qty["label"]).strip()
        unit = str(qty.get("unit") or "").strip()
        qmin = qty.get("min")
        qmax = qty.get("max")
        if qmin is not None and qmax is not None:
            return f"{qmin}-{qmax} {unit}".strip()
        val = qty.get("value")
        if val is not None and val != "":
            return f"{val} {unit}".strip()
        return unit
    return str(qty).strip() if qty is not None else ""


def format_time(qty: Any) -> str:
    """Format a time quantity prefixed with `'at '` when non-empty."""
    q = format_quantity(qty)
    return f"at {q}" if q else ""


def format_form(form: Any) -> str:
    """Format molecular form metadata (modifications, isoform, relative_to_total)."""
    if not isinstance(form, dict):
        return str(form).strip() if form is not None else ""
    bits: list[str] = []
    mods = form.get("modifications")
    if isinstance(mods, list):
        for mod in mods:
            if not isinstance(mod, dict):
                continue
            mtype = str(mod.get("type") or "").replace("_", " ").strip()
            res = str(mod.get("residue") or "").strip()
            pos = mod.get("position")
            site = f"{res}{pos}" if res and pos is not None else (res or (str(pos) if pos is not None else ""))
            mtxt = " ".join(x for x in (mtype, site) if x)
            if mtxt:
                bits.append(mtxt)
    iso = str(form.get("isoform") or "").strip()
    if iso:
        bits.append(iso)
    if form.get("relative_to_total"):
        bits.append("relative to total")
    return ", ".join(bits)


def format_entity_details(
    ent: dict[str, Any],
    labels: dict[str, str] | None = None,
    *,
    include_description: bool = True,
) -> list[str]:
    """Collect supplementary entity detail strings (form, taxon, unit, optional description)."""
    bits: list[str] = []
    if ent.get("form"):
        form_txt = format_form(ent["form"])
        if form_txt:
            bits.append(form_txt)
    if ent.get("taxon"):
        taxon_txt = resolve_ctx_label(ent["taxon"], labels)
        if taxon_txt:
            bits.append(taxon_txt)
    if ent.get("unit"):
        unit_txt = str(ent["unit"]).strip()
        if unit_txt:
            bits.append(f"unit: {unit_txt}")
    if include_description and ent.get("description"):
        desc_txt = str(ent["description"]).strip()
        if desc_txt:
            bits.append(desc_txt)
    return bits


def format_participant_label(
    obj: Any,
    labels: dict[str, str] | None = None,
    *,
    include_treatment_action: bool = True,
) -> str:
    """Format a participant or perturbation-action dict into a readable label."""
    if not isinstance(obj, dict):
        return resolve_ctx_label(obj, labels)
    if "action" in obj:
        action = str(obj.get("action") or "").replace("_", " ").strip()
        ent = obj.get("entity")
        ent_lbl = extract_entity_label(ent, labels)
        if action and (include_treatment_action or action != "treatment") and ent_lbl:
            head = f"{action} of {ent_lbl}"
        else:
            head = ent_lbl or action
        extras: list[str] = []
        if obj.get("dose"):
            dose_txt = format_quantity(obj["dose"])
            if dose_txt:
                extras.append(dose_txt)
        if obj.get("time"):
            time_txt = format_time(obj["time"])
            if time_txt:
                extras.append(time_txt)
        if obj.get("detail") is not None and str(obj["detail"]).strip():
            extras.append(str(obj["detail"]).strip())
        if isinstance(ent, dict):
            extras += format_entity_details(ent, labels, include_description=False)
        return f"{head} ({', '.join(extras)})" if head and extras else (head or ", ".join(extras))
    head = extract_entity_label(obj, labels)
    extras = format_entity_details(obj, labels, include_description=False)
    return f"{head} ({', '.join(extras)})" if head and extras else (head or ", ".join(extras))


def flatten_leaves(obj: Any, prefix: str = "") -> list[str]:
    """Flatten nested qualifier structures into sorted `'key: value'` leaf strings."""
    if isinstance(obj, dict):
        out: list[str] = []
        for k in sorted(obj):
            if k in ("node", "description"):
                continue
            out += flatten_leaves(obj[k], str(k) if not prefix else f"{prefix} {k}")
        return out
    if isinstance(obj, list):
        out = []
        for item in obj:
            out += flatten_leaves(item, prefix)
        return out
    if obj is None or obj == "":
        return []
    return [f"{prefix}: {obj}" if prefix else str(obj)]


def format_end_qualifiers(end_obj: Any, labels: dict[str, str] | None = None) -> list[str]:
    """Format qualifiers (dose, time, detail, entity details, extra fields) on one link endpoint."""
    if not isinstance(end_obj, dict):
        return []
    parts: list[str] = []
    if end_obj.get("dose"):
        dose_txt = format_quantity(end_obj["dose"])
        if dose_txt:
            parts.append(dose_txt)
    if end_obj.get("time"):
        time_txt = format_time(end_obj["time"])
        if time_txt:
            parts.append(time_txt)
    if end_obj.get("detail") is not None and str(end_obj["detail"]).strip():
        parts.append(f"detail: {str(end_obj['detail']).strip()}")
    ent_src = end_obj.get("entity") if "action" in end_obj else end_obj
    if isinstance(ent_src, dict):
        parts += format_entity_details(ent_src, labels, include_description=True)
        for k in sorted(ent_src):
            if k in ("node", "id", "kind", "label", "measures", "source", "defined_as", "form", "taxon", "unit", "description"):
                continue
            if ent_src is end_obj and k in ("action", "dose", "time", "detail", "entity"):
                continue
            parts += flatten_leaves(ent_src[k], str(k).replace("_", " "))
    skip_top = {"node", "id", "kind", "label", "entity", "dose", "time", "detail", "action", "form", "taxon", "unit", "description"}
    for k in sorted(end_obj):
        if k not in skip_top:
            parts += flatten_leaves(end_obj[k], str(k).replace("_", " "))
    return parts


def format_comparison_note(
    comp: Any,
    labels: dict[str, str] | None = None,
    *,
    seen_doses: set[str] | None = None,
) -> list[str]:
    """Format comparison metadata (type, dose, time, comparator, adjusted_for)."""
    if not comp:
        return []
    if not isinstance(comp, dict):
        return [str(comp)]
    parts: list[str] = []
    comp_type = str(comp.get("type") or "").strip()
    if comp_type and comp_type != "two_group":
        parts.append(comp_type.replace("_", " "))
    if comp.get("dose"):
        dose_txt = format_quantity(comp["dose"])
        if dose_txt and (not seen_doses or dose_txt not in seen_doses):
            parts.append(dose_txt)
    if comp.get("time"):
        time_txt = format_time(comp["time"])
        if time_txt:
            parts.append(time_txt)
    comparator = comp.get("comparator")
    if isinstance(comparator, dict):
        comp_lbl = format_participant_label(comparator, labels, include_treatment_action=True)
        if comp_lbl:
            parts.append(f"vs. {comp_lbl}")
    elif comparator:
        parts.append(f"vs. {resolve_ctx_label(comparator, labels)}")
    adj = comp.get("adjusted_for")
    if isinstance(adj, list) and adj:
        adj_lbls = [lbl for lbl in (format_participant_label(x, labels, include_treatment_action=True) for x in adj) if lbl]
        if adj_lbls:
            parts.append(f"adjusted for {', '.join(adj_lbls)}")
    return parts


def format_condition_note(cond: Any, labels: dict[str, str] | None = None) -> str:
    """Format a single condition entry (role + entity) for a link variant note."""
    if not isinstance(cond, dict):
        return resolve_ctx_label(cond, labels)
    role = str(cond.get("role") or "").replace("_", " ").strip()
    ent_txt = format_participant_label(cond.get("entity"), labels, include_treatment_action=False)
    return " ".join(b for b in (role, ent_txt) if b)


def format_link_variant_note_from_key(
    raw_key: Any,
    ctx_txt: str,
    labels: dict[str, str] | None = None,
    *,
    strict_key: bool = False,
) -> str:
    """Format variant context/dose/comparator note from a precomputed context summary and link key."""
    parts: list[str] = [ctx_txt if ctx_txt != "context: general" else "no cell line, anatomy or model recorded"]
    if strict_key:
        parsed_key = json.loads(raw_key) if isinstance(raw_key, str) else raw_key
        end_list = parsed_key[1]
        comp = parsed_key[3]
        cond_list = parsed_key[4]
    else:
        parsed_key = parse_pipeline_json(raw_key)
        if not (isinstance(parsed_key, list) and len(parsed_key) >= 5):
            return shorten(" \u00b7 ".join(parts), 600)
        end_list = parsed_key[1] if isinstance(parsed_key[1], list) else []
        comp = parsed_key[3]
        cond_list = parsed_key[4] if isinstance(parsed_key[4], list) else []

    end_objs = [parse_pipeline_json(end) for end in end_list]
    seen_doses: set[str] = set()
    for end_obj in end_objs:
        if isinstance(end_obj, dict) and end_obj.get("dose"):
            dose_txt = format_quantity(end_obj["dose"])
            if dose_txt:
                seen_doses.add(dose_txt)
        parts += format_end_qualifiers(end_obj, labels=labels)
    if isinstance(comp, dict) and isinstance(comp.get("adjusted_for"), list):
        comp = {**comp, "adjusted_for": [parse_pipeline_json(x) for x in comp["adjusted_for"]]}
    parts += format_comparison_note(comp, labels=labels, seen_doses=seen_doses)
    for raw_cond in cond_list:
        cond_txt = format_condition_note(parse_pipeline_json(raw_cond), labels=labels)
        if cond_txt:
            parts.append(cond_txt)
    return shorten(" \u00b7 ".join(parts), 600)


def link_variant_note(lk: dict[str, Any], labels: dict[str, str] | None = None) -> str:
    """What sets a link apart from others between the same two things: context, end qualifiers, comparison, conditions."""
    ctx_txt = format_context_summary(lk["context"], labels=labels)
    return format_link_variant_note_from_key(lk["key"], ctx_txt, labels, strict_key=True)
