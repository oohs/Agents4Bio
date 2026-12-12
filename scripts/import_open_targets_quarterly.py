#!/usr/bin/env python3
"""Repeatable quarterly Open Targets release importer with ChEMBL-to-ChEBI mapping and layered views."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from a4b._sqlite import sqlite3  # noqa: F401, E402  (must precede pyarrow)
from a4b._common import LAYERS  # noqa: E402
from a4b.ot_quarterly import (  # noqa: E402
    import_open_targets_quarterly,
    verify_quarterly_release_root,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-root", type=Path, required=True, help="Output root for releases/, current/, and contributed/")
    ap.add_argument("--release", default=None, help="Quarterly release version (e.g. 2026-03, 2026.06, 26.09)")
    ap.add_argument("--manifest", type=Path, default=None, help="Bulk JSON or YAML manifest listing disease raw slices")
    ap.add_argument("--raw-dirs", nargs="*", type=Path, default=None, help="One or more raw Open Targets slice directories")
    ap.add_argument("--contributed", nargs="*", type=Path, default=None, help="Contributed assertions Parquet files")
    ap.add_argument("--combine", nargs="+", choices=LAYERS, default=None, help="Optional layers to combine into edges_combined.sqlite")
    ap.add_argument("--exclude-sources", nargs="*", default=None, help="Disallowed sources to exclude and record")
    ap.add_argument("--chembl-crosswalk", type=Path, default=None, help="Optional ChEMBL->ChEBI crosswalk TSV/JSON")
    ap.add_argument("--force", action="store_true", help="Replace an existing release snapshot if inputs changed")
    ap.add_argument("--verify", action="store_true", help="Verify an existing quarterly release root without modifying it")
    ap.add_argument("--json", action="store_true", help="Print JSON summary")
    args = ap.parse_args(argv)

    try:
        if args.verify:
            summary = verify_quarterly_release_root(args.out_root)
        else:
            summary = import_open_targets_quarterly(
                out_root=args.out_root,
                release=args.release,
                raw_dirs=args.raw_dirs,
                manifest_path=args.manifest,
                contributed=args.contributed,
                combine=args.combine,
                disallowed_sources=args.exclude_sources,
                chembl_to_chebi=args.chembl_crosswalk,
                force=args.force,
            )
    except (ValueError, FileNotFoundError, FileExistsError, TypeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2))
    elif args.verify:
        print(f"Verified quarterly root {summary['out_root']}: current={summary['current_release']}, releases={summary['releases']}")
    else:
        print(
            f"Quarterly Open Targets {summary['release']} ({summary['status']}): "
            f"{len(summary['diseases'])} disease(s), {summary['n_assertions_imported']} imported assertions, "
            f"{summary['n_assertions_contributed']} contributed, "
            f"{summary['drugs_mapped_to_chebi']}/{summary['drugs_total']} drugs mapped to ChEBI"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
