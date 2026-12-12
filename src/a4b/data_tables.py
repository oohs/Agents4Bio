"""Stage 1 tables-only data stage (`data.yaml` v0.1): declarative ingest, canonical fingerprinting,
hostile-input bounds, reproduction receipts, and compile-time verification status (KAN-199)."""

from __future__ import annotations

from collections.abc import Mapping
import csv
import datetime
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
import gzip
import hashlib
import http.client
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata
from typing import Any, Callable
from urllib.parse import unquote, urlparse
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import xml.parsers.expat
import zipfile

import jsonschema
import yaml

from a4b._common import import_datasets_module, read_regular_file
from a4b.paper_text import article_ids
from a4b.yaml_bounds import BoundedSafeLoader
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import qualified_id

DATA_SCHEMA_VERSION = "0.1"
USER_AGENT = "Python-urllib/3"
CANONICAL_FORMAT = "a4b_canonical_tsv_v1"
FLOAT_SIGFIGS = 8
CANONICAL_HEADER = "feature_id\teffect_metric\teffect_value\tse\tp_value\tp_adjust\tsource_row_index\n"

# Hostile-input & repository-scale hard caps
MAX_RAW_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_ZIP_MEMBERS = 50
MAX_DECOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MB
MAX_EXCEL_SHEETS = 50
MAX_TABLE_ROWS = 250_000
MAX_TABLE_COLS = 200
MAX_DATA_YAML_BYTES = 256 * 1024  # 256 KB
MAX_CLAIMS_YAML_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_REPRODUCTION_YAML_BYTES = 4 * 1024  # 4 KB
MAX_REPRODUCTION_FILES = 3
MAX_CLAIM_EVIDENCE_ROWS = 100
MAX_TOP_UNCLAIMED_ROWS = 50
MAX_TOTAL_SLICE_ROWS_PER_PAPER = 500
MAX_REDIRECTS = 3
MAX_SOURCE_XML_BYTES = 4 * 1024 * 1024  # 4 MB
SOURCE_XML_TIMEOUT_S = 45.0
MAX_SUPPLEMENT_ZIP_BYTES = 64 * 1024 * 1024
MAX_SUPPLEMENT_MEMBERS = 100
MAX_SUPPLEMENT_MEMBER_BYTES = 25 * 1024 * 1024
MAX_SUPPLEMENT_TOTAL_BYTES = 100 * 1024 * 1024
SUPPLEMENT_TIMEOUT_S = 120.0
RECOMPUTE_REL_TOL = 1e-8
EPMC_REST_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"

# Per-kind host allowlists (anti-SSRF)
ALLOWED_HOSTS_BY_REPOSITORY: dict[str, frozenset[str]] = {
    "GEO": frozenset({"ftp.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"}),
    "ArrayExpress": frozenset({"www.ebi.ac.uk", "ftp.ebi.ac.uk"}),
    "BioStudies": frozenset({"www.ebi.ac.uk", "ftp.ebi.ac.uk"}),
    "Zenodo": frozenset({"zenodo.org"}),
    "Figshare": frozenset({"figshare.com", "ndownloader.figshare.com"}),
    "Dryad": frozenset({"datadryad.org"}),
    "OSF": frozenset({"osf.io", "files.osf.io"}),
    "Mendeley Data": frozenset({"data.mendeley.com"}),
}

ALLOWED_HOSTS_BY_KIND: dict[str, frozenset[str]] = {
    "pmc_supplement": frozenset({
        "pmc.ncbi.nlm.nih.gov",
        "www.ncbi.nlm.nih.gov",
        "ftp.ncbi.nlm.nih.gov",
        "europepmc.org",
        "pmc-oa-opendata.s3.amazonaws.com",
        "www.ebi.ac.uk",
    }),
    "paper_named_repository": frozenset().union(*ALLOWED_HOSTS_BY_REPOSITORY.values()),
}
_S3_PMC_OA_PATH_RE = re.compile(r"^/(PMC[0-9]{1,12})\.[0-9]+/([A-Za-z0-9][A-Za-z0-9._+-]{0,254})$")
_EPMC_SUPP_REST_PATH_RE = re.compile(r"^/europepmc/webservices/rest/(PMC[0-9]{1,12})/supplementaryFiles$")

VERIFICATION_LABELS: dict[str, str] = {
    "not_yet_reproduced": (
        "Author table — computed by one contributor, not yet reproduced or audited "
        "(confounds and replicate structure not checked)"
    ),
    "reproduced": (
        "Author table — reproduced by an independent contributor, not yet audited "
        "(confounds and replicate structure not checked)"
    ),
    "audited": "Author table — audited by project (confounds and replicate structure not checked)",
    "disputed": "Disputed — reproduction mismatch; quarantined pending review",
}

_CELL_RANGE_RE = re.compile(r"^([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)$")
_LOGIN_LOWER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?$")
_NUM_DOT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NUM_COMMA_RE = re.compile(r"^[+-]?(?:[0-9]+(?:,[0-9]*)?|,[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_NON_FINITE_TEXT = frozenset({"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"})
_MISSING_TEXT = frozenset({"", "na", "n/a", "null", "none", "."})
_NESTED_ARCHIVE_SUFFIXES = (".zip", ".gz", ".tgz", ".tar", ".bz2", ".xz", ".7z", ".rar")
_TRUTHY_FLAG = frozenset({"true", "t", "1", "yes", "y"})

_MONTHS = "(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_EXCEL_DATE_MANGLED_RE = re.compile(
    rf"^(?:[0-9]{{1,2}}-{_MONTHS}|{_MONTHS}-[0-9]{{1,2}}|"
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[ T]00:00:00)?|"
    r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})$",
    re.IGNORECASE,
)

EXCLUSION_REASONS = (
    "unmapped_feature",
    "non_finite_effect",
    "non_finite_p",
    "excel_date_mangled_feature",
    "duplicate_feature",
    "parse_error",
)


class DataTableError(ValueError):
    """Base error for Stage 1 declarative table ingest and verification."""


class HostileInputError(DataTableError):
    """Raised when an input table violates hostile-input safety bounds."""


class SourcePolicyError(DataTableError):
    """Raised when a source URI or repository declaration violates allowlist policy."""


class SourceVerificationUnavailable(DataTableError):
    """Raised when Europe PMC is temporarily unavailable for source verification."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_NoAliasSafeLoader = BoundedSafeLoader


def _safe_load_no_aliases(text: str) -> Any:
    return yaml.load(text, Loader=_NoAliasSafeLoader)


def _read_regular_file_bounded(path: Path, max_bytes: int, label: str) -> bytes:
    """Stat-before-read a regular non-symlink file, refusing files exceeding `max_bytes` before loading."""
    return read_regular_file(
        path,
        max_bytes=max_bytes,
        label=label,
        os_module=os,
        size_error=lambda size: HostileInputError(
            f"{label} is {size} bytes, exceeding hard cap of {max_bytes} bytes"
            if size is not None
            else f"{label} exceeds hard cap of {max_bytes} bytes"
        ),
    )


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def holder_proof(file_bytes: bytes, holder_id: int) -> str:
    """Proof that a reproducer held the authors' file: sha256(file bytes + LF + decimal GitHub user id)."""
    return _sha256_bytes(file_bytes + b"\n" + str(int(holder_id)).encode("ascii"))


def canonical_json_sha256(obj: Any) -> str:
    """Compute SHA-256 of canonical JSON serialization (sort_keys=True, compact separators, UTF-8)."""
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return _sha256_bytes(payload)


def format_float_sigfigs(value: float, sigfigs: int = FLOAT_SIGFIGS) -> str:
    """Format a finite float via stdlib Decimal (ROUND_HALF_EVEN) to `sigfigs` significant digits."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        raise DataTableError(f"Cannot format non-finite value: {value!r}")
    fval = float(value)
    if fval == 0.0:
        return "0.0"
    with localcontext() as ctx:
        ctx.prec = max(28, sigfigs + 10)
        ctx.rounding = ROUND_HALF_EVEN
        dec = Decimal(str(fval))
        formatted = format(dec, f".{sigfigs}g")
    # Ensure lowercase exponent and no "-0.0"
    formatted = formatted.replace("E", "e")
    if formatted in {"-0", "-0.0", "0"}:
        return "0.0"
    return formatted


def _normalize_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip(" \t\r\n")


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def validate_source_uri(
    source_uri: str,
    kind: str,
    repository: str | None = None,
    *,
    paper_id: str | None = None,
) -> str:
    """Validate that `source_uri` is HTTPS on an allowlisted host for `kind` (and `repository`)."""
    if not isinstance(source_uri, str) or not source_uri.strip():
        raise SourcePolicyError("source_uri must be a non-empty https:// URL")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in source_uri):
        raise SourcePolicyError("source_uri must not contain whitespace or control characters")
    parsed = urlparse(source_uri)
    if parsed.scheme != "https":
        raise SourcePolicyError(f"source_uri must use https://, got {parsed.scheme!r}")
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise SourcePolicyError("source_uri must not contain embedded credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise SourcePolicyError(f"Invalid port in source_uri: {exc}") from exc
    if port is not None and port != 443:
        raise SourcePolicyError(f"Non-443 port {port} is refused in source_uri")
    host = (parsed.hostname or "").lower()
    if not host:
        raise SourcePolicyError(f"source_uri has no hostname: {source_uri!r}")
    try:
        ip = ipaddress.ip_address(host)
        raise SourcePolicyError(f"IP-literal hosts are refused ({ip})")
    except ValueError:
        pass
    if kind not in ALLOWED_HOSTS_BY_KIND:
        raise SourcePolicyError(f"Unknown source.kind {kind!r}")
    if kind == "paper_named_repository":
        if not repository or repository not in ALLOWED_HOSTS_BY_REPOSITORY:
            raise SourcePolicyError(
                f"paper_named_repository requires repository in {sorted(ALLOWED_HOSTS_BY_REPOSITORY)}, got {repository!r}"
            )
        allowed = ALLOWED_HOSTS_BY_REPOSITORY[repository]
    else:
        allowed = ALLOWED_HOSTS_BY_KIND[kind]
    if host not in allowed:
        raise SourcePolicyError(
            f"Host {host!r} is not allowlisted for kind={kind!r}"
            + (f" repository={repository!r}" if repository else "")
            + f"; allowed: {sorted(allowed)}"
        )
    if kind == "pmc_supplement" and host in ("pmc-oa-opendata.s3.amazonaws.com", "www.ebi.ac.uk"):
        if (
            "?" in source_uri
            or "#" in source_uri
            or ";" in source_uri
            or parsed.params
            or "%" in parsed.path
            or "\\" in parsed.path
            or unquote(parsed.path) != parsed.path
        ):
            raise SourcePolicyError(
                f"{host} URI must not contain query strings, fragments, path params, escapes, or backslashes: {source_uri!r}"
            )
        if host == "pmc-oa-opendata.s3.amazonaws.com":
            m = _S3_PMC_OA_PATH_RE.fullmatch(parsed.path)
            if m is None:
                raise SourcePolicyError(
                    f"pmc-oa-opendata.s3.amazonaws.com URI must match /PMC<id>.<v>/<filename>: {source_uri!r}"
                )
        else:
            m = _EPMC_SUPP_REST_PATH_RE.fullmatch(parsed.path)
            if m is None:
                raise SourcePolicyError(
                    f"www.ebi.ac.uk URI for pmc_supplement must match /europepmc/webservices/rest/PMC<id>/supplementaryFiles: {source_uri!r}"
                )
        if paper_id is not None and m.group(1) != paper_id:
            raise SourcePolicyError(
                f"source_uri references {m.group(1)!r}, which does not match entry paper_id {paper_id!r}"
            )
    return source_uri


def fetch_allowlisted_source(
    source_uri: str,
    kind: str,
    repository: str | None = None,
    *,
    paper_id: str | None = None,
    max_raw_bytes: int = MAX_RAW_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    timeout: float = 30.0,
) -> bytes:
    """Download a source table with anti-SSRF redirect checks and streaming byte cap."""
    validate_source_uri(source_uri, kind, repository, paper_id=paper_id)

    class _AllowlistRedirectHandler(urllib.request.HTTPRedirectHandler):
        def __init__(self) -> None:
            super().__init__()
            self._redirects = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self._redirects += 1
            if self._redirects > max_redirects:
                raise SourcePolicyError(f"Exceeded max redirects ({max_redirects}) fetching {source_uri}")
            validate_source_uri(newurl, kind, repository, paper_id=paper_id)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_AllowlistRedirectHandler())
    req = urllib.request.Request(source_uri, headers={"User-Agent": USER_AGENT})
    buf = bytearray()
    with opener.open(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_raw_bytes:
                raise HostileInputError(
                    f"Downloaded payload exceeds hard cap of {max_raw_bytes} bytes"
                )
    if not buf:
        raise DataTableError(f"Downloaded file is empty: {source_uri}")
    return bytes(buf)


def _check_zip_member_name(name: str) -> None:
    if name.startswith("/") or name.startswith("\\"):
        raise HostileInputError(f"Zip member uses absolute path: {name!r}")
    parts = re.split(r"[/\\]", name)
    if ".." in parts:
        raise HostileInputError(f"Zip member uses path traversal: {name!r}")
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        raise HostileInputError(f"Zip member uses drive prefix: {name!r}")


def _tighten_stream_timeout(stream: Any, remaining_s: float) -> None:
    """Clamp underlying HTTPResponse socket timeout to the remaining fetch deadline when exposed."""
    clamped = max(remaining_s, 0.01)
    for owner in (stream, getattr(stream, "fp", None)):
        raw = getattr(owner, "raw", None) if owner is not None else None
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(clamped)
            return


def _stream_read_bounded(
    stream: io.BufferedIOBase | Any,
    max_bytes: int,
    label: str,
    *,
    deadline: float | None = None,
) -> bytes:
    buf = bytearray()
    read_fn = getattr(stream, "read1", stream.read)
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{label} exceeded fetch deadline")
            _tighten_stream_timeout(stream, remaining)
        chunk = read_fn(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HostileInputError(f"{label} exceeds decompressed hard cap of {max_bytes} bytes")
    return bytes(buf)


def _extract_zip_member(
    raw_bytes: bytes,
    archive_member: str,
    *,
    max_zip_members: int = MAX_ZIP_MEMBERS,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> tuple[bytes, str]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
    except zipfile.BadZipFile as exc:
        raise HostileInputError(f"Corrupt zip archive: {exc}") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > max_zip_members:
            raise HostileInputError(
                f"Zip archive has {len(infos)} members, exceeding cap of {max_zip_members}"
            )
        for info in infos:
            _check_zip_member_name(info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise HostileInputError(f"Zip archive contains symlink member: {info.filename!r}")
            lower = info.filename.lower()
            if lower.endswith(_NESTED_ARCHIVE_SUFFIXES):
                raise HostileInputError(f"Nested archive member refused inside zip: {info.filename!r}")
        if archive_member not in zf.namelist():
            raise DataTableError(f"archive_member {archive_member!r} not found in zip")
        with zf.open(archive_member, "r") as member_fp:
            member_bytes = _stream_read_bounded(
                member_fp, max_decompressed_bytes, f"Zip member {archive_member!r}"
            )
    return member_bytes, _sha256_bytes(member_bytes)


def _inspect_xlsx_zip_safety(
    payload_bytes: bytes,
    *,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> None:
    """Validate an .xlsx zip container before openpyxl opens it (blocks zip bombs and XML DTD/ENTITY)."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(payload_bytes))
    except zipfile.BadZipFile as exc:
        raise HostileInputError(f"Invalid .xlsx zip container: {exc}") from exc
    total_uncompressed = 0
    with zf:
        for info in zf.infolist():
            _check_zip_member_name(info.filename)
            with zf.open(info, "r") as fp:
                remaining = max_decompressed_bytes - total_uncompressed
                if remaining < 0:
                    raise HostileInputError(
                        f"XLSX decompressed XML exceeds hard cap of {max_decompressed_bytes} bytes"
                    )
                data = _stream_read_bounded(fp, remaining, f"XLSX member {info.filename!r}")
                total_uncompressed += len(data)
                if info.filename.lower().endswith((".xml", ".rels")):
                    head = data[:65536].upper()
                    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
                        raise HostileInputError(
                            f"XLSX XML member {info.filename!r} contains forbidden DTD/ENTITY declaration"
                        )


