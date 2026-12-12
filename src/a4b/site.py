"""Static preview site: one self-contained HTML page per disease, built around an interactive map.

The page is built in three layers, kept apart so the look can change without touching the rules:
1. Rules (`_check_view`, `_Sources`, `_refuse_demo`, `quote_permitted`, the plain-language tables): every row of every
   part of a disease view is checked against the layers the build may show, and every source is looked up in the
   licence table, before anything is written. A value with no plain-language text stops the build.
2. The page model (`page_model`): one JSON-ready structure of plain-text strings, map nodes and edges with their
   evidence panels, and the rows of the detail tables. The map layout (`layout`) is computed here, deterministically.
3. Rendering (`render_disease_page` and the CSS and SCRIPT constants): HTML from the model. Every data string is
   escaped for where it lands; the inline JSON is escaped for a script block; the script places text with textContent.

The default build shows the open layer only. With share-alike, the open view gives every count and row, and the
combined view adds only its share-alike rows, each marked.
"""

from __future__ import annotations

import collections
import csv
import hashlib
import html
import importlib.metadata
import io
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from a4b._common import INDEPENDENCE, read_regular_file
from a4b.contributors import NO_CONTRIBUTOR_LABEL, _entry_contributor_key, _normalise_contributor_name
from a4b.claim_identity import (
    CLAIM_ID_KINDS as ID_KINDS,
    CLAIM_NODE_KIND_LABELS as NODE_KIND_LABELS,
    CLAIM_NODE_KINDS as NODE_KINDS,
    CLAIM_OPTIONAL_ID_KINDS as OPTIONAL_ID_KINDS,
    CLAIM_STRICT_ID_KINDS as STRICT_ID_KINDS,
    build_two_paper_edge_record,
    claim_end as _end,
    claim_link_key,
    claim_node as _node,
    claim_pair_independence,
    claim_thing as _thing,
    compute_shared_authors,
    dataset_ids_seen,
    evaluate_group_independence,
    format_recomputed_support_summary,
    format_two_paper_independence_rule,
    format_two_paper_shared_authors,
    group_claim_links,
    recomputed_records_for_claims,
    summarize_recomputed_support,
)
from a4b.compiler import normal_claim_rows
from a4b.data_tables import stage1_claim_evidence_for_dirs
from a4b.disease_view import (
    DISEASE_CONTEXT_GRADE,
    DISEASE_CONTEXT_LINK_TYPE,
    DISEASE_MATCH,
    DISEASE_MATCH_ALIAS,
    DISEASE_MATCH_PARENT,
    GENE_ONLY_GRADE,
    GENE_ORDER_BASIS,
    NO_GENE_OBSERVED,
    OBSERVED,
    disease_view,
)

_REAL_DISEASE_VIEW = disease_view
from a4b.imports import load_licence_table, normalise_curie
from a4b.normaliser import (
    _UNSET, check_unique_paper_ids, entry_version, read_entry, view_from_entry,
)
from a4b.paper_search import reuse_licence
from a4b.quests import (
    QUESTS_EXPORT_FILE,
    QUESTS_FILE,
    freeze_completed_quests,
    is_entered_paper_doc,
    load_quests,
    summarize_quests,
)
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import ENTRY_FILES as V02_ENTRY_FILES, REGISTRY_TYPE_BY_KIND, fixed_list, qualified_id, safe_yaml_load
from a4b.verification import (
    DEFAULT_VERIFICATION_STATUS,
    VERIFICATION_LABELS,
    resolve_papers_verification_statuses,
)

SITE_NAME = "Agents for Biology"
PREVIEW_MARK = "Preview · unverified"
CAVEAT = ("Research material, not medical advice. Everything here is a preview: claims from papers have not been "
          "checked by anyone, and the page may be wrong.")
PROJECT_LICENCE = "CC BY 4.0"
CODE_LICENCE = "MIT"
OPEN, SHARE_ALIKE = "open_core", "share_alike"
ROBOTS_TXT = "User-agent: *\nDisallow: /\n"
PMC_URL = "https://pmc.ncbi.nlm.nih.gov/articles/{}/"
MAP_GENES = 40
DMIN = 24.0

# Plain-language tables: every internal value shown to a reader goes through one of these, and a missing key fails.
LAYER_LABELS = {OPEN: "Open", SHARE_ALIKE: "Share-alike"}
SOURCE_NAMES = {
    "eva": "ClinVar, germline (via EVA)", "eva_somatic": "ClinVar, somatic (via EVA)",
    "uniprot_variants": "UniProt, variants", "uniprot_literature": "UniProt, literature",
    "aact": "AACT (ClinicalTrials.gov)", "ema": "European Medicines Agency", "pmda": "PMDA (Japan)",
    "impc": "IMPC (mouse phenotypes)", "DICE": "DICE", "clinical_precedence": "Open Targets clinical precedence",
    "tabula_sapiens": "Tabula Sapiens", "PRIDE": "PRIDE", "ttd": "Therapeutic Target Database",
    "open_targets": "Open Targets overall association score",
}
EXTRA_SOURCES = {
    "open_targets": {"name_on_licence_page": "Open Targets", "licence_as_read": "CC0 1.0", "licence_layer": OPEN,
                     "url": "https://platform-docs.opentargets.org/licence",
                     "note": "Combines the scores of the other sources; it is shown only where every source it "
                             "combines may be shown"},
}
ORTHOLOG_KINDS = {"one2one": "one-to-one ortholog", "one2many": "one-to-many ortholog",
                  "many2one": "many-to-one ortholog", "many2many": "many-to-many ortholog",
                  "type_not_given": "ortholog (type not given)"}
LINK_TYPES = {"subject_perturbation": "the claim perturbs this gene",
              "object_gene_associated": "this gene is the outcome in the claim",
              OBSERVED: "measured in patients, samples or models with this disease, not an experiment on this gene",
              DISEASE_CONTEXT_LINK_TYPE: "recorded in a sample with this disease context (context.disease_state), not a direct disease-gene perturbation"}
DISEASE_CONTEXT_GRADES = {DISEASE_CONTEXT_GRADE: "disease context (context.disease_state)"}
GENE_ONLY_GRADES = {GENE_ONLY_GRADE: "gene-only link (no disease on record; curated genetic source)"}
DISEASE_MATCH_LABELS = {DISEASE_MATCH: "exact MONDO ID", DISEASE_MATCH_ALIAS: "resolved canonical disease alias",
                        DISEASE_MATCH_PARENT: "matched via parent disease term",
                        GENE_ONLY_GRADE: "no disease on record (gene-only curated genetic link)"}
TISSUE_DISEASE_MATCH_LABELS = {DISEASE_MATCH: DISEASE_MATCH_LABELS[DISEASE_MATCH],
                             DISEASE_MATCH_ALIAS: DISEASE_MATCH_LABELS[DISEASE_MATCH_ALIAS],
                             DISEASE_MATCH_PARENT: DISEASE_MATCH_LABELS[DISEASE_MATCH_PARENT],
                             "mixed": "mixed disease match"}
_DISEASE_MATCH_ORDER = (DISEASE_MATCH, DISEASE_MATCH_ALIAS, DISEASE_MATCH_PARENT)
_DISEASE_MATCH_SHORT_LABELS = {
    DISEASE_MATCH: "exact ID",
    DISEASE_MATCH_ALIAS: "resolved alias",
    DISEASE_MATCH_PARENT: "via parent disease",
}


def _format_disease_match_text(matches: set[str], labels: dict[str, str]) -> str:
    ordered = [labels[k] for k in _DISEASE_MATCH_ORDER if k in matches]
    if not ordered:
        raise ValueError(f"Unknown disease match kinds: {sorted(matches)}")
    if len(ordered) == 1:
        return ordered[0]
    if len(ordered) == 2:
        return f"{ordered[0]} and {ordered[1]}"
    return f"{', '.join(ordered[:-1])} and {ordered[-1]}"


def _disease_match_badge(match_kind: str | None, match_label: str | None = None) -> tuple[str, str] | None:
    if match_kind in (None, DISEASE_MATCH):
        return None
    if match_kind in (DISEASE_MATCH_ALIAS, DISEASE_MATCH_PARENT):
        return DISEASE_MATCH_LABELS[match_kind], _DISEASE_MATCH_SHORT_LABELS[match_kind]
    if match_kind == "mixed":
        constituents = (
            {k for k in _DISEASE_MATCH_ORDER if DISEASE_MATCH_LABELS[k] in match_label}
            if isinstance(match_label, str)
            else set()
        )
        if len(constituents) >= 2:
            return (
                _format_disease_match_text(constituents, DISEASE_MATCH_LABELS),
                _format_disease_match_text(constituents, _DISEASE_MATCH_SHORT_LABELS),
            )
        label = match_label if isinstance(match_label, str) and match_label else TISSUE_DISEASE_MATCH_LABELS["mixed"]
        return label, "mixed match"
    return None
PREDICATES = {
    "increases": "increases", "decreases": "decreases", "required_for": "is required for",
    "sufficient_for": "is sufficient for", "no_effect_on": "has no effect on",
    "positively_associated_with": "is positively associated with",
    "negatively_associated_with": "is negatively associated with", "differs_between": "changes",
    "not_associated_with": "is not associated with", "binds": "binds", "modifies": "modifies",
    "localizes_to": "localizes to", "marker_of": "is a marker of", "expressed_in": "is expressed in",
    "component_of": "is a component of", "predicts": "predicts", "mediates": "mediates", "moderates": "moderates",
    "under_selection_in": "is under selection in", "conserved_across": "is conserved across",
    "gained_in": "is gained in", "lost_in": "is lost in", "associated_with": "is associated with",
    "enriched_in": "is enriched in", "precedes": "precedes", "occurs_in": "occurs in",
}
DESCRIPTIVE = frozenset({"expressed_in", "marker_of", "component_of", "localizes_to", "under_selection_in",
                         "conserved_across", "gained_in", "lost_in"})
DIRECTIONS = {"increase": "an increase", "decrease": "a decrease", "bidirectional": "in both directions",
              "null": "no change", "present": "present", "absent": "absent: looked for and not found",
              "not_stated": "direction not stated"}
# A descriptive claim whose direction is absent reads as the negated relation, never as the relation itself.
ABSENT_PHRASES = {"expressed_in": "is not expressed in", "binds": "does not bind",
                  "component_of": "is not a component of", "localizes_to": "is not found in"}
CONSISTENT = {"increases": {"increase"}, "decreases": {"decrease"}, "no_effect_on": {"null"}}
DIRECTION_GLYPHS = {"increase": "+", "decrease": "−", "null": "0", "bidirectional": "±", "present": "•", "absent": "∅"}
NOT_RECORDED = "not_recorded"
SIGNIFICANCE = {"significant": "significant, as the authors report it",
                "not_significant": "not significant, as the authors report it",
                "nominal": "significant before the authors' correction for multiple tests, not after it",
                "asserted_without_test": "called significant by the authors, with no test named",
                "not_tested": "not tested", "not_reported": "tested, with the result not given",
                NOT_RECORDED: "no significance recorded"}
CLAIM_TYPES = {"quantitative_result": "result, with numbers", "qualitative_result": "result, without numbers",
               "interpretation": "the authors' interpretation, not a direct result",
               "hypothesis": "a hypothesis, not a result", "method": "a statement about method",
               "open_question": "an open question stated by the authors"}
CLAIM_PREFIX = {"interpretation": "The authors interpret: ", "hypothesis": "The authors propose, as a hypothesis: ",
                "open_question": "The authors ask whether "}
STRENGTHS = {"causal": "stated as cause and effect", "associational": "stated as an association",
             "descriptive": "stated as a description"}
CERTAINTIES = {"demonstrated": "the authors say it is shown", "suggested": "the authors say it is suggested",
               "speculated": "the authors speculate"}
QUALIFIERS = {"assay_level": "measured as", "cell_population": "in", "percent_marker_positive":
              "percent of cells positive for the marker", "increased": "number increased", "threshold": "threshold",
              "cultures_per_genotype": "cultures per genotype", "clusters": "clusters"}
STAGES = {"UNKNOWN": "stage not known", "PRECLINICAL": "preclinical", "EARLY_PHASE_1": "early phase 1",
          "PHASE_1": "phase 1", "PHASE_1_2": "phase 1/2",
          "PHASE_2": "phase 2", "PHASE_2_3": "phase 2/3", "PHASE_3": "phase 3", "PHASE_4": "phase 4",
          "PREAPPROVAL": "preapproval", "APPROVAL": "approved",
          "WITHDRAWAL": "withdrawn", "WITHDRAWN": "withdrawn"}
ACTIONS = {"INHIBITOR": "inhibitor", "ANTAGONIST": "antagonist", "AGONIST": "agonist", "MODULATOR": "modulator",
           "NEGATIVE ALLOSTERIC MODULATOR": "negative allosteric modulator",
           "POSITIVE ALLOSTERIC MODULATOR": "positive allosteric modulator", "BLOCKER": "blocker",
           "ACTIVATOR": "activator", "PARTIAL AGONIST": "partial agonist", "INVERSE AGONIST": "inverse agonist",
           "OPENER": "opener", "BINDING AGENT": "binding agent", "DEGRADER": "degrader", "STABILISER": "stabiliser",
           "RELEASING AGENT": "releasing agent", "CROSS-LINKING AGENT": "cross-linking agent",
           "ANTISENSE INHIBITOR": "antisense inhibitor", "RNAI INHIBITOR": "RNA interference inhibitor",
           "DISRUPTING AGENT": "disrupting agent", "HYDROLYTIC ENZYME": "hydrolytic enzyme",
           "MODULATOR ": "modulator", "OTHER": "other action"}
NOT_LINKED_REASONS = (
    (r"subject type is .* not a perturbation", "The claim's subject is not a perturbation."),
    (r"perturbation subject has no target", "The claim names no perturbed gene."),
    (r".* is not a gene in the registry", "The perturbed target is not a gene the registry knows."),
    (r".* has no human ortholog in the registry and is not itself associated with .*",
     "The perturbed gene has no human ortholog in the registry and is not itself associated with this disease."),
    (r"none of .* is associated with .*",
     "Neither the perturbed gene nor its human orthologs are associated with this disease in the databases used here."),
    (re.escape(NO_GENE_OBSERVED),
     "The claim is an observation, and neither of its two ends is a gene, RNA or protein the registry knows."),
    (r"an observation on .*: neither these genes nor their human orthologs are associated with .*",
     "The claim is an observation in this disease, on genes the databases used here do not associate with it."),
)
NODE_TYPES = {"disease": "the disease", "gene": "a gene", "drug": "a drug", "tissue": "a tissue",
              "cell_type": "a cell type", "readout": "what a perturbed gene changes", "paper": "a paper read here"}
EDGE_KINDS = {"association": "gene associated with the disease in databases (thicker: higher score)",
              "claim": "claim from a paper, not yet verified (+ increases, − decreases, 0 no effect found, "
                       "± both directions, • present, ∅ absent)",
              "drug_target": "drug acts on gene", "drug_disease": "drug linked to the disease by trials or approvals"}
UNRESOLVED = "UNRESOLVED:"


def plain(table: dict[str, str], key: Any, what: str) -> str:
    if not isinstance(key, str) or key not in table:
        raise ValueError(f"no plain-language text for {what} {key!r}; add it to the tables in site.py")
    return table[key]


def quote_permitted(licence: Any, access_status: Any = "open_access_reuse") -> bool:
    """Whether the site may quote the paper: its entry is open_access_reuse and `reuse_licence` accepts its licence."""
    return access_status == "open_access_reuse" and reuse_licence(licence) is not None


def drug_name(name: Any) -> str:
    if not isinstance(name, str) or not name:
        return "no name given"
    return name.capitalize() if re.fullmatch(r"[A-Z]+( [A-Z]+)*", name) else name


def grade_phrase(grade: str, symbol: str) -> str:
    if grade == "same_gene":
        return f"human {symbol} itself"
    m = re.fullmatch(r"ortholog_(.+?)(_low_confidence)?", grade)
    if not m:
        raise ValueError(f"no plain-language text for link grade {grade!r}; add it to the tables in site.py")
    return f"{plain(ORTHOLOG_KINDS, m.group(1), 'ortholog type')} of human {symbol}" + (
        " (low confidence)" if m.group(2) else "")


def not_linked_reason(reason: str) -> str:
    for pattern, text in NOT_LINKED_REASONS:
        if re.fullmatch(pattern, reason):
            return text
    raise ValueError(f"no plain-language text for the reason {reason!r}; add it to NOT_LINKED_REASONS in site.py")


def _n(n: int, word: str, plural: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural or word + 's')}"


# ---------------------------------------------------------------- rules


def _demo_root() -> Path:
    return (find_repo_root(Path(__file__).resolve().parent) / "examples").resolve()


