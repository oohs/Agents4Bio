"""Lightweight shared helpers (no optional dataset/stats dependencies)."""

from __future__ import annotations

from collections.abc import Callable
import csv
import datetime
import errno
import importlib
from importlib import resources
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from types import ModuleType
from typing import Any

# LAYERS is the display order (view files, CLI choices). STRICTNESS orders layers from least to most restrictive:
# a known-restricted input makes a row restricted, and unreviewed is never open_core or share_alike.
LAYERS = ("open_core", "share_alike", "restricted", "unreviewed")
STRICTNESS = ("open_core", "share_alike", "unreviewed", "restricted")
EXCLUDED_SOURCE_LAYERS = frozenset({"excluded_epistemic"})
BACKBONE_SOURCE_LAYERS = LAYERS + ("excluded_epistemic",)

EVIDENCE_CHANNELS = (
    "curated_experimental",
    "curated_knowledge",
    "high_throughput_experimental",
    "fine_mapped_qtl",
    "cis_eqtl_summary",
    "gwas_curated_top_hit",
    "baseline_expression",
    "phylogenetic_iba",
    "electronic_iea",
    "text_mining",
    "sequence_prediction",
)
FORBIDDEN_OPEN_CORE_CHANNELS = frozenset({
    "electronic_iea",
    "text_mining",
    "sequence_prediction",
})
FORBIDDEN_BACKBONE_FILENAME_RE = re.compile(
    r"(?:^|[_.-])(textmining|integrated|predictions)(?:[_.-]|$)",
    re.IGNORECASE,
)

JENSEN_CHANNEL_FILES = frozenset({"knowledge", "experiments"})
JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST = frozenset({"HPA", "HPA-RNA", "Human Protein Atlas"})
JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST = frozenset({
    "UniProtKB",
    "UniProtKB-KW",
    "UniProtKB-SubCell",
    "UniProt",
    "GO_Central",
    "Reactome",
    "ComplexPortal",
    "HPA",
    "BHF-UCL",
    "ParkinsonsUK-UCL",
    "ARUK-UCL",
    "SynGO",
    "MGI",
    "RGD",
    "FlyBase",
    "WormBase",
    "ZFIN",
    "SGD",
    "PomBase",
    "Xenbase",
    "dictyBase",
    "HGNC",
    "LIFEdb",
    "NTNU_SB",
    "ProtInc",
    "IntAct",
    "GOC",
})
JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST = frozenset({
    "UniProtKB",
    "UniProtKB-RC",
    "UniProt",
    "HPA",
})
JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST = frozenset({"HPA", "HPA-RNA", "RNA-seq"})
JENSEN_TISSUE_EXPERIMENTS_EXCLUDED = frozenset({
    "GNF",
    "HPM",
    "Exon array",
    "Cardiac proteome",
    "UniGene",
})
PLACEHOLDER_UPSTREAM_RELEASES = frozenset({
    "jensen_compartments@v1",
    "jensen_tissues@v1",
    "gwas_catalog@v1",
    "gtex_v10_eqtl@v10",
})
_CSV_FORMULA_PREFIX_CHARS = ("=", "+", "-", "@", "\t", "\r")

USER_AGENT = "Python-urllib/3"

OT_LICENCE_TABLE = Path(str(resources.files("a4b").joinpath("open_targets_sources.tsv")))
BACKBONE_LICENCE_TABLE = Path(str(resources.files("a4b").joinpath("backbone_sources.tsv")))
BACKBONE_PINS_FILE = Path(str(resources.files("a4b").joinpath("backbone_sources_pins.yaml")))
VARIANT_ONLY_SOURCES = frozenset({"ot_credible_sets_gwas", "ot_credible_sets_eqtl"})

GO_CLASSICAL_EXPERIMENTAL = frozenset({"EXP", "IDA", "IPI", "IMP", "IGI", "IEP"})
GO_HTP_EXPERIMENTAL = frozenset({"HTP", "HDA", "HMP", "HGI", "HEP"})
GO_EXPERIMENTAL_CODES = GO_CLASSICAL_EXPERIMENTAL | GO_HTP_EXPERIMENTAL
GO_CURATED_KNOWLEDGE_CODES = frozenset({"TAS", "IC"})
GO_OPEN_CORE_CODES = GO_EXPERIMENTAL_CODES | GO_CURATED_KNOWLEDGE_CODES
JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST = GO_OPEN_CORE_CODES | frozenset({"CURATED"})
JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST = GO_OPEN_CORE_CODES | frozenset({"CURATED"})
GO_PHYLOGENETIC_CODES = frozenset({"IBA"})
GO_ELECTRONIC_CODES = frozenset({"IEA"})
GO_CHANNEL_BY_CODE: dict[str, str] = {
    **{c: "curated_experimental" for c in GO_CLASSICAL_EXPERIMENTAL},
    **{c: "high_throughput_experimental" for c in GO_HTP_EXPERIMENTAL},
    **{c: "curated_knowledge" for c in GO_CURATED_KNOWLEDGE_CODES},
    **{c: "phylogenetic_iba" for c in GO_PHYLOGENETIC_CODES},
}
BACKBONE_SOURCE_COLUMNS = (
    "source_id",
    "name_on_licence_page",
    "licence_as_read",
    "licence_layer",
    "evidence_channel",
    "upstream_url",
    "read_on",
    "attribution_text",
    "note",
)

