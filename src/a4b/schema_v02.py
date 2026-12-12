"""Validate version 0.2 paper entries against schema/v0.2 with the jsonschema library.

Errors are strings of the form ``<path>: <message>``, where the path is a JSON path into the document
(``$.claims[0].subject.kind``). Entry-level errors start with the file name.

The full check of an entry is ``validate_entry`` (a folder) or ``validate_entry_docs`` (parsed files). Both check
identifiers against the registry unless the caller passes ``skip_registry=True``. ``validate`` checks one document
and is not the full check.

Every entry point refuses ``migrated_from`` and the migration marker, which no contributor's entry holds. Only a
caller that passes ``allow_migration_markers=True`` (the migration and its tests) may validate an entry that carries
them; every rule that does not involve an unknown value still applies to it.
"""

from __future__ import annotations

import copy
from functools import lru_cache
import itertools
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Iterator
import warnings
import weakref

from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012
import yaml

from a4b.registry import find_repo_root

_YAML_LOADER = getattr(yaml, "CSafeLoader", None)
if _YAML_LOADER is None:
    warnings.warn(
        "PyYAML CSafeLoader (libyaml) is unavailable; falling back to pure-Python yaml.SafeLoader",
        RuntimeWarning,
        stacklevel=2,
    )
    _YAML_LOADER = yaml.SafeLoader


_YAML_MAX_FLOW_DEPTH = 200
_YAML_SAFELOADER_FLOW_DEPTH = 400