def _refuse_demo(papers_root: Path) -> dict[Path, Any]:
    """Refuse any entry under examples/, any copy of a demo entry (same paper ID) and any entry marked as demo.

    Returns parsed ``paper.yaml`` dicts keyed by resolved file path for regular files that parsed cleanly.
    """
    demo_root = _demo_root()
    demo_ids = {str(safe_yaml_load(p.read_text(encoding="utf-8")).get("paper_id"))
                for p in demo_root.rglob("paper.yaml")}
    parsed: dict[Path, Any] = {}
    for p in sorted(papers_root.resolve().rglob("paper.yaml")):
        resolved_parent = p.resolve().parent
        if demo_root == resolved_parent or demo_root in resolved_parent.parents:
            raise ValueError(f"{p.parent} is a demo entry; the site never renders demo entries")
        try:
            doc = safe_yaml_load(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            # Unreadable or malformed YAML under papers_root is caught and excluded per entry later.
            continue
        if not p.is_symlink():
            parsed[p.resolve()] = doc
        if not isinstance(doc, dict):
            continue
        contributor = (doc.get("provenance") or {}).get("contributor")
        if contributor == "demo_seed" or str(doc.get("paper_id")) in demo_ids:
            raise ValueError(f"{p.parent} is a demo entry; the site never renders demo entries")
    return parsed


def _stage_views(views_dir: Path, names: list[str], staging: Path) -> Path:
    for name in names:
        src = views_dir / f"edges_{name}.sqlite"
        if not src.is_file():
            raise FileNotFoundError(f"{src} is missing")
        shutil.copyfile(src, staging / src.name)
    return staging


def _walk_rows(obj: Any, path: str = ""):
    """Every dict in a view with the path to it, skipping a source's free-form detail."""
    if isinstance(obj, dict):
        yield path, obj
        for k, v in obj.items():
            if k not in ("detail", "other_views"):
                yield from _walk_rows(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_rows(v, f"{path}[{i}]")


def _non_finite(obj: Any, path: str = "view"):
    """Yield the path of every NaN or infinite number anywhere in obj."""
    if isinstance(obj, float) and not math.isfinite(obj):
        yield path
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _non_finite(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from _non_finite(v, f"{path}[{i}]")


def _check_view(view: dict[str, Any], allowed: tuple[str, ...], table: dict[str, dict[str, str]]) -> None:
    """Every layer named anywhere in the view is one the build may show, every source is in the licence table
    under a layer the build may show, and every number is finite."""
    bad = [x for x in view["layers"] if x not in allowed]
    if bad:
        raise ValueError(f"view {view['view']!r} declares layers {bad}; only {list(allowed)} may be rendered")
    for path in _non_finite(view):
        raise ValueError(f"{path} of view {view['view']!r} is not a finite number; a page cannot show it")
    for path, d in _walk_rows(view):
        layers = ([d["licence_layer"]] if "licence_layer" in d else []) + list(d.get("licence_layers") or [])
        for layer in layers:
            if layer not in allowed:
                raise ValueError(f"row {path} of view {view['view']!r} is in layer {layer!r}; only {list(allowed)} "
                                 "may be rendered")
        if "target" in d and d.get("edge_kind") == "two_paper_claim":
            continue
        sources = ([d["source"]] if "source" in d else []) + list(d.get("sources") or [])
        for s in sources:
            if s not in table:
                raise ValueError(f"source {s!r} at {path} is not in open_targets_sources.tsv; add it before building")
            if table[s]["licence_layer"] not in allowed:
                raise ValueError(f"source {s!r} at {path} of view {view['view']!r} is listed under layer "
                                 f"{table[s]['licence_layer']!r} in the licence table; only {list(allowed)} may be "
                                 "rendered")


class _Sources:
    """The licence table, and the sources a page has used."""

    def __init__(self, table: dict[str, dict[str, str]]):
        self.table, self.used = table, {}

    def use(self, source_id: str, layer: str) -> str:
        if source_id not in self.table:
            raise ValueError(f"source {source_id!r} is not in open_targets_sources.tsv; add it before building")
        self.used.setdefault(source_id, set()).add(layer)
        return self.name(source_id)

    def name(self, source_id: str) -> str:
        row = self.table[source_id]
        if source_id in SOURCE_NAMES:
            return SOURCE_NAMES[source_id]
        if row["name_on_licence_page"] in ("", "(not listed)"):
            raise ValueError(f"source {source_id!r} has no display name; add it to SOURCE_NAMES in site.py")
        return row["name_on_licence_page"]

    def terms(self, source_id: str) -> str:
        return self.table[source_id]["licence_as_read"]


def _source_table() -> dict[str, dict[str, str]]:
    return load_licence_table() | EXTRA_SOURCES


# ---------------------------------------------------------------- claims as sentences


def _paper_url(doc: dict[str, Any]) -> str | None:
    pmcid = doc.get("pmcid")
    doi = doc.get("doi")
    if isinstance(pmcid, str) and re.fullmatch(r"PMC\d+", pmcid):
        return PMC_URL.format(pmcid)
    if isinstance(doi, str) and re.fullmatch(r"10\.\d{4,9}/[A-Za-z0-9._;()/:-]+", doi):
        return "https://doi.org/" + doi
    return None


def _entry_rel_path(entry_dir: Any, resolved_root: Path | None) -> str | None:
    if resolved_root is None or not entry_dir:
        return None
    try:
        rel = Path(entry_dir).resolve().relative_to(resolved_root).as_posix()
    except ValueError:
        return None
    if rel and rel != "." and ".." not in rel.split("/") and re.fullmatch(r"[A-Za-z0-9._/-]+", rel):
        return f"papers/{rel}"
    return None


def _paper_info(entries: list[dict[str, Any]], papers_root: Path | None = None,
                paper_docs: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    resolved_root = papers_root.resolve() if papers_root is not None else None
    info = {}
    for en in entries:
        doc = (paper_docs or {}).get(en["paper_id"])
        if doc is None:
            doc = safe_yaml_load((Path(en["dir"]) / "paper.yaml").read_text(encoding="utf-8"))
        title = doc.get("title")
        raw_journal = doc.get("journal")
        journal = _clean_title(raw_journal) if isinstance(raw_journal, str) and raw_journal.strip() else None
        contributor = _entry_contributor_key({"dir": en.get("dir"), "paper_id": en["paper_id"], "paper": doc})
        info[en["paper_id"]] = {
            "title": _clean_title(title) if isinstance(title, str) and title.strip() else "untitled paper",
            "year": doc.get("year") if isinstance(doc.get("year"), int) else None,
            "journal": journal,
            "contributor": contributor,
            "entry_rel": _entry_rel_path(en.get("dir"), resolved_root),
            "licence": doc.get("license"), "access_status": doc.get("access_status"),
            "retracted": doc.get("retracted") is True, "url": _paper_url(doc),
            "contexts": en["contexts"], "claims": {c["claim_id"]: c for c in en["claims"]}}
    return info


def _clean_title(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", "", html.unescape(title))).strip()


def _term(reg: Registry, term_id: Any) -> tuple[str, bool]:
    """A term's readable name and whether it has a registry ID."""
    if not isinstance(term_id, str) or not term_id:
        return "an outcome that is not specified", False
    if term_id.startswith(UNRESOLVED):
        return term_id[len(UNRESOLVED):], False
    term = reg.get(term_id)
    return (term["name"], True) if term else (term_id, False)


def _as_recorded(c: dict[str, Any]) -> dict[str, Any]:
    """A claim's direction and significance as normalised, each with its plain-language label."""
    sig = c["significance"]
    return {"direction": c["direction"], "direction_label": plain(DIRECTIONS, c["direction"], "direction"),
            "significance": sig,
            "significance_label": plain(SIGNIFICANCE, NOT_RECORDED if sig is None else sig, "significance")}


def _qualifier_text(qualifiers: Any) -> str:
    if not isinstance(qualifiers, dict) or not qualifiers:
        return ""
    return " [" + "; ".join(f"{plain(QUALIFIERS, k, 'qualifier')}: {v}" for k, v in qualifiers.items()) + "]"


def _perturbation(reg: Registry, end: dict[str, Any]) -> tuple[str, str, bool]:
    """A perturbation as text (<action> of <target>), its target's name, and whether the target has a registry ID."""
    target_text, has_id = _term(reg, end.get("target"))
    kind = end.get("kind") if isinstance(end.get("kind"), str) and end.get("kind") else "perturbation"
    return f"{kind} of {target_text}", target_text, has_id


def claim_sentence(
    reg: Registry,
    claim: dict[str, Any],
    *,
    verification_status: str = DEFAULT_VERIFICATION_STATUS,
) -> tuple[str, list[str]]:
    """One claim as a sentence that says no more than the claim, and the marks that go with it."""
    subj, obj, pred, direction = claim["subject"], claim["object"], claim["predicate"], claim["direction"]
    phrase = plain(PREDICATES, pred, "predicate")
    if direction == "absent":
        phrase = plain(ABSENT_PHRASES, pred, "absent predicate")
    dir_text = plain(DIRECTIONS, direction, "direction")
    if obj.get("type") == "perturbation":
        obj_text, obj_name, obj_has_id = _perturbation(reg, obj)
    else:
        obj_text, obj_has_id = _term(reg, obj.get("id"))
        obj_name = obj_text
    marks = [plain(CLAIM_VERIFICATION_LABELS, verification_status, "verification status")]
    no_id = [] if obj_has_id else [obj_name]
    if subj.get("type") == "perturbation":
        pert, target_text, has_id = _perturbation(reg, subj)
        if not has_id:
            no_id.append(target_text)
        if pred in DESCRIPTIVE:
            text = (f"With {pert}, the paper records {obj_text} as {direction}" if pred == "expressed_in"
                    and direction in ("present", "absent") else
                    f"With {pert}, the paper records the relation “{phrase}” for {obj_text} ({dir_text})")
        else:
            text = f"{pert[0].upper()}{pert[1:]} {phrase} {obj_text}"
    else:
        subj_text, has_id = _term(reg, subj.get("id"))
        if not has_id:
            no_id.append(subj_text)
        text = f"{subj_text} {phrase} {obj_text}"
    if claim["claim_type"] != "open_question" and pred in CONSISTENT and direction not in CONSISTENT[pred]:
        text += f" (recorded direction: {dir_text})"
        marks.append("predicate and recorded direction disagree")
    elif claim["claim_type"] != "open_question" and pred not in CONSISTENT and pred not in DESCRIPTIVE and direction in ("bidirectional", "increase", "decrease"):
        text += f" ({dir_text})"
    text += _qualifier_text(claim.get("qualifiers"))
    prefix = CLAIM_PREFIX.get(claim["claim_type"], "")
    if not prefix and claim["author_certainty"] == "speculated":
        prefix = "The authors speculate: "
    ending = "?" if claim["claim_type"] == "open_question" else "."
    text = prefix + text + ending
    marks += [plain(CLAIM_TYPES, claim["claim_type"], "claim type"),
              plain(STRENGTHS, claim["asserted_strength"], "asserted strength"),
              plain(CERTAINTIES, claim["author_certainty"], "author certainty")]
    marks += [f"“{t}” has no registry ID yet" for t in dict.fromkeys(no_id)]
    return text, marks


# ---------------------------------------------------------------- the export: checked, structured page data

SCHEMA_VERSION = "0.1"
SCHEMA_FILE = Path(__file__).with_name("site_export.schema.json")
NO_ID_SUFFIX = " has no registry ID yet"
DISAGREE = "predicate and recorded direction disagree"
MODELLED_IN_NOTE = "The disease view does not yet record where a disease is modelled; this list is always empty."


def _scalar(v: Any) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError(f"{v!r} is not a finite number; a page cannot show it")
    return v if isinstance(v, (str, int, float, bool)) or v is None else str(v)


class _Export:
    """Builds the structured export for one disease; every source and layer goes through one place."""

    def __init__(
        self,
        reg: Registry,
        papers: dict[str, dict[str, Any]],
        sources: _Sources,
        claim_statuses: dict[str, str] | None = None,
    ):
        self.reg, self.papers, self.src = reg, papers, sources
        self.claim_statuses = claim_statuses or {}
        self.claims = {cid: (pid, c) for pid, p in papers.items() for cid, c in p["claims"].items()}

    def _claim_status(self, paper_id: str, claim_id: str) -> str:
        return self.claim_statuses.get(
            qualified_id(paper_id, claim_id),
            self.claim_statuses.get(claim_id, CLAIM_VERIFICATION_CODE),
        )

    def layer(self, layer: str) -> dict[str, str]:
        return {"layer": layer, "layer_label": plain(LAYER_LABELS, layer, "layer")}

    def source(self, source_id: str, layer: str) -> dict[str, Any]:
        name = self.src.use(source_id, layer)
        return {"source": source_id, "source_name": name, **self.layer(layer), "licence": self.src.terms(source_id)}

    def qualifiers(self, q: Any) -> list[dict[str, Any]]:
        if not isinstance(q, dict):
            return []
        return [{"key": k, "label": plain(QUALIFIERS, k, "qualifier"), "value": _scalar(v)} for k, v in q.items()]

    def claim(self, claim_id: str, layer: str, linked: bool, reason: str | None = None) -> dict[str, Any]:
        pid, c = self.claims[claim_id]
        p = self.papers[pid]
        status = self._claim_status(pid, claim_id)
        status_label = plain(CLAIM_VERIFICATION_LABELS, status, "verification status")
        sentence, marks = claim_sentence(self.reg, c, verification_status=status)
        loc = c["locator"]
        where = ", ".join(x for x in (loc.get("section"), loc.get("figure_or_table")) if isinstance(x, str) and x)
        rec = {"claim_id": claim_id, "paper_id": pid, "sentence": sentence,
               "status": status, "status_label": status_label,
               "claim_type": c["claim_type"], "claim_type_label": plain(CLAIM_TYPES, c["claim_type"], "claim type"),
               "asserted_strength": c["asserted_strength"],
               "asserted_strength_label": plain(STRENGTHS, c["asserted_strength"], "asserted strength"),
               "author_certainty": c["author_certainty"],
               "author_certainty_label": plain(CERTAINTIES, c["author_certainty"], "author certainty"),
               "predicate": c["predicate"], "predicate_label": plain(PREDICATES, c["predicate"], "predicate"),
               "direction": c["direction"], "direction_label": plain(DIRECTIONS, c["direction"], "direction"),
               "direction_disagrees": DISAGREE in marks,
               "terms_without_id": [m[1:-len(NO_ID_SUFFIX) - 1] for m in marks if m.endswith(NO_ID_SUFFIX)],
               "qualifiers": self.qualifiers(c.get("qualifiers")),
               "locator": {"section": _scalar(loc.get("section")), "figure_or_table": _scalar(loc.get("figure_or_table"))},
               "where": where or "not recorded", "paper_retracted": p["retracted"], "linked": linked,
               **self.layer(layer)}
        quote = loc.get("quote")
        if isinstance(quote, str) and quote and quote_permitted(p["licence"], p["access_status"]):
            rec["quote"] = quote
        else:
            rec["quote_withheld"] = ("no quote was recorded" if not (isinstance(quote, str) and quote) else
                                     "the paper's licence ("
                                     + (p["licence"] if isinstance(p["licence"], str) else "not recorded")
                                     + ") does not permit reuse of its text")
        if reason is not None:
            rec["not_linked_reason"] = reason
        return rec


CLAIM_VERIFICATION_CODE = DEFAULT_VERIFICATION_STATUS
CLAIM_VERIFICATION_LABELS = VERIFICATION_LABELS


def _sa_extras(combined: dict[str, Any] | None) -> dict[str, Any]:
    """The share-alike rows of the combined view, by part."""
    out = {"gene_edges": {}, "drugs": {}, "links": [], "gene_only_links": [], "regulation": [], "tissue": [], "cell_type": []}
    if combined is None:
        return out
    for g in combined["parts"]["genes_associated"]["rows"]:
        rows = [x for x in g["edges"] if x["licence_layer"] == SHARE_ALIKE]
        if rows:
            out["gene_edges"][g["gene_id"]] = {"gene": g, "edges": rows}
    for d in combined["parts"]["drugs"]["rows"] + combined["drugs_linked_without_target"]:
        targets = [t for t in d.get("targets", []) if t["licence_layer"] == SHARE_ALIKE]
        links = [x for x in d["disease_links"] if x["licence_layer"] == SHARE_ALIKE]
        if targets or links:
            out["drugs"][d["drug_id"]] = {"drug_id": d["drug_id"], "name": d["name"], "targets": targets,
                                          "disease_links": links}
    out["links"] = [lk for lk in combined["links"] if lk["licence_layer"] == SHARE_ALIKE]
    out["gene_only_links"] = [
        lk for lk in combined.get("gene_only_links", []) if SHARE_ALIKE in (lk.get("licence_layers") or ())
    ]
    out["regulation"] = [r for r in combined["parts"]["genes_regulating"]["rows"] if r["licence_layer"] == SHARE_ALIKE]
    for kind, key in (("tissue", "tissues_affected"), ("cell_type", "cell_types_affected")):
        part = combined["parts"][key]
        out[kind] = [r for r in part["rows"] + part["studied_no_effect"] if r["licence_layer"] == SHARE_ALIKE]
    return out


def site_data(view: dict[str, Any], combined: dict[str, Any] | None, papers: dict[str, dict[str, Any]],
              reg: Registry, sources: _Sources,
              claim_statuses: dict[str, str] | None = None) -> dict[str, Any]:
    """The checked, structured content of one disease page, ready for JSON (see site_export.schema.json).

    Both views are checked with `_check_view` first. Every row carries its layer; raw codes travel with a
    plain-language label. With share-alike, counts and rows come from the open view and the combined view adds only
    its share-alike rows. Nothing here is HTML."""
    _check_view(view, (OPEN,), sources.table)
    if combined is not None:
        _check_view(combined, (OPEN, SHARE_ALIKE), sources.table)
    x = _Export(reg, papers, sources, claim_statuses=claim_statuses)
    sa = _sa_extras(combined)

    genes, by_id = [], {}
    for i, g in enumerate(view["parts"]["genes_associated"]["rows"]):
        rec = {"gene_id": g["gene_id"], "symbol": g["symbol"] or "no symbol given", "rank": i + 1,
               "in_open_sources": True, "rows": list(g["edges"]), "linked_claims": g["linked_claims"],
               "order_score": g["order_score"], "order_source": g["order_source"]}
        genes.append(rec)
        by_id[g["gene_id"]] = rec
    for gid, extra in sa["gene_edges"].items():
        if gid not in by_id:
            by_id[gid] = {"gene_id": gid, "symbol": extra["gene"]["symbol"] or "no symbol given", "rank": None,
                          "in_open_sources": False, "rows": [], "linked_claims": [], "order_score": None,
                          "order_source": None}
            genes.append(by_id[gid])
        by_id[gid]["rows"] += extra["edges"]

    def _match_extra(match_kind: str | set[str] | None) -> dict[str, str]:
        if isinstance(match_kind, set):
            if not match_kind or match_kind == {DISEASE_MATCH}:
                return {}
            if len(match_kind) == 1:
                kind = next(iter(match_kind))
                if kind == DISEASE_MATCH:
                    return {}
                return {
                    "disease_match": kind,
                    "disease_match_label": plain(TISSUE_DISEASE_MATCH_LABELS, kind, "disease match"),
                }
            return {
                "disease_match": "mixed",
                "disease_match_label": _format_disease_match_text(match_kind, DISEASE_MATCH_LABELS),
            }
        if match_kind in (None, DISEASE_MATCH):
            return {}
        return {
            "disease_match": match_kind,
            "disease_match_label": plain(TISSUE_DISEASE_MATCH_LABELS, match_kind, "disease match"),
        }

    links = view["links"] + sa["links"]
    claim_layer: dict[str, str] = {}
    claim_genes: dict[str, set[str]] = {}
    claim_genes_exact: dict[str, set[str]] = {}
    claim_matches: dict[str, set[str]] = {}
    claim_gene_matches: dict[tuple[str, str], set[str]] = {}
    for lk in links:
        cid = lk["claim_id"]
        gid = lk["human_gene_id"]
        match_kind = lk.get("disease_match", DISEASE_MATCH)
        claim_genes.setdefault(cid, set()).add(gid)
        claim_matches.setdefault(cid, set()).add(match_kind)
        claim_gene_matches.setdefault((cid, gid), set()).add(match_kind)
        if match_kind == DISEASE_MATCH:
            claim_genes_exact.setdefault(cid, set()).add(gid)
        claim_layer[cid] = OPEN if claim_layer.get(cid) == OPEN else lk["licence_layer"]

    def _row_matches(r: dict[str, Any]) -> set[str]:
        matches = {m for cid in r.get("claim_ids", ()) for m in claim_matches.get(cid, ())}
        if matches:
            return matches
        dm = r.get("disease_match")
        return {dm} if dm else {DISEASE_MATCH}

    claims = [{**x.claim(cid, claim_layer[cid], True), **_match_extra(claim_matches[cid])}
              for cid in sorted(claim_genes)]
    claims += [x.claim(c["claim_id"], OPEN, False, not_linked_reason(c["reason"])) for c in view["claims_not_linked"]
               if c["claim_id"] not in claim_genes]
    open_questions = [
        x.claim(oq["claim_id"], OPEN, False)
        for oq in sorted(view.get("open_questions", []), key=lambda item: item["claim_id"])
        if oq["claim_id"] in x.claims
    ]
    disease_context_claims = [
        {
            "claim_id": lk["claim_id"],
            "paper_id": lk["paper_id"],
            "link_type": lk["link_type"],
            "link_type_label": plain(LINK_TYPES, lk["link_type"], "link type"),
            "grade": lk["grade"],
            "grade_label": plain(DISEASE_CONTEXT_GRADES, lk["grade"], "disease context grade"),
            "disease_match": lk["disease_match"],
            "disease_match_label": plain(DISEASE_MATCH_LABELS, lk["disease_match"], "disease match"),
            "matched_label": lk.get("matched_label"),
            "status": lk["status"],
            "status_label": "proposed link",
            **x.layer(lk["licence_layer"]),
        }
        for lk in sorted(view.get("disease_context_links", []), key=lambda item: item["claim_id"])
        if lk["claim_id"] in x.claims
    ]

    gene_only_raw = list(view.get("gene_only_links", [])) + sa["gene_only_links"]
    seen_go: dict[tuple[str, str], dict[str, Any]] = {}
    for lk in gene_only_raw:
        cid = lk["claim_id"]
        if cid not in x.claims:
            continue
        pid, c_obj = x.claims[cid]
        p_info = papers[pid]
        gid = lk["human_gene_id"]
        gsym = lk.get("human_gene_symbol") or by_id.get(gid, {}).get("symbol") or gid
        key_go = (cid, gid)
        if key_go not in seen_go:
            claim_status = x._claim_status(pid, cid)
            claim_status_label = plain(CLAIM_VERIFICATION_LABELS, claim_status, "verification status")
            sentence, _ = claim_sentence(reg, c_obj, verification_status=claim_status)
            loc = c_obj["locator"]
            where = ", ".join(
                v for v in (loc.get("section"), loc.get("figure_or_table")) if isinstance(v, str) and v
            )
            src_items = [
                x.source(s, sources.table[s]["licence_layer"])
                for s in dict.fromkeys(lk["sources"])
            ]
            row_layer = OPEN if any(si["layer"] == OPEN for si in src_items) else SHARE_ALIKE
            seen_go[key_go] = {
                "claim_id": cid,
                "paper_id": pid,
                "human_gene_id": gid,
                "human_gene_symbol": gsym,
                "claim_gene_id": lk["claim_gene_id"],
                "claim_gene_name": lk["claim_gene_name"],
                "link_type": lk["link_type"],
                "link_type_label": plain(LINK_TYPES, lk["link_type"], "link type"),
                "disease_link": lk["disease_link"],
                "disease_link_label": plain(GENE_ONLY_GRADES, lk["disease_link"], "gene-only grade"),
                "disease_match": lk.get("disease_match", GENE_ONLY_GRADE),
                "disease_match_label": plain(
                    DISEASE_MATCH_LABELS, lk.get("disease_match", GENE_ONLY_GRADE), "disease match"
                ),
                "grade": lk["grade"],
                "grade_label": grade_phrase(lk["grade"], gsym),
                "status": lk["status"],
                "status_label": "proposed link",
                "claim_status": claim_status,
                "claim_status_label": claim_status_label,
                "sources": src_items,
                "sentence": sentence,
                "where": where or "not recorded",
                "paper_retracted": bool(p_info["retracted"]),
                **x.layer(row_layer),
            }
        else:
            rec_go = seen_go[key_go]
            existing_srcs = {si["source"] for si in rec_go["sources"]}
            for s in lk["sources"]:
                if s not in existing_srcs:
                    rec_go["sources"].append(x.source(s, sources.table[s]["licence_layer"]))
                    existing_srcs.add(s)
    gene_only_claims = sorted(
        seen_go.values(),
        key=lambda item: (item["human_gene_symbol"].lower(), item["claim_id"]),
    )
    gene_only_by_gene_id: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for item in gene_only_claims:
        gene_only_by_gene_id[item["human_gene_id"]].append({
            "claim_id": item["claim_id"],
            "link_type": item["link_type"],
            "link_type_label": item["link_type_label"],
            "disease_link": item["disease_link"],
            "disease_link_label": item["disease_link_label"],
            "disease_match": item["disease_match"],
            "disease_match_label": item["disease_match_label"],
            "grade": item["grade"],
            "grade_label": item["grade_label"],
            "status": item["status"],
            "status_label": item["status_label"],
            "sources": list(item["sources"]),
            "layer": item["layer"],
            "layer_label": item["layer_label"],
        })

    drugs: dict[str, dict[str, Any]] = {}
    for d in view["parts"]["drugs"]["rows"] + view["drugs_linked_without_target"]:
        drugs[d["drug_id"]] = {"drug_id": d["drug_id"], "name": drug_name(d["name"]), "name_as_given": d["name"],
                               "in_open_sources": True, "targets": list(d.get("targets", [])),
                               "disease_links": list(d["disease_links"])}
    for did, d in sa["drugs"].items():
        drugs.setdefault(did, {"drug_id": did, "name": drug_name(d["name"]), "name_as_given": d["name"],
                               "in_open_sources": False, "targets": [], "disease_links": []})
        drugs[did]["targets"] += d["targets"]
        drugs[did]["disease_links"] += d["disease_links"]
    drug_list = sorted(drugs.values(), key=lambda d: (d["name"].lower(), d["drug_id"]))

    # the map
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []

    def node(key: str, ntype: str, label: str, ref: dict[str, Any], **extra) -> str:
        nodes.setdefault(key, {"key": key, "type": ntype, "label": label, "ref": ref, "associated": True, **extra})
        return key

    def edge(a: str, b: str, kind: str, layer: str, **extra) -> dict[str, Any]:
        rec = {"source": a, "target": b, "kind": kind, **x.layer(layer), "share_alike": layer == SHARE_ALIKE, **extra}
        edges.append(rec)
        return rec

    disease = node("disease", "disease", view["disease_name"], {"disease_id": view["disease_id"]})
    target_ids = {t["gene_id"] for d in drug_list for t in d["targets"]}
    with_claims = {g["gene_id"] for g in genes if g["linked_claims"]} | {gid for s in claim_genes.values() for gid in s}
    with_claims_exact = (
        {g["gene_id"] for g in genes
         if any(c.get("disease_match", DISEASE_MATCH) == DISEASE_MATCH for c in g["linked_claims"])}
        | {gid for s in claim_genes_exact.values() for gid in s}
    )
    must = [g for g in genes if g["in_open_sources"] and (g["gene_id"] in with_claims or g["gene_id"] in target_ids)]
    must += [g for g in genes if not g["in_open_sources"]]
    must_ids = {g["gene_id"] for g in must}
    fill = [g for g in genes if g["in_open_sources"] and g["gene_id"] not in must_ids][:max(0, MAP_GENES - len(must))]
    drawn = sorted(must + fill, key=lambda g: (g["rank"] is None, g["rank"] or 0, g["gene_id"]))
    drawn_by_symbol: dict[str, dict[str, Any]] = {}
    for g in drawn:
        drawn_by_symbol.setdefault(g["symbol"], g)
    n_open = sum(g["in_open_sources"] for g in genes)
    n_rest = n_open - sum(g["in_open_sources"] for g in drawn)
    for g in drawn:
        k = node(f"g:{g['gene_id']}", "gene", g["symbol"], {"gene_id": g["gene_id"]})
        for layer in (OPEN, SHARE_ALIKE):
            if any(r["licence_layer"] == layer for r in g["rows"]):
                edge(disease, k, "association", layer, gene_id=g["gene_id"], weight=round(float(g["order_score"] or 0), 4))
    if n_rest:
        node("more", "more", f"{n_rest} more genes", {"table": "genes"}, n=n_rest)
    observed = {lk["claim_id"] for lk in links if lk["link_type"] == OBSERVED}
    claim_edge_index: dict[tuple[str, str, bool], dict[str, Any]] = {}
    claim_edge_matches: dict[tuple[str, str, bool], set[str]] = {}
    for cid in sorted(claim_genes):
        pid = x.claims[cid][0]
        pk = node(f"p:{pid}", "paper", papers[pid]["title"], {"paper_id": pid})
        is_obs = cid in observed
        for gid in sorted(claim_genes[cid]):
            gk = f"g:{gid}"
            if gk in nodes:
                ekey = (pk, gk, is_obs)
                claim_edge_matches.setdefault(ekey, set()).update(claim_gene_matches[(cid, gid)])
                existing = claim_edge_index.get(ekey)
                if existing is not None:
                    existing["claim_ids"].append(cid)
                else:
                    claim_edge_index[ekey] = edge(
                        pk, gk, "claim", claim_layer[cid], claim_ids=[cid],
                        **({"observed": True} if is_obs else {}),
                    )
    for ekey, rec in claim_edge_index.items():
        rec.update(_match_extra(claim_edge_matches[ekey]))
    regulation = []
    for r in view["parts"]["genes_regulating"]["rows"] + sa["regulation"]:
        name, has_id = (r["object_name"], True) if r["object_name"] else _term(reg, r["object_id"])
        rk = node(f"r:{r['object_id']}", "readout", name, {"readout_id": _scalar(r["object_id"])}, has_id=has_id)
        reg_match_extra = _match_extra(_row_matches(r))
        regulation.append({
            "readout": {"id": _scalar(r["object_id"]), "name": name, "has_registry_id": has_id, "type": r["object_type"]},
            "perturbed_gene": {"id": r["perturbed_gene_id"], "name": r["perturbed_gene_name"]},
            "perturbation_kind": r["perturbation_kind"], "disease_genes": list(r["disease_genes"]),
            "gene_grades": [{"grade": gr, "label": grade_phrase(gr, ", ".join(r["disease_genes"]))}
                            for gr in r["gene_grades"]],
            "predicate": r["predicate"], "predicate_label": plain(PREDICATES, r["predicate"], "predicate"),
            "direction": r["direction"], "direction_label": plain(DIRECTIONS, r["direction"], "direction"),
            "studied_no_effect": r["studied_no_effect"], "qualifiers": x.qualifiers(r["qualifiers"]),
            "claim_ids": list(r["claim_ids"]), **reg_match_extra, **x.layer(r["licence_layer"]), "_node": rk})
        for sym in r["disease_genes"]:
            g = drawn_by_symbol.get(sym)
            if g is not None:
                edge(f"g:{g['gene_id']}", rk, "claim", r["licence_layer"], claim_ids=list(r["claim_ids"]),
                     direction=r["direction"], **reg_match_extra)
    tissues = {}
    for kind, key, label in (("tissue", "tissues_affected", "tissue"), ("cell_type", "cell_types_affected", "cell type")):
        part = view["parts"][key]
        groups = {"affected": [], "studied_no_effect": []}
        for r in part["rows"] + part["studied_no_effect"] + sa[kind]:
            tk = node(f"t:{r['term_id']}", kind, r["term_name"], {"term_id": r["term_id"]})
            no = r["relation"] != "affects"
            tissue_match_extra = _match_extra(_row_matches(r))
            groups["studied_no_effect" if no else "affected"].append(
                {"term_id": r["term_id"], "name": r["term_name"], "claim_ids": list(r["claim_ids"]),
                 **tissue_match_extra,
                 **x.layer(r["licence_layer"]), "_node": tk})
            edge(disease, tk, "claim", r["licence_layer"], claim_ids=list(r["claim_ids"]),
                 **({"direction": "null"} if no else {}), **tissue_match_extra)
        tissues[kind] = {**groups, "modelled_in": [], "modelled_in_note": MODELLED_IN_NOTE}
        if not groups["affected"]:
            tissues[kind]["empty_reason"] = _why_no_row(view, kind, label)
    for d in drug_list:
        dk = node(f"d:{d['drug_id']}", "drug", d["name"], {"drug_id": d["drug_id"]})
        for layer in (OPEN, SHARE_ALIKE):
            if any(r["licence_layer"] == layer for r in d["disease_links"]):
                edge(dk, disease, "drug_disease", layer, drug_id=d["drug_id"])
        for t in d["targets"]:
            gk = f"g:{t['gene_id']}"
            if gk not in nodes:
                node(gk, "gene", t["symbol"] or t["gene_id"], {"gene_id": t["gene_id"]}, associated=False)
            edge(dk, gk, "drug_target", t["licence_layer"], drug_id=d["drug_id"], gene_id=t["gene_id"])

    order = {"disease": 0, "gene": 1, "more": 2, "readout": 3, "paper": 4, "tissue": 5, "cell_type": 6, "drug": 7}
    rank = {f"g:{g['gene_id']}": (g["rank"] or 10 ** 6) for g in genes}
    keys = sorted(nodes, key=lambda k: (order[nodes[k]["type"]], not nodes[k]["associated"], rank.get(k, 0),
                                        nodes[k]["label"].lower(), k))
    ids = {k: f"n{i}" for i, k in enumerate(keys)}
    pos = layout(nodes, [{**e, "sa": e["share_alike"]} for e in edges], keys)
    sa_drugs = {e["source"] for e in edges if e["share_alike"] and e["source"].startswith("d:")}
    map_nodes = []
    for k in keys:
        n = nodes[k]
        px, py, angle = pos[k]
        rec = {"id": ids[k], "type": n["type"], "type_label": TYPE_LABELS[n["type"]], "label": n["label"],
               "x": round(px, 1), "y": round(py, 1), "associated": n["associated"], "share_alike": k in sa_drugs,
               "ref": n["ref"]}
        if angle is not None:
            rec["angle"] = round(angle, 4)
        map_nodes.append(rec)
    map_edges = [{"id": f"e{i}", **{kk: v for kk, v in e.items() if kk not in ("source", "target")},
                  "kind_label": EDGE_KINDS[e["kind"]].split(" (")[0], "source": ids[e["source"]],
                  "target": ids[e["target"]]} for i, e in enumerate(edges)]

    def gene_out(g: dict[str, Any]) -> dict[str, Any]:
        out = {"gene_id": g["gene_id"], "symbol": g["symbol"], "rank": g["rank"], "in_open_sources": g["in_open_sources"],
               "sources": [{**x.source(r["source"], r["licence_layer"]), "score": r["score"],
                            "relationship_type": r["relationship_type"], "release": r["release"]} for r in g["rows"]],
               "linked_claims": [{"claim_id": c["claim_id"], "link_type": c["link_type"],
                                  "link_type_label": plain(LINK_TYPES, c["link_type"], "link type"),
                                  "grade": c["grade"], "grade_label": grade_phrase(c["grade"], g["symbol"]),
                                  "status": c["status"], "status_label": "proposed link",
                                  **({"disease_match": c["disease_match"],
                                      "disease_match_label": plain(DISEASE_MATCH_LABELS, c["disease_match"], "disease match")}
                                     if c.get("disease_match") in (DISEASE_MATCH_ALIAS, DISEASE_MATCH_PARENT) else {}),
                                  **(_as_recorded(c) if c["link_type"] == OBSERVED else {})}
                                 for c in g["linked_claims"]],
               "node": ids.get(f"g:{g['gene_id']}")}
        gene_only_list = gene_only_by_gene_id.get(g["gene_id"], [])
        if gene_only_list:
            out["gene_only_linked_claims"] = gene_only_list
        if g["order_source"] is not None:
            out["order"] = {"score": g["order_score"], "source": g["order_source"],
                            "source_name": sources.name(g["order_source"])}
        return out

    def drug_out(d: dict[str, Any]) -> dict[str, Any]:
        return {"drug_id": d["drug_id"], "name": d["name"], "name_as_given": d["name_as_given"],
                "in_open_sources": d["in_open_sources"], "node": ids[f"d:{d['drug_id']}"],
                "targets": [{"gene_id": t["gene_id"], "symbol": t["symbol"], "action": t["action"],
                             "action_label": plain(ACTIONS, t["action"], "drug action"),
                             "associated_with_disease": bool(t["target_associated_in_view"] or t["gene_id"] in by_id),
                             **x.source(t["source"], t["licence_layer"])} for t in d["targets"]],
                "disease_links": [{**x.source(r["source"], r["licence_layer"]), "stages": list(r["clinical_stages"] or []),
                                   "stage_labels": [plain(STAGES, s, "trial stage") for s in r["clinical_stages"] or []]}
                                  for r in d["disease_links"]]}

    genes_out = [gene_out(g) for g in genes]
    drugs_out = [drug_out(d) for d in drug_list]
    links_by_claim: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for lk in links:
        links_by_claim[lk["claim_id"]].append(lk)
    for c in claims:
        for lk in links_by_claim.get(c["claim_id"], ()):
            sources.use(lk["assertion"]["source"], lk["licence_layer"])
    sa_sources = sorted({s for s, layers in sources.used.items() if SHARE_ALIKE in layers})
    for r in regulation:
        r["node"] = ids[r.pop("_node")]
    for t in tissues.values():
        for group in ("affected", "studied_no_effect"):
            for r in t[group]:
                r["node"] = ids[r.pop("_node")]
    here = {c["claim_id"] for c in claims}
    two_paper_edges = list(view.get("two_paper_edges") or ())
    data = {
        "schema_version": SCHEMA_VERSION,
        "disease": {"id": view["disease_id"], "name": view["disease_name"]},
        "build": {"layers": [OPEN] + ([SHARE_ALIKE] if combined is not None else []),
                  "share_alike": combined is not None},
        "stats": {"genes_associated": n_open,
                  "claims_from_papers": view.get("n_claims_linked_exact", view["n_claims_linked"]),
                  "gene_only_claims": len({item["claim_id"] for item in gene_only_claims}),
                  "papers_read": view["n_papers"], "drugs": sum(d["in_open_sources"] for d in drug_list),
                  "tissues_and_cell_types": sum(
                      1 for kind in ("tissue", "cell_type")
                      for r in tissues[kind]["affected"]
                      if DISEASE_MATCH in _row_matches(r)
                  )},
        "share_alike_additions": {"genes": len(genes) - n_open, "drugs": sum(not d["in_open_sources"] for d in drug_list)},
        "coverage": {"genes_with_claims": sum(1 for g in genes if g["in_open_sources"] and g["gene_id"] in with_claims_exact),
                     "genes_associated": n_open},
        "gene_order": {"basis": GENE_ORDER_BASIS, "genes_without_score": sum(g["order_source"] is None for g in genes)},
        "genes": genes_out, "regulation": regulation,
        **({} if regulation else {"regulation_empty_reason": _why_no_row(view, "tissue", "effect")}), "tissues": tissues, "drugs": drugs_out, "claims": claims,
        **({"disease_context_claims": disease_context_claims} if disease_context_claims else {}),
        **({"gene_only_claims": gene_only_claims} if gene_only_claims else {}),
        **({"two_paper_edges": two_paper_edges} if two_paper_edges else {}),
        **({"open_questions": open_questions} if open_questions else {}),
        "entry_problem_claims": sorted({p["claim_id"] for p in view["entry_problems"]}),
        "papers": [{"paper_id": pid, "title": p["title"], "year": p["year"],
                    "journal": p.get("journal"), "contributor": p.get("contributor"),
                    "entry_rel": p.get("entry_rel"), "url": _href(p["url"]),
                    "licence": p["licence"] if isinstance(p["licence"], str) else None,
                    "quotes_permitted": quote_permitted(p["licence"], p["access_status"]), "retracted": p["retracted"],
                    "claims_on_page": len(here & set(p["claims"])),
                    "claims_in_paper": sum(1 for c in p["claims"].values() if c.get("claim_type") != "open_question")}
                   for pid, p in sorted(papers.items())],
        "sources": [{"source": "project", "source_name": "Claims, links and records written for this project",
                     "licence": PROJECT_LICENCE, "layers": [OPEN], "layer_labels": [LAYER_LABELS[OPEN]], "url": None,
                     "note": "The project's own contributions"}]
                   + [{"source": s, "source_name": sources.name(s), "licence": sources.terms(s),
                       "layers": sorted(sources.used[s], key=(OPEN, SHARE_ALIKE).index),
                       "layer_labels": [LAYER_LABELS[l] for l in sorted(sources.used[s], key=(OPEN, SHARE_ALIKE).index)],
                       "url": _href(sources.table[s]["url"]), "note": sources.table[s].get("note") or ""}
                      for s in sorted(sources.used, key=lambda s: sources.name(s).lower())],
        "share_alike_sources": [{"source": s, "source_name": sources.name(s), "licence": sources.terms(s)}
                                for s in sa_sources],
        "map": {"layout": LAYOUT, "max_associated_genes": MAP_GENES, "genes_not_drawn": n_rest,
                "selection": _selection_text(drawn, [g for g in genes if g["gene_id"] in with_claims], target_ids,
                                             n_rest, genes),
                "nodes": map_nodes, "edges": map_edges},
    }
    data["map"]["frame"] = _frame(map_nodes, data["share_alike_sources"])
    return data


def _selection_text(drawn, with_claims, target_ids, n_rest, genes) -> str:
    with_claim_ids = {g["gene_id"] for g in with_claims}
    n_claim = sum(1 for g in drawn if g["gene_id"] in with_claim_ids)
    n_target = sum(1 for g in drawn if g["gene_id"] in target_ids and g["in_open_sources"])
    n_fill = sum(1 for g in drawn if g["in_open_sources"]) - len({g["gene_id"] for g in drawn if g["in_open_sources"] and (
        g["gene_id"] in with_claim_ids or g["gene_id"] in target_ids)})
    return (f"The map draws every gene with a claim from a paper read here ({n_claim}), every associated gene a listed "
            f"drug acts on ({n_target}), and then the next strongest genes ({n_fill}), up to {MAP_GENES} associated "
            f"genes, ranked by the {GENE_ORDER_BASIS}. "
            + (f"The other {n_rest} associated genes are in the gene table. " if n_rest else "")
            + "Genes a drug acts on that the databases do not associate with the disease are drawn hollow.")


# ---------------------------------------------------------------- layout


def _spread(desired: list[float], gap: float) -> list[float]:
    """Positions on a line, in the order given, at least gap apart and as close to the desired values as possible."""
    blocks: list[list[float]] = []  # [start, count, sum of (desired - offset)]
    for i, d in enumerate(desired):
        blocks.append([i, 1, d])
        while len(blocks) > 1:
            s1, c1, t1 = blocks[-2]
            s2, c2, t2 = blocks[-1]
            if t1 / c1 + c1 * gap <= t2 / c2:
                break
            blocks[-2] = [s1, c1 + c2, t1 + t2 - c2 * c1 * gap]
            blocks.pop()
    out = []
    for s, c, t in blocks:
        out += [t / c + j * gap for j in range(int(c))]
    return out


def _ring(items: list[tuple[str, float]], radius: float, lo: float | None = None,
          hi: float | None = None) -> tuple[dict[str, float], float]:
    """Angles for items on a ring, near their desired angles, at least DMIN apart; grows the radius when needed.
    With lo and hi, items are spread evenly over that arc instead."""
    if not items:
        return {}, radius
    while True:
        gap = DMIN / radius * 1.05
        if lo is not None:
            span = hi - lo
            step = span / len(items)
            if step >= gap:
                return {k: lo + step * (i + 0.5) for i, (k, _) in enumerate(items)}, radius
        else:
            srt = sorted(items, key=lambda kv: (kv[1] % (2 * math.pi), kv[0]))
            angles = [a % (2 * math.pi) for _, a in srt]
            if len(srt) * gap <= 2 * math.pi:
                gaps = [angles[i + 1] - angles[i] for i in range(len(angles) - 1)]
                gaps.append(angles[0] + 2 * math.pi - angles[-1])
                cut = (max(range(len(gaps)), key=lambda i: (gaps[i], -i)) + 1) % len(angles)
                order = srt[cut:] + srt[:cut]
                line = [order[0][1] % (2 * math.pi)]
                for _, a in order[1:]:
                    a = a % (2 * math.pi)
                    while a < line[-1]:
                        a += 2 * math.pi
                    line.append(a)
                placed = _spread(line, gap)
                if placed[-1] - placed[0] <= 2 * math.pi - gap:
                    return {k: p for (k, _), p in zip(order, placed)}, radius
        radius *= 1.15


LAYOUT = "columns"
COLUMNS = {"disease": 0, "tissue": 1, "cell_type": 1, "gene": 2, "more": 2, "drug": 3, "readout": 4, "paper": 4}
COLUMN_LABELS = ("Disease", "Tissues and cell types", "Genes", "Drugs", "What perturbing a gene changes; papers")
COLUMN_GAP, ROW_GAP = 270.0, 24.0


def layout(nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]],
           keys: list[str]) -> dict[str, tuple[float, float, float | None]]:
    """Positions for every node from the layout named by LAYOUT ("columns", the default, or "radial")."""
    return (layout_columns if LAYOUT == "columns" else layout_radial)(nodes, edges, keys)


def _check_apart(pos: dict[str, tuple], keys: list[str]) -> None:
    missing = set(keys) - set(pos)
    if missing:
        raise ValueError(f"layout has no place for nodes {sorted(missing)}")
    dmin = DMIN
    dmin_tol = dmin - 1e-6
    inv = 1.0 / dmin
    hypot = math.hypot
    floor = math.floor
    grid: dict[tuple[int, int], Any] = {}
    grid_get = grid.get
    offs = (-1, 0, 1)
    for k in keys:
        p = pos[k]
        x, y = p[0], p[1]
        gx = floor(x * inv)
        gy = floor(y * inv)
        for dx in offs:
            nx = gx + dx
            for dy in offs:
                cell = grid_get((nx, gy + dy))
                if cell is None:
                    continue
                if type(cell) is list:
                    for other, ox, oy in cell:
                        if hypot(x - ox, y - oy) < dmin_tol:
                            raise ValueError(f"layout put {other} and {k} closer than {dmin}")
                else:
                    other, ox, oy = cell
                    if hypot(x - ox, y - oy) < dmin_tol:
                        raise ValueError(f"layout put {other} and {k} closer than {dmin}")
        ck = (gx, gy)
        prev = grid_get(ck)
        item = (k, x, y)
        if prev is None:
            grid[ck] = item
        elif type(prev) is list:
            prev.append(item)
        else:
            grid[ck] = [prev, item]


def layout_columns(nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]],
                   keys: list[str]) -> dict[str, tuple[float, float, None]]:
    """Positions (x, y, None) in five columns, left to right: the disease; tissues and cell types; genes; drugs;
    readouts and papers. Genes keep the order of keys (associated genes by rank, then the "more genes" node, then genes
    not associated with the disease). Every other node sits as near as it can to the mean height of the nodes it links
    to, at least ROW_GAP from its column neighbours. Drugs with a share-alike row sit together below the other drugs.
    The same input gives the same positions."""
    by_type: dict[str, list[str]] = {}
    for k in keys:
        by_type.setdefault(nodes[k]["type"], []).append(k)
    neighbours: dict[str, list[str]] = {k: [] for k in keys}
    sa_nodes = set()
    for ed in edges:
        neighbours[ed["source"]].append(ed["target"])
        neighbours[ed["target"]].append(ed["source"])
        if ed.get("sa"):
            sa_nodes |= {ed["source"], ed["target"]}
    pos: dict[str, tuple[float, float, None]] = {}
    genes = ([k for k in by_type.get("gene", []) if nodes[k].get("associated", True)] + by_type.get("more", []))
    others = [k for k in by_type.get("gene", []) if not nodes[k].get("associated", True)]
    y = 0.0
    for i, k in enumerate(genes + others):
        if others and k == others[0]:
            y += ROW_GAP
        pos[k] = (COLUMNS["gene"] * COLUMN_GAP, y, None)
        y += ROW_GAP
    centre = (y - ROW_GAP) / 2 if genes or others else 0.0
    for k in by_type.get("disease", []):
        pos[k] = (0.0, centre, None)

    key_index = {k: i for i, k in enumerate(keys)}

    def want(k: str) -> float:
        ys = [pos[n][1] for n in neighbours[k] if n in pos and nodes[n]["type"] != "disease"]
        return sum(ys) / len(ys) if ys else centre

    def column(ks: list[str], col: int, floor: float | None = None) -> None:
        if not ks:
            return
        ordered = sorted(ks, key=lambda k: (want(k), key_index[k]))
        placed = _spread([want(k) for k in ordered], ROW_GAP)
        shift = max(0.0, floor - placed[0]) if floor is not None else 0.0
        for k, yy in zip(ordered, placed):
            pos[k] = (col * COLUMN_GAP, yy + shift, None)

    column(by_type.get("tissue", []) + by_type.get("cell_type", []), 1)
    column(by_type.get("readout", []) + by_type.get("paper", []), 4)
    drugs = by_type.get("drug", [])
    plain_drugs = [k for k in drugs if k not in sa_nodes]
    sa_drugs = [k for k in drugs if k in sa_nodes]
    column(plain_drugs, 3)
    floor = max((pos[k][1] for k in plain_drugs), default=None)
    column(sa_drugs, 3, None if floor is None else floor + 3 * ROW_GAP)
    _check_apart(pos, keys)
    return pos


def layout_radial(nodes: dict[str, dict[str, Any]], edges: list[dict[str, Any]],
                  keys: list[str]) -> dict[str, tuple[float, float, float]]:
    """Positions (x, y, angle) for every node on rings, the same for the same input.

    The disease sits at the centre. Drugs with no target, tissues and cell types sit on an inner ring. Associated genes
    sit on the main ring in rank order, clockwise from the top, skipping a gap at the bottom that holds
    drugs whose targets are not associated with the disease. Genes not associated with the disease sit on a ring
    outside the main one, and readouts, papers and drugs with targets on the outermost ring, each near the genes it
    links to. Every ring keeps its nodes at least DMIN apart, and rings are further apart than that."""
    by_type: dict[str, list[str]] = {}
    for k in keys:
        by_type.setdefault(nodes[k]["type"], []).append(k)
    neighbours: dict[str, list[str]] = {k: [] for k in keys}
    for e in edges:
        neighbours[e["source"]].append(e["target"])
        neighbours[e["target"]].append(e["source"])
    targeted = {e["source"] for e in edges if e["kind"] == "drug_target"}

    pos: dict[str, tuple[float, float, float]] = {k: (0.0, 0.0, 0.0) for k in by_type.get("disease", [])}
    main = [k for k in by_type.get("gene", []) if nodes[k].get("associated")] + by_type.get("more", [])
    main_arc = (0.0, 1.6 * math.pi)
    inner = ([k for k in by_type.get("drug", []) if k not in targeted] + by_type.get("tissue", [])
             + by_type.get("cell_type", []))
    r_inner = 150.0
    inner_angles, r_inner = _ring([(k, 0.0) for k in inner], r_inner, -math.pi, math.pi)
    r_main = max(320.0, r_inner + 190.0)
    main_angles, r_main = _ring([(k, 0.0) for k in main], r_main, *main_arc)
    main_angles = {k: a if a < 0.8 * math.pi else a + 0.4 * math.pi for k, a in main_angles.items()}

    def mean_angle(angles: list[float], default: float) -> float:
        if not angles:
            return default
        return math.atan2(sum(math.sin(a) for a in angles), sum(math.cos(a) for a in angles))

    drugs_t = [k for k in by_type.get("drug", []) if k in targeted]
    unassoc_drugs = [k for k in drugs_t if not any(n in main_angles for n in neighbours[k])]
    bottom = (0.8 * math.pi, 1.2 * math.pi)
    slot = {k: bottom[0] + (bottom[1] - bottom[0]) * (i + 0.5) / len(unassoc_drugs)
            for i, k in enumerate(unassoc_drugs)}
    drug_want = {k: slot.get(k, mean_angle([main_angles[n] for n in neighbours[k] if n in main_angles], math.pi))
                 for k in drugs_t}
    second = [k for k in by_type.get("gene", []) if not nodes[k].get("associated")]
    second_want = [(k, mean_angle([drug_want[n] for n in neighbours[k] if n in drug_want], math.pi)) for k in second]
    r_second = r_main + 170.0
    second_angles, r_second = _ring(second_want, r_second)
    outer_want = []
    for k in by_type.get("readout", []) + by_type.get("paper", []):
        outer_want.append((k, mean_angle([main_angles[n] for n in neighbours[k] if n in main_angles], 0.0)))
    for k in drugs_t:
        near = [main_angles.get(n, second_angles.get(n)) for n in neighbours[k]]
        outer_want.append((k, mean_angle([a for a in near if a is not None], drug_want[k])))
    r_outer = (r_second if second_angles else r_main) + 170.0
    outer_angles, r_outer = _ring(outer_want, r_outer)

    for angles, r in ((inner_angles, r_inner), (main_angles, r_main), (second_angles, r_second),
                      (outer_angles, r_outer)):
        for k, a in angles.items():
            pos[k] = (r * math.sin(a), -r * math.cos(a), a)
    _check_apart(pos, keys)
    return pos


# ---------------------------------------------------------------- rendering


def e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _href(url: Any) -> str | None:
    """A URL safe for an href: https only, or an anchor on the page."""
    if isinstance(url, str) and (re.fullmatch(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*)?", url)
                                 or re.fullmatch(r"#[A-Za-z0-9_-]+", url)):
        return url
    return None


def _link(url: Any, text: str) -> str:
    h = _href(url)
    return f'<a href="{e(h)}">{e(text)}</a>' if h else e(text)


def json_for_script(obj: Any) -> str:
    """JSON text that is safe inside a script element."""
    text = json.dumps(obj, ensure_ascii=False, sort_keys=False, separators=(",", ":"), allow_nan=False)
    return (text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


TOKENS = """
:root{color-scheme:light dark;
--bg:#FAF9F5;--inset:#F2F0E8;--line:#DDD9CE;--fg:#1A1916;--mute:#636058;--accent:#1E4D3B;
--down:#1D5B8C;--up:#B54526;--ok-fg:#1E6B45;--ok-bg:#EAF4EE;--prop-fg:#8A5A00;--prop-bg:#FDF6E3;
--bad-fg:#A3262A;--bad-bg:#FBEAEA;--focus:#1D5B8C;--edge:#A8A397;
--c-disease:#1A1916;--c-gene:#1E4D3B;--c-drug:#8A5A00;--c-tissue:#7A4E8C;--c-cell_type:#7A4E8C;
--c-readout:#1D5B8C;--c-paper:#636058;--c-claim:#8A5A00;--c-sa:#C9B88A;
--serif:"Source Serif 4","Newsreader",Georgia,"Times New Roman",serif;
--sans:"IBM Plex Sans","Inter",system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
--mono:"IBM Plex Mono","JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
--fs-body:15px;--fs-small:13px;--fs-tiny:12px;--fs-h1:2.1rem;--fs-h2:1.4rem;--fs-num:2.2rem;--fs-map:12px;
--gap:1rem;--gap-l:2.2rem;--radius:2px;--max:82rem;--map-h:76vh;--map-min:440px}
@media (prefers-color-scheme:dark){:root{
--bg:#111211;--inset:#191B19;--line:#2A2D2A;--fg:#E8E6DF;--mute:#8E8D86;--accent:#5BA37A;
--down:#6BA3D6;--up:#D96B4F;--ok-fg:#5BA37A;--ok-bg:#16251C;--prop-fg:#D99B38;--prop-bg:#2A2214;
--bad-fg:#D96B4F;--bad-bg:#2C1814;--focus:#6BA3D6;--edge:#55584F;
--c-disease:#E8E6DF;--c-gene:#5BA37A;--c-drug:#D99B38;--c-tissue:#B58FC4;--c-cell_type:#B58FC4;
--c-readout:#6BA3D6;--c-paper:#8E8D86;--c-claim:#D99B38;--c-sa:#5C5338}}
"""

CSS = """
*{box-sizing:border-box}
[hidden]{display:none!important}
html{scroll-behavior:smooth}
@media (prefers-reduced-motion:reduce){html{scroll-behavior:auto}*{transition:none!important}}
body{margin:0;background:var(--bg);color:var(--fg);font:var(--fs-body)/1.55 var(--sans);overflow-wrap:anywhere}
h1,h2,h3{font-family:var(--serif);font-weight:600}
.mono,code{font-family:var(--mono);font-variant-numeric:tabular-nums}
a{color:var(--accent)}
:focus-visible{outline:3px solid var(--focus);outline-offset:2px}
.top{position:sticky;top:0;z-index:5;display:flex;flex-wrap:wrap;gap:.4rem 1.2rem;align-items:center;
padding:.5rem var(--gap);background:var(--bg);border-bottom:1px solid var(--line)}
.top .name{font-family:var(--serif);font-weight:700;color:var(--fg);text-decoration:none}
.top .mark-preview{background:var(--prop-bg);color:var(--prop-fg);border:1px solid var(--prop-fg);font-size:var(--fs-small);padding:0 .45rem;border-radius:var(--radius)}
.top nav{display:flex;flex-wrap:wrap;gap:.2rem .9rem;font-size:var(--fs-small)}
main{max-width:var(--max);margin:0 auto;padding:0 var(--gap) 3rem}
h1{font-size:var(--fs-h1);line-height:1.2;margin:var(--gap-l) 0 .2rem}
h2{font-size:var(--fs-h2);margin:var(--gap-l) 0 .3rem}
.lead{font-size:1.1rem;max-width:70ch;margin:.4rem 0}
.caveat,.meta,.note,.empty{color:var(--mute);font-size:var(--fs-small);max-width:80ch}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(9.5rem,1fr));gap:var(--gap);margin:var(--gap) 0;padding:0}
.tiles div{border:1px solid var(--line);border-radius:var(--radius);padding:.6rem .9rem}
.tiles dd{margin:0;font-size:var(--fs-num);font-weight:700;line-height:1.1;font-variant-numeric:tabular-nums}
.tiles dt{font-size:var(--fs-small);color:var(--mute)}
.bar{height:6px;background:var(--line);border:1px solid var(--line);border-radius:var(--radius);overflow:hidden;max-width:40rem}
.bar span{display:block;height:100%;min-width:3px;background:var(--accent)}
.map-wrap{display:grid;grid-template-columns:minmax(0,1fr) 22rem;gap:var(--gap);align-items:start}
@media (max-width:900px){.map-wrap{grid-template-columns:1fr}}
.map-box{position:relative;border:1px solid var(--line);border-radius:var(--radius);background:var(--bg)}
#map-svg{display:block;width:100%;height:var(--map-h);min-height:var(--map-min);touch-action:none;font-family:var(--sans)}
.controls{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin:.5rem 0}
.controls button,.chips button{font:inherit;font-size:var(--fs-small);padding:.25rem .6rem;border:1px solid var(--line);
border-radius:var(--radius);background:var(--bg);color:var(--fg);cursor:pointer}
.chips{display:flex;flex-wrap:wrap;gap:.35rem;margin:.3rem 0}
.chips button[aria-pressed=false]{opacity:.55;text-decoration:line-through}
.search{position:relative}
.search input{font:inherit;padding:.3rem .5rem;width:16rem;max-width:100%;border:1px solid var(--line);border-radius:var(--radius);
background:var(--bg);color:var(--fg)}
.search ul{position:absolute;z-index:4;list-style:none;margin:0;padding:0;background:var(--bg);border:1px solid var(--line);
width:100%;max-height:16rem;overflow:auto}
.search li button{display:block;width:100%;text-align:left;font:inherit;padding:.3rem .5rem;border:0;background:none;color:var(--fg)}
.legend{display:flex;flex-wrap:wrap;gap:.3rem 1.2rem;font-size:var(--fs-small);margin:.4rem 0;padding:0;list-style:none}
.legend li{display:flex;align-items:center;gap:.35rem}
.panel{border:1px solid var(--line);border-radius:var(--radius);padding:.8rem;max-height:var(--map-h);overflow:auto}
.panel h3{margin:.1rem 0 .3rem}.panel h4{margin:.8rem 0 .2rem;font-size:var(--fs-small)}
.panel ul{padding-left:1.1rem;margin:.2rem 0}.panel li{margin:.3rem 0}
.panel li button{font:inherit;color:var(--accent);background:none;border:0;padding:0;text-align:left;cursor:pointer;text-decoration:underline}
.mark{display:inline-block;font-size:var(--fs-tiny);background:var(--inset);border:1px solid var(--line);padding:0 .35rem;
margin:.1rem .2rem 0 0;border-radius:var(--radius);color:var(--mute)}
.mark.sa{border-color:var(--c-sa);background:var(--inset)}
.mark.proposed{color:var(--prop-fg);background:var(--prop-bg);border-color:var(--prop-fg)}
blockquote{margin:.3rem 0;padding-left:.7rem;border-left:3px solid var(--line)}
.wrap{overflow:auto;max-width:100%;max-height:70vh;border:1px solid var(--line);border-radius:var(--radius)}
table{border-collapse:collapse;width:100%;font-size:var(--fs-small);line-height:1.4}
th,td{border-bottom:1px solid var(--line);padding:.35rem .55rem;text-align:left;vertical-align:top}
th{background:var(--inset);position:sticky;top:0}
th button{font:inherit;font-weight:700;background:none;border:0;padding:0;color:var(--fg);cursor:pointer}
th[aria-sort=ascending] button::after{content:" \\2191"}th[aria-sort=descending] button::after{content:" \\2193"}
.claim{padding:.6rem 0;border-bottom:1px solid var(--line);max-width:90ch}.claim p{margin:.2rem 0}
.sentence{font-weight:600}
footer{margin-top:3rem;color:var(--mute);font-size:var(--fs-small)}
svg .edge .line{fill:none;stroke:var(--edge)}
svg .edge .hit{fill:none;stroke:transparent;stroke-width:10;cursor:pointer}
svg .edge .halo{fill:none;stroke:var(--c-sa);stroke-opacity:.45;stroke-width:7}
svg .k-claim .line{stroke:var(--c-claim);stroke-dasharray:6 3}
svg .k-claim.et-tissue .line,svg .k-claim.et-cell_type .line{stroke-dasharray:none}
svg .k-claim.et-tissue.dir-null .line,svg .k-claim.et-cell_type.dir-null .line{stroke-dasharray:2 3}
svg .dir-increase .line{stroke:var(--up)}svg .dir-decrease .line{stroke:var(--down)}
svg .dir-increase .dir{fill:var(--up)}svg .dir-decrease .dir{fill:var(--down)}
svg .inset rect{fill:var(--inset);stroke:var(--line)}svg .inset-label{font-size:var(--fs-tiny);fill:var(--mute)}
svg .col-empty{font-size:var(--fs-tiny);fill:var(--mute)}
svg .col-head{font-family:var(--serif);font-size:14px;font-weight:600;fill:var(--fg)}
svg .k-drug_target .line{stroke:var(--c-drug);stroke-dasharray:2 3}
svg .k-drug_disease .line{stroke:var(--c-drug);stroke-dasharray:10 3 2 3}
svg .dir{font-size:13px;font-weight:700;fill:var(--c-claim);text-anchor:middle;dominant-baseline:central}
svg .node{cursor:pointer}
svg .shape{stroke:var(--bg);stroke-width:1.5}
.t-disease .shape{fill:var(--c-disease)}.t-gene .shape{fill:var(--c-gene)}.t-drug .shape{fill:var(--c-drug)}
.t-tissue .shape{fill:var(--c-tissue)}.t-cell_type .shape{fill:var(--c-cell_type)}.t-readout .shape{fill:var(--c-readout)}
.t-paper .shape{fill:var(--c-paper)}.t-more .shape{fill:var(--bg);stroke:var(--c-gene);stroke-dasharray:3 2}
svg .hollow .shape{fill:var(--bg);stroke:var(--c-gene);stroke-width:2}
svg .lbl{font-size:var(--fs-map);fill:var(--fg);paint-order:stroke;stroke:var(--bg);stroke-width:3px}
svg .t-disease .lbl{font-size:14px;font-weight:700}
svg.dim .node:not(.hl),svg.dim .edge:not(.hl){opacity:.18}
svg .node.sel .shape{stroke:var(--fg);stroke-width:3}
svg .edge.sel .line{stroke-width:4!important}
svg .node:focus{outline:none}svg .node:focus-visible .shape{stroke:var(--focus);stroke-width:4}
@media (max-width:600px){:root{--fs-h1:1.5rem;--fs-num:1.8rem;--map-h:60vh}}
"""

SCRIPT = r"""
(function(){
'use strict';
var dataEl=document.getElementById('map-data'),svg=document.getElementById('map-svg');
var panel=document.getElementById('map-panel'),body=document.getElementById('map-panel-body');
if(!dataEl||!svg||!panel||!body||!svg.createSVGPoint)return;
var data;try{data=JSON.parse(dataEl.textContent);}catch(err){return;}
if(!data||!data.nodes||!data.edges||!data.viewBox)return;
var nodes={},edges={},adj={},i;
for(i=0;i<data.nodes.length;i++){nodes[data.nodes[i].id]=data.nodes[i];adj[data.nodes[i].id]=[];}
for(i=0;i<data.edges.length;i++){var ed=data.edges[i];edges[ed.id]=ed;
if(adj[ed.source])adj[ed.source].push(ed.id);if(adj[ed.target])adj[ed.target].push(ed.id);}
var shown=document.querySelectorAll('[data-needs-script]');
for(i=0;i<shown.length;i++)shown[i].hidden=false;
var home=data.viewBox.slice(),vb=home.slice();
function setVB(){svg.setAttribute('viewBox',vb.join(' '));}
function zoomBy(f,cx,cy){if(cx===undefined){cx=vb[0]+vb[2]/2;cy=vb[1]+vb[3]/2;}
var w=vb[2]/f;if(w<home[2]/16||w>home[2]*3)return;
vb=[cx-(cx-vb[0])/f,cy-(cy-vb[1])/f,w,vb[3]/f];setVB();}
function panBy(dx,dy){vb[0]+=dx;vb[1]+=dy;setVB();}
function scale(){var m=svg.getScreenCTM();return m&&m.a?1/m.a:1;}
function toSvg(x,y){var m=svg.getScreenCTM();if(!m)return[vb[0]+vb[2]/2,vb[1]+vb[3]/2];
var p=svg.createSVGPoint();p.x=x;p.y=y;p=p.matrixTransform(m.inverse());return[p.x,p.y];}
function centreOn(id){var n=nodes[id];if(!n)return;var w=Math.min(vb[2],home[2]/2),h=Math.min(vb[3],home[3]/2);
vb=[n.x-w/2,n.y-h/2,w,h];setVB();}
function nodeEl(id){return svg.querySelector('[data-node="'+id+'"]');}
function edgeEl(id){return svg.querySelector('[data-edge="'+id+'"]');}
var lit=[];
function light(el){if(el){el.classList.add('hl');lit.push(el);}}
function clearLight(){for(var j=0;j<lit.length;j++)lit[j].classList.remove('hl');lit=[];svg.classList.remove('dim');}
function highlightNode(id){clearLight();if(!nodes[id])return;svg.classList.add('dim');
var seen={},front=[id],depth=nodes[id].type==='disease'?1:2;seen[id]=true;light(nodeEl(id));
for(var d=0;d<depth;d++){var next=[];
for(var f=0;f<front.length;f++){var n=front[f];if(d>0&&nodes[n].type==='disease')continue;
var list=adj[n]||[];for(var j=0;j<list.length;j++){var x=edges[list[j]];light(edgeEl(x.id));
var o=x.source===n?x.target:x.source;if(!seen[o]){seen[o]=true;light(nodeEl(o));next.push(o);}}}
front=next;}}
function highlightEdge(id){clearLight();var x=edges[id];if(!x)return;svg.classList.add('dim');light(edgeEl(id));
light(nodeEl(x.source));light(nodeEl(x.target));}
var selected=null;
function okHref(h){return typeof h==='string'&&(/^https:\/\/[^\s"'<>]+$/.test(h)||/^#[A-Za-z0-9_-]+$/.test(h));}
function add(parent,tag,text,cls){var el=document.createElement(tag);if(text!==undefined&&text!==null)el.textContent=String(text);
if(cls)el.className=cls;parent.appendChild(el);return el;}
function renderItem(ul,it){var li=add(ul,'li');
if(it.edge||it.node){var b=add(li,'button',it.text);b.type='button';
b.addEventListener('click',function(){if(it.edge){selectEdge(it.edge,true);var c=document.getElementById('map-panel-close');
if(c)c.focus();}else selectNode(it.node,true);});}
else{add(li,'span',it.text);}
if(it.quote){add(li,'blockquote',it.quote);}
if(it.note){add(li,'div',it.note,'note');}
if(it.paper){var pp=add(li,'div','','note');if(okHref(it.href)){var a=add(pp,'a',it.paper);a.href=it.href;}else{pp.textContent=it.paper;}}
if(it.where){add(li,'div',it.where,'note');}
if(it.status){add(li,'span',it.status,'mark proposed');}
if(it.marks){for(var j=0;j<it.marks.length;j++)add(li,'span',it.marks[j],'mark');}
if(it.anchor&&okHref(it.anchor)){var d=add(li,'div','','note');var a2=add(d,'a','In the claims list');a2.href=it.anchor;}}
function render(p){body.textContent='';if(!p)return;add(body,'h3',p.title);
var j,k;for(j=0;j<(p.lines||[]).length;j++)add(body,'p',p.lines[j]);
if(p.href&&okHref(p.href)){var a=add(add(body,'p'),'a',p.link_text||p.href);a.href=p.href;}
for(j=0;j<(p.sections||[]).length;j++){var s=p.sections[j];add(body,'h4',s.heading);var ul=add(body,'ul');
for(k=0;k<(s.items||[]).length;k++)renderItem(ul,s.items[k]);}
panel.hidden=false;}
function unselect(){var olds=svg.querySelectorAll('.sel');for(var j=0;j<olds.length;j++)olds[j].classList.remove('sel');}
function selectNode(id,fromPanel){var n=nodes[id];if(!n)return;unselect();var el=nodeEl(id);if(el)el.classList.add('sel');
selected={node:id};render(n.panel);highlightNode(id);if(fromPanel){centreOn(id);if(el)el.focus();}}
function selectEdge(id,fromPanel){var x=edges[id];if(!x)return;unselect();var el=edgeEl(id);if(el)el.classList.add('sel');
selected={edge:id};render(x.panel);highlightEdge(id);}
function closePanel(){var back=selected&&selected.node?nodeEl(selected.node):null;selected=null;unselect();clearLight();
body.textContent='';var p=add(body,'p','Select a node or a link to see its evidence.','note');panel.hidden=false;if(back)back.focus();}
var moved=false,pointers={},count=0;
svg.addEventListener('pointerdown',function(ev){if(ev.pointerType==='mouse'&&ev.button!==0)return;
pointers[ev.pointerId]={x:ev.clientX,y:ev.clientY};count=Object.keys(pointers).length;moved=false;});
window.addEventListener('pointermove',function(ev){var p=pointers[ev.pointerId];if(!p)return;var ids=Object.keys(pointers);
if(ids.length===1){var dx=ev.clientX-p.x,dy=ev.clientY-p.y;if(!moved&&Math.abs(dx)+Math.abs(dy)<4)return;moved=true;
var s=scale();panBy(-dx*s,-dy*s);p.x=ev.clientX;p.y=ev.clientY;}
else if(ids.length===2){var a=pointers[ids[0]],b=pointers[ids[1]];var d0=Math.sqrt(Math.pow(a.x-b.x,2)+Math.pow(a.y-b.y,2));
p.x=ev.clientX;p.y=ev.clientY;var d1=Math.sqrt(Math.pow(a.x-b.x,2)+Math.pow(a.y-b.y,2));
if(d0>0&&d1>0){moved=true;var c=toSvg((a.x+b.x)/2,(a.y+b.y)/2);zoomBy(d1/d0,c[0],c[1]);}}});
function up(ev){delete pointers[ev.pointerId];}
window.addEventListener('pointerup',up);window.addEventListener('pointercancel',up);
svg.addEventListener('wheel',function(ev){if(!(ev.ctrlKey||ev.metaKey||svg.contains(document.activeElement)))return;
ev.preventDefault();var c=toSvg(ev.clientX,ev.clientY);zoomBy(ev.deltaY<0?1.2:1/1.2,c[0],c[1]);},{passive:false});
svg.addEventListener('click',function(ev){if(moved){moved=false;return;}
var t=ev.target&&ev.target.closest?ev.target.closest('[data-node],[data-edge]'):null;if(!t)return;
if(t.getAttribute('data-node')){if(t.tagName.toLowerCase()==='a')return;selectNode(t.getAttribute('data-node'));}
else selectEdge(t.getAttribute('data-edge'));});
svg.addEventListener('mouseover',function(ev){if(selected)return;var t=ev.target&&ev.target.closest?ev.target.closest('[data-node]'):null;
if(t)highlightNode(t.getAttribute('data-node'));});
svg.addEventListener('mouseout',function(ev){if(!selected)clearLight();});
svg.addEventListener('focusout',function(ev){if(!selected&&!(ev.relatedTarget&&svg.contains(ev.relatedTarget)))clearLight();});
svg.addEventListener('focusin',function(ev){var t=ev.target&&ev.target.closest?ev.target.closest('[data-node]'):null;
if(t&&!selected)highlightNode(t.getAttribute('data-node'));});
svg.addEventListener('keydown',function(ev){var t=ev.target&&ev.target.closest?ev.target.closest('[data-node]'):null;
var s=vb[2]/10;
if((ev.key==='Enter'||ev.key===' ')&&t&&t.tagName.toLowerCase()!=='a'){ev.preventDefault();selectNode(t.getAttribute('data-node'));}
else if(ev.key==='ArrowLeft'){ev.preventDefault();panBy(-s,0);}else if(ev.key==='ArrowRight'){ev.preventDefault();panBy(s,0);}
else if(ev.key==='ArrowUp'){ev.preventDefault();panBy(0,-s);}else if(ev.key==='ArrowDown'){ev.preventDefault();panBy(0,s);}
else if(ev.key==='+'||ev.key==='='){ev.preventDefault();zoomBy(1.25);}else if(ev.key==='-'||ev.key==='_'){ev.preventDefault();zoomBy(1/1.25);}});
document.addEventListener('keydown',function(ev){var tag=(ev.target&&ev.target.tagName||'').toLowerCase();
if(ev.key==='Escape'){if(results)results.hidden=true;if(selected)closePanel();return;}
if(ev.key==='/'&&tag!=='input'&&tag!=='textarea'&&!ev.ctrlKey&&!ev.metaKey&&search){ev.preventDefault();search.focus();}});
function on(id,fn){var el=document.getElementById(id);if(el)el.addEventListener('click',fn);}
on('map-zoom-in',function(){zoomBy(1.25);});on('map-zoom-out',function(){zoomBy(1/1.25);});
on('map-reset',function(){vb=home.slice();setVB();if(!selected)clearLight();});
on('map-panel-close',closePanel);
var chips=document.querySelectorAll('[data-chip]');
for(i=0;i<chips.length;i++){chips[i].addEventListener('click',function(){var on=this.getAttribute('aria-pressed')!=='false';
this.setAttribute('aria-pressed',on?'false':'true');svg.classList.toggle('hide-'+this.getAttribute('data-chip'),on);});}
var search=document.getElementById('map-search'),results=document.getElementById('map-search-results');
function pick(id){if(results)results.hidden=true;centreOn(id);selectNode(id);var el=nodeEl(id);if(el)el.focus();}
if(search&&results){search.addEventListener('input',function(){var q=search.value.toLowerCase().trim();results.textContent='';
if(!q){results.hidden=true;return;}var n=0;
for(var j=0;j<data.nodes.length&&n<10;j++){var nd=data.nodes[j];if(nd.type==='more')continue;
if(String(nd.label).toLowerCase().indexOf(q)<0)continue;n++;
var b=add(add(results,'li'),'button',nd.label+' ('+nd.type_label+')');b.type='button';
b.setAttribute('data-pick',nd.id);b.addEventListener('click',function(){pick(this.getAttribute('data-pick'));});}
if(!n)add(results,'li','No match','note');results.hidden=false;});
search.addEventListener('keydown',function(ev){if(ev.key==='Enter'){ev.preventDefault();
var first=results.querySelector('[data-pick]');if(first)pick(first.getAttribute('data-pick'));}});}
var focusLinks=document.querySelectorAll('[data-focus]');
for(i=0;i<focusLinks.length;i++){focusLinks[i].addEventListener('click',function(){var id=this.getAttribute('data-focus');
if(nodes[id]){centreOn(id);selectNode(id);}});}
closePanel();
})();
(function(){
'use strict';
var t=document.getElementById('genes'),f=document.getElementById('gene-filter');if(!t||!f||!t.tBodies[0])return;
var tb=t.tBodies[0],rows=Array.prototype.slice.call(tb.rows),orig=rows.slice();
f.addEventListener('input',function(){var q=f.value.toLowerCase().trim();
for(var i=0;i<rows.length;i++)rows[i].hidden=q!==''&&(rows[i].getAttribute('data-filter')||'').indexOf(q)<0;});
var heads=t.tHead.rows[0].cells;
Array.prototype.forEach.call(heads,function(th,col){var b=th.querySelector('button');if(!b)return;
b.addEventListener('click',function(){var num=th.getAttribute('data-type')==='num',cur=th.getAttribute('aria-sort')||'none';
var next=cur==='none'?(num?'descending':'ascending'):(cur===(num?'descending':'ascending')?(num?'ascending':'descending'):'none');
Array.prototype.forEach.call(heads,function(h){if(h.querySelector('button'))h.setAttribute('aria-sort','none');});
th.setAttribute('aria-sort',next);
if(next==='none'){rows=orig.slice();}else{var dir=next==='ascending'?1:-1;
rows.sort(function(a,b){var x=a.cells[col].getAttribute('data-v')||'',y=b.cells[col].getAttribute('data-v')||'';
if(num){x=x===''?null:parseFloat(x);y=y===''?null:parseFloat(y);if(x===null)return y===null?0:1;if(y===null)return -1;}
return(x<y?-1:x>y?1:0)*dir;});}
for(var i=0;i<rows.length;i++)tb.appendChild(rows[i]);});});
})();
"""

# ---------------------------------------------------------------- the reference page, rendered from the export

SHAPES = {
    "disease": '<circle class="shape" r="13"/>',
    "gene": '<circle class="shape" r="6"/>',
    "drug": '<rect class="shape" x="-6" y="-6" width="12" height="12" transform="rotate(45)"/>',
    "tissue": '<path class="shape" d="M0,-8 L7,6 L-7,6 Z"/>',
    "cell_type": '<path class="shape" d="M0,8 L7,-6 L-7,-6 Z"/>',
    "readout": '<rect class="shape" x="-5.5" y="-5.5" width="11" height="11"/>',
    "paper": '<rect class="shape" x="-5" y="-7" width="10" height="14"/>',
    "more": '<circle class="shape" r="8"/>',
}
TYPE_LABELS = {"disease": "disease", "gene": "gene", "drug": "drug", "tissue": "tissue", "cell_type": "cell type",
               "readout": "readout", "paper": "paper", "more": "more genes"}
LABEL_MAX = 26


def _short(label: str, n: int = LABEL_MAX) -> str:
    return label if len(label) <= n else label[:n - 1].rstrip() + "…"


def _frame(nodes: list[dict[str, Any]], sa_sources: list[dict[str, str]]) -> dict[str, Any]:
    """The drawing frame: view box, column headings and the share-alike inset."""
    xs = [n["x"] for n in nodes] or [0.0]
    ys = [n["y"] for n in nodes] or [0.0]
    if LAYOUT != "columns":
        pad = 190.0
        return {"view_box": [round(min(xs) - pad, 1), round(min(ys) - pad, 1), round(max(xs) - min(xs) + 2 * pad, 1),
                             round(max(ys) - min(ys) + 2 * pad, 1)], "columns": [], "inset": None}
    top = min(ys) - 70.0
    present = {COLUMNS[n["type"]] for n in nodes}
    columns = [{"label": label, "x": c * COLUMN_GAP, "y": top + 20.0,
                "empty": None if c in present else "none for this disease; see the tables"}
               for c, label in enumerate(COLUMN_LABELS)]
    sa = [n for n in nodes if n["share_alike"]]
    inset = None
    if sa:
        y0, y1 = min(n["y"] for n in sa) - 46.0, max(n["y"] for n in sa) + 16.0
        inset = {"x": COLUMNS["drug"] * COLUMN_GAP - 22.0, "y": round(y0, 1), "w": COLUMN_GAP - 40.0,
                 "h": round(y1 - y0, 1), "label": "Drugs with share-alike target rows: "
                 + "; ".join(f"{x['source_name']}, {x['licence']}" for x in sa_sources)}
    x0, x1 = -230.0, max(xs) + 240.0
    y1 = max(ys + ([inset["y"] + inset["h"]] if inset else [])) + 40.0
    return {"view_box": [x0, round(top, 1), round(x1 - x0, 1), round(y1 - top, 1)], "columns": columns, "inset": inset}


def _src_item(r: dict[str, Any], detail: str) -> dict[str, Any]:
    return {"text": f"{r['source_name']}: {detail}", "marks": [r["layer_label"], r["licence"]],
            "sa": r["layer"] == SHARE_ALIKE}


def _score(r: dict[str, Any]) -> str:
    return "no score" if r["score"] is None else f"score {r['score']:.3f}"


def _stage_text(r: dict[str, Any]) -> str:
    return ", ".join(dict.fromkeys(r["stage_labels"])) or "no stage given"


def _target_text(t: dict[str, Any]) -> str:
    return (f"{t['action_label']} of {t['symbol'] or t['gene_id']}"
            + ("" if t["associated_with_disease"] else
               " (a gene not associated with this disease in the databases used here)"))


def _claim_item(c: dict[str, Any], papers: dict[str, dict[str, Any]], anchor: str) -> dict[str, Any]:
    p = papers[c["paper_id"]]
    marks = [c["claim_type_label"], c["asserted_strength_label"], c["author_certainty_label"]]
    marks += [DISAGREE] if c["direction_disagrees"] else []
    marks += [f"“{t}”{NO_ID_SUFFIX}" for t in c["terms_without_id"]]
    marks += ["the paper has been retracted"] if c["paper_retracted"] else []
    marks += ["linked through a share-alike source"] if c["layer"] == SHARE_ALIKE else []
    badge = _disease_match_badge(c.get("disease_match"), c.get("disease_match_label"))
    if badge is not None:
        marks.append(badge[1])
    item = {"text": c["sentence"], "status": c["status_label"], "marks": marks,
            "where": f"Where in the paper: {c['where']}.", "paper": p["title"] + (f" ({p['year']})" if p["year"] else ""),
            "href": p["url"], "anchor": anchor, "ref": f"Claim {c['claim_id']}"}
    if "quote" in c:
        item["quote"] = c["quote"]
    elif c["quote_withheld"] != "no quote was recorded":
        item["note"] = f"No quote shown: {c['quote_withheld']}."
    return item


def _panels(data: dict[str, Any]) -> tuple[dict[str, dict], dict[str, dict], dict[str, dict]]:
    """Evidence panels for every node and edge, and the claim items, all built from the export."""
    papers = {p["paper_id"]: p for p in data["papers"]}
    items = {c["claim_id"]: _claim_item(c, papers, f"#claim-{i}") for i, c in enumerate(data["claims"])}
    genes = {g["gene_id"]: g for g in data["genes"]}
    drugs = {d["drug_id"]: d for d in data["drugs"]}
    nodes = {n["id"]: n for n in data["map"]["nodes"]}

    def claims_sec(ids: list[str]) -> dict[str, Any]:
        return {"heading": "Claims from papers", "items": [items[c] for c in dict.fromkeys(ids) if c in items]}

    edge_panels = {}
    for ed in data["map"]["edges"]:
        a, b = nodes[ed["source"]], nodes[ed["target"]]
        k = ed["kind"]
        if k == "association":
            g = genes[ed["gene_id"]]
            p = {"title": f"{b['label']} associated with {a['label']}", "lines": ["Association from public databases."],
                 "sections": [{"heading": "Database evidence", "items": [
                     _src_item(r, _score(r)) for r in g["sources"] if r["layer"] == ed["layer"]]}]}
        elif k == "claim":
            title = (f"{a['label']} to {b['label']}" if a["type"] == "gene" else
                     f"{b['label']}: studied, no effect found" if ed.get("direction") == "null" else
                     f"{a['label']} affects {b['label']}" if a["type"] == "disease" else
                     f"Claims about {b['label']} in this paper")
            lines = ["From claims in papers, not yet verified."]
            if ed.get("observed"):
                lines.append(LINK_TYPES[OBSERVED][0].upper() + LINK_TYPES[OBSERVED][1:] + ".")
            if ed.get("disease_match_label"):
                lines.append(f"Disease match: {ed['disease_match_label']}.")
            p = {"title": title, "lines": lines, "sections": [claims_sec(ed["claim_ids"])]}
        elif k == "drug_target":
            rows = [t for t in drugs[ed["drug_id"]]["targets"] if t["gene_id"] == ed["gene_id"] and t["layer"] == ed["layer"]]
            p = {"title": f"{a['label']} acts on {b['label']}", "lines": [],
                 "sections": [{"heading": "Source", "items": [_src_item(t, _target_text(t)) for t in rows]}]}
        else:
            rows = [r for r in drugs[ed["drug_id"]]["disease_links"] if r["layer"] == ed["layer"]]
            p = {"title": f"{a['label']} linked to {b['label']}", "lines": ["Trial stages, each from its own source."],
                 "sections": [{"heading": "Sources", "items": [_src_item(r, _stage_text(r)) for r in rows]}]}
        edge_panels[ed["id"]] = p

    node_panels = {}
    for n in data["map"]["nodes"]:
        t, ref = n["type"], n["ref"]
        if t == "disease":
            p = {"title": n["label"], "lines": [f"Disease {ref['disease_id']}."], "sections": []}
        elif t == "more":
            p = {"title": n["label"], "lines": ["Listed in the gene table below the map."], "sections": []}
        elif t == "gene" and ref["gene_id"] in genes:
            g = genes[ref["gene_id"]]
            lines = [f"Gene {g['gene_id']}."]
            if "order" in g:
                lines.append(f"Ranked {g['rank']} by the strongest score from a single source: "
                             f"{g['order']['score']:.3f} ({g['order']['source_name']}).")
            secs = [{"heading": "Database evidence", "items": [_src_item(r, _score(r)) for r in g["sources"]]}]
            if g["linked_claims"]:
                secs.append(claims_sec([c["claim_id"] for c in g["linked_claims"]]))
            p = {"title": n["label"], "lines": lines, "sections": secs}
        elif t == "gene":
            rows = [_src_item(tg, f"{d['name']}, {_target_text(tg)}") for d in data["drugs"] for tg in d["targets"]
                    if tg["gene_id"] == ref["gene_id"]]
            p = {"title": n["label"], "lines": [
                "A gene a listed drug acts on. The databases used here do not associate it with this disease."],
                "sections": [{"heading": "Drug target rows that put it on the map", "items": rows}]}
        elif t == "drug":
            d = drugs[ref["drug_id"]]
            p = {"title": n["label"], "lines": [f"Drug {d['drug_id']}."], "sections": [
                {"heading": "Target genes", "items": [_src_item(tg, _target_text(tg)) for tg in d["targets"]] or [
                    {"text": _no_target(data), "marks": []}]},
                {"heading": "Linked to the disease by", "items": [_src_item(r, _stage_text(r)) for r in d["disease_links"]]
                 or [{"text": "No source in this build links it to the disease directly.", "marks": []}]}]}
        elif t == "paper":
            pp = papers[ref["paper_id"]]
            here = [c["claim_id"] for c in data["claims"] if c["paper_id"] == ref["paper_id"]]
            p = {"title": "Paper", "lines": [
                pp["title"] + (f" ({pp['year']})." if pp["year"] else "."),
                f"Licence: {pp['licence'] or 'not recorded'}; quotes are "
                + ("shown." if pp["quotes_permitted"] else "not shown."),
                f"{_n(pp['claims_on_page'], 'claim')} on this page; "
                f"{_n(pp['claims_in_paper'] - pp['claims_on_page'], 'other claim')} in the paper are not about this "
                "disease."], "sections": [claims_sec(here)]}
            if pp["url"]:
                p["href"], p["link_text"] = pp["url"], "Open the paper"
        elif t == "readout":
            rows = [r for r in data["regulation"] if r["node"] == n["id"]]
            lines = ["What a perturbed disease gene changes, from claims in papers."]
            if rows and not rows[0]["readout"]["has_registry_id"]:
                lines.append("This outcome has no registry ID yet.")
            p = {"title": n["label"], "lines": lines, "sections": [claims_sec([c for r in rows for c in r["claim_ids"]])]}
        else:
            p = {"title": n["label"], "lines": [f"{TYPE_LABELS[t].capitalize()} {ref['term_id']}."], "sections": []}
        refs = [{"text": edge_panels[ed["id"]]["title"], "edge": ed["id"]} for ed in data["map"]["edges"]
                if n["id"] in (ed["source"], ed["target"])]
        if refs:
            p["sections"].append({"heading": "Links on the map", "items": refs})
        node_panels[n["id"]] = p
    return node_panels, edge_panels, items


def _no_target(data: dict[str, Any]) -> str:
    return ("no target gene in the sources shown here" if data["build"]["share_alike"]
            else "no target gene in the open sources; drug targets come from a share-alike source")


def _edge_path(a: dict[str, Any], b: dict[str, Any], k: int) -> tuple[str, float, float]:
    """An SVG path between two nodes and the point for its direction mark; k separates parallel links."""
    off = 12.0 * ((k + 1) // 2) * (1 if k % 2 else -1) if k else 0.0
    if LAYOUT == "columns":
        xm = (a["x"] + b["x"]) / 2
        d = (f"M{a['x']} {a['y']} C{xm:.1f} {a['y'] + off:.1f} {xm:.1f} {b['y'] + off:.1f} {b['x']} {b['y']}")
        return d, xm, (a["y"] + b["y"]) / 2 + off
    mx, my = (a["x"] + b["x"]) / 2, (a["y"] + b["y"]) / 2
    if not k:
        return f"M{a['x']} {a['y']} L{b['x']} {b['y']}", mx, my
    dx, dy = b["x"] - a["x"], b["y"] - a["y"]
    norm = math.hypot(dx, dy) or 1.0
    cx, cy = mx - dy / norm * off * 2, my + dx / norm * off * 2
    return f"M{a['x']} {a['y']} Q{cx:.1f} {cy:.1f} {b['x']} {b['y']}", (mx + cx) / 2, (my + cy) / 2


def _svg(data: dict[str, Any], edge_panels: dict[str, dict[str, Any]]) -> str:
    mp = data["map"]
    nodes, edges, frame = mp["nodes"], mp["edges"], mp["frame"]
    byid = {n["id"]: n for n in nodes}
    seen: dict[tuple[str, str], int] = {}
    parts = []
    inset = frame["inset"]
    if inset:
        parts.append(f'<g class="inset"><rect x="{inset["x"]}" y="{inset["y"]:.1f}" width="{inset["w"]}" '
                     f'height="{inset["h"]:.1f}"/><text class="inset-label" x="{inset["x"] + 8}" '
                     f'y="{inset["y"] + 16:.1f}">{e(_short(inset["label"], 60))}</text></g>')
    for c in frame["columns"]:
        parts.append(f'<text class="col-head" x="{c["x"]}" y="{c["y"]:.1f}" text-anchor="middle">{e(c["label"])}</text>')
        if c["empty"]:
            parts.append(f'<text class="col-empty" x="{c["x"]}" y="{c["y"] + 18:.1f}" text-anchor="middle">'
                         f'{e(c["empty"])}</text>')
    for ed in edges:
        a, b = byid[ed["source"]], byid[ed["target"]]
        pair = tuple(sorted((ed["source"], ed["target"])))
        k = seen.get(pair, 0)
        seen[pair] = k + 1
        d, mx, my = _edge_path(a, b, k)
        width = 0.7 + 3.0 * ed.get("weight", 0.0) if ed["kind"] == "association" else 1.3
        cls = f"edge k-{ed['kind']} et-{a['type']} et-{b['type']}" + (" sa" if ed["share_alike"] else "")
        direction = ed.get("direction")
        if direction in DIRECTION_GLYPHS:
            cls += f" dir-{direction}"
        glyph = (f'<text class="dir" x="{mx:.1f}" y="{my:.1f}">{e(DIRECTION_GLYPHS[direction])}</text>'
                 if direction in DIRECTION_GLYPHS else "")
        halo = f'<path class="halo" d="{d}"/>' if ed["share_alike"] else ""
        parts.append(f'<g class="{e(cls)}" data-edge="{e(ed["id"])}"><title>{e(edge_panels[ed["id"]]["title"])}</title>{halo}'
                     f'<path class="line" d="{d}" stroke-width="{width:.2f}"/><path class="hit" d="{d}"/>{glyph}</g>')
    node_parts = []
    for n in nodes:
        t = n["type"]
        if n.get("angle") is None:
            left = t == "disease"
            lbl = (f'<text class="lbl" x="{-19 if left else 11}" y="4" text-anchor="{"end" if left else "start"}">'
                   f'{e(_short(n["label"]))}</text>')
        elif t == "disease":
            lbl = f'<text class="lbl" x="0" y="30" text-anchor="middle">{e(_short(n["label"]))}</text>'
        else:
            deg = math.degrees(n["angle"]) - 90.0
            left = math.sin(n["angle"]) < -1e-9
            deg += 180.0 if left else 0.0
            lbl = (f'<text class="lbl" transform="rotate({deg:.1f})" x="{-13 if left else 13}" y="4" '
                   f'text-anchor="{"end" if left else "start"}">{e(_short(n["label"]))}</text>')
        cls = f"node t-{t}" + ("" if n["associated"] else " hollow")
        aria = f"{TYPE_LABELS[t]}: {n['label']}"
        inner = f"<title>{e(aria)}</title>{SHAPES[t]}{lbl}"
        tr = f'transform="translate({n["x"]} {n["y"]})"'
        if t == "more":
            node_parts.append(f'<a class="{cls}" data-node="{n["id"]}" href="#genes" aria-label="{e(aria)}" {tr}>'
                              f"{inner}</a>")
        else:
            node_parts.append(f'<g class="{cls}" data-node="{n["id"]}" tabindex="0" role="button" '
                              f'aria-label="{e(aria)}" {tr}>{inner}</g>')
    hide = "".join(f".hide-t-{t} .t-{t},.hide-t-{t} .et-{t}{{display:none}}" for t in TYPE_LABELS)
    hide += "".join(f".hide-k-{k} .k-{k}{{display:none}}" for k in EDGE_KINDS)
    hide += ".hide-k-sa .edge.sa,.hide-k-sa .inset{display:none}"
    return (f'<svg id="map-svg" viewBox="{" ".join(str(v) for v in frame["view_box"])}" role="group" '
            f'aria-label="Map of {e(data["disease"]["name"])}" tabindex="0" xmlns="http://www.w3.org/2000/svg">'
            f'<style>{hide}</style><g class="edges">{"".join(parts)}</g><g class="nodes">{"".join(node_parts)}</g>'
            "</svg>")


def _legend(data: dict[str, Any]) -> str:
    nodes, edges = data["map"]["nodes"], data["map"]["edges"]
    items = []
    for t in NODE_TYPES:
        count = sum(1 for n in nodes if n["type"] == t)
        sample = (f'<svg width="20" height="20" viewBox="-10 -10 20 20" aria-hidden="true"><g class="t-{t}">'
                  f"{SHAPES[t]}</g></svg>")
        items.append(f"<li>{sample}{e(NODE_TYPES[t])} ({count})</li>")
    if any(n["type"] == "gene" and not n["associated"] for n in nodes):
        names = "; ".join(sorted({f"{t['source_name']}, {t['layer_label']}, {t['licence']}"
                                  for d in data["drugs"] for t in d["targets"]}))
        items.append('<li><svg width="20" height="20" viewBox="-10 -10 20 20" aria-hidden="true">'
                     '<g class="t-gene hollow"><circle class="shape" r="6"/></g></svg>'
                     f"a gene a drug acts on, not associated with the disease (drawn from drug target rows: {e(names)})"
                     "</li>")
    edge_items = []
    for k in EDGE_KINDS:
        sample = (f'<svg width="34" height="12" aria-hidden="true"><g class="edge k-{k}"><path class="line" '
                  'd="M1 6 L33 6" stroke-width="2"/></g></svg>')
        count = sum(1 for ed in edges if ed["kind"] == k)
        why = ("; none in this build, as drug targets come from a share-alike source"
               if k == "drug_target" and not count and not data["build"]["share_alike"] else "")
        edge_items.append(f"<li>{sample}{e(EDGE_KINDS[k])} ({count}{e(why)})</li>")
    if any(n["type"] in ("tissue", "cell_type") for n in nodes):
        edge_items.append("<li>links from the disease to a tissue or cell type: solid where claims say the disease "
                          "affects it, dotted where they found no effect; the data hold no \u201cmodelled in\u201d "
                          "links yet</li>")
    if any(ed["share_alike"] for ed in edges):
        names = "; ".join(f"{x['source_name']}, {x['licence']}" for x in data["share_alike_sources"])
        edge_items.append('<li><svg width="34" height="12" aria-hidden="true"><g class="edge sa"><path class="halo" '
                          'd="M1 6 L33 6"/><path class="line" d="M1 6 L33 6" stroke-width="2"/></g></svg>'
                          f"from a share-alike source ({e(names)})</li>")
    return (f'<ul class="legend" aria-label="Kinds of node">{"".join(items)}</ul>'
            f'<ul class="legend" aria-label="Kinds of link">{"".join(edge_items)}</ul>')


def _chips(data: dict[str, Any]) -> str:
    nodes, edges = data["map"]["nodes"], data["map"]["edges"]
    out = []
    for t in NODE_TYPES:
        if t != "disease" and any(n["type"] == t for n in nodes):
            out.append(f'<button type="button" data-chip="t-{t}" aria-pressed="true">{e(TYPE_LABELS[t])}s</button>')
    for k in EDGE_KINDS:
        if any(ed["kind"] == k for ed in edges):
            out.append(f'<button type="button" data-chip="k-{k}" aria-pressed="true">'
                       f'{e(EDGE_KINDS[k].split(" (")[0])}</button>')
    if any(ed["share_alike"] for ed in edges):
        out.append('<button type="button" data-chip="k-sa" aria-pressed="true">share-alike links</button>')
    return "".join(out)


def _table(head: list[tuple[str, str | None]], rows: list[str], table_id: str | None = None) -> str:
    ths = "".join((f'<th aria-sort="none" data-type="{t}"><button type="button">{e(h)}</button></th>' if t
                   else f"<th>{e(h)}</th>") for h, t in head)
    tid = f' id="{table_id}"' if table_id else ""
    return (f'<div class="wrap" tabindex="0"><table{tid}><thead><tr>{ths}</tr></thead><tbody>'
            + "".join(rows) + "</tbody></table></div>")


def _line_html(line: dict[str, Any]) -> str:
    return f"{e(line['text'])} " + "".join(
        f'<span class="mark{" sa" if line.get("sa") else ""}">{e(x)}</span>' for x in line["marks"])


def _focus_link(node_id: str | None) -> str:
    return f'<a href="#map" data-focus="{e(node_id)}">on the map</a>' if node_id else ""


def _why_no_row(v: dict[str, Any], kind: str, label: str) -> str:
    n_rec, n_link = v["n_claims_recording_disease"], v["n_claims_linked"]
    if not n_rec:
        return f"No paper read so far records this disease, so no {label} can be linked to it."
    if not n_link:
        return (f"{_n(n_rec, 'claim')} in the papers read so far record this disease, but none perturbs a gene that "
                f"the databases associate with it, so no {label} could be assigned.")
    items = v["unresolved"][kind]
    texts = sorted({u["value"][len(UNRESOLVED):] if u["value"].startswith(UNRESOLVED) else u["value"]
                    for u in items if isinstance(u["value"], str) and u["value"]})
    said = []
    if texts:
        said.append("record the place studied as " + "; ".join(f"“{t}”" for t in texts)
                    + ", which the registry has no single term for")
    delivered = sorted({u["model_delivery"] for u in items if u.get("model_delivery")})
    if delivered:
        said.append(f"record the disease on a model delivered {' or '.join(delivered)}, and a {label} is assigned "
                    f"only when the model was delivered in the germline or systemically")
    if any(not u["value"] and not u.get("model_delivery") for u in items):
        said.append(f"do not record a {label}")
    if not said:
        return f"No {label} is recorded as affected by the claims linked to this disease."
    return f"No {label} could be assigned. The {_n(n_link, 'claim')} linked to this disease " + " and ".join(said) + "."


def render_disease_page(data: dict[str, Any]) -> str:
    """The self-contained reference HTML page for one disease, from the export alone."""
    node_panels, edge_panels, items = _panels(data)
    st, cov = data["stats"], data["coverage"]
    pct = 100.0 * cov["genes_with_claims"] / cov["genes_associated"] if cov["genes_associated"] else 0.0
    name = data["disease"]["name"]
    title = name[:1].upper() + name[1:]
    sections = [("map", "Map"), ("genes", "Genes"), ("regulation", "Perturbation effects"),
                ("tissues", "Tissues and cell types"), ("drugs", "Drugs"), ("claims", "Claims"),
                ("papers", "Papers"), ("sources", "Sources and licences")]
    top = ('<header class="top"><a class="name" href="index.html">' + e(SITE_NAME) + '</a><span class="mark-preview">'
           + e(PREVIEW_MARK) + '</span><nav aria-label="On this page">'
           + "".join(f'<a href="#{a}">{e(t)}</a>' for a, t in sections) + "</nav></header>")
    tiles = [("genes associated", st["genes_associated"]), ("claims from papers", st["claims_from_papers"]),
             ("papers read", st["papers_read"]), ("drugs", st["drugs"]),
             ("tissues and cell types", st["tissues_and_cell_types"])]
    extra = data["share_alike_additions"]
    sa_note = ""
    if data["build"]["share_alike"] and (extra["genes"] or extra["drugs"]):
        sa_note = (f'<p class="note">The counts above are from the open sources. Share-alike sources add '
                   f'{_n(extra["genes"], "gene")} and {_n(extra["drugs"], "drug")}.</p>')
    n_cov, n_all = cov["genes_with_claims"], cov["genes_associated"]
    hero = (f'<h1 id="top">{e(title)}</h1><p class="meta mono">{e(data["disease"]["id"])}</p>'
            f'<p class="lead">What public databases and the papers read for this project say about {e(name)}: the genes '
            "associated with it, what perturbing them does, the tissues and cell types involved, and the drugs that "
            "act on them, with the evidence under every link.</p>"
            f'<p class="caveat">{e(CAVEAT)}</p>'
            '<dl class="tiles">' + "".join(f'<div><dd class="mono">{int(v)}</dd><dt>{e(t)}</dt></div>' for t, v in tiles)
            + "</dl>" + sa_note
            + f'<p class="cov"><span class="mono">{n_cov} of {n_all}</span> associated genes '
            f'{"has" if n_cov == 1 else "have"} at least one claim from a paper read for this project.</p>'
            f'<div class="bar" role="img" aria-label="{n_cov} of {n_all} genes"><span style="width:{pct:.2f}%"></span></div>')
    script_data = {"viewBox": data["map"]["frame"]["view_box"],
                   "nodes": [{"id": n["id"], "type": n["type"], "type_label": n["type_label"], "label": n["label"],
                              "x": n["x"], "y": n["y"], "panel": node_panels[n["id"]]} for n in data["map"]["nodes"]],
                   "edges": [{"id": x["id"], "source": x["source"], "target": x["target"], "kind": x["kind"],
                              "panel": edge_panels[x["id"]]} for x in data["map"]["edges"]]}
    controls = ('<div class="controls" data-needs-script hidden>'
                '<div class="search"><label for="map-search">Search the map</label> '
                '<input id="map-search" type="search" autocomplete="off" placeholder="Gene, drug or paper (press /)">'
                '<ul id="map-search-results" hidden></ul></div>'
                '<button type="button" id="map-zoom-in" aria-label="Zoom in">+</button>'
                '<button type="button" id="map-zoom-out" aria-label="Zoom out">−</button>'
                '<button type="button" id="map-reset">Reset view</button></div>'
                f'<div class="chips" data-needs-script hidden aria-label="Show or hide">{_chips(data)}</div>')
    mapsec = ('<section aria-labelledby="map"><h2 id="map">Map</h2>'
              "<p>Columns run from the disease to the tissues and cell types, the genes, and the drugs; the last column "
              "holds what perturbing a gene changes and the papers it was read from. Select a node or a link to see its "
              "evidence. Drag to pan; zoom with the buttons, a pinch, or the mouse wheel once the map is selected. Keys: "
              "Tab moves from node to node, Enter opens, Esc closes, arrow keys pan, + and − zoom, / searches.</p>"
              f'<p class="note">{e(data["map"]["selection"])}</p>{controls}{_legend(data)}'
              f'<div class="map-wrap"><div class="map-box">{_svg(data, edge_panels)}</div>'
              '<aside class="panel" id="map-panel" aria-live="polite" data-needs-script hidden>'
              '<button type="button" id="map-panel-close">Close</button><div id="map-panel-body"></div></aside></div>'
              f'<script type="application/json" id="map-data">{json_for_script(script_data)}</script></section>')

    def claim_links(ids: list[str], sep: str = "<br>") -> str:
        return sep.join(_link(items[c]["anchor"], items[c]["text"]) for c in ids if c in items)

    def alias_mark(match_kind: str | None, match_label: str | None = None) -> str:
        badge = _disease_match_badge(match_kind, match_label)
        if badge is None:
            return ""
        title, short = badge
        return f' <span class="mark" title="{e(title)}">{e(short)}</span>'

    grows = []
    for g in data["genes"]:
        lines = [_src_item(r, _score(r)) for r in g["sources"]]
        filt = " ".join([g["symbol"], g["gene_id"]] + [x["text"] for x in lines]).lower()
        cids = list(dict.fromkeys(c["claim_id"] for c in g["linked_claims"]))
        claim_match = {c["claim_id"]: (c.get("disease_match"), c.get("disease_match_label")) for c in g["linked_claims"]}
        order = g.get("order")
        order_text = f"{order['score']:.3f} ({order['source_name']})" if order else "no single-source score"
        grows.append(
            f'<tr data-filter="{e(filt)}"><td data-v="{e(g["symbol"].lower())}">{e(g["symbol"])}<br>'
            f'<span class="note mono">{e(g["gene_id"])}</span> {_focus_link(g["node"])}</td>'
            f'<td class="mono" data-v="{order["score"] if order else ""}">'
            f'{e(order_text)}</td>'
            f'<td>{"<br>".join(_line_html(x) for x in lines)}</td>'
            f'<td data-v="{len(cids)}"><span class="mono">{len(cids)}</span>'
            + (f"<ul>{''.join('<li>' + claim_links([c]) + alias_mark(*claim_match.get(c, (None, None))) + '</li>' for c in cids)}</ul>" if cids else "") + "</td></tr>")
    genes_html = (f'<section><h2 id="genes">Genes associated with the disease ({st["genes_associated"]})</h2>'
                  f"<p>Genes the public databases associate with {e(name)}, via Open Targets, in the order of the "
                  f"{e(data['gene_order']['basis'])}.</p>"
                  '<p><label for="gene-filter">Filter by symbol, ID or source</label><br>'
                  '<input type="search" id="gene-filter"></p>'
                  + _table([("Gene", "text"), ("Strongest single-source score", "num"), ("Sources", None),
                            ("Claims from papers", "num")], grows, "genes") + "</section>")

    if data["regulation"]:
        rrows = [f"<tr><td>{e(r['readout']['name'])} {_focus_link(r['node'])}</td>"
                 f"<td>{claim_links(r['claim_ids'])}{alias_mark(r.get('disease_match'), r.get('disease_match_label'))}</td>"
                 f"<td>{e(', '.join(r['disease_genes']))}</td><td>"
                 + e("studied, no effect found" if r["studied_no_effect"] else r["direction_label"])
                 + (' <span class="mark sa">Share-alike</span>' if r["layer"] == SHARE_ALIKE else "")
                 + '</td><td class="effect"><span class="note">not yet recomputed</span></td></tr>'
                 for r in data["regulation"]]
        reg_body = _table([("What changes", None), ("Claims", None), ("Disease gene", None), ("Direction", None),
                           ("Effect size", None)], rrows)
    else:
        reg_body = f'<p class="empty">{e(data["regulation_empty_reason"])}</p>'
    reg_html = ('<section><h2 id="regulation">What perturbing the disease genes does</h2>'
                "<p>Outcomes that change when a disease gene is perturbed, from claims in papers read for this project. "
                "Claims with different conditions are kept in separate rows. Effect sizes recomputed from deposited "
                "data will appear in the last column; none has been recomputed for this disease yet.</p>"
                + reg_body + "</section>")

    tparts = []
    for kind, label in (("tissue", "tissue"), ("cell_type", "cell type")):
        tv = data["tissues"][kind]
        body = f"<h3>{e(label.capitalize())}s affected</h3>"
        if tv["affected"]:
            body += "<ul>" + "".join(f"<li>{e(r['name'])} <span class=\"mono note\">{e(r['term_id'])}</span>: "
                                     f"{claim_links(r['claim_ids'], ', ')}{alias_mark(r.get('disease_match'), r.get('disease_match_label'))}</li>"
                                     for r in tv["affected"]) + "</ul>"
        else:
            body += f'<p class="empty">{e(tv["empty_reason"])}</p>'
        body += f'<h3>Modelled in</h3><p class="empty">{e(tv["modelled_in_note"])}</p>'
        if tv["studied_no_effect"]:
            body += (f"<h3>{e(label.capitalize())}s studied, no effect found</h3><ul>" + "".join(
                f"<li>{e(r['name'])}: {claim_links(r['claim_ids'], ', ')}{alias_mark(r.get('disease_match'), r.get('disease_match_label'))}</li>"
                for r in tv["studied_no_effect"])
                + "</ul>")
        tparts.append(body)
    tissues_html = ('<section><h2 id="tissues">Tissues and cell types</h2><p>Where perturbing a disease gene had an '
                    "effect, from claims in papers read for this project. Claims that found no effect are kept apart."
                    "</p>" + "".join(tparts) + "</section>")

    drows = [f'<tr><td>{e(d["name"])}<br><span class="note mono">{e(d["drug_id"])}</span> {_focus_link(d["node"])}</td>'
             f'<td>{"<br>".join(_line_html(_src_item(t, _target_text(t))) for t in d["targets"]) or e(_no_target(data))}'
             f'</td><td>{"<br>".join(_line_html(_src_item(r, _stage_text(r))) for r in d["disease_links"])}</td></tr>'
             for d in data["drugs"]]
    drugs_html = (f'<section><h2 id="drugs">Drugs ({len(data["drugs"])})</h2><p>Drugs linked to the disease by '
                  "trials or approvals, or acting on its genes. Each trial stage is given with the source that reports it."
                  "</p>" + (_table([("Drug", None), ("Target genes", None), ("Linked to the disease by", None)], drows)
                            if drows else '<p class="empty">No drug is linked to this disease in the sources shown here.'
                                          "</p>") + "</section>")

    blocks, not_linked = [], []
    for c in data["claims"]:
        it = items[c["claim_id"]]
        quote = (f"<blockquote>{e(it['quote'])}</blockquote>" if "quote" in it
                 else (f'<p class="note">{e(it["note"])}</p>' if "note" in it else ""))
        blocks.append(f'<div class="claim" id="{e(it["anchor"][1:])}"><p class="sentence">{e(it["text"])}</p>'
                      f'<p><span class="mark proposed">{e(it["status"])}</span>'
                      + "".join(f'<span class="mark">{e(x)}</span>' for x in it["marks"]) + f"</p>{quote}"
                      f"<p class=\"note\">From {_link(it['href'], it['paper'])}. {e(it['where'])} "
                      f"<span class=\"mono\">{e(it['ref'])}</span>.</p></div>")
        if not c["linked"]:
            not_linked.append(f"<li>{claim_links([c['claim_id']])}: {e(c['not_linked_reason'])}</li>")
    problems = ""
    if data["entry_problem_claims"]:
        problems = ('<p class="note">Some values in the paper entries could not be used, in claims '
                    + e(", ".join(data["entry_problem_claims"])) + ".</p>")
    claims_html = (f'<section><h2 id="claims">Claims from papers ({len(data["claims"])})</h2>'
                   "<p>Each claim was read from a paper by an agent and has not been checked. A quote is shown only "
                   "when the paper's licence permits reuse of its text.</p>"
                   + ("".join(blocks) or '<p class="empty">No claim from the papers read so far reaches this disease.</p>')
                   + ("<h3>Claims that record this disease but do not link to it</h3><ul>" + "".join(not_linked)
                      + "</ul>" if not_linked else "") + problems + "</section>")
    disease_ctx_html = ""
    if data.get("disease_context_claims"):
        ctx_rows = []
        for dc in data["disease_context_claims"]:
            it_dc = items.get(dc["claim_id"])
            if it_dc is None:
                continue
            match_detail = (
                f"{dc['disease_match_label']} ({dc['matched_label']})"
                if dc.get("matched_label")
                else dc["disease_match_label"]
            )
            ctx_rows.append(
                f'<li><span class="mark proposed">{e(dc["grade_label"])}</span> '
                f'<span class="mark">{e(match_detail)}</span> '
                f'{claim_links([dc["claim_id"]])} '
                f'<span class="note">({e(it_dc["paper"])})</span></li>'
            )
        if ctx_rows:
            disease_ctx_html = (
                f'<section><h2 id="disease-context">Disease-context claims ({len(ctx_rows)})</h2>'
                "<p>Claims recorded in samples with this disease context (context.disease_state), without a direct "
                "Open Targets disease-gene perturbation or observation link. Kept separate from direct causal counts.</p>"
                "<ul>" + "".join(ctx_rows) + "</ul></section>"
            )

    gene_only_html = ""
    if data.get("gene_only_claims"):
        papers_by_id = {p["paper_id"]: p for p in data["papers"]}
        go_rows = []
        for go in data["gene_only_claims"]:
            p_info = papers_by_id.get(go["paper_id"], {})
            p_title = p_info.get("title") or go["paper_id"]
            if p_info.get("year"):
                p_title = f"{p_title} ({p_info['year']})"
            src_names = ", ".join(s["source_name"] for s in go["sources"])
            c_status_lbl = go.get("claim_status_label") or plain(
                CLAIM_VERIFICATION_LABELS, go.get("claim_status") or CLAIM_VERIFICATION_CODE, "verification status"
            )
            retracted_mark = ' <span class="mark">the paper has been retracted</span>' if go.get("paper_retracted") else ""
            go_rows.append(
                f'<li><span class="mark proposed">{e(go["disease_link_label"])}</span> '
                f'<span class="mark">{e(c_status_lbl)}</span>'
                f'{retracted_mark} '
                f'<span class="mark">{e(go["grade_label"])}</span> '
                f'<span class="mark">{e(src_names)}</span> '
                f'{e(go["sentence"])} '
                f'<span class="note">({_link(p_info.get("url"), p_title)}; {e(go["where"])}; '
                f'<span class="mono">{e(go["claim_id"])}</span>)</span></li>'
            )
        n_go_claims = len({go["claim_id"] for go in data["gene_only_claims"]})
        gene_only_html = (
            f'<section><h2 id="gene-only">Gene-only claims (no disease on record) ({n_go_claims})</h2>'
            "<p>Claims whose perturbed gene (or its human ortholog) is associated with this disease through a curated "
            "genetic source, where the sample context records no disease. Kept separate from direct disease-linked "
            "claim counts and tissue effects.</p>"
            "<ul>" + "".join(go_rows) + "</ul></section>"
        )

    open_q_html = ""
    if data.get("open_questions"):
        papers_by_id = {p["paper_id"]: p for p in data["papers"]}
        oq_blocks = []
        for idx_oq, oq in enumerate(data["open_questions"]):
            it_oq = _claim_item(oq, papers_by_id, f"#open-question-{idx_oq}")
            quote = (f"<blockquote>{e(it_oq['quote'])}</blockquote>" if "quote" in it_oq
                     else (f'<p class="note">{e(it_oq["note"])}</p>' if "note" in it_oq else ""))
            oq_blocks.append(
                f'<div class="claim" id="{e(it_oq["anchor"][1:])}"><p class="sentence">{e(it_oq["text"])}</p>'
                f'<p><span class="mark proposed">Open question</span>'
                + "".join(f'<span class="mark">{e(x)}</span>' for x in it_oq["marks"]) + f"</p>{quote}"
                f"<p class=\"note\">From {_link(it_oq['href'], it_oq['paper'])}. {e(it_oq['where'])} "
                f"<span class=\"mono\">{e(it_oq['ref'])}</span>.</p></div>"
            )
        open_q_html = (
            f'<section><h2 id="open-questions">Open questions ({len(data["open_questions"])})</h2>'
            "<p>Author-stated open questions extracted from papers recording this disease; they are never counted as "
            "supporting evidence for directional findings.</p>"
            + "".join(oq_blocks) + "</section>"
        )

    two_paper_html = ""
    if data.get("two_paper_edges"):
        tp_rows = []
        for tpe in data["two_paper_edges"]:
            arrow = "->" if tpe["directed"] else "<->"
            recomp_txt = format_recomputed_support_summary(tpe.get("recomputed_support"))
            authors_txt = format_two_paper_shared_authors(tpe)
            rule_txt = format_two_paper_independence_rule(tpe.get("independence_rule"))
            dirs = f"{tpe['direction_status']} ({', '.join(tpe['directions'])})"
            tp_rows.append(
                f"<tr><td>{e(tpe['source_label'])} {e(arrow)} {e(tpe['target_label'])} "
                f"({e(tpe['predicate_family_label'])})</td>"
                f"<td class=\"mono\">{e(tpe['n_independent_papers'])} ({e(', '.join(tpe['paper_ids']))})</td>"
                f"<td>{e(rule_txt)}</td>"
                f"<td>{e(dirs)}</td>"
                f"<td>{e(authors_txt)}</td>"
                f"<td>{e(recomp_txt)}</td></tr>"
            )
        two_paper_html = (
            f'<section><h2 id="two-paper-edges">Two-paper edges ({len(data["two_paper_edges"])})</h2>'
            "<p>Paper-derived edges backed by at least two independent papers (different named datasets, or "
            "different paper IDs with no shared accession); kept separate from imported Open Targets and curated "
            "knowledge-base edges.</p>"
            + _table(
                [("Relationship", None), ("Independent papers", None), ("Independence rule", None),
                 ("Directions", None), ("Shared authors", None), ("Data / table support", None)],
                tp_rows,
            )
            + "</section>"
        )

    prow = [f"<tr><td>{_link(p['url'], p['title'])}</td><td class=\"mono\">{e(p['year'] or 'not given')}</td>"
            f"<td>{e(p['licence'] or 'not recorded')}; quotes {'shown' if p['quotes_permitted'] else 'not shown'}</td>"
            f"<td class=\"mono\">{p['claims_on_page']} of {p['claims_in_paper']}</td></tr>" for p in data["papers"]]
    papers_html = (f'<section><h2 id="papers">Papers read ({len(data["papers"])})</h2><p>Papers read for this project; '
                   "the last column counts the claims that reach this disease.</p>"
                   + _table([("Paper", None), ("Year", None), ("Licence", None), ("Claims on this page", None)], prow)
                   + "</section>")

    srows = [f"<tr><td>{e(r['source_name'])}</td><td>{e(r['licence'])}</td><td>{e(', '.join(r['layer_labels']))}</td>"
             f"<td>{_link(r['url'], 'terms') if r['url'] else ''}</td><td>{e(r['note'])}</td></tr>"
             for r in data["sources"]]
    sa_names = [x["source_name"] for x in data["share_alike_sources"]]
    sa_text = (" Share-alike rows, from " + e(", ".join(sa_names))
               + ", are marked wherever they appear; reusing them requires the same licence." if sa_names else
               " This build shows the open sources only.")
    sources_html = ('<section><h2 id="sources">Sources and licences</h2>'
                    f"<p>The project's own contributions in the open layer are licensed {e(PROJECT_LICENCE)}. Each "
                    "imported source keeps its own terms, listed with it below. Every source that contributed to this "
                    f"page is listed.{sa_text} The code is licensed {e(CODE_LICENCE)}.</p>"
                    + _table([("Source", None), ("Terms as read", None), ("Group", None), ("Reference", None),
                              ("Note", None)], srows) + "</section>")

    body = (top + "<main>" + hero + mapsec + genes_html + reg_html + tissues_html + drugs_html + claims_html
            + disease_ctx_html + gene_only_html + open_q_html + two_paper_html + papers_html + sources_html + f"<footer>{e(SITE_NAME)}. {e(PREVIEW_MARK)}.</footer></main>")
    return _page(f"{title} - {SITE_NAME}", body)


def _page(title: str, body: str) -> str:
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="robots" content="noindex, nofollow">'
            '<meta name="color-scheme" content="light dark">'
            f"<title>{e(title)} ({e(PREVIEW_MARK)})</title><style>{TOKENS}{CSS}</style></head><body>"
            f"{body}<script>{SCRIPT}</script></body></html>\n")


# ---------------------------------------------------------------- papers page and index


def read_catalogue(path: str | Path) -> tuple[list[str], list[dict[str, Any]]]:
    """Rows of a paper catalogue (CSV or parquet) with a paper ID column and a title column."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"catalogue {path} not found")
    if path.suffix == ".parquet":
        import pyarrow.parquet as pq
        table = pq.read_table(path)
        columns, rows = table.column_names, table.to_pylist()
    elif path.suffix == ".csv":
        with open(path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            columns, rows = list(reader.fieldnames or []), list(reader)
    else:
        raise ValueError(f"catalogue must be .csv or .parquet, got {path.suffix!r}")
    if "paper_id" not in columns or "title" not in columns:
        raise ValueError(f"catalogue {path} needs paper_id and title columns; found {columns}")
    return columns, rows


def _papers_page(path: str | Path) -> str:
    columns, rows = read_catalogue(path)
    has_year = "year" in columns
    body_rows = [f"<tr><td>{e(r['paper_id'])}</td><td>{e(_clean_title(str(r['title'] or '')))}</td>"
                 + (f"<td>{e(r['year'] if r['year'] not in (None, '') else 'not given')}</td>" if has_year else "")
                 + "</tr>" for r in rows]
    top = ('<header class="top"><span class="name">' + e(SITE_NAME) + '</span><span class="mark-preview">'
           + e(PREVIEW_MARK) + '</span><nav><a href="index.html">All diseases</a></nav></header>')
    body = (top + "<main><h1>Papers</h1><p>Papers in the catalogue for this build.</p>"
            + _table([("Paper", None), ("Title", None)] + ([("Year", None)] if has_year else []), body_rows)
            + f'<p class="note">{_n(len(rows), "paper")}.</p></main>')
    return _page(f"Papers - {SITE_NAME}", body)


def _index_page(diseases: list[dict[str, Any]], include_sa: bool, has_papers: bool) -> str:
    rows = [f'<tr><td><a href="{e(d["file"])}">{e(d["name"])}</a></td><td>{e(d["id"])}</td><td>{d["genes"]}</td>'
            f'<td>{d["claims"]}</td></tr>' for d in diseases]
    top = ('<header class="top"><span class="name">' + e(SITE_NAME) + '</span><span class="mark-preview">'
           + e(PREVIEW_MARK) + "</span></header>")
    body = (top + f"<main><h1>{e(SITE_NAME)}</h1><p class=\"lead\">For each disease, a map of the tissues and cell "
            "types it affects, the genes associated with it and what perturbing them does, and the drugs that act on "
            "them, with the evidence under every link.</p>"
            f'<p class="caveat">{e(CAVEAT)}</p><h2>Diseases</h2>'
            + _table([("Disease", None), ("ID", None), ("Genes associated", None), ("Claims from papers", None)], rows)
            + ('<h2>Papers</h2><p><a href="papers.html">Paper list</a></p>' if has_papers else "")
            + f"<h2>Licences</h2><p>The project's own contributions in the open layer are licensed {e(PROJECT_LICENCE)}; "
            "each imported source keeps its own terms, listed on each disease page. "
            + ("Rows from share-alike sources are marked where they appear. " if include_sa
               else "This build shows the open sources only. ")
            + f"The code is licensed {e(CODE_LICENCE)}.</p></main>")
    return _page(SITE_NAME, body)


# ---------------------------------------------------------------- the claims map

CLAIMS_MAP_FILE = "claims_map.json"
FAMILIES = {"differs_between": "differs between groups", "associated_with": "is associated with",
            "effect_on": "has an effect on"}
AUTHORS_NOT_RECORDED = "Entries record no author list, so shared authors are not shown and do not decide independence."
AUTHORS_WITH_SHARED = (
    "Shared authors across contributing papers are computed and shown on edges; author overlap does not disqualify "
    "independent papers."
)


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


def _clean_reported_stats(stats: Any) -> dict[str, Any] | None:
    """Return a finite JSON-safe copy of `reported_stats`, or None when empty."""
    if not isinstance(stats, dict) or not stats:
        return None

    def _clean_val(v: Any) -> Any:
        if isinstance(v, float):
            if not math.isfinite(v):
                raise ValueError(f"{v!r} is not a finite number; a page cannot show it")
            return v
        if isinstance(v, (str, int, bool)) or v is None:
            return v
        if isinstance(v, dict):
            return {str(k): _clean_val(val) for k, val in v.items()}
        if isinstance(v, list):
            return [_clean_val(x) for x in v]
        return str(v)

    cleaned = {str(k): _clean_val(v) for k, v in stats.items()}
    return cleaned or None


def _claim_map_extras(r: dict[str, Any]) -> dict[str, Any]:
    """Optional locator, reported_stats, and fail-closed reuse-gated quote metadata for `claims_map`."""
    extra: dict[str, Any] = {}
    if isinstance(r.get("locator"), dict) and r["locator"]:
        extra["locator"] = r["locator"]
    if isinstance(r.get("reported_stats"), dict) and r["reported_stats"]:
        extra["reported_stats"] = r["reported_stats"]
    if r.get("quote_withheld"):
        extra["quote_withheld"] = str(r["quote_withheld"])
    elif isinstance(r.get("quote"), str) and r["quote"].strip():
        if r.get("access_status") == "open_access_reuse":
            extra["quote"] = r["quote"]
        else:
            extra["quote_withheld"] = "the paper's licence (not recorded) does not permit reuse of its text"
    return extra


def claims_map(
    rows: list[dict[str, Any]],
    years: dict[str, Any],
    left_out: list[dict[str, Any]],
    reg: Registry,
    *,
    authors_by_paper: dict[str, Any] | None = None,
    recomputed_by_claim: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The claims map, from rows of `claims_normalised` (a4b.compiler.normal_claim_rows) and the year of each paper.

    A node is a thing a claim names (`_node`), with the number of claims and papers that name it. A link holds the
    claims that state one relation between two nodes: its key is the claim_key with each end replaced by its node
    (`_end`), so a link whose end is scoped to a paper is scoped to that paper too. It lists every paper that holds a
    claim on it. Its status is `edge` when two of its claims, of different papers, are independent (`rule_of`, the
    rules of INDEPENDENCE) and agree in direction, and `claim` otherwise; directions_agree says whether all its
    claims agree. independence_rule is the rule of such a pair, preferring different_datasets; on a link that is a
    `claim`, different_datasets when a claim on it names a dataset ID and different_paper_ids otherwise.

    Paper-derived two-paper edges (groups with >= 2 independent, non-retracted papers, regardless of whether
    their directions agree or conflict) are emitted separately in `two_paper_edges` and never merged into imported
    Open Targets/KB edge lists."""
    association = set(fixed_list("association_predicates"))
    nodes, by_link, edge_finding_papers = group_claim_links(rows, reg)
    family_labels = {**PREDICATES, **FAMILIES}
    parsed_authors_cache: dict[str, list[dict[str, Any]]] = {}
    links = []
    two_paper_edges: list[dict[str, Any]] = []
    for key in sorted(by_link):
        claims = sorted((r for r, _ in by_link[key]), key=lambda r: r["claim_id"])
        source, target = by_link[key][0][1]
        family, _, signature, _, _ = json.loads(key)
        sig_obj = json.loads(signature)
        by_paper: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for r in claims:
            by_paper[r["paper_id"]].append(r)
        per_paper = {pid: None if any(r["dataset_ids"] is None for r in rs) else
                     sorted({d for r in rs for d in json.loads(r["dataset_ids"])}) for pid, rs in by_paper.items()}
        pids = sorted(by_paper)

        finding_claims = [r for r in claims if r.get("claim_type") != "open_question"]
        open_question_claims = [r for r in claims if r.get("claim_type") == "open_question"]
        finding_pids = {r["paper_id"] for r in finding_claims}
        promotable_findings = [
            r for r in finding_claims
            if not r.get("paper_retracted") and r.get("verification_status") != "disputed"
        ]
        ind_eval = evaluate_group_independence(promotable_findings)
        best_rule = ind_eval["best_agreeing_rule"]
        has_named_dataset = ind_eval["any_named_dataset"] or any(
            (json.loads(r["named_dataset_ids"]) if isinstance(r.get("named_dataset_ids"), str) else r.get("named_dataset_ids"))
            for r in finding_claims
            if r.get("named_dataset_ids")
        )
        rule = best_rule if best_rule is not None else (
            "different_datasets" if has_named_dataset else "different_paper_ids"
        )
        directions = sorted({r["direction"] for r in (finding_claims or claims)})
        open_question_extra: dict[str, Any] = {}
        if open_question_claims:
            q_years = [years.get(r["paper_id"]) for r in open_question_claims if isinstance(years.get(r["paper_id"]), int)]
            min_q_year = min(q_years) if q_years else None
            edge_id = (min(source, target), family, max(source, target)) if family in association else (source, family, target)
            later_pids = {
                pid_f
                for pid_f in edge_finding_papers.get(edge_id, ())
                if min_q_year is not None
                and isinstance(years.get(pid_f), int)
                and years[pid_f] > min_q_year
            }
            open_question_extra = {
                "open_question_count": len(open_question_claims),
                "open_question_papers": len({r["paper_id"] for r in open_question_claims}),
                "later_papers_with_claims": len(later_pids),
            }
        tp_edge: dict[str, Any] | None = None
        if len(promotable_findings) >= 2 and ind_eval["has_independent_pair"]:
            tp_edge = build_two_paper_edge_record(
                key=key,
                source=source,
                target=target,
                nodes_by_id=nodes,
                family=family,
                directed=family not in association,
                signature_obj=sig_obj,
                finding_claims=promotable_findings,
                ind_eval=ind_eval,
                years=years,
                authors_by_paper=authors_by_paper,
                recomputed_by_claim=recomputed_by_claim,
                predicate_family_labels=family_labels,
                _parsed_authors_cache=parsed_authors_cache,
            )
            two_paper_edges.append(tp_edge)

        shared_authors = (
            tp_edge["shared_authors"]
            if tp_edge is not None
            else compute_shared_authors(
                sorted(finding_pids) if finding_pids else pids,
                authors_by_paper,
                _parsed_cache=parsed_authors_cache,
            )
        )
        recomp_records = recomputed_records_for_claims(
            [r for r in (finding_claims or claims) if not r.get("paper_retracted")],
            recomputed_by_claim,
        )
        recomp_summary = summarize_recomputed_support(recomp_records)

        ctx_out = dict(sig_obj)
        # Always include distinct strain_or_population values on exported context for display without altering link key.
        strains = sorted({
            str(r["strain_or_population"]).strip()
            for r in claims
            if isinstance(r.get("strain_or_population"), str) and str(r["strain_or_population"]).strip()
        })
        if strains:
            ctx_out["strain_or_population"] = strains[0] if len(strains) == 1 else strains

        links.append({
            "key": key, "source": source, "target": target, "directed": family not in association,
            "predicate_family": family,
            "predicate_family_label": plain(family_labels, family, "predicate family"),
            "context": ctx_out, "n_claims": len(finding_claims), "n_papers": len(finding_pids),
            "papers": [{
                "paper_id": pid, "year": years[pid], "dataset_ids": per_paper[pid],
                **({"access_status": p_access}
                   if (p_access := next((r.get("access_status") for r in by_paper[pid] if r.get("access_status") is not None), None)) is not None
                   else {}),
                "claims": [{
                    "claim_id": r["claim_id"], "predicate": r["predicate"],
                    "predicate_label": plain(PREDICATES, r["predicate"], "predicate"),
                    "verification_status": (vstat := (r.get("verification_status") or CLAIM_VERIFICATION_CODE)),
                    "verification_status_label": plain(CLAIM_VERIFICATION_LABELS, vstat, "verification status"),
                    **({"claim_type": r["claim_type"],
                        "claim_type_label": plain(CLAIM_TYPES, r["claim_type"], "claim type")}
                       if r.get("claim_type") else {}),
                    **_as_recorded(r),
                    **_claim_map_extras(r),
                } for r in by_paper[pid]],
            } for pid in pids],
            "directions": directions, "directions_agree": len(directions) == 1,
            "independence_rule": rule, "status": "edge" if best_rule is not None else "claim",
            **({"shared_authors": shared_authors} if shared_authors else {}),
            **({"recomputed_support": recomp_summary} if recomp_summary["n_records"] > 0 else {}),
            **open_question_extra,
        })
    rules = collections.Counter(lk["independence_rule"] for lk in links)
    has_authors = bool(authors_by_paper and any(authors_by_paper.values()))
    return {
        "schema_version": SCHEMA_VERSION,
        "independence_rules": INDEPENDENCE,
        "authors": AUTHORS_WITH_SHARED if has_authors else AUTHORS_NOT_RECORDED,
        "counts": {"claims": len(rows),
                   "nodes": len(nodes), "links": len(links),
                   "edge": sum(lk["status"] == "edge" for lk in links),
                   "claim": sum(lk["status"] == "claim" for lk in links),
                   "two_paper_edges": len(two_paper_edges),
                   "links_by_independence_rule": {r: rules[r] for r in INDEPENDENCE}, "left_out": len(left_out)},
        "nodes": [{**{k: v for k, v in n.items() if k not in ("claims", "papers")}, "n_claims": len(n["claims"]),
                   "n_papers": len(n["papers"])} for _, n in sorted(nodes.items())],
        "links": links,
        "two_paper_edges": two_paper_edges,
        "left_out": left_out,
    }


def _read_entries(papers_root: Path, reg: Registry) -> list[dict[str, Any]]:
    """Read validated entries under ``papers_root``; raise on unsupported schema_version or duplicate paper_id."""
    entries: list[dict[str, Any]] = []
    repo = find_repo_root()
    for p in sorted(papers_root.rglob("paper.yaml")):
        paper_doc = safe_yaml_load(p.read_text(encoding="utf-8"))
        entry_version(p.parent, paper_doc=paper_doc)
        entries.append(read_entry(p.parent, reg, repo, paper_doc=paper_doc))
    check_unique_paper_ids([e["paper_id"] for e in entries], papers_root)
    return entries


def _claims_map_rows_and_years(entries: list[dict[str, Any]],
                               left_out: list[dict[str, Any]],
                               claim_statuses: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict]]:
    years = {entry["paper_id"]: entry["paper"].get("year") for entry in entries}
    seen = dataset_ids_seen(entries)
    rows = []
    for entry in entries:
        paper_doc = entry["paper"]
        is_ret = paper_doc.get("retracted") is True
        access_status = paper_doc.get("access_status")
        licence = paper_doc.get("license")
        can_quote = quote_permitted(licence, access_status)
        contexts = entry.get("contexts") or {}
        claims_by_id = {item["claim_id"]: item for item in entry["claims"]}
        for r in normal_claim_rows(entry, seen[entry["paper_id"]], claim_statuses):
            if is_ret:
                r = {**r, "paper_retracted": True}
            else:
                r = dict(r)
            if access_status is not None:
                r["access_status"] = access_status
            item = claims_by_id.get(r["claim_id"])
            if item is not None:
                normal = item["normal"]
                stored = item["stored"]
                ctx_obj = contexts.get(normal["context_id"]) or {}
                strain = ctx_obj.get("strain_or_population")
                if isinstance(strain, str) and strain.strip():
                    r["strain_or_population"] = " ".join(strain.split()).strip()
                loc = normal.get("locator") or stored.get("locator")
                if isinstance(loc, dict):
                    loc_out: dict[str, str] = {}
                    sec = _scalar(loc.get("section"))
                    fig = _scalar(loc.get("figure_or_table"))
                    if isinstance(sec, str) and sec.strip():
                        loc_out["section"] = sec.strip()
                    if isinstance(fig, str) and fig.strip():
                        loc_out["figure_or_table"] = fig.strip()
                    if loc_out:
                        r["locator"] = loc_out
                    raw_quote = loc.get("quote")
                    if isinstance(raw_quote, str) and raw_quote.strip():
                        if can_quote:
                            r["quote"] = raw_quote.strip()
                        else:
                            r["quote_withheld"] = (
                                "the paper's licence ("
                                + (licence if isinstance(licence, str) else "not recorded")
                                + ") does not permit reuse of its text"
                            )
                stats = _clean_reported_stats(normal.get("reported_stats") or stored.get("reported_stats"))
                if stats is not None:
                    r["reported_stats"] = stats
            rows.append(r)
    return rows, years, left_out


def claims_map_input(papers_root: Path, reg: Registry) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict]]:
    """For the entries under papers_root: the rows of `claims_normalised`, the year of each paper, and
    an empty left_out list. Raises on unsupported schema_version or a paper_id carried by two entry folders."""
    entries = _read_entries(papers_root, reg)
    claim_statuses = resolve_papers_verification_statuses(papers_root, entries)
    return _claims_map_rows_and_years(entries, [], claim_statuses=claim_statuses)