def _read_delimited_rows(
    payload_bytes: bytes,
    *,
    delimiter: str,
    encoding: str,
    max_rows: int = MAX_TABLE_ROWS,
    max_cols: int = MAX_TABLE_COLS,
) -> tuple[list[str], list[tuple[int, list[Any]]]]:
    try:
        text = payload_bytes.decode(encoding, errors="strict")
    except UnicodeDecodeError as exc:
        raise DataTableError(f"Failed to decode table as {encoding!r}: {exc}") from exc
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        raw_header = next(reader)
    except StopIteration as exc:
        raise DataTableError("Table file is empty (no header row)") from exc
    if len(raw_header) > max_cols:
        raise HostileInputError(f"Table has {len(raw_header)} columns, exceeding cap of {max_cols}")
    header = [_normalize_text(h) for h in raw_header]
    rows: list[tuple[int, list[Any]]] = []
    for row_idx, row in enumerate(reader, start=1):
        if row_idx > max_rows:
            raise HostileInputError(f"Table exceeds hard cap of {max_rows} rows")
        if len(row) > max_cols:
            raise HostileInputError(f"Row {row_idx} has {len(row)} columns, exceeding cap of {max_cols}")
        rows.append((row_idx, list(row)))
    return header, rows


def _read_excel_rows(
    payload_bytes: bytes,
    *,
    sheet: str,
    cell_range: str | None = None,
    max_excel_sheets: int = MAX_EXCEL_SHEETS,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_rows: int = MAX_TABLE_ROWS,
    max_cols: int = MAX_TABLE_COLS,
) -> tuple[list[str], list[tuple[int, list[Any]]], set[tuple[int, int]]]:
    """Read an .xlsx worksheet declaratively using lazy-imported openpyxl.
    Returns (header, [(source_row_index, row_values)], uncached_formula_coords)."""
    _inspect_xlsx_zip_safety(payload_bytes, max_decompressed_bytes=max_decompressed_bytes)
    openpyxl = import_datasets_module("openpyxl", "a4b ingest-table (.xlsx)")

    wb_vals = openpyxl.load_workbook(
        io.BytesIO(payload_bytes), read_only=True, data_only=True, keep_links=False
    )
    wb_forms = openpyxl.load_workbook(
        io.BytesIO(payload_bytes), read_only=True, data_only=False, keep_links=False
    )
    try:
        if len(wb_vals.sheetnames) > max_excel_sheets:
            raise HostileInputError(
                f"Workbook has {len(wb_vals.sheetnames)} sheets, exceeding cap of {max_excel_sheets}"
            )
        if sheet not in wb_vals.sheetnames:
            raise DataTableError(f"Sheet {sheet!r} not found; available: {wb_vals.sheetnames}")
        ws_vals = wb_vals[sheet]
        ws_forms = wb_forms[sheet]
        ws_vals.reset_dimensions()
        ws_forms.reset_dimensions()

        if cell_range is not None:
            m = _CELL_RANGE_RE.fullmatch(cell_range)
            if not m:
                raise DataTableError(f"Invalid Excel cell_range: {cell_range!r}")
            min_col = _col_letters_to_index(m[1])
            min_row = int(m[2])
            max_col = _col_letters_to_index(m[3])
            max_row = int(m[4])
            if min_col > max_col or min_row > max_row:
                raise DataTableError(f"cell_range {cell_range!r} must specify top-left first")
            if (max_col - min_col + 1) > max_cols:
                raise HostileInputError(f"cell_range exceeds column cap of {max_cols}")
            if (max_row - min_row) > max_rows:
                raise HostileInputError(f"cell_range exceeds row cap of {max_rows}")
            val_iter = ws_vals.iter_rows(
                min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col
            )
            form_iter = ws_forms.iter_rows(
                min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col
            )
        else:
            val_iter = ws_vals.iter_rows()
            form_iter = ws_forms.iter_rows()

        header: list[str] | None = None
        rows: list[tuple[int, list[Any]]] = []
        uncached_formulas: set[tuple[int, int]] = set()

        for data_row_idx, (vrow, frow) in enumerate(zip(val_iter, form_iter)):
            if len(vrow) > max_cols:
                raise HostileInputError(f"Worksheet exceeds column cap of {max_cols}")
            vals = [c.value for c in vrow]
            if header is None:
                for col_i, (vc, fc) in enumerate(zip(vrow, frow)):
                    if fc.data_type == "f" and vc.value is None and vc.data_type != "str":
                        raise DataTableError(f"Header cell at column {col_i + 1} is a formula with no cached value")
                header = [f"Unnamed: {i}" if v is None else _normalize_text(str(v)) for i, v in enumerate(vals)]
                continue
            src_idx = data_row_idx  # 1-based data row index below header
            if src_idx > max_rows:
                raise HostileInputError(f"Worksheet exceeds hard cap of {max_rows} data rows")
            for col_i, (vc, fc) in enumerate(zip(vrow, frow)):
                if fc.data_type == "f" and vc.value is None and vc.data_type != "str":
                    uncached_formulas.add((src_idx, col_i))
            rows.append((src_idx, vals))

        if header is None:
            raise DataTableError(f"Sheet {sheet!r} has no header row")
        return header, rows, uncached_formulas
    finally:
        wb_vals.close()
        wb_forms.close()


def _parse_numeric_cell(
    raw: Any,
    *,
    decimal_separator: str = ".",
) -> tuple[float | None, str | None]:
    """Parse one numeric cell. Returns (value, error_kind) where error_kind is None, 'non_finite', or 'parse_error'."""
    if raw is None:
        return None, None
    if isinstance(raw, (datetime.date, datetime.datetime, bool)):
        return None, "parse_error"
    if isinstance(raw, (int, float)):
        fval = float(raw)
        if not math.isfinite(fval):
            return None, "non_finite"
        return fval, None
    if isinstance(raw, str):
        s = _normalize_text(raw)
        low = s.lower()
        if low in _MISSING_TEXT:
            return None, None
        if low in _NON_FINITE_TEXT:
            return None, "non_finite"
        if decimal_separator == ",":
            if not _NUM_COMMA_RE.fullmatch(s):
                return None, "parse_error"
            fval = float(s.replace(",", "."))
        else:
            if not _NUM_DOT_RE.fullmatch(s):
                return None, "parse_error"
            fval = float(s)
        if not math.isfinite(fval):
            return None, "non_finite"
        return fval, None
    return None, "parse_error"


def _is_excel_date_mangled_feature(raw: Any, feature_namespace: str) -> bool:
    if isinstance(raw, (datetime.date, datetime.datetime)):
        return True
    if feature_namespace == "gene_symbol" and isinstance(raw, str):
        s = _normalize_text(raw)
        if _EXCEL_DATE_MANGLED_RE.fullmatch(s):
            return True
    return False


def _is_truthy_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw == 1
    if isinstance(raw, str):
        return _normalize_text(raw).lower() in _TRUTHY_FLAG
    return False


def _build_registry_feature_index(taxon: str, repo_root: Path | None = None) -> dict[str, tuple[str, str]]:
    """Build case-folded lookup dict mapping symbol/id/synonym -> (canonical_id, canonical_name)."""
    reg = Registry.load(repo_root)
    index: dict[str, tuple[str, str]] = {}
    for tid, term in reg.terms.items():
        if term.get("taxon") and term["taxon"] != taxon:
            continue
        name = str(term.get("name", tid))
        index[tid.lower()] = (tid, name)
        index[name.lower()] = (tid, name)
        for syn in term.get("synonyms", []):
            index.setdefault(str(syn).lower(), (tid, name))
    return index


def _detect_file_format(filename: str, sheet: str | None) -> str:
    low = filename.lower()
    if low.endswith(".gz"):
        low = low[:-3]
    if low.endswith(".xlsx") or sheet is not None:
        return "xlsx"
    if low.endswith(".csv"):
        return "csv"
    if low.endswith((".tsv", ".txt", ".tab")):
        return "tsv"
    raise DataTableError(f"Unsupported table file extension for declarative ingest: {filename!r}")


