"""Pure-Python claim identity, equivalence, within-entry duplicate detection, and blind-pass keys."""

from __future__ import annotations

import cmath
import collections
from collections.abc import Mapping, Sequence
import decimal
import json
import math
import numbers
from pathlib import Path
import re
from typing import Any
import unicodedata
import weakref

from a4b.map_postprocess import (
    _canonicalize_node_key,
    build_id_aliases,
    is_blocklisted_or_short,
    load_map_aliases,
)
from a4b.normaliser import context_signature, predicate_family
from a4b.registry import Registry
from a4b.schema_v02 import (
    GENE_KINDS,
    REGISTRY_TYPE_BY_KIND,
    _identity,
    _is_placeholder_value,
    _normalise_comparison_for_key,
    _normalise_conditions_for_key,
    association_key,
    fixed_list,
    is_method_performance_claim,
    label_modification_cue,
)

_DATASET_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_DEPOSITED_ACCESSION_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"GS[EM]\d+|GDS\d+|GPL\d+|PRJ[NED][A-Z]\d+|[ESD]R[APRSX]\d+|SAM[NED][A-Z]?\d+|"
    r"E-[A-Z]{3,8}-\d+|S-[A-Z]{2,10}\d+|PXD\d+|MSV\d+|MTBLS\d+|phs\d+|EGA[DSC]\d+|"
    r"TCGA-[A-Z0-9-]+|CRA\d+|CNP\d+|OMIX\d+"
    r")(?![A-Za-z0-9_])",
    flags=re.IGNORECASE,
)
_UNICODE_ASCII_FOLD_CHARS = ("\u0130", "\u0131", "\u017f", "\u212a")


def _dataset_id_pattern(dataset_id: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(dataset_id)}(?![A-Za-z0-9_])", flags=re.IGNORECASE)