# ---------------------------------------------------------------- contributor points

POINTS_FILE = "points.json"
CONTRIBUTORS_FILE = "contributors.json"
REVIEWS_FILE = "reviews.json"
POINT_WEIGHTS = {"paper": 10, "claim": 1, "review": 5, "rerun": 8}
MAX_CLAIM_POINTS_PER_PAPER = 100


def _data_checks(papers_root: Path, only_dirs: set[Path]) -> tuple[set[Path], list[dict[str, str]]]:
    """Run `data_tables.check_data_entry` once on each kept paper folder that has data or receipts.

    Returns the folders whose data passes, and {"paper_id", "folder", "reason"} for each folder whose data.yaml fails
    its check (left out of agreement and rerun counts, as the depth badge leaves it off). A failing receipt, or
    receipts with no data.yaml, raises DataTableError.
    """
    from a4b import data_tables as dt

    root = Path(papers_root)
    candidates = sorted({p.parent for pat in ("*/*/data.yaml", "*/*/reproductions") for p in root.glob(pat)})
    passed: set[Path] = set()
    failed: list[dict[str, str]] = []
    for pdir in candidates:
        if pdir.resolve() not in only_dirs:
            continue
        has_data = (pdir / "data.yaml").exists() or (pdir / "data.yaml").is_symlink()
        verdict = dt.check_data_entry(pdir)
        if verdict["passed"]:
            passed.add(pdir.resolve())
            continue
        errors = verdict["errors"]
        receipt_problem = any(str(e).startswith("reproductions") for e in errors)
        if receipt_problem or not has_data:
            raise dt.DataTableError(f"{pdir}: data entry does not pass its check: {'; '.join(errors)}")
        failed.append({"paper_id": pdir.name, "folder": pdir.relative_to(root).as_posix(), "reason": "; ".join(errors)})
    return passed, failed