_OT_DEFAULT_CHANNELS = {
    "expression_atlas": "baseline_expression",
    "gtex": "baseline_expression",
    "DICE": "baseline_expression",
    "tabula_sapiens": "baseline_expression",
    "PRIDE": "baseline_expression",
    "europepmc": "text_mining",
}

FORBIDDEN_NON_OPEN_CORE_SOURCES = frozenset(
    {
        "genomics_england",
        "cancer_gene_census",
        "gene2phenotype",
        "europepmc",
        "clinical_precedence",
        "tabula_sapiens",
        "pride",
        "ttd",
        "chembl",
    }
)

DATASETS_PACKAGES = frozenset({"numpy", "scipy", "pandas", "openpyxl", "pyarrow", "statsmodels", "pydeseq2"})
INSTALL_DATASETS_HINT = 'pip install -e ".[datasets]"'

INDEPENDENCE = {
    "different_datasets": (
        "two claims of different papers count as two when every experiment behind both names its "
        "datasets by ID and no ID is shared; when the data behind one of them are not all named, "
        "when no dataset ID named behind either is shared or appears anywhere in the other "
        "paper's entry"
    ),
    "different_paper_ids": (
        "two claims of different papers count as two when neither names a dataset ID behind it "
        "and their entries share no accession ID"
    ),
}


class MissingDatasetsDependencyError(ImportError):
    """Raised when an optional `[datasets]` package is needed but not installed."""


def import_datasets_module(module_name: str, command: str) -> ModuleType:
    """Import an optional-dependency module, rewriting missing `[datasets]` package errors clearly."""
    try:
        return importlib.import_module(module_name)
    except MissingDatasetsDependencyError:
        raise
    except ModuleNotFoundError as exc:
        pkg = (exc.name or "").split(".")[0]
        if pkg in DATASETS_PACKAGES:
            raise MissingDatasetsDependencyError(
                f"{command} requires optional dataset dependency {pkg!r}. "
                f"Install dataset dependencies with: {INSTALL_DATASETS_HINT}"
            ) from exc
        raise


def strictest(layers) -> str:
    return max(layers, key=STRICTNESS.index)


def assert_no_symlink_components(path: str | Path) -> Path:
    """Refuse a symlink on `path` or any of its non-root parent directories."""
    p = Path(path)
    if p.is_symlink():
        raise ValueError(f"{p} is a symlink; refused")
    # Use lexical abspath so ancestor symlinks are preserved and inspected rather than dereferenced.
    abs_p = Path(os.path.abspath(p))
    cur: Path | None = abs_p
    while cur is not None and cur != cur.parent:
        if cur.is_symlink():
            raise ValueError(f"{cur} (parent of {p}) is a symlink; refused")
        cur = cur.parent
    return p


def check_regular_file(
    path: str | Path,
    *,
    label: str | None = None,
    check_nlink: bool = False,
) -> os.stat_result:
    """Lstat a path, refusing missing files, symlinks, non-regular files, and optional hardlinks."""
    p = Path(path)
    disp = label or str(p)
    if p.is_symlink():
        raise ValueError(f"refusing symlink for {disp}: {p}" if label else f"{p} is a symlink; refused")
    try:
        st = os.lstat(p)
    except OSError as exc:
        raise FileNotFoundError(f"missing {disp}: {p}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing symlink for {disp}: {p}" if label else f"{p} is a symlink; refused")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(
            f"refusing non-regular file for {disp}: {p}" if label else f"{p} is not a regular file; refused"
        )
    if check_nlink and st.st_nlink != 1:
        raise ValueError(
            f"refusing hardlinked file for {disp}: {p}"
            if label
            else f"{p} is hardlinked (nlink={st.st_nlink}); refused"
        )
    return st