def safe_yaml_load(text: str) -> Any:
    """Parse YAML via CSafeLoader when libyaml is available, else SafeLoader (with import-time warning)."""
    if hasattr(text, "read"):
        text = text.read()
    if not isinstance(text, str):
        return yaml.load(text, Loader=yaml.SafeLoader)
    # CSafeLoader accepts literal tabs where SafeLoader rejects them; route tabbed inputs to SafeLoader for parity.
    if "\t" in text or _YAML_LOADER is yaml.SafeLoader:
        return yaml.load(text, Loader=yaml.SafeLoader)
    try:
        if len(text) > _YAML_MAX_FLOW_DEPTH:
            # Measure nesting via libyaml's iterative C event stream so plain-scalar quotes cannot hide deep nesting.
            max_depth = 0
            depth = 0
            for ev in yaml.parse(text, Loader=_YAML_LOADER):
                if isinstance(ev, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
                    depth += 1
                    if depth > max_depth:
                        max_depth = depth
                    if depth > _YAML_SAFELOADER_FLOW_DEPTH:
                        raise RecursionError("YAML nesting depth exceeds safe limit")
                elif isinstance(ev, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                    depth -= 1
            if max_depth > _YAML_MAX_FLOW_DEPTH:
                return yaml.load(text, Loader=yaml.SafeLoader)
        return yaml.load(text, Loader=_YAML_LOADER)
    except yaml.YAMLError:
        # Re-parse with SafeLoader so YAMLError formatting matches _NoAliasLoader on invalid YAML.
        return yaml.load(text, Loader=yaml.SafeLoader)

SCHEMA_FILES = ("paper", "experiments", "claims", "links", "entry")
ENTRY_FILES = ("paper", "experiments", "claims", "links")
MAX_MESSAGE = 200
MAX_SCHEMA_ERRORS = 100
MAX_SCHEMA_ERRORS_READ = 1000
GENE_KINDS = ("gene", "rna", "protein")
MIGRATION_MARKER = "unknown_from_v0_1"  # must equal claims.schema.json $defs/migration_unknown; a test checks it
REGISTRY_TYPE_BY_KIND: dict[str, set[str]] = {
    "gene": {"gene"},
    "rna": {"gene"},
    "protein": {"gene"},
    "chemical": {"chemical"},
    "disease": {"disease"},
    "anatomy": {"anatomy"},
    "cell_type": {"cell_type"},
    "phenotype": {"phenotype"},
    "organism": {"taxon"},
    "pathway_or_process": {"pathway_or_process", "biological_process"},
}
INTERVENTIONAL_DESIGNS = ("randomised_controlled_trial", "non_randomised_intervention", "controlled_laboratory_experiment")
SIGNED_ASSOCIATION = ("positively_associated_with", "negatively_associated_with")
ABSENT_TESTED_SIGNIFICANCE = frozenset({"significant", "not_significant", "nominal", "asserted_without_test"})
ABSENT_COMPARATIVE_STAT_KEYS = frozenset({
    "p_value", "adjusted_p_value", "p_value_adjusted", "fdr", "q_value",
    "fold_change", "log2_fold_change", "log_fold_change", "effect_size",
    "odds_ratio", "hazard_ratio", "risk_ratio", "r", "r_squared", "rho", "beta",
})


def _is_finite_number(checker: Any, instance: Any) -> bool:
    if not Draft202012Validator.TYPE_CHECKER.is_type(instance, "number"):
        return False
    return not isinstance(instance, float) or math.isfinite(instance)


_VALIDATOR_CLS = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("number", _is_finite_number),
)


@lru_cache(maxsize=None)
def _validators(schema_dir: str) -> dict[str, Any]:
    raw_schemas = {
        name: json.loads((Path(schema_dir) / f"{name}.schema.json").read_text(encoding="utf-8"))
        for name in SCHEMA_FILES
    }
    for schema in raw_schemas.values():
        Draft202012Validator.check_schema(schema)
    # Strip $schema after check_schema so jsonschema keeps _VALIDATOR_CLS (with finite-number TypeChecker) across $ref.
    schemas = {
        name: {k: v for k, v in schema.items() if k != "$schema"}
        for name, schema in raw_schemas.items()
    }
    registry = Registry().with_resources(
        (schema["$id"], Resource.from_contents(schema, default_specification=DRAFT202012))
        for schema in schemas.values()
    )
    return {name: _VALIDATOR_CLS(schema, registry=registry) for name, schema in schemas.items()}


@lru_cache(maxsize=32)
def _schema_dir_cached(repo_root: Path | None, finder: Any) -> str:
    root = repo_root if repo_root is not None else finder(Path(__file__).resolve())
    return str((root / "schema" / "v0.4").resolve())


def _schema_dir(repo_root: Path | None) -> str:
    return _schema_dir_cached(repo_root, find_repo_root)


def is_method_performance_claim(claim: Any) -> bool:
    """Whether a claim dict is a format 0.3 method_performance claim."""
    return isinstance(claim, dict) and claim.get("claim_kind") == "method_performance"


def check_uniform_schema_version(entry: dict[str, Any]) -> list[str]:
    """Refuse an entry whose files do not all state the same schema_version (e.g. mixed 0.2/0.3)."""
    versions = {
        name: doc.get("schema_version")
        for name, doc in entry.items()
        if isinstance(doc, dict) and "schema_version" in doc
    }
    unique = {repr(v) for v in versions.values()}
    if len(unique) <= 1:
        return []
    detail = ", ".join(f"{name}.yaml={versions[name]!r}" for name in ENTRY_FILES if name in versions)
    return [f"entry: mixed schema_version across files ({detail}); all files in a paper folder must use the same schema_version"]


def upgrade_v02_to_v03(docs: dict[str, Any]) -> dict[str, Any]:
    """Lossless in-memory upgrade from a uniform format 0.2 entry dict to format 0.3.

    Never mutates the caller's dict or files on disk. If files have mixed schema_version values,
    returns a deep copy unchanged so validation refuses the mixed folder loudly.
    """
    out = copy.deepcopy(docs)
    present_dicts = [doc for doc in out.values() if isinstance(doc, dict)]
    if not present_dicts or not all(doc.get("schema_version") == "0.2" for doc in present_dicts):
        return out
    claims_doc = out.get("claims")
    if isinstance(claims_doc, dict) and isinstance(claims_doc.get("claims"), list):
        if any(isinstance(c, dict) and c.get("claim_type") == "open_question" for c in claims_doc["claims"]):
            return out
        for claim in claims_doc["claims"]:
            if isinstance(claim, dict) and "claim_kind" not in claim:
                claim["claim_kind"] = "biological"
    for doc in present_dicts:
        doc["schema_version"] = "0.3"
    return out


def upgrade_v03_to_v04(docs: dict[str, Any]) -> dict[str, Any]:
    """Lossless in-memory upgrade from a uniform format 0.3 entry dict to format 0.4.

    Never mutates the caller's dict or files on disk. Refuses to upgrade entries that write
    ``claim_type: open_question`` under schema_version 0.3 so validation rejects the mismatch.
    """
    out = copy.deepcopy(docs)
    present_dicts = [doc for doc in out.values() if isinstance(doc, dict)]
    if not present_dicts or not all(doc.get("schema_version") == "0.3" for doc in present_dicts):
        return out
    claims_doc = out.get("claims")
    if isinstance(claims_doc, dict) and isinstance(claims_doc.get("claims"), list):
        if any(isinstance(c, dict) and c.get("claim_type") == "open_question" for c in claims_doc["claims"]):
            return out
    for doc in present_dicts:
        doc["schema_version"] = "0.4"
    return out


def _path(parts: Any) -> str:
    out = "$"
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else f".{p}"
    return out


def _reason(error: ValidationError, inherited: str | None) -> str | None:
    own = error.schema.get("x-reason") if isinstance(error.schema, dict) else None
    return own or inherited


def _leaves(error: ValidationError, inherited: str | None = None) -> Iterator[tuple[ValidationError, str | None]]:
    """The innermost errors, each with the nearest x-reason from the rule that failed."""
    reason = _reason(error, inherited)
    if error.context:
        subs = [e for e in error.context if not (e.validator == "const" and e.validator_value == MIGRATION_MARKER)]
        for sub in subs or error.context:
            yield from _leaves(sub, reason)
    else:
        yield error, reason


def _short(message: str) -> str:
    if len(message) > MAX_MESSAGE:
        message = message[:80] + " ... " + message[-(MAX_MESSAGE - 85):]
    return message


def _schema_errors(doc: Any, name: str, repo_root: Path | None) -> list[tuple[list[Any], str]]:
    """One error per path and failed rule: leaves of one rule (one x-reason) at one path are joined. At most
    MAX_SCHEMA_ERRORS are returned, from at most MAX_SCHEMA_ERRORS_READ errors read; a last entry says how many more
    there were."""
    validator = _validators(_schema_dir(repo_root))[name]
    grouped: dict[tuple[tuple[Any, ...], str | None], set[str]] = {}
    read = list(itertools.islice(validator.iter_errors(doc), MAX_SCHEMA_ERRORS_READ + 1))
    stopped = len(read) > MAX_SCHEMA_ERRORS_READ
    for err in read[:MAX_SCHEMA_ERRORS_READ]:
        for leaf, reason in _leaves(err):
            grouped.setdefault((tuple(leaf.absolute_path), reason), set()).add(_short(leaf.message))
    found = set()
    for (path, reason), messages in grouped.items():
        if reason is None:
            found |= {(path, m) for m in messages}
        else:
            found.add((path, f"{'; '.join(sorted(messages))} [{reason}]"))
    ordered = [(list(path), msg) for path, msg in sorted(found, key=lambda x: (_path(x[0]), x[1]))]
    hidden = len(ordered) - MAX_SCHEMA_ERRORS
    if hidden <= 0 and not stopped:
        return ordered
    more = f"at least {max(hidden, 1)} more problems not shown; stopped after {MAX_SCHEMA_ERRORS_READ} errors" if stopped else f"{hidden} more problems not shown"
    return ordered[:MAX_SCHEMA_ERRORS] + [([], more)]


@lru_cache(maxsize=None)
def _claims_defs_for_dir(schema_dir: str) -> dict[str, Any]:
    return _validators(schema_dir)["claims"].schema["$defs"]


def _claims_defs(repo_root: Path | None) -> dict[str, Any]:
    return _claims_defs_for_dir(_schema_dir(repo_root))


def migration_marker(repo_root: Path | None = None) -> str:
    """The value the migration writes where version 0.1 does not hold one."""
    return _claims_defs(repo_root)["migration_unknown"]["const"]


@lru_cache(maxsize=None)
def _fixed_tuple(name: str, schema_dir: str) -> tuple[str, ...]:
    return tuple(_claims_defs_for_dir(schema_dir)[name]["enum"])


def fixed_list(name: str, repo_root: Path | None = None) -> list[str]:
    """One of the fixed lists in claims.schema.json $defs, such as "kind" or "action"."""
    return list(_fixed_tuple(name, _schema_dir(repo_root)))


@lru_cache(maxsize=None)
def _allowed_directions_for_dir(predicate: str, schema_dir: str) -> frozenset[str] | None:
    for block in _claims_defs_for_dir(schema_dir)["claim"]["allOf"]:
        cond = block.get("if", {}).get("properties", {}).get("predicate", {})
        preds = [cond["const"]] if "const" in cond else cond.get("enum", [])
        direction = block.get("then", {}).get("properties", {}).get("direction")
        if predicate in preds and direction is not None:
            allowed = direction["anyOf"][0]
            return frozenset({allowed["const"]} if "const" in allowed else allowed["enum"])
    return None


def allowed_directions(predicate: str, repo_root: Path | None = None) -> set[str] | None:
    """The directions claims.schema.json allows with a predicate, or None when the schema leaves it open."""
    res = _allowed_directions_for_dir(predicate, _schema_dir(repo_root))
    return set(res) if res is not None else None


@lru_cache(maxsize=None)
def _id_pattern_for_dir(kind: str, schema_dir: str) -> str:
    for block in _claims_defs_for_dir(schema_dir)["entity"]["allOf"]:
        cond = block.get("if", {}).get("properties", {}).get("kind", {})
        kinds = [cond["const"]] if "const" in cond else cond.get("enum", [])
        pattern = block.get("then", {}).get("properties", {}).get("id", {}).get("pattern")
        if kind in kinds and pattern is not None:
            return pattern
    raise KeyError(f"claims.schema.json has no id pattern for kind {kind!r}")


def id_pattern(kind: str, repo_root: Path | None = None) -> str:
    """The pattern claims.schema.json requires of the id of a participant of this kind."""
    return _id_pattern_for_dir(kind, _schema_dir(repo_root))


def _check_unique_ids(items: list[dict[str, Any]], list_name: str, id_key: str) -> list[str]:
    seen: set[str] = set()
    errors: list[str] = []
    for i, item in enumerate(items):
        val = item.get(id_key)
        if not isinstance(val, str):
            continue
        if val in seen:
            errors.append(f"$.{list_name}[{i}].{id_key}: duplicate {id_key} {val!r}")
        else:
            seen.add(val)
    return errors


def check_unique_experiment_ids(exp_doc: dict[str, Any]) -> list[str]:
    """Model, context and experiment IDs must be unique within experiments.yaml, and a dataset_id within one
    experiment's datasets, compared without regard to letter case."""
    errors = (
        _check_unique_ids(exp_doc.get("models", []), "models", "model_id")
        + _check_unique_ids(exp_doc.get("contexts", []), "contexts", "context_id")
        + _check_unique_ids(exp_doc.get("experiments", []), "experiments", "experiment_id")
    )
    for i, exp in enumerate(exp_doc.get("experiments", [])):
        first: dict[str, str] = {}
        for j, dataset in enumerate(exp.get("datasets", [])):
            val = dataset.get("dataset_id")
            if not isinstance(val, str):
                continue
            if val.casefold() not in first:
                first[val.casefold()] = val
            else:
                seen = first[val.casefold()]
                same = "" if seen == val else f", the same as {seen!r} without regard to letter case"
                errors.append(f"$.experiments[{i}].datasets[{j}].dataset_id: duplicate dataset_id {val!r}{same}")
    return errors


def qualified_id(paper_id: str, claim_id: str) -> str:
    """A claim_id is unique only within its entry, so across entries it carries its paper_id."""
    return claim_id if claim_id.startswith(paper_id + ".") else f"{paper_id}.{claim_id}"


def check_unique_claim_ids(claims_doc: dict[str, Any]) -> list[str]:
    """Claim IDs must be unique within claims.yaml after qualifying with paper_id."""
    paper_id = claims_doc.get("paper_id")
    first: dict[str, str] = {}
    errors: list[str] = []
    for i, claim in enumerate(claims_doc.get("claims", [])):
        val = claim.get("claim_id")
        if not isinstance(val, str):
            continue
        key = qualified_id(paper_id, val) if isinstance(paper_id, str) and paper_id else val
        if key not in first:
            first[key] = val
        else:
            seen = first[key]
            same = "" if seen == val else f", colliding with {seen!r} as {key!r}"
            errors.append(f"$.claims[{i}].claim_id: duplicate claim_id {val!r}{same}")
    return errors


def check_supported_by_claims(claims_doc: dict[str, Any], repo_root: Path | None = None) -> list[str]:
    """Each claim an interpretation claim lists in supported_by_claims must be a result claim in the same file."""
    result_types = fixed_list("result_claim_types", repo_root)
    claims = claims_doc.get("claims", [])
    types_by_id: dict[str, list[Any]] = {}
    for c in claims:
        cid = c.get("claim_id")
        if cid is not None:
            types_by_id.setdefault(cid, []).append(c.get("claim_type"))
    errors = []
    for i, claim in enumerate(claims):
        listed = claim.get("supported_by_claims")
        if not isinstance(listed, list):
            continue
        own_id = claim.get("claim_id")
        for j, cid in enumerate(listed):
            path = f"$.claims[{i}].supported_by_claims[{j}]"
            if cid == own_id:
                errors.append(
                    f"{path}: {cid!r} has claim_type {claim.get('claim_type')}; a claim cannot cite itself and must cite a result claim ({' or '.join(result_types)})"
                )
            elif cid not in types_by_id:
                errors.append(f"{path}: {cid!r} is not the claim_id of a claim in this file")
            else:
                bad = [t for t in types_by_id[cid] if t not in result_types]
                if bad:
                    errors.append(
                        f"{path}: {cid!r} has claim_type {bad[0]}; it must be a result claim ({' or '.join(result_types)})"
                    )
    return errors


def _marker_paths(node: Any, marker: str, path: list[Any]) -> Iterator[list[Any]]:
    if isinstance(node, dict):
        for key, val in node.items():
            yield from _marker_paths(val, marker, [*path, key])
    elif isinstance(node, list):
        for i, val in enumerate(node):
            yield from _marker_paths(val, marker, [*path, i])
    elif node == marker:
        yield path


def contributor_marker_errors(doc: Any, name: str, repo_root: Path | None = None) -> list[tuple[list[Any], str]]:
    """In a contributor's entry: every migrated_from and every migration marker, as (path, message)."""
    marker = migration_marker(repo_root)
    papers: list[tuple[list[Any], Any]] = []
    if name == "paper":
        papers = [([], doc)]
    elif name == "entry" and isinstance(doc, dict):
        papers = [(["paper"], doc.get("paper"))]
    found = [
        ([*base, "migrated_from"], "only the migration sets migrated_from; a contributor's entry never holds it")
        for base, paper in papers
        if isinstance(paper, dict) and "migrated_from" in paper
    ]
    found += [
        (path, f"{marker!r} is written only by the migration; a contributor's entry never holds it")
        for path in _marker_paths(doc, marker, [])
    ]
    return found


def check_paper_migration_marker(paper_doc: dict[str, Any], repo_root: Path | None = None) -> list[str]:
    """With migration markers allowed: the marker may appear in paper.yaml only when migrated_from is set."""
    if paper_doc.get("migrated_from") is not None:
        return []
    marker = migration_marker(repo_root)
    return [
        f"{_path(path)}: {marker!r} is written only by the migration (paper.yaml has no migrated_from)"
        for path in _marker_paths(paper_doc, marker, [])
    ]


def check_migration_marker(entry: dict[str, Any], repo_root: Path | None = None) -> list[str]:
    """With migration markers allowed: the marker may appear only in an entry whose paper.yaml says it was migrated."""
    if entry["paper"].get("migrated_from") is not None:
        return []
    marker = migration_marker(repo_root)
    return [
        f"{name}.yaml: {_path(path)}: {marker!r} is written only by the migration (paper.yaml has no migrated_from)"
        for name, doc in entry.items()
        for path in _marker_paths(doc, marker, [])
    ]


def _iter_entity_tree(node: Any, path: list[Any]) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    """Yield every participant entity inside a participant or perturbation, including nested `measures`."""
    if not isinstance(node, dict):
        return
    if "action" in node:
        if isinstance(node.get("entity"), dict):
            yield from _iter_entity_tree(node["entity"], [*path, "entity"])
    elif "kind" in node:
        yield path, node
        if isinstance(node.get("measures"), dict):
            yield from _iter_entity_tree(node["measures"], [*path, "measures"])


def _iter_claim_entities(claim: dict[str, Any], idx: int) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    """Yield participant entities strictly from participant-bearing fields of a claim."""
    base = ["claims", idx]
    if is_method_performance_claim(claim):
        task = claim.get("task")
        if isinstance(task, dict):
            for key in ("outcome_ref", "target_entity"):
                yield from _iter_entity_tree(task.get(key), [*base, "task", key])
        return
    for key in ("subject", "object"):
        yield from _iter_entity_tree(claim.get(key), [*base, key])
    for j, cond in enumerate(claim.get("conditions", [])):
        if isinstance(cond, dict):
            yield from _iter_entity_tree(cond.get("entity"), [*base, "conditions", j, "entity"])
    comp = claim.get("comparison")
    if isinstance(comp, dict) and isinstance(comp.get("comparator"), dict):
        comparator = comp["comparator"]
        if "action" in comparator or "kind" in comparator:
            yield from _iter_entity_tree(comparator, [*base, "comparison", "comparator"])
    if isinstance(comp, dict):
        for j, covariate in enumerate(comp.get("adjusted_for", [])):
            yield from _iter_entity_tree(covariate, [*base, "comparison", "adjusted_for", j])


def _iter_experiment_entities(exp_doc: dict[str, Any]) -> Iterator[tuple[list[Any], dict[str, Any], str | None]]:
    """Yield (path, entity, default_taxon) for every participant entity in experiments.yaml."""
    models = {m["model_id"]: m for m in exp_doc.get("models", [])}
    contexts = {c["context_id"]: c for c in exp_doc.get("contexts", [])}
    for i, model in enumerate(exp_doc.get("models", [])):
        m_taxon = model.get("taxon")
        for j, pert in enumerate(model.get("perturbations", [])):
            for p, ent in _iter_entity_tree(pert, ["models", i, "perturbations", j]):
                yield p, ent, m_taxon
        delivery = model.get("delivery", {})
        for j, site in enumerate(delivery.get("site", [])):
            for p, ent in _iter_entity_tree(site, ["models", i, "delivery", "site", j]):
                yield p, ent, None
        driver = delivery.get("driver", {})
        for j, ct in enumerate(driver.get("cell_type", [])):
            for p, ent in _iter_entity_tree(ct, ["models", i, "delivery", "driver", "cell_type", j]):
                yield p, ent, None
        for j, md in enumerate(model.get("models_disease", [])):
            for p, ent in _iter_entity_tree(md.get("disease"), ["models", i, "models_disease", j, "disease"]):
                yield p, ent, None
    for i, ctx in enumerate(exp_doc.get("contexts", [])):
        for field in ("anatomy", "cell_type"):
            for j, item in enumerate(ctx.get(field, [])):
                for p, ent in _iter_entity_tree(item, ["contexts", i, field, j]):
                    yield p, ent, None
        for field in ("cell_line", "disease_state"):
            if isinstance(ctx.get(field), dict):
                for p, ent in _iter_entity_tree(ctx[field], ["contexts", i, field]):
                    yield p, ent, None
    for i, exp in enumerate(exp_doc.get("experiments", [])):
        var = exp.get("variable")
        if not isinstance(var, dict):
            continue
        ctx = contexts.get(exp.get("context_id", ""))
        ctx_taxon = None
        if ctx is not None and "host_taxon" not in ctx:
            ctx_taxon = ctx.get("taxon")
            if ctx_taxon is None and ctx.get("model_id") in models:
                ctx_taxon = models[ctx["model_id"]].get("taxon")
        for p, ent in _iter_entity_tree(var, ["experiments", i, "variable"]):
            yield p, ent, ctx_taxon
        delivery = var.get("delivery", {})
        for j, site in enumerate(delivery.get("site", [])):
            for p, ent in _iter_entity_tree(site, ["experiments", i, "variable", "delivery", "site", j]):
                yield p, ent, None
        driver = delivery.get("driver", {})
        for j, ct in enumerate(driver.get("cell_type", [])):
            for p, ent in _iter_entity_tree(ct, ["experiments", i, "variable", "delivery", "driver", "cell_type", j]):
                yield p, ent, None


def check_host_taxon(entry: dict[str, Any]) -> list[str]:
    """In a context with a host_taxon, every gene, RNA or protein participant of a claim carries its own taxon."""
    hosted = {c["context_id"] for c in entry["experiments"]["contexts"] if "host_taxon" in c}
    errors = []
    for i, claim in enumerate(entry["claims"]["claims"]):
        if claim["context_id"] not in hosted:
            continue
        for path, node in _iter_claim_entities(claim, i):
            if node.get("kind") in GENE_KINDS and "taxon" not in node:
                errors.append(
                    f"claims.yaml: {_path(path)}: a {node['kind']} participant needs its own taxon, because context "
                    f"{claim['context_id']!r} has a host_taxon"
                )
    return errors


def _iter_perturbation_quantities(node: Any, path: list[Any]) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    if not isinstance(node, dict):
        return
    for key in ("dose", "time"):
        val = node.get(key)
        if isinstance(val, dict):
            yield [*path, key], val


def _iter_quantities(doc: dict[str, Any], name: str) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    if name == "experiments":
        for i, model in enumerate(doc.get("models", [])):
            for j, pert in enumerate(model.get("perturbations", [])):
                yield from _iter_perturbation_quantities(pert, ["models", i, "perturbations", j])
        for i, exp in enumerate(doc.get("experiments", [])):
            yield from _iter_perturbation_quantities(exp.get("variable"), ["experiments", i, "variable"])
    elif name == "claims":
        for i, claim in enumerate(doc.get("claims", [])):
            base = ["claims", i]
            for key in ("subject", "object"):
                if isinstance(claim.get(key), dict) and "action" in claim[key]:
                    yield from _iter_perturbation_quantities(claim[key], [*base, key])
            for j, cond in enumerate(claim.get("conditions", [])):
                yield from _iter_perturbation_quantities(cond, [*base, "conditions", j])
                if isinstance(cond, dict) and isinstance(cond.get("entity"), dict) and "action" in cond["entity"]:
                    yield from _iter_perturbation_quantities(cond["entity"], [*base, "conditions", j, "entity"])
            comp = claim.get("comparison")
            if isinstance(comp, dict):
                yield from _iter_perturbation_quantities(comp, [*base, "comparison"])
                comparator = comp.get("comparator")
                if isinstance(comparator, dict) and "action" in comparator:
                    yield from _iter_perturbation_quantities(comparator, [*base, "comparison", "comparator"])


def check_quantities(doc: dict[str, Any], name: str) -> list[str]:
    """Every range quantity ({min, max, unit}) must satisfy min <= max."""
    errors: list[str] = []
    for path, qty in _iter_quantities(doc, name):
        if "min" in qty and "max" in qty and qty["min"] > qty["max"]:
            errors.append(f"{_path(path)}: min ({qty['min']}) must be less than or equal to max ({qty['max']})")
    return errors


def _claim_perturbations(claim: dict[str, Any], idx: int) -> Iterator[tuple[list[Any], dict[str, Any]]]:
    base = ["claims", idx]
    candidates = [([*base, key], claim.get(key)) for key in ("subject", "object")]
    candidates += [([*base, "conditions", j, "entity"], c.get("entity"))
                   for j, c in enumerate(claim.get("conditions", [])) if isinstance(c, dict)]
    comp = claim.get("comparison")
    if isinstance(comp, dict):
        candidates.append(([*base, "comparison", "comparator"], comp.get("comparator")))
    for path, node in candidates:
        if isinstance(node, dict) and "action" in node:
            yield path, node


def check_dose_ranges(claims_doc: dict[str, Any], repo_root: Path | None = None) -> list[str]:
    """A {min, max} dose on a perturbation of a claim only when the claim is a dose_response trend (Writing Rule 7)."""
    marker = migration_marker(repo_root)
    errors = []
    for i, claim in enumerate(claims_doc.get("claims", [])):
        comp = claim.get("comparison")
        if comp == marker or (isinstance(comp, dict) and comp.get("type") == "dose_response"):
            continue
        for path, pert in _claim_perturbations(claim, i):
            dose = pert.get("dose")
            if isinstance(dose, dict) and "min" in dose:
                errors.append(
                    f"{_path([*path, 'dose'])}: a dose range on a perturbation belongs only to a dose_response claim; "
                    "give the single dose as value and unit, or as a label"
                )
    return errors


def check_qualifier_keys(claims_doc: dict[str, Any], repo_root: Path | None = None) -> list[str]:
    """qualifiers never hold a key that has its own field (Writing Rule 16), compared ignoring case, spaces, and hyphens."""
    reserved = set(fixed_list("reserved_qualifier_keys", repo_root))
    errors = []
    for i, claim in enumerate(claims_doc.get("claims", [])):
        for key in claim.get("qualifiers") or {}:
            norm = re.sub(r"[\s-]+", "_", str(key).strip()).casefold()
            if norm in reserved:
                errors.append(
                    f"$.claims[{i}].qualifiers.{key}: qualifiers never hold {key!r}; it has its own field "
                    "(a dose or time on the perturbation or the comparison, a condition in conditions, "
                    "the comparison, significance, a form on the participant)"
                )
    return errors


def _non_finite(node: Any, path: list[Any]) -> Iterator[tuple[list[Any], float]]:
    if isinstance(node, dict):
        for key, val in node.items():
            yield from _non_finite(val, [*path, key])
    elif isinstance(node, list):
        for i, val in enumerate(node):
            yield from _non_finite(val, [*path, i])
    elif isinstance(node, float) and not math.isfinite(node):
        yield path, node


def check_reported_stats_finite(claims_doc: dict[str, Any]) -> list[str]:
    """Numbers inside reported_stats are finite (the schema leaves reported_stats free-form)."""
    return [
        f"{_path(path)}: {val!r} is not a finite number"
        for i, claim in enumerate(claims_doc.get("claims", []))
        for path, val in _non_finite(claim.get("reported_stats"), ["claims", i, "reported_stats"])
    ]


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _is_count(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_finite(val: Any) -> bool:
    """Numbers that are not finite are refused by check_reported_stats_finite, so the range checks skip them."""
    return not isinstance(val, float) or math.isfinite(val)


def _reported_stats_errors(stats: dict[str, Any]) -> Iterator[tuple[str, str]]:
    p = stats.get("p_value")
    if "p_value" in stats:
        relations = ("below", "equal", "above")
        structured = (isinstance(p, dict) and set(p) == {"value", "relation"} and _is_number(p["value"])
                      and p["relation"] in relations)
        value = p["value"] if structured else p
        if not (_is_number(p) or structured):
            yield "p_value", (
                f"a p value is a number, or {{value, relation}} with relation {', '.join(relations)}; "
                'write "p < 0.001" as {value: 0.001, relation: below}'
            )
        elif _is_finite(value) and not 0 <= value <= 1:
            yield "p_value", (
                f"a p value is a number from 0 to 1, and {value} is not; a -log10 p value or a percentage goes under "
                "another key"
            )
        elif structured and (value, p["relation"]) in ((0, "below"), (1, "above")):
            yield "p_value", (
                f"no p value is {p['relation']} {value}; write the value the paper prints with its relation, such as "
                "{value: 0.001, relation: below}"
            )
    stars = stats.get("stars")
    if "stars" in stats and not (_is_count(stars) and 1 <= stars <= 4):
        yield "stars", "stars is a whole number from 1 to 4; three asterisks are written 3"
    ci = stats.get("ci")
    if "ci" in stats:
        if not (isinstance(ci, dict) and {"low", "high"} <= set(ci) <= {"low", "high", "level"}
                and all(_is_number(v) for v in ci.values())):
            yield "ci", "a confidence interval is {low, high} with an optional level, each a number"
        elif all(_is_finite(v) for v in ci.values()):
            if ci["low"] > ci["high"]:
                yield "ci", f"low ({ci['low']}) must be less than or equal to high ({ci['high']})"
            level = ci.get("level")
            if level is not None and not 0 < level < 100:
                yield "ci.level", "a confidence level is a percentage above 0 and below 100, such as 95"
            elif level is not None and level <= 1:
                yield "ci.level", "a confidence level is a percentage: a 95% interval has level 95, not 0.95"
    counts_ok = True
    for key in ("numerator", "denominator"):
        if key in stats and not _is_count(stats[key]):
            counts_ok = False
            yield key, f"{key} is a whole number, zero or more"
    if counts_ok and "numerator" in stats and "denominator" in stats and stats["numerator"] > stats["denominator"]:
        yield "numerator", (
            f"numerator ({stats['numerator']}) must be less than or equal to denominator ({stats['denominator']})"
        )
    for key in ("read_from_figure", "approximate"):
        if key in stats and not isinstance(stats[key], bool):
            yield key, f"{key} is true or false"


def check_reported_stats_keys(claims_doc: dict[str, Any]) -> list[str]:
    """The defined keys of reported_stats have their types; every other key is free."""
    return [
        f"$.claims[{i}].reported_stats.{key}: {msg}"
        for i, claim in enumerate(claims_doc.get("claims", []))
        if isinstance(claim.get("reported_stats"), dict)
        for key, msg in _reported_stats_errors(claim["reported_stats"])
    ]


def check_direction_not_stated(claims_doc: dict[str, Any]) -> list[str]:
    """direction not_stated only with associated_with, differs_between, or open_question. The schema refuses it
    with non-open predicates on non-open-question claims; this covers remaining open predicates."""
    allowed = ("associated_with", "differs_between")
    return [
        f"$.claims[{i}].direction: not_stated is written only with {' or '.join(allowed)}, "
        f"not with {claim.get('predicate')}"
        for i, claim in enumerate(claims_doc.get("claims", []))
        if (
            claim.get("direction") == "not_stated"
            and claim.get("claim_type") != "open_question"
            and claim.get("predicate") not in allowed
        )
    ]


def check_discrepancies(claims_doc: dict[str, Any]) -> list[str]:
    """Discrepancy IDs are unique, each kind has statements from the places it names, the two statements differ, and
    each claim a discrepancy lists is a claim in the same file."""
    discrepancies = claims_doc.get("discrepancies", [])
    claim_ids = {c.get("claim_id") for c in claims_doc.get("claims", [])}
    errors = _check_unique_ids(discrepancies, "discrepancies", "discrepancy_id")
    for i, disc in enumerate(discrepancies):
        from_repository = sum("repository" in st for st in disc["statements"])
        if disc["kind"] == "within_paper" and from_repository:
            errors.append(
                f"$.discrepancies[{i}].kind: a within_paper discrepancy has two statements from the paper, each with "
                "a locator; a disagreement with a repository record is kind paper_vs_repository"
            )
        elif disc["kind"] == "paper_vs_repository" and from_repository != 1:
            errors.append(
                f"$.discrepancies[{i}].kind: a paper_vs_repository discrepancy has one statement from the paper, with "
                "a locator, and one from a repository, with repository, accession and field; two places in the paper "
                "that disagree are kind within_paper"
            )
        if disc["statements"][0] == disc["statements"][1]:
            errors.append(
                f"$.discrepancies[{i}].statements[1]: the second statement repeats the first; a discrepancy holds two "
                "statements that differ"
            )
        for j, cid in enumerate(disc["claim_ids"]):
            if cid not in claim_ids:
                errors.append(f"$.discrepancies[{i}].claim_ids[{j}]: {cid!r} is not the claim_id of a claim in this file")
    return errors


def _check_p_value_field(p: Any, field_name: str, path_prefix: str) -> list[str]:
    if p is None:
        return []
    relations = ("below", "equal", "above")
    structured = (
        isinstance(p, dict)
        and set(p) == {"value", "relation"}
        and _is_number(p["value"])
        and p["relation"] in relations
    )
    value = p["value"] if structured else p
    if not (_is_number(p) or structured):
        return [
            f"{path_prefix}.{field_name}: a p value is a number, or {{value, relation}} with relation "
            f"{', '.join(relations)}"
        ]
    if not _is_finite(value):
        return [f"{path_prefix}.{field_name}: {value!r} is not a finite number"]
    if not 0 <= value <= 1:
        return [f"{path_prefix}.{field_name}: a p value must be between 0 and 1, got {value}"]
    if structured and (value, p["relation"]) in ((0, "below"), (1, "above")):
        return [
            f"{path_prefix}.{field_name}: no p value is {p['relation']} {value}; write the value the paper prints "
            "with its relation, such as {value: 0.001, relation: below}"
        ]
    return []


def check_method_performance_claims(claims_doc: dict[str, Any]) -> list[str]:
    """Cross-field checks on format 0.3 method_performance claims: finite metrics, p_value/p_adjust bounds,
    confidence intervals, and consistency between metrics and comparison_outcome given higher_is_better."""
    errors: list[str] = []
    for i, claim in enumerate(claims_doc.get("claims", [])):
        if not is_method_performance_claim(claim):
            continue
        metrics = claim.get("metrics") or []
        dirs: list[str] = []
        for j, metric in enumerate(metrics):
            if not isinstance(metric, dict):
                continue
            mpath = f"$.claims[{i}].metrics[{j}]"
            for num_key in ("method_value", "comparator_value", "delta"):
                val = metric.get(num_key)
                if isinstance(val, float) and not math.isfinite(val):
                    errors.append(f"{mpath}.{num_key}: {val!r} is not a finite number")
            for p_key in ("p_value", "p_adjust"):
                if p_key in metric:
                    errors += _check_p_value_field(metric[p_key], p_key, mpath)
            unc = metric.get("uncertainty")
            if isinstance(unc, dict):
                for s_key in ("sd", "se"):
                    val = unc.get(s_key)
                    if isinstance(val, float) and not math.isfinite(val):
                        errors.append(f"{mpath}.uncertainty.{s_key}: {val!r} is not a finite number")
                ci = unc.get("ci")
                if isinstance(ci, dict):
                    if all(_is_number(v) and _is_finite(v) for v in ci.values()):
                        if ci["low"] > ci["high"]:
                            errors.append(
                                f"{mpath}.uncertainty.ci: low ({ci['low']}) must be less than or equal to high ({ci['high']})"
                            )
                        level = ci.get("level")
                        if level is not None:
                            if not 0 < level < 100:
                                errors.append(
                                    f"{mpath}.uncertainty.ci.level: a confidence level is a percentage above 0 and below 100, such as 95"
                                )
                            elif level <= 1:
                                errors.append(
                                    f"{mpath}.uncertainty.ci.level: a confidence level is a percentage: a 95% interval has level 95, not 0.95"
                                )
            mv = metric.get("method_value")
            cv = metric.get("comparator_value")
            hib = metric.get("higher_is_better")
            if _is_number(mv) and _is_number(cv) and _is_finite(mv) and _is_finite(cv) and isinstance(hib, bool):
                if mv == cv:
                    dirs.append("equal")
                elif (mv > cv) == hib:
                    dirs.append("better")
                else:
                    dirs.append("worse")
        outcome = claim.get("comparison_outcome")
        if dirs:
            non_eq = {d for d in dirs if d != "equal"}
            if non_eq == {"better", "worse"} and outcome != "mixed":
                errors.append(
                    f"$.claims[{i}].comparison_outcome: metrics disagree in direction (some favor method, some favor "
                    f"comparator), so comparison_outcome must be 'mixed', not {outcome!r}"
                )
            elif outcome == "outperforms" and "better" not in dirs:
                errors.append(
                    f"$.claims[{i}].comparison_outcome: comparison_outcome is 'outperforms' but no comparative metric "
                    "favors method given higher_is_better"
                )
            elif outcome == "underperforms" and "worse" not in dirs:
                errors.append(
                    f"$.claims[{i}].comparison_outcome: comparison_outcome is 'underperforms' but no comparative metric "
                    "favors comparator given higher_is_better"
                )
    return errors


def _claims_post_checks(claims_doc: dict[str, Any], repo_root: Path | None) -> list[str]:
    return (
        check_unique_claim_ids(claims_doc)
        + check_supported_by_claims(claims_doc, repo_root)
        + check_quantities(claims_doc, "claims")
        + check_dose_ranges(claims_doc, repo_root)
        + check_qualifier_keys(claims_doc, repo_root)
        + check_reported_stats_finite(claims_doc)
        + check_reported_stats_keys(claims_doc)
        + check_direction_not_stated(claims_doc)
        + check_method_performance_claims(claims_doc)
        + check_discrepancies(claims_doc)
    )


def _identity(node: Any) -> Any:
    """A participant without its label where it has an id (and without unit on phenotype), so resolved variants compare equal."""
    if isinstance(node, dict):
        return {
            k: _identity(v)
            for k, v in node.items()
            if not (k == "label" and "id" in node) and not (k == "unit" and node.get("kind") == "phenotype")
        }
    if isinstance(node, list):
        return [_identity(v) for v in node]
    return node


def _normalise_comparison_for_key(comparison: Any) -> Any:
    """Normalise a comparison block for key comparison (strip labels when id is present, sort adjusted_for)."""
    comp = _identity(comparison)
    if isinstance(comp, dict) and isinstance(comp.get("adjusted_for"), list):
        if comp["adjusted_for"]:
            comp["adjusted_for"] = sorted(json.dumps(c, sort_keys=True) for c in comp["adjusted_for"])
        else:
            comp.pop("adjusted_for", None)
    return comp


def _normalise_conditions_for_key(conditions: Any) -> list[str]:
    """Normalise claim conditions as a sorted list of canonical JSON strings."""
    return sorted(json.dumps(_identity(c), sort_keys=True) for c in (conditions or []))


def association_key(claim: dict[str, Any], repo_root: Path | None = None) -> str:
    """Equal for two claims that state one relation between the same two things in the same context, comparison
    and conditions. With an association predicate the key is the same whichever of the two things is the subject;
    with any other predicate subject and object keep their order. Conditions and covariates are sets."""
    ends = [json.dumps(_identity(claim[key]), sort_keys=True) for key in ("subject", "object")]
    if claim["predicate"] in fixed_list("association_predicates", repo_root):
        ends.sort()
    conditions = _normalise_conditions_for_key(claim.get("conditions", []))
    comparison = _normalise_comparison_for_key(claim.get("comparison"))
    return json.dumps([claim["predicate"], ends, claim["context_id"], comparison, conditions], sort_keys=True)


_PTM_WORD_RE = re.compile(
    r"\b(?:phospho|dephospho|phosphorylated|phosphorylation|dephosphorylated|dephosphorylation|"
    r"acetylated|acetylation|ubiquitinated|ubiquitination|ubiquitylated|ubiquitylation|"
    r"polyubiquitinated|polyubiquitination|sumoylated|sumoylation|methylated|methylation|"
    r"dimethylated|trimethylated|glycosylated|glycosylation|hydroxylated|hydroxylation|cleaved)\b",
    re.IGNORECASE,
)
_PTM_SITE_CS_RE = re.compile(
    r"(?:^|[\s(\-])(?:Ser|Thr|Tyr)\d+(?=$|[\s)/,])"
    r"|(?<=\S)\s*\(\s*[STY]\d+(?:\s*/\s*[STY]\d+)*\s*\)"
    r"|(?:^|[\s(\-])[STY]\d+/[STY]\d+(?=$|[\s)/,])"
    r"|(?<=\S)(?:\s+|[/-])[STY]\d{2,4}(?=$|[\s)/,])"
)
_PTM_PHOSPHO_PREFIX_CS_RE = re.compile(
    r"(?<![A-Za-z0-9])p-?(?:(?:Ser|Thr|Tyr)(?:\d+|(?=$|[\s)/,\-]))|[A-Z]{2,}[A-Za-z0-9]*|[STY]\d+)"
    r"|(?<![A-Za-z0-9])p-[A-Za-z][A-Za-z0-9]*"
)


def _label_matches_registry_term(label: str, term: dict[str, Any] | None) -> bool:
    if not isinstance(term, dict):
        return False
    folded = " ".join(label.split()).casefold()
    names = [term.get("name"), *(term.get("synonyms") or ())]
    return any(isinstance(n, str) and " ".join(n.split()).casefold() == folded for n in names)


def label_modification_cue(label: Any, *, term: dict[str, Any] | None = None) -> str | None:
    """Return the matched modification cue when a gene/RNA/protein label encodes a PTM or site in text.

    When `term` (the participant's resolved registry term) is supplied, labels matching any canonical
    name or synonym of `term` are treated as total-entity names rather than modification cues.
    """
    if not isinstance(label, str) or not label.strip():
        return None
    if _label_matches_registry_term(label, term):
        return None
    for pat in (_PTM_WORD_RE, _PTM_SITE_CS_RE, _PTM_PHOSPHO_PREFIX_CS_RE):
        m = pat.search(label)
        if m is not None:
            return m.group(0).strip()
    return None


def _iter_gene_participants_without_form(participant: Any) -> Iterator[dict[str, Any]]:
    if not isinstance(participant, dict):
        return
    if "action" in participant:
        yield from _iter_gene_participants_without_form(participant.get("entity"))
        return
    if participant.get("kind") in GENE_KINDS and participant.get("form") is None:
        yield participant
    if isinstance(participant.get("measures"), dict):
        yield from _iter_gene_participants_without_form(participant["measures"])


def _entry_has_label_only_gene(claims: list[dict[str, Any]]) -> bool:
    for claim in claims:
        if is_method_performance_claim(claim) or claim.get("claim_type") == "open_question":
            continue
        for role in ("subject", "object"):
            ep = claim.get(role)
            if isinstance(ep, dict):
                if "action" in ep:
                    ep = ep.get("entity")
                elif isinstance(ep.get("measures"), dict):
                    ep = ep.get("measures")
                if isinstance(ep, dict) and ep.get("kind") in GENE_KINDS and not ep.get("id"):
                    return True
    return False


def entry_marks(
    entry: dict[str, Any],
    repo_root: Path | None = None,
    *,
    reg: Any = None,
) -> list[tuple[str, str, str]]:
    """What a reader of a valid entry should look at again, as (claim_id, mark, sentence). A mark is not an error:
    a marked entry still validates."""
    association = set(fixed_list("association_predicates", repo_root))
    effect = set(fixed_list("applied_effect_predicates", repo_root))
    design_of = {e["experiment_id"]: e.get("design") for e in entry["experiments"]["experiments"]}
    claims = entry["claims"]["claims"]
    by_key: dict[str, list[dict[str, Any]]] = {}
    bio_claims: list[dict[str, Any]] = []
    for claim in claims:
        if is_method_performance_claim(claim) or claim.get("claim_type") == "open_question":
            continue
        bio_claims.append(claim)
        if claim["predicate"] in association:
            by_key.setdefault(association_key(claim, repo_root), []).append(claim)
    resolved_reg = reg
    dup_by_cid: dict[str, list[tuple[str, str]]] = {}
    if len(bio_claims) >= 2:
        from a4b.claim_identity import within_entry_possible_duplicates

        if resolved_reg is None and _entry_has_label_only_gene(bio_claims):
            resolved_reg = _default_registry(str(Path(_schema_dir(repo_root)).parents[1]))
        dup_by_cid = within_entry_possible_duplicates(entry, resolved_reg, repo_root=repo_root)
    marks = []
    for claim in bio_claims:
        cid, predicate = claim["claim_id"], claim["predicate"]
        comparison = claim.get("comparison")
        for role in ("subject", "object"):
            for ent in _iter_gene_participants_without_form(claim.get(role)):
                if label_modification_cue(ent.get("label")) is not None:
                    term = None
                    ent_id = ent.get("id")
                    if (
                        isinstance(ent_id, str)
                        and ent_id
                        and not _is_placeholder_value(ent_id)
                        and not ent_id.strip().startswith("PENDING:")
                    ):
                        if resolved_reg is None:
                            resolved_reg = _default_registry(str(Path(_schema_dir(repo_root)).parents[1]))
                        term = resolved_reg.get(ent_id) if resolved_reg is not None else None
                    if term is None or label_modification_cue(ent.get("label"), term=term) is not None:
                        marks.append((
                            cid,
                            "label_modification_without_form",
                            f"Participant {ent.get('label')!r} names a modification in its label without a form field.",
                        ))
        if claim["asserted_strength"] == "causal" and predicate not in effect:
            marks.append((
                cid, "wording_beyond_design",
                "The authors assert a cause, and the claim is written with a predicate that states no effect.",
            ))
        backed = claim["backed_by"]
        applied = isinstance(claim["subject"], dict) and "action" in claim["subject"]
        if (predicate in effect and not applied and isinstance(backed, list)
                and not any(design_of.get(eid) in INTERVENTIONAL_DESIGNS for eid in backed)):
            marks.append((
                cid, "effect_without_intervention",
                "No experiment behind the claim applied anything, so the design supports an association and not an "
                "effect.",
            ))
        if predicate in SIGNED_ASSOCIATION and isinstance(comparison, dict) and comparison.get("type") == "two_group":
            marks.append((
                cid, "group_difference_as_association",
                "A difference between two groups is written differs_between, and a signed association is kept for "
                "two measured quantities.",
            ))
        if predicate == "enriched_in" and claim["asserted_strength"] != "associational":
            marks.append((
                cid, "enrichment_not_associational",
                f"An enrichment states an association, so its asserted strength is associational, not "
                f"{claim['asserted_strength']}.",
            ))
        if predicate == "differs_between" and claim["direction"] not in ("increase", "decrease", "not_stated"):
            marks.append((
                cid, "group_difference_without_direction",
                f"A difference between groups has direction {claim['direction']}, which does not say which group is "
                "higher; a difference reported as absent, with nothing applied, is written not_associated_with.",
            ))
        if predicate in association:
            for other in by_key[association_key(claim, repo_root)]:
                if _identity(other["subject"]) != _identity(claim["subject"]):
                    marks.append((
                        cid, "same_association_twice",
                        f"Claim {other['claim_id']} states the same association with subject and object in the opposite order.",
                    ))
        for other_cid, why in dup_by_cid.get(cid, ()):
            marks.append((
                cid,
                "possible_duplicate",
                f"Claim {other_cid} may state the same relation ({why}).",
            ))
        if claim.get("direction") == "absent":
            if applied:
                marks.append((
                    cid, "absent_with_perturbation",
                    "A loss caused by something applied is written decreases, not absent; absent is kept for a "
                    "descriptive relation looked for with nothing applied.",
                ))
            stats = claim.get("reported_stats")
            has_comp_stats = isinstance(stats, dict) and any(k in ABSENT_COMPARATIVE_STAT_KEYS for k in stats)
            if (isinstance(comparison, dict)
                    or claim.get("significance") in ABSENT_TESTED_SIGNIFICANCE
                    or has_comp_stats):
                marks.append((
                    cid, "absent_with_comparison_or_stats",
                    "An absent claim states that nothing was found with nothing compared, so its significance is "
                    "usually not_tested and it carries no comparison or effect statistics.",
                ))
    return marks


def _same_perturbation(a: dict[str, Any], b: dict[str, Any]) -> bool:
    ea, eb = a.get("entity", {}), b.get("entity", {})
    same_entity = ea.get("id") == eb.get("id") if "id" in ea or "id" in eb else ea.get("label") == eb.get("label")
    return a.get("action") == b.get("action") and ea.get("kind") == eb.get("kind") and same_entity


def check_variable_delivery_doc(exp_doc: dict[str, Any]) -> list[str]:
    """An experiment's variable carries a delivery unless it is one of the perturbations of its context's model."""
    models = {m["model_id"]: m for m in exp_doc["models"]}
    contexts = {c["context_id"]: c for c in exp_doc["contexts"]}
    errors = []
    for i, exp in enumerate(exp_doc["experiments"]):
        var = exp.get("variable")
        if var is None:
            continue
        ctx = contexts.get(exp["context_id"])
        if ctx is None:
            continue
        model_id = ctx.get("model_id")
        if model_id is not None and model_id not in models:
            continue
        model = models.get(model_id) if model_id is not None else None
        covered = model is not None and any(_same_perturbation(var, p) for p in model["perturbations"])
        path = f"$.experiments[{i}].variable"
        if covered and "delivery" in var:
            errors.append(f"{path}: model {model['model_id']!r} covers this perturbation, so its delivery is the model's")
        elif not covered and "delivery" not in var:
            errors.append(f"{path}: 'delivery' is required, because no model covers this perturbation")
    return errors


def check_variable_delivery(entry: dict[str, Any]) -> list[str]:
    """Entry-level wrapper for variable delivery checks."""
    return [f"experiments.yaml: {e}" for e in check_variable_delivery_doc(entry["experiments"])]


def check_experiment_refs(exp_doc: dict[str, Any]) -> list[str]:
    """Every context.model_id exists in models and every experiment.context_id exists in contexts."""
    model_ids = {m["model_id"] for m in exp_doc["models"]}
    context_ids = {c["context_id"] for c in exp_doc["contexts"]}
    errors: list[str] = []
    for i, ctx in enumerate(exp_doc["contexts"]):
        mid = ctx.get("model_id")
        if mid is not None and mid not in model_ids:
            errors.append(f"$.contexts[{i}].model_id: {mid!r} is not the model_id of a model in this file")
    for i, exp in enumerate(exp_doc["experiments"]):
        cid = exp["context_id"]
        if cid not in context_ids:
            errors.append(f"$.experiments[{i}].context_id: {cid!r} is not the context_id of a context in this file")
    return errors


def check_entry_refs(entry: dict[str, Any]) -> list[str]:
    """Cross-file ID and paper_id checks across paper.yaml, experiments.yaml, claims.yaml and links.yaml."""
    errors: list[str] = []
    paper_id = entry["paper"]["paper_id"]
    for name in ("experiments", "claims", "links"):
        if name in entry and entry[name]["paper_id"] != paper_id:
            errors.append(
                f"{name}.yaml: $.paper_id: {entry[name]['paper_id']!r} does not match paper.yaml paper_id {paper_id!r}"
            )
    errors += [f"experiments.yaml: {e}" for e in check_experiment_refs(entry["experiments"])]
    context_ids = {c["context_id"] for c in entry["experiments"]["contexts"]}
    experiment_ids = {e["experiment_id"] for e in entry["experiments"]["experiments"]}
    claim_ids = {c["claim_id"] for c in entry["claims"]["claims"]}
    for i, claim in enumerate(entry["claims"]["claims"]):
        if claim["context_id"] not in context_ids:
            errors.append(
                f"claims.yaml: $.claims[{i}].context_id: {claim['context_id']!r} is not a context_id in experiments.yaml"
            )
        backed = claim["backed_by"] if isinstance(claim["backed_by"], list) else []
        for j, eid in enumerate(backed):
            if eid not in experiment_ids:
                errors.append(
                    f"claims.yaml: $.claims[{i}].backed_by[{j}]: {eid!r} is not an experiment_id in experiments.yaml"
                )
    if "links" in entry:
        for i, link in enumerate(entry["links"]["links"]):
            if link["claim_id"] not in claim_ids:
                errors.append(
                    f"links.yaml: $.links[{i}].claim_id: {link['claim_id']!r} is not a claim_id in claims.yaml"
                )
    return errors


def check_backing_context(entry: dict[str, Any]) -> list[str]:
    """Each claim is backed by at least one experiment in the claim's own context.

    A claim whose context, backing experiments or their contexts do not resolve is left to check_entry_refs.
    """
    context_ids = {c["context_id"] for c in entry["experiments"]["contexts"]}
    context_of = {e["experiment_id"]: e["context_id"] for e in entry["experiments"]["experiments"]}
    errors = []
    for i, claim in enumerate(entry["claims"]["claims"]):
        backed = claim["backed_by"]
        if not isinstance(backed, list) or claim["context_id"] not in context_ids:
            continue
        if any(context_of.get(eid) not in context_ids for eid in backed):
            continue
        if claim["context_id"] not in {context_of[eid] for eid in backed}:
            errors.append(
                f"claims.yaml: $.claims[{i}].backed_by: no experiment it lists is in the claim's context "
                f"{claim['context_id']!r}; a claim is backed by at least one experiment in its own context"
            )
    return errors


_GENE_TABLE_TAXA: "weakref.WeakKeyDictionary[Any, frozenset[str]]" = weakref.WeakKeyDictionary()


def _gene_table_taxa(reg: Any) -> frozenset[str]:
    """Taxa with genes in this registry. A registry without gene_table_taxa() is read directly: the taxa of its
    gene records, from the v1 index and the seed."""
    if reg not in _GENE_TABLE_TAXA:
        if hasattr(reg, "gene_table_taxa"):
            taxa = set(reg.gene_table_taxa())
        else:
            taxa = {t for (t,) in reg._db.execute("SELECT DISTINCT taxon FROM terms WHERE type = 'gene'") if t}
            taxa |= {t["taxon"] for t in reg._seed.values() if t["type"] == "gene" and t.get("taxon")}
        _GENE_TABLE_TAXA[reg] = frozenset(taxa)
    return _GENE_TABLE_TAXA[reg]


def has_gene_table(reg: Any, taxon: str) -> bool:
    """Whether the registry holds the genes of this species."""
    if hasattr(reg, "has_gene_table"):
        return bool(reg.has_gene_table(taxon))
    return taxon in _gene_table_taxa(reg)


@lru_cache(maxsize=None)
def _default_registry_cached(repo_root: str, index_env: str, taxonomy_env: str) -> Any:
    from a4b.registry import Registry

    return Registry.load(Path(repo_root))


def _default_registry(repo_root: str) -> Any:
    return _default_registry_cached(
        repo_root,
        os.environ.get("A4B_REGISTRY_INDEX", "").strip(),
        os.environ.get("A4B_TAXONOMY_DIR", "").strip(),
    )


_PLACEHOLDER_TOKENS = frozenset({
    "tbd", "tba", "pending", "todo", "n/a", "na", "none", "null",
    "unknown", "unspecified", "missing", "placeholder", "fixme", "xxx",
})


def _is_placeholder_value(val: Any) -> bool:
    if not isinstance(val, str):
        return True
    clean = val.strip()
    if not clean:
        return True
    low = clean.casefold()
    if low in _PLACEHOLDER_TOKENS:
        return True
    if low == MIGRATION_MARKER or clean.startswith("UNRESOLVED:"):
        return True
    if "placeholder" in low:
        return True
    return False


def _check_entity_in_registry(
    entity: dict[str, Any],
    path_str: str,
    reg: Any,
    default_taxon: str | None = None,
    *,
    require_resolved_end: bool = False,
) -> list[str]:
    """An organism's NCBI Taxonomy identifier is accepted whether or not the registry knows it. A gene, RNA or protein
    of a species with no gene table has no id. Any other id must be in the registry with the type its kind expects,
    and a gene identifier must belong to the participant's species: default_taxon, the species of a context without
    a host, or else the participant's own taxon."""
    tid = entity.get("id")
    kind = entity.get("kind")
    if kind == "method":
        return [f"{path_str}.kind: 'method' is allowed only on method_performance claim method/comparator fields"]
    if tid is None:
        return []
    if require_resolved_end and _is_placeholder_value(tid):
        return [f"{path_str}.id: {tid!r} is a placeholder, not an identified entity"]
    if kind == "gene_set":
        if require_resolved_end and _is_placeholder_value(entity.get("source")):
            return [f"{path_str}.source: {entity.get('source')!r} is missing or a placeholder for gene_set"]
        return []
    if kind == "organism":
        if require_resolved_end:
            note = reg.taxon_note(tid) if isinstance(tid, str) and tid.startswith("NCBITaxon:") else None
            if note is not None or not (isinstance(tid, str) and reg.exists(tid, {"taxon"})):
                msg = note or f"{tid!r} is not a resolved organism taxon identifier"
                return [f"{path_str}.id: {msg}"]
        return []
    taxon = default_taxon or entity.get("taxon")
    known_taxon = taxon is not None and taxon != MIGRATION_MARKER
    if kind in GENE_KINDS and known_taxon and not has_gene_table(reg, taxon):
        return [
            f"{path_str}.id: the registry has no gene table for {taxon}; write this {kind} by its label with no id"
        ]
    term = reg.get(tid)
    if term is None:
        return [f"{path_str}.id: {tid!r} is not in the registry"]
    expected = REGISTRY_TYPE_BY_KIND.get(kind)
    if expected is not None and term["type"] not in expected:
        return [
            f"{path_str}.id: {tid!r} has registry type {term['type']!r}, expected {' or '.join(sorted(expected))} for kind {kind!r}"
        ]
    if term["type"] == "gene" and term.get("taxon") and known_taxon and term["taxon"] != taxon:
        return [
            f"{path_str}.id: {tid!r} belongs to taxon {term['taxon']!r}, which does not match expected taxon {taxon!r}"
        ]
    return []


def _check_experiments_registry(exp_doc: dict[str, Any], reg: Any, prefix: str = "") -> list[str]:
    errors: list[str] = []
    for i, exp in enumerate(exp_doc.get("experiments", [])):
        assay = exp.get("assay")
        if isinstance(assay, str) and not assay.startswith("UNRESOLVED:") and assay != MIGRATION_MARKER:
            if not reg.exists(assay, {"assay"}):
                errors.append(f"{prefix}$.experiments[{i}].assay: {assay!r} is not an assay in the registry")
    for path, ent, default_taxon in _iter_experiment_entities(exp_doc):
        errors += _check_entity_in_registry(ent, f"{prefix}{_path(path)}", reg, default_taxon)
    return errors


def _check_claims_registry(
    claims_doc: dict[str, Any], reg: Any, contexts: dict[str, dict[str, Any]] | None = None, prefix: str = ""
) -> list[str]:
    errors: list[str] = []
    for i, claim in enumerate(claims_doc.get("claims", [])):
        default_taxon = None
        if contexts is not None:
            ctx = contexts.get(claim.get("context_id", ""))
            if ctx is not None and "host_taxon" not in ctx:
                default_taxon = ctx.get("taxon")
        if is_method_performance_claim(claim):
            assay_ref = (claim.get("task") or {}).get("assay_ref")
            if isinstance(assay_ref, str) and not assay_ref.startswith("UNRESOLVED:") and assay_ref != MIGRATION_MARKER:
                if not reg.exists(assay_ref, {"assay"}):
                    errors.append(f"{prefix}$.claims[{i}].task.assay_ref: {assay_ref!r} is not an assay in the registry")
        is_oq = claim.get("claim_type") == "open_question"
        for path, ent in _iter_claim_entities(claim, i):
            errors += _check_entity_in_registry(ent, f"{prefix}{_path(path)}", reg, default_taxon, require_resolved_end=is_oq)
    return errors


def check_registry_ids(doc_or_entry: dict[str, Any], reg: Any, name: str = "entry") -> list[str]:
    """Validate resolved gene and ontology identifiers against a Registry instance."""
    if name == "experiments":
        return _check_experiments_registry(doc_or_entry, reg)
    if name == "claims":
        return _check_claims_registry(doc_or_entry, reg)
    if name == "entry":
        contexts = {c["context_id"]: c for c in doc_or_entry["experiments"]["contexts"]}
        return _check_experiments_registry(doc_or_entry["experiments"], reg, "experiments.yaml: ") + _check_claims_registry(
            doc_or_entry["claims"], reg, contexts, "claims.yaml: "
        )
    return []


def _to_entry_path(file_error: str) -> str:
    """Convert ``claims.yaml: $.claims[0]: msg`` to ``$.claims.claims[0]: msg`` for validate(entry, 'entry')."""
    if ".yaml: $" not in file_error:
        return file_error
    fname, rest = file_error.split(".yaml: $", 1)
    return f"$.{fname}{rest}"


_AUTHOR_ORCID_RE = re.compile(r"^(?:https?://orcid\.org/)?\d{4}-?\d{4}-?\d{4}-?\d{3}[\dXx]$")
_AUTHOR_URL_RE = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_AUTHOR_FORBIDDEN_CHARS = frozenset("?!;=<>{}[]\n\r\t")


def check_paper_authors(paper: Any, *, prefix: str = "") -> list[str]:
    """Check that optional paper.yaml `authors` entries look like person/consortium names (not free-text prose)."""
    if not isinstance(paper, dict):
        return []
    authors = paper.get("authors")
    if not isinstance(authors, list):
        return []
    errs: list[str] = []
    for idx, item in enumerate(authors):
        path = f"{prefix}$.authors[{idx}]"
        raw_name = ""
        orcid_raw: Any = None
        if isinstance(item, str):
            raw_name = item
        elif isinstance(item, dict):
            orcid_raw = item.get("orcid")
            cand = item.get("name") or item.get("full_name") or item.get("author")
            if isinstance(cand, str) and cand.strip():
                raw_name = cand
            else:
                given = item.get("given") or item.get("first")
                family = item.get("family") or item.get("last")
                g_txt = given.strip() if isinstance(given, str) else ""
                f_txt = family.strip() if isinstance(family, str) else ""
                raw_name = f"{g_txt} {f_txt}".strip()
        if orcid_raw is not None:
            if not isinstance(orcid_raw, str) or not _AUTHOR_ORCID_RE.fullmatch("".join(orcid_raw.split())):
                errs.append(f"{path}.orcid: invalid ORCID {orcid_raw!r}")
        cleaned = " ".join(raw_name.split()).strip()
        if not cleaned:
            errs.append(f"{path}: author entry has no name")
            continue
        if len(cleaned) > 120:
            errs.append(f"{path}: author name exceeds 120 characters")
        if (
            len(cleaned.split()) > 10
            or _AUTHOR_URL_RE.search(raw_name)
            or any(ch in _AUTHOR_FORBIDDEN_CHARS for ch in raw_name)
            or raw_name.count(",") > 2
            or not any(ch.isalpha() for ch in cleaned)
        ):
            errs.append(f"{path}: {raw_name!r} does not look like an author name")
    return errs


def _entry_post_checks(
    entry: dict[str, Any], repo_root: Path | None, reg: Any, prefix_files: bool, allow_migration_markers: bool
) -> list[str]:
    errors: list[str] = []
    if allow_migration_markers:
        errors += check_migration_marker(entry, repo_root)
    errors += check_paper_authors(entry.get("paper"), prefix="paper.yaml: ")
    errors += [f"experiments.yaml: {e}" for e in check_unique_experiment_ids(entry["experiments"])]
    errors += check_entry_refs(entry)
    errors += check_backing_context(entry)
    errors += [f"claims.yaml: {e}" for e in _claims_post_checks(entry["claims"], repo_root)]
    errors += [f"experiments.yaml: {e}" for e in check_quantities(entry["experiments"], "experiments")]
    errors += check_host_taxon(entry)
    errors += check_variable_delivery(entry)
    if reg is not None:
        errors += check_registry_ids(entry, reg, "entry")
    if not prefix_files:
        return [_to_entry_path(e) for e in errors]
    return errors


def validate(
    doc: Any, name: str, repo_root: Path | None = None, reg: Any = None, allow_migration_markers: bool = False
) -> list[str]:
    """Validate one parsed document against schema/v0.2/<name>.schema.json and the checks that need only it.

    This is not the full check of an entry. Identifiers are checked against the registry only when ``reg`` is
    given, and the rules that span files run only for name "entry". The full check is validate_entry or
    validate_entry_docs. migrated_from and the migration marker are refused unless allow_migration_markers is True.
    """
    errors = []
    if not allow_migration_markers:
        errors = [f"{_path(path)}: {msg}" for path, msg in contributor_marker_errors(doc, name, repo_root)]
    errors += [f"{_path(path)}: {msg}" for path, msg in _schema_errors(doc, name, repo_root)]
    if errors:
        return errors
    if name == "paper":
        out = check_paper_migration_marker(doc, repo_root) if allow_migration_markers else []
        out += check_paper_authors(doc)
        return out
    if name == "experiments":
        out = check_unique_experiment_ids(doc)
        out += check_experiment_refs(doc)
        out += check_quantities(doc, "experiments")
        out += check_variable_delivery_doc(doc)
        if reg is not None:
            out += check_registry_ids(doc, reg, "experiments")
        return out
    if name == "claims":
        out = _claims_post_checks(doc, repo_root)
        if reg is not None:
            out += check_registry_ids(doc, reg, "claims")
        return out
    if name == "entry":
        return _entry_post_checks(doc, repo_root, reg, False, allow_migration_markers)
    return []


def validate_entry_docs(
    entry: dict[str, Any],
    repo_root: Path | None = None,
    reg: Any = None,
    skip_registry: bool = False,
    allow_migration_markers: bool = False,
) -> list[str]:
    """The full check of an entry given as {"paper": ..., "experiments": ..., "claims": ..., "links": ...}.

    The schema runs first (with finite-number checking); once it passes, the checks that span files and the
    registry check run. Identifiers are checked against ``reg``, or against the repository's registry when ``reg``
    is None; only ``skip_registry=True`` leaves them unchecked. migrated_from and the migration marker are refused
    unless allow_migration_markers is True.
    """
    mixed = check_uniform_schema_version(entry)
    if mixed:
        return mixed
    errors = []
    found = [] if allow_migration_markers else contributor_marker_errors(entry, "entry", repo_root)
    found += _schema_errors(entry, "entry", repo_root)
    for path, msg in found:
        where = f"{path[0]}.yaml" if path else "entry"
        errors.append(f"{where}: {_path(path[1:])}: {msg}")
    if errors:
        return errors
    if reg is None and not skip_registry:
        reg = _default_registry(str(Path(_schema_dir(repo_root)).parents[1]))
    return _entry_post_checks(entry, repo_root, None if skip_registry else reg, True, allow_migration_markers)


def validate_entry(
    paper_dir: str | Path,
    repo_root: Path | None = None,
    reg: Any = None,
    skip_registry: bool = False,
    allow_migration_markers: bool = False,
) -> list[str]:
    """The full check of one paper folder. paper.yaml, experiments.yaml and claims.yaml are required."""
    pdir = Path(paper_dir)
    if not pdir.is_dir():
        return [f"{pdir}: not a folder"]
    entry: dict[str, Any] = {}
    problems = []
    for name in ENTRY_FILES:
        path = pdir / f"{name}.yaml"
        if path.is_dir():
            problems.append(f"{name}.yaml: is a folder, not a file")
        elif path.exists():
            try:
                entry[name] = safe_yaml_load(path.read_text(encoding="utf-8"))
            except UnicodeDecodeError as exc:
                problems.append(f"{name}.yaml: not UTF-8 text (byte {exc.start}: {exc.reason})")
            except yaml.YAMLError as exc:
                problems.append(f"{name}.yaml: invalid YAML: {exc}")
        elif name != "links":
            problems.append(f"{name}.yaml: missing")
    if problems:
        return problems
    mixed = check_uniform_schema_version(entry)
    if mixed:
        return mixed
    if isinstance(entry.get("paper"), dict) and entry["paper"].get("schema_version") == "0.2":
        entry = upgrade_v02_to_v03(entry)
    if isinstance(entry.get("paper"), dict) and entry["paper"].get("schema_version") == "0.3":
        entry = upgrade_v03_to_v04(entry)
    return validate_entry_docs(
        entry, repo_root, reg=reg, skip_registry=skip_registry, allow_migration_markers=allow_migration_markers
    )