def _rerun_counts_by_login(papers_root: Path, dirs: set[Path]) -> dict[str, tuple[str, int]]:
    """Count data rerun receipts (reproductions/<login>.yaml) per casefolded provenance.contributor.

    `dirs` are paper folders whose data passed `_data_checks`. The credit goes to the receipt's own login, never to
    the data contributor.
    """
    from a4b import data_tables as dt

    schema = dt._load_data_schema("reproduction.schema.json")
    counts: dict[str, tuple[str, int]] = {}
    for repro_dir in sorted(Path(papers_root).glob("*/*/reproductions")):
        if repro_dir.parent.resolve() not in dirs:
            continue
        for rpath in sorted(repro_dir.glob("*.yaml")):
            rdoc = dt._load_checked_yaml(rpath, dt.MAX_REPRODUCTION_YAML_BYTES, schema, str(rpath))
            login = _normalise_contributor_name(
                rdoc["provenance"]["contributor"], str(rpath), field="provenance.contributor"
            )
            if login is None:
                raise dt.DataTableError(f"{rpath}: provenance.contributor is empty")
            name, n = counts.get(login.casefold(), (login, 0))
            counts[login.casefold()] = (name, n + 1)
    return counts


def review_and_rerun_tallies(
    papers_root: Path, entries: list[dict[str, Any]], *, only_dirs: set[Path] | None = None,
    allow_untracked_reviews: set[Path] | None = None,
) -> dict[str, Any]:
    """Scan reviews, rerun receipts and data checks once, for the paper folders in `entries` only.

    With `only_dirs` (resolved paths), only those folders among them are scanned and checked.

    Returns {"reviews": reviews.review_tally(...), "reruns": {casefolded login: (login, receipts)},
    "data_changed_reviews": reviews counted with the data_supports check skipped, "invalid_reviews": reviews that fail validation, named and left out, "history": the claims-history cache the agreement counts reuse, "unscored_reviews": stale reviews whose reviewed claims version was not found in git history, "keep": the entry folders, "data_dirs": folders whose data passes, "data_excluded": data entries left out because data.yaml fails its check}.
    Pass the result to `contributor_points` and `contributor_profiles` so an export reads each file once.
    """
    from a4b.reviews import review_tally

    keep = {Path(e["dir"]).resolve() for e in entries if e.get("dir")}
    if only_dirs is not None:
        keep &= only_dirs
    data_dirs, data_excluded = _data_checks(Path(papers_root), keep)
    unscored: list[dict[str, str]] = []
    data_changed: list[dict[str, str]] = []
    invalid: list[dict[str, str]] = []
    history: dict[Path, Any] = {}
    first_filings_out: list[Any] = []
    return {
        "reviews": review_tally(Path(papers_root), stale_reviews=unscored, only_dirs=keep,
                                data_changed_reviews=data_changed, invalid_reviews=invalid, history_cache=history,
                                first_filings_out=first_filings_out,
                                allow_untracked_reviews=allow_untracked_reviews),
        "unscored_reviews": unscored,
        "data_changed_reviews": data_changed,
        "invalid_reviews": invalid,
        "history": history,
        "first_filings": first_filings_out[0] if first_filings_out else None,
        "reruns": _rerun_counts_by_login(Path(papers_root), data_dirs),
        "keep": keep,
        "data_dirs": data_dirs,
        "data_excluded": data_excluded,
    }