def read_regular_file(
    path: str | Path,
    *,
    max_bytes: int | None = None,
    label: str | None = None,
    lstat_check: Callable[[os.stat_result], None] | None = None,
    symlink_error: Callable[[], Exception] | None = None,
    non_regular_error: Callable[[os.stat_result], Exception] | None = None,
    size_error: Callable[[int | None], Exception] | None = None,
    os_module: Any | None = None,
) -> bytes:
    """Read a file, refusing a symlink, FIFO/device, or anything above max_bytes."""
    p = Path(path)
    disp = label or str(p)
    if lstat_check is not None:
        lstat_check(os.lstat(p))
    elif p.is_symlink():
        raise symlink_error() if symlink_error is not None else ValueError(f"{disp} is a symlink; refused")
    os_mod = os if os_module is None else os_module
    flags = os_mod.O_RDONLY | os_mod.O_NOFOLLOW | getattr(os_mod, "O_NONBLOCK", 0)

    def _open_checked(_path: Any = p, _flags: int = 0) -> int:
        try:
            fd = os_mod.open(p, flags)
        except OSError as exc:
            if symlink_error is not None and exc.errno == errno.ELOOP:
                raise symlink_error() from exc
            raise
        try:
            st = os_mod.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                if non_regular_error is not None:
                    raise non_regular_error(st)
                raise ValueError(f"{disp} is not a regular file; refused")
            if max_bytes is not None and st.st_size > max_bytes:
                if size_error is not None:
                    raise size_error(st.st_size)
                raise ValueError(f"{disp} is {st.st_size} bytes, exceeds maximum size of {max_bytes} bytes")
            return fd
        except BaseException:
            os_mod.close(fd)
            raise

    if os_module is None:
        fh_ctx = open(p, "rb", opener=_open_checked)
    else:
        fd = _open_checked()
        try:
            fh_ctx = os_module.fdopen(fd, "rb")
        except BaseException:
            os_module.close(fd)
            raise

    with fh_ctx as f:
        if max_bytes is None:
            return f.read()
        data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            if size_error is not None:
                raise size_error(None)
            raise ValueError(f"{disp} exceeds maximum size of {max_bytes} bytes")
        return data