def _extract_top_unclaimed(
    emitted_rows: list[dict[str, Any]],
    *,
    claimed_feature_ids: set[str],
    has_p_adjust: bool,
    has_p_value: bool,
    has_author_hit_flag: bool,
    max_rows: int = MAX_TOP_UNCLAIMED_ROWS,
) -> list[dict[str, Any]]:
    """Extract noise-resistant top_unclaimed[] rows (<= 50) per design note §7."""
    eligible = [r for r in emitted_rows if r["feature_id"] not in claimed_feature_ids]
    if has_p_adjust:
        filtered = [r for r in eligible if r["p_adjust"] is not None and r["p_adjust"] <= 0.05]
        filtered.sort(
            key=lambda r: (
                r["p_adjust"],
                -abs(r["effect_value"]),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    elif has_p_value:
        filtered = [r for r in eligible if r["p_value"] is not None and r["p_value"] <= 0.001]
        filtered.sort(
            key=lambda r: (
                r["p_value"],
                -abs(r["effect_value"]),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    elif has_author_hit_flag:
        filtered = [r for r in eligible if r.get("_author_hit", False)]
        filtered.sort(
            key=lambda r: (
                -abs(r["effect_value"]),
                r["feature_id"].encode("utf-8"),
                r["source_row_index"],
            )
        )
    else:
        return []

    top: list[dict[str, Any]] = []
    for rank, r in enumerate(filtered[:max_rows], start=1):
        top.append({
            "rank": rank,
            "feature_id": r["feature_id"],
            "feature_label": r["feature_label"],
            "effect_metric": r["effect_metric"],
            "effect_value": r["effect_value"],
            "se": r["se"],
            "p_value": r["p_value"],
            "p_adjust": r["p_adjust"],
            "source_row_index": r["source_row_index"],
        })
    return top


def ingest_table(
    table_spec: dict[str, Any],
    input_path: str | Path,
    *,
    claim_evidence: list[dict[str, Any]] | None = None,
    feature_map: dict[str, str] | Callable[[str], tuple[str, str] | None] | None = None,
    repo_root: Path | None = None,
    max_raw_bytes: int = MAX_RAW_BYTES,
    max_zip_members: int = MAX_ZIP_MEMBERS,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_excel_sheets: int = MAX_EXCEL_SHEETS,
    max_table_rows: int = MAX_TABLE_ROWS,
    max_table_cols: int = MAX_TABLE_COLS,
    emitted_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run Stage 1 declarative ingest on a local table file and return the complete `tables[]` record."""
    source = table_spec["source"]
    columns = table_spec["columns"]
    row_filters = table_spec.get("row_filters", {})
    drop_blank_feature = bool(row_filters.get("drop_blank_feature", True))
    dup_policy = row_filters.get("duplicate_feature_policy", "error")
    if dup_policy not in ("error", "keep_lowest_p"):
        raise DataTableError(f"Unsupported duplicate_feature_policy: {dup_policy!r}")

    validate_source_uri(source["source_uri"], source["kind"], source.get("repository"))

    path = Path(input_path)
    raw_bytes = _read_regular_file_bounded(path, max_raw_bytes, f"Input file {path.name}")
    if len(raw_bytes) == 0:
        raise DataTableError(f"Input table file is empty: {path}")
    input_sha256 = _sha256_bytes(raw_bytes)

    archive_member = source.get("archive_member")
    archive_member_sha256: str | None = None
    effective_name = path.name
    payload_bytes = raw_bytes

    if archive_member is not None or path.name.lower().endswith(".zip"):
        if not archive_member:
            raise DataTableError("source.archive_member is required for .zip inputs")
        payload_bytes, archive_member_sha256 = _extract_zip_member(
            raw_bytes,
            archive_member,
            max_zip_members=max_zip_members,
            max_decompressed_bytes=max_decompressed_bytes,
        )
        effective_name = archive_member

    if effective_name.lower().endswith(".gz"):
        with gzip.GzipFile(fileobj=io.BytesIO(payload_bytes), mode="rb") as gz:
            payload_bytes = _stream_read_bounded(
                gz, min(max_decompressed_bytes, MAX_SUPPLEMENT_MEMBER_BYTES), f"Gzip stream {effective_name!r}"
            )

    fmt = _detect_file_format(effective_name, source.get("sheet"))
    uncached_formulas: set[tuple[int, int]] = set()
    if fmt == "xlsx":
        if not source.get("sheet"):
            raise DataTableError("source.sheet is required for Excel (.xlsx) inputs")
        header, raw_rows, uncached_formulas = _read_excel_rows(
            payload_bytes,
            sheet=source["sheet"],
            cell_range=source.get("cell_range"),
            max_excel_sheets=max_excel_sheets,
            max_decompressed_bytes=max_decompressed_bytes,
            max_rows=max_table_rows,
            max_cols=max_table_cols,
        )
    else:
        encoding = source.get("encoding") or "utf-8"
        delimiter = "," if fmt == "csv" else "\t"
        header, raw_rows = _read_delimited_rows(
            payload_bytes,
            delimiter=delimiter,
            encoding=encoding,
            max_rows=max_table_rows,
            max_cols=max_table_cols,
        )

    col_index: dict[str, int] = {}
    for idx, name in enumerate(header):
        if name not in col_index:
            col_index[name] = idx

    def _require_col(col_name: str, role: str) -> int:
        norm = _normalize_text(col_name)
        if norm not in col_index:
            raise DataTableError(f"Declared {role} column {col_name!r} not found in table header {header}")
        return col_index[norm]

    feat_idx = _require_col(columns["feature"], "feature")
    eff_idx = _require_col(columns["effect_value"], "effect_value")
    se_idx = _require_col(columns["se"], "se") if columns.get("se") else None
    p_idx = _require_col(columns["p_value"], "p_value") if columns.get("p_value") else None
    padj_idx = _require_col(columns["p_adjust"], "p_adjust") if columns.get("p_adjust") else None
    flag_idx = _require_col(columns["author_hit_flag"], "author_hit_flag") if columns.get("author_hit_flag") else None

    effect_metric_raw = _normalize_text(str(columns["effect_metric"]))
    effect_metric = re.sub(r"[\t\r\n]+", " ", effect_metric_raw)
    decimal_sep = source.get("decimal_separator") or "."
    feature_namespace = table_spec["feature_namespace"]
    taxon = table_spec["taxon"]

    if feature_map is None:
        reg_index = _build_registry_feature_index(taxon, repo_root=repo_root)

        def _lookup_feature(raw_symbol: str) -> tuple[str, str] | None:
            return reg_index.get(raw_symbol.lower())
    elif callable(feature_map):
        _lookup_feature = feature_map
    else:
        ci_map = {k.lower(): (v, k) for k, v in feature_map.items()}

        def _lookup_feature(raw_symbol: str) -> tuple[str, str] | None:
            return ci_map.get(raw_symbol.lower())

    by_reason: dict[str, int] = {k: 0 for k in EXCLUSION_REASONS}
    blank_feature_count = 0
    total_source_rows = len(raw_rows)
    mapped_feature_rows = 0
    valid_rows: list[dict[str, Any]] = []

    needed_indices = [i for i in (feat_idx, eff_idx, se_idx, p_idx, padj_idx, flag_idx) if i is not None]
    min_row_len = max(needed_indices) + 1

    for src_row_idx, row_vals in raw_rows:
        if all(v is None or (isinstance(v, str) and not v.strip()) for v in row_vals):
            if drop_blank_feature:
                blank_feature_count += 1
            else:
                by_reason["parse_error"] += 1
            continue

        if len(row_vals) < min_row_len:
            by_reason["parse_error"] += 1
            continue

        def _cell(i: int | None) -> Any:
            if i is None or i >= len(row_vals):
                return None
            return row_vals[i]

        # Check uncached formula in any used column
        if any((src_row_idx, ci) in uncached_formulas for ci in needed_indices):
            by_reason["parse_error"] += 1
            continue

        raw_feat = _cell(feat_idx)
        if _is_excel_date_mangled_feature(raw_feat, feature_namespace):
            by_reason["excel_date_mangled_feature"] += 1
            continue

        feat_str = "" if raw_feat is None else _normalize_text(str(raw_feat))
        if not feat_str:
            if drop_blank_feature:
                blank_feature_count += 1
            else:
                by_reason["parse_error"] += 1
            continue
        if any(ch in feat_str for ch in ("\t", "\r", "\n")):
            by_reason["parse_error"] += 1
            continue

        mapped = _lookup_feature(feat_str)
        if mapped is None:
            by_reason["unmapped_feature"] += 1
            continue
        canonical_id, canonical_label = mapped
        if any(ch in canonical_id for ch in ("\t", "\r", "\n")):
            by_reason["parse_error"] += 1
            continue

        eff_val, eff_err = _parse_numeric_cell(_cell(eff_idx), decimal_separator=decimal_sep)
        if eff_err == "parse_error":
            by_reason["parse_error"] += 1
            continue
        if eff_err == "non_finite" or eff_val is None:
            by_reason["non_finite_effect"] += 1
            continue

        se_val: float | None = None
        if se_idx is not None:
            se_val, se_err = _parse_numeric_cell(_cell(se_idx), decimal_separator=decimal_sep)
            if se_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if se_err == "non_finite":
                by_reason["non_finite_effect"] += 1
                continue

        p_val: float | None = None
        if p_idx is not None:
            p_val, p_err = _parse_numeric_cell(_cell(p_idx), decimal_separator=decimal_sep)
            if p_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if p_err == "non_finite" or (p_val is not None and not (0.0 <= p_val <= 1.0)):
                by_reason["non_finite_p"] += 1
                continue

        padj_val: float | None = None
        if padj_idx is not None:
            padj_val, padj_err = _parse_numeric_cell(_cell(padj_idx), decimal_separator=decimal_sep)
            if padj_err == "parse_error":
                by_reason["parse_error"] += 1
                continue
            if padj_err == "non_finite" or (padj_val is not None and not (0.0 <= padj_val <= 1.0)):
                by_reason["non_finite_p"] += 1
                continue

        # If p_value/p_adjust column is declared and all declared p-columns are missing (NA) on this row:
        if (p_idx is not None or padj_idx is not None) and p_val is None and padj_val is None:
            by_reason["non_finite_p"] += 1
            continue

        mapped_feature_rows += 1
        valid_rows.append({
            "feature_id": canonical_id,
            "feature_label": canonical_label,
            "effect_metric": effect_metric,
            "effect_value": eff_val,
            "se": se_val,
            "p_value": p_val,
            "p_adjust": padj_val,
            "source_row_index": src_row_idx,
            "_author_hit": _is_truthy_flag(_cell(flag_idx)) if flag_idx is not None else False,
        })

    # Duplicate feature handling
    by_feat: dict[str, list[dict[str, Any]]] = {}
    for row in valid_rows:
        by_feat.setdefault(row["feature_id"], []).append(row)

    emitted_rows: list[dict[str, Any]] = []
    for fid, group in by_feat.items():
        if len(group) == 1:
            emitted_rows.append(group[0])
        elif dup_policy == "error":
            raise DataTableError(
                f"Duplicate feature_id {fid!r} found ({len(group)} rows) with duplicate_feature_policy='error'"
            )
        else:
            def _dup_rank(r: dict[str, Any]) -> tuple[float, float, int]:
                sig = r["p_adjust"] if r["p_adjust"] is not None else (r["p_value"] if r["p_value"] is not None else math.inf)
                return (sig, -abs(r["effect_value"]), r["source_row_index"])

            group.sort(key=_dup_rank)
            emitted_rows.append(group[0])
            by_reason["duplicate_feature"] += len(group) - 1

    # Canonical sort: feature_id UTF-8 ascending, then source_row_index integer ascending
    emitted_rows.sort(key=lambda r: (r["feature_id"].encode("utf-8"), r["source_row_index"]))

    # Streaming canonical TSV SHA-256
    hasher = hashlib.sha256()
    hasher.update(CANONICAL_HEADER.encode("utf-8"))
    for r in emitted_rows:
        line = (
            f"{r['feature_id']}\t"
            f"{r['effect_metric']}\t"
            f"{format_float_sigfigs(r['effect_value'])}\t"
            f"{'' if r['se'] is None else format_float_sigfigs(r['se'])}\t"
            f"{'' if r['p_value'] is None else format_float_sigfigs(r['p_value'])}\t"
            f"{'' if r['p_adjust'] is None else format_float_sigfigs(r['p_adjust'])}\t"
            f"{r['source_row_index']}\n"
        )
        hasher.update(line.encode("utf-8"))
    output_sha256 = hasher.hexdigest()

    if blank_feature_count > 0:
        by_reason["blank_feature"] = blank_feature_count
    total_excluded = sum(by_reason.values())
    assert total_source_rows == len(emitted_rows) + total_excluded

    mapping_denom = total_source_rows - blank_feature_count
    mapping_rate = round((mapped_feature_rows / mapping_denom), 4) if mapping_denom > 0 else 0.0

    claim_rows = list(claim_evidence or [])
    if len(claim_rows) > MAX_CLAIM_EVIDENCE_ROWS:
        raise DataTableError(f"claim_evidence has {len(claim_rows)} rows, exceeding cap of {MAX_CLAIM_EVIDENCE_ROWS}")
    claimed_fids = {r["feature_id"] for r in claim_rows}

    top_unclaimed = _extract_top_unclaimed(
        emitted_rows,
        claimed_feature_ids=claimed_fids,
        has_p_adjust=padj_idx is not None,
        has_p_value=p_idx is not None,
        has_author_hit_flag=flag_idx is not None,
    )

    if emitted_out is not None:
        emitted_out.extend(emitted_rows)

    return {
        "table_id": table_spec["table_id"],
        "stage": "author_table_only",
        "context_id": table_spec["context_id"],
        "experiment_id": table_spec["experiment_id"],
        "taxon": taxon,
        "feature_namespace": feature_namespace,
        "source": {
            "kind": source["kind"],
            "source_uri": source["source_uri"],
            "supplement_filename": source.get("supplement_filename"),
            "repository": source.get("repository"),
            "accession": source.get("accession"),
            "listed_in_section": source.get("listed_in_section"),
            "archive_member": archive_member,
            "sheet": source.get("sheet"),
            "cell_range": source.get("cell_range"),
            "encoding": source.get("encoding"),
            "decimal_separator": decimal_sep,
        },
        "columns": {
            "feature": columns["feature"],
            "effect_metric": effect_metric,
            "effect_value": columns["effect_value"],
            "se": columns.get("se"),
            "p_value": columns.get("p_value"),
            "p_adjust": columns.get("p_adjust"),
            "author_hit_flag": columns.get("author_hit_flag"),
        },
        "row_filters": {
            "drop_blank_feature": drop_blank_feature,
            "duplicate_feature_policy": dup_policy,
        },
        "low_mapping_reason": table_spec.get("low_mapping_reason"),
        "input": {
            "bytes": len(raw_bytes),
            "sha256": input_sha256,
            "archive_member_sha256": archive_member_sha256,
        },
        "output_fingerprint": {
            "canonical_format": CANONICAL_FORMAT,
            "float_sigfigs": FLOAT_SIGFIGS,
            "total_source_rows": total_source_rows,
            "emitted_rows": len(emitted_rows),
            "mapped_feature_rows": mapped_feature_rows,
            "mapping_rate": mapping_rate,
            "sha256": output_sha256,
            "claim_evidence_sha256": canonical_json_sha256(claim_rows),
            "top_unclaimed_sha256": canonical_json_sha256(top_unclaimed),
        },
        "exclusions_summary": {
            "total_excluded": total_excluded,
            "by_reason": by_reason,
        },
        "claim_evidence": claim_rows,
        "top_unclaimed": top_unclaimed,
    }


def _load_data_schema(filename: str, repo_root: Path | None = None) -> dict[str, Any]:
    root = repo_root or find_repo_root()
    schema_path = root / "schema" / "data_v0.1" / filename
    return json.loads(schema_path.read_text(encoding="utf-8"))


def _validate_json_schema(instance: Any, schema: dict[str, Any]) -> list[str]:
    validator = jsonschema.Draft202012Validator(schema)
    errs: list[str] = []
    for error in sorted(validator.iter_errors(instance), key=lambda e: list(e.path)):
        loc = ".".join(str(p) for p in error.path) or "$"
        errs.append(f"{loc}: {error.message}")
    return errs


def _table_checks(
    data_doc: dict[str, Any], reproduction_docs: list[dict[str, Any]], table_id: str
) -> list[tuple[str, dict[str, Any], str]]:
    """Outcome of every receipt by another account for one table: (checker login, receipt, outcome).

    Outcomes: 'agreed', 'disagreed', 'upstream' (the checker's upstream file changed or was unavailable),
    'input_differs' (the checker ran a different input file).
    """
    orig_login = str(data_doc["provenance"]["contributor"]).strip().lower()
    orig_uid = data_doc["provenance"].get("contributor_id")
    tbl = next(t for t in data_doc.get("tables", []) if t["table_id"] == table_id)
    exp_in = tbl["input"]["sha256"]
    exp_out = tbl["output_fingerprint"]["sha256"]
    exp_ce = tbl["output_fingerprint"]["claim_evidence_sha256"]
    exp_tu = tbl["output_fingerprint"]["top_unclaimed_sha256"]

    checks: list[tuple[str, dict[str, Any], str]] = []
    for rdoc in reproduction_docs:
        if rdoc.get("paper_id") != data_doc.get("paper_id"):
            continue
        rlogin = str(rdoc["provenance"]["contributor"]).strip().lower()
        ruid = rdoc["provenance"].get("contributor_id")
        if rlogin == orig_login:
            continue
        if orig_uid is not None and ruid is not None and int(orig_uid) == int(ruid):
            continue
        for rtbl in rdoc.get("tables", []):
            if rtbl.get("table_id") != table_id:
                continue
            up = rtbl.get("upstream_status")
            if up in ("upstream_file_changed", "upstream_file_unavailable") or rtbl.get("status") in (
                "upstream_file_changed",
                "upstream_file_unavailable",
            ):
                checks.append((rlogin, rdoc, "upstream"))
            elif up != "matched":
                continue
            elif rtbl.get("input_sha256") != exp_in:
                checks.append((rlogin, rdoc, "input_differs"))
            elif rtbl.get("status", "match") != "mismatch" and (
                rtbl.get("output_sha256") == exp_out
                and rtbl.get("claim_evidence_sha256") == exp_ce
                and rtbl.get("top_unclaimed_sha256") == exp_tu
            ):
                checks.append((rlogin, rdoc, "agreed"))
            else:
                checks.append((rlogin, rdoc, "disagreed"))
    return checks


def compute_verification_status(
    data_doc: dict[str, Any],
    reproduction_docs: list[dict[str, Any]],
    *,
    audit_entries: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute compile-time verification status per table_id from immutable files.

    Owner rulings (2026-12-04):
    - 0 independent reproductions -> 'not_yet_reproduced' (shown on map, marked not yet reproduced)
    - >= 1 matching independent reproduction and 0 mismatches -> 'reproduced'
    - >= 1 mismatch from another account -> 'disputed'
    - >= 2 mismatches from distinct other accounts -> flags 'replaceable_junk': True
    - Reserved: matching lab-machine audit entry -> 'audited'
    """
    audited_by_table = {
        e["table_id"]: e
        for e in (audit_entries or [])
        if e.get("paper_id") == data_doc.get("paper_id")
    }

    statuses: dict[str, dict[str, Any]] = {}
    for tbl in data_doc.get("tables", []):
        tid = tbl["table_id"]
        matching: set[str] = set()
        mismatching: set[str] = set()
        upstream_changed: set[str] = set()
        version_mismatch: set[str] = set()

        for rlogin, rdoc, outcome in _table_checks(data_doc, reproduction_docs, tid):
            if outcome == "upstream":
                upstream_changed.add(rlogin)
                continue
            if outcome == "agreed":
                matching.add(rlogin)
            elif outcome == "disagreed":
                mismatching.add(rlogin)
            else:
                continue
            versions_match = (
                rdoc.get("data_schema_version") == data_doc.get("data_schema_version")
                and rdoc.get("a4b_version") == data_doc.get("a4b_version")
                and rdoc.get("registry_version") == data_doc.get("registry_version")
            )
            if not versions_match:
                version_mismatch.add(rlogin)

        audit = audited_by_table.get(tid)
        replaceable_junk = len(mismatching) >= 2
        if audit is not None:
            if audit.get("status") == "passed":
                state = "audited"
            else:
                state = "disputed"
        elif len(mismatching) >= 1:
            state = "disputed"
        elif len(matching) >= 1:
            state = "reproduced"
        else:
            state = "not_yet_reproduced"

        statuses[tid] = {
            "table_id": tid,
            "status": state,
            "replaceable_junk": replaceable_junk,
            "matching_reproducers": sorted(matching),
            "mismatching_reproducers": sorted(mismatching),
            "upstream_changed_reproducers": sorted(upstream_changed),
            "upstream_changed_badge": bool(upstream_changed),
            "version_mismatch_reproducers": sorted(version_mismatch),
            "version_mismatch_badge": bool(version_mismatch),
            "map_label": VERIFICATION_LABELS[state],
        }
    return statuses


_XML_ENCODING_RE = re.compile(r'<\?xml[^>]*\bencoding\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_XML_ENTITY_RE = re.compile(r"<!ENTITY\b", re.IGNORECASE)
_RAW_CONTRIBUTOR_ID_LINE_RE = re.compile(r"^[ \t]*contributor_id:[ \t]*(.*)$")
_BLOCK_SCALAR_HEADER_RE = re.compile(r"^[^:#][^:]*:\s*[|>][+-]?\d*(?:\s+#.*)?$|^-\s*[|>][+-]?\d*(?:\s+#.*)?$")
_ACCESSION_SHAPE_BY_REPOSITORY: dict[str, re.Pattern[str]] = {
    "geo": re.compile(
        r"^(?:GS[EM]\d+|GDS\d+|GPL\d+|PRJ[NED][A-Z]\d+|[ESD]R[APRSX]\d+|SAM[NED][A-Z]?\d+)$",
        re.IGNORECASE,
    ),
    "arrayexpress": re.compile(r"^E-[A-Z]{3,8}-\d+$", re.IGNORECASE),
    "biostudies": re.compile(r"^S-[A-Z]{2,10}\d+$", re.IGNORECASE),
    "zenodo": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.5281/zenodo\.\d+|zenodo\.\d+)$",
        re.IGNORECASE,
    ),
    "figshare": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.6084/m9\.figshare\.[A-Za-z0-9._-]+|figshare\.\d+)$",
        re.IGNORECASE,
    ),
    "dryad": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.5061/dryad\.[A-Za-z0-9._/-]+|dryad\.[A-Za-z0-9._/-]+)$",
        re.IGNORECASE,
    ),
    "osf": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.17605/osf\.io/[A-Za-z0-9]{4,12}|"
        r"osf\.io/[A-Za-z0-9]{4,12})$",
        re.IGNORECASE,
    ),
    "mendeley data": re.compile(
        r"^(?:(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.17632/[A-Za-z0-9._-]+|"
        r"data\.mendeley\.com/datasets/[A-Za-z0-9._-]+)$",
        re.IGNORECASE,
    ),
}