def _data_agreement_by_login(papers_root: Path, dirs: set[Path]) -> dict[str, dict[str, int]]:
    """Data table agreement counts keyed by casefolded contributor login, over the paper folders in `dirs` only."""
    from a4b.data_tables import contributor_agreement

    by_cf: dict[str, dict[str, int]] = {}
    for uid, row in contributor_agreement(Path(papers_root), only_dirs=dirs).items():
        login = _normalise_contributor_name(
            row.get("login"), f"data.yaml contributor_id {uid}", field="provenance.contributor"
        )
        if login is None:
            continue
        group = login.casefold()
        acc = by_cf.setdefault(
            group, {"checked": 0, "agreed": 0, "disagreed": 0, "not_comparable": 0}
        )
        for field in ("checked", "agreed", "disagreed", "not_comparable"):
            acc[field] += int(row[field])
    return by_cf


def _warn_unscored_reviews(unscored: list[dict[str, str]]) -> None:
    from a4b.reviews import (
        FIRST_FILING_MERGE_COMMIT,
        FIRST_FILING_NOT_IN_GIT,
        FIRST_FILING_OTHER_ACCOUNT,
        FIRST_FILING_UNREADABLE,
        FIRST_FILING_UNTRACKED,
    )

    by_reason = (
        (FIRST_FILING_NOT_IN_GIT, "scored {n} {noun} on the file as it is now: the folder is in no git repository, so no first filing could be read."),
        (FIRST_FILING_UNTRACKED, "scored {n} {noun} on the file as it is now: the review file is not tracked by git, so no first filing could be read."),
        (FIRST_FILING_UNREADABLE, "gave 0 points to {n} {noun}: first filing of the review cannot be read from git."),
        (FIRST_FILING_OTHER_ACCOUNT, "gave 0 points to {n} {noun}: first filing of the review was filed by another account."),
        (FIRST_FILING_MERGE_COMMIT, "gave 0 points to {n} {noun}: first filing of the review reached main in a merge commit."),
    )
    handled = 0
    for reason, template in by_reason:
        n = sum(x["reason"] == reason for x in unscored)
        if n:
            handled += n
            noun = "review" if n == 1 else "reviews"
            print("WARNING: " + template.format(n=n, noun=noun), file=sys.stderr)
    zero = len(unscored) - handled
    if not zero:
        return
    noun = "review" if zero == 1 else "reviews"
    print(
        f"WARNING: gave 0 points to {zero} stale {noun}: the reviewed claims version was not found in git history.",
        file=sys.stderr,
    )