def dataset_ids_seen(entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    """For each entry read by a4b.normaliser.read_entry, by paper_id: the dataset IDs named by an experiment of any of
    the entries that appear anywhere in this entry's experiments file or claims, in any letter case."""
    named = {d["dataset_id"] for e in entries for x in e["experiments"] for d in x.get("datasets") or []
             if d.get("dataset_id")}
    for e in entries:
        for x in e["experiments"]:
            da = x.get("data_availability")
            if isinstance(da, Mapping) and da.get("kind") == "deposited_accession":
                acc = da.get("accession_or_file")
                if isinstance(acc, str) and acc:
                    named.update(m.group(0) for m in _DEPOSITED_ACCESSION_RE.finditer(acc))
    if not named:
        return {e["paper_id"]: [] for e in entries}

    simple_by_token: dict[str, list[str]] = {}
    compounds: list[tuple[str, list[str], re.Pattern[str]]] = []
    compound_tok_freq: dict[str, int] = {}
    always_check: list[tuple[str, re.Pattern[str]]] = []

    for d in named:
        if d.isascii():
            tokens = [m.group(0).lower() for m in _DATASET_WORD_RE.finditer(d)]
            if len(tokens) == 1 and len(tokens[0]) == len(d):
                simple_by_token.setdefault(tokens[0], []).append(d)
                continue
            if tokens:
                compounds.append((d, tokens, _dataset_id_pattern(d)))
                for tok in set(tokens):
                    compound_tok_freq[tok] = compound_tok_freq.get(tok, 0) + 1
                continue
        always_check.append((d, _dataset_id_pattern(d)))

    compound_by_anchor: dict[str, list[tuple[str, frozenset[str], re.Pattern[str]]]] = {}
    for d, tokens, pat in compounds:
        anchor = min(tokens, key=lambda t: (compound_tok_freq[t], -len(t)))
        compound_by_anchor.setdefault(anchor, []).append((d, frozenset(tokens), pat))

    legacy_patterns: list[tuple[str, re.Pattern[str]]] | None = None
    seen = {}
    for e in entries:
        text = json.dumps([e["models"], e["contexts"], e["experiments"], [c["stored"] for c in e["claims"]]],
                          ensure_ascii=False)
        if not text.isascii() and any(ch in text for ch in _UNICODE_ASCII_FOLD_CHARS):
            if legacy_patterns is None:
                legacy_patterns = [(d, _dataset_id_pattern(d)) for d in named]
            seen[e["paper_id"]] = sorted(d for d, pat in legacy_patterns if pat.search(text))
            continue

        text_tokens = {m.group(0).lower() for m in _DATASET_WORD_RE.finditer(text)}
        matched: list[str] = []
        for tok in text_tokens:
            if tok in simple_by_token:
                matched.extend(simple_by_token[tok])
            if tok in compound_by_anchor:
                for d, req_tokens, pat in compound_by_anchor[tok]:
                    if req_tokens <= text_tokens and pat.search(text):
                        matched.append(d)
        for d, pat in always_check:
            if pat.search(text):
                matched.append(d)
        seen[e["paper_id"]] = sorted(matched)
    return seen


CLAIM_NODE_KINDS = {
    "gene": "gene",
    "rna": "gene",
    "protein": "gene",
    "disease": "disease",
    "cell_type": "cell_type",
    "anatomy": "tissue",
    "measured_outcome": "measured_outcome",
    "gene_set": "gene_set",
    "chemical": "drug_or_perturbation",
}
CLAIM_OPTIONAL_ID_KINDS = ("pathway_or_process", "measured_outcome")
CLAIM_STRICT_ID_KINDS = tuple(k for k in (*REGISTRY_TYPE_BY_KIND, "gene_set") if k not in CLAIM_OPTIONAL_ID_KINDS)
CLAIM_ID_KINDS = CLAIM_STRICT_ID_KINDS
CLAIM_NODE_KIND_LABELS = {
    "gene": "gene",
    "disease": "disease",
    "cell_type": "cell type",
    "tissue": "tissue",
    "measured_outcome": "measured outcome",
    "gene_set": "gene set",
    "drug_or_perturbation": "drug or perturbation",
    "other": "other",
}

CLAIM_EQUIVALENCE_JOBS = ("replication", "within_entry", "blind_pass", "exploration")
_GENE_LABEL_CACHE: "weakref.WeakKeyDictionary[Any, dict[tuple[str, str | None], tuple[str, ...]]]" = (
    weakref.WeakKeyDictionary()
)
_BLIND_STRIP_FIELDS = frozenset({"detail", "description", "dose", "time", "unit", "taxon"})


def _fold_claim_label(text: str) -> str:
    return " ".join(text.split()).casefold()


def _collect_participant_ids(participant: dict[str, Any], out: set[str]) -> None:
    if "action" in participant:
        if isinstance(participant.get("entity"), dict):
            _collect_participant_ids(participant["entity"], out)
        return
    pid = participant.get("id")
    if isinstance(pid, str) and pid:
        out.add(pid)
    if isinstance(participant.get("measures"), dict):
        _collect_participant_ids(participant["measures"], out)


def _is_unresolved_id(val: Any) -> bool:
    return _is_placeholder_value(val) or (isinstance(val, str) and val.strip().startswith("PENDING:"))


def _validate_equivalence_job(
    job: str,
    *,
    use_aliases: bool = False,
    unify_gene_modalities: bool = False,
) -> str:
    if job not in CLAIM_EQUIVALENCE_JOBS:
        raise ValueError(
            f"unknown claim equivalence job {job!r}; expected one of {', '.join(CLAIM_EQUIVALENCE_JOBS)}"
        )
    if unify_gene_modalities and job != "exploration":
        raise ValueError(
            f"unify_gene_modalities=True is allowed only for job='exploration', not job={job!r}"
        )
    if use_aliases and job not in ("within_entry", "exploration"):
        raise ValueError(
            f"use_aliases=True is allowed only for job='within_entry' or job='exploration', not job={job!r}"
        )
    return job


def _resolve_gene_label_ids(reg: Registry | None, label: Any, taxon: str | None) -> tuple[str, ...]:
    """Resolve a label-only gene/RNA/protein string against `reg` exact name/synonym ranks, scoped by `taxon`."""
    if reg is None or not isinstance(label, str):
        return ()
    clean = label.strip()
    if clean.startswith("UNRESOLVED:"):
        clean = clean[len("UNRESOLVED:"):].strip()
    if not clean:
        return ()
    q = clean.lower()

    resolved_taxon = taxon
    if resolved_taxon is not None:
        alias = reg.get(resolved_taxon)
        if alias and alias.get("alias_of"):
            resolved_taxon = alias["alias_of"]

    cache: dict[tuple[str, str | None], tuple[str, ...]] | None
    try:
        cache = _GENE_LABEL_CACHE.get(reg)
        if cache is None:
            cache = {}
            _GENE_LABEL_CACHE[reg] = cache
    except TypeError:
        cache = None

    ckey = (q, resolved_taxon)
    if cache is not None and ckey in cache:
        return cache[ckey]

    by_rank: dict[int, set[str]] = {0: set(), 1: set(), 2: set()}
    label_conflicts = getattr(reg, "_label_conflicts", set())
    for term in getattr(reg, "_seed", {}).values():
        if term.get("type") != "gene":
            continue
        if resolved_taxon and term.get("taxon") and term["taxon"] != resolved_taxon:
            continue
        if term["name"].lower() == q:
            by_rank[0].add(str(term["id"]))
        elif any(s.lower() == q for s in term.get("synonyms", ())):
            by_rank[1].add(str(term["id"]))

    db = getattr(reg, "_db", None)
    if db is not None:
        taxon_sql = " AND (t.taxon IS NULL OR t.taxon = ?)" if resolved_taxon else ""
        params: list[Any] = [q, *([resolved_taxon] if resolved_taxon else [])]
        for tid, rank in db.execute(
            f"SELECT DISTINCT t.id, k.rank FROM keys k JOIN terms t ON t.seq = k.seq "
            f"WHERE k.key = ? AND k.rank IN (0, 1, 2) AND t.type = 'gene'{taxon_sql}",
            params,
        ):
            if tid in label_conflicts:
                continue
            by_rank[int(rank)].add(str(tid))

    hits: tuple[str, ...] = ()
    for rank in (0, 1, 2):
        if by_rank[rank]:
            hits = tuple(sorted(by_rank[rank]))
            break
    if cache is not None:
        cache[ckey] = hits
    return hits


def claim_thing(
    reg: Registry | None,
    participant: dict[str, Any],
    *,
    id_aliases: dict[str, str] | None = None,
    surface_aliases: dict[tuple[str, str], str] | None = None,
    use_aliases: bool = False,
    unify_gene_modalities: bool = False,
    resolve_gene_labels: bool = False,
    taxon: str | None = None,
    casefold_ids: bool = False,
) -> tuple[str, str, str, bool, bool]:
    """Return `(kind, key, label, has_registry_id, scoped_to_paper)` for one claim participant.

    When `reg` is `None`, IDs cannot be verified against the registry and stay paper-scoped unless
    `casefold_ids=True` (used by same-paper `blind_pass` comparisons). Short (`<= 4`-char) and
    blocklisted label-only terms are always scoped to their paper.
    """
    if "action" in participant:
        kind, key, label, has_id, per_paper = claim_thing(
            reg,
            participant["entity"],
            id_aliases=id_aliases,
            surface_aliases=surface_aliases,
            use_aliases=use_aliases,
            unify_gene_modalities=unify_gene_modalities,
            resolve_gene_labels=resolve_gene_labels,
            taxon=taxon,
            casefold_ids=casefold_ids,
        )
        raw_action = participant["action"]
        action = _fold_claim_label(raw_action) if casefold_ids else raw_action
        return "perturbation", f"{action} {kind}:{key}", f"{action} of {label}", has_id, per_paper

    kind = participant["kind"]
    raw_id = participant.get("id")
    resolved_id = id_aliases.get(raw_id, raw_id) if (use_aliases and raw_id and id_aliases) else raw_id

    if reg is not None and resolved_id and not _is_unresolved_id(resolved_id):
        term = reg.get(resolved_id)
        if term is not None:
            eff_kind = "gene" if (unify_gene_modalities and kind in GENE_KINDS) else kind
            key_out = resolved_id.casefold() if casefold_ids else resolved_id
            return eff_kind, key_out, term["name"], True, False

    if casefold_ids and resolved_id and not _is_unresolved_id(resolved_id):
        eff_kind = "gene" if (unify_gene_modalities and kind in GENE_KINDS) else kind
        return eff_kind, resolved_id.casefold(), participant.get("label") or resolved_id, True, False

    label = participant["label"]
    if resolve_gene_labels and kind in GENE_KINDS and reg is not None and (not raw_id or _is_unresolved_id(raw_id)):
        ent_taxon = participant.get("taxon") or taxon
        hits = _resolve_gene_label_ids(reg, label, ent_taxon)
        if len(hits) == 1:
            hit_id = hits[0]
            hit_term = reg.get(hit_id)
            eff_kind = "gene" if (unify_gene_modalities and kind in GENE_KINDS) else kind
            return eff_kind, hit_id, hit_term["name"] if hit_term else label, True, False

    if kind == "gene_set" and participant.get("source") and raw_id and not _is_unresolved_id(raw_id):
        return kind, f"{participant['source']}:{raw_id}", label, False, False

    key = raw_id or _fold_claim_label(label)
    if participant.get("defined_as"):
        key = f"{key} defined as {_fold_claim_label(participant['defined_as'])}"
    per_paper = kind in CLAIM_STRICT_ID_KINDS or kind == "other" or (kind in CLAIM_OPTIONAL_ID_KINDS and bool(raw_id))
    if participant.get("measures"):
        _, measured_key, measured_label, _, measured_per_paper = claim_thing(
            reg,
            participant["measures"],
            id_aliases=id_aliases,
            surface_aliases=surface_aliases,
            use_aliases=use_aliases,
            unify_gene_modalities=unify_gene_modalities,
            resolve_gene_labels=resolve_gene_labels,
            taxon=taxon,
            casefold_ids=casefold_ids,
        )
        key, label = f"{key} of {measured_key}", f"{label} of {measured_label}"
        per_paper = per_paper or measured_per_paper

    if not per_paper and is_blocklisted_or_short(label):
        per_paper = True

    if use_aliases and not per_paper and not is_blocklisted_or_short(label):
        canon = _canonicalize_node_key(key, kind, surface_aliases or {})
        if canon:
            key = canon
    return kind, key, label, False, per_paper


def claim_node(
    reg: Registry | None,
    participant: dict[str, Any],
    paper_id: str | None,
    *,
    id_aliases: dict[str, str] | None = None,
    surface_aliases: dict[tuple[str, str], str] | None = None,
    use_aliases: bool = False,
    unify_gene_modalities: bool = False,
    resolve_gene_labels: bool = False,
    taxon: str | None = None,
    casefold_ids: bool = False,
) -> dict[str, Any]:
    """Canonical map node descriptor for a claim participant, scoping unresolved ID_KINDS and `other` per paper."""
    kind, key, label, has_id, per_paper = claim_thing(
        reg,
        participant,
        id_aliases=id_aliases,
        surface_aliases=surface_aliases,
        use_aliases=use_aliases,
        unify_gene_modalities=unify_gene_modalities,
        resolve_gene_labels=resolve_gene_labels,
        taxon=taxon,
        casefold_ids=casefold_ids,
    )
    node_kind = "drug_or_perturbation" if kind == "perturbation" else CLAIM_NODE_KINDS.get(kind, "other")
    prefix = f"{paper_id}:" if (per_paper and paper_id) else ""
    return {
        "id": f"{prefix}{kind}:{key}",
        "kind": node_kind,
        "kind_label": CLAIM_NODE_KIND_LABELS[node_kind] if node_kind != "other" else kind.replace("_", " "),
        "key": key,
        "label": label,
        "has_registry_id": has_id,
    }


def _attach_label_form_cue(ent: dict[str, Any], rest: dict[str, Any]) -> None:
    if (
        ent.get("kind") in GENE_KINDS
        and ent.get("form") is None
        and label_modification_cue(ent.get("label")) is not None
    ):
        rest["form"] = {"inferred_from_label": _fold_claim_label(ent["label"])}


def _suppress_own_name_label_cue(
    ent: dict[str, Any],
    rest: dict[str, Any],
    *,
    reg: Registry | None,
    id_aliases: dict[str, str] | None = None,
    use_aliases: bool = False,
    resolved_term: dict[str, Any] | None = None,
) -> None:
    if not isinstance(rest.get("form"), dict) or "inferred_from_label" not in rest["form"]:
        return
    term = resolved_term
    if term is None and reg is not None:
        raw_id = ent.get("id")
        rid = id_aliases.get(raw_id, raw_id) if (use_aliases and raw_id and id_aliases) else raw_id
        if isinstance(rid, str) and rid and not _is_unresolved_id(rid):
            term = reg.get(rid)
    if term is not None and label_modification_cue(ent.get("label"), term=term) is None:
        rest.pop("form", None)


def _canonicalize_form(form: Any) -> Any:
    if not isinstance(form, dict):
        return form
    out = dict(form)
    if isinstance(out.get("isoform"), str):
        out["isoform"] = _fold_claim_label(out["isoform"])
    mods = out.get("modifications")
    if isinstance(mods, list):
        norm_mods: list[Any] = []
        for mod in mods:
            if isinstance(mod, dict):
                nm = dict(mod)
                if isinstance(nm.get("type"), str):
                    nm["type"] = _fold_claim_label(nm["type"])
                if isinstance(nm.get("residue"), str):
                    nm["residue"] = _fold_claim_label(nm["residue"])
                norm_mods.append(nm)
            else:
                norm_mods.append(mod)
        norm_mods.sort(
            key=lambda m: (
                (
                    str(m.get("type", "")),
                    str(m.get("residue", "")),
                    int(m["position"]) if isinstance(m.get("position"), int) else -1,
                    json.dumps(m, sort_keys=True),
                )
                if isinstance(m, dict)
                else ("", "", -1, json.dumps(m, sort_keys=True))
            )
        )
        out["modifications"] = norm_mods
    return out


def claim_end(
    participant: dict[str, Any],
    node_id: str,
    *,
    reg: Registry | None = None,
    id_aliases: dict[str, str] | None = None,
    use_aliases: bool = False,
    resolved_term: dict[str, Any] | None = None,
    preserve_label_form_cue: bool = True,
    strip_non_form_qualifiers: bool = False,
) -> str:
    """One end of a claim as a link compares it: its node, plus form, unit on a measured outcome, dose, action, detail."""
    of_the_thing = ("kind", "label", "id", "measures", "source", "defined_as")
    extra_drop = _BLIND_STRIP_FIELDS if strip_non_form_qualifiers else ()
    if "action" in participant:
        rest = {k: v for k, v in participant.items() if k != "entity" and k not in extra_drop}
        ent = participant["entity"]
        drop = (*of_the_thing, "unit", *extra_drop) if ent.get("kind") == "phenotype" else (*of_the_thing, *extra_drop)
        ent_rest = {k: v for k, v in ent.items() if k not in drop}
        if preserve_label_form_cue:
            _attach_label_form_cue(ent, ent_rest)
        if preserve_label_form_cue:
            _suppress_own_name_label_cue(
                ent, ent_rest, reg=reg, id_aliases=id_aliases, use_aliases=use_aliases, resolved_term=resolved_term
            )
        if ent_rest.get("form") is not None:
            ent_rest["form"] = _canonicalize_form(ent_rest["form"])
        rest["entity"] = ent_rest
    else:
        drop = (*of_the_thing, "unit", *extra_drop) if participant.get("kind") == "phenotype" else (*of_the_thing, *extra_drop)
        rest = {k: v for k, v in participant.items() if k not in drop}
        if preserve_label_form_cue:
            _attach_label_form_cue(participant, rest)
            _suppress_own_name_label_cue(
                participant, rest, reg=reg, id_aliases=id_aliases, use_aliases=use_aliases, resolved_term=resolved_term
            )
        if rest.get("form") is not None:
            rest["form"] = _canonicalize_form(rest["form"])
    return json.dumps({**rest, "node": node_id}, sort_keys=True)


def _is_missing_scalar(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, (str, bytes, bool, int, list, dict, tuple, set)):
        return False
    if isinstance(val, float):
        return math.isnan(val)
    if isinstance(val, complex):
        return cmath.isnan(val)
    if isinstance(val, decimal.Decimal):
        return val.is_nan()
    val_type = type(val)
    if val_type.__module__ == "numpy" and val_type.__name__ in ("datetime64", "timedelta64"):
        return str(val) == "NaT"
    if isinstance(val, numbers.Real):
        return math.isnan(float(val))
    return type(val).__name__ in ("NAType", "NaTType")


def _json_equal(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def claim_pair_independence(
    paper_id_a: str | None,
    dataset_ids_a: list[str] | None,
    named_dataset_ids_a: list[str],
    entry_dataset_ids_a: list[str],
    paper_id_b: str | None,
    dataset_ids_b: list[str] | None,
    named_dataset_ids_b: list[str],
    entry_dataset_ids_b: list[str],
) -> dict[str, Any]:
    """Evaluate cross-paper dataset independence under the claims-map rules (`different_datasets`, `different_paper_ids`)."""
    if _is_missing_scalar(paper_id_a) or _is_missing_scalar(paper_id_b):
        return {
            "same_paper": False,
            "independent": False,
            "rule": None,
            "reason": "missing_paper_id",
            "shared_datasets": [],
        }
    if paper_id_a == paper_id_b:
        return {
            "same_paper": True,
            "independent": False,
            "rule": None,
            "reason": "same_paper",
            "shared_datasets": [],
        }

    data_cf_a = {d.casefold() for d in named_dataset_ids_a}
    data_cf_b = {d.casefold() for d in named_dataset_ids_b}
    seen_a = {d.casefold() for d in entry_dataset_ids_a}
    seen_b = {d.casefold() for d in entry_dataset_ids_b}

    shared_direct = sorted(data_cf_a & data_cf_b)
    if shared_direct:
        return {
            "same_paper": False,
            "independent": False,
            "rule": None,
            "reason": "same_dataset",
            "shared_datasets": shared_direct,
        }
    if not _is_missing_scalar(dataset_ids_a) and not _is_missing_scalar(dataset_ids_b):
        return {
            "same_paper": False,
            "independent": True,
            "rule": "different_datasets",
            "reason": "different_datasets",
            "shared_datasets": [],
        }
    shared_entry_both = (seen_a & seen_b) if (_is_missing_scalar(dataset_ids_a) and _is_missing_scalar(dataset_ids_b)) else set()
    shared_entry = sorted((seen_b & data_cf_a) | (seen_a & data_cf_b) | shared_entry_both)
    if shared_entry:
        return {
            "same_paper": False,
            "independent": False,
            "rule": None,
            "reason": "same_dataset",
            "shared_datasets": shared_entry,
        }
    rule = "different_datasets" if (named_dataset_ids_a or named_dataset_ids_b) else "different_paper_ids"
    return {
        "same_paper": False,
        "independent": True,
        "rule": rule,
        "reason": rule,
        "shared_datasets": [],
    }


def _parse_json_maybe(val: Any) -> Any:
    if _is_missing_scalar(val):
        return None
    if isinstance(val, str):
        return json.loads(val)
    return val


def _coerce_dataset_list(val: Any, field: str, *, default: list[str] | None = None) -> list[str] | None:
    parsed = _parse_json_maybe(val)
    if parsed is None:
        return default
    if not isinstance(parsed, list):
        raise TypeError(f"{field} must be a list, JSON list string, or None; got {type(parsed).__name__}")
    return parsed


def _dataset_fields_from_entry(entry: dict[str, Any], normal: dict[str, Any], seen: list[str]) -> tuple[list[str] | None, list[str], list[str]]:
    used = {x["experiment_id"]: [d.get("dataset_id") for d in x.get("datasets") or []] for x in entry["experiments"]}
    behind = [used[eid] for eid in normal["backed_by"]]
    dataset_ids = sorted({i for ids in behind for i in ids}) if all(ids and all(ids) for ids in behind) else None
    named_dataset_ids = sorted({i for ids in behind for i in ids if i})
    return dataset_ids, named_dataset_ids, seen


def _coerce_claim_record(
    claim: dict[str, Any],
    *,
    repo_root: Path | None,
    entry: dict[str, Any] | None,
    seen_datasets: list[str] | None,
    context: dict[str, Any] | None,
    model: dict[str, Any] | None,
    paper_id: str | None,
    require_direction: bool = True,
    ignore_comparison_for_family: bool = False,
) -> dict[str, Any]:
    if is_method_performance_claim(claim) or (
        isinstance(claim.get("stored"), dict) and is_method_performance_claim(claim["stored"])
    ):
        raise ValueError("method_performance claims are excluded from biological claim equivalence")

    context_id: str | None = None
    if "claim_key" in claim and "subject_json" in claim and "object_json" in claim:
        family, _, sig_str, comp_norm, conds_norm = json.loads(claim["claim_key"])
        subject = json.loads(claim["subject_json"])
        obj = json.loads(claim["object_json"])
        predicate = claim["predicate"]
        if ignore_comparison_for_family:
            family = predicate_family({"predicate": _fold_claim_label(predicate)}, repo_root)
        direction = claim["direction"]
        raw_ct = claim.get("claim_type")
        claim_type = None if _is_missing_scalar(raw_ct) else raw_ct
        raw_pid = paper_id if not _is_missing_scalar(paper_id) else claim.get("paper_id")
        pid = None if _is_missing_scalar(raw_pid) else raw_pid
        ds_ids = _coerce_dataset_list(claim.get("dataset_ids"), "dataset_ids", default=None)
        named_ds = _coerce_dataset_list(claim.get("named_dataset_ids"), "named_dataset_ids", default=[])
        entry_ds = _coerce_dataset_list(claim.get("entry_dataset_ids"), "entry_dataset_ids", default=[])
    else:
        normal = claim["normal"] if ("normal" in claim and "key" in claim) else claim
        req_fields = ("subject", "predicate", "object", "direction") if require_direction else ("subject", "predicate", "object")
        for req in req_fields:
            if req not in normal:
                raise ValueError(f"claim is missing required field {req!r}")
        subject = normal["subject"]
        obj = normal["object"]
        predicate = normal["predicate"]
        direction = normal.get("direction") or ""
        raw_ct = normal.get("claim_type")
        claim_type = None if _is_missing_scalar(raw_ct) else raw_ct
        raw_cid = normal.get("context_id")
        if _is_missing_scalar(raw_cid) and isinstance(context, dict):
            raw_cid = context.get("context_id")
        context_id = None if _is_missing_scalar(raw_cid) else str(raw_cid)
        raw_pid = paper_id if not _is_missing_scalar(paper_id) else (
            entry["paper_id"] if entry is not None else claim.get("paper_id")
        )
        pid = None if _is_missing_scalar(raw_pid) else raw_pid
        key_str = claim.get("key") or claim.get("claim_key")
        if key_str is not None:
            family, _, sig_str, comp_norm, conds_norm = json.loads(key_str)
            if ignore_comparison_for_family:
                family = predicate_family({"predicate": _fold_claim_label(predicate)}, repo_root)
        else:
            family_input = {"predicate": _fold_claim_label(predicate)} if ignore_comparison_for_family else normal
            family = predicate_family(family_input, repo_root)
            comp_norm = _normalise_comparison_for_key(normal.get("comparison"))
            conds_norm = _normalise_conditions_for_key(normal.get("conditions", []))
            if context is not None:
                if "disease" in context and "model_system" not in context:
                    sig_str = json.dumps(context, sort_keys=True)
                else:
                    sig_str = context_signature(context, model)
            elif entry is not None:
                ctx = entry["contexts"][normal["context_id"]]
                mdl = entry["models"].get(ctx.get("model_id"))
                sig_str = context_signature(ctx, mdl)
            elif "context_signature" in claim:
                cs = claim["context_signature"]
                sig_str = cs if isinstance(cs, str) else json.dumps(cs, sort_keys=True)
            else:
                sig_str = str(normal.get("context_id") or "")

        if entry is not None:
            ds_ids, named_ds, entry_ds = _dataset_fields_from_entry(entry, normal, seen_datasets or [])
        else:
            ds_ids = _coerce_dataset_list(claim.get("dataset_ids"), "dataset_ids", default=None)
            named_ds = _coerce_dataset_list(claim.get("named_dataset_ids"), "named_dataset_ids", default=None)
            if named_ds is None:
                named_ds = list(ds_ids) if ds_ids is not None else []
            entry_ds = _coerce_dataset_list(claim.get("entry_dataset_ids"), "entry_dataset_ids", default=[])

    try:
        sig_obj = json.loads(sig_str)
        if not isinstance(sig_obj, dict):
            sig_obj = {"context_id": sig_str}
    except (ValueError, TypeError):
        sig_obj = {"context_id": sig_str}

    return {
        "paper_id": pid,
        "subject": subject,
        "object": obj,
        "predicate": predicate,
        "family": family,
        "direction": direction,
        "claim_type": claim_type,
        "context_id": context_id,
        "sig_str": sig_str,
        "sig_obj": sig_obj,
        "comparison": comp_norm,
        "conditions": conds_norm,
        "dataset_ids": ds_ids,
        "named_dataset_ids": list(named_ds),
        "entry_dataset_ids": list(entry_ds),
    }


def _resolve_end(
    reg: Registry | None,
    participant: dict[str, Any],
    paper_id: str | None,
    *,
    id_aliases: dict[str, str] | None,
    surface_aliases: dict[tuple[str, str], str] | None,
    use_aliases: bool,
    unify_gene_modalities: bool,
    resolve_gene_labels: bool = False,
    taxon: str | None = None,
    casefold_ids: bool = False,
    preserve_label_form_cue: bool = True,
    strip_non_form_qualifiers: bool = False,
) -> dict[str, Any]:
    kind, key, label, has_id, per_paper = claim_thing(
        reg,
        participant,
        id_aliases=id_aliases,
        surface_aliases=surface_aliases,
        use_aliases=use_aliases,
        unify_gene_modalities=unify_gene_modalities,
        resolve_gene_labels=resolve_gene_labels,
        taxon=taxon,
        casefold_ids=casefold_ids,
    )
    resolved_term = None
    if reg is not None and has_id and not casefold_ids:
        ent_id = key.split(":", 1)[1] if ("action" in participant and ":" in key) else key
        resolved_term = reg.get(ent_id)
    prefix = f"{paper_id}:" if (per_paper and paper_id) else ""
    node_id = f"{prefix}{kind}:{key}"
    unscoped_node_id = f"{kind}:{key}"
    return {
        "node_id": node_id,
        "unscoped_node_id": unscoped_node_id,
        "end_key": claim_end(
            participant,
            node_id,
            reg=reg,
            id_aliases=id_aliases,
            use_aliases=use_aliases,
            resolved_term=resolved_term,
            preserve_label_form_cue=preserve_label_form_cue,
            strip_non_form_qualifiers=strip_non_form_qualifiers,
        ),
        "unscoped_end_key": claim_end(
            participant,
            unscoped_node_id,
            reg=reg,
            id_aliases=id_aliases,
            use_aliases=use_aliases,
            resolved_term=resolved_term,
            preserve_label_form_cue=preserve_label_form_cue,
            strip_non_form_qualifiers=strip_non_form_qualifiers,
        ),
        "per_paper": per_paper,
        "has_registry_id": has_id,
        "kind": kind,
        "key": key,
        "label": label,
    }


def claim_link_key(
    family: str,
    sa: dict[str, Any],
    oa: dict[str, Any],
    sig_str: str,
    comparison: Any,
    conditions: list[str],
    *,
    association_preds: set[str] | frozenset[str],
) -> tuple[str, list[str]]:
    """Build the canonical link key and ordered `[source_node_id, target_node_id]` for a claim."""
    is_assoc = family in association_preds
    ends = (
        [e for _, e in sorted([(sa["node_id"], sa["end_key"]), (oa["node_id"], oa["end_key"])])]
        if is_assoc
        else [sa["end_key"], oa["end_key"]]
    )
    nids = (
        [nid for nid, _ in sorted([(sa["node_id"], sa["end_key"]), (oa["node_id"], oa["end_key"])])]
        if is_assoc
        else [sa["node_id"], oa["node_id"]]
    )
    return json.dumps([family, ends, sig_str, comparison, conditions], sort_keys=True), nids


def blind_pass_finding_key(
    claim: dict[str, Any],
    *,
    repo_root: Path | None = None,
    reg: Registry | None = None,
) -> str:
    """Canonical finding key for the blind second-pass reader scoring job (`job='blind_pass'`).

    Derives the predicate family from the predicate alone (ignoring `comparison`, `context_id`,
    and `conditions`), preserves participant `kind` and structured `form`, casefolds IDs, and
    strips free-text (`detail`, `description`) and quantitative/context qualifiers (`dose`,
    `time`, `unit`, `taxon`) as well as surface label modification cues.
    """
    association_preds = set(fixed_list("association_predicates", repo_root))
    pred_norm = _fold_claim_label(claim["predicate"])
    family = predicate_family({"predicate": pred_norm}, repo_root)
    kw = {
        "id_aliases": None,
        "surface_aliases": None,
        "use_aliases": False,
        "unify_gene_modalities": False,
        "casefold_ids": True,
        "preserve_label_form_cue": False,
        "strip_non_form_qualifiers": True,
    }
    sa = _resolve_end(reg, claim["subject"], None, **kw)
    oa = _resolve_end(reg, claim["object"], None, **kw)
    key, _ = claim_link_key(
        family,
        sa,
        oa,
        "",
        None,
        [],
        association_preds=association_preds,
    )
    return key


def _participant_label(participant: dict[str, Any]) -> str | None:
    ent = participant.get("entity") if "action" in participant else participant
    if not isinstance(ent, dict):
        return None
    if isinstance(ent.get("measures"), dict):
        ent = ent["measures"]
    lbl = ent.get("label")
    return str(lbl) if isinstance(lbl, str) else None


def _within_entry_resolution_notes(
    reg: Registry | None,
    participant: dict[str, Any],
    end: dict[str, Any],
    paper_id: str | None,
) -> list[str]:
    strict = _resolve_end(
        reg,
        participant,
        paper_id,
        id_aliases=None,
        surface_aliases=None,
        use_aliases=False,
        unify_gene_modalities=False,
    )
    if end["node_id"] == strict["node_id"]:
        return []
    if end["has_registry_id"] and not strict["has_registry_id"]:
        orig = _participant_label(participant) or strict["label"]
        return [f"label {orig!r} resolved to {end['label']} ({end['key']})"]
    return []


def _resolve_within_entry_endpoints(
    reg: Registry | None,
    subject: dict[str, Any],
    obj: dict[str, Any],
    paper_id: str | None,
    *,
    id_aliases: dict[str, str] | None,
    surface_aliases: dict[tuple[str, str], str] | None,
    taxon: str | None,
    unify_gene_modalities: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    kw = {
        "id_aliases": id_aliases,
        "surface_aliases": surface_aliases,
        "use_aliases": True,
        "unify_gene_modalities": unify_gene_modalities,
        "resolve_gene_labels": reg is not None,
        "taxon": taxon,
    }
    return (
        _resolve_end(reg, subject, paper_id, **kw),
        _resolve_end(reg, obj, paper_id, **kw),
    )


def within_entry_possible_duplicates(
    entry: dict[str, Any],
    reg: Registry | None,
    *,
    repo_root: Path | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """Identify possible duplicate biological claims within one entry using `job='within_entry'` label resolution.

    Groups claims by `(within_entry_link_key, direction)` and skips pairs with identical
    `(predicate, association_key)` (which covers `same_association_twice`, handled separately by
    `entry_marks`, as well as same-order claims whose surface endpoints already match strictly).
    """
    claims = [
        c for c in entry["claims"]["claims"]
        if not is_method_performance_claim(c) and c.get("claim_type") != "open_question"
    ]
    if len(claims) < 2:
        return {}

    association_preds = set(fixed_list("association_predicates", repo_root))
    surface_aliases = load_map_aliases(repo_root)
    raw_ids: set[str] = set()
    for c in claims:
        _collect_participant_ids(c["subject"], raw_ids)
        _collect_participant_ids(c["object"], raw_ids)
    id_aliases = build_id_aliases(reg, raw_ids)

    contexts = {c["context_id"]: c for c in entry["experiments"]["contexts"]}
    paper_id = entry["paper"]["paper_id"]
    buckets: dict[tuple[str, str], list[tuple[str, tuple[str, str], tuple[str, ...]]]] = {}

    for c in claims:
        ctx = contexts.get(c["context_id"])
        taxon = ctx.get("taxon") if (ctx is not None and not ctx.get("host_taxon")) else None
        family = predicate_family(c, repo_root)
        comp_norm = _normalise_comparison_for_key(c.get("comparison"))
        conds_norm = _normalise_conditions_for_key(c.get("conditions", []))
        sa, oa = _resolve_within_entry_endpoints(
            reg,
            c["subject"],
            c["object"],
            paper_id,
            id_aliases=id_aliases,
            surface_aliases=surface_aliases,
            taxon=taxon,
        )
        wkey, _ = claim_link_key(
            family,
            sa,
            oa,
            c["context_id"],
            comp_norm,
            conds_norm,
            association_preds=association_preds,
        )
        notes = tuple(
            _within_entry_resolution_notes(reg, c["subject"], sa, paper_id)
            + _within_entry_resolution_notes(reg, c["object"], oa, paper_id)
        )
        assoc = (c["predicate"], association_key(c, repo_root))
        buckets.setdefault((wkey, c["direction"]), []).append((c["claim_id"], assoc, notes))

    out: dict[str, list[tuple[str, str]]] = {}
    for items in buckets.values():
        if len(items) < 2:
            continue
        for i, (cid_a, assoc_a, notes_a) in enumerate(items):
            for j, (cid_b, assoc_b, notes_b) in enumerate(items):
                if i == j or assoc_a == assoc_b:
                    continue
                merged_notes = list(dict.fromkeys([*notes_a, *notes_b]))
                why = "; ".join(merged_notes) if merged_notes else "equivalent endpoints or aliases"
                out.setdefault(cid_a, []).append((cid_b, why))
    return out


def _describe_endpoint_pair_diffs(
    role: str,
    p_a: dict[str, Any],
    p_b: dict[str, Any],
    end_a: dict[str, Any],
    end_b: dict[str, Any],
) -> list[str]:
    if end_a["end_key"] == end_b["end_key"]:
        return []
    if end_a["node_id"] != end_b["node_id"]:
        if "action" in p_a and "action" in p_b and p_a.get("action") != p_b.get("action"):
            return [f"{role}_action"]
        return [f"{role}_node"]
    parsed_a = json.loads(end_a["end_key"])
    parsed_b = json.loads(end_b["end_key"])
    diffs = []
    for k in sorted((set(parsed_a) | set(parsed_b)) - {"node"}):
        if k not in parsed_a or k not in parsed_b or not _json_equal(parsed_a[k], parsed_b[k]):
            diffs.append(f"{role}_{k}")
    return diffs or [f"{role}_qualifiers"]


def _within_entry_assoc_pair(
    rec: dict[str, Any],
    association_preds: set[str] | frozenset[str],
) -> tuple[str, str]:
    ends = [json.dumps(_identity(rec[role]), sort_keys=True) for role in ("subject", "object")]
    if rec["predicate"] in association_preds:
        ends.sort()
    ctx_key = rec["context_id"] if rec["context_id"] is not None else rec["sig_str"]
    akey = json.dumps([rec["predicate"], ends, ctx_key, rec["comparison"], rec["conditions"]], sort_keys=True)
    return (rec["predicate"], akey)


def _within_entry_context_matches(rec_a: dict[str, Any], rec_b: dict[str, Any]) -> bool:
    if rec_a["context_id"] is not None and rec_b["context_id"] is not None:
        return rec_a["context_id"] == rec_b["context_id"]
    return True


def explain_claim_equivalence(
    claim_a: dict[str, Any],
    claim_b: dict[str, Any],
    *,
    job: str = "replication",
    reg: Registry | None = None,
    repo_root: Path | None = None,
    aliases: dict[tuple[str, str], str] | None = None,
    use_aliases: bool | None = None,
    unify_gene_modalities: bool = False,
    entry_a: dict[str, Any] | None = None,
    entry_b: dict[str, Any] | None = None,
    context_a: dict[str, Any] | None = None,
    context_b: dict[str, Any] | None = None,
    model_a: dict[str, Any] | None = None,
    model_b: dict[str, Any] | None = None,
    paper_id_a: str | None = None,
    paper_id_b: str | None = None,
) -> dict[str, Any]:
    """Evaluate whether two normalized biological claims state the same relation under explicit `job` rules.

    Jobs (`CLAIM_EQUIVALENCE_JOBS`):
    - `'replication'` (default): strict cross-paper link identity (`claims_map`); unresolved/short terms isolate per
      paper, PTM cues in labels stay distinct from bare proteins, and aliases/modality unification are forbidden.
    - `'within_entry'`: checks duplicates within one entry (`entry_marks`), applying map/ID aliases and resolving
      label-only gene/RNA/protein symbols against `reg` using each claim context's `taxon`.
    - `'blind_pass'`: same-paper reader scoring (`blind_pass`), matching predicate families from predicate alone,
      association symmetry, structured `form`, and case-insensitive IDs while ignoring `context_id`/comparison/
      conditions, surface label form cues, free text (`detail`, `description`), and `dose`/`time`/`unit`/`taxon`.
    - `'exploration'`: opt-in cross-modality / alias exploration (`use_aliases=True` and `unify_gene_modalities=True`).
    """
    is_blind = job == "blind_pass"
    is_within = job == "within_entry"
    effective_use_aliases = True if (is_within and use_aliases is None) else bool(use_aliases)
    _validate_equivalence_job(
        job,
        use_aliases=effective_use_aliases,
        unify_gene_modalities=unify_gene_modalities,
    )

    entries_for_seen = [e for e in (entry_a, entry_b) if e is not None]
    seen_map = dataset_ids_seen(entries_for_seen) if entries_for_seen else {}

    rec_a = _coerce_claim_record(
        claim_a,
        repo_root=repo_root,
        entry=entry_a,
        seen_datasets=seen_map.get(entry_a["paper_id"]) if entry_a is not None else None,
        context=context_a,
        model=model_a,
        paper_id=paper_id_a,
        require_direction=not is_blind,
        ignore_comparison_for_family=is_blind,
    )
    rec_b = _coerce_claim_record(
        claim_b,
        repo_root=repo_root,
        entry=entry_b,
        seen_datasets=seen_map.get(entry_b["paper_id"]) if entry_b is not None else None,
        context=context_b,
        model=model_b,
        paper_id=paper_id_b,
        require_direction=not is_blind,
        ignore_comparison_for_family=is_blind,
    )

    association_preds = set(fixed_list("association_predicates", repo_root))
    family_a, family_b = rec_a["family"], rec_b["family"]
    predicate_family_match = family_a == family_b
    both_symmetric = family_a in association_preds and family_b in association_preds
    directed = not both_symmetric

    need_within_aliases = not is_blind
    surface_aliases = (
        (aliases if aliases is not None else load_map_aliases(repo_root))
        if (effective_use_aliases or need_within_aliases)
        else None
    )
    id_aliases: dict[str, str] | None = None
    if effective_use_aliases or need_within_aliases:
        raw_ids: set[str] = set()
        for p in (rec_a["subject"], rec_a["object"], rec_b["subject"], rec_b["object"]):
            _collect_participant_ids(p, raw_ids)
        id_aliases = build_id_aliases(reg, raw_ids)

    taxon_a = rec_a["sig_obj"].get("taxon") if not rec_a["sig_obj"].get("host_taxon") else None
    taxon_b = rec_b["sig_obj"].get("taxon") if not rec_b["sig_obj"].get("host_taxon") else None

    def _resolve_pair(
        use_al: bool,
        unify_mod: bool,
        *,
        resolve_labels: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        kw = {
            "id_aliases": id_aliases if use_al else None,
            "surface_aliases": surface_aliases if use_al else None,
            "use_aliases": use_al,
            "unify_gene_modalities": unify_mod,
            "resolve_gene_labels": resolve_labels,
            "casefold_ids": is_blind,
            "preserve_label_form_cue": not is_blind,
            "strip_non_form_qualifiers": is_blind,
        }
        pid_a = None if is_blind else rec_a["paper_id"]
        pid_b = None if is_blind else rec_b["paper_id"]
        return (
            _resolve_end(reg, rec_a["subject"], pid_a, taxon=taxon_a, **kw),
            _resolve_end(reg, rec_a["object"], pid_a, taxon=taxon_a, **kw),
            _resolve_end(reg, rec_b["subject"], pid_b, taxon=taxon_b, **kw),
            _resolve_end(reg, rec_b["object"], pid_b, taxon=taxon_b, **kw),
        )

    sa, oa, sb, ob = _resolve_pair(
        effective_use_aliases,
        unify_gene_modalities,
        resolve_labels=is_within and (reg is not None),
    )
    direct_match = sa["end_key"] == sb["end_key"] and oa["end_key"] == ob["end_key"]
    swapped_match = sa["end_key"] == ob["end_key"] and oa["end_key"] == sb["end_key"]

    if both_symmetric:
        endpoint_match = direct_match or swapped_match
        orientation = "same_order" if direct_match else ("swapped_symmetric" if swapped_match else "mismatch")
    else:
        endpoint_match = direct_match
        orientation = (
            "same_order"
            if direct_match
            else ("swapped_directed_mismatch" if swapped_match else "mismatch")
        )

    per_paper_endpoints = [
        name
        for name, end in (("subject_a", sa), ("object_a", oa), ("subject_b", sb), ("object_b", ob))
        if end["per_paper"]
    ]
    unscoped_direct = sa["unscoped_end_key"] == sb["unscoped_end_key"] and oa["unscoped_end_key"] == ob["unscoped_end_key"]
    unscoped_swapped = sa["unscoped_end_key"] == ob["unscoped_end_key"] and oa["unscoped_end_key"] == sb["unscoped_end_key"]
    unscoped_match = (unscoped_direct or unscoped_swapped) if both_symmetric else unscoped_direct
    blocked_by_per_paper_isolation = bool(
        not endpoint_match
        and rec_a["paper_id"] != rec_b["paper_id"]
        and per_paper_endpoints
        and unscoped_match
    )

    def _pair_matches(
        end_sa: dict[str, Any],
        end_oa: dict[str, Any],
        end_sb: dict[str, Any],
        end_ob: dict[str, Any],
    ) -> bool:
        d = end_sa["end_key"] == end_sb["end_key"] and end_oa["end_key"] == end_ob["end_key"]
        if not both_symmetric:
            return d
        s = end_sa["end_key"] == end_ob["end_key"] and end_oa["end_key"] == end_sb["end_key"]
        return d or s

    matched_via_alias = False
    matched_via_gene_modality = False
    matched_via_registry_label = False
    if endpoint_match and (effective_use_aliases or unify_gene_modalities or is_within):
        strict_match = _pair_matches(*_resolve_pair(False, False, resolve_labels=False))
        if not strict_match:
            if is_within and not unify_gene_modalities:
                no_lbl_match = _pair_matches(*_resolve_pair(effective_use_aliases, False, resolve_labels=False))
                no_alias_match = _pair_matches(*_resolve_pair(False, False, resolve_labels=(reg is not None)))
                matched_via_registry_label = not no_lbl_match
                matched_via_alias = bool(effective_use_aliases and not no_alias_match)
            elif effective_use_aliases and not unify_gene_modalities:
                matched_via_alias = True
            elif unify_gene_modalities and not effective_use_aliases:
                matched_via_gene_modality = True
            else:
                mod_only = _pair_matches(*_resolve_pair(False, True))
                alias_only = _pair_matches(*_resolve_pair(True, False))
                matched_via_alias = not mod_only
                matched_via_gene_modality = not alias_only
                if mod_only and alias_only:
                    matched_via_gene_modality = True

    endpoint_differences: list[str] = []
    if not endpoint_match:
        if orientation == "swapped_directed_mismatch":
            endpoint_differences.append("directed_endpoint_order")
        else:
            endpoint_differences.extend(_describe_endpoint_pair_diffs("subject", rec_a["subject"], rec_b["subject"], sa, sb))
            endpoint_differences.extend(_describe_endpoint_pair_diffs("object", rec_a["object"], rec_b["object"], oa, ob))
        if blocked_by_per_paper_isolation:
            endpoint_differences.append("per_paper_isolation")

    sig_a, sig_b = rec_a["sig_obj"], rec_b["sig_obj"]
    if is_blind:
        context_match = True
        species_match = True
        disease_match = True
        context_differing_fields: list[str] = []
    elif "taxon" in sig_a and "taxon" in sig_b:
        species_match = sig_a.get("taxon") == sig_b.get("taxon") and sig_a.get("host_taxon") == sig_b.get("host_taxon")
        disease_match = sig_a.get("disease") == sig_b.get("disease")
        context_differing_fields = [
            k
            for k in sorted(set(sig_a) | set(sig_b))
            if k not in sig_a or k not in sig_b or not _json_equal(sig_a[k], sig_b[k])
        ]
        context_match = not context_differing_fields
    else:
        context_match = rec_a["sig_str"] == rec_b["sig_str"]
        species_match = context_match
        disease_match = context_match
        context_differing_fields = [] if context_match else ["context_id"]

    comp_a, comp_b = rec_a["comparison"], rec_b["comparison"]
    if is_blind:
        comparison_match = True
        adjustment_match = True
        comparison_differing_fields: list[str] = []
        condition_match = True
    else:
        comparison_match = _json_equal(comp_a, comp_b)
        adj_a = comp_a.get("adjusted_for", []) if isinstance(comp_a, dict) else []
        adj_b = comp_b.get("adjusted_for", []) if isinstance(comp_b, dict) else []
        adjustment_match = adj_a == adj_b
        if comparison_match:
            comparison_differing_fields = []
        elif isinstance(comp_a, dict) and isinstance(comp_b, dict):
            comparison_differing_fields = [
                k
                for k in sorted(set(comp_a) | set(comp_b))
                if k not in comp_a or k not in comp_b or not _json_equal(comp_a[k], comp_b[k])
            ]
        else:
            comparison_differing_fields = ["comparison"] + ([] if adjustment_match else ["adjusted_for"])
        condition_match = rec_a["conditions"] == rec_b["conditions"]

    within_same_paper_ok = (not is_within) or (
        not _is_missing_scalar(rec_a["paper_id"])
        and rec_a["paper_id"] == rec_b["paper_id"]
    )
    equivalent = bool(
        predicate_family_match
        and endpoint_match
        and context_match
        and comparison_match
        and condition_match
        and within_same_paper_ok
    )

    dir_a, dir_b = rec_a["direction"], rec_b["direction"]
    directions_agree = dir_a == dir_b
    is_oq_a = rec_a["claim_type"] == "open_question"
    is_oq_b = rec_b["claim_type"] == "open_question"
    has_open_question = is_oq_a or is_oq_b
    both_findings = not has_open_question

    ind = claim_pair_independence(
        rec_a["paper_id"],
        rec_a["dataset_ids"],
        rec_a["named_dataset_ids"],
        rec_a["entry_dataset_ids"],
        rec_b["paper_id"],
        rec_b["dataset_ids"],
        rec_b["named_dataset_ids"],
        rec_b["entry_dataset_ids"],
    )
    would_form_edge = bool(equivalent and both_findings and directions_agree and ind["independent"])

    # Unified within-entry duplicate check shared with `within_entry_possible_duplicates`.
    possible_duplicate = False
    if (
        not is_blind
        and ind["same_paper"]
        and both_findings
        and predicate_family_match
        and context_match
        and _within_entry_context_matches(rec_a, rec_b)
        and comparison_match
        and condition_match
        and directions_agree
    ):
        we_sa, we_oa = _resolve_within_entry_endpoints(
            reg, rec_a["subject"], rec_a["object"], rec_a["paper_id"],
            id_aliases=id_aliases, surface_aliases=surface_aliases, taxon=taxon_a,
            unify_gene_modalities=unify_gene_modalities,
        )
        we_sb, we_ob = _resolve_within_entry_endpoints(
            reg, rec_b["subject"], rec_b["object"], rec_b["paper_id"],
            id_aliases=id_aliases, surface_aliases=surface_aliases, taxon=taxon_b,
            unify_gene_modalities=unify_gene_modalities,
        )
        if (
            _pair_matches(we_sa, we_oa, we_sb, we_ob)
            and _within_entry_assoc_pair(rec_a, association_preds) != _within_entry_assoc_pair(rec_b, association_preds)
        ):
            possible_duplicate = True
            if not _pair_matches(*_resolve_pair(effective_use_aliases, unify_gene_modalities, resolve_labels=False)):
                matched_via_registry_label = True

    link_key_a, _ = claim_link_key(
        family_a,
        sa,
        oa,
        "" if is_blind else rec_a["sig_str"],
        None if is_blind else comp_a,
        [] if is_blind else rec_a["conditions"],
        association_preds=association_preds,
    )
    link_key_b, _ = claim_link_key(
        family_b,
        sb,
        ob,
        "" if is_blind else rec_b["sig_str"],
        None if is_blind else comp_b,
        [] if is_blind else rec_b["conditions"],
        association_preds=association_preds,
    )

    equiv_reasons: list[str] = []
    if predicate_family_match:
        equiv_reasons.append("predicate_family_match")
        if orientation == "swapped_symmetric":
            equiv_reasons.append("symmetric_association_swapped")
    if endpoint_match:
        equiv_reasons.append("endpoint_match")
        if matched_via_alias:
            equiv_reasons.append("alias_reconciled")
        if matched_via_gene_modality:
            equiv_reasons.append("gene_modality_unified")
        if matched_via_registry_label:
            equiv_reasons.append("registry_label_resolved")
    if context_match:
        equiv_reasons.append("context_match")
    elif species_match:
        equiv_reasons.append("species_match")
    if comparison_match:
        equiv_reasons.append("comparison_match")
    if condition_match:
        equiv_reasons.append("condition_match")
    if directions_agree:
        equiv_reasons.append("directions_agree")
    if ind["independent"] and ind["rule"]:
        equiv_reasons.append(f"independent:{ind['rule']}")

    diff_reasons: list[str] = []
    if not predicate_family_match:
        diff_reasons.append("predicate_family_mismatch")
    if not endpoint_match:
        if orientation == "swapped_directed_mismatch":
            diff_reasons.append("directed_endpoint_order_mismatch")
        if blocked_by_per_paper_isolation:
            diff_reasons.append("per_paper_unresolved_entity_isolation")
        diff_reasons.append("endpoint_mismatch")
    if not context_match:
        if not species_match:
            diff_reasons.append("species_mismatch")
        if not disease_match:
            diff_reasons.append("disease_mismatch")
        diff_reasons.append("context_mismatch")
    if not comparison_match:
        if not adjustment_match:
            diff_reasons.append("adjustment_mismatch")
        diff_reasons.append("comparison_mismatch")
    if not condition_match:
        diff_reasons.append("condition_mismatch")
    if not directions_agree:
        diff_reasons.append("direction_disagreement")
    if has_open_question:
        diff_reasons.append("open_question_excluded")
    if not ind["independent"]:
        diff_reasons.append(ind["reason"])

    return {
        "job": job,
        "equivalent": equivalent,
        "possible_duplicate": possible_duplicate,
        "would_form_edge": would_form_edge,
        "projected_status": "edge" if would_form_edge else "claim",
        "predicate_family_match": predicate_family_match,
        "predicate_a": rec_a["predicate"],
        "predicate_b": rec_b["predicate"],
        "family_a": family_a,
        "family_b": family_b,
        "directed": directed,
        "endpoint_match": endpoint_match,
        "orientation": orientation,
        "subject_node_a": sa["node_id"],
        "object_node_a": oa["node_id"],
        "subject_node_b": sb["node_id"],
        "object_node_b": ob["node_id"],
        "endpoint_differences": endpoint_differences,
        "per_paper_endpoints": per_paper_endpoints,
        "blocked_by_per_paper_isolation": blocked_by_per_paper_isolation,
        "matched_via_alias": matched_via_alias,
        "matched_via_gene_modality": matched_via_gene_modality,
        "matched_via_registry_label": matched_via_registry_label,
        "context_match": context_match,
        "species_match": species_match,
        "disease_match": disease_match,
        "context_differing_fields": context_differing_fields,
        "comparison_match": comparison_match,
        "adjustment_match": adjustment_match,
        "comparison_differing_fields": comparison_differing_fields,
        "condition_match": condition_match,
        "direction_a": dir_a,
        "direction_b": dir_b,
        "directions_agree": directions_agree,
        "claim_type_a": rec_a["claim_type"],
        "claim_type_b": rec_b["claim_type"],
        "has_open_question": has_open_question,
        "both_findings": both_findings,
        "paper_id_a": rec_a["paper_id"],
        "paper_id_b": rec_b["paper_id"],
        "same_paper": ind["same_paper"],
        "independent": ind["independent"],
        "independence_rule": ind["rule"],
        "independence_reason": ind["reason"],
        "shared_datasets": ind["shared_datasets"],
        "equivalence_reasons": equiv_reasons,
        "difference_reasons": diff_reasons,
        "link_key_a": link_key_a,
        "link_key_b": link_key_b,
    }


def claims_equivalent(
    claim_a: dict[str, Any],
    claim_b: dict[str, Any],
    *,
    job: str = "replication",
    reg: Registry | None = None,
    repo_root: Path | None = None,
    aliases: dict[tuple[str, str], str] | None = None,
    use_aliases: bool | None = None,
    unify_gene_modalities: bool = False,
    entry_a: dict[str, Any] | None = None,
    entry_b: dict[str, Any] | None = None,
    context_a: dict[str, Any] | None = None,
    context_b: dict[str, Any] | None = None,
    model_a: dict[str, Any] | None = None,
    model_b: dict[str, Any] | None = None,
    paper_id_a: str | None = None,
    paper_id_b: str | None = None,
) -> bool:
    """Return True when two normalized biological claims state the same relation under `job`."""
    return bool(
        explain_claim_equivalence(
            claim_a,
            claim_b,
            job=job,
            reg=reg,
            repo_root=repo_root,
            aliases=aliases,
            use_aliases=use_aliases,
            unify_gene_modalities=unify_gene_modalities,
            entry_a=entry_a,
            entry_b=entry_b,
            context_a=context_a,
            context_b=context_b,
            model_a=model_a,
            model_b=model_b,
            paper_id_a=paper_id_a,
            paper_id_b=paper_id_b,
        )["equivalent"]
    )


_DEFAULT_FAMILY_LABELS = {
    "differs_between": "differs between groups",
    "associated_with": "is associated with",
    "effect_on": "has an effect on",
}
_OPPOSING_DIRECTION_PAIRS = (
    frozenset({"increase", "decrease"}),
    frozenset({"present", "absent"}),
)


_AUTHOR_SUFFIXES = frozenset({"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v", "phd", "ph.d.", "md", "m.d."})
_AUTHOR_SUFFIX_TOKENS = frozenset({"jr", "sr", "ii", "iii", "iv", "v", "phd", "md"})
_ORCID_RE = re.compile(r"^(?:https?://orcid\.org/)?(\d{4})-?(\d{4})-?(\d{4})-?(\d{3}[\dXx])$")
_LATIN_FOLD_MAP = str.maketrans({
    "ø": "o",
    "Ø": "O",
    "ł": "l",
    "Ł": "L",
    "đ": "d",
    "Đ": "D",
    "ß": "ss",
    "æ": "ae",
    "Æ": "AE",
    "œ": "oe",
    "Œ": "OE",
})


def _normalize_orcid(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    txt = "".join(raw.split())
    if not txt:
        return None
    m = _ORCID_RE.fullmatch(txt)
    if m is None:
        return None
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}-{m.group(4).upper()}"


def _fold_author_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text.translate(_LATIN_FOLD_MAP))
    stripped = "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


def _is_author_suffix_token(tok: str) -> bool:
    return _fold_author_text(tok).replace(".", "") in _AUTHOR_SUFFIX_TOKENS


def _normalize_author_display(raw_name: str) -> str:
    name = unicodedata.normalize("NFC", " ".join(raw_name.split()).strip())
    if "," not in name:
        return name
    parts = [p.strip() for p in name.split(",") if p.strip()]
    if len(parts) == 2 and parts[0] and parts[1]:
        if _is_author_suffix_token(parts[1]):
            return f"{parts[0]} {parts[1]}"
        sub_words = parts[1].split()
        if len(sub_words) >= 2 and _is_author_suffix_token(sub_words[-1]):
            return f"{' '.join(sub_words[:-1])} {parts[0]} {sub_words[-1]}"
        return f"{parts[1]} {parts[0]}"
    if len(parts) == 3 and parts[0] and parts[1] and parts[2]:
        if _is_author_suffix_token(parts[2]):
            return f"{parts[1]} {parts[0]} {parts[2]}"
        return " ".join(parts)
    return " ".join(parts)


def _split_author_tokens(display_name: str) -> tuple[tuple[str, ...], str | None]:
    tokens: list[str] = []
    for raw_tok in display_name.split():
        folded = _fold_author_text(raw_tok).replace(".", "").strip("-")
        if folded:
            tokens.append(folded)
    if len(tokens) >= 2 and tokens[-1] in _AUTHOR_SUFFIX_TOKENS:
        return tuple(tokens[:-1]), tokens[-1]
    return tuple(tokens), None


def _author_name_key(rec: Mapping[str, Any]) -> tuple[Any, ...] | None:
    core = rec["core"]
    suffix = rec["suffix"]
    if not core:
        return None
    if len(core) == 1:
        return (1, core[0], suffix)
    return (2, core[0], core[-1], suffix)


def _extract_author_records(raw_authors: Any) -> list[dict[str, Any]]:
    if raw_authors is None:
        return []
    items = [raw_authors] if isinstance(raw_authors, str) else (raw_authors if isinstance(raw_authors, Sequence) else [])
    out: list[dict[str, Any]] = []
    by_orcid: dict[str, list[dict[str, Any]]] = {}
    by_name_key: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for item in items:
        raw_name = ""
        orcid: str | None = None
        if isinstance(item, str):
            raw_name = item
        elif isinstance(item, Mapping):
            orcid = _normalize_orcid(item.get("orcid"))
            cand = item.get("name") or item.get("full_name") or item.get("author")
            if isinstance(cand, str) and cand.strip():
                raw_name = cand
            else:
                given = item.get("given") or item.get("first")
                family = item.get("family") or item.get("last")
                g_txt = " ".join(str(given).split()).strip() if isinstance(given, str) else ""
                f_txt = " ".join(str(family).split()).strip() if isinstance(family, str) else ""
                raw_name = f"{g_txt} {f_txt}".strip()
        display = _normalize_author_display(raw_name)
        if not display:
            continue
        core, suffix = _split_author_tokens(display)
        rec = {
            "display": display,
            "orcid": orcid,
            "core": core,
            "suffix": suffix,
        }
        nk = _author_name_key(rec)
        cands: list[dict[str, Any]] = []
        if orcid and orcid in by_orcid:
            cands.extend(by_orcid[orcid])
        if nk is not None and nk in by_name_key:
            cands.extend(by_name_key[nk])
        if any(_authors_match(existing, rec) for existing in cands):
            continue
        out.append(rec)
        if orcid:
            by_orcid.setdefault(orcid, []).append(rec)
        if nk is not None:
            by_name_key.setdefault(nk, []).append(rec)
    return out


def _authors_match(rec_a: Mapping[str, Any], rec_b: Mapping[str, Any]) -> bool:
    orcid_a, orcid_b = rec_a["orcid"], rec_b["orcid"]
    if orcid_a and orcid_b:
        return orcid_a == orcid_b
    if rec_a["suffix"] != rec_b["suffix"]:
        return False
    core_a, core_b = rec_a["core"], rec_b["core"]
    if not core_a or not core_b:
        return False
    if core_a == core_b:
        return True
    if len(core_a) >= 2 and len(core_b) >= 2:
        if core_a[0] != core_b[0] or len(core_a[0]) <= 1 or core_a[-1] != core_b[-1] or len(core_a[-1]) <= 1:
            return False
        mid_a, mid_b = core_a[1:-1], core_b[1:-1]
        if not mid_a and mid_b:
            return all(len(m) == 1 for m in mid_b)
        if not mid_b and mid_a:
            return all(len(m) == 1 for m in mid_a)
        if len(mid_a) == len(mid_b) > 0:
            return all(
                ma == mb or (len(ma) == 1 and mb.startswith(ma)) or (len(mb) == 1 and ma.startswith(mb))
                for ma, mb in zip(mid_a, mid_b)
            )
    return False


def _pick_author_display(records: Sequence[Mapping[str, Any]]) -> str:
    def _rank(rec: Mapping[str, Any]) -> tuple[int, int, int, int, str, str]:
        disp = str(rec["display"])
        core = rec["core"]
        first_full = 1 if (core and len(core[0]) > 1) else 0
        has_diacritics = 1 if disp.casefold() != _fold_author_text(disp) else 0
        return (-first_full, -len(core), -has_diacritics, -len(disp), disp.casefold(), disp)

    return str(min(records, key=_rank)["display"])


def extract_paper_authors(raw_authors: Any) -> list[str]:
    """Normalize a paper's `authors` field into deduplicated NFC display names (preserving order)."""
    return [str(rec["display"]) for rec in _extract_author_records(raw_authors)]


def compute_shared_authors(
    paper_ids: Sequence[str],
    authors_by_paper: Mapping[str, Any] | None,
    *,
    _parsed_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> list[str]:
    """Return sorted display names of authors appearing on >= 2 distinct contributing papers (Rule CC)."""
    if not authors_by_paper or len(set(paper_ids)) < 2:
        return []
    clusters: list[tuple[set[str], list[dict[str, Any]]]] = []
    by_orcid: dict[str, list[int]] = {}
    by_name_key: dict[tuple[Any, ...], list[int]] = {}
    for pid in sorted(set(paper_ids)):
        if _parsed_cache is not None and pid in _parsed_cache:
            recs = _parsed_cache[pid]
        else:
            recs = _extract_author_records(authors_by_paper.get(pid))
            if _parsed_cache is not None:
                _parsed_cache[pid] = recs
        for rec in recs:
            orcid = rec["orcid"]
            nk = _author_name_key(rec)
            cand_idxs: set[int] = set()
            if orcid and orcid in by_orcid:
                cand_idxs.update(by_orcid[orcid])
            if nk is not None and nk in by_name_key:
                cand_idxs.update(by_name_key[nk])
            target_idx: int | None = None
            for idx in sorted(cand_idxs):
                _, cluster_recs = clusters[idx]
                if all(_authors_match(existing, rec) for existing in cluster_recs):
                    target_idx = idx
                    break
            if target_idx is None:
                target_idx = len(clusters)
                clusters.append(({pid}, [rec]))
            else:
                clusters[target_idx][0].add(pid)
                clusters[target_idx][1].append(rec)
            if orcid:
                by_orcid.setdefault(orcid, []).append(target_idx)
            if nk is not None:
                by_name_key.setdefault(nk, []).append(target_idx)
    shared = [_pick_author_display(recs) for pids, recs in clusters if len(pids) >= 2]
    shared.sort(key=lambda s: (s.casefold(), s))
    return shared


def compute_direction_summary(
    directions_seq: Sequence[str],
) -> tuple[list[str], bool, str, dict[str, int]]:
    """Return `(sorted_unique, directions_agree, direction_status, direction_counts)`.

    `direction_status` is `'agree'` when all claims share one direction, `'disagree'` when opposing
    polarities or null-vs-directional claims appear, and `'mixed'` otherwise.
    """
    counts = collections.Counter(str(d) for d in directions_seq if d is not None)
    unique = sorted(counts)
    agree = len(unique) <= 1
    if agree:
        status = "agree"
    else:
        dir_set = set(unique)
        has_opposition = any(pair <= dir_set for pair in _OPPOSING_DIRECTION_PAIRS) or (
            "null" in dir_set and bool(dir_set & {"increase", "decrease", "present", "absent"})
        )
        status = "disagree" if has_opposition else "mixed"
    return unique, agree, status, {k: int(counts[k]) for k in unique}


def summarize_recomputed_support(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize Stage-1 / recomputed evidence records across claims on one relationship."""
    if not records:
        return {
            "supported": False,
            "status": "none",
            "n_records": 0,
            "n_agrees": 0,
            "n_disagrees": 0,
            "n_not_comparable": 0,
            "n_not_yet_reproduced": 0,
            "n_papers_with_data": 0,
            "paper_ids": [],
            "stage1_verification_statuses": [],
            "evidence_sources": [],
        }

    n_agrees = 0
    n_disagrees = 0
    n_disputed = 0
    n_not_comparable = 0
    n_not_yet_reproduced = 0
    paper_ids: set[str] = set()
    stage1_statuses: set[str] = set()
    evidence_sources: set[str] = set()
    for rec in records:
        pid = rec.get("paper_id")
        if isinstance(pid, str) and pid:
            paper_ids.add(pid)
        src = rec.get("source")
        if isinstance(src, str) and src:
            evidence_sources.add(src)
        vstat = rec.get("verification_status")
        s1_stat = rec.get("stage1_verification_status") or vstat
        if src == "stage1_data_table" and isinstance(s1_stat, str) and s1_stat:
            stage1_statuses.add(s1_stat)
        if vstat == "disputed" or rec.get("claim_verification_status") == "disputed":
            n_disputed += 1
            continue
        if (
            rec.get("variable_match") == "different"
            or rec.get("context_match") == "different"
            or rec.get("modality_match") == "different"
            or rec.get("link_type") == "independent_dataset"
        ):
            n_not_comparable += 1
            continue
        if src == "stage1_data_table" and vstat == "not_yet_reproduced":
            n_not_yet_reproduced += 1
            continue
        da = str(rec.get("direction_agreement") or "not_comparable")
        if da == "agrees":
            n_agrees += 1
        elif da in ("disagrees", "null_vs_claimed"):
            n_disagrees += 1
        else:
            n_not_comparable += 1

    if n_disputed > 0 and n_agrees == 0 and n_disagrees == 0:
        status = "disputed"
        supported = False
    elif n_agrees > 0 and n_disagrees == 0 and n_disputed == 0:
        status = "supported"
        supported = True
    elif n_agrees == 0 and n_disagrees > 0:
        status = "contradicted"
        supported = False
    elif n_agrees > 0 and (n_disagrees > 0 or n_disputed > 0):
        status = "mixed"
        supported = False
    elif n_not_yet_reproduced > 0:
        status = "not_yet_reproduced"
        supported = False
    else:
        status = "not_comparable"
        supported = False

    return {
        "supported": supported,
        "status": status,
        "n_records": len(records),
        "n_agrees": n_agrees,
        "n_disagrees": n_disagrees,
        "n_not_comparable": n_not_comparable,
        "n_not_yet_reproduced": n_not_yet_reproduced,
        "n_papers_with_data": len(paper_ids),
        "paper_ids": sorted(paper_ids),
        "stage1_verification_statuses": sorted(stage1_statuses),
        "evidence_sources": sorted(evidence_sources),
    }


def _max_independent_paper_clique(adj: dict[str, set[str]]) -> int:
    """Exact maximum clique size on the paper-level independence graph (greedy fallback for >30 non-universal papers)."""
    if not adj:
        return 0
    if not any(adj.values()):
        return 1
    n = len(adj)
    universal = {u for u, nbrs in adj.items() if len(nbrs) == n - 1}
    if len(universal) == n:
        return n
    rem_nodes = [u for u in adj if u not in universal]
    rem_adj = {u: adj[u] - universal for u in rem_nodes}
    if not any(rem_adj.values()):
        return len(universal) + 1
    if len(rem_adj) > 30:
        ordered = sorted(rem_adj, key=lambda p: (-len(rem_adj[p]), p))
        best = 1
        for start in ordered[:64]:
            if len(rem_adj[start]) + 1 <= best:
                break
            avail = set(rem_adj[start])
            clique_len = 1
            for cand in ordered:
                if cand in avail:
                    clique_len += 1
                    avail &= rem_adj[cand]
                    if not avail or clique_len + len(avail) <= best:
                        break
            if clique_len > best:
                best = clique_len
                if best == len(rem_adj):
                    break
        return len(universal) + best

    best_size = 1

    def _bron_kerbosch(r_set: set[str], p_set: set[str], x_set: set[str]) -> None:
        nonlocal best_size
        if not p_set and not x_set:
            if len(r_set) > best_size:
                best_size = len(r_set)
            return
        if len(r_set) + len(p_set) <= best_size:
            return
        pivot = max(p_set | x_set, key=lambda u: len(rem_adj[u]))
        for v in sorted(p_set - rem_adj[pivot]):
            _bron_kerbosch(r_set | {v}, p_set & rem_adj[v], x_set & rem_adj[v])
            p_set.remove(v)
            x_set.add(v)

    _bron_kerbosch(set(), set(rem_adj), set())
    return len(universal) + best_size


def evaluate_group_independence(finding_claims: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Evaluate dataset-based paper independence across finding claims on one canonical link.

    Returns `n_independent_papers`, `has_independent_pair`, `best_rule` (any pair of independent papers),
    and `best_agreeing_rule` (any pair of independent papers sharing the same direction).
    """
    by_paper: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    all_named: set[str] = set()
    for row in finding_claims:
        pid = str(row["paper_id"])
        ds_ids = _coerce_dataset_list(row.get("dataset_ids"), "dataset_ids", default=None)
        named_ds = _coerce_dataset_list(row.get("named_dataset_ids"), "named_dataset_ids", default=None)
        if named_ds is None:
            named_ds = list(ds_ids) if ds_ids is not None else []
        entry_ds = _coerce_dataset_list(row.get("entry_dataset_ids"), "entry_dataset_ids", default=[]) or []
        all_named.update(named_ds)
        by_paper[pid].append({
            "claim_id": str(row["claim_id"]),
            "paper_id": pid,
            "direction": str(row["direction"]),
            "dataset_ids": ds_ids,
            "named_dataset_ids": list(named_ds),
            "entry_dataset_ids": list(entry_ds),
        })

    if not by_paper:
        return {
            "n_independent_papers": 0,
            "has_independent_pair": False,
            "best_rule": None,
            "best_agreeing_rule": None,
            "any_named_dataset": False,
        }
    if len(by_paper) == 1:
        return {
            "n_independent_papers": 1,
            "has_independent_pair": False,
            "best_rule": None,
            "best_agreeing_rule": None,
            "any_named_dataset": bool(all_named),
        }

    # Deduplicate identical (paper_id, has_all_ds, named_cf, entry_cf, direction) signatures for speed.
    reps_by_paper: dict[str, list[dict[str, Any]]] = {}
    paper_all_ds: dict[str, set[str]] = {}
    ds_paper_freq: dict[str, int] = collections.Counter()
    for pid, items in by_paper.items():
        seen_sig: set[tuple[bool, frozenset[str], frozenset[str], str]] = set()
        reps: list[dict[str, Any]] = []
        p_ds: set[str] = set()
        for item in sorted(items, key=lambda x: x["claim_id"]):
            named_cf = frozenset(d.casefold() for d in item["named_dataset_ids"])
            entry_cf = frozenset(d.casefold() for d in item["entry_dataset_ids"])
            p_ds.update(named_cf)
            p_ds.update(entry_cf)
            sig = (item["dataset_ids"] is not None, named_cf, entry_cf, item["direction"])
            if sig not in seen_sig:
                seen_sig.add(sig)
                reps.append(item)
        reps_by_paper[pid] = reps
        paper_all_ds[pid] = p_ds
        for d in p_ds:
            ds_paper_freq[d] += 1

    pids = sorted(by_paper)
    univ_pids = [pid for pid in pids if all(ds_paper_freq[d] == 1 for d in paper_all_ds[pid])]
    univ_set = set(univ_pids)
    non_univ_pids = [pid for pid in pids if pid not in univ_set]

    best_rule: str | None = None
    best_agreeing_rule: str | None = None

    if univ_pids:
        n_all_known_papers = sum(
            1 for pid in pids if any(c["dataset_ids"] is not None for c in reps_by_paper[pid])
        )
        best_rule = "different_datasets" if (all_named or n_all_known_papers >= 2) else "different_paper_ids"

        dir_papers: dict[str, set[str]] = collections.defaultdict(set)
        dir_named: dict[str, bool] = collections.defaultdict(bool)
        dir_all_known: dict[str, set[str]] = collections.defaultdict(set)
        for pid in pids:
            for c in reps_by_paper[pid]:
                d = c["direction"]
                dir_papers[d].add(pid)
                if c["named_dataset_ids"]:
                    dir_named[d] = True
                if c["dataset_ids"] is not None:
                    dir_all_known[d].add(pid)
        for d, dpids in dir_papers.items():
            if len(dpids) >= 2 and (dpids & univ_set):
                if dir_named[d] or len(dir_all_known[d]) >= 2:
                    best_agreeing_rule = "different_datasets"
                    break
                if best_agreeing_rule is None:
                    best_agreeing_rule = "different_paper_ids"

    def _pair_rules(pid_a: str, pid_b: str) -> tuple[str | None, str | None]:
        pair_rule: str | None = None
        pair_agree_rule: str | None = None
        for ca in reps_by_paper[pid_a]:
            for cb in reps_by_paper[pid_b]:
                ind = claim_pair_independence(
                    ca["paper_id"],
                    ca["dataset_ids"],
                    ca["named_dataset_ids"],
                    ca["entry_dataset_ids"],
                    cb["paper_id"],
                    cb["dataset_ids"],
                    cb["named_dataset_ids"],
                    cb["entry_dataset_ids"],
                )
                if not ind["independent"]:
                    continue
                r = ind["rule"]
                if r == "different_datasets":
                    pair_rule = "different_datasets"
                elif pair_rule is None:
                    pair_rule = r
                if ca["direction"] == cb["direction"]:
                    if r == "different_datasets":
                        pair_agree_rule = "different_datasets"
                    elif pair_agree_rule is None:
                        pair_agree_rule = r
                if pair_rule == "different_datasets" and pair_agree_rule == "different_datasets":
                    return pair_rule, pair_agree_rule
        return pair_rule, pair_agree_rule

    non_univ_clique = len(non_univ_pids)
    if len(non_univ_pids) >= 2:
        paper_sig: dict[str, tuple[tuple[bool, frozenset[str], frozenset[str], str], ...]] = {
            pid: tuple(
                (
                    c["dataset_ids"] is not None,
                    frozenset(d.casefold() for d in c["named_dataset_ids"]),
                    frozenset(d.casefold() for d in c["entry_dataset_ids"]),
                    c["direction"],
                )
                for c in reps_by_paper[pid]
            )
            for pid in non_univ_pids
        }
        sig_cache: dict[tuple[Any, Any], tuple[str | None, str | None]] = {}

        def _cached_pair_rules(pid_a: str, pid_b: str) -> tuple[str | None, str | None]:
            sa, sb = paper_sig[pid_a], paper_sig[pid_b]
            key = (sa, sb)
            hit = sig_cache.get(key)
            if hit is not None:
                return hit
            res = _pair_rules(pid_a, pid_b)
            sig_cache[key] = res
            sig_cache[(sb, sa)] = res
            return res

        unique_sigs = set(paper_sig.values())
        if len(unique_sigs) == 1:
            pr, par = _cached_pair_rules(non_univ_pids[0], non_univ_pids[1])
            if pr is None:
                non_univ_clique = 1
            else:
                if pr == "different_datasets":
                    best_rule = "different_datasets"
                elif best_rule is None:
                    best_rule = pr
                if par == "different_datasets":
                    best_agreeing_rule = "different_datasets"
                elif par is not None and best_agreeing_rule is None:
                    best_agreeing_rule = par
                non_univ_clique = len(non_univ_pids)
        else:
            adj_non_univ: dict[str, set[str]] = {pid: set() for pid in non_univ_pids}
            for i, pid_a in enumerate(non_univ_pids):
                for pid_b in non_univ_pids[i + 1:]:
                    pair_rule, pair_agree_rule = _cached_pair_rules(pid_a, pid_b)
                    if pair_rule is not None:
                        adj_non_univ[pid_a].add(pid_b)
                        adj_non_univ[pid_b].add(pid_a)
                        if pair_rule == "different_datasets":
                            best_rule = "different_datasets"
                        elif best_rule is None:
                            best_rule = pair_rule
                    if pair_agree_rule is not None:
                        if pair_agree_rule == "different_datasets":
                            best_agreeing_rule = "different_datasets"
                        elif best_agreeing_rule is None:
                            best_agreeing_rule = pair_agree_rule
            non_univ_clique = _max_independent_paper_clique(adj_non_univ)

    n_indep = len(univ_pids) + non_univ_clique
    return {
        "n_independent_papers": n_indep,
        "has_independent_pair": n_indep >= 2,
        "best_rule": best_rule,
        "best_agreeing_rule": best_agreeing_rule,
        "any_named_dataset": bool(all_named),
    }


def group_claim_links(
    rows: Sequence[Mapping[str, Any]],
    reg: Registry | None,
    *,
    repo_root: Path | None = None,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, list[tuple[Mapping[str, Any], list[str]]]],
    dict[tuple[str, str, str], set[str]],
]:
    """Group `claims_normalised` rows by canonical `claim_link_key`, returning `(nodes, by_link, edge_finding_papers)`."""
    if not rows:
        return {}, {}, {}
    association = set(fixed_list("association_predicates", repo_root))
    by_link: dict[str, list[tuple[Mapping[str, Any], list[str]]]] = collections.defaultdict(list)
    edge_finding_papers: dict[tuple[str, str, str], set[str]] = collections.defaultdict(set)
    nodes: dict[str, dict[str, Any]] = {}
    for r in rows:
        family, _, signature, comparison, conditions = json.loads(r["claim_key"])
        is_oq = r.get("claim_type") == "open_question"
        subj_p = json.loads(r["subject_json"])
        obj_p = json.loads(r["object_json"])
        subj_thing = claim_node(reg, subj_p, r["paper_id"])
        obj_thing = claim_node(reg, obj_p, r["paper_id"])
        for thing in (subj_thing, obj_thing):
            n = nodes.setdefault(thing["id"], {**thing, "claims": set(), "papers": set()})
            if thing["label"] != n["label"]:
                n["label"] = min(str(n["label"]), str(thing["label"]), key=lambda s: (s.casefold(), s))
            if not is_oq:
                n["claims"].add(r["claim_id"])
                n["papers"].add(r["paper_id"])
        sa = {"node_id": subj_thing["id"], "end_key": claim_end(subj_p, subj_thing["id"], reg=reg)}
        oa = {"node_id": obj_thing["id"], "end_key": claim_end(obj_p, obj_thing["id"], reg=reg)}
        key, nids = claim_link_key(
            family,
            sa,
            oa,
            signature,
            comparison,
            conditions,
            association_preds=association,
        )
        by_link[key].append((r, nids))
        if (
            not is_oq
            and not r.get("paper_retracted")
            and r.get("verification_status") != "disputed"
        ):
            s_id, t_id = nids
            edge_id = (min(s_id, t_id), family, max(s_id, t_id)) if family in association else (s_id, family, t_id)
            edge_finding_papers[edge_id].add(r["paper_id"])
    return nodes, by_link, edge_finding_papers


def recomputed_records_for_claims(
    claims: Sequence[Mapping[str, Any]],
    recomputed_by_claim: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]] | None,
) -> list[dict[str, Any]]:
    """Collect recomputed support records for `claims`, propagating claim-level `'disputed'` status."""
    if not recomputed_by_claim:
        return []
    out: list[dict[str, Any]] = []
    for r in claims:
        pid = str(r["paper_id"])
        cid = str(r["claim_id"])
        recs = recomputed_by_claim.get((pid, cid), ())
        if not recs and "." in cid and cid.startswith(f"{pid}."):
            recs = recomputed_by_claim.get((pid, cid[len(pid) + 1:]), ())
        is_disputed = r.get("verification_status") == "disputed"
        for rec in recs:
            item = dict(rec)
            if is_disputed:
                if (
                    item.get("source") == "stage1_data_table"
                    and "stage1_verification_status" not in item
                    and isinstance(item.get("verification_status"), str)
                ):
                    item["stage1_verification_status"] = item["verification_status"]
                item["claim_verification_status"] = "disputed"
                item["verification_status"] = "disputed"
            out.append(item)
    return out


def build_two_paper_edge_record(
    *,
    key: str,
    source: str,
    target: str,
    nodes_by_id: Mapping[str, Mapping[str, Any]],
    family: str,
    directed: bool,
    signature_obj: dict[str, Any],
    finding_claims: Sequence[Mapping[str, Any]],
    ind_eval: Mapping[str, Any],
    years: Mapping[str, int | None],
    authors_by_paper: Mapping[str, Any] | None = None,
    recomputed_by_claim: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]] | None = None,
    predicate_family_labels: Mapping[str, str] | None = None,
    matches_imported_edge: bool | None = None,
    _parsed_authors_cache: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Construct one canonical two-paper edge dict for an already-grouped relationship (`n_independent_papers >= 2`)."""
    by_paper: dict[str, list[Mapping[str, Any]]] = collections.defaultdict(list)
    for r in sorted(finding_claims, key=lambda x: str(x["claim_id"])):
        by_paper[str(r["paper_id"])].append(r)

    pids = sorted(by_paper)
    papers_out: list[dict[str, Any]] = []
    for pid in pids:
        rs = by_paper[pid]
        ds_lists = [_coerce_dataset_list(r.get("dataset_ids"), "dataset_ids", default=None) for r in rs]
        ds_out = None if any(ds is None for ds in ds_lists) else sorted({d for ds in ds_lists for d in ds})
        papers_out.append({
            "paper_id": pid,
            "year": years.get(pid),
            "dataset_ids": ds_out,
            "claim_ids": [str(r["claim_id"]) for r in rs],
            "directions": sorted({str(r["direction"]) for r in rs}),
        })

    directions, directions_agree, direction_status, direction_counts = compute_direction_summary(
        [str(r["direction"]) for r in finding_claims]
    )
    shared_authors = compute_shared_authors(pids, authors_by_paper, _parsed_cache=_parsed_authors_cache)
    n_with_authors = 0
    if authors_by_paper:
        for pid in pids:
            if _parsed_authors_cache is not None and pid in _parsed_authors_cache:
                has_a = bool(_parsed_authors_cache[pid])
            else:
                has_a = bool(_extract_author_records(authors_by_paper.get(pid)))
            if has_a:
                n_with_authors += 1
    authors_recorded = n_with_authors >= 2
    recomp_records = recomputed_records_for_claims(finding_claims, recomputed_by_claim)
    recomputed_support = summarize_recomputed_support(recomp_records)

    labels = {**_DEFAULT_FAMILY_LABELS, **(predicate_family_labels or {})}
    edge: dict[str, Any] = {
        "key": key,
        "edge_kind": "two_paper_claim",
        "source": source,
        "target": target,
        "source_label": str(nodes_by_id[source]["label"]),
        "target_label": str(nodes_by_id[target]["label"]),
        "directed": directed,
        "predicate_family": family,
        "predicate_family_label": labels.get(family, family.replace("_", " ")),
        "context": signature_obj,
        "n_claims": len(finding_claims),
        "n_papers": len(pids),
        "n_independent_papers": int(ind_eval["n_independent_papers"]),
        "paper_ids": pids,
        "papers": papers_out,
        "directions": directions,
        "directions_agree": directions_agree,
        "direction_status": direction_status,
        "direction_counts": direction_counts,
        "independence_rule": str(ind_eval["best_rule"]),
        "shared_authors": shared_authors,
        "authors_recorded": authors_recorded,
        "recomputed_support": recomputed_support,
    }
    if matches_imported_edge is not None:
        edge["matches_imported_edge"] = bool(matches_imported_edge)
    return edge


def build_two_paper_edges(
    rows: Sequence[Mapping[str, Any]],
    years: Mapping[str, int | None],
    reg: Registry | None,
    *,
    authors_by_paper: Mapping[str, Any] | None = None,
    recomputed_by_claim: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]] | None = None,
    predicate_family_labels: Mapping[str, str] | None = None,
    imported_checker: Any | None = None,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Build all paper-derived two-paper edges (`n_independent_papers >= 2`) from `claims_normalised` rows.

    Excludes `open_question` claims, retracted papers, and claim-level `disputed` rows from edge promotion.
    Enforces Rules AQ, CC, and CD:
    - Single-paper claims stay claims-only (`n_independent_papers == 1`).
    - Two papers sharing the same dataset stay claims-only (`n_independent_papers == 1`).
    - One paper + its own recomputed Stage-1/vector data counts as 1 source (`n_independent_papers == 1`).
    - Shared authors across papers on different datasets do NOT block promotion and are attached as `shared_authors`.
    """
    if not rows:
        return []
    association = set(fixed_list("association_predicates", repo_root))
    nodes, by_link, _ = group_claim_links(rows, reg, repo_root=repo_root)
    parsed_authors_cache: dict[str, list[dict[str, Any]]] = {}
    edges: list[dict[str, Any]] = []
    for key in sorted(by_link):
        link_items = by_link[key]
        finding_claims = [
            r for r, _ in link_items
            if r.get("claim_type") != "open_question"
            and not r.get("paper_retracted")
            and r.get("verification_status") != "disputed"
        ]
        if len(finding_claims) < 2:
            continue
        ind_eval = evaluate_group_independence(finding_claims)
        if not ind_eval["has_independent_pair"]:
            continue
        source, target = link_items[0][1]
        family, _, signature, _, _ = json.loads(key)
        matches_imp = imported_checker(source, target, nodes) if imported_checker is not None else None
        edges.append(
            build_two_paper_edge_record(
                key=key,
                source=source,
                target=target,
                nodes_by_id=nodes,
                family=family,
                directed=family not in association,
                signature_obj=json.loads(signature),
                finding_claims=finding_claims,
                ind_eval=ind_eval,
                years=years,
                authors_by_paper=authors_by_paper,
                recomputed_by_claim=recomputed_by_claim,
                predicate_family_labels=predicate_family_labels,
                matches_imported_edge=matches_imp,
                _parsed_authors_cache=parsed_authors_cache,
            )
        )
    return edges


_TWO_PAPER_RULE_DISPLAY = {
    "different_datasets": "different datasets (different_datasets)",
    "different_paper_ids": "different paper IDs, no shared accession (different_paper_ids)",
}


def format_two_paper_independence_rule(rule: str | None) -> str:
    """Format a two-paper edge's independence_rule honestly for public pages and text views."""
    key = str(rule or "")
    return _TWO_PAPER_RULE_DISPLAY.get(key, key)


def format_two_paper_shared_authors(tpe: Mapping[str, Any]) -> str:
    """Render shared authors honestly, distinguishing 'none' (checked) from 'not recorded'."""
    authors = tpe.get("shared_authors") or ()
    if authors:
        return ", ".join(str(a) for a in authors)
    return "none" if tpe.get("authors_recorded") is True else "not recorded"


def format_recomputed_support_summary(recomp: Mapping[str, Any] | None, *, include_counts: bool = False) -> str:
    """Format Stage-1 author table vs project-recomputed support honestly (never call unreproduced tables supported)."""
    if not isinstance(recomp, Mapping) or int(recomp.get("n_records") or 0) <= 0:
        return "none"
    status = str(recomp.get("status") or "none")
    s1_stats = set(recomp.get("stage1_verification_statuses") or ())
    sources = set(recomp.get("evidence_sources") or ())
    is_stage1_only = bool(s1_stats) and "vector_link_reproduction" not in sources
    if status == "not_yet_reproduced":
        return (
            "Author table support: not yet reproduced (unverified author table; 0 reproductions)"
            if include_counts
            else "author table: not yet reproduced"
        )
    has_unrepro = "not_yet_reproduced" in s1_stats
    if include_counts:
        prefix = "Author table support" if is_stage1_only else "Recomputed data support"
        extra = "; includes unreproduced author table (not_yet_reproduced)" if has_unrepro else ""
        return (
            f"{prefix}: {status} "
            f"({int(recomp.get('n_agrees') or 0)} agrees, {int(recomp.get('n_disagrees') or 0)} disagrees{extra})"
        )
    prefix = "author table" if is_stage1_only else "recomputed"
    extra = " (includes not yet reproduced)" if has_unrepro else ""
    return f"{prefix}: {status}{extra}"