def _check_raw_contributor_ids(raw_text: str, label: str) -> list[str]:
    """Reject leading-zero/octal or non-canonical contributor_id integers before PyYAML parses them."""
    errs: list[str] = []
    in_block_indent: int | None = None
    for lineno, line in enumerate(raw_text.splitlines(), 1):
        stripped = line.lstrip(" ")
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if in_block_indent is not None:
            if indent > in_block_indent:
                continue
            in_block_indent = None
        m = _RAW_CONTRIBUTOR_ID_LINE_RE.match(line)
        if m:
            val = m.group(1).split("#", 1)[0].strip(" \t")
            if val and val[0] not in ("'", '"') and not re.fullmatch(r"[1-9][0-9]*", val):
                errs.append(
                    f"{label}:{lineno}: provenance.contributor_id must be a canonical decimal positive integer, got {val!r}"
                )
            continue
        if _BLOCK_SCALAR_HEADER_RE.match(stripped):
            in_block_indent = indent
    return errs


def _classify_epmc_http_error(
    exc: urllib.error.HTTPError, pmcid: str, endpoint: str = "fullTextXML"
) -> DataTableError:
    try:
        if 300 <= exc.code < 400:
            return SourceVerificationUnavailable(
                f"Europe PMC returned unexpected redirect HTTP {exc.code} for {pmcid}; endpoint changed?"
            )
        if exc.code == 404:
            return DataTableError(
                f"{pmcid} not in Europe PMC open-access {endpoint} subset (HTTP 404); sources unverifiable"
            )
        if exc.code == 429 or exc.code >= 500:
            return SourceVerificationUnavailable(
                f"Europe PMC temporarily unavailable for {pmcid} (HTTP {exc.code})"
            )
        return DataTableError(f"Europe PMC returned HTTP {exc.code} for {pmcid} {endpoint}")
    finally:
        if exc.fp is not None:
            exc.fp.close()