def _tallies_with_warning(papers_root: Path, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """`review_and_rerun_tallies` for a caller that passed no `scan`: invalid reviews are named on stderr, not dropped silently."""
    tallies = review_and_rerun_tallies(papers_root, entries)
    tallies["invalid_reviews"][:] = _unique_by_path(tallies["invalid_reviews"])
    _warn_invalid_reviews(tallies["invalid_reviews"])
    return tallies


def _write_review_exclusions_csv(
    path: Path, papers_root: Path, *, invalid: list[dict[str, str]], unscored: list[dict[str, str]],
    data_changed: list[dict[str, str]],
) -> None:
    """One row per review left out or counted with a check skipped: file, what happened and why."""
    from a4b.reviews import FIRST_FILING_NOT_IN_GIT, FIRST_FILING_UNTRACKED

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["review", "outcome", "reason"], lineterminator="\n")
    writer.writeheader()
    root = Path(papers_root).resolve()
    for outcome, items in (("invalid_left_out", invalid), ("unscored", unscored), ("data_check_skipped", data_changed)):
        for item in items:
            try:
                rel = Path(item["path"]).resolve().relative_to(root).as_posix()
            except ValueError:
                rel = item["path"]
            named = (
                "scored_on_current_file"
                if item["reason"] in (FIRST_FILING_NOT_IN_GIT, FIRST_FILING_UNTRACKED)
                else outcome
            )
            writer.writerow({"review": rel, "outcome": named, "reason": item["reason"].replace(str(root) + "/", "")})
    path.write_text(buf.getvalue(), encoding="utf-8")