def sanitize_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula triggers at the start of a CSV cell."""
    if value and value[0] in _CSV_FORMULA_PREFIX_CHARS:
        return "'" + value
    return value


_UPSTREAM_RELEASE_DATE_RE = re.compile(r"^([0-9]{4})-([0-9]{2})(?:-([0-9]{2}))?$")
_UPSTREAM_RELEASE_COMPACT_DATE_RE = re.compile(r"^([0-9]{4})([0-9]{2})([0-9]{2})$")
_UPSTREAM_RELEASE_VERSION_RE = re.compile(r"^v?[0-9]+\.[0-9]+(?:\.[0-9]+)*(?:[-+][A-Za-z0-9._-]+)?$", re.IGNORECASE)


def _is_valid_release_token(token: str) -> bool:
    if not token or any(ch.isspace() for ch in token):
        return False
    m = _UPSTREAM_RELEASE_DATE_RE.fullmatch(token)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if not (1990 <= year <= 2100 and 1 <= month <= 12):
            return False
        if m.group(3) is not None:
            try:
                datetime.date(year, month, int(m.group(3)))
            except ValueError:
                return False
        return True
    cm = _UPSTREAM_RELEASE_COMPACT_DATE_RE.fullmatch(token)
    if cm:
        year, month, day = int(cm.group(1)), int(cm.group(2)), int(cm.group(3))
        if not (1990 <= year <= 2100):
            return False
        try:
            datetime.date(year, month, day)
        except ValueError:
            return False
        return True
    return bool(_UPSTREAM_RELEASE_VERSION_RE.fullmatch(token))


def require_upstream_release(upstream_release: str | None, *, source_id: str) -> str:
    """Require an explicit `<source_id>@<date-or-version>` upstream_release string."""
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string")
    if not isinstance(upstream_release, str) or not upstream_release.strip():
        raise ValueError(f"{source_id}: explicit non-empty upstream_release is required")
    cleaned = upstream_release.strip()
    if cleaned in PLACEHOLDER_UPSTREAM_RELEASES:
        raise ValueError(
            f"{source_id}: placeholder upstream_release {cleaned!r} is refused; pass a real release/version stamp"
        )
    expected_prefix = f"{source_id.strip()}@"
    if not cleaned.startswith(expected_prefix):
        raise ValueError(
            f"{source_id}: upstream_release {cleaned!r} must start with {expected_prefix!r}"
        )
    token = cleaned[len(expected_prefix):]
    if not _is_valid_release_token(token):
        raise ValueError(
            f"{source_id}: upstream_release {cleaned!r} must end with a date (YYYY-MM[-DD]) or dotted version"
        )
    return cleaned


def prepare_out_dir(out_dir: str | Path, names: list[str]) -> Path:
    """Create out_dir if needed; refuse a symlinked folder or any existing output file."""
    out = Path(out_dir)
    if out.is_symlink():
        raise ValueError(f"{out} is a symlink; refused")
    out.mkdir(parents=True, exist_ok=True)
    existing = [n for n in names if (out / n).exists() or (out / n).is_symlink()]
    if existing:
        raise FileExistsError(f"{out} already holds {existing}; remove them first, results are never overwritten")
    return out


def write_bytes_new(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def normalise_ot_drug_provider(provider: Any) -> str:
    """Canonical drug clinicalReport provider normalization (lowercase only, no whitespace stripping)."""
    return provider.lower() if isinstance(provider, str) else ""


def load_open_core_source_table(
    path: str | Path | None = None,
) -> tuple[dict[str, dict[str, str]], set[str], set[str]]:
    """Load `open_targets_sources.tsv` and return `(table, allowed_open_core, forbidden_lower)`."""
    tsv_path = Path(path) if path is not None else Path(str(resources.files("a4b").joinpath("open_targets_sources.tsv")))
    raw_text = read_regular_file(tsv_path, max_bytes=1024 * 1024).decode("utf-8")
    reader = csv.DictReader(io.StringIO(raw_text), delimiter="\t")
    if not reader.fieldnames or not {"source_id", "licence_layer", "licence_as_read", "url"}.issubset(reader.fieldnames):
        raise ValueError("open_targets_sources.tsv missing required columns")
    table: dict[str, dict[str, str]] = {}
    allowed: set[str] = set()
    forbidden_lower: set[str] = set(FORBIDDEN_NON_OPEN_CORE_SOURCES)
    for row in reader:
        sid = str(row.get("source_id") or "")
        layer = str(row.get("licence_layer") or "")
        url = str(row.get("url") or "")
        if layer not in LAYERS:
            raise ValueError(f"{tsv_path}: {sid!r} has unknown licence_layer {layer!r}")
        if not url.startswith("https://"):
            raise ValueError(f"{tsv_path}: {sid!r} has no https:// source URL")
        if not sid or sid in table:
            raise ValueError(f"{tsv_path}: invalid or duplicate source_id {sid!r}")
        table[sid] = {k: str(v or "") for k, v in row.items()}
        if layer == "open_core":
            allowed.add(sid)
        else:
            forbidden_lower.add(sid.lower())
    if not allowed or "open_targets" not in allowed:
        raise ValueError("open_targets_sources.tsv has invalid open_core source set")
    return table, allowed, forbidden_lower


def is_open_core_source(source_id: Any, allowed: set[str], forbidden_lower: set[str]) -> bool:
    """Return True iff `source_id` is in the open_core allow-list and not in the forbidden set."""
    return (
        isinstance(source_id, str)
        and bool(source_id)
        and source_id.lower() not in forbidden_lower
        and source_id in allowed
    )


def is_forbidden_backbone_filename(path_or_name: str | Path) -> bool:
    """Return True if any non-root path component matches *_textmining_*, *_integrated_*, or *_predictions_*."""
    p = Path(path_or_name)
    anchor = p.anchor
    for part in p.parts:
        if not part or part == anchor:
            continue
        if FORBIDDEN_BACKBONE_FILENAME_RE.search(part):
            return True
    return False


def load_backbone_sources(
    path: str | Path | None = None,
    *,
    include_ot: bool = True,
    ot_path: str | Path = OT_LICENCE_TABLE,
) -> dict[str, dict[str, str]]:
    """Load unified backbone source registry from `backbone_sources.tsv` (and `open_targets_sources.tsv`)."""
    bb_path = Path(path) if path is not None else BACKBONE_LICENCE_TABLE
    reader = csv.DictReader(io.StringIO(read_regular_file(bb_path).decode("utf-8")), delimiter="\t")
    if not reader.fieldnames or any(col not in reader.fieldnames for col in BACKBONE_SOURCE_COLUMNS):
        raise ValueError(f"{bb_path}: missing required backbone source columns {BACKBONE_SOURCE_COLUMNS}")

    table: dict[str, dict[str, str]] = {}
    for r in reader:
        sid = r["source_id"]
        if not sid:
            raise ValueError(f"{bb_path}: empty source_id")
        if r["licence_layer"] not in BACKBONE_SOURCE_LAYERS:
            raise ValueError(f"{bb_path}: {sid} has unknown licence_layer {r['licence_layer']!r}")
        if not r["licence_as_read"].strip():
            raise ValueError(f"{bb_path}: {sid} has blank licence_as_read")
        if r["licence_layer"] == "open_core" and not r["attribution_text"].strip():
            raise ValueError(f"{bb_path}: open_core source {sid} has blank attribution_text")
        if r["evidence_channel"] not in EVIDENCE_CHANNELS:
            raise ValueError(f"{bb_path}: {sid} has unknown evidence_channel {r['evidence_channel']!r}")
        if not r["upstream_url"].startswith("https://"):
            raise ValueError(f"{bb_path}: {sid} has no https:// upstream_url")
        if sid in table:
            raise ValueError(f"{bb_path}: {sid} is listed twice")
        table[sid] = {**r, "url": r["upstream_url"]}

    if include_ot and path is None:
        ot_reader = csv.DictReader(io.StringIO(read_regular_file(ot_path).decode("utf-8")), delimiter="\t")
        for r in ot_reader:
            sid = r["source_id"]
            if r["licence_layer"] not in LAYERS:
                raise ValueError(f"{ot_path}: {sid} has unknown licence_layer {r['licence_layer']!r}")
            if not r["licence_as_read"].strip():
                raise ValueError(f"{ot_path}: {sid} has blank licence_as_read")
            if not r["url"].startswith("https://"):
                raise ValueError(f"{ot_path}: {sid} has no source URL")
            if sid in table:
                if table[sid]["licence_layer"] != r["licence_layer"]:
                    raise ValueError(
                        f"conflicting licence_layer for {sid!r}: "
                        f"{table[sid]['licence_layer']!r} vs {r['licence_layer']!r}"
                    )
                continue
            table[sid] = {
                "source_id": sid,
                "name_on_licence_page": r["name_on_licence_page"],
                "licence_as_read": r["licence_as_read"],
                "licence_layer": r["licence_layer"],
                "evidence_channel": _OT_DEFAULT_CHANNELS.get(sid, "curated_knowledge"),
                "upstream_url": r["url"],
                "url": r["url"],
                "read_on": r["read_on"],
                "attribution_text": f"{r['name_on_licence_page']} ({r['licence_as_read']}, {r['url']})",
                "note": r.get("note", ""),
            }
    return table


def require_open_core_source(
    source_id: str,
    sources_table: dict[str, dict[str, str]],
    *,
    channel: str | None = None,
) -> dict[str, str]:
    """Fail closed unless `source_id` is in `sources_table`, is `open_core`, and uses an allowed channel."""
    row = sources_table.get(source_id)
    if row is None:
        raise ValueError(f"unknown source {source_id!r} missing from backbone source registry; refused")
    layer = row["licence_layer"]
    if layer != "open_core":
        raise ValueError(f"source {source_id!r} has licence_layer={layer!r} and is refused from open_core")
    resolved_channel = channel or row["evidence_channel"]
    if resolved_channel not in EVIDENCE_CHANNELS:
        raise ValueError(f"source {source_id!r} has unknown evidence_channel={resolved_channel!r}")
    if resolved_channel in FORBIDDEN_OPEN_CORE_CHANNELS:
        raise ValueError(
            f"source {source_id!r} uses forbidden open_core evidence_channel={resolved_channel!r}; refused"
        )
    if channel is not None and source_id != "goa_human" and channel != row["evidence_channel"]:
        raise ValueError(
            f"source {source_id!r} requires evidence_channel={row['evidence_channel']!r}, got {channel!r}; refused"
        )
    return row


_BLOCKED_CREDIBLE_SET_TOKENS = (
    "finngen",
    "ukb_ppp",
    "ukb-ppp",
    "ukbb",
    "mvp",
    "biobank_japan",
    "restricted",
    "dbgap",
    "protected",
    "controlled",
    "proprietary",
    "noncommercial",
    "non_commercial",
    "nc-sa",
)
_GTEX_STUDY_RE = re.compile(r"^(?:gtex(?:_v(?:8|10))?_[a-z0-9_.-]+|qts[0-9]+|qtd[0-9]+)$", re.IGNORECASE)
_EQTL_CAT_STUDY_RE = re.compile(r"^(?:qts[0-9]+|qtd[0-9]+|eqtl[_-]?catalogue_[a-z0-9_.-]+)$", re.IGNORECASE)
_BLUEPRINT_DICE_STUDY_RE = re.compile(r"^(?:blueprint|dice|schmiedel|quach|qts|qtd)[a-z0-9_.-]*$", re.IGNORECASE)
_UNATTRIBUTED_EQTL_STUDY_RE = re.compile(r"^(?:gtex_v(?:8|10)_[a-z0-9_.-]+|qts[0-9]+|qtd[0-9]+)$", re.IGNORECASE)
_EQTL_STUDY_PATTERNS: dict[str, re.Pattern[str]] = {
    "gtex": _GTEX_STUDY_RE,
    "gtex-v8": _GTEX_STUDY_RE,
    "gtex_v8": _GTEX_STUDY_RE,
    "gtex-v10": _GTEX_STUDY_RE,
    "gtex_v10": _GTEX_STUDY_RE,
    "gtex_v10_eqtl": _GTEX_STUDY_RE,
    "eqtl_catalogue": _EQTL_CAT_STUDY_RE,
    "eqtl-catalogue": _EQTL_CAT_STUDY_RE,
    "blueprint": _BLUEPRINT_DICE_STUDY_RE,
    "dice": _BLUEPRINT_DICE_STUDY_RE,
    "schmiedel_2018": _BLUEPRINT_DICE_STUDY_RE,
    "quach_2016": _BLUEPRINT_DICE_STUDY_RE,
}
_GWAS_ALLOWED_PROJECTS = frozenset({
    "gwas_catalog",
    "gwas-catalog",
    "nhgri-ebi gwas catalog",
})
_GCST_RE = re.compile(r"^GCST[0-9]+$", re.IGNORECASE)
_CURIE_UNDERSCORE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]*)_(\w+)$")


def norm_biosample_curie(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _CURIE_UNDERSCORE_RE.fullmatch(raw)
    return f"{m.group(1)}:{m.group(2)}" if m else raw


def compute_credible_set_pvalue(row: dict) -> float | None:
    if row.get("pValue") is not None:
        return float(row["pValue"])
    mant = row.get("pValueMantissa")
    exp = row.get("pValueExponent")
    if mant is None or exp is None:
        return None
    return float(mant) * (10.0 ** int(exp))


def classify_credible_set_study(row: dict) -> tuple[bool, str, dict[str, str]]:
    """Classify one OT Target.credibleSets row strictly against open_core study allow-lists.

    Requires BOTH an approved exact projectId (or empty projectId only for canonical GTEx/QTS/QTD/GCST IDs)
    AND a matching studyId pattern, with zero blocked/restricted/dbGaP keywords in either field.
    """
    study = row.get("study") or {}
    row_proj = (row.get("projectId") or "").strip()
    nested_proj = (study.get("projectId") or "").strip()
    row_study = (row.get("studyId") or "").strip()
    nested_study = (study.get("id") or "").strip()
    if row_proj and nested_proj and row_proj != nested_proj:
        return False, "excluded_inconsistent_project_id", {"project_id": row_proj, "study_id": row_study or nested_study}
    if row_study and nested_study and row_study != nested_study:
        return False, "excluded_inconsistent_study_id", {"project_id": row_proj or nested_proj, "study_id": row_study}

    project_raw = row_proj or nested_proj
    study_id = row_study or nested_study
    proj_low = project_raw.lower()
    study_low = study_id.lower()

    for tok in _BLOCKED_CREDIBLE_SET_TOKENS:
        if tok in proj_low or tok in study_low:
            reason = "excluded_restricted_finngen" if "finngen" in tok else f"excluded_restricted_cohort:{tok}"
            return False, reason, {"project_id": project_raw, "study_id": study_id}

    if not study_id:
        return False, "excluded_missing_study_id", {"project_id": project_raw, "study_id": study_id}

    if proj_low in _EQTL_STUDY_PATTERNS:
        if _EQTL_STUDY_PATTERNS[proj_low].fullmatch(study_id):
            return True, "allowed_open_core_eqtl", {
                "original_source": "ot_credible_sets_eqtl",
                "evidence_channel": "fine_mapped_qtl",
                "licence": "CC BY 4.0 (study allow-list enforced)",
                "licence_layer": "open_core",
                "project_id": project_raw,
                "study_id": study_id,
            }
        return False, "excluded_eqtl_study_pattern_mismatch", {"project_id": project_raw, "study_id": study_id}

    if not proj_low and _UNATTRIBUTED_EQTL_STUDY_RE.fullmatch(study_id):
        return True, "allowed_open_core_eqtl", {
            "original_source": "ot_credible_sets_eqtl",
            "evidence_channel": "fine_mapped_qtl",
            "licence": "CC BY 4.0 (study allow-list enforced)",
            "licence_layer": "open_core",
            "project_id": project_raw,
            "study_id": study_id,
        }

    if _GCST_RE.fullmatch(study_id) and (not proj_low or proj_low in _GWAS_ALLOWED_PROJECTS):
        return True, "allowed_open_core_gwas", {
            "original_source": "ot_credible_sets_gwas",
            "evidence_channel": "gwas_curated_top_hit",
            "licence": "CC0 1.0 / CC BY 4.0 / EMBL-EBI Terms of Use (study allow-list enforced)",
            "licence_layer": "open_core",
            "project_id": project_raw or "GWAS_Catalog",
            "study_id": study_id,
        }

    return False, "excluded_non_open_core_study", {"project_id": project_raw, "study_id": study_id}


CHEMBL_ID_RE = re.compile(r"^CHEMBL[:_]?([0-9]+)$", re.IGNORECASE)
CHEBI_ID_RE = re.compile(r"^CHEBI[:_]([0-9]+)$", re.IGNORECASE)
QUARTERLY_RELEASE_RE = re.compile(r"^([0-9]{4}|[0-9]{2})[.-](0[1-9]|1[0-2])(?:\.([0-9]+))?$")


def normalise_chembl_id(raw: Any) -> str | None:
    """Normalize canonical numeric ChEMBL IDs (e.g. CHEMBL:537, chembl537, CHEMBL0537) to CHEMBL537."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    m = CHEMBL_ID_RE.fullmatch(s)
    if m:
        return f"CHEMBL{int(m.group(1))}"
    return s