def fetch_epmc_fulltext_xml(
    pmcid: str,
    *,
    timeout: float = SOURCE_XML_TIMEOUT_S,
    max_bytes: int = MAX_SOURCE_XML_BYTES,
) -> bytes:
    """Fetch read-only Europe PMC fullTextXML for `pmcid` with no redirects, total deadline, and strict 4 MB cap."""
    if not isinstance(pmcid, str) or not re.fullmatch(r"PMC[0-9]{1,12}", pmcid):
        raise DataTableError(f"Invalid PMCID for source verification: {pmcid!r}")
    url = f"{EPMC_REST_BASE}/{pmcid}/fullTextXML"
    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    deadline = time.monotonic() + timeout
    try:
        with opener.open(req, timeout=timeout) as resp:
            return _stream_read_bounded(
                resp, max_bytes, f"Europe PMC XML for {pmcid}", deadline=deadline
            )
    except urllib.error.HTTPError as exc:
        raise _classify_epmc_http_error(exc, pmcid) from exc
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise SourceVerificationUnavailable(
            f"Europe PMC unreachable for {pmcid}: {type(exc).__name__}: {exc}"
        ) from exc


def _validate_utf8_xml_bytes(xml_bytes: bytes, pmcid: str) -> str:
    """Enforce 4 MB cap, UTF-8-only encoding (no UTF-16/32 BOM or NUL), and zero DOCTYPE/ENTITY declarations."""
    if len(xml_bytes) > MAX_SOURCE_XML_BYTES:
        raise HostileInputError(
            f"Europe PMC XML for {pmcid} exceeds hard cap of {MAX_SOURCE_XML_BYTES} bytes"
        )
    if xml_bytes.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")):
        raise HostileInputError(f"Europe PMC XML for {pmcid} uses forbidden UTF-16/UTF-32 BOM")
    if b"\x00" in xml_bytes:
        raise HostileInputError(f"Europe PMC XML for {pmcid} contains NUL bytes")
    try:
        xml_text = xml_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise HostileInputError(f"Europe PMC XML for {pmcid} is not valid UTF-8: {exc}") from exc
    enc_m = _XML_ENCODING_RE.search(xml_text[:512])
    if enc_m and enc_m.group(1).strip().lower() not in ("utf-8", "utf8"):
        raise HostileInputError(
            f"Europe PMC XML for {pmcid} declares unsupported encoding {enc_m.group(1)!r}"
        )
    if _XML_ENTITY_RE.search(xml_text):
        raise HostileInputError(
            f"Europe PMC XML for {pmcid} contains forbidden DOCTYPE/ENTITY declaration"
        )
    # Use Expat's StartDoctypeDeclHandler to catch internal DTD subsets even when SYSTEM/PUBLIC literals contain '>'
    expat_parser = xml.parsers.expat.ParserCreate()

    def _on_doctype(
        doctype_name: str,
        system_id: str | None,
        public_id: str | None,
        has_internal_subset: int,
    ) -> None:
        if has_internal_subset:
            raise HostileInputError(
                f"Europe PMC XML for {pmcid} contains forbidden internal DTD subset in DOCTYPE"
            )

    expat_parser.StartDoctypeDeclHandler = _on_doctype
    try:
        expat_parser.Parse(xml_bytes, True)
    except xml.parsers.expat.ExpatError as exc:
        raise HostileInputError(f"Europe PMC XML for {pmcid} is invalid XML: {exc}") from exc
    return xml_text


def _extract_xml_sources(root: ET.Element) -> tuple[set[str], list[str]]:
    """Return (exact supplement href basenames, lowercased text/link chunks) skipping citation/article-id/related trees."""
    supp_basenames: set[str] = set()
    repo_chunks: list[str] = []
    skip_tags = {"ref-list", "mixed-citation", "element-citation", "sub-article", "related-article", "article-id"}
    supp_tags = {"supplementary-material", "media", "inline-supplementary-material"}
    href_keys = ("{http://www.w3.org/1999/xlink}href", "xlink:href", "href")

    stack: list[ET.Element] = [root]
    while stack:
        elem = stack.pop()
        if elem.tail and elem.tail.strip():
            s = elem.tail.lower()
            repo_chunks.append(s)
            uq = unquote(s)
            if uq != s:
                repo_chunks.append(uq)
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag in skip_tags:
            continue
        if tag in supp_tags:
            for hk in href_keys:
                href = elem.attrib.get(hk)
                if href:
                    raw_name = unquote(Path(urlparse(href.strip()).path).name)
                    if raw_name and "/" not in raw_name and "\\" not in raw_name and raw_name not in (".", ".."):
                        supp_basenames.add(raw_name)
        if tag in ("ext-link", "uri"):
            for hk in href_keys:
                href = elem.attrib.get(hk)
                if href:
                    s = href.strip().lower()
                    repo_chunks.append(s)
                    uq = unquote(s)
                    if uq != s:
                        repo_chunks.append(uq)
        if elem.text and elem.text.strip():
            s = elem.text.lower()
            repo_chunks.append(s)
            uq = unquote(s)
            if uq != s:
                repo_chunks.append(uq)
        for child in reversed(list(elem)):
            stack.append(child)
    return supp_basenames, repo_chunks


def verify_data_sources(
    data_doc: dict[str, Any],
    *,
    source_fetcher: Callable[[str], bytes] | None = None,
    timeout: float = SOURCE_XML_TIMEOUT_S,
) -> dict[str, Any]:
    """Verify every table's declared supplement filename or repository accession against Europe PMC XML."""
    pmcid = str(data_doc.get("paper_id") or "")
    fetcher = source_fetcher or (lambda pid: fetch_epmc_fulltext_xml(pid, timeout=timeout))
    try:
        xml_bytes = fetcher(pmcid)
    except SourceVerificationUnavailable as exc:
        return {"passed": False, "not_checked": True, "reason": str(exc), "errors": [], "table_results": []}
    except urllib.error.HTTPError as exc:
        err = _classify_epmc_http_error(exc, pmcid)
        if isinstance(err, SourceVerificationUnavailable):
            return {"passed": False, "not_checked": True, "reason": str(err), "errors": [], "table_results": []}
        return {"passed": False, "not_checked": False, "reason": None, "errors": [str(err)], "table_results": []}
    except FileNotFoundError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        return {
            "passed": False,
            "not_checked": True,
            "reason": f"Europe PMC unreachable for {pmcid}: {type(exc).__name__}: {exc}",
            "errors": [],
            "table_results": [],
        }
    except (HostileInputError, DataTableError) as exc:
        return {"passed": False, "not_checked": False, "reason": None, "errors": [str(exc)], "table_results": []}

    try:
        xml_text = _validate_utf8_xml_bytes(xml_bytes, pmcid)
        root = ET.fromstring(xml_text)
        ids = article_ids(xml_bytes)
    except (HostileInputError, ET.ParseError, ValueError) as exc:
        return {
            "passed": False,
            "not_checked": False,
            "reason": None,
            "errors": [f"Europe PMC XML for {pmcid} is invalid: {exc}"],
            "table_results": [],
        }

    errors: list[str] = []
    table_results: list[dict[str, str]] = []
    xml_pmcid = ids.get("pmcid")
    if xml_pmcid != pmcid:
        errors.append(
            f"Europe PMC XML PMCID {xml_pmcid!r} does not match data.yaml paper_id {pmcid!r}"
        )
        return {"passed": False, "not_checked": False, "reason": None, "errors": errors, "table_results": []}

    def _norm_id_token(val: str) -> str:
        s = val.strip().lower()
        return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", s)

    own_ids_norm = {
        _norm_id_token(str(v))
        for v in (pmcid, ids.get("pmcid"), ids.get("pmid"), ids.get("doi"))
        if v
    }

    supp_basenames, repo_chunks = _extract_xml_sources(root)
    for tbl in data_doc.get("tables", []):
        tid = tbl["table_id"]
        src = tbl["source"]
        kind = src.get("kind")
        if kind == "pmc_supplement":
            raw_fn = str(src.get("supplement_filename") or "").strip()
            if (
                not raw_fn
                or "/" in raw_fn
                or "\\" in raw_fn
                or raw_fn in (".", "..")
                or ".." in Path(raw_fn).parts
            ):
                msg = f"table {tid}: supplement_filename {raw_fn!r} must be a plain filename without path components"
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
            elif raw_fn not in supp_basenames:
                msg = (
                    f"table {tid}: supplement_filename {raw_fn!r} not found as an exact xlink:href basename in {pmcid} "
                    "Europe PMC supplementary-material/media XML"
                )
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
            else:
                table_results.append({"table_id": tid, "kind": str(kind), "status": "verified", "detail": raw_fn})
        elif kind == "paper_named_repository":
            raw_acc = str(src.get("accession") or "").strip()
            repo_name = str(src.get("repository") or "").strip()
            repo_norm = repo_name.lower()
            acc_lower = raw_acc.lower()
            acc_no_doi = _norm_id_token(raw_acc)
            if acc_lower in own_ids_norm or acc_no_doi in own_ids_norm:
                msg = (
                    f"table {tid}: accession {raw_acc!r} matches the paper's own identifier "
                    "rather than an external dataset"
                )
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                continue
            repo_pat = _ACCESSION_SHAPE_BY_REPOSITORY.get(repo_norm)
            if repo_pat is None:
                msg = f"table {tid}: unsupported repository {repo_name!r} for source verification"
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                continue
            if not repo_pat.fullmatch(raw_acc):
                msg = (
                    f"table {tid}: accession {raw_acc!r} does not match expected "
                    f"{repo_name} identifier shape"
                )
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
                continue
            candidates = {c for c in (acc_lower, acc_no_doi) if c}
            patterns = [re.compile(r"(?<![a-z0-9])" + re.escape(c) + r"(?![a-z0-9])") for c in candidates]
            if not any(pat.search(chunk) for pat in patterns for chunk in repo_chunks):
                msg = f"table {tid}: accession {raw_acc!r} not found with token boundaries in {pmcid} Europe PMC full text"
                errors.append(msg)
                table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})
            else:
                table_results.append({"table_id": tid, "kind": str(kind), "status": "verified", "detail": raw_acc})
        else:
            msg = f"table {tid}: unsupported source.kind {kind!r} for source verification"
            errors.append(msg)
            table_results.append({"table_id": tid, "kind": str(kind), "status": "failed", "detail": msg})

    return {
        "passed": not errors,
        "not_checked": False,
        "reason": None,
        "errors": errors,
        "table_results": table_results,
    }


AGREEMENT_MIN_CHECKS = 3