def _warn_invalid_reviews(invalid: list[dict[str, str]]) -> None:
    if not invalid:
        return
    noun = "review" if len(invalid) == 1 else "reviews"
    print(f"WARNING: left {len(invalid)} invalid {noun} out of the counts:", file=sys.stderr)
    for item in invalid:
        print(f"  - {item['path']}: {item['reason']}", file=sys.stderr)


def _unique_by_path(items: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    out = []
    for item in items:
        if item["path"] not in seen:
            seen.add(item["path"])
            out.append(item)
    return out


def _warn_data_changed_reviews(changed: list[dict[str, str]]) -> None:
    if not changed:
        return
    noun = "review" if len(changed) == 1 else "reviews"
    print(f"WARNING: counted {len(changed)} {noun} without the data_supports check: data.yaml changed after the review.",
          file=sys.stderr)


def _warn_data_excluded(data_excluded: list[dict[str, str]]) -> None:
    if not data_excluded:
        return
    noun = "entry" if len(data_excluded) == 1 else "entries"
    print(
        f"WARNING: left {len(data_excluded)} data {noun} out of agreement and rerun counts because data.yaml fails its check:",
        file=sys.stderr,
    )
    for item in data_excluded:
        print(f"  - {item['paper_id']} ({item['folder']}): {item['reason']}", file=sys.stderr)


def _warn_stale_reviews(stale_reviews: list[dict[str, str]]) -> None:
    if not stale_reviews:
        return
    noun = "review" if len(stale_reviews) == 1 else "reviews"
    print(
        f"Skipped {len(stale_reviews)} stale {noun} from claim agreement counts.",
        file=sys.stderr,
    )


def _is_open_question_item(c: Any) -> bool:
    if not isinstance(c, dict):
        return False
    inner = c.get("normal") or c.get("stored") or c
    return isinstance(inner, dict) and inner.get("claim_type") == "open_question"


def _entry_claim_counts(entry: dict[str, Any]) -> tuple[int, int, int]:
    """Return (total_claims, scored_finding_claims, open_question_claims) for one entry."""
    bio = entry.get("claims", [])
    n_oq = sum(1 for c in bio if _is_open_question_item(c))
    n_scored = (len(bio) - n_oq) + len(entry.get("method_performance_claims", []))
    return n_scored + n_oq, n_scored, n_oq


def _entry_points(n_claims: int) -> int:
    if n_claims <= 0:
        return 0
    return POINT_WEIGHTS["paper"] + min(n_claims * POINT_WEIGHTS["claim"], MAX_CLAIM_POINTS_PER_PAPER)


def contributor_points(
    entries: list[dict[str, Any]],
    entries_left_out: int = 0,
    papers_root: Path | None = None,
    *,
    scan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Points per contributor across validated version 0.2/0.3/0.4 entries and merged review files.

    Each entry with at least one claim earns `POINT_WEIGHTS["paper"]` plus at most `MAX_CLAIM_POINTS_PER_PAPER`
    claim points (zero-claim entries earn 0 points), while `claims` keeps the total claims entered. Each review file
    under `papers_root` earns its `provenance.reviewer` `POINT_WEIGHTS["review"]` points flat when it caught its
    planted claim or when the paper had none (a missed plant earns 0). A review made stale by a later edit to
    claims.yaml is judged against the version it reviewed, recovered from git history; when that version is not found
    it earns 0 and is named in the stale list. Each rerun receipt earns
    its own login `POINT_WEIGHTS["rerun"]` points. Reviews and receipts on folders not in `entries` earn nothing.
    Contributor names are
    compared without case (casefold), keeping the spelling of the first paper entry in sorted paper order (or first
    review file when a reviewer has no papers); non-printable names and names matching `NO_CONTRIBUTOR_LABEL`
    (casefold) are refused. Entries that omit provenance or carry a blank contributor are counted together in one row
    (`contributor: None`, labelled `NO_CONTRIBUTOR_LABEL`). Rows are sorted by points descending, then contributor
    name ascending.
    """
    if entries_left_out < 0:
        raise ValueError(f"entries_left_out must be >= 0, got {entries_left_out}")
    ordered = sorted(
        entries,
        key=lambda e: (e.get("paper_id") or e["paper"].get("paper_id") or "", e.get("dir") or ""),
    )
    w_paper = POINT_WEIGHTS["paper"]
    w_claim = POINT_WEIGHTS["claim"]
    w_review = POINT_WEIGHTS["review"]
    w_rerun = POINT_WEIGHTS["rerun"]
    tallies: dict[str | None, list[int]] = {}
    display_names: dict[str | None, str | None] = {}
    for entry in ordered:
        key = _entry_contributor_key(entry)
        group = key.casefold() if key is not None else None
        display_names.setdefault(group, key)
        n_claims, n_scored, n_oq = _entry_claim_counts(entry)
        cur = tallies.setdefault(group, [0, 0, 0, 0, 0, 0])
        if n_scored > 0 or n_oq == 0:
            cur[0] += 1
        cur[1] += n_scored
        cur[4] += _entry_points(n_scored)
        cur[5] += n_oq
    if papers_root is not None:
        tallies_ = scan if scan is not None else _tallies_with_warning(Path(papers_root), entries)
        for group, row in tallies_["reviews"].items():
            display_names.setdefault(group, row["login"])
            cur = tallies.setdefault(group, [0, 0, 0, 0, 0, 0])
            cur[2] += row["reviews"]
            cur[4] += row["reviews"] * w_review
        for group, (rerunner, n_reruns) in tallies_["reruns"].items():
            display_names.setdefault(group, rerunner)
            cur = tallies.setdefault(group, [0, 0, 0, 0, 0, 0])
            cur[3] += n_reruns
            cur[4] += n_reruns * w_rerun
    rows = [
        {
            "contributor": display_names[group],
            "contributor_label": display_names[group] if display_names[group] is not None else NO_CONTRIBUTOR_LABEL,
            "papers": n_papers,
            "claims": n_claims,
            **({"open_questions": n_oq} if n_oq > 0 else {}),
            "reviews": n_reviews,
            "reruns": n_reruns,
            "points": n_points,
        }
        for group, (n_papers, n_claims, n_reviews, n_reruns, n_points, n_oq) in tallies.items()
    ]
    rows.sort(key=lambda r: (-r["points"], r["contributor"] is None, (r["contributor"] or "").casefold()))
    return {
        "schema_version": SCHEMA_VERSION,
        "weights": {"paper": w_paper, "claim": w_claim, "review": w_review, "rerun": w_rerun},
        "counts": {
            "contributors": len(rows),
            "papers": sum(r["papers"] for r in rows),
            "claims": sum(r["claims"] for r in rows),
            "reviews": sum(r["reviews"] for r in rows),
            "reruns": sum(r["reruns"] for r in rows),
            "points": sum(r["points"] for r in rows),
            "entries_left_out": entries_left_out,
        },
        "rows": rows,
    }


def _blank_profile(contributor: str) -> dict[str, Any]:
    return {
        "contributor": contributor,
        "papers": 0,
        "claims": 0,
        "reviews": 0,
        "reruns": 0,
        "points": 0,
        "planted_checks": 0,
        "planted_caught": 0,
        "review_shared_claims": 0,
        "review_agreed_claims": 0,
        "checked": 0,
        "agrees": 0,
        "different_form": 0,
        "overclaim": 0,
        "conflicts": 0,
        "conflicts_reviews_differ": 0,
        "cannot_check": 0,
        "data_checked": 0,
        "data_agreed": 0,
        "data_disagreed": 0,
        "data_not_comparable": 0,
        "entries": [],
    }


def contributor_profiles(
    entries: list[dict[str, Any]],
    papers_root: Path | None = None,
    *,
    stale_reviews: list[dict[str, str]] | None = None,
    scan: dict[str, Any] | None = None,
    disagreement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Per-contributor totals, review and agreement counts, and submitted entries for contributor pages.

    The claim agreement counts and each reviewer's agreement with the other review come from
    `reviews.review_disagreement`, read here unless the caller passes its result as `disagreement`.
    """
    ordered = sorted(
        entries,
        key=lambda e: (e.get("paper_id") or e["paper"].get("paper_id") or "", e.get("dir") or ""),
    )
    resolved_root = Path(papers_root).resolve() if papers_root is not None else None
    w_review = POINT_WEIGHTS["review"]
    w_rerun = POINT_WEIGHTS["rerun"]
    groups: dict[str, dict[str, Any]] = {}
    for entry in ordered:
        key = _entry_contributor_key(entry)
        if key is None:
            continue
        group = key.casefold()
        paper_doc = entry["paper"]
        pid = entry.get("paper_id") or paper_doc.get("paper_id") or ""
        raw_title = paper_doc.get("title")
        title = _clean_title(raw_title) if isinstance(raw_title, str) and raw_title.strip() else "untitled paper"
        year = paper_doc.get("year") if isinstance(paper_doc.get("year"), int) else None
        n_claims, n_scored, n_oq = _entry_claim_counts(entry)
        pts = _entry_points(n_scored)
        entry_rel = _entry_rel_path(entry.get("dir"), resolved_root)
        prof = groups.setdefault(group, _blank_profile(key))
        if n_scored > 0 or n_oq == 0:
            prof["papers"] += 1
        prof["claims"] += n_scored
        if n_oq > 0:
            prof["open_questions"] = prof.get("open_questions", 0) + n_oq
        prof["points"] += pts
        prof["entries"].append(
            {
                "paper_id": pid,
                "title": title,
                "year": year,
                "url": _paper_url(paper_doc),
                "entry_rel": entry_rel,
                "claims": n_scored,
                **({"open_questions": n_oq} if n_oq > 0 else {}),
                "points": pts,
                "retracted": paper_doc.get("retracted") is True,
            }
        )
    if papers_root is not None:
        papers_path = Path(papers_root)
        tallies_ = scan if scan is not None else _tallies_with_warning(papers_path, entries)
        for group, row in tallies_["reviews"].items():
            prof = groups.setdefault(group, _blank_profile(row["login"]))
            prof["reviews"] += row["reviews"]
            prof["points"] += row["reviews"] * w_review
            prof["planted_checks"] = row["planted"]
            prof["planted_caught"] = row["caught"]
        for group, (rerunner, n_reruns) in tallies_["reruns"].items():
            prof = groups.setdefault(group, _blank_profile(rerunner))
            prof["reruns"] += n_reruns
            prof["points"] += n_reruns * w_rerun

        if disagreement is None:
            from a4b.reviews import review_disagreement

            skipped = stale_reviews if stale_reviews is not None else []
            disagreement = review_disagreement(
                papers_path, stale_reviews=skipped, only_dirs=tallies_["keep"],
                invalid_reviews=tallies_.get("invalid_reviews"), history_cache=tallies_.get("history"),
            )
            if stale_reviews is None:
                _warn_stale_reviews(skipped)
        for group, counts in disagreement["contributors"].items():
            if group in groups:
                for field in ("checked", "agrees", "different_form", "overclaim", "conflicts",
                              "conflicts_reviews_differ", "cannot_check"):
                    groups[group][field] = int(counts[field])
        for group, row in disagreement["reviewers"].items():
            if group in groups:
                groups[group]["review_shared_claims"] = int(row["shared"])
                groups[group]["review_agreed_claims"] = int(row["agreed"])

        data_agree = _data_agreement_by_login(papers_path, tallies_["data_dirs"])
        for group, counts in data_agree.items():
            if group in groups:
                groups[group]["data_checked"] = counts["checked"]
                groups[group]["data_agreed"] = counts["agreed"]
                groups[group]["data_disagreed"] = counts["disagreed"]
                groups[group]["data_not_comparable"] = counts["not_comparable"]

    contributors = sorted(groups.values(), key=lambda r: (-r["points"], r["contributor"].casefold()))
    return {"schema_version": SCHEMA_VERSION, "contributors": contributors}


def paper_reviews(disagreement: dict[str, Any], papers_root: Path) -> dict[str, Any]:
    """reviews.json: per paper with a counted review, its reviews, each claim they checked with every verdict and whether
    the reviews differ on it, and how many claims they differ on (`reviews.review_disagreement`)."""
    resolved_root = Path(papers_root).resolve()
    papers = [
        {"paper_id": paper["paper_id"], "entry_rel": _entry_rel_path(folder, resolved_root), "reviews": paper["reviews"],
         "claims_reviews_differ": paper["claims_reviews_differ"], "claims": paper["claims"]}
        for folder, paper in disagreement["papers"].items()
    ]
    papers.sort(key=lambda p: (p["paper_id"], p["entry_rel"] or ""))
    return {"schema_version": SCHEMA_VERSION, "papers": papers}


def _quest_summary_inputs(
    entries: list[dict[str, Any]],
    *,
    papers_root: Path | None = None,
    reviews_doc: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    resolved_root = Path(papers_root).resolve() if papers_root is not None else None
    papers_by_id: dict[str, dict[str, Any]] = {}
    for entry in sorted(
        entries,
        key=lambda e: (e.get("paper_id") or e["paper"].get("paper_id") or "", e.get("dir") or ""),
    ):
        paper_doc = entry["paper"]
        pid = entry.get("paper_id") or paper_doc.get("paper_id") or ""
        if not pid:
            raise ValueError(f"quests_summary: entry {entry.get('dir') or '<unknown>'} has empty paper_id")
        if not is_entered_paper_doc(paper_doc):
            continue
        raw_title = paper_doc.get("title")
        title = _clean_title(raw_title) if isinstance(raw_title, str) and raw_title.strip() else "untitled paper"
        contrib = _entry_contributor_key(entry)
        entry_rel = _entry_rel_path(entry.get("dir"), resolved_root)
        papers_by_id[pid] = {
            "paper_id": pid,
            "title": title,
            "url": _paper_url(paper_doc),
            "entry_rel": entry_rel,
            "contributor": contrib,
        }
    reviews_by_paper = {
        p["paper_id"]: p
        for p in (reviews_doc or {}).get("papers", [])
        if isinstance(p, dict) and p.get("paper_id")
    }
    return papers_by_id, reviews_by_paper


def quests_summary(
    entries: list[dict[str, Any]],
    *,
    papers_root: Path | None = None,
    reviews_doc: dict[str, Any] | None = None,
    quests_path: str | Path | None = None,
    completions_path: str | Path | None = None,
    frozen_completions: dict[str, dict[str, Any]] | None = None,
    reg: Registry | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """quests.json: curated finite Missions / Quests with progress counts and Completed-by contributor walls."""
    quest_list = load_quests(quests_path or QUESTS_FILE)
    papers_by_id, reviews_by_paper = _quest_summary_inputs(
        entries, papers_root=papers_root, reviews_doc=reviews_doc
    )
    return summarize_quests(
        quest_list,
        papers_by_id=papers_by_id,
        reviews_by_paper=reviews_by_paper,
        frozen_completions=frozen_completions,
        completions_path=completions_path,
        papers_root=papers_root,
        reg=reg,
        repo_root=repo_root,
    )


def freeze_quests(
    papers_root: str | Path,
    *,
    reg: Registry | None = None,
    cache_dir: str | Path | None = None,
    quests_path: str | Path | None = None,
    completions_path: str | Path | None = None,
) -> dict[str, Any]:
    """Scan validated entries and reviews and freeze any newly completed active quests into the ledger."""
    papers_path = Path(papers_root)
    if not papers_path.is_dir():
        raise FileNotFoundError(f"papers root {papers_path} not found")
    preloaded_papers = _refuse_demo(papers_path)
    reg = reg or Registry.load()
    loaded = _load_site_entries(papers_path, reg, preloaded_papers=preloaded_papers, cache_dir=cache_dir)
    v02_entries = loaded["v02_entries"]
    from a4b.reviews import review_disagreement

    tallies = review_and_rerun_tallies(papers_path, v02_entries)
    disagreement = review_disagreement(
        papers_path,
        stale_reviews=[],
        only_dirs=tallies["keep"],
        invalid_reviews=tallies["invalid_reviews"],
        history_cache=tallies["history"],
        first_filings=tallies.get("first_filings"),
    )
    reviews_doc = paper_reviews(disagreement, papers_path)
    papers_by_id, reviews_by_paper = _quest_summary_inputs(
        v02_entries, papers_root=papers_path, reviews_doc=reviews_doc
    )
    return freeze_completed_quests(
        papers_by_id=papers_by_id,
        reviews_by_paper=reviews_by_paper,
        quests_path=quests_path,
        completions_path=completions_path,
        papers_root=papers_path,
        reg=reg,
    )


# ---------------------------------------------------------------- build


EXCLUSIONS_CSV_FILE = "exclusions.csv"
REVIEW_EXCLUSIONS_CSV_FILE = "review_exclusions.csv"
EXCLUSIONS_CSV_COLUMNS = ("paper_id", "folder", "stage", "reason")
_ENTRY_LOAD_ERRORS = (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError, TypeError, KeyError)
_ENTRY_CACHE_VERSION = "a4b-site-entry-cache-v2"
_ENTRY_CACHE_YAML_NAMES = ("paper.yaml", "experiments.yaml", "claims.yaml", "links.yaml")
_ENTRY_CACHE_FILE_RE = re.compile(r"^[0-9a-f]{64}\.json$")
_ENTRY_CACHE_MODULES = (
    "src/a4b/_common.py",
    "src/a4b/charset.py",
    "src/a4b/contributors.py",
    "src/a4b/disease_view.py",
    "src/a4b/normaliser.py",
    "src/a4b/registry.py",
    "src/a4b/schema_v02.py",
    "src/a4b/schema_validator.py",
    "src/a4b/site.py",
    "src/a4b/yaml_bounds.py",
)


def _hash_tree_files(h: Any, directory: Path, suffix: str) -> None:
    if not directory.is_dir():
        return
    for p in sorted(directory.rglob(f"*{suffix}"), key=lambda x: x.relative_to(directory).as_posix()):
        if p.is_symlink():
            raise ValueError(f"refusing symbolic link under {directory}: {p}")
        if p.is_file():
            rel = p.relative_to(directory).as_posix().encode("utf-8")
            raw = p.read_bytes()
            h.update(b"file\0" + rel + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)


def _entry_cache_env_digest(repo: Path, reg: Registry) -> str:
    import jsonschema

    h = hashlib.sha256()
    h.update(_ENTRY_CACHE_VERSION.encode("utf-8"))
    h.update(b"\0")
    h.update(str(getattr(reg, "v1_snapshot_sha256", "") or "").encode("utf-8"))
    h.update(b"\0")
    h.update(str(getattr(reg, "version", "") or "").encode("utf-8"))
    h.update(b"\0")
    h.update(b"py\0" + str(sys.version).encode("utf-8") + b"\0" + str(platform.python_version()).encode("utf-8"))
    h.update(b"\0yaml\0" + str(getattr(yaml, "__version__", "")).encode("utf-8"))
    h.update(b"\0js\0" + str(jsonschema.__dict__.get("__version__", "")).encode("utf-8"))
    for pkg_name in ("PyYAML", "jsonschema", "referencing"):
        try:
            pkg_ver = importlib.metadata.version(pkg_name)
        except importlib.metadata.PackageNotFoundError:
            pkg_ver = ""
        h.update(b"\0pkg\0" + pkg_name.encode("utf-8") + b"\0" + str(pkg_ver).encode("utf-8"))
    h.update(b"\0")
    seed_terms = getattr(reg, "_seed", None)
    if isinstance(seed_terms, dict):
        h.update(json.dumps(seed_terms, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))
    relations = getattr(reg, "relations", None)
    if isinstance(relations, list):
        h.update(json.dumps(relations, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))
    _hash_tree_files(h, repo / "schema", ".json")
    seed_yaml = repo / "registry" / "seed_terms.yaml"
    if seed_yaml.is_symlink():
        raise ValueError(f"refusing symbolic link: {seed_yaml}")
    if seed_yaml.is_file():
        raw = seed_yaml.read_bytes()
        h.update(b"seed\0" + str(len(raw)).encode("ascii") + b"\0")
        h.update(raw)
    for rel_mod in _ENTRY_CACHE_MODULES:
        mod_path = repo / rel_mod
        if mod_path.is_symlink():
            raise ValueError(f"refusing symbolic link: {mod_path}")
        if mod_path.is_file():
            raw = mod_path.read_bytes()
            h.update(b"mod\0" + rel_mod.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
    return h.hexdigest()


def _entry_cache_key(env_digest: str, rel_dir: str, entry_dir: Path) -> str | None:
    if entry_dir.is_symlink():
        return None
    h = hashlib.sha256()
    h.update(env_digest.encode("ascii"))
    h.update(b"\0" + os.fsencode(rel_dir) + b"\0")
    for fname in _ENTRY_CACHE_YAML_NAMES:
        fpath = entry_dir / fname
        if fpath.is_symlink():
            return None
        if fpath.is_file():
            raw = fpath.read_bytes()
            h.update(b"1\0" + fname.encode("ascii") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
        elif fpath.exists():
            return None
        else:
            h.update(b"0\0" + fname.encode("ascii") + b"\0")
    return h.hexdigest()


def _read_entry_cache(cache_path: Path, cache_file: Path, expected_key: str) -> str | None:
    """Return cached entry format kind ('v02') only for an intact validation receipt; never returns content."""
    shard_dir = cache_file.parent
    if cache_path.is_symlink() or shard_dir.is_symlink():
        return None
    try:
        payload = json.loads(read_regular_file(cache_file, max_bytes=64 * 1024).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if (
        payload.get("version") != _ENTRY_CACHE_VERSION
        or payload.get("key") != expected_key
        or payload.get("status") != "valid"
    ):
        return None
    kind = payload.get("kind")
    if kind == "v02":
        return kind
    return None


def _write_entry_cache(cache_path: Path, cache_file: Path, key: str, kind: str) -> None:
    if cache_path.is_symlink():
        raise ValueError(f"cache_dir must not be a symbolic link: {cache_path}")
    shard_dir = cache_file.parent
    if shard_dir.is_symlink():
        raise ValueError(f"refusing symbolic link cache subdirectory {shard_dir}")
    shard_dir.mkdir(parents=True, exist_ok=True)
    if cache_file.is_symlink():
        raise ValueError(f"refusing symbolic link cache file {cache_file}")
    serializable = {
        "version": _ENTRY_CACHE_VERSION,
        "key": key,
        "kind": kind,
        "status": "valid",
    }
    encoded = json.dumps(serializable, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{key[:8]}_", suffix=".tmp", dir=shard_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_path, cache_file)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _paper_id_from_doc(doc: Any, fallback: str) -> str:
    if isinstance(doc, dict) and isinstance(doc.get("paper_id"), str) and doc["paper_id"].strip():
        return doc["paper_id"].strip()
    return fallback


def _load_site_entries(
    papers_root: Path,
    reg: Registry,
    preloaded_papers: dict[Path, Any] | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Load stored entries under ``papers_root`` with per-entry validation isolation.

    Any entry that fails loading or validation is excluded, named (paper_id, folder, stage, reason),
    and counted instead of crashing the whole site export. Raises if no valid entry remains.
    """
    entry_dirs = sorted({
        p.parent
        for fname in ("paper.yaml", "experiments.yaml", "claims.yaml")
        for p in papers_root.rglob(fname)
    })
    if not entry_dirs:
        raise FileNotFoundError(f"no paper.yaml under {papers_root}")

    repo = find_repo_root()
    cache_path: Path | None = None
    env_digest: str | None = None
    used_cache_keys: set[str] = set()
    if cache_dir is not None:
        cache_path = Path(cache_dir)
        if cache_path.is_symlink():
            raise ValueError(f"cache_dir must not be a symbolic link: {cache_path}")
        cache_path.mkdir(parents=True, exist_ok=True)
        env_digest = _entry_cache_env_digest(repo, reg)

    view_entries: list[dict[str, Any]] = []
    paper_docs: dict[str, dict[str, Any]] = {}
    v02_entries: list[dict[str, Any]] = []
    excluded_entries: list[dict[str, str]] = []
    first_exc: Exception | None = None

    for entry_dir in entry_dirs:
        rel_dir = entry_dir.relative_to(papers_root).as_posix() if entry_dir != papers_root else entry_dir.name
        cache_key: str | None = None
        cache_file: Path | None = None
        cached_kind: str | None = None
        if cache_path is not None and env_digest is not None:
            cache_key = _entry_cache_key(env_digest, rel_dir, entry_dir)
            if cache_key is not None:
                cache_file = cache_path / cache_key[:2] / f"{cache_key}.json"
                cached_kind = _read_entry_cache(cache_path, cache_file, cache_key)

        paper_yaml = entry_dir / "paper.yaml"
        paper_doc: Any = _UNSET
        if not paper_yaml.is_symlink() and paper_yaml.is_file():
            resolved_paper_yaml = paper_yaml.resolve()
            if preloaded_papers is not None and resolved_paper_yaml in preloaded_papers:
                paper_doc = preloaded_papers[resolved_paper_yaml]
            else:
                try:
                    paper_doc = safe_yaml_load(paper_yaml.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, yaml.YAMLError):
                    paper_doc = _UNSET
        paper_id = _paper_id_from_doc(paper_doc, entry_dir.name)
        stage = "load"
        entry_cache_pending: tuple[Path, str, str] | None = None
        try:
            if paper_yaml.is_symlink():
                raise ValueError(f"{paper_yaml} is a symbolic link, not a regular file")
            if not paper_yaml.is_file():
                raise FileNotFoundError(f"{paper_yaml} is missing")
            entry_version(entry_dir, paper_doc=paper_doc)
            stage = "validate"
            for name in V02_ENTRY_FILES:
                fpath = entry_dir / f"{name}.yaml"
                if fpath.is_symlink():
                    raise ValueError(f"{fpath} is a symbolic link, not a regular file")
            skip_validation = cached_kind == "v02"
            read_doc = read_entry(entry_dir, reg, repo, paper_doc=paper_doc, skip_validation=skip_validation)
            _entry_contributor_key({"dir": str(entry_dir), "paper_id": read_doc["paper_id"], "paper": read_doc["paper"]})
            view_doc = view_from_entry(read_doc)
            view_entries.append(view_doc)
            v02_entries.append(read_doc)
            paper_docs[read_doc["paper_id"]] = read_doc["paper"]
            if skip_validation and cache_key is not None:
                used_cache_keys.add(cache_key)
            elif cache_file is not None and cache_key is not None:
                entry_cache_pending = (cache_file, cache_key, "v02")
        except _ENTRY_LOAD_ERRORS as exc:
            if first_exc is None:
                first_exc = exc
            excluded_entries.append({
                "paper_id": paper_id,
                "folder": rel_dir,
                "stage": stage,
                "reason": str(exc) or type(exc).__name__,
            })
        if cache_path is not None and entry_cache_pending is not None:
            pending_file, pending_key, pending_kind = entry_cache_pending
            try:
                _write_entry_cache(cache_path, pending_file, pending_key, pending_kind)
                used_cache_keys.add(pending_key)
            except (OSError, ValueError, UnicodeEncodeError) as exc:
                sys.stderr.write(
                    f"warning: skipping entry cache write for {paper_id}: {type(exc).__name__}\n"
                )

    if not view_entries:
        if len(excluded_entries) == 1 and first_exc is not None:
            raise first_exc
        summary = "; ".join(f"{x['paper_id']} ({x['reason']})" for x in excluded_entries)
        raise ValueError(f"all {len(excluded_entries)} stored entries under {papers_root} failed validation: {summary}")

    if cache_path is not None and used_cache_keys:
        for shard in cache_path.iterdir():
            if shard.is_symlink() or not shard.is_dir() or len(shard.name) != 2:
                continue
            for item in shard.iterdir():
                if not item.is_symlink() and item.is_file() and _ENTRY_CACHE_FILE_RE.fullmatch(item.name):
                    if item.stem not in used_cache_keys:
                        item.unlink(missing_ok=True)

    check_unique_paper_ids([e["paper_id"] for e in view_entries], papers_root)
    return {
        "view_entries": view_entries,
        "paper_docs": paper_docs,
        "v02_entries": v02_entries,
        "excluded_entries": excluded_entries,
    }


def _warn_excluded_entries(excluded_entries: list[dict[str, str]]) -> None:
    if not excluded_entries:
        return
    noun = "entry" if len(excluded_entries) == 1 else "entries"
    print(
        f"WARNING: excluded {len(excluded_entries)} stored paper {noun} that failed validation:",
        file=sys.stderr,
    )
    for item in excluded_entries:
        print(
            f"  - {item['paper_id']} ({item['folder']}) [{item['stage']}]: {item['reason']}",
            file=sys.stderr,
        )


def _write_exclusions_csv(path: Path, excluded_entries: list[dict[str, str]]) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(EXCLUSIONS_CSV_COLUMNS), lineterminator="\n")
    writer.writeheader()
    for item in excluded_entries:
        writer.writerow({k: item[k] for k in EXCLUSIONS_CSV_COLUMNS})
    path.write_text(buf.getvalue(), encoding="utf-8")


def _paper_access_statuses(paper_docs: dict[str, dict[str, Any]]) -> dict[str, str]:
    return {
        pid: (doc.get("access_status") if isinstance(doc, dict) and isinstance(doc.get("access_status"), str) else "")
        for pid, doc in paper_docs.items()
    }


def disease_data(disease_ids: list[str], papers_root: str | Path, views_dir: str | Path,
                 include_share_alike: bool = False, reg: Registry | None = None,
                 _loaded: dict[str, Any] | None = None, _demo_checked: bool = False,
                 claim_statuses: dict[str, str] | None = None,
                 repo_root: str | Path | None = None,
                 _recomputed_by_claim: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
                 _precomputed_two_paper: list[dict[str, Any]] | None = None,
                 _precomputed_nodes: dict[str, dict[str, Any]] | None = None):
    """Yield (disease ID, site_data) for each disease, after the demo guard and the layer and source checks."""
    if not disease_ids:
        raise ValueError("give at least one disease ID")
    papers_root, views_dir = Path(papers_root), Path(views_dir)
    if not papers_root.is_dir():
        raise FileNotFoundError(f"papers root {papers_root} not found")
    preloaded_papers = None if _demo_checked else _refuse_demo(papers_root)
    reg = reg or Registry.load()
    table = _source_table()
    loaded = _loaded if _loaded is not None else _load_site_entries(
        papers_root, reg, preloaded_papers=preloaded_papers
    )
    view_entries = loaded["view_entries"]
    statuses = (
        claim_statuses if claim_statuses is not None
        else resolve_papers_verification_statuses(
            papers_root,
            view_entries,
            repo_root=repo_root,
            access_statuses=_paper_access_statuses(loaded["paper_docs"]),
        )
    )
    recomp = _recomputed_by_claim
    if recomp is None and disease_view is _REAL_DISEASE_VIEW:
        resolved_repo = Path(repo_root) if repo_root else find_repo_root()
        recomp = stage1_claim_evidence_for_dirs(
            [Path(e["dir"]) for e in loaded["v02_entries"] if e.get("dir")],
            repo_root=resolved_repo,
            claim_statuses=statuses,
        )
    papers = _paper_info(view_entries, papers_root=papers_root, paper_docs=loaded["paper_docs"])
    precomp_tp = _precomputed_two_paper
    precomp_nodes = _precomputed_nodes
    if precomp_tp is None and disease_view is _REAL_DISEASE_VIEW and len(disease_ids) > 1 and loaded["v02_entries"]:
        from a4b.claim_identity import build_two_paper_edges as _build_tp, group_claim_links as _group_links

        tp_rows, tp_years, _ = _claims_map_rows_and_years(loaded["v02_entries"], [], claim_statuses=statuses)
        tp_authors = {
            e["paper_id"]: e["paper"].get("authors")
            for e in loaded["v02_entries"]
            if e["paper"].get("authors")
        }
        tp_nodes_raw, _, _ = _group_links(tp_rows, reg)
        precomp_nodes = {nid: {k: v for k, v in n.items() if k not in ("claims", "papers")} for nid, n in tp_nodes_raw.items()}
        precomp_tp = _build_tp(
            tp_rows,
            tp_years,
            reg,
            authors_by_paper=tp_authors or None,
            recomputed_by_claim=recomp,
            predicate_family_labels={**PREDICATES, **FAMILIES},
        )
    with tempfile.TemporaryDirectory(prefix="a4b_site_") as tmp:
        staged = _stage_views(views_dir, [OPEN] + (["combined"] if include_share_alike else []), Path(tmp))
        for raw in disease_ids:
            disease = normalise_curie(raw)
            kwargs = (
                {
                    "entries": view_entries,
                    "claim_statuses": statuses,
                    "v02_entries": loaded["v02_entries"],
                    "recomputed_by_claim": recomp,
                    **(
                        {"precomputed_two_paper": precomp_tp, "precomputed_nodes": precomp_nodes}
                        if precomp_tp is not None and precomp_nodes is not None
                        else {}
                    ),
                }
                if disease_view is _REAL_DISEASE_VIEW
                else {}
            )
            view = disease_view(disease, papers_root, staged, OPEN, reg, **kwargs)
            _check_view(view, (OPEN,), table)
            combined = None
            if include_share_alike:
                combined = disease_view(disease, papers_root, staged, "combined", reg, **kwargs)
                _check_view(combined, (OPEN, SHARE_ALIKE), table)
            yield disease, site_data(view, combined, papers, reg, _Sources(table), claim_statuses=statuses)


def _summary(disease: str, data: dict[str, Any], fname: str) -> dict[str, Any]:
    mp = data["map"]
    return {"id": disease, "name": data["disease"]["name"], "file": fname,
            "genes": data["stats"]["genes_associated"], "claims": data["stats"]["claims_from_papers"],
            "nodes": _count(mp["nodes"], "type"), "edges": _count(mp["edges"], "kind"),
            "share_alike_edges": sum(x["share_alike"] for x in mp["edges"])}


def export_site_data(disease_ids: list[str], papers_root: str | Path, views_dir: str | Path, out_dir: str | Path,
                     include_share_alike: bool = False, reg: Registry | None = None,
                     release_dir: str | Path | None = None,
                     github_repo: str = "Harlan144/Agents4Bio",
                     release_tag: str = "map-latest",
                     repo_root: str | Path | None = None,
                     only_dirs: set[Path] | None = None,
                     cache_dir: str | Path | None = None,
                     allow_untracked_reviews: set[Path] | None = None,
                     quests_path: str | Path | None = None,
                     completions_path: str | Path | None = None) -> dict[str, Any]:
    """Write one JSON file of site_data per disease, claims_map.json, points.json, contributors.json, reviews.json,
    exclusions.csv and index.json listing them, into out_dir. Nothing is written unless every disease passes the checks.

    With `only_dirs` (resolved paper folders), reviews, claim agreement and receipt checks cover those folders only;
    the gate's dry run uses it so a bad review or receipt elsewhere cannot fail an unrelated pull request."""
    if not disease_ids:
        raise ValueError("give at least one disease ID")
    if release_dir is not None and include_share_alike:
        raise ValueError("release_dir SQLite bundle supports open_core only (cannot combine with include_share_alike)")
    papers_path = Path(papers_root)
    if not papers_path.is_dir():
        raise FileNotFoundError(f"papers root {papers_path} not found")
    preloaded_papers = _refuse_demo(papers_path)
    reg = reg or Registry.load()
    loaded = _load_site_entries(papers_path, reg, preloaded_papers=preloaded_papers, cache_dir=cache_dir)
    v02_entries = loaded["v02_entries"]
    excluded_entries = loaded["excluded_entries"]
    from a4b.reviews import review_disagreement

    stale_reviews: list[dict[str, str]] = []
    tallies = review_and_rerun_tallies(
        papers_path, v02_entries, only_dirs=only_dirs, allow_untracked_reviews=allow_untracked_reviews,
    )
    verdicts_by_paper: dict[str, dict[str, list[dict[str, Any]]]] = {}
    disagreement = review_disagreement(
        papers_path,
        stale_reviews=stale_reviews,
        only_dirs=tallies["keep"],
        invalid_reviews=tallies["invalid_reviews"],
        history_cache=tallies["history"],
        verdicts_out=verdicts_by_paper,
        first_filings=tallies.get("first_filings"),
    )
    claim_statuses = resolve_papers_verification_statuses(
        papers_path,
        loaded["view_entries"] + v02_entries,
        repo_root=repo_root,
        only_dirs=tallies["keep"],
        history_cache=tallies["history"],
        verdicts_by_paper=verdicts_by_paper,
        access_statuses=_paper_access_statuses(loaded["paper_docs"]),
    )
    stage1_excluded: list[dict[str, str]] = []
    recomputed_by_claim = stage1_claim_evidence_for_dirs(
        [Path(e["dir"]) for e in v02_entries if e.get("dir")],
        repo_root=Path(repo_root) if repo_root else find_repo_root(),
        excluded_out=stage1_excluded,
        claim_statuses=claim_statuses,
    )
    if stage1_excluded:
        print(
            f"WARNING: {len(stage1_excluded)} Stage-1 data.yaml folders excluded from two-paper recomputed support: "
            + ", ".join(ex["paper_id"] for ex in stage1_excluded),
            file=sys.stderr,
        )
    authors_by_paper = {
        e["paper_id"]: e["paper"].get("authors")
        for e in v02_entries
        if e["paper"].get("authors")
    }
    normal_rows, years, left_out = _claims_map_rows_and_years(v02_entries, [], claim_statuses=claim_statuses)
    claims = claims_map(
        normal_rows,
        years,
        left_out,
        reg,
        authors_by_paper=authors_by_paper or None,
        recomputed_by_claim=recomputed_by_claim or None,
    )
    pages = list(disease_data(
        disease_ids, papers_path, views_dir, include_share_alike, reg,
        _loaded=loaded, _demo_checked=True, claim_statuses=claim_statuses, repo_root=repo_root,
        _recomputed_by_claim=recomputed_by_claim,
        _precomputed_two_paper=claims["two_paper_edges"],
        _precomputed_nodes={n["id"]: n for n in claims["nodes"]},
    ))
    points = contributor_points(v02_entries, entries_left_out=0, papers_root=papers_path, scan=tallies)
    profiles = contributor_profiles(v02_entries, papers_root=papers_path, stale_reviews=stale_reviews, scan=tallies,
                                    disagreement=disagreement)
    reviews_doc = paper_reviews(disagreement, papers_path)
    quest_list = load_quests(quests_path or QUESTS_FILE)
    q_papers_by_id, q_reviews_by_paper = _quest_summary_inputs(
        v02_entries, papers_root=papers_path, reviews_doc=reviews_doc
    )
    freeze_res = freeze_completed_quests(
        quest_list,
        papers_by_id=q_papers_by_id,
        reviews_by_paper=q_reviews_by_paper,
        completions_path=completions_path,
        papers_root=papers_path,
        persist=False,
        reg=reg,
        repo_root=repo_root,
    )
    quests_doc = quests_summary(
        v02_entries,
        papers_root=papers_path,
        reviews_doc=reviews_doc,
        quests_path=quests_path,
        frozen_completions=freeze_res["ledger"],
        reg=reg,
        repo_root=repo_root,
    )
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for disease, data in pages:
        fname = disease.replace(":", "_") + ".json"
        (out_dir / fname).write_text(json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf-8")
        written.append(_summary(disease, data, fname))
    (out_dir / CLAIMS_MAP_FILE).write_text(json.dumps(claims, ensure_ascii=False, indent=1, allow_nan=False),
                                           encoding="utf-8")
    (out_dir / POINTS_FILE).write_text(json.dumps(points, ensure_ascii=False, indent=1, allow_nan=False),
                                       encoding="utf-8")
    (out_dir / CONTRIBUTORS_FILE).write_text(json.dumps(profiles, ensure_ascii=False, indent=1, allow_nan=False),
                                             encoding="utf-8")
    (out_dir / REVIEWS_FILE).write_text(json.dumps(reviews_doc, ensure_ascii=False, indent=1, allow_nan=False),
                                        encoding="utf-8")
    (out_dir / QUESTS_EXPORT_FILE).write_text(json.dumps(quests_doc, ensure_ascii=False, indent=1, allow_nan=False),
                                              encoding="utf-8")
    _write_exclusions_csv(out_dir / EXCLUSIONS_CSV_FILE, excluded_entries)
    _warn_excluded_entries(excluded_entries)
    _warn_stale_reviews(stale_reviews)
    _warn_unscored_reviews(tallies["unscored_reviews"])
    _warn_data_changed_reviews(tallies["data_changed_reviews"])
    tallies["invalid_reviews"][:] = _unique_by_path(tallies["invalid_reviews"])
    _warn_invalid_reviews(tallies["invalid_reviews"])
    listed = {(x["path"], x["reason"]) for x in stale_reviews}
    stale_reviews.extend(x for x in tallies["unscored_reviews"] if (x["path"], x["reason"]) not in listed)
    _write_review_exclusions_csv(
        out_dir / REVIEW_EXCLUSIONS_CSV_FILE, papers_path, invalid=tallies["invalid_reviews"],
        unscored=stale_reviews, data_changed=tallies["data_changed_reviews"],
    )
    _warn_data_excluded(tallies["data_excluded"])
    counts = {
        "excluded_entries": len(excluded_entries),
        "legacy_entries_excluded": 0,
    }
    index = {"schema_version": SCHEMA_VERSION, "build": {"layers": [OPEN] + ([SHARE_ALIKE] if include_share_alike else []),
             "share_alike": include_share_alike},
             "diseases": [{k: w[k] for k in ("id", "name", "file", "genes", "claims")} for w in written],
             "claims_map": CLAIMS_MAP_FILE,
             "points": POINTS_FILE,
             "contributors": CONTRIBUTORS_FILE,
             "reviews": REVIEWS_FILE,
             "quests": QUESTS_EXPORT_FILE,
             "exclusions_file": EXCLUSIONS_CSV_FILE,
             "counts": counts,
             "excluded_entries": excluded_entries}
    (out_dir / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1, allow_nan=False), encoding="utf-8")
    summary: dict[str, Any] = {
        "out_dir": str(out_dir), "diseases": written, "layers": index["build"]["layers"],
        "claims_map": {"file": CLAIMS_MAP_FILE, **claims["counts"]},
        "points": {"file": POINTS_FILE, **points["counts"]},
        "contributors": {"file": CONTRIBUTORS_FILE, "count": len(profiles["contributors"])},
        "reviews": {"file": REVIEWS_FILE, "papers": len(reviews_doc["papers"]),
                    "claims_reviews_differ": sum(p["claims_reviews_differ"] for p in reviews_doc["papers"])},
        "quests": {"file": QUESTS_EXPORT_FILE, **quests_doc["counts"]},
        "exclusions_file": EXCLUSIONS_CSV_FILE,
        "counts": counts,
        "excluded_entries": excluded_entries,
        "stale_reviews": stale_reviews,
        "data_excluded": tallies["data_excluded"],
        "data_changed_reviews": tallies["data_changed_reviews"],
        "invalid_reviews": tallies["invalid_reviews"],
        "review_exclusions_file": REVIEW_EXCLUSIONS_CSV_FILE,
    }
    if release_dir is not None:
        from a4b.map_sqlite import build_map_sqlite_release

        summary["map_release"] = build_map_sqlite_release(
            out_dir,
            release_dir,
            papers_root=papers_path,
            repo_root=repo_root,
            reg=reg,
            v02_entries=v02_entries,
            claim_statuses=claim_statuses,
            github_repo=github_repo,
            release_tag=release_tag,
        )
    return summary


def build_site(disease_ids: list[str], papers_root: str | Path, views_dir: str | Path, out_dir: str | Path,
               include_share_alike: bool = False, catalogue: str | Path | None = None,
               reg: Registry | None = None) -> dict[str, Any]:
    """Write index.html, one page per disease, robots.txt and, with a catalogue, papers.html into out_dir."""
    papers_html = _papers_page(catalogue) if catalogue is not None else None
    pages = [(d, data) for d, data in disease_data(disease_ids, papers_root, views_dir, include_share_alike, reg)]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    built = []
    for disease, data in pages:
        fname = disease.replace(":", "_") + ".html"
        (out_dir / fname).write_text(render_disease_page(data), encoding="utf-8")
        built.append(_summary(disease, data, fname))
    (out_dir / "index.html").write_text(_index_page(built, include_share_alike, papers_html is not None),
                                        encoding="utf-8")
    (out_dir / "robots.txt").write_text(ROBOTS_TXT, encoding="utf-8")
    if papers_html is not None:
        (out_dir / "papers.html").write_text(papers_html, encoding="utf-8")
    return {"out_dir": str(out_dir), "diseases": built,
            "layers": [OPEN] + ([SHARE_ALIKE] if include_share_alike else []), "papers_page": papers_html is not None}


def _count(items: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in items:
        out[x[key]] = out.get(x[key], 0) + 1
    return out