def normalise_chebi_id(raw: Any) -> str | None:
    """Normalize ChEBI IDs (e.g. CHEBI_9168, chebi:9168) to CHEBI:9168, or None if invalid."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    m = CHEBI_ID_RE.fullmatch(s)
    if m:
        return f"CHEBI:{m.group(1)}"
    return None


def validate_quarterly_release(release: Any) -> str:
    """Validate quarterly release tag such as '2026-03', '2026.06', or '26.09'."""
    if not isinstance(release, str):
        raise ValueError(f"release must be a string, got {type(release).__name__}")
    s = release.strip()
    if s != release or not QUARTERLY_RELEASE_RE.fullmatch(s):
        raise ValueError(
            f"release must match 20YY-MM, 20YY.MM, or YY.MM[.patch] (e.g. '2026-03', '2026.06', '26.09'), got {release!r}"
        )
    m = QUARTERLY_RELEASE_RE.fullmatch(s)
    assert m is not None
    if len(m.group(1)) == 4 and not m.group(1).startswith("20"):
        raise ValueError(f"release year must be 20YY (or 2-digit YY), got {release!r}")
    return s


def releases_equivalent(a: str, b: str) -> bool:
    """Return True if two validated release strings name the same (year2, month, patch) release."""
    ma = QUARTERLY_RELEASE_RE.fullmatch(a)
    mb = QUARTERLY_RELEASE_RE.fullmatch(b)
    if not ma or not mb:
        return a == b
    if (len(ma.group(1)) == 4 and not ma.group(1).startswith("20")) or (
        len(mb.group(1)) == 4 and not mb.group(1).startswith("20")
    ):
        return False
    return (ma.group(1)[-2:], ma.group(2), ma.group(3) or "") == (mb.group(1)[-2:], mb.group(2), mb.group(3) or "")


def quarterly_release_sort_key(release: str) -> tuple[int, int, int]:
    """Return comparable (year4, month, patch) tuple for a validated quarterly release string."""
    clean = validate_quarterly_release(release)
    m = QUARTERLY_RELEASE_RE.fullmatch(clean)
    assert m is not None
    year4 = int(m.group(1)) if len(m.group(1)) == 4 else 2000 + int(m.group(1))
    month = int(m.group(2))
    patch = int(m.group(3)) if m.group(3) else 0
    return (year4, month, patch)


def extract_ot_meta_release(meta_doc: Any, label: str = "meta.json") -> str:
    """Extract and validate Open Targets meta.dataVersion as a canonical quarterly release string."""
    try:
        dv = meta_doc["data"]["meta"]["dataVersion"]
        raw_year = dv["year"]
        raw_month = dv["month"]
        iteration = dv.get("iteration")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{label}: missing or malformed meta.dataVersion ({exc})") from exc
    if raw_year is None or isinstance(raw_year, bool) or raw_month is None or isinstance(raw_month, bool):
        raise ValueError(f"{label}: invalid meta.dataVersion year={raw_year!r}, month={raw_month!r}")
    year_s = str(raw_year).strip()
    month_s = str(raw_month).strip()
    if not re.fullmatch(r"[0-9]{2}|[0-9]{4}", year_s) or not re.fullmatch(r"[0-9]{1,2}", month_s):
        raise ValueError(f"{label}: invalid meta.dataVersion year={raw_year!r}, month={raw_month!r}")
    if len(year_s) == 4 and not year_s.startswith("20"):
        raise ValueError(f"{label}: meta.dataVersion.year must be 20YY (or 2-digit YY), got {raw_year!r}")
    rel = f"{year_s.zfill(2)}.{month_s.zfill(2)}"
    if iteration not in (None, "", 0, "0"):
        iter_s = str(iteration).strip()
        if not re.fullmatch(r"[0-9]+", iter_s):
            raise ValueError(f"{label}: invalid meta.dataVersion.iteration {iteration!r}")
        rel = f"{rel}.{iter_s}"
    return validate_quarterly_release(rel)


def load_chembl_to_chebi_crosswalk(path: str | Path) -> dict[str, str]:
    """Load an offline ChEMBL->ChEBI crosswalk TSV/TSV.GZ or JSON mapping, failing loudly on invalid or conflicting rows."""
    import gzip
    import json

    p = Path(path)
    raw = read_regular_file(p)
    if p.name.endswith(".gz"):
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8")

    def _reject_const(const: str) -> Any:
        raise ValueError(f"{p}: non-finite JSON constant {const!r} is not allowed")

    def _no_dup_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ValueError(f"{p}: duplicate JSON key {k!r}")
            out[k] = v
        return out

    mapping: dict[str, str] = {}
    if p.name.endswith(".json") or p.name.endswith(".json.gz"):
        doc = json.loads(text, parse_constant=_reject_const, object_pairs_hook=_no_dup_object)
        if not isinstance(doc, dict):
            raise ValueError(f"{p}: JSON crosswalk must be an object mapping ChEMBL IDs to ChEBI IDs")
        items = list(doc.items())
    else:
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        if not lines:
            raise ValueError(f"{p}: crosswalk TSV is empty")
        reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter="\t")
        if not reader.fieldnames or "chembl_id" not in reader.fieldnames or "chebi_id" not in reader.fieldnames:
            raise ValueError(f"{p}: crosswalk TSV must have 'chembl_id' and 'chebi_id' columns")
        items = [(row["chembl_id"], row["chebi_id"]) for row in reader]

    for idx, (raw_chembl, raw_chebi) in enumerate(items):
        chembl = normalise_chembl_id(raw_chembl)
        if not chembl or not CHEMBL_ID_RE.fullmatch(chembl):
            raise ValueError(f"{p}[{idx}]: invalid ChEMBL ID {raw_chembl!r}")
        chebi = normalise_chebi_id(raw_chebi)
        if not chebi:
            raise ValueError(f"{p}[{idx}]: invalid ChEBI ID {raw_chebi!r}")
        prev = mapping.get(chembl)
        if prev is not None and prev != chebi:
            raise ValueError(f"{p}: conflicting ChEBI mappings for {chembl}: {prev!r} vs {chebi!r}")
        if prev is not None:
            raise ValueError(f"{p}: duplicate ChEMBL ID {chembl!r}")
        mapping[chembl] = chebi
    return mapping


SAFE_ENTRY_REL_RE = re.compile(r"^papers/[A-Za-z0-9._/-]+$")


def safe_entry_rel(entry_rel: Any) -> str | None:
    """Validate and normalize a `papers/<shard>/<paper_id>` relative path."""
    if not isinstance(entry_rel, str):
        return None
    clean = entry_rel.strip().lstrip("./")
    if not clean or ".." in clean.split("/") or not SAFE_ENTRY_REL_RE.fullmatch(clean):
        return None
    return clean


def collect_paper_first_commit_timestamps(
    papers_root: Path | None,
    *,
    include_bare_rel: bool = False,
) -> tuple[dict[str, int], bool]:
    """Return ``(entry_rel -> earliest git add epoch UTC, git_available)`` with one batched ``git log`` call."""
    if papers_root is None or not papers_root.is_dir() or papers_root.is_symlink():
        return {}, False

    try:
        rev = subprocess.run(
            ["git", "-C", str(papers_root), "rev-parse", "--show-toplevel", "--is-shallow-repository"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, False

    if rev.returncode != 0:
        return {}, False
    rev_lines = [ln.strip() for ln in rev.stdout.splitlines() if ln.strip()]
    if len(rev_lines) < 2:
        return {}, False

    toplevel = Path(rev_lines[0]).resolve()
    is_shallow = rev_lines[1].lower() == "true"
    resolved_pr = papers_root.resolve()
    if is_shallow or not resolved_pr.is_relative_to(toplevel):
        return {}, False

    rel_pr = resolved_pr.relative_to(toplevel).as_posix()
    pathspec = "." if rel_pr in ("", ".") else rel_pr
    try:
        log_res = subprocess.run(
            [
                "git",
                "-C",
                str(toplevel),
                "log",
                "-M",
                "--diff-filter=A",
                "--format=%ct",
                "--name-only",
                "--",
                pathspec,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}, False

    if log_res.returncode != 0:
        return {}, False

    timestamps: dict[str, int] = {}
    prefix = "" if pathspec == "." else f"{pathspec}/"
    current_ts: int | None = None
    for raw_line in log_res.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.isdigit():
            current_ts = int(line)
            continue
        if current_ts is None:
            continue
        if prefix:
            if not line.startswith(prefix):
                continue
            sub = line[len(prefix):]
        else:
            sub = line
        parts = sub.split("/")
        if len(parts) < 2 or parts[-1] != "paper.yaml":
            continue
        rel_dir = "/".join(parts[:-1])
        erel = safe_entry_rel(f"papers/{rel_dir}")
        if erel is None:
            continue
        keys = (rel_dir, erel) if include_bare_rel else (erel,)
        for key in keys:
            prev = timestamps.get(key)
            if prev is None or current_ts < prev:
                timestamps[key] = current_ts
    return timestamps, True