def _load_checked_yaml(path: Path, max_bytes: int, schema: dict[str, Any], label: str) -> dict[str, Any]:
    try:
        doc = _safe_load_no_aliases(_read_regular_file_bounded(path, max_bytes, label).decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise DataTableError(f"{label}: failed to parse: {exc}") from exc
    errs = _validate_json_schema(doc, schema)
    if errs:
        raise DataTableError(f"{label}: {'; '.join(errs)}")
    return doc


def _is_finite_number(value: Any) -> bool:
    if value is None:
        return True
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def contributor_agreement(papers_root: Path, *, only_dirs: set[Path] | None = None) -> dict[int, dict[str, Any]]:
    """Count, per data contributor, how other accounts' receipts compare with their tables.

    One check is one (table, receipt by another account) pair. Raises DataTableError on any
    data.yaml or receipt that cannot be read, fails its schema or does not pass `check_data_entry`.
    With `only_dirs`, paper folders not in the set (resolved paths) are not read.
    """
    data_schema = _load_data_schema("data.schema.json")
    repro_schema = _load_data_schema("reproduction.schema.json")
    counts = {"agreed": "agreed", "disagreed": "disagreed", "upstream": "not_comparable", "input_differs": "not_comparable"}
    result: dict[int, dict[str, Any]] = {}
    for data_path in sorted(Path(papers_root).glob("*/*/data.yaml")):
        pdir = data_path.parent
        if only_dirs is not None and pdir.resolve() not in only_dirs:
            continue
        try:
            verdict = check_data_entry(pdir)
            if not verdict["passed"]:
                raise DataTableError(f"{pdir}: data entry does not pass its check: {'; '.join(verdict['errors'])}")
            data_doc = _load_checked_yaml(data_path, MAX_DATA_YAML_BYTES, data_schema, str(data_path))
            receipts = [
                _load_checked_yaml(p, MAX_REPRODUCTION_YAML_BYTES, repro_schema, str(p))
                for p in sorted((pdir / "reproductions").glob("*.yaml"))
            ]
        except DataTableError:
            raise
        except (ValueError, OSError) as exc:
            raise DataTableError(f"{pdir}: {exc}") from exc
        prov = data_doc["provenance"]
        entry = result.setdefault(
            int(prov["contributor_id"]),
            {"login": prov["contributor"], "checked": 0, "agreed": 0, "disagreed": 0, "not_comparable": 0},
        )
        entry["login"] = prov["contributor"]
        for tbl in data_doc["tables"]:
            for _, _, outcome in _table_checks(data_doc, receipts, tbl["table_id"]):
                entry[counts[outcome]] += 1
                entry["checked"] += 1
    return result


def check_data_entry(
    paper_dir: str | Path,
    *,
    repo_root: Path | None = None,
    verify_sources: bool = False,
    source_fetcher: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Validate `data.yaml` and any `reproductions/*.yaml` in a paper directory."""
    pdir = Path(paper_dir)
    errors: list[str] = []
    warnings: list[str] = []
    orphaned_claims: list[dict[str, str]] = []
    reproduction_docs: list[dict[str, Any]] = []

    def _fail_early(err_list: list[str]) -> dict[str, Any]:
        return {
            "passed": False,
            "not_checked": False,
            "reason": None,
            "sources_checked": False,
            "source_checks": [],
            "errors": err_list,
            "warnings": warnings,
            "orphaned_claims": orphaned_claims,
            "verification_status": {},
        }

    data_path = pdir / "data.yaml"
    if not data_path.exists() and not data_path.is_symlink():
        return _fail_early([f"Missing data.yaml in {pdir}"])

    try:
        raw_data = _read_regular_file_bounded(data_path, MAX_DATA_YAML_BYTES, "data.yaml")
    except ValueError as exc:
        return _fail_early([str(exc)])

    try:
        raw_data_text = raw_data.decode("utf-8")
        data_doc = _safe_load_no_aliases(raw_data_text)
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        return _fail_early([f"Failed to parse data.yaml: {exc}"])

    errors.extend(_check_raw_contributor_ids(raw_data_text, "data.yaml"))

    data_schema = _load_data_schema("data.schema.json", repo_root=repo_root)
    schema_errs = _validate_json_schema(data_doc, data_schema)
    errors.extend(f"data.yaml {e}" for e in schema_errs)

    if not isinstance(data_doc, dict) or schema_errs:
        return _fail_early(errors)

    # Paper ID must match folder name
    if data_doc["paper_id"] != pdir.name:
        errors.append(
            f"data.yaml paper_id {data_doc['paper_id']!r} does not match folder name {pdir.name!r}"
        )

    # Check claims.yaml if present (skipped_method_performance_claims & orphaned claim_ids)
    claims_path = pdir / "claims.yaml"
    known_claim_ids: set[str] | None = None
    if claims_path.exists():
        try:
            claims_bytes = _read_regular_file_bounded(claims_path, MAX_CLAIMS_YAML_BYTES, "claims.yaml")
            claims_doc = _safe_load_no_aliases(claims_bytes.decode("utf-8"))
            raw_claims = claims_doc.get("claims") if isinstance(claims_doc, dict) else []
            claims_list = raw_claims if isinstance(raw_claims, list) else []
            known_claim_ids = {
                cid
                for c in claims_list
                if isinstance(c, dict)
                for cid in (c.get("claim_id") if c.get("claim_id") is not None else c.get("id"),)
                if isinstance(cid, str) and cid
            }
            method_perf_count = sum(
                1 for c in claims_list
                if isinstance(c, dict) and c.get("claim_kind") == "method_performance"
            )
            if data_doc["skipped_method_performance_claims"] != method_perf_count:
                errors.append(
                    f"skipped_method_performance_claims={data_doc['skipped_method_performance_claims']} "
                    f"does not match method_performance claims in claims.yaml ({method_perf_count})"
                )
        except (ValueError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
            errors.append(f"Failed to read claims.yaml: {exc}")

    seen_table_ids: set[str] = set()
    total_slice_rows = 0
    for tbl in data_doc["tables"]:
        tid = tbl["table_id"]
        if tid in seen_table_ids:
            errors.append(f"Duplicate table_id {tid!r} in data.yaml")
        seen_table_ids.add(tid)
        total_slice_rows += len(tbl["claim_evidence"]) + len(tbl["top_unclaimed"])

        src = tbl["source"]
        try:
            validate_source_uri(
                src["source_uri"],
                src["kind"],
                src.get("repository"),
                paper_id=data_doc["paper_id"],
            )
        except SourcePolicyError as exc:
            errors.append(f"table {tid}: {exc}")

        if src["kind"] == "pmc_supplement":
            if not src.get("supplement_filename"):
                errors.append(f"table {tid}: pmc_supplement requires supplement_filename")
        elif src["kind"] == "paper_named_repository":
            for req_field in ("repository", "accession", "listed_in_section"):
                if not src.get(req_field):
                    errors.append(f"table {tid}: paper_named_repository requires {req_field}")

        fp = tbl["output_fingerprint"]
        exc_sum = tbl["exclusions_summary"]
        by_reason_sum = sum(exc_sum["by_reason"].values())
        if exc_sum["total_excluded"] != by_reason_sum:
            errors.append(
                f"table {tid}: exclusions_summary.total_excluded ({exc_sum['total_excluded']}) "
                f"!= sum(by_reason) ({by_reason_sum})"
            )
        if fp["total_source_rows"] != fp["emitted_rows"] + exc_sum["total_excluded"]:
            errors.append(
                f"table {tid}: total_source_rows ({fp['total_source_rows']}) "
                f"!= emitted_rows ({fp['emitted_rows']}) + total_excluded ({exc_sum['total_excluded']})"
            )

        if not _is_finite_number(fp["mapping_rate"]):
            errors.append(
                f"table {tid}: output_fingerprint.mapping_rate {str(fp['mapping_rate'])[:40]!r} is not a finite number"
            )
        elif fp["mapping_rate"] < 0.50:
            if not tbl.get("low_mapping_reason"):
                errors.append(
                    f"table {tid}: mapping_rate {fp['mapping_rate']} < 0.50 requires low_mapping_reason"
                )
        elif fp["mapping_rate"] < 0.80:
            warnings.append(f"MARK table {tid}: mapping_rate {fp['mapping_rate']} < 0.80")

        for section in ("claim_evidence", "top_unclaimed"):
            for row in tbl[section]:
                for key in ("effect_value", "se", "p_value", "p_adjust"):
                    if not _is_finite_number(row.get(key)):
                        errors.append(
                            f"table {tid}: {section} {key} {str(row.get(key))[:40]!r} is not a finite number"
                        )

        ce_hash = canonical_json_sha256(tbl["claim_evidence"])
        if fp["claim_evidence_sha256"] != ce_hash:
            errors.append(
                f"table {tid}: claim_evidence_sha256 mismatch (recorded {fp['claim_evidence_sha256']}, "
                f"computed {ce_hash})"
            )
        tu_hash = canonical_json_sha256(tbl["top_unclaimed"])
        if fp["top_unclaimed_sha256"] != tu_hash:
            errors.append(
                f"table {tid}: top_unclaimed_sha256 mismatch (recorded {fp['top_unclaimed_sha256']}, "
                f"computed {tu_hash})"
            )

        if known_claim_ids is not None:
            for ce in tbl["claim_evidence"]:
                cid = ce["claim_id"]
                if cid not in known_claim_ids:
                    orphaned_claims.append({
                        "table_id": tid,
                        "claim_id": cid,
                        "status": "orphaned",
                    })
                    warnings.append(f"ORPHANED table {tid}: claim_id {cid!r} not found in claims.yaml")

    if total_slice_rows > MAX_TOTAL_SLICE_ROWS_PER_PAPER:
        errors.append(
            f"data.yaml has {total_slice_rows} total claim_evidence + top_unclaimed rows, "
            f"exceeding paper cap of {MAX_TOTAL_SLICE_ROWS_PER_PAPER}"
        )

    # Validate reproductions/*.yaml
    repro_dir = pdir / "reproductions"
    if repro_dir.exists() or repro_dir.is_symlink():
        if repro_dir.is_symlink() or not repro_dir.is_dir():
            errors.append("reproductions must be a regular directory")
        else:
            repro_schema = _load_data_schema("reproduction.schema.json", repo_root=repo_root)
            orig_login = data_doc["provenance"]["contributor"].strip().lower()
            orig_uid = data_doc["provenance"]["contributor_id"]
            seen_logins: set[str] = set()
            seen_uids: set[int] = set()
            entries = sorted(repro_dir.iterdir())
            non_regular_entries: set[Path] = set()
            for rpath in entries:
                if rpath.is_symlink() or not rpath.is_file():
                    errors.append(
                        f"reproductions/{rpath.name}: must be a regular file (symlinks and directories are refused)"
                    )
                    non_regular_entries.add(rpath)
            yaml_entries = [p for p in entries if p not in non_regular_entries and p.name.endswith(".yaml")]
            if len(yaml_entries) > MAX_REPRODUCTION_FILES:
                errors.append(
                    f"reproductions/ has {len(yaml_entries)} files, exceeding cap of {MAX_REPRODUCTION_FILES}"
                )

            for rpath in entries:
                if rpath in non_regular_entries:
                    continue
                if not rpath.name.endswith(".yaml"):
                    errors.append(f"reproductions/{rpath.name}: only .yaml files are permitted")
                    continue
                stem = rpath.stem
                if stem != stem.lower() or not _LOGIN_LOWER_RE.fullmatch(stem):
                    errors.append(
                        f"reproductions/{rpath.name}: filename must be lowercase GitHub login"
                    )
                if stem.lower() in seen_logins:
                    errors.append(f"reproductions/{rpath.name}: duplicate reproducer login {stem.lower()!r}")
                seen_logins.add(stem.lower())

                try:
                    rbytes = _read_regular_file_bounded(
                        rpath, MAX_REPRODUCTION_YAML_BYTES, f"reproductions/{rpath.name}"
                    )
                except ValueError as exc:
                    errors.append(str(exc))
                    continue

                try:
                    rtext = rbytes.decode("utf-8")
                    rdoc = _safe_load_no_aliases(rtext)
                except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
                    errors.append(f"reproductions/{rpath.name}: failed to parse YAML: {exc}")
                    continue

                errors.extend(_check_raw_contributor_ids(rtext, f"reproductions/{rpath.name}"))

                r_errs = _validate_json_schema(rdoc, repro_schema)
                if r_errs:
                    errors.extend(f"reproductions/{rpath.name} {e}" for e in r_errs)
                    continue

                if rdoc["paper_id"] != pdir.name:
                    errors.append(
                        f"reproductions/{rpath.name}: paper_id {rdoc['paper_id']!r} != {pdir.name!r}"
                    )
                rlogin = rdoc["provenance"]["contributor"].strip().lower()
                if rlogin != stem:
                    errors.append(
                        f"reproductions/{rpath.name}: provenance.contributor {rlogin!r} != filename {stem!r}"
                    )
                if rlogin == orig_login:
                    errors.append(
                        f"reproductions/{rpath.name}: self-reproduction by {rlogin!r} is forbidden"
                    )
                ruid = rdoc["provenance"]["contributor_id"]
                if int(orig_uid) == int(ruid):
                    errors.append(
                        f"reproductions/{rpath.name}: self-reproduction by contributor_id {ruid} is forbidden"
                    )
                if int(ruid) in seen_uids:
                    errors.append(
                        f"reproductions/{rpath.name}: duplicate contributor_id {ruid}"
                    )
                seen_uids.add(int(ruid))
                receipt_table_ids: set[str] = set()
                for rtbl in rdoc["tables"]:
                    if rtbl["table_id"] not in seen_table_ids:
                        errors.append(
                            f"reproductions/{rpath.name}: unknown table_id {rtbl['table_id']!r}"
                        )
                    if rtbl["table_id"] in receipt_table_ids:
                        errors.append(
                            f"reproductions/{rpath.name}: table_id {rtbl['table_id']!r} listed more than once"
                        )
                    receipt_table_ids.add(rtbl["table_id"])
                reproduction_docs.append(rdoc)

    verification_status = compute_verification_status(data_doc, reproduction_docs)
    not_checked = False
    reason: str | None = None
    sources_checked = False
    source_checks: list[dict[str, str]] = []
    if verify_sources and not errors:
        src_res = verify_data_sources(data_doc, source_fetcher=source_fetcher)
        if src_res["not_checked"]:
            not_checked = True
            reason = src_res["reason"]
        else:
            sources_checked = True
            source_checks = src_res.get("table_results", [])
            errors.extend(src_res["errors"])

    return {
        "passed": (not errors) and (not not_checked),
        "not_checked": not_checked,
        "reason": reason,
        "sources_checked": sources_checked,
        "source_checks": source_checks,
        "errors": errors,
        "warnings": warnings,
        "orphaned_claims": orphaned_claims,
        "verification_status": verification_status,
    }


def _validate_reproduction_target(pdir: Path, login_lower: str) -> Path:
    """Validate reproductions/ dir, symlink safety, case collisions, and MAX_REPRODUCTION_FILES cap."""
    repro_dir = pdir / "reproductions"
    if repro_dir.is_symlink() or (repro_dir.exists() and not repro_dir.is_dir()):
        raise DataTableError("reproductions must be a regular directory")
    out_path = repro_dir / f"{login_lower}.yaml"
    if out_path.is_symlink():
        raise DataTableError(f"reproductions/{out_path.name} is a symlink; refused")
    if repro_dir.is_dir():
        entries = sorted(repro_dir.iterdir())
        if out_path.exists() and not out_path.is_file():
            raise DataTableError(f"reproductions/{out_path.name} is not a regular file; refused")
        yaml_entries = [p for p in entries if p.is_file() and not p.is_symlink() and p.name.endswith(".yaml")]
        if any(p.name.lower() == out_path.name and p != out_path for p in yaml_entries):
            raise DataTableError(f"reproductions/ already contains a case-colliding receipt for {login_lower!r}")
        if not out_path.exists() and len(yaml_entries) >= MAX_REPRODUCTION_FILES:
            raise DataTableError(
                f"reproductions/ already has {len(yaml_entries)} files, reaching cap of {MAX_REPRODUCTION_FILES}"
            )
    return out_path


def reproduce_data_entry(
    paper_dir: str | Path,
    *,
    contributor: str,
    contributor_id: int,
    agent: str = "a4b-cli",
    model: str = "unknown",
    table_files: dict[str, str | Path] | None = None,
    fetch_remote: bool = False,
    feature_map: dict[str, str] | Callable[[str], tuple[str, str] | None] | None = None,
    repo_root: Path | None = None,
    write_receipt: bool = True,
    reproduced_at: str | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Re-run declarative ingest for every table in `paper_dir/data.yaml` and write a reproduction receipt."""
    pdir = Path(paper_dir)
    login_lower = contributor.strip().lower()
    if not _LOGIN_LOWER_RE.fullmatch(login_lower):
        raise DataTableError(f"Invalid GitHub login: {contributor!r}")
    if isinstance(contributor_id, bool) or not isinstance(contributor_id, int) or contributor_id < 1:
        raise DataTableError(f"contributor_id must be a positive integer GitHub user ID, got {contributor_id!r}")

    data_path = pdir / "data.yaml"
    try:
        raw_data_text = _read_regular_file_bounded(data_path, MAX_DATA_YAML_BYTES, "data.yaml").decode("utf-8")
        raw_id_errs = _check_raw_contributor_ids(raw_data_text, "data.yaml")
        if raw_id_errs:
            raise DataTableError(raw_id_errs[0])
        data_doc = _safe_load_no_aliases(raw_data_text)
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise DataTableError(f"Failed to parse data.yaml: {exc}") from exc
    orig_login = str(data_doc["provenance"]["contributor"]).strip().lower()
    if login_lower == orig_login:
        raise DataTableError(f"Contributor {login_lower!r} cannot reproduce their own data.yaml")
    orig_uid = data_doc["provenance"].get("contributor_id")
    if orig_uid is None or isinstance(orig_uid, bool) or not isinstance(orig_uid, int) or orig_uid < 1:
        raise DataTableError("data.yaml provenance.contributor_id is missing or invalid")
    if int(orig_uid) == int(contributor_id):
        raise DataTableError(f"Contributor ID {contributor_id} cannot reproduce their own data.yaml")

    if write_receipt:
        _validate_reproduction_target(pdir, login_lower)

    files_map = {k: Path(v) for k, v in (table_files or {}).items()}
    receipt_tables: list[dict[str, Any]] = []

    for tbl in data_doc["tables"]:
        tid = tbl["table_id"]
        exp_in = tbl["input"]["sha256"]
        exp_out = tbl["output_fingerprint"]["sha256"]
        exp_ce = tbl["output_fingerprint"]["claim_evidence_sha256"]
        exp_tu = tbl["output_fingerprint"]["top_unclaimed_sha256"]

        local_path = files_map.get(tid)
        tmp_bytes_path: Path | None = None
        if local_path is None:
            if not fetch_remote:
                receipt_tables.append({
                    "table_id": tid,
                    "upstream_status": "upstream_file_unavailable",
                    "status": "upstream_file_unavailable",
                    "fetch_error": "no local table file provided and fetch_remote=False",
                    "input_sha256": None,
                    "output_sha256": None,
                    "claim_evidence_sha256": None,
                    "top_unclaimed_sha256": None,
                })
                continue
            try:
                src = tbl["source"]
                if src["kind"] == "pmc_supplement" and src.get("archive_member") is None:
                    fetched = read_supplement_member(
                        fetch_epmc_supplement_zip(data_doc["paper_id"]), src["supplement_filename"]
                    )
                else:
                    fetched = fetch_allowlisted_source(
                        src["source_uri"],
                        src["kind"],
                        src.get("repository"),
                        paper_id=data_doc.get("paper_id"),
                    )
            except (urllib.error.URLError, OSError, DataTableError) as exc:
                receipt_tables.append({
                    "table_id": tid,
                    "upstream_status": "upstream_file_unavailable",
                    "status": "upstream_file_unavailable",
                    "fetch_error": f"{type(exc).__name__}: {exc}"[:512],
                    "input_sha256": None,
                    "output_sha256": None,
                    "claim_evidence_sha256": None,
                    "top_unclaimed_sha256": None,
                })
                continue
            suffix = Path(src.get("supplement_filename") or urlparse(src["source_uri"]).path).suffix or ".tsv"
            tf = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
            tf.write(fetched)
            tf.close()
            local_path = Path(tf.name)
            tmp_bytes_path = local_path

        try:
            raw_bytes = read_regular_file(local_path)
            got_in = _sha256_bytes(raw_bytes)
            if got_in != exp_in:
                receipt_tables.append({
                    "table_id": tid,
                    "upstream_status": "upstream_file_changed",
                    "status": "upstream_file_changed",
                    "input_sha256": got_in,
                    "output_sha256": None,
                    "claim_evidence_sha256": None,
                    "top_unclaimed_sha256": None,
                })
                continue

            recomputed = ingest_table(
                tbl,
                local_path,
                claim_evidence=tbl["claim_evidence"],
                feature_map=feature_map,
                repo_root=repo_root,
            )
            got_out = recomputed["output_fingerprint"]["sha256"]
            got_ce = recomputed["output_fingerprint"]["claim_evidence_sha256"]
            got_tu = recomputed["output_fingerprint"]["top_unclaimed_sha256"]
            matched = (got_out == exp_out and got_ce == exp_ce and got_tu == exp_tu)
            receipt_tables.append({
                "table_id": tid,
                "upstream_status": "matched",
                "status": "match" if matched else "mismatch",
                "holder_proof": holder_proof(raw_bytes, contributor_id),
                "input_sha256": got_in,
                "output_sha256": got_out,
                "claim_evidence_sha256": got_ce,
                "top_unclaimed_sha256": got_tu,
            })
        finally:
            if tmp_bytes_path is not None and tmp_bytes_path.exists():
                tmp_bytes_path.unlink()

    ts = reproduced_at or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    provenance: dict[str, Any] = {
        "contributor": login_lower,
        "contributor_id": int(contributor_id),
        "agent": agent,
        "model": model,
        "reproduced_at": ts,
    }

    receipt: dict[str, Any] = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": data_doc["paper_id"],
        "a4b_version": data_doc["a4b_version"],
        "registry_version": data_doc["registry_version"],
        "provenance": provenance,
        "tables": receipt_tables,
    }

    out_path: Path | None = None
    if write_receipt:
        out_path = _validate_reproduction_target(pdir, login_lower)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = yaml.safe_dump(receipt, sort_keys=False).encode("utf-8")
        if len(serialized) > MAX_REPRODUCTION_YAML_BYTES:
            raise DataTableError(
                f"Reproduction receipt is {len(serialized)} bytes, exceeding cap of {MAX_REPRODUCTION_YAML_BYTES}"
            )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=out_path.parent,
                prefix=f".{login_lower}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(serialized)
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, out_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    return receipt, out_path


def epmc_supplement_uri(pmcid: str) -> str:
    return f"{EPMC_REST_BASE}/{pmcid}/supplementaryFiles"


PMC_MIRROR_BASE = "https://pmc-oa-opendata.s3.amazonaws.com"


def source_uri_is_gate_citable(source_uri: str, pmcid: str, supplement_filename: str | None) -> bool:
    if source_uri == epmc_supplement_uri(pmcid):
        return True
    if not supplement_filename:
        return False
    mirror = re.escape(f"{PMC_MIRROR_BASE}/{pmcid}.") + "[1-9][0-9]*/" + re.escape(supplement_filename)
    return re.fullmatch(mirror, source_uri, re.ASCII) is not None


class _DeadlineRawSocket(io.RawIOBase):
    """Raw socket reader that enforces a total monotonic wall-clock deadline across every recv call."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP response exceeded total deadline")
        self._sock.settimeout(remaining)
        return int(self._raw.readinto(b))

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineSocketProxy:
    """Proxy passed to ``http.client.HTTPResponse`` so ``makefile('rb')`` returns a deadline-bound reader."""

    def __init__(self, sock: Any, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def makefile(self, mode: str = "rb") -> io.BufferedReader:
        return io.BufferedReader(_DeadlineRawSocket(self._sock, self._deadline))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


def _make_deadline_handlers(deadline: float) -> tuple[urllib.request.HTTPHandler, urllib.request.HTTPSHandler]:
    """Build urllib HTTP/HTTPS handlers enforcing ``deadline`` across connect, headers, and body."""

    class _DeadlineHTTPResponse(http.client.HTTPResponse):
        def __init__(self, sock: Any, *args: Any, **kwargs: Any) -> None:
            super().__init__(_DeadlineSocketProxy(sock, deadline), *args, **kwargs)  # type: ignore[arg-type]

    class _DeadlineHTTPConnection(http.client.HTTPConnection):
        response_class = _DeadlineHTTPResponse

        def connect(self) -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTP connect exceeded total deadline")
            self.timeout = remaining
            super().connect()

    class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
        response_class = _DeadlineHTTPResponse

        def connect(self) -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("HTTPS connect exceeded total deadline")
            self.timeout = remaining
            super().connect()

    class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
        handler_order = 400

        def do_open(self, http_class: Any, req: urllib.request.Request, **http_conn_args: Any) -> Any:
            return super().do_open(_DeadlineHTTPConnection, req, **http_conn_args)

    class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
        handler_order = 400

        def do_open(self, http_class: Any, req: urllib.request.Request, **http_conn_args: Any) -> Any:
            return super().do_open(_DeadlineHTTPSConnection, req, **http_conn_args)

    return _DeadlineHTTPHandler(), _DeadlineHTTPSHandler()


def fetch_epmc_supplement_zip(
    pmcid: str,
    *,
    timeout: float = SUPPLEMENT_TIMEOUT_S,
    max_bytes: int = MAX_SUPPLEMENT_ZIP_BYTES,
) -> bytes:
    """Fetch the Europe PMC supplementary-files package for `pmcid`: fixed host, no redirects, byte cap.

    Each attempt has its own deadline. A timeout or connection error is retried once; an HTTP error status is not."""
    if not isinstance(pmcid, str) or not re.fullmatch(r"PMC[0-9]{1,12}", pmcid):
        raise DataTableError(f"Invalid PMCID for supplement fetch: {pmcid!r}")
    req = urllib.request.Request(epmc_supplement_uri(pmcid), headers={"User-Agent": USER_AGENT})
    for attempt in (1, 2):
        deadline = time.monotonic() + timeout
        attempt_opener = urllib.request.build_opener(_NoRedirect(), *_make_deadline_handlers(deadline))
        try:
            with attempt_opener.open(req, timeout=timeout) as resp:
                return _stream_read_bounded(
                    resp, max_bytes, f"Europe PMC supplement package for {pmcid}", deadline=deadline
                )
        except urllib.error.HTTPError as exc:
            raise _classify_epmc_http_error(exc, pmcid, "supplementaryFiles") from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            if attempt == 2:
                raise SourceVerificationUnavailable(
                    f"Europe PMC unreachable for {pmcid}: {type(exc).__name__}: {exc}"
                ) from exc


def _is_plain_filename(name: Any) -> bool:
    return (
        isinstance(name, str)
        and 0 < len(name) <= 255
        and "/" not in name
        and "\\" not in name
        and name not in (".", "..")
        and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name)
    )


def read_supplement_member(zip_bytes: bytes, name: str) -> bytes:
    """Return the bytes of the single member named exactly `name`, refusing zip bombs and hostile member names."""
    if not _is_plain_filename(name):
        raise DataTableError(f"supplement_filename {name!r} must be a plain filename")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise HostileInputError(f"Corrupt supplement package: {exc}") from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_SUPPLEMENT_MEMBERS:
            raise HostileInputError(
                f"Supplement package has {len(infos)} members, exceeding cap of {MAX_SUPPLEMENT_MEMBERS}"
            )
        if sum(i.file_size for i in infos) > MAX_SUPPLEMENT_TOTAL_BYTES:
            raise HostileInputError(
                f"Supplement package declares more than {MAX_SUPPLEMENT_TOTAL_BYTES} uncompressed bytes"
            )
        for info in infos:
            _check_zip_member_name(info.filename)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise HostileInputError(f"Supplement package contains symlink member: {info.filename!r}")
        matches = [i for i in infos if i.filename == name]
        if len(matches) != 1 or matches[0].is_dir():
            raise DataTableError(f"Supplement package has {len(matches)} file members named {name!r}")
        info = matches[0]
        if info.file_size > MAX_SUPPLEMENT_MEMBER_BYTES:
            raise HostileInputError(f"Supplement member {name!r} exceeds cap of {MAX_SUPPLEMENT_MEMBER_BYTES} bytes")
        try:
            with zf.open(info, "r") as fp:
                return _stream_read_bounded(fp, MAX_SUPPLEMENT_MEMBER_BYTES, f"Supplement member {name!r}")
        except (RuntimeError, NotImplementedError, zipfile.BadZipFile) as exc:
            raise HostileInputError(f"Supplement member {name!r} cannot be read: {exc}") from exc


def _close_or_both_none(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return math.isclose(a, b, rel_tol=RECOMPUTE_REL_TOL, abs_tol=0.0)


def _claim_row_problems(tid: str, claim_rows: list[dict[str, Any]], emitted: list[dict[str, Any]]) -> list[str]:
    by_key = {(r["feature_id"], r["source_row_index"]): r for r in emitted}
    problems: list[str] = []
    for ce in claim_rows:
        where = f"table {tid} claim_evidence {ce['claim_id']} row {ce['source_row_index']}"
        row = by_key.get((ce["feature_id"], ce["source_row_index"]))
        if row is None:
            problems.append(f"{where}: feature {ce['feature_id']} is not in the authors' table at that row")
            continue
        if ce["feature_label"] != row["feature_label"] or ce["effect_metric"] != row["effect_metric"]:
            problems.append(f"{where}: feature label or effect metric differs from the authors' table")
        for key in ("effect_value", "se", "p_value", "p_adjust"):
            if not _close_or_both_none(ce[key], row[key]):
                problems.append(f"{where}: {key} {ce[key]!r} differs from the authors' table value {row[key]!r}")
    return problems


def recompute_data_dir(
    paper_dir: str | Path,
    holder_id: int,
    *,
    fetcher: Callable[[str], bytes] | None = None,
    feature_map: dict[str, str] | Callable[[str], tuple[str, str] | None] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Recompute every table of `paper_dir/data.yaml` from the Europe PMC copy of the authors' file.

    Returns {"status": "ok" | "fail" | "flag" | "not_checked", "reasons": [...], "paper_id", "tables": [...]}.
    Each table entry carries the recomputed hashes and the holder proof for `holder_id`."""
    out: dict[str, Any] = {"status": "fail", "reasons": [], "paper_id": None, "tables": []}

    def _end(status: str, *reasons: str) -> dict[str, Any]:
        out["status"] = status
        out["reasons"] = list(reasons)
        return out

    try:
        raw = _read_regular_file_bounded(Path(paper_dir) / "data.yaml", MAX_DATA_YAML_BYTES, "data.yaml")
        doc = _safe_load_no_aliases(raw.decode("utf-8"))
    except (ValueError, OSError, yaml.YAMLError, RecursionError) as exc:
        return _end("fail", f"data.yaml cannot be read: {type(exc).__name__}")
    schema_errs = _validate_json_schema(doc, _load_data_schema("data.schema.json", repo_root=repo_root))
    if schema_errs:
        return _end("fail", f"data.yaml does not match the schema: {schema_errs[0]}")
    out["paper_id"] = doc["paper_id"]

    unsupported = [
        t["table_id"] for t in doc["tables"]
        if t["source"]["kind"] != "pmc_supplement" or t["source"].get("archive_member") is not None
    ]
    if unsupported:
        return _end(
            "flag",
            "recompute_data_dir only supports plain Europe PMC supplementary files "
            f"(not repositories or archive members): {', '.join(unsupported)}",
        )

    wrong_uri = [
        t["table_id"] for t in doc["tables"]
        if not source_uri_is_gate_citable(t["source"]["source_uri"], doc["paper_id"], t["source"].get("supplement_filename"))
    ]
    if wrong_uri:
        return _end(
            "fail",
            f"source_uri must be {epmc_supplement_uri(doc['paper_id'])} or "
            f"{PMC_MIRROR_BASE}/{doc['paper_id']}.<version>/<supplement_filename> "
            f"for every recomputed table: {', '.join(wrong_uri)}",
        )

    fetch = fetcher or fetch_epmc_supplement_zip
    try:
        package = fetch(doc["paper_id"])
    except SourceVerificationUnavailable:
        return _end("not_checked", "Europe PMC supplementary files could not be fetched (network, HTTP 429/5xx or redirect)")
    except (DataTableError, urllib.error.URLError, OSError) as exc:
        return _end("fail", f"Europe PMC supplementary files were refused: {type(exc).__name__}")

    registry_indexes: dict[str, dict[str, tuple[str, str]]] = {}

    def _feature_map_for(taxon: str) -> Any:
        if feature_map is not None:
            return feature_map
        if taxon not in registry_indexes:
            registry_indexes[taxon] = _build_registry_feature_index(taxon, repo_root=repo_root)
        index = registry_indexes[taxon]
        return lambda symbol: index.get(symbol.lower())

    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="a4b_recompute_") as td:
        for tbl in doc["tables"]:
            tid = tbl["table_id"]
            name = tbl["source"]["supplement_filename"]
            try:
                member = read_supplement_member(package, name)
            except DataTableError as exc:
                problems.append(f"table {tid}: {exc}")
                continue
            file_sha = _sha256_bytes(member)
            if file_sha != tbl["input"]["sha256"] or len(member) != tbl["input"]["bytes"]:
                problems.append(f"table {tid}: the authors' file does not match the declared input hash")
                continue
            path = Path(td) / name
            path.write_bytes(member)
            emitted: list[dict[str, Any]] = []
            try:
                rec = ingest_table(
                    tbl, path, claim_evidence=tbl["claim_evidence"],
                    feature_map=_feature_map_for(tbl["taxon"]), repo_root=repo_root, emitted_out=emitted,
                )
            except DataTableError as exc:
                problems.append(f"table {tid}: recomputation failed: {str(exc)[:200]}")
                continue
            path.unlink()
            for section in ("input", "output_fingerprint", "exclusions_summary"):
                if rec[section] != tbl[section]:
                    problems.append(f"table {tid}: recomputed {section} differs from the declared one")
            problems.extend(_claim_row_problems(tid, tbl["claim_evidence"], emitted))
            fp = rec["output_fingerprint"]
            out["tables"].append({
                "table_id": tid,
                "input_sha256": rec["input"]["sha256"],
                "output_sha256": fp["sha256"],
                "claim_evidence_sha256": fp["claim_evidence_sha256"],
                "top_unclaimed_sha256": fp["top_unclaimed_sha256"],
                "holder_proof": holder_proof(member, holder_id),
            })
    if problems:
        return _end("fail", *problems[:20])
    return _end("ok")


def stage1_claim_evidence_for_dirs(
    paper_dirs: list[Path] | tuple[Path, ...] | set[Path],
    *,
    repo_root: Path | None = None,
    excluded_out: list[dict[str, str]] | None = None,
    claim_statuses: Mapping[str, str] | None = None,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Collect validated Stage-1 `data.yaml` claim_evidence rows keyed by `(paper_id, qualified_claim_id)`.

    Only folders whose `data.yaml` passes `check_data_entry` are read; invalid entries are excluded (and
    recorded in `excluded_out` when given) rather than silently accepted. When `claim_statuses` is provided,
    claim-level `"disputed"` status (e.g., from `reviews/*.yaml`) is propagated onto the emitted record while
    preserving the table's Stage-1 receipt status in `stage1_verification_status`.
    """
    evidence: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for raw_dir in sorted({Path(d) for d in paper_dirs}, key=lambda p: str(p)):
        data_path = raw_dir / "data.yaml"
        if not data_path.exists() and not data_path.is_symlink():
            continue
        verdict = check_data_entry(raw_dir, repo_root=repo_root)
        if not verdict["passed"]:
            if excluded_out is not None:
                excluded_out.append({
                    "paper_id": raw_dir.name,
                    "folder": str(raw_dir),
                    "reason": "; ".join(verdict["errors"]),
                })
            continue
        raw_bytes = _read_regular_file_bounded(data_path, MAX_DATA_YAML_BYTES, "data.yaml")
        data_doc = _safe_load_no_aliases(raw_bytes.decode("utf-8"))
        paper_id = str(data_doc["paper_id"])
        statuses = verdict.get("verification_status") or {}
        for tbl in data_doc.get("tables") or ():
            tid = str(tbl["table_id"])
            tstatus = str((statuses.get(tid) or {}).get("status") or "not_yet_reproduced")
            for ce in tbl.get("claim_evidence") or ():
                raw_cid = str(ce["claim_id"])
                cid = qualified_id(paper_id, raw_cid)
                claim_vstat = (
                    claim_statuses.get(cid, claim_statuses.get(raw_cid))
                    if claim_statuses is not None
                    else None
                )
                effective_vstat = "disputed" if claim_vstat == "disputed" else tstatus
                rec: dict[str, Any] = {
                    "source": "stage1_data_table",
                    "paper_id": paper_id,
                    "claim_id": cid,
                    "table_id": tid,
                    "stage1_verification_status": tstatus,
                    "verification_status": effective_vstat,
                    "direction_agreement": str(ce["direction_agreement"]),
                    "link_type": ce.get("link_type"),
                    "variable_match": ce.get("variable_match"),
                    "context_match": ce.get("context_match"),
                    "modality_match": ce.get("modality_match"),
                    "effect_metric": ce.get("effect_metric"),
                    "effect_value": ce.get("effect_value"),
                    "p_value": ce.get("p_value"),
                    "p_adjust": ce.get("p_adjust"),
                }
                if claim_vstat is not None:
                    rec["claim_verification_status"] = claim_vstat
                evidence.setdefault((paper_id, cid), []).append(rec)
    return evidence
