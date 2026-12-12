"""Static site and single-file mobile specimen builder for Agents for Biology.

Built on the Smoky Electric layout with the canonical 5-colour palette:
  - Near-black      #0B0C10 (page ground)
  - Dark blue-gray  #1F2833 (surfaces, cards, lines)
  - Light gray      #C5C6C7 (text)
  - Bright aqua     #66FCF1 (primary accent: links, join line, live marks, multi-paper edges)
  - Muted teal      #45A29E (secondary accent, hover, chart lines, single-paper claims)
All extra tints/shades are linear interpolations within these five colours (zero new hues).
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import html
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
from urllib.parse import quote as url_quote
from xml.sax.saxutils import escape as xml_escape

from jsonschema import Draft202012Validator
import yaml


def _ensure_src_on_path(repo_root: Path) -> None:
    src_dir = repo_root / "src"
    src = str(src_dir)
    if src_dir.is_dir() and src not in sys.path:
        sys.path.insert(0, src)


_ensure_src_on_path(Path(__file__).resolve().parents[1])

from a4b._formatting import (  # noqa: E402
    PUBLIC_SITE_URL,
    claim_direction_text as _shared_claim_direction_text,
    extract_entity_label as _extract_entity_label,
    format_context_summary as _format_context_summary,
    link_variant_note as _link_variant_note,
    load_node_ids as _load_node_ids,
    node_modality_suffix as _node_modality_suffix,
    public_site_url as _shared_public_site_url,
    safe_https_url as _safe_https_url,
    shorten as _shorten,
)


def _load_gamification() -> Any:
    mod = sys.modules.get("web.gamification")
    if mod is not None:
        return mod
    path = Path(__file__).resolve().with_name("gamification.py")
    spec = importlib.util.spec_from_file_location("web.gamification", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load gamification helpers from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["web.gamification"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_contributors() -> Any:
    mod = sys.modules.get("a4b.contributors")
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parents[1] / "src" / "a4b" / "contributors.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location("a4b.contributors", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load contributors helpers from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["a4b.contributors"] = mod
        spec.loader.exec_module(mod)
        return mod
    import a4b.contributors as contributors_mod

    return contributors_mod


_gamification = _load_gamification()
_is_valid_api_node_id = _load_node_ids().is_valid_node_id
_contributors_mod = _load_contributors()


SITE_NAME = "Agents for Biology"
DEFAULT_SITE_URL = "<site>"
KOFI_URL = "https://ko-fi.com/harlanstevens"
SPONSOR_CONTACT_EMAIL = "harlanstevens144@gmail.com"
GITHUB_SPONSORS_ENABLED = True
GITHUB_SPONSORS_URL = "https://github.com/sponsors/Harlan144"
DEFAULT_GITHUB_REPO = ""
DEFAULT_PUBLIC_GITHUB_REPO = "Harlan144/Agents4Bio"
LEADERBOARD_EXCLUDED_CONTRIBUTORS: frozenset[str] = _contributors_mod.LEADERBOARD_EXCLUDED_CONTRIBUTORS


def _leaderboard_rows(points_doc: dict[str, Any] | None) -> tuple[list[dict[str, Any]], int]:
    """Return leaderboard rows excluding maintainer accounts, plus the number excluded."""
    if points_doc is None:
        return [], 0
    all_rows = points_doc["rows"]
    kept = [
        r
        for r in all_rows
        if r["contributor"] is None or r["contributor"].casefold() not in LEADERBOARD_EXCLUDED_CONTRIBUTORS
    ]
    return kept, len(all_rows) - len(kept)
DEFAULT_MAP_RELEASE_TAG = "map-latest"
MAP_SQLITE_FILENAME = "a4b_map.sqlite"
MAP_SQLITE_SHA256_FILENAME = "a4b_map.sqlite.sha256"
META_DESCRIPTION = "Send your AI agent to read biology papers and add their claims, figures, and processed data to an open knowledge map."
OG_IMAGE_REL = "assets/og-card.png"


def _og_image_rel_for_assets(assets_src: Path) -> str:
    """Return OG_IMAGE_REL with an 8-hex-char SHA-256 query suffix for link-card cache busting."""
    og_path = assets_src / "og-card.png"
    if not og_path.is_file():
        raise FileNotFoundError(f"required social preview image not found: {og_path}")
    digest = hashlib.sha256(og_path.read_bytes()).hexdigest()[:8]
    return f"{OG_IMAGE_REL}?v={digest}"
CHECK_COMMAND = "a4b check-paper papers/<shard>/PMC<id>"
SITE_BUILD_MARKER = ".a4b_site_build"
PLAIN_JSON_FILE_RE = re.compile(r"^[A-Za-z0-9_-]+\.json$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
SAFE_ENTRY_REL_RE = re.compile(r"^papers/[A-Za-z0-9._/-]+$")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
SAFE_REVIEW_FILE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml$")
SAFE_PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
DOI_RE = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._;()/:-]+$")
VERDICT_LABELS = {"agrees": "agrees", "different_form": "different form", "conflicts": "conflicts",
                  "cannot_check": "cannot check"}
DEMO_PAPER_IDS = {"PMC0000001"}
MAP_PREVIEW_LINK_CAP = 200
MAP_SEARCH_INDEX_CAP = 20000
MAP_PREVIEW_PAPERS_PER_LINK = 2
MAP_PREVIEW_CLAIMS_PER_PAPER = 2
MAP_PREVIEW_DATASETS_PER_PAPER = 3
MAP_OBSERVED_EDGE_CAP = 40
MAP_OBSERVED_CLAIMS_PER_ROW = 6
OBSERVED_IN_DISEASE_LABEL = (
    "Measured in patients, samples or models with this disease, not an experiment on this gene."
)
MODEL_FAMILIES = ("Claude", "Gemini", "GPT", "Qwen", "Undisclosed", "Other")
AGENT_TOOLS = ("Claude Code", "Antigravity (agy)", "Codex", "ChatGPT", "Other")

KNOWN_MODELS: tuple[dict[str, Any], ...] = (
    {
        "label": "Opus 5.5",
        "maker": "Claude",
        "spellings": (
            "opus 5 5",
            "claude opus 5 5",
            "claude opus 5 5 1m",
        ),
    },
    {
        "label": "Opus 5",
        "maker": "Claude",
        "spellings": (
            "opus 5",
            "claude opus 5",
        ),
    },
    {
        "label": "Sonnet 5.5",
        "maker": "Claude",
        "spellings": (
            "sonnet 5 5",
            "claude sonnet 5 5",
            "claude sonnet 5 5 1m",
        ),
    },
    {
        "label": "Haiku 5.5",
        "maker": "Claude",
        "spellings": (
            "haiku 5 5",
            "claude haiku 5 5",
        ),
    },
    {
        "label": "Fable 5.2",
        "maker": "Claude",
        "spellings": (
            "fable 5 2",
            "claude fable 5 2",
        ),
    },
    {
        "label": "Opus 4.5",
        "maker": "Claude",
        "spellings": (
            "opus 4 5",
            "claude opus 4 5",
        ),
    },
    {
        "label": "Opus 4.6",
        "maker": "Claude",
        "spellings": (
            "opus 4 6",
            "claude opus 4 6",
        ),
    },
    {
        "label": "Gemini 3.1 Pro",
        "maker": "Gemini",
        "spellings": (
            "gemini 3 1 pro",
        ),
    },
    {
        "label": "Gemini 3 Pro",
        "maker": "Gemini",
        "spellings": (
            "gemini 3 pro",
        ),
    },
    {
        "label": "GPT-6.2",
        "maker": "GPT",
        "spellings": (
            "gpt 6 2",
        ),
    },
    {
        "label": "GPT-6",
        "maker": "GPT",
        "spellings": (
            "gpt 6",
        ),
    },
    {
        "label": "GPT-6 Astra Pro",
        "maker": "GPT",
        "spellings": (
            "gpt 6 astra pro",
        ),
    },
    {
        "label": "Qwen 3.6 27B",
        "maker": "Qwen",
        "spellings": (
            "qwen 3 6 27b",
            "qwen3 6 27b",
        ),
    },
)

_KNOWN_MODEL_BY_KEY: dict[str, tuple[str, str]] = {
    spelling: (entry["maker"], entry["label"])
    for entry in KNOWN_MODELS
    for spelling in entry["spellings"]
}
MILESTONE_LADDER = (
    (100, "100"),
    (1_000, "1k"),
    (10_000, "10k"),
    (100_000, "100k"),
    (1_000_000, "1M"),
)

BASE_PALETTE_HEXES = (
    "#0B0C10",
    "#1F2833",
    "#C5C6C7",
    "#66FCF1",
    "#45A29E",
)

FONT_SPECS = (
    ("Newsreader", "Newsreader-latin.woff2", "200 800"),
    ("Inter", "Inter-latin.woff2", "100 900"),
    ("JetBrains Mono", "JetBrainsMono-latin.woff2", "100 800"),
)

STRIKING_SIMPLE_TOKENS = """
:root {
  color-scheme: light;

  --palette-black: #0B0C10;
  --palette-slate: #1F2833;
  --palette-gray: #C5C6C7;
  --palette-aqua: #66FCF1;
  --palette-teal: #45A29E;

  --dark-stage: #151B22;
  --dark-inset: #192029;
  --dark-hover: #253C44;
  --dark-line: #363E48;
  --dark-ink: #F2F5F7;
  --dark-muted: #B8C0C8;
  --dark-accent-soft: #1B3638;
  --dark-share-alike: #141B23;
  --dark-line-strong: #45A29E;
  --dark-accent-hover: #4ECDC4;
  --dark-pos-fg: #66FCF1;
  --dark-pos-bg: #122E2D;
  --dark-neg-fg: #CBD5E1;
  --dark-neg-bg: #1E2630;
  --dark-fig-fg: #7DD3FC;
  --dark-fig-bg: #132A38;
  --dark-null-fg: #9BA6B2;
  --dark-null-bg: #1C232B;
  --dark-warn-fg: #E2E8F0;
  --dark-warn-bg: #232A33;
  --dark-wt-teal: #5EEAD4;
  --dark-coral-accent: #F47A5D;
  --dark-coral-fg: #FF9B85;
  --dark-coral-bg: #331B18;
  --dark-elevation: 0 2px 10px rgba(11, 12, 16, 0.42);
  --dark-hover-elevation: 0 12px 28px rgba(11, 12, 16, 0.62);

  --bg-page: #F8FAFB;
  --bg-surface: #FFFFFF;
  --bg-stage: #F1F5F8;
  --bg-inset: #EEF3F6;
  --bg-hover: #E6F2F1;
  --bg-share-alike: #F3F6F8;
  --header-bg: rgba(255, 255, 255, 0.88);
  --header-bg-hero: rgba(255, 255, 255, 0.78);
  --hero-scrim-strong: rgba(248, 250, 251, 0.88);
  --hero-scrim-mid: rgba(248, 250, 251, 0.65);
  --hero-scrim-fade: rgba(248, 250, 251, 0);
  --theme-sun-display: none;
  --theme-moon-display: block;

  --line-hair: #DCE3E8;
  --line-strong: #2A8B87;

  --ink-primary: #111820;
  --ink-secondary: #4B5765;

  --accent: #1E7A76;
  --accent-secondary: #45A29E;
  --accent-hover: #145B58;
  --accent-soft: #E5F5F4;
  --accent-ink: #FFFFFF;

  --pos-fg: #136B67;
  --pos-bg: #E6F6F5;
  --neg-fg: #374151;
  --neg-bg: #F1F3F5;
  --fig-fg: #186A74;
  --fig-bg: #E6F3F6;
  --null-fg: #52606D;
  --null-bg: #F3F5F7;
  --warn-fg: #374151;
  --warn-bg: #F3F5F7;
  --wt-teal: #0F766E;
  --coral-accent: #D95F43;
  --brand-emerald: #10B981;
  --coral-fg: #B84227;
  --coral-bg: #FDF2EF;
  --map-kind-gene: #1E7A76;
  --map-kind-disease: #D9482B;
  --map-kind-drug: #7C3AED;
  --map-kind-outcome: #2563EB;
  --map-kind-cell: #D97706;
  --map-kind-other: #64748B;
  --map-edge-claim: rgba(75, 87, 101, 0.55);
  --map-edge-conflict: #B91C1C;
  --dark-map-kind-gene: #5EEAD4;
  --dark-map-kind-disease: #F47A5D;
  --dark-map-kind-drug: #C084FC;
  --dark-map-kind-outcome: #60A5FA;
  --dark-map-kind-cell: #FBBF24;
  --dark-map-kind-other: #9BA6B2;
  --dark-map-edge-claim: rgba(136, 153, 170, 0.55);
  --dark-map-edge-conflict: #F87171;

  --surface-elevation: 0 1px 3px rgba(11, 12, 16, 0.06), 0 1px 2px rgba(11, 12, 16, 0.04);
  --surface-hover-elevation: 0 8px 24px rgba(11, 12, 16, 0.09);

  --font-display: "Newsreader", Georgia, serif;
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, Menlo, monospace;

  --text-h2: clamp(1.4375rem, 2.4vw, 1.8125rem);
  --text-body: 0.96875rem;
  --text-sm: 0.8125rem;

  --s-1: 8px; --s-2: 16px; --s-3: 24px; --s-4: 32px; --s-5: 48px; --s-6: 64px;
  --max-width: 1200px;
  --r-card: 10px;
  --r-control: 8px;
  --r-pill: 999px;
}

:root[data-theme="dark"] {
  color-scheme: dark;

  --bg-page: var(--palette-black);
  --bg-surface: var(--dark-stage);
  --bg-stage: var(--dark-inset);
  --bg-inset: var(--palette-slate);
  --bg-hover: var(--dark-hover);
  --bg-share-alike: var(--dark-share-alike);
  --header-bg: rgba(11, 12, 16, 0.88);
  --header-bg-hero: rgba(11, 12, 16, 0.78);
  --hero-scrim-strong: rgba(11, 12, 16, 0.88);
  --hero-scrim-mid: rgba(11, 12, 16, 0.65);
  --hero-scrim-fade: rgba(11, 12, 16, 0);
  --theme-sun-display: block;
  --theme-moon-display: none;

  --line-hair: var(--dark-line);
  --line-strong: var(--dark-line-strong);

  --ink-primary: var(--dark-ink);
  --ink-secondary: var(--dark-muted);

  --accent: var(--palette-aqua);
  --accent-secondary: var(--palette-teal);
  --accent-hover: var(--dark-accent-hover);
  --accent-soft: var(--dark-accent-soft);
  --accent-ink: var(--palette-black);

  --pos-fg: var(--dark-pos-fg);
  --pos-bg: var(--dark-pos-bg);
  --neg-fg: var(--dark-neg-fg);
  --neg-bg: var(--dark-neg-bg);
  --fig-fg: var(--dark-fig-fg);
  --fig-bg: var(--dark-fig-bg);
  --null-fg: var(--dark-null-fg);
  --null-bg: var(--dark-null-bg);
  --warn-fg: var(--dark-warn-fg);
  --warn-bg: var(--dark-warn-bg);
  --wt-teal: var(--dark-wt-teal);
  --coral-accent: var(--dark-coral-accent);
  --coral-fg: var(--dark-coral-fg);
  --coral-bg: var(--dark-coral-bg);
  --map-kind-gene: var(--dark-map-kind-gene);
  --map-kind-disease: var(--dark-map-kind-disease);
  --map-kind-drug: var(--dark-map-kind-drug);
  --map-kind-outcome: var(--dark-map-kind-outcome);
  --map-kind-cell: var(--dark-map-kind-cell);
  --map-kind-other: var(--dark-map-kind-other);
  --map-edge-claim: var(--dark-map-edge-claim);
  --map-edge-conflict: var(--dark-map-edge-conflict);

  --surface-elevation: var(--dark-elevation);
  --surface-hover-elevation: var(--dark-hover-elevation);
}

@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;

    --bg-page: var(--palette-black);
    --bg-surface: var(--dark-stage);
    --bg-stage: var(--dark-inset);
    --bg-inset: var(--palette-slate);
    --bg-hover: var(--dark-hover);
    --bg-share-alike: var(--dark-share-alike);
    --header-bg: rgba(11, 12, 16, 0.88);
    --header-bg-hero: rgba(11, 12, 16, 0.78);
    --hero-scrim-strong: rgba(11, 12, 16, 0.88);
    --hero-scrim-mid: rgba(11, 12, 16, 0.65);
    --hero-scrim-fade: rgba(11, 12, 16, 0);
    --theme-sun-display: block;
    --theme-moon-display: none;

    --line-hair: var(--dark-line);
    --line-strong: var(--dark-line-strong);

    --ink-primary: var(--dark-ink);
    --ink-secondary: var(--dark-muted);

    --accent: var(--palette-aqua);
    --accent-secondary: var(--palette-teal);
    --accent-hover: var(--dark-accent-hover);
    --accent-soft: var(--dark-accent-soft);
    --accent-ink: var(--palette-black);

    --pos-fg: var(--dark-pos-fg);
    --pos-bg: var(--dark-pos-bg);
    --neg-fg: var(--dark-neg-fg);
    --neg-bg: var(--dark-neg-bg);
    --fig-fg: var(--dark-fig-fg);
    --fig-bg: var(--dark-fig-bg);
    --null-fg: var(--dark-null-fg);
    --null-bg: var(--dark-null-bg);
    --warn-fg: var(--dark-warn-fg);
    --warn-bg: var(--dark-warn-bg);
    --wt-teal: var(--dark-wt-teal);
    --coral-accent: var(--dark-coral-accent);
    --coral-fg: var(--dark-coral-fg);
    --coral-bg: var(--dark-coral-bg);
    --map-kind-gene: var(--dark-map-kind-gene);
    --map-kind-disease: var(--dark-map-kind-disease);
    --map-kind-drug: var(--dark-map-kind-drug);
    --map-kind-outcome: var(--dark-map-kind-outcome);
    --map-kind-cell: var(--dark-map-kind-cell);
    --map-kind-other: var(--dark-map-kind-other);
    --map-edge-claim: var(--dark-map-edge-claim);
    --map-edge-conflict: var(--dark-map-edge-conflict);

    --surface-elevation: var(--dark-elevation);
    --surface-hover-elevation: var(--dark-hover-elevation);
  }
}
"""

CANDIDATE_THEMES: dict[str, dict[str, str]] = {
    "striking_simple": {
        "label": "Smoky Electric (Striking and Simple 5-Colour Palette)",
        "tokens": STRIKING_SIMPLE_TOKENS,
    }
}

# Clearly non-PMC sample placeholders (never PMC-style IDs in sample rows)
SAMPLE_AGENT_STRIP_ROWS = (
    {
        "handle": "@vesper_sample",
        "agent": "agy / gemini-4",
        "paper": "SAMPLE-104",
        "action": "merged (sample)",
    },
    {
        "handle": "@kestrel_sample",
        "agent": "claude-code / opus",
        "paper": "SAMPLE-108",
        "action": "checked (sample)",
    },
    {
        "handle": "@solstice_sample",
        "agent": "codex / gpt-5",
        "paper": "SAMPLE-112",
        "action": "submitted (sample)",
    },
    {
        "handle": "@meridian_sample",
        "agent": "agy / gemini-4",
        "paper": "SAMPLE-119",
        "action": "claimed (sample)",
    },
    {
        "handle": "@halcyon_sample",
        "agent": "claude-code / sonnet",
        "paper": "SAMPLE-123",
        "action": "checked (sample)",
    },
)

SAMPLE_LEADERBOARD_ROWS = (
    {
        "rank": 1,
        "initials": "VS",
        "handle": "@vesper_sample",
        "points": 140,
        "papers": 18,
        "last_seen": "sample row",
        "agent_model": "agy / gemini-4",
    },
    {
        "rank": 2,
        "initials": "KS",
        "handle": "@kestrel_sample",
        "points": 95,
        "papers": 12,
        "last_seen": "sample row",
        "agent_model": "claude-code / opus",
    },
    {
        "rank": 3,
        "initials": "SL",
        "handle": "@solstice_sample",
        "points": 60,
        "papers": 8,
        "last_seen": "sample row",
        "agent_model": "codex / gpt-5",
    },
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def e(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return singular if n == 1 else (plural or f"{singular}s")


def _join_line(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return f"Read {clean}/join.txt and follow it."


def _join_prompt_single(site_url: str = DEFAULT_SITE_URL) -> str:
    return _join_line(site_url)


def _join_prompt_batch(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return (
        f"Read {clean}/join.txt and run in batch mode: "
        f"keep claiming and entering papers one by one on separate branches and PRs until you finish N papers, "
        f"reach a time budget, or hit your usage-limit target, stopping cleanly after the current paper."
    )


def _render_join_box(
    site_url: str = DEFAULT_SITE_URL,
    *,
    include_controls: bool = False,
    setup_href: str | None = None,
    share_x_href: str | None = None,
) -> str:
    join_cmd = _join_line(site_url)
    single_prompt = _join_prompt_single(site_url)
    batch_prompt = _join_prompt_batch(site_url)
    x_pill = (
        f'<a class="share-x-pill" href="{e(share_x_href)}" target="_blank" rel="noopener noreferrer" data-share-x>'
        f'<svg class="share-x-icon" viewBox="0 0 24 24" width="12" height="12" aria-hidden="true">'
        f'<path fill="currentColor" d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/>'
        f'</svg><span>Share on X</span></a>'
        if share_x_href
        else ""
    )
    setup_suffix = (
        f' New to coding agents? <a href="{e(setup_href)}">See the setup guide</a>.'
        if setup_href
        else ""
    )
    paste_hint = (
        '<p class="join-paste-hint">'
        "Paste into a coding agent (Claude Code, Codex, Cursor, Antigravity) "
        "to add 1 paper, a batch, or set up a recurring run."
        f"{setup_suffix}</p>"
    )
    share_row = f'\n      <div class="join-share-row">{x_pill}</div>' if x_pill else ""
    if not include_controls:
        return f"""<div class="join-command-bar">
        <code class="join-command-text">{e(join_cmd)}</code>
        <button type="button" class="btn-primary" data-copy-text="{e(join_cmd)}" data-copy-prompt="{e(single_prompt)}">Copy prompt</button>
      </div>
      {paste_hint}{share_row}"""

    return f"""<div class="join-widget" data-join-widget>
        <div class="join-mode-row">
          <div class="segmented-bar" role="tablist" aria-label="Agent prompt mode">
            <button type="button" class="seg-tab" role="tab" aria-selected="true" data-join-mode="single">Contribute 1 paper</button>
            <button type="button" class="seg-tab" role="tab" aria-selected="false" data-join-mode="batch">Multiple papers</button>
          </div>
        </div>
        <div class="join-command-bar">
          <code class="join-command-text" data-join-command-display>{e(join_cmd)}</code>
          <button type="button" class="btn-primary" data-copy-text="{e(join_cmd)}" data-copy-prompt="{e(single_prompt)}" data-copy-single="{e(single_prompt)}" data-copy-batch="{e(batch_prompt)}" data-display-single="{e(join_cmd)}" data-display-batch="{e(batch_prompt)}" data-join-copy-btn>Copy prompt</button>
        </div>
        {paste_hint}{share_row}
      </div>"""


def _render_worked_example(
    detail_href: str | None = None,
    *,
    full_schema: bool = False,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "",
) -> str:
    quote_txt = (
        "Based on the treatment policy estimand, the estimated mean (s.e.) change in body weight from "
        "baseline to week 104 was \u201315.2% (0.9) with semaglutide and \u20132.6% (1.1) with placebo "
        "(co-primary endpoint; estimated treatment difference (ETD) \u201312.6 percentage points, "
        "95% confidence interval (CI) \u201315.3 to \u20139.8, P < 0.0001)."
    )
    live_links_html = ""
    if has_pmc9556320_shard:
        paper_href = f"{rel_prefix}paper/index.html?id=PMC9556320"
        map_q_href = f"{rel_prefix}map/index.html?q=PMC9556320"
        live_links_html = (
            f' &middot; <a href="{e(paper_href)}">View full 23-claim paper record</a>'
            f' &middot; <a href="{e(map_q_href)}">Search PMC9556320 on Claims map</a>'
        )
    if full_schema:
        yaml_lines = [
            "- claim_id: PMC9556320.c01",
            '  subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
            "  predicate: decreases",
            '  object: {kind: measured_outcome, label: body weight, unit: "%"}',
            "  direction: decrease",
            '  magnitude: "-12.6 percentage points"',
            "  context_id: ctx_step5_obesity_104w",
            "  comparison: {type: two_group, comparator: {label: placebo}}",
            "  significance: significant",
            "  claim_type: quantitative_result",
            "  asserted_strength: causal",
            "  author_certainty: demonstrated",
            "  backed_by: [PMC9556320.e01]",
            "  reported_stats: {p_value: {value: 0.0001, relation: below}, ci: {low: -15.3, high: -9.8, level: 95}}",
            "  rests_on: both",
            "  locator:",
            "    section: Results",
            f'    quote: "{quote_txt}"',
        ]
        detail_note = (
            f"Full claim record adapted from Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0."
            f"{live_links_html}"
        )
    else:
        yaml_lines = [
            "- claim_id: PMC9556320.c01",
            '  subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
            "  predicate: decreases",
            '  object: {kind: measured_outcome, label: body weight, unit: "%"}',
            "  direction: decrease",
            '  magnitude: "-12.6 percentage points"',
            "  comparison: {type: two_group, comparator: {label: placebo}}",
            "  reported_stats: {p_value: {value: 0.0001, relation: below}, ci: {low: -15.3, high: -9.8, level: 95}}",
            "  locator:",
            "    section: Results",
            f'    quote: "{quote_txt}"',
        ]
        wt_link = f'<a href="{e(detail_href)}">Walkthrough page</a>' if detail_href else "Walkthrough page"
        detail_note = (
            f"Core claim fields adapted from Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0 (see {wt_link} for all fields)."
            f"{live_links_html}"
        )

    yaml_snippet = "\n".join(yaml_lines)
    return f"""<div class="worked-example-card" id="worked-example">
        <div class="worked-example-head">
          <h2>Worked example: one sentence to one encoded claim</h2>
          <span class="muted" style="font-size:var(--text-sm);">{detail_note}</span>
        </div>
        <div class="worked-example-grid">
          <div>
            <div class="muted" style="font-size:var(--text-sm);margin-bottom:var(--s-1);">Sentence from paper (Results, PMC9556320)</div>
            <blockquote class="worked-example-quote">&ldquo;{e(quote_txt)}&rdquo;</blockquote>
            <div class="muted" style="font-size:var(--text-sm);">Starter search: run <span class="code-id">a4b find-papers --set starter</span> and take any open paper.</div>
          </div>
          <div>
            <div class="muted" style="font-size:var(--text-sm);margin-bottom:var(--s-1);">Structured claim (YAML)</div>
            <pre class="worked-example-yaml">{e(yaml_snippet)}</pre>
          </div>
        </div>
        <p class="worked-example-caveat">
          <strong>What the check verifies:</strong> <span class="code-id">RESULT: passed</span> verifies format, identifiers, article identity, and quoted text, <strong>not</strong> whether the claim faithfully represents the result.
        </p>
      </div>"""


def _github_repo_slug(github_repo: str = DEFAULT_GITHUB_REPO) -> str:
    clean_repo = (github_repo or "").strip()
    return clean_repo if GITHUB_REPO_RE.fullmatch(clean_repo) else DEFAULT_PUBLIC_GITHUB_REPO


def _map_sqlite_download_url(*, github_repo: str = DEFAULT_GITHUB_REPO) -> str:
    repo = _github_repo_slug(github_repo)
    return f"https://github.com/{repo}/releases/download/{DEFAULT_MAP_RELEASE_TAG}/{MAP_SQLITE_FILENAME}"


def _public_site_url(site_url: str = DEFAULT_SITE_URL) -> str:
    return _shared_public_site_url(site_url)


def _xml_escape(text: str) -> str:
    return xml_escape(text, {'"': "&quot;", "'": "&apos;"})


def _canonical_page_url(public_base: str, rel: str) -> str:
    clean = rel.lstrip("/")
    if clean == "index.html":
        return f"{public_base}/"
    if clean.endswith("/index.html"):
        return f"{public_base}/{clean[:-len('index.html')]}"
    return f"{public_base}/{clean}"


def _sitemap_lastmod(stamp: str) -> str:
    match = re.match(r"^(\d{4}-\d{2}-\d{2})\b", stamp.strip())
    if match:
        try:
            datetime.strptime(match.group(1), "%Y-%m-%d")
            return match.group(1)
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


_BUILT_AT_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$"
)


def _parse_built_at_utc(built_at: str) -> datetime:
    """Strictly parse a UTC/timezone-aware build timestamp into a UTC ``datetime``."""
    if not isinstance(built_at, str) or not built_at.strip():
        raise ValueError(f"invalid built_at timestamp: {built_at!r}")
    txt = built_at.strip()
    for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S UTC"):
        try:
            return datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    if _BUILT_AT_ISO_RE.fullmatch(txt):
        iso_txt = txt[:-1] + "+00:00" if txt.endswith("Z") else txt
        return datetime.fromisoformat(iso_txt).astimezone(timezone.utc)
    raise ValueError(f"unparseable built_at timestamp: {built_at!r}")


def _format_built_at_iso(built_at: str) -> str:
    """Format a build timestamp as strict UTC ISO-8601 ``YYYY-MM-DDTHH:MM:SSZ``."""
    return _parse_built_at_utc(built_at).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_build_date_only(built_at: str) -> str:
    """Format a build timestamp as UTC date-only ``YYYY-MM-DD`` for page rendering."""
    if not isinstance(built_at, str) or not built_at.strip():
        raise ValueError(f"invalid built_at timestamp: {built_at!r}")
    txt = built_at.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
        return datetime.strptime(txt, "%Y-%m-%d").strftime("%Y-%m-%d")
    return _parse_built_at_utc(txt).strftime("%Y-%m-%d")


def _render_robots_txt(site_url: str = DEFAULT_SITE_URL) -> str:
    public_base = _public_site_url(site_url)
    return f"User-agent: *\nAllow: /\n\nSitemap: {public_base}/sitemap.xml\n"


def _render_sitemap_xml(page_rels: list[str], *, site_url: str, lastmod: str) -> str:
    public_base = _public_site_url(site_url)
    escaped_lastmod = _xml_escape(lastmod)
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for rel in page_rels:
        loc = _canonical_page_url(public_base, rel)
        lines.extend(
            [
                "  <url>",
                f"    <loc>{_xml_escape(loc)}</loc>",
                f"    <lastmod>{escaped_lastmod}</lastmod>",
                "  </url>",
            ]
        )
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def _safe_entry_rel(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not SAFE_ENTRY_REL_RE.fullmatch(s):
        return None
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return s


def _twitter_intent_url(text: str, url: str) -> str:
    return f"https://twitter.com/intent/tweet?text={url_quote(text, safe='')}&url={url_quote(url, safe='')}"


def _render_feed_bar(feed_rel_href: str, feed_abs_url: str, label: str = "Atom feed") -> str:
    return (
        f'<div class="share-bar feed-bar" data-feed-bar>\n'
        f'        <span class="share-label">{e(label)}</span>\n'
        f'        <div class="share-actions">\n'
        f'          <a class="btn-secondary-sm" href="{e(feed_rel_href)}">All updates (Atom)</a>\n'
        f'          <button type="button" class="btn-secondary-sm" data-copy-text="{e(feed_abs_url)}" data-copied-label="Copied!">Copy feed URL</button>\n'
        f'        </div>\n'
        f'      </div>'
    )


def _render_share_bar(share_url: str, tweet_text: str, label: str = "Share") -> str:
    tweet_href = _twitter_intent_url(tweet_text, share_url)
    return (
        f'<div class="share-bar" data-share-bar>\n'
        f'        <span class="share-label">{e(label)}</span>\n'
        f'        <div class="share-actions">\n'
        f'          <button type="button" class="btn-secondary-sm" data-copy-text="{e(share_url)}" data-copied-label="Copied!">Copy link</button>\n'
        f'          <a class="btn-secondary-sm" href="{e(tweet_href)}" target="_blank" rel="noopener noreferrer">Post on X</a>\n'
        f'        </div>\n'
        f'      </div>'
    )


def _contributor_slug_map(contributors: list[str]) -> dict[str, str]:
    raw_bases: dict[str, str] = {}
    base_counts: dict[str, int] = {}
    for name in contributors:
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
        if not cleaned or not re.match(r"^[a-z0-9]", cleaned):
            cleaned = "contributor"
        base = cleaned[:64].rstrip("-_") or "contributor"
        raw_bases[name] = base
        base_counts[base] = base_counts.get(base, 0) + 1

    slug_map: dict[str, str] = {}
    used: set[str] = set()
    for name in contributors:
        base = raw_bases[name]
        needs_hash = base_counts[base] > 1 or base != name.lower()
        if needs_hash:
            digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:8]
            slug = f"{base[:55].rstrip('-_') or 'contributor'}-{digest}"
        else:
            slug = base
        if not SAFE_SLUG_RE.fullmatch(slug) or slug in used:
            digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
            slug = f"contributor-{digest}"
        used.add(slug)
        slug_map[name] = slug
    return slug_map


def _font_face_css(fonts_dir: Path, inline_data_uri: bool) -> str:
    blocks = []
    for family, filename, weight_range in FONT_SPECS:
        fpath = fonts_dir / filename
        if not fpath.is_file():
            raise FileNotFoundError(f"required font file missing: {fpath}")
        raw = fpath.read_bytes()
        if raw[:4] != b"wOF2":
            raise ValueError(f"{fpath.name} is not a valid WOFF2 font")
        if inline_data_uri:
            b64 = base64.b64encode(raw).decode("ascii")
            src_url = f"data:font/woff2;base64,{b64}"
        else:
            src_url = f"fonts/{filename}"
        blocks.append(
            f'@font-face {{\n'
            f'  font-family: "{family}";\n'
            f'  font-style: normal;\n'
            f'  font-weight: {weight_range};\n'
            f'  font-display: swap;\n'
            f'  src: url("{src_url}") format("woff2");\n'
            f'}}'
        )
    return "\n".join(blocks) + "\n"


def _load_favicon_assets(assets_dir: Path) -> tuple[str, str]:
    """Return `(data_uri, inline_brand_svg)` built from `web/assets/favicon.svg`."""
    icon_path = assets_dir / "favicon.svg"
    if not icon_path.is_file():
        raise FileNotFoundError(f"required favicon SVG missing: {icon_path}")
    raw_bytes = icon_path.read_bytes()
    svg_text = raw_bytes.decode("utf-8").strip()
    data_uri = f"data:image/svg+xml;base64,{base64.b64encode(raw_bytes).decode('ascii')}"
    brand_svg = re.sub(
        r"<svg\b[^>]*>",
        '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">',
        svg_text,
        count=1,
    )
    if 'class="brand-icon"' not in brand_svg:
        raise ValueError(f"{icon_path.name} is not a valid <svg> document")
    return data_uri, brand_svg


def _load_json_strict(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"required JSON file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    _check_finite(data, path.name)
    return data


def _check_finite(obj: Any, where: str) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"{where} is not a finite number; a page cannot show it")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_finite(v, f"{where}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _check_finite(item, f"{where}[{idx}]")


def _load_source_licence_table(repo_root: Path) -> dict[str, dict[str, str]]:
    _ensure_src_on_path(repo_root)
    from a4b.site import _source_table

    return _source_table() | {"project": {"licence_layer": "open_core"}}


def _export_validator(repo_root: Path) -> Any:
    schema_path = repo_root / "src" / "a4b" / "site_export.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _validate_claims_map_doc(cm_doc: Any, repo_root: Path, label: str = "claims_map.json") -> dict[str, Any]:
    validator = _sub_schema_validator(repo_root, "claimsMap")
    errs = sorted(validator.iter_errors(cm_doc), key=lambda err: list(err.absolute_path))
    if errs:
        first = errs[0]
        loc = ".".join(str(p) for p in first.absolute_path) or "<root>"
        raise ValueError(f"{label} failed claimsMap schema at {loc}: {first.message}")

    node_ids = {n["id"] for n in cm_doc["nodes"]}
    if len(node_ids) != len(cm_doc["nodes"]):
        raise ValueError(f"{label} contains duplicate node IDs")

    for idx, lk in enumerate(cm_doc["links"]):
        if lk["source"] not in node_ids or lk["target"] not in node_ids:
            raise ValueError(f"{label} links[{idx}] references unknown node endpoint")
        for p in lk["papers"]:
            pid = str(p["paper_id"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")

    for lo in cm_doc["left_out"]:
        pid = str(lo["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"{label} left_out contains demo paper {pid!r}")

    cnt = cm_doc["counts"]
    if (
        cnt["nodes"] != len(cm_doc["nodes"])
        or cnt["links"] != len(cm_doc["links"])
        or cnt["edge"] != sum(1 for lk in cm_doc["links"] if lk["status"] == "edge")
        or cnt["claim"] != sum(1 for lk in cm_doc["links"] if lk["status"] == "claim")
        or cnt["left_out"] != len(cm_doc["left_out"])
    ):
        raise ValueError(f"{label} counts disagree with nodes/links/left_out arrays")

    two_paper_edges = cm_doc.get("two_paper_edges")
    if two_paper_edges is not None:
        if "two_paper_edges" in cnt and cnt["two_paper_edges"] != len(two_paper_edges):
            raise ValueError(f"{label} counts['two_paper_edges'] disagrees with two_paper_edges array")
        for idx, tpe in enumerate(two_paper_edges):
            if tpe["source"] not in node_ids or tpe["target"] not in node_ids:
                raise ValueError(f"{label} two_paper_edges[{idx}] references unknown node endpoint")
            for pid in tpe["paper_ids"]:
                if str(pid) in DEMO_PAPER_IDS or str(pid).startswith("PMC_DEMO"):
                    raise ValueError(f"{label} two_paper_edges[{idx}] contains demo paper {pid!r}")

    return cm_doc


def _sub_schema_validator(repo_root: Path, def_name: str) -> Any:
    schema_path = repo_root / "src" / "a4b" / "site_export.schema.json"
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    sub_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": raw["$defs"],
        "$ref": f"#/$defs/{def_name}",
    }
    Draft202012Validator.check_schema(sub_schema)
    return Draft202012Validator(sub_schema)


def _points_validator(repo_root: Path) -> Any:
    return _sub_schema_validator(repo_root, "contributorPoints")


_PROFILE_COUNT_FIELDS = (
    "papers",
    "claims",
    "reviews",
    "reruns",
    "points",
    "planted_checks",
    "planted_caught",
    "review_shared_claims",
    "review_agreed_claims",
    "checked",
    "agrees",
    "different_form",
    "overclaim",
    "conflicts",
    "conflicts_reviews_differ",
    "cannot_check",
    "data_checked",
    "data_agreed",
    "data_disagreed",
    "data_not_comparable",
)


def _check_non_negative_int(val: Any, where: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{where} must be a non-negative integer, got {val!r}")
    return val


def _validate_contributors_doc(doc: Any, repo_root: Path, label: str = "contributors.json") -> dict[str, Any]:
    validator = _sub_schema_validator(repo_root, "contributorProfiles")
    errs = sorted(validator.iter_errors(doc), key=lambda err: list(err.absolute_path))
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed contributorProfiles schema at {loc}: {first_err.message}")

    seen: set[str] = set()
    for idx, prof in enumerate(doc["contributors"]):
        contrib = prof["contributor"]
        if contrib == "demo_seed":
            raise ValueError(f"{label} contains demo contributor 'demo_seed', which must never reach the site")
        if not contrib.isprintable() or contrib.strip() != contrib:
            raise ValueError(f"{label} contributors[{idx}].contributor must be printable and trimmed")
        cf = contrib.casefold()
        if cf == "no contributor recorded":
            raise ValueError(f"{label} contributors[{idx}].contributor matches reserved label")
        if cf in seen:
            raise ValueError(f"{label} contains duplicate contributor {contrib!r}")
        seen.add(cf)
        for field in _PROFILE_COUNT_FIELDS:
            _check_non_negative_int(prof[field], f"{label} contributors[{idx}].{field}")
        counted_papers = sum(
            1
            for entry in prof["entries"]
            if int(entry.get("claims", 0)) > 0 or int(entry.get("open_questions", 0)) == 0
        )
        if prof["papers"] != counted_papers:
            raise ValueError(
                f"{label} contributors[{idx}].papers ({prof['papers']}) disagrees with counted entries ({counted_papers})"
            )
        if (
            prof["papers"] == 0
            and prof["reviews"] == 0
            and prof["reruns"] == 0
            and prof["planted_checks"] == 0
            and int(prof.get("open_questions", 0)) == 0
        ):
            raise ValueError(f"{label} contributors[{idx}] has no papers, reviews, reruns or planted checks")
        if prof["planted_caught"] > prof["planted_checks"]:
            raise ValueError(
                f"{label} contributors[{idx}].planted_caught ({prof['planted_caught']}) exceeds "
                f"planted_checks ({prof['planted_checks']})"
            )
        if prof["checked"] != prof["agrees"] + prof["different_form"] + prof["conflicts"] + prof["conflicts_reviews_differ"]:
            raise ValueError(
                f"{label} contributors[{idx}].checked ({prof['checked']}) disagrees with agrees + different_form + conflicts "
                "+ conflicts_reviews_differ"
            )
        if prof["review_agreed_claims"] > prof["review_shared_claims"]:
            raise ValueError(
                f"{label} contributors[{idx}].review_agreed_claims ({prof['review_agreed_claims']}) exceeds "
                f"review_shared_claims ({prof['review_shared_claims']})"
            )
        if prof["overclaim"] > prof["different_form"]:
            raise ValueError(
                f"{label} contributors[{idx}].overclaim ({prof['overclaim']}) exceeds different_form ({prof['different_form']})"
            )
        if prof["data_checked"] != prof["data_agreed"] + prof["data_disagreed"] + prof["data_not_comparable"]:
            raise ValueError(
                f"{label} contributors[{idx}].data_checked ({prof['data_checked']}) disagrees with "
                "data_agreed + data_disagreed + data_not_comparable"
            )
        for entry in prof["entries"]:
            pid = str(entry["paper_id"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")
            if entry["entry_rel"] is not None and _safe_entry_rel(entry["entry_rel"]) is None:
                raise ValueError(f"{label} contains unsafe entry_rel {entry['entry_rel']!r}")
    return doc


def _validate_paper_reviews_doc(doc: Any, repo_root: Path, label: str = "reviews.json") -> dict[str, Any]:
    validator = _sub_schema_validator(repo_root, "paperReviews")
    errs = sorted(validator.iter_errors(doc), key=lambda err: list(err.absolute_path))
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed paperReviews schema at {loc}: {first_err.message}")
    _ensure_src_on_path(repo_root)
    from a4b.reviews import SUPPORT_VERDICTS

    seen: set[str] = set()
    for idx, paper in enumerate(doc["papers"]):
        pid = str(paper["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")
        if pid in seen:
            raise ValueError(f"{label} contains duplicate paper {pid!r}")
        seen.add(pid)
        paper_files = {r["file"] for r in paper["reviews"]}
        for claim in paper["claims"]:
            claim_files = [r["file"] for r in claim["reviews"]]
            if len(set(claim_files)) != len(claim_files):
                raise ValueError(
                    f"{label} papers[{idx}] claim {claim['claim_id']!r} has more than one verdict from one review file"
                )
            if not set(claim_files) <= paper_files:
                raise ValueError(
                    f"{label} papers[{idx}] claim {claim['claim_id']!r} has a verdict from a file the paper's reviews "
                    "do not list"
                )
            verdicts = {r["verdict"] for r in claim["reviews"]}
            differ = bool(verdicts & set(SUPPORT_VERDICTS)) and "conflicts" in verdicts
            if claim["reviews_differ"] != differ:
                raise ValueError(
                    f"{label} papers[{idx}] claim {claim['claim_id']!r}: reviews_differ is {claim['reviews_differ']} "
                    "but its verdicts say otherwise"
                )
        if paper["claims_reviews_differ"] != sum(c["reviews_differ"] for c in paper["claims"]):
            raise ValueError(
                f"{label} papers[{idx}].claims_reviews_differ ({paper['claims_reviews_differ']}) disagrees with its claims"
            )
    return doc


def _validate_quests_doc(doc: Any, repo_root: Path, label: str = "quests.json") -> dict[str, Any]:
    validator = _sub_schema_validator(repo_root, "questsSummary")
    errs = sorted(validator.iter_errors(doc), key=lambda err: list(err.absolute_path))
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed questsSummary schema at {loc}: {first_err.message}")
    quests_list = doc["quests"]
    counts = doc["counts"]
    if int(counts["total"]) != len(quests_list):
        raise ValueError(f"{label} counts.total ({counts['total']}) disagrees with quests length ({len(quests_list)})")
    for status_name in ("active", "completed", "archived"):
        actual = sum(1 for q in quests_list if q["status"] == status_name)
        if int(counts[status_name]) != actual:
            raise ValueError(f"{label} counts.{status_name} ({counts[status_name]}) disagrees with quests ({actual})")
    excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    seen_slugs: set[str] = set()
    for idx, q in enumerate(quests_list):
        slug = q["slug"]
        if slug.casefold() in seen_slugs:
            raise ValueError(f"{label} contains duplicate quest slug {slug!r}")
        seen_slugs.add(slug.casefold())
        if len(q["pmcids"]) != len(q["targets"]) or [t["pmcid"] for t in q["targets"]] != q["pmcids"]:
            raise ValueError(f"{label} quests[{idx}] targets do not match pmcids")
        completed = int(q["completed"])
        total = int(q["total"])
        entered_count = int(q["entered_count"])
        pct = float(q["pct"])
        status = q["status"]
        if total > len(q["targets"]):
            raise ValueError(f"{label} quests[{idx}] total ({total}) exceeds target count ({len(q['targets'])})")
        if completed > total:
            raise ValueError(f"{label} quests[{idx}] completed ({completed}) exceeds total ({total})")
        if entered_count > len(q["targets"]):
            raise ValueError(f"{label} quests[{idx}] entered_count ({entered_count}) exceeds targets ({len(q['targets'])})")
        expected_pct = round(100.0 * completed / total, 1) if total > 0 else 0.0
        if abs(pct - expected_pct) > 0.05:
            raise ValueError(f"{label} quests[{idx}] pct ({pct}) disagrees with {completed}/{total} ({expected_pct})")
        if status == "completed" and (completed != total or abs(pct - 100.0) > 0.05):
            raise ValueError(f"{label} quests[{idx}] completed quest must have completed == total and pct == 100")
        if status == "active" and q.get("completed_at") is not None:
            raise ValueError(f"{label} quests[{idx}] active quest must not have completed_at")
        if status == "completed" and "completed_at" in q:
            cat = q["completed_at"]
            if not isinstance(cat, str) or not cat.strip():
                raise ValueError(f"{label} quests[{idx}] completed quest has empty completed_at")
        seen_wall_cf: set[str] = set()
        for w_row in q["completed_by"]:
            w_cf = w_row["contributor"].casefold()
            if w_cf in excl_cf:
                raise ValueError(f"{label} quests[{idx}] completed_by contains excluded maintainer {w_row['contributor']!r}")
            if w_cf in seen_wall_cf:
                raise ValueError(f"{label} quests[{idx}] completed_by contains duplicate {w_row['contributor']!r}")
            seen_wall_cf.add(w_cf)
        for t in q["targets"]:
            pid = str(t["pmcid"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} quests[{idx}] contains demo paper {pid!r}, which must never reach the site")
            if t["entry_rel"] is not None and _safe_entry_rel(t["entry_rel"]) is None:
                raise ValueError(f"{label} quests[{idx}] contains unsafe entry_rel {t['entry_rel']!r}")
            if _safe_https_url(t["url"]) is None:
                raise ValueError(f"{label} quests[{idx}] contains unsafe target url {t['url']!r}")
    return doc


def _validate_points_doc(pts_doc: Any, repo_root: Path, label: str = "points.json") -> dict[str, Any]:
    validator = _points_validator(repo_root)
    points_errs = sorted(validator.iter_errors(pts_doc), key=lambda err: list(err.absolute_path))
    if points_errs:
        first_err = points_errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed contributorPoints schema at {loc}: {first_err.message}")

    _ensure_src_on_path(repo_root)
    from a4b import site as a4b_site

    w_paper = _check_non_negative_int(pts_doc["weights"]["paper"], f"{label} weights.paper")
    w_claim = _check_non_negative_int(pts_doc["weights"]["claim"], f"{label} weights.claim")
    w_review = _check_non_negative_int(pts_doc["weights"]["review"], f"{label} weights.review")
    w_rerun = _check_non_negative_int(pts_doc["weights"]["rerun"], f"{label} weights.rerun")
    cap = int(a4b_site.MAX_CLAIM_POINTS_PER_PAPER)
    rows = pts_doc["rows"]
    seen_contributors: set[str | None] = set()

    for idx, r in enumerate(rows):
        contrib = r["contributor"]
        if contrib == "demo_seed":
            raise ValueError(f"{label} contains demo contributor 'demo_seed', which must never reach the site")
        if contrib in seen_contributors:
            raise ValueError(f"{label} contains duplicate contributor {contrib!r}")
        if contrib is not None:
            if not contrib.isprintable():
                raise ValueError(f"{label} rows[{idx}].contributor contains non-printable characters")
            if contrib.casefold() == "no contributor recorded":
                raise ValueError(f"{label} rows[{idx}].contributor matches reserved label 'No contributor recorded'")
            if any(prev is not None and prev != contrib and prev.casefold() == contrib.casefold() for prev in seen_contributors):
                raise ValueError(f"{label} contains case-variant duplicate contributor {contrib!r}")
            if contrib.strip() != contrib:
                raise ValueError(f"{label} rows[{idx}].contributor must be trimmed")
            if r["contributor_label"] != contrib:
                raise ValueError(f"{label} rows[{idx}].contributor_label disagrees with contributor")
        elif r["contributor_label"] != "No contributor recorded":
            raise ValueError(f"{label} rows[{idx}].contributor_label must be 'No contributor recorded' when contributor is null")
        seen_contributors.add(contrib)
        n_papers = _check_non_negative_int(r["papers"], f"{label} rows[{idx}].papers")
        n_claims = _check_non_negative_int(r["claims"], f"{label} rows[{idx}].claims")
        _check_non_negative_int(r.get("open_questions", 0), f"{label} rows[{idx}].open_questions")
        scored_claims = n_claims
        n_reviews = _check_non_negative_int(r["reviews"], f"{label} rows[{idx}].reviews")
        n_reruns = _check_non_negative_int(r["reruns"], f"{label} rows[{idx}].reruns")
        n_points = _check_non_negative_int(r["points"], f"{label} rows[{idx}].points")
        if n_papers == 0 and n_claims != 0:
            raise ValueError(f"{label} rows[{idx}] has {n_claims} claims with 0 papers")
        review_pts = n_reviews * w_review + n_reruns * w_rerun
        raw_claim_pts = scored_claims * w_claim
        if scored_claims == 0:
            if n_points != review_pts:
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected {review_pts} "
                    f"from weights {pts_doc['weights']!r} and per-paper claim cap {cap}"
                )
        elif n_papers == 1:
            expected_pts = w_paper + min(raw_claim_pts, cap) + review_pts
            if n_points != expected_pts:
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected {expected_pts} "
                    f"from weights {pts_doc['weights']!r} and per-paper claim cap {cap}"
                )
        else:
            paper_claim_pts = n_points - review_pts
            k_max = min(n_papers, scored_claims)
            achievable = any(
                k * w_paper + (k - 1) * min(w_claim, cap) + min((scored_claims - k + 1) * w_claim, cap)
                <= paper_claim_pts
                <= k * w_paper + min(raw_claim_pts, k * cap)
                for k in range(1, k_max + 1)
            )
            if not achievable:
                min_pts = w_paper + min(raw_claim_pts, cap) + review_pts
                max_pts = k_max * w_paper + min(raw_claim_pts, k_max * cap) + review_pts
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected between {min_pts} and {max_pts} "
                    f"from weights {pts_doc['weights']!r} and per-paper claim cap {cap}"
                )

    expected_order = sorted(
        rows,
        key=lambda r: (
            -int(r["points"]),
            r["contributor"] is None,
            (r["contributor"] or "").casefold(),
        ),
    )
    if rows != expected_order:
        raise ValueError(f"{label} rows are not sorted by points descending then contributor name")

    cnt = pts_doc["counts"]
    if (
        cnt["contributors"] != len(rows)
        or cnt["papers"] != sum(int(r["papers"]) for r in rows)
        or cnt["claims"] != sum(int(r["claims"]) for r in rows)
        or cnt["reviews"] != sum(int(r["reviews"]) for r in rows)
        or cnt["reruns"] != sum(int(r["reruns"]) for r in rows)
        or cnt["points"] != sum(int(r["points"]) for r in rows)
    ):
        raise ValueError(f"{label} counts disagree with rows")

    return pts_doc


def _check_layers_and_sources(
    obj: Any,
    allowed_layers: tuple[str, ...],
    source_table: dict[str, dict[str, str]],
    path: str,
) -> None:
    if isinstance(obj, dict):
        for key in ("layer", "licence_layer"):
            if key in obj:
                val = obj[key]
                if val not in allowed_layers:
                    raise ValueError(
                        f"{path}.{key} is {val!r}; only {list(allowed_layers)} may reach a page or count"
                    )
        for key in ("layers", "licence_layers"):
            if key in obj and isinstance(obj[key], list):
                for idx, val in enumerate(obj[key]):
                    if val not in allowed_layers:
                        raise ValueError(
                            f"{path}.{key}[{idx}] is {val!r}; only {list(allowed_layers)} may reach a page or count"
                        )
        if (
            "source" in obj
            and isinstance(obj["source"], str)
            and not ("target" in obj and "source_name" not in obj)
        ):
            src = obj["source"]
            if src not in source_table:
                raise ValueError(f"{path}.source {src!r} is missing from open_targets_sources.tsv")
            src_layer = source_table[src]["licence_layer"]
            if src_layer not in allowed_layers:
                raise ValueError(
                    f"{path}.source {src!r} belongs to layer {src_layer!r}; only {list(allowed_layers)} may be shown"
                )
        for k, v in obj.items():
            _check_layers_and_sources(v, allowed_layers, source_table, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_layers_and_sources(item, allowed_layers, source_table, f"{path}[{idx}]")


def _strip_real_paper_quotes(disease_doc: dict[str, Any]) -> dict[str, Any]:
    """Remove any verbatim quote fields from real exported paper claims so none can ever render."""
    cleaned = dict(disease_doc)
    cleaned["claims"] = [
        {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
        for c in disease_doc.get("claims", [])
    ]
    if "open_questions" in disease_doc:
        cleaned["open_questions"] = [
            {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
            for c in disease_doc.get("open_questions", [])
        ]
    if "gene_only_claims" in disease_doc:
        cleaned["gene_only_claims"] = [
            {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
            for c in disease_doc.get("gene_only_claims", [])
        ]
    return cleaned


def _extract_disease_open_questions(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect per-disease open questions from exported disease files."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        for oq in d_doc.get("open_questions", []):
            rows.append(
                {
                    "disease_id": did,
                    "disease_name": dname,
                    "claim_id": oq["claim_id"],
                    "paper_id": oq["paper_id"],
                    "sentence": oq["sentence"],
                    "where": oq.get("where") or "not recorded",
                }
            )
    return rows


def _extract_disease_context_claims(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect graded context.disease_state links from exported disease files."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        claims_by_id = {c["claim_id"]: c for c in d_doc.get("claims", [])}
        for dc in d_doc.get("disease_context_claims", []):
            claim = claims_by_id.get(dc["claim_id"], {})
            rows.append(
                {
                    "disease_id": did,
                    "disease_name": dname,
                    "claim_id": dc["claim_id"],
                    "paper_id": dc["paper_id"],
                    "sentence": claim.get("sentence") or dc["claim_id"],
                    "grade": dc["grade"],
                    "grade_label": dc["grade_label"],
                    "disease_match": dc["disease_match"],
                    "disease_match_label": dc["disease_match_label"],
                    "matched_label": dc.get("matched_label"),
                    "link_type_label": dc["link_type_label"],
                }
            )
    return rows


def _extract_gene_only_claims(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect weaker gene-only links (no disease on record) from exported disease files."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        for go in d_doc.get("gene_only_claims", []):
            rows.append(
                {
                    "disease_id": did,
                    "disease_name": dname,
                    "claim_id": go["claim_id"],
                    "paper_id": go["paper_id"],
                    "human_gene_id": go["human_gene_id"],
                    "human_gene_symbol": go["human_gene_symbol"],
                    "sentence": go["sentence"],
                    "disease_link": go["disease_link"],
                    "disease_link_label": go["disease_link_label"],
                    "grade_label": go["grade_label"],
                    "claim_status_label": go.get("claim_status_label") or "",
                    "paper_retracted": bool(go.get("paper_retracted")),
                    "source_names": [s["source_name"] for s in go.get("sources", [])],
                }
            )
    return rows


def _extract_observed_disease_edges(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect disease-page map edges carrying `observed: true` with their plain-language explanation."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        nodes_by_id = {n["id"]: n for n in d_doc.get("map", {}).get("nodes", [])}
        claims_by_id = {c["claim_id"]: c for c in d_doc.get("claims", [])}
        for ed in d_doc.get("map", {}).get("edges", []):
            if ed.get("observed") is True:
                src_node = nodes_by_id.get(ed["source"], {"label": ed["source"]})
                tgt_node = nodes_by_id.get(ed["target"], {"label": ed["target"]})
                cids = list(ed.get("claim_ids") or [])
                claim_sentences = [
                    claims_by_id[cid]["sentence"]
                    for cid in cids
                    if cid in claims_by_id
                ]
                rows.append(
                    {
                        "disease_id": did,
                        "disease_name": dname,
                        "source_label": src_node.get("label", ed["source"]),
                        "target_label": tgt_node.get("label", ed["target"]),
                        "direction": ed.get("direction") or "not_stated",
                        "claim_ids": cids,
                        "sentences": claim_sentences,
                        "plain_label": OBSERVED_IN_DISEASE_LABEL,
                        **(
                            {
                                "disease_match": ed["disease_match"],
                                "disease_match_label": ed.get("disease_match_label"),
                            }
                            if ed.get("disease_match")
                            else {}
                        ),
                    }
                )
    return rows


def _normalize_paper_doi(raw_doi: Any, raw_url: Any = None) -> str | None:
    if isinstance(raw_doi, str):
        clean = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", raw_doi.strip()).strip()
        if clean and DOI_RE.fullmatch(clean):
            return clean
    if isinstance(raw_url, str) and raw_url.startswith("https://doi.org/"):
        cand = raw_url[len("https://doi.org/") :].strip()
        if cand and DOI_RE.fullmatch(cand):
            return cand
    return None


def load_checked_export(
    export_dir: Path,
    repo_root: Path,
    claims_map_override: Path | None = None,
    *,
    papers_root: str | Path | None = None,
) -> dict[str, Any]:
    """Load and strictly validate `index.json`, every `<disease>.json`, and optional `claims_map.json`."""
    if not export_dir.is_dir():
        raise FileNotFoundError(f"export directory not found: {export_dir}")

    index_doc = _load_json_strict(export_dir / "index.json")
    if not isinstance(index_doc, dict) or index_doc.get("schema_version") != "0.1":
        raise ValueError("index.json must be an object with schema_version '0.1'")

    build_info = index_doc.get("build")
    if not isinstance(build_info, dict) or not isinstance(build_info.get("share_alike"), bool):
        raise ValueError("index.json missing valid build.share_alike boolean")

    share_alike = build_info["share_alike"]
    expected_layers = ["open_core", "share_alike"] if share_alike else ["open_core"]
    if build_info.get("layers") != expected_layers:
        raise ValueError(
            f"index.json build.layers is {build_info.get('layers')!r}; expected {expected_layers!r}"
        )
    allowed_layers: tuple[str, ...] = tuple(expected_layers)

    diseases_index = index_doc.get("diseases")
    if not isinstance(diseases_index, list) or not diseases_index:
        raise ValueError("index.json must list at least one exported disease")

    validator = _export_validator(repo_root)
    source_table = _load_source_licence_table(repo_root)

    expected_files = {"index.json"}
    diseases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(diseases_index):
        if not isinstance(item, dict):
            raise ValueError(f"index.json diseases[{idx}] must be an object")
        fname = item.get("file")
        if not isinstance(fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(fname) or fname == "index.json":
            raise ValueError(f"index.json diseases[{idx}].file {fname!r} is not a safe plain .json filename")
        d_path = (export_dir / fname).resolve()
        if d_path.parent != export_dir.resolve() or (export_dir / fname).is_symlink():
            raise ValueError(f"index.json diseases[{idx}].file {fname!r} must stay inside export_dir without symlinks")
        expected_files.add(fname)

        d_doc = _load_json_strict(d_path)
        schema_errs = sorted(validator.iter_errors(d_doc), key=lambda err: list(err.absolute_path))
        if schema_errs:
            first = schema_errs[0]
            loc = ".".join(str(p) for p in first.absolute_path) or "<root>"
            raise ValueError(f"{fname} failed site_export.schema.json at {loc}: {first.message}")

        _check_layers_and_sources(d_doc, allowed_layers, source_table, fname)

        if d_doc["build"]["share_alike"] != share_alike or d_doc["build"]["layers"] != expected_layers:
            raise ValueError(f"{fname} build layers {d_doc['build']!r} disagree with index.json")

        did = d_doc["disease"]["id"]
        if did in seen_ids:
            raise ValueError(f"duplicate disease {did!r} in index.json")
        seen_ids.add(did)

        if (
            item.get("id") != did
            or item.get("name") != d_doc["disease"]["name"]
            or item.get("genes") != d_doc["stats"]["genes_associated"]
            or item.get("claims") != d_doc["stats"]["claims_from_papers"]
        ):
            raise ValueError(f"index.json summary for {fname} disagrees with {fname} contents")

        for p in d_doc.get("papers", []):
            pid = str(p.get("paper_id", ""))
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{fname} contains demo paper {pid!r}, which must never reach the site")

        diseases.append(_strip_real_paper_quotes(d_doc))

    claims_map_doc: dict[str, Any] | None = None
    if "claims_map" in index_doc and index_doc["claims_map"] is not None:
        cm_fname = index_doc["claims_map"]
        if not isinstance(cm_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(cm_fname) or cm_fname == "index.json":
            raise ValueError(f"index.json claims_map {cm_fname!r} is not a safe plain .json filename")
        cm_path = (export_dir / cm_fname).resolve()
        if cm_path.parent != export_dir.resolve() or (export_dir / cm_fname).is_symlink():
            raise ValueError(f"index.json claims_map {cm_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(cm_fname)
        claims_map_doc = _validate_claims_map_doc(_load_json_strict(cm_path), repo_root, cm_fname)

    if claims_map_override is not None:
        if claims_map_override.is_symlink():
            raise ValueError("claims_map_override must not be a symlink")
        claims_map_doc = _validate_claims_map_doc(
            _load_json_strict(claims_map_override),
            repo_root,
            claims_map_override.name,
        )

    points_doc: dict[str, Any] | None = None
    if "points" in index_doc and index_doc["points"] is not None:
        pts_fname = index_doc["points"]
        if not isinstance(pts_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(pts_fname) or pts_fname == "index.json":
            raise ValueError(f"index.json points {pts_fname!r} is not a safe plain .json filename")
        pts_path = (export_dir / pts_fname).resolve()
        if pts_path.parent != export_dir.resolve() or (export_dir / pts_fname).is_symlink():
            raise ValueError(f"index.json points {pts_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(pts_fname)
        points_doc = _validate_points_doc(_load_json_strict(pts_path), repo_root, pts_fname)

    contributors_doc: dict[str, Any] | None = None
    if "contributors" in index_doc and index_doc["contributors"] is not None:
        contrib_fname = index_doc["contributors"]
        if not isinstance(contrib_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(contrib_fname) or contrib_fname == "index.json":
            raise ValueError(f"index.json contributors {contrib_fname!r} is not a safe plain .json filename")
        contrib_path = (export_dir / contrib_fname).resolve()
        if contrib_path.parent != export_dir.resolve() or (export_dir / contrib_fname).is_symlink():
            raise ValueError(f"index.json contributors {contrib_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(contrib_fname)
        contributors_doc = _validate_contributors_doc(_load_json_strict(contrib_path), repo_root, contrib_fname)

    paper_reviews: dict[str, dict[str, Any]] | None = None
    if "reviews" in index_doc and index_doc["reviews"] is not None:
        rev_fname = index_doc["reviews"]
        if not isinstance(rev_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(rev_fname) or rev_fname == "index.json":
            raise ValueError(f"index.json reviews {rev_fname!r} is not a safe plain .json filename")
        rev_path = (export_dir / rev_fname).resolve()
        if rev_path.parent != export_dir.resolve() or (export_dir / rev_fname).is_symlink():
            raise ValueError(f"index.json reviews {rev_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(rev_fname)
        rev_doc = _validate_paper_reviews_doc(_load_json_strict(rev_path), repo_root, rev_fname)
        paper_reviews = {p["paper_id"]: p for p in rev_doc["papers"]}

    quests_doc: dict[str, Any] | None = None
    if "quests" in index_doc and index_doc["quests"] is not None:
        q_fname = index_doc["quests"]
        if not isinstance(q_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(q_fname) or q_fname == "index.json":
            raise ValueError(f"index.json quests {q_fname!r} is not a safe plain .json filename")
        q_path = (export_dir / q_fname).resolve()
        if q_path.parent != export_dir.resolve() or (export_dir / q_fname).is_symlink():
            raise ValueError(f"index.json quests {q_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(q_fname)
        quests_doc = _validate_quests_doc(_load_json_strict(q_path), repo_root, q_fname)

    actual_json_files = {p.name for p in export_dir.glob("*.json")}
    unlisted = sorted(actual_json_files - expected_files)
    if unlisted:
        raise ValueError(f"unlisted JSON files in export_dir not declared in index.json: {unlisted}")

    idx_validator = _sub_schema_validator(repo_root, "siteIndex")
    idx_errs = sorted(idx_validator.iter_errors(index_doc), key=lambda err: list(err.absolute_path))
    if idx_errs:
        first_idx = idx_errs[0]
        loc = ".".join(str(p) for p in first_idx.absolute_path) or "<root>"
        raise ValueError(f"index.json failed siteIndex schema at {loc}: {first_idx.message}")

    excluded_entries = list(index_doc.get("excluded_entries") or [])
    idx_counts = index_doc.get("counts")
    if idx_counts is not None and int(idx_counts["excluded_entries"]) != len(excluded_entries):
        raise ValueError(
            f"index.json counts.excluded_entries ({idx_counts['excluded_entries']}) "
            f"disagrees with excluded_entries ({len(excluded_entries)})"
        )
    for item in excluded_entries:
        pid = str(item["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"index.json excluded_entries contains demo paper {pid!r}, which must never reach the site")
    excl_file = index_doc.get("exclusions_file")
    if excl_file is not None:
        if not isinstance(excl_file, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.csv", excl_file):
            raise ValueError(f"index.json exclusions_file {excl_file!r} is not a safe plain .csv filename")
        excl_path = (export_dir / excl_file).resolve()
        if excl_path.parent != export_dir.resolve() or (export_dir / excl_file).is_symlink():
            raise ValueError(f"index.json exclusions_file {excl_file!r} must stay inside export_dir without symlinks")
    legacy_excluded_count = (
        int(idx_counts["legacy_entries_excluded"])
        if idx_counts is not None
        else (int(points_doc["counts"]["entries_left_out"]) if points_doc else 0)
    )

    papers_by_id: dict[str, dict[str, Any]] = {}
    open_sources_by_id: dict[str, dict[str, Any]] = {}
    sa_sources_by_id: dict[str, dict[str, Any]] = {}
    total_claims_on_pages = 0
    total_associated_genes = 0
    total_genes_with_claims = 0

    for d_doc in diseases:
        d_label = f"{d_doc['disease']['name']} ({d_doc['disease']['id']})"
        total_claims_on_pages += int(d_doc["stats"]["claims_from_papers"])
        total_associated_genes += int(d_doc["stats"]["genes_associated"])
        total_genes_with_claims += int(d_doc["coverage"]["genes_with_claims"])

        for p in d_doc["papers"]:
            pid = p["paper_id"]
            raw_journal = p.get("journal")
            journal = raw_journal.strip() if isinstance(raw_journal, str) and raw_journal.strip() else None
            raw_contrib = p.get("contributor")
            contrib = raw_contrib.strip() if isinstance(raw_contrib, str) and raw_contrib.strip() else None
            entry_rel = _safe_entry_rel(p.get("entry_rel"))
            safe_url = _safe_https_url(p.get("url"))
            doi = _normalize_paper_doi(p.get("doi"), safe_url)
            if pid not in papers_by_id:
                papers_by_id[pid] = {
                    "paper_id": pid,
                    "title": p["title"],
                    "year": p["year"],
                    "journal": journal,
                    "contributor": contrib,
                    "entry_rel": entry_rel,
                    "url": safe_url,
                    "doi": doi,
                    "licence": p.get("licence"),
                    "retracted": bool(p["retracted"]),
                    "claims_in_paper": int(p["claims_in_paper"]),
                    "claims_on_exported_pages": int(p["claims_on_page"]),
                    "diseases": [d_label],
                }
            else:
                papers_by_id[pid]["claims_on_exported_pages"] += int(p["claims_on_page"])
                if papers_by_id[pid]["journal"] is None and journal is not None:
                    papers_by_id[pid]["journal"] = journal
                if papers_by_id[pid]["contributor"] is None and contrib is not None:
                    papers_by_id[pid]["contributor"] = contrib
                if papers_by_id[pid]["entry_rel"] is None and entry_rel is not None:
                    papers_by_id[pid]["entry_rel"] = entry_rel
                if papers_by_id[pid]["doi"] is None and doi is not None:
                    papers_by_id[pid]["doi"] = doi
                if d_label not in papers_by_id[pid]["diseases"]:
                    papers_by_id[pid]["diseases"].append(d_label)

        for src in d_doc["sources"]:
            if "open_core" in src["layers"]:
                open_sources_by_id[src["source"]] = src
        if share_alike:
            for sa in d_doc["share_alike_sources"]:
                sa_sources_by_id[sa["source"]] = sa

    if contributors_doc is not None:
        for prof in contributors_doc["contributors"]:
            cname = prof["contributor"]
            for entry in prof["entries"]:
                pid = entry["paper_id"]
                if pid in papers_by_id:
                    if papers_by_id[pid]["contributor"] is None:
                        papers_by_id[pid]["contributor"] = cname
                    if papers_by_id[pid]["entry_rel"] is None:
                        papers_by_id[pid]["entry_rel"] = _safe_entry_rel(entry.get("entry_rel"))

    papers_list = sorted(papers_by_id.values(), key=lambda x: x["paper_id"])
    papers_dir_cand: Path | None = None
    if papers_root is not None:
        cand = Path(papers_root)
        if cand.is_dir() and not cand.is_symlink():
            papers_dir_cand = cand
    else:
        sibling_papers = export_dir.parent / "papers"
        if sibling_papers.is_dir() and not sibling_papers.is_symlink():
            papers_dir_cand = sibling_papers
    if papers_dir_cand is not None:
        _ensure_src_on_path(repo_root)
        from a4b.schema_v02 import safe_yaml_load

        resolved_papers_cand = papers_dir_cand.resolve()
        for p_rec in papers_list:
            if p_rec["doi"] is not None or not p_rec.get("entry_rel"):
                continue
            entry_dir = _safe_entry_dir(papers_dir_cand, resolved_papers_cand, p_rec["entry_rel"])
            if entry_dir is None:
                continue
            paper_yaml = entry_dir / "paper.yaml"
            if paper_yaml.is_file() and not paper_yaml.is_symlink():
                try:
                    p_doc = safe_yaml_load(paper_yaml.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
                    p_doc = None
                if isinstance(p_doc, dict):
                    p_rec["doi"] = _normalize_paper_doi(p_doc.get("doi"))

    total_claims_in_exported_papers = sum(p["claims_in_paper"] for p in papers_list)
    observed_edges = _extract_observed_disease_edges(diseases)
    disease_context_claims = _extract_disease_context_claims(diseases)
    gene_only_claims = _extract_gene_only_claims(diseases)
    disease_open_questions = _extract_disease_open_questions(diseases)

    return {
        "share_alike": share_alike,
        "layers": expected_layers,
        "diseases": diseases,
        "papers": papers_list,
        "open_sources": sorted(open_sources_by_id.values(), key=lambda s: s["source_name"].lower()),
        "share_alike_sources": sorted(sa_sources_by_id.values(), key=lambda s: s["source_name"].lower()),
        "claims_map": claims_map_doc,
        "points": points_doc,
        "contributors": contributors_doc,
        "paper_reviews": paper_reviews,
        "quests": quests_doc,
        "excluded_entries": excluded_entries,
        "observed_disease_edges": observed_edges,
        "disease_context_claims": disease_context_claims,
        "gene_only_claims": gene_only_claims,
        "disease_open_questions": disease_open_questions,
        "counts": {
            "diseases_exported": len(diseases),
            "papers_in_export": len(papers_list),
            "claims_on_exported_pages": total_claims_on_pages,
            "claims_in_exported_papers": total_claims_in_exported_papers,
            "associated_genes_open_core": total_associated_genes,
            "associated_genes_with_claims": total_genes_with_claims,
            "claims_map_links": int(claims_map_doc["counts"]["links"]) if claims_map_doc else 0,
            "claims_map_edges": int(claims_map_doc["counts"]["edge"]) if claims_map_doc else 0,
            "contributors_with_points": int(points_doc["counts"]["contributors"]) if points_doc else 0,
            "total_points": int(points_doc["counts"]["points"]) if points_doc else 0,
            "excluded_entries": len(excluded_entries),
            "legacy_entries_excluded": legacy_excluded_count,
        },
    }


def load_validated_walkthrough(repo_root: Path) -> dict[str, Any]:
    """Validate the invented KAN-163 v0.2 fixture at build time so the walkthrough stays true to the real check."""
    _ensure_src_on_path(repo_root)
    from a4b.grounding import check_closed_access_grounding, check_quote_grounding
    from a4b.schema_v02 import entry_marks, validate_entry

    entry_dir = repo_root / "tests" / "fixtures" / "kan163_walkthrough_entry"
    text_path = repo_root / "tests" / "fixtures" / "kan163_walkthrough_text.txt"
    if not entry_dir.is_dir() or not text_path.is_file():
        raise FileNotFoundError("KAN-163 walkthrough fixture missing under tests/fixtures/")

    errors = validate_entry(entry_dir, repo_root=repo_root, skip_registry=False)
    if errors:
        raise ValueError(f"KAN-163 walkthrough fixture failed schema_v02 validation: {errors[0]}")

    docs = {
        name: yaml.safe_load((entry_dir / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    marks = entry_marks(docs)
    if marks:
        raise ValueError(f"KAN-163 walkthrough fixture produced unexpected marks: {marks[0]}")

    text = text_path.read_text(encoding="utf-8")
    for claim in docs["claims"]["claims"]:
        loc = claim["locator"]
        if claim["rests_on"] in ("text", "both"):
            sha = loc.get("sentence_sha256")
            anchor = loc.get("short_anchor")
            if not sha or not check_closed_access_grounding(sha, anchor, text):
                raise ValueError(f"KAN-163 walkthrough claim {claim['claim_id']} failed sentence_sha256 grounding")
    for mdl in docs["experiments"]["models"]:
        for md in mdl["models_disease"]:
            if not check_quote_grounding(md["quote"], text):
                raise ValueError(f"KAN-163 walkthrough model {mdl['model_id']} quote not grounded in fixture text")

    return docs


def _is_observational_link(lk: dict[str, Any]) -> bool:
    return not bool(lk["directed"])


_PRIORITY_MAP_STAT_KEYS = (
    ("pearson_r", "r"),
    ("spearman_r", "rho"),
    ("r", "r"),
    ("rho", "rho"),
    ("r_squared", "R2"),
    ("fold_change", "FC"),
    ("log2_fold_change", "log2FC"),
    ("log2fc", "log2FC"),
    ("effect", "effect"),
    ("effect_size", "effect"),
    ("beta", "beta"),
    ("odds_ratio", "OR"),
    ("hazard_ratio", "HR"),
    ("auc", "AUC"),
    ("c_index", "C-index"),
    ("p_value", "p"),
    ("p_adjust", "adj. p"),
    ("adjusted_p_value", "adj. p"),
    ("p_value_adjusted", "adj. p"),
    ("fdr", "FDR"),
    ("q_value", "q"),
)
_SKIP_FALLBACK_STAT_KEYS = frozenset({"read_from_figure", "approximate"})


def _claim_direction_text(cl: dict[str, Any], *, directed: bool) -> str:
    return _shared_claim_direction_text(cl.get("direction"), cl.get("direction_label"), directed=directed)


def _can_render_claim_quote(paper: dict[str, Any], cl: dict[str, Any]) -> bool:
    """Fail-closed check: only render verbatim quotes on verified `open_access_reuse` claims without `quote_withheld`."""
    if cl.get("quote_withheld"):
        return False
    p_status = paper.get("access_status")
    if p_status != "open_access_reuse":
        return False
    c_status = cl.get("access_status")
    if c_status is not None and c_status != "open_access_reuse":
        return False
    q = cl.get("quote")
    return isinstance(q, str) and bool(q.strip())


def _fmt_stat_scalar(val: Any) -> str | None:
    if isinstance(val, bool):
        return "yes" if val else "no"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            return None
        return f"{val:.4g}"
    if isinstance(val, str):
        s = " ".join(val.split()).strip()
        return s or None
    return None


def _fmt_stat_entry(label: str, val: Any) -> str | None:
    if isinstance(val, dict):
        if "value" in val and "relation" in val:
            num = _fmt_stat_scalar(val.get("value"))
            if num is None:
                return None
            op = {"below": "<", "above": ">", "equal": "="}.get(str(val.get("relation") or "equal"), "=")
            return f"{label} {op} {num}"
        if "low" in val and "high" in val:
            lo = _fmt_stat_scalar(val.get("low"))
            hi = _fmt_stat_scalar(val.get("high"))
            if lo is None or hi is None:
                return None
            lvl = _fmt_stat_scalar(val.get("level"))
            prefix = f"{lvl}% CI" if lvl else "CI"
            return f"{prefix} [{lo}, {hi}]"
        return None
    s = _fmt_stat_scalar(val)
    return f"{label} = {s}" if s is not None else None


def _format_reported_stats_summary(stats: Any, *, limit: int = 4) -> str:
    if not isinstance(stats, dict) or not stats:
        return ""
    items: list[str] = []
    seen: set[str] = set()
    for key, label in _PRIORITY_MAP_STAT_KEYS:
        if key in stats and stats[key] not in (None, ""):
            formatted = _fmt_stat_entry(label, stats[key])
            if formatted:
                items.append(formatted)
                seen.add(key)
        if len(items) >= limit:
            break
    if len(items) < limit and "ci" in stats and "ci" not in seen:
        formatted = _fmt_stat_entry("CI", stats["ci"])
        if formatted:
            items.append(formatted)
            seen.add("ci")
    if len(items) < limit:
        for key in sorted(stats):
            if key in seen or key in _SKIP_FALLBACK_STAT_KEYS:
                continue
            val = stats[key]
            if val in (None, ""):
                continue
            formatted = _fmt_stat_entry(str(key).replace("_", " "), val)
            if formatted:
                items.append(formatted)
            if len(items) >= limit:
                break
    return " \u00b7 ".join(items)


def _render_claim_evidence_details(paper: dict[str, Any], cl: dict[str, Any]) -> str:
    show_quote = _can_render_claim_quote(paper, cl)
    stats_txt = _format_reported_stats_summary(cl.get("reported_stats"))
    if not show_quote and not stats_txt:
        return ""
    loc = cl.get("locator")
    loc_parts: list[str] = []
    if isinstance(loc, dict):
        for field in ("section", "figure_or_table"):
            raw = loc.get(field)
            if isinstance(raw, str) and raw.strip():
                loc_parts.append(" ".join(raw.split()).strip())
    loc_txt = " \u00b7 ".join(loc_parts)
    body_parts: list[str] = []
    if show_quote:
        q_txt = " ".join(str(cl["quote"]).split()).strip()
        body_parts.append(f'<blockquote class="claim-evidence-quote">&ldquo;{e(q_txt)}&rdquo;</blockquote>')
    meta_bits = [b for b in (loc_txt, stats_txt) if b]
    if meta_bits:
        body_parts.append(f'<div class="claim-evidence-meta muted">{e(" · ".join(meta_bits))}</div>')
    return (
        '<details class="claim-evidence-details">'
        "<summary>Evidence</summary>"
        f'<div class="claim-evidence-body">{"".join(body_parts)}</div>'
        "</details>"
    )


def _map_link_sort_key(lk: dict[str, Any], nodes_by_id: dict[str, dict[str, Any]]) -> tuple[Any, ...]:
    src = nodes_by_id[lk["source"]]
    tgt = nodes_by_id[lk["target"]]
    n_papers = int(lk["n_papers"])
    n_claims = int(lk["n_claims"])
    max_end_papers = max(int(src["n_papers"]), int(tgt["n_papers"]))
    sum_end_claims = int(src["n_claims"]) + int(tgt["n_claims"])
    return (
        0 if n_papers >= 2 else 1,
        0 if lk["status"] == "edge" else 1,
        -n_papers,
        -n_claims,
        -max_end_papers,
        -sum_end_claims,
        src["label"].lower(),
        tgt["label"].lower(),
        str(lk["key"]),
    )


def _select_map_preview_links(
    links: list[dict[str, Any]],
    nodes_by_id: dict[str, dict[str, Any]],
    cap: int = MAP_PREVIEW_LINK_CAP,
) -> tuple[list[dict[str, Any]], bool]:
    """Sort multi-paper links first and cap rendered links to `cap` for fast map previews."""
    ordered = sorted(links, key=lambda lk: _map_link_sort_key(lk, nodes_by_id))
    return ordered[:cap], len(ordered) > cap


def _multi_paper_clause(n_edges: int) -> str:
    """Wording for the multi-paper edge count; empty while there are none."""
    return f"{n_edges:,} multi-paper {_plural(n_edges, 'edge')}" if n_edges > 0 else ""


def _select_focal_nodes(
    links: list[dict[str, Any]],
    nodes_by_id: dict[str, dict[str, Any]],
    limit: int = 18,
    max_papers: int = 6,
) -> list[str]:
    """Pick connected nodes from several papers: each top paper (by link count) adds its strongest link and grows a
    little, at most about a third of the nodes per paper when three or more papers are present. Every chosen node
    shares a link with another chosen node."""
    if not links:
        return []
    ordered = sorted(links, key=lambda lk: _map_link_sort_key(lk, nodes_by_id))
    by_paper: dict[str, list[dict[str, Any]]] = {}
    for lk in ordered:
        for p in lk["papers"]:
            by_paper.setdefault(p["paper_id"], []).append(lk)
    top = sorted(by_paper, key=lambda pid: (-len(by_paper[pid]), pid))[:max_papers]
    cap = max(math.ceil(limit / 3), math.ceil(limit / len(top))) if top else limit

    selected: list[str] = []
    chosen: set[str] = set()
    added_by: dict[str, int] = {pid: 0 for pid in top}

    def add(nid: str, pid: str) -> None:
        chosen.add(nid)
        selected.append(nid)
        added_by[pid] += 1

    for pid in top:
        if len(selected) >= limit:
            break
        for lk in by_paper[pid]:
            fresh = [n for n in (lk["source"], lk["target"]) if n not in chosen]
            if fresh and added_by[pid] + len(fresh) <= cap and len(selected) + len(fresh) <= limit:
                for n in fresh:
                    add(n, pid)
                break

    def weight(lk: dict[str, Any]) -> int:
        return 2 if lk["status"] == "edge" else 1

    grew = True
    while grew and len(selected) < limit:
        grew = False
        for pid in top:
            if len(selected) >= limit:
                break
            if added_by[pid] >= cap:
                continue
            scores: dict[str, int] = {}
            for lk in by_paper[pid]:
                for here, there in ((lk["source"], lk["target"]), (lk["target"], lk["source"])):
                    if here in chosen and there not in chosen:
                        scores[there] = scores.get(there, 0) + weight(lk)
            if not scores:
                continue
            best = max(
                scores,
                key=lambda nid: (
                    scores[nid],
                    int(nodes_by_id[nid]["n_papers"]),
                    int(nodes_by_id[nid]["n_claims"]),
                    nodes_by_id[nid]["label"].lower(),
                    nid,
                ),
            )
            add(best, pid)
            grew = True
    return selected


def _focal_display_labels(selected_ids: list[str], nodes_by_id: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Node labels, with a short kind or ID tail added when two drawn nodes share a label."""
    by_label: dict[str, list[str]] = {}
    for nid in selected_ids:
        by_label.setdefault(nodes_by_id[nid]["label"], []).append(nid)
    out = {nid: nodes_by_id[nid]["label"] for nid in selected_ids}
    for label, ids in by_label.items():
        if len(ids) < 2:
            continue
        kinds = {}
        for nid in ids:
            parts = nid.split(":")
            kinds[nid] = parts[1] if re.fullmatch(r"PMC\d+", parts[0]) and len(parts) > 1 else parts[0]
        unique = len(set(kinds.values())) == len(ids)
        for nid in ids:
            tail = "" if unique else " " + str(nodes_by_id[nid]["key"])[-4:]
            out[nid] = f"{label} ({kinds[nid]}{tail})"
    return out


def _order_focal_ring(selected_ids: list[str], drawn_links: list[dict[str, Any]]) -> list[str]:
    """Ring order with each connected cluster in consecutive positions, its best-connected node in the middle."""
    position = {nid: i for i, nid in enumerate(selected_ids)}
    adjacency: dict[str, list[str]] = {nid: [] for nid in selected_ids}
    for lk in drawn_links:
        adjacency[lk["source"]].append(lk["target"])
        adjacency[lk["target"]].append(lk["source"])
    clusters: list[list[str]] = []
    seen: set[str] = set()
    for start in selected_ids:
        if start in seen:
            continue
        seen.add(start)
        members = [start]
        for nid in members:
            for other in adjacency[nid]:
                if other not in seen:
                    seen.add(other)
                    members.append(other)
        clusters.append(members)
    clusters.sort(key=lambda c: (-len(c), position[c[0]]))
    ring: list[str] = []
    for members in clusters:
        hub = max(members, key=lambda nid: (len(set(adjacency[nid])), -position[nid]))
        order = [hub]
        for nid in order:
            for other in sorted(set(adjacency[nid]), key=lambda n: position[n]):
                if other not in order:
                    order.append(other)
        rest = order[1:]
        ring += rest[1::2][::-1] + [hub] + rest[0::2]
    return ring


def _wrap_focal_label(label: str, width: int = 22, max_lines: int = 2) -> list[str]:
    lines: list[str] = []
    for word in str(label).split():
        if lines and len(lines[-1]) + 1 + len(word) <= width and len(lines) <= max_lines:
            lines[-1] += " " + word
        else:
            lines.append(word)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1 :])]
    return [_shorten(ln, width + 4) for ln in lines] or [""]


def _render_claims_map_focal_svg(
    cm: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
    links: list[dict[str, Any]] | None = None,
) -> str:
    """Render a quiet, legible SVG subgraph of connected, highly linked nodes (edges bold, claims thin)."""
    links = cm["links"] if links is None else links
    selected_ids = _select_focal_nodes(links, nodes_by_id)
    n_sel = len(selected_ids)
    if n_sel == 0:
        return ""
    seen_sel = set(selected_ids)
    display_labels = _focal_display_labels(selected_ids, nodes_by_id)
    drawn_links = [lk for lk in links if lk["source"] in seen_sel and lk["target"] in seen_sel]
    selected_ids = _order_focal_ring(selected_ids, drawn_links)

    # Deterministic elliptical ring layout with generous label margins
    cx, cy = 500.0, 195.0
    rx, ry = 300.0, 118.0
    coords: dict[str, tuple[float, float]] = {}
    for i, nid in enumerate(selected_ids):
        angle = -math.pi / 2.0 + (2.0 * math.pi * i) / n_sel
        coords[nid] = (cx + rx * math.cos(angle), cy + ry * math.sin(angle))

    svg_lines: list[str] = []
    for lk in drawn_links:
        x1, y1 = coords[lk["source"]]
        x2, y2 = coords[lk["target"]]
        obs = _is_observational_link(lk)
        if lk["status"] == "edge":
            dash = ' stroke-dasharray="7,3"' if obs else ""
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'style="stroke:var(--accent)" stroke-width="2.8" opacity="0.92"{dash}/>'
            )
        else:
            dash = ' stroke-dasharray="4,4"' if obs else ""
            svg_lines.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'style="stroke:var(--accent-secondary)" stroke-width="1.35" opacity="0.62"{dash}/>'
            )

    edge_endpoints = {
        end_id
        for lk in drawn_links
        if lk["status"] == "edge"
        for end_id in (lk["source"], lk["target"])
    }

    svg_nodes: list[str] = []
    for nid in selected_ids:
        nd = nodes_by_id[nid]
        x, y = coords[nid]
        r = 7.5 if nid in edge_endpoints else 5.5
        stroke_var = "var(--accent)" if nid in edge_endpoints else "var(--accent-secondary)"
        fill_var = "var(--pos-bg)" if nid in edge_endpoints else "var(--bg-surface)"
        anchor = "start" if x >= cx + 18 else ("end" if x <= cx - 18 else "middle")
        dx = 11.0 if anchor == "start" else (-11.0 if anchor == "end" else 0.0)
        full_label = display_labels[nid]
        lines = _wrap_focal_label(full_label)
        line_h = 15.0
        if anchor == "middle":
            first_y = y - 11.0 - line_h * (len(lines) - 1) if y < cy else y + 19.0
        else:
            first_y = y + 4.5 - line_h * (len(lines) - 1) / 2.0
        tspans = "".join(
            f'<tspan x="{x + dx:.1f}" y="{first_y + i * line_h:.1f}">{e(ln)}</tspan>'
            for i, ln in enumerate(lines)
        )
        node_id_attr = (
            f' data-cmap-node-id="{e(nd["id"])}"'
            if nd.get("has_registry_id") and _is_valid_api_node_id(nd.get("id"))
            else ""
        )
        svg_nodes.append(
            f'<g class="cmap-node-group" data-cmap-node-label="{e(nd["label"])}"{node_id_attr}>'
            f'<title>{e(full_label)}</title>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" style="fill:{fill_var};stroke:{stroke_var}" stroke-width="1.8"/>'
            f'<text text-anchor="{anchor}" font-size="13" style="fill:var(--ink-primary)">{tspans}</text>'
            f"</g>"
        )

    edge_legend = (
        '<span><span class="legend-swatch-edge"></span>Edge: 2+ independent papers</span>'
        if edge_endpoints
        else ""
    )
    return f"""
    <div class="claims-graph-stage">
      <h3>Focal overview ({n_sel} connected nodes; click any node to filter)</h3>
      <div class="claims-graph-scroll" role="region" aria-label="Overview graph, scrolls sideways on narrow screens" tabindex="0">
        <svg class="map-svg claims-focal-svg" viewBox="0 0 1000 390" role="img" aria-label="Quiet overview graph of top connected claim entities">
          {''.join(svg_lines)}
          {''.join(svg_nodes)}
        </svg>
      </div>
      <div class="claims-graph-legend">
        {edge_legend}
        <span><span class="legend-swatch-claim"></span>Single-paper claim</span>
        <span><span class="legend-swatch-obs"></span>Association (no direction)</span>
      </div>
    </div>
    """


def _render_observed_disease_section(observed_edges: list[dict[str, Any]]) -> str:
    """Render disease-page observed edges (`observed: true`) with their exact plain-language label."""
    if not observed_edges:
        return ""

    shown_edges = observed_edges[:MAP_OBSERVED_EDGE_CAP]
    rows_html = []
    for row in shown_edges:
        claim_ids = row["claim_ids"]
        if claim_ids:
            shown_cids = claim_ids[:MAP_OBSERVED_CLAIMS_PER_ROW]
            cids_txt = ", ".join(shown_cids)
            if len(claim_ids) > MAP_OBSERVED_CLAIMS_PER_ROW:
                cids_txt += f" (+{len(claim_ids) - MAP_OBSERVED_CLAIMS_PER_ROW:,} more in export JSON)"
        else:
            cids_txt = "linked claim"
        match_note = (
            f' <span class="muted">({e(row["disease_match_label"])})</span>'
            if row.get("disease_match_label")
            else ""
        )
        rows_html.append(
            f"""<tr>
              <td><strong>{e(row['disease_name'])}</strong> <span class="code-id muted">{e(row['disease_id'])}</span></td>
              <td>{e(row['source_label'])} &rarr; <strong>{e(row['target_label'])}</strong></td>
              <td class="code-id">{e(cids_txt)}</td>
              <td><span class="obs-tag">Observed in disease</span>: {e(row['plain_label'])}{match_note}</td>
            </tr>"""
        )

    overflow_note = ""
    if len(observed_edges) > MAP_OBSERVED_EDGE_CAP:
        overflow_note = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-2);">'
            f"Showing {len(shown_edges):,} of {len(observed_edges):,} observed disease links "
            f"(full list in the exported disease JSON files).</p>"
        )

    return f"""
    <section id="disease-observed" class="page-section">
      <div class="section-head">
        <h2>Claims beside public data ({len(observed_edges):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">{e(OBSERVED_IN_DISEASE_LABEL)}</span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Disease view</th>
              <th>Paper to gene link</th>
              <th>Claims</th>
              <th>Meaning</th>
            </tr>
          </thead>
          <tbody>
            {''.join(rows_html)}
          </tbody>
        </table>
      </div>
      {overflow_note}
    </section>
    """


def _render_disease_context_section(context_claims: list[dict[str, Any]]) -> str:
    """Render graded context.disease_state claims separately from direct disease-gene links."""
    if not context_claims:
        return ""
    shown = context_claims[:MAP_OBSERVED_EDGE_CAP]
    rows_html = []
    for row in shown:
        match_txt = (
            f"{row['disease_match_label']} ({row['matched_label']})"
            if row.get("matched_label")
            else row["disease_match_label"]
        )
        rows_html.append(
            f"""<tr>
              <td><strong>{e(row['disease_name'])}</strong> <span class="code-id muted">{e(row['disease_id'])}</span></td>
              <td class="code-id">{e(row['claim_id'])}</td>
              <td>{e(row['sentence'])}</td>
              <td><span class="obs-tag">{e(row['grade_label'])}</span> <span class="muted">({e(match_txt)})</span></td>
            </tr>"""
        )
    overflow_note = ""
    if len(context_claims) > MAP_OBSERVED_EDGE_CAP:
        overflow_note = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-2);">'
            f"Showing {len(shown):,} of {len(context_claims):,} disease-context claims "
            f"(full list in the exported disease JSON files).</p>"
        )
    return f"""
    <section id="disease-context-claims" class="page-section">
      <div class="section-head">
        <h2>Disease-context claims ({len(context_claims):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Linked via sample disease context (context.disease_state), kept separate from direct disease-gene perturbation counts</span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Disease view</th>
              <th>Claim ID</th>
              <th>Claim</th>
              <th>Link grade</th>
            </tr>
          </thead>
          <tbody>
            {''.join(rows_html)}
          </tbody>
        </table>
      </div>
      {overflow_note}
    </section>
    """


def _render_gene_only_section(gene_only_claims: list[dict[str, Any]]) -> str:
    """Render weaker gene-only claims (no disease on record) separately from direct disease links."""
    if not gene_only_claims:
        return ""
    n_go_claims = len({row["claim_id"] for row in gene_only_claims})
    shown = gene_only_claims[:MAP_OBSERVED_EDGE_CAP]
    rows_html = []
    for row in shown:
        srcs = ", ".join(row.get("source_names") or [])
        gene_txt = f"{row['human_gene_symbol']} ({row['human_gene_id']})"
        grade_detail = f"{row['grade_label']}; {srcs}" if srcs else row["grade_label"]
        status_tag = (
            f' <span class="obs-tag">{e(row["claim_status_label"])}</span>'
            if row.get("claim_status_label")
            else ""
        )
        retracted_tag = (
            ' <span class="obs-tag">the paper has been retracted</span>'
            if row.get("paper_retracted")
            else ""
        )
        rows_html.append(
            f"""<tr>
              <td><strong>{e(row['disease_name'])}</strong> <span class="code-id muted">{e(row['disease_id'])}</span></td>
              <td class="code-id">{e(row['claim_id'])}</td>
              <td>{e(row['sentence'])}</td>
              <td><span class="obs-tag">{e(row['disease_link_label'])}</span>{status_tag}{retracted_tag} <span class="muted">{e(gene_txt)} &mdash; {e(grade_detail)}</span></td>
            </tr>"""
        )
    overflow_note = ""
    if len(gene_only_claims) > MAP_OBSERVED_EDGE_CAP:
        overflow_note = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-2);">'
            f"Showing {len(shown):,} of {len(gene_only_claims):,} gene-only claims "
            f"(full list in the exported disease JSON files).</p>"
        )
    return f"""
    <section id="gene-only-claims" class="page-section">
      <div class="section-head">
        <h2>Gene-only claims (no disease on record) ({n_go_claims:,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Perturbed disease genes with curated genetic evidence and no disease recorded on context, kept separate from direct disease-linked counts</span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Disease view</th>
              <th>Claim ID</th>
              <th>Claim</th>
              <th>Link grade</th>
            </tr>
          </thead>
          <tbody>
            {''.join(rows_html)}
          </tbody>
        </table>
      </div>
      {overflow_note}
    </section>
    """


def _render_disease_open_questions_section(open_questions: list[dict[str, Any]]) -> str:
    """Render per-disease author-stated open questions."""
    if not open_questions:
        return ""
    rows_html = [
        f"""<tr>
              <td><strong>{e(row['disease_name'])}</strong> <span class="code-id muted">{e(row['disease_id'])}</span></td>
              <td class="code-id">{e(row['claim_id'])}</td>
              <td class="code-id">{e(row['paper_id'])}</td>
              <td>{e(row['sentence'])}</td>
              <td class="muted">{e(row['where'])}</td>
            </tr>"""
        for row in open_questions
    ]
    return f"""
    <section id="disease-open-questions" class="page-section">
      <div class="section-head">
        <h2>Open questions by disease ({len(open_questions):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Author-stated unsolved questions recorded per disease (never counted as directional finding support)</span>
      </div>
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Disease</th>
              <th>Claim ID</th>
              <th>Paper</th>
              <th>Open question</th>
              <th>Location</th>
            </tr>
          </thead>
          <tbody>
            {''.join(rows_html)}
          </tbody>
        </table>
      </div>
    </section>
    """


_UNDISCLOSED_MODEL_VALUES = frozenset(
    {
        "",
        "undisclosed",
        "not disclosed",
        "not exposed",
        "not exposed by client",
        "not exposed by tool",
        "not exposed by agent",
        "not exposed to agent",
        "not provided",
        "not reported",
        "not specified",
        "not available",
        "not known",
        "unknown",
        "unknown model",
        "model unknown",
        "default",
        "n a",
        "na",
        "none",
        "null",
        "nil",
        "unspecified",
        "unavailable",
        "redacted",
        "withheld",
        "hidden",
        "omitted",
        "tbd",
        "antigravity",
        "agy",
        "agy cli",
        "claude code",
        "cursor",
        "windsurf",
    }
)

_MODEL_QUANT_SUFFIX_RE = re.compile(
    r"(?:[-_:]q\d+(?:_[a-z0-9]+)*|[-_:](?:fp16|bf16|int[48]|awq|gptq|gguf))$",
    re.IGNORECASE,
)
_MODEL_CONTEXT_SUFFIX_RE = re.compile(r"\[\d+[km]\]$", re.IGNORECASE)
_TWO_MODEL_SPLIT_RE = re.compile(
    r"\s*(?:\+|,|;|->|\s+/\s+|\s+&\s+|\s+(?:and|plus|with|then)\s+)\s*",
    re.IGNORECASE,
)


def _is_undisclosed_model_text(text: str) -> bool:
    low = text.strip().lower()
    if not low or low == "<model>":
        return True
    norm = re.sub(r"[^a-z0-9]+", " ", low).strip()
    return (
        not norm
        or norm in _UNDISCLOSED_MODEL_VALUES
        or norm.startswith(("undisclosed ", "not disclosed ", "not exposed "))
    )


def _classify_model(raw_model: Any) -> dict[str, Any]:
    """Classify a self-reported model string into maker (`MODEL_FAMILIES`) and optional canonical label."""
    if not isinstance(raw_model, str):
        return {"maker": "Undisclosed", "label": None, "unlisted_raw": None}
    raw = raw_model.strip()
    if _is_undisclosed_model_text(raw):
        return {"maker": "Undisclosed", "label": None, "unlisted_raw": None}

    first = _TWO_MODEL_SPLIT_RE.split(raw, maxsplit=1)[0].strip()
    first = re.sub(r"\s*\([^)]*\)\s*$", "", first).strip()
    first = re.sub(r"^(?:entry|primary|main)\s*:\s*", "", first, flags=re.IGNORECASE).strip()
    if not first:
        first = raw
    if _is_undisclosed_model_text(first):
        return {"maker": "Undisclosed", "label": None, "unlisted_raw": None}

    cleaned = _MODEL_CONTEXT_SUFFIX_RE.sub("", first.lower()).strip()
    cleaned = _MODEL_QUANT_SUFFIX_RE.sub("", cleaned).strip()
    norm_key = re.sub(r"[\s_.:-]+", " ", cleaned).strip()
    known = _KNOWN_MODEL_BY_KEY.get(norm_key)
    if known is not None:
        maker, label = known
        return {"maker": maker, "label": label, "unlisted_raw": None}

    norm_tokens = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    if re.search(r"(?:^|\s)(?:claude|opus|sonnet|haiku|fable)(?:\d|\s|$)", norm_tokens):
        label = "version not given" if norm_tokens in {"claude", "anthropic", "anthropic claude"} else "unlisted version"
        return {"maker": "Claude", "label": label, "unlisted_raw": raw}
    if re.search(r"(?:^|\s)gemini(?:\d|\s|$)", norm_tokens):
        label = "version not given" if norm_tokens in {"gemini", "google gemini"} else "unlisted version"
        return {"maker": "Gemini", "label": label, "unlisted_raw": raw}
    if re.search(r"(?:^|\s)(?:gpt(?:\d|\s|$)|codex(?:\s|$)|o[134](?:\s|$))", norm_tokens):
        label = "version not given" if norm_tokens in {"gpt", "openai", "openai gpt"} else "unlisted version"
        return {"maker": "GPT", "label": label, "unlisted_raw": raw}
    if re.search(r"(?:^|\s)qwen(?:\d|\s|$)", norm_tokens):
        label = "version not given" if norm_tokens == "qwen" else "unlisted version"
        return {"maker": "Qwen", "label": label, "unlisted_raw": raw}

    return {"maker": "Other", "label": None, "unlisted_raw": raw}


def _classify_model_family(raw_model: Any) -> str:
    """Group self-reported model strings into canonical maker/bucket (`Claude`, `Gemini`, `GPT`, `Qwen`, `Undisclosed`, `Other`)."""
    return str(_classify_model(raw_model)["maker"])


def _format_provenance_labels(raw_prov: Any) -> tuple[str | None, str | None]:
    """Return display-safe `(agent_label, model_label)` using only canonical bucket/table labels."""
    if not isinstance(raw_prov, dict):
        return None, None
    agent_label = _classify_agent_tool(raw_prov.get("agent")) if raw_prov.get("agent") is not None else None
    cls = _classify_model(raw_prov.get("model"))
    fam = cls["maker"]
    lbl = cls["label"]
    if lbl in ("unlisted version", "version not given"):
        model_label = f"{fam} ({lbl})"
    elif lbl:
        model_label = lbl
    else:
        model_label = fam
    return agent_label, model_label


def _classify_agent_tool(raw_agent: Any) -> str:
    """Group self-reported agent tool names into clean canonical labels."""
    if not isinstance(raw_agent, str) or not raw_agent.strip():
        return "Other"
    low = raw_agent.strip().lower()
    if "claude" in low:
        return "Claude Code"
    if "antigravity" in low or re.search(r"(?:^|[^a-z0-9])agy(?:$|[^a-z0-9])", low):
        return "Antigravity (agy)"
    if "codex" in low:
        return "Codex"
    if "chatgpt" in low:
        return "ChatGPT"
    return "Other"


def _resolve_papers_root(
    exp_path: Path,
    repo_root: Path,
    papers_root: str | Path | None = None,
) -> Path | None:
    """Resolve `papers_root` safely without failing when absent in synthetic export-only builds."""
    if papers_root is not None:
        cand = Path(papers_root)
        return None if (cand.is_symlink() or not cand.is_dir()) else cand
    sibling = exp_path.parent / "papers"
    if sibling.is_dir() and not sibling.is_symlink():
        return sibling
    default_dir = repo_root / "papers"
    if default_dir.is_dir() and not default_dir.is_symlink():
        return default_dir
    return None


def _safe_entry_dir(papers_root: Path, resolved_root: Path, entry_rel: str | None) -> Path | None:
    """Resolve a validated `papers/<shard>/<paper_id>` directory safely inside `resolved_root` without symlinks."""
    clean_rel = _safe_entry_rel(entry_rel)
    if clean_rel is None:
        return None
    sub = clean_rel[len("papers/"):]
    parts = sub.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    cur = papers_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink() or not cur.exists():
            return None
    if not cur.is_dir():
        return None
    resolved_cur = cur.resolve()
    if not resolved_cur.is_relative_to(resolved_root) or resolved_cur == resolved_root:
        return None
    return cur


def _count_figure_papers(depth_counts: dict[str, int] | None) -> int:
    if not depth_counts:
        return 0
    return sum(int(depth_counts.get(k, 0)) for k in DEPTH_LABELS if "Figures" in k)


DEPTH_LABELS = (
    "Text + Figures + Data (Reproduced)",
    "Text + Data (Reproduced)",
    "Text + Figures + Data",
    "Text + Data",
    "Text + Figures",
    "Text",
)


def _load_papers_metadata(
    export: dict[str, Any],
    papers_root: Path | None,
    repo_root: Path,
) -> dict[str, Any]:
    """Safely inspect `claims.yaml` (`rests_on`), `paper.yaml` (`provenance`), and `data.yaml` for validated exported papers."""
    _ensure_src_on_path(repo_root)
    from a4b.data_tables import check_data_entry
    from a4b.schema_v02 import safe_yaml_load

    schema_root = (
        repo_root
        if (repo_root / "schema" / "data_v0.1" / "data.schema.json").is_file()
        else _repo_root()
    )

    paper_refs: dict[str, dict[str, Any]] = {}
    for p in export.get("papers", []):
        pid = str(p["paper_id"])
        paper_refs[pid] = {
            "paper_id": pid,
            "entry_rel": _safe_entry_rel(p.get("entry_rel")),
            "contributor": p.get("contributor"),
            "in_export_papers": True,
        }
    if export.get("contributors") is not None:
        for prof in export["contributors"].get("contributors", []):
            cname = prof.get("contributor")
            for entry in prof.get("entries", []):
                pid = str(entry["paper_id"])
                erel = _safe_entry_rel(entry.get("entry_rel"))
                if pid not in paper_refs:
                    paper_refs[pid] = {
                        "paper_id": pid,
                        "entry_rel": erel,
                        "contributor": cname,
                        "in_export_papers": False,
                    }
                else:
                    if paper_refs[pid]["entry_rel"] is None and erel is not None:
                        paper_refs[pid]["entry_rel"] = erel
                    if paper_refs[pid]["contributor"] is None and cname is not None:
                        paper_refs[pid]["contributor"] = cname

    resolved_root = papers_root.resolve() if papers_root is not None and papers_root.is_dir() and not papers_root.is_symlink() else None
    by_paper: dict[str, dict[str, Any]] = {}
    unreadable_entries: list[dict[str, str]] = []
    overall = {
        "depth_counts": {k: 0 for k in DEPTH_LABELS},
        "provenance_papers": 0,
        "model_counts": {m: 0 for m in MODEL_FAMILIES},
        "model_detail_counts": {m: {} for m in MODEL_FAMILIES},
        "agent_counts": {a: 0 for a in AGENT_TOOLS},
        "unreadable_entries": unreadable_entries,
    }
    unlisted_models: dict[str, int] = {}
    by_contributor_cf: dict[str, dict[str, Any]] = {}

    def _contrib_bucket(name: str) -> dict[str, Any]:
        return by_contributor_cf.setdefault(
            name.casefold(),
            {
                "depth_counts": {k: 0 for k in DEPTH_LABELS},
                "provenance_papers": 0,
                "model_counts": {m: 0 for m in MODEL_FAMILIES},
                "model_detail_counts": {m: {} for m in MODEL_FAMILIES},
                "agent_counts": {a: 0 for a in AGENT_TOOLS},
                "unreadable_entries": [],
            },
        )

    for pid, ref in paper_refs.items():
        depth = "Text"
        total_claims = 0
        figure_claims = 0
        has_provenance = False
        model_family: str | None = None
        model_label: str | None = None
        unlisted_raw: str | None = None
        agent_tool: str | None = None
        paper_doi: str | None = None
        entry_errors: list[dict[str, str]] = []

        if papers_root is not None and resolved_root is not None and ref["entry_rel"]:
            entry_dir = _safe_entry_dir(papers_root, resolved_root, ref["entry_rel"])
            if entry_dir is not None:
                claims_path = entry_dir / "claims.yaml"
                if claims_path.is_file() and not claims_path.is_symlink():
                    try:
                        c_doc = safe_yaml_load(claims_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
                        c_doc = None
                        entry_errors.append({"paper_id": pid, "file": "claims.yaml", "reason": "unreadable_yaml"})
                    else:
                        if not isinstance(c_doc, dict):
                            entry_errors.append({"paper_id": pid, "file": "claims.yaml", "reason": "invalid_structure"})
                        else:
                            raw_claims = c_doc.get("claims")
                            if raw_claims is None:
                                pass
                            elif isinstance(raw_claims, list):
                                finding_claims = [
                                    cl
                                    for cl in raw_claims
                                    if not (isinstance(cl, dict) and cl.get("claim_type") == "open_question")
                                ]
                                total_claims = len(finding_claims)
                                figure_claims = sum(
                                    1
                                    for cl in finding_claims
                                    if isinstance(cl, dict) and cl.get("rests_on") in ("figure", "both")
                                )
                                if figure_claims > 0:
                                    depth = "Text + Figures"
                            else:
                                entry_errors.append({"paper_id": pid, "file": "claims.yaml", "reason": "invalid_structure"})

                paper_path = entry_dir / "paper.yaml"
                if paper_path.is_file() and not paper_path.is_symlink():
                    try:
                        p_doc = safe_yaml_load(paper_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
                        p_doc = None
                        entry_errors.append({"paper_id": pid, "file": "paper.yaml", "reason": "unreadable_yaml"})
                    else:
                        if not isinstance(p_doc, dict):
                            entry_errors.append({"paper_id": pid, "file": "paper.yaml", "reason": "invalid_structure"})
                        else:
                            paper_doi = _normalize_paper_doi(p_doc.get("doi"))
                            raw_prov = p_doc.get("provenance")
                            if raw_prov is None:
                                pass
                            elif isinstance(raw_prov, dict):
                                has_provenance = True
                                model_cls = _classify_model(raw_prov.get("model"))
                                model_family = model_cls["maker"]
                                model_label = model_cls["label"]
                                unlisted_raw = model_cls["unlisted_raw"]
                                agent_tool = _classify_agent_tool(raw_prov.get("agent"))
                            else:
                                entry_errors.append({"paper_id": pid, "file": "paper.yaml", "reason": "invalid_structure"})

                data_path = entry_dir / "data.yaml"
                if data_path.exists() or data_path.is_symlink():
                    dres = check_data_entry(entry_dir, verify_sources=False, repo_root=schema_root)
                    if not dres.get("passed"):
                        entry_errors.append({"paper_id": pid, "file": "data.yaml", "reason": "invalid_data"})
                    else:
                        statuses = [str(v.get("status") or "") for v in (dres.get("verification_status") or {}).values()]
                        if statuses and "disputed" not in statuses:
                            if all(s in ("reproduced", "audited") for s in statuses):
                                depth = f"{depth} + Data (Reproduced)"
                            else:
                                depth = f"{depth} + Data"

        by_paper[pid] = {
            "depth": depth,
            "doi": paper_doi,
            "has_provenance": has_provenance,
            "model_family": model_family,
            "model_label": model_label,
            "agent_tool": agent_tool,
            "total_claims": total_claims,
            "figure_claims": figure_claims,
            "has_data": "+ Data" in depth,
            "has_data_reproduced": "(Reproduced)" in depth,
            "in_export_papers": bool(ref["in_export_papers"]),
        }

        if ref["in_export_papers"]:
            overall["depth_counts"][depth] += 1
            if has_provenance and model_family is not None and agent_tool is not None:
                overall["provenance_papers"] += 1
                overall["model_counts"][model_family] += 1
                if model_label:
                    dmap = overall["model_detail_counts"][model_family]
                    dmap[model_label] = int(dmap.get(model_label, 0)) + 1
                if unlisted_raw:
                    unlisted_models[unlisted_raw] = int(unlisted_models.get(unlisted_raw, 0)) + 1
                overall["agent_counts"][agent_tool] += 1
            unreadable_entries.extend(entry_errors)

        cname = ref.get("contributor")
        if isinstance(cname, str) and cname.strip():
            cb = _contrib_bucket(cname)
            cb["depth_counts"][depth] += 1
            if has_provenance and model_family is not None and agent_tool is not None:
                cb["provenance_papers"] += 1
                cb["model_counts"][model_family] += 1
                if model_label:
                    dmap = cb["model_detail_counts"][model_family]
                    dmap[model_label] = int(dmap.get(model_label, 0)) + 1
                cb["agent_counts"][agent_tool] += 1
            cb["unreadable_entries"].extend(entry_errors)

    return {
        "by_paper": by_paper,
        "overall": overall,
        "by_contributor_cf": by_contributor_cf,
        "unreadable_entries": unreadable_entries,
        "unlisted_models": unlisted_models,
    }


def _merge_unreadable_entries(
    papers_meta: dict[str, Any],
    export: dict[str, Any],
    extra_entries: list[dict[str, str]],
) -> None:
    """Merge shard-builder unreadable-entry records into `papers_meta` without duplicates."""
    if not extra_entries:
        return
    global_list = papers_meta["unreadable_entries"]
    seen_global = {(it["paper_id"], it["file"], it["reason"]) for it in global_list}
    contrib_by_pid: dict[str, str] = {}
    for p in export.get("papers") or []:
        if isinstance(p, dict) and p.get("paper_id") and isinstance(p.get("contributor"), str) and p["contributor"].strip():
            norm_pid = re.sub(r"\s+", " ", str(p["paper_id"])).strip()
            contrib_by_pid[norm_pid] = p["contributor"].strip()
    by_cf = papers_meta.get("by_contributor_cf", {})
    for item in extra_entries:
        key = (item["paper_id"], item["file"], item["reason"])
        if key not in seen_global:
            seen_global.add(key)
            global_list.append(item)
        cname = contrib_by_pid.get(item["paper_id"])
        if cname:
            cb = by_cf.get(cname.casefold())
            if cb is not None:
                cb_list = cb["unreadable_entries"]
                if key not in {(it["paper_id"], it["file"], it["reason"]) for it in cb_list}:
                    cb_list.append(item)


def _render_unreadable_metadata_notice(unreadable_entries: list[dict[str, str]] | None) -> str:
    """Render an explicit warning notice when any paper's `claims.yaml` or `paper.yaml` failed to parse."""
    if not unreadable_entries:
        return ""
    labels = [f"{item['paper_id']} ({item['file']})" for item in unreadable_entries[:6]]
    extra = f" (+{len(unreadable_entries) - 6} more)" if len(unreadable_entries) > 6 else ""
    return (
        f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-1);" data-unreadable-metadata-notice>'
        f'<strong>Warning:</strong> {len(unreadable_entries):,} paper metadata '
        f'{_plural(len(unreadable_entries), "file")} could not be parsed '
        f'({e(", ".join(labels))}{e(extra)}) and defaulted to Text / omitted provenance.'
        f"</p>"
    )


def _render_depth_badge(depth: str) -> str:
    """Render extraction depth badge (`Text`, `Text + Figures`, `+ Data`, or `+ Data (Reproduced)`)."""
    if "(Reproduced)" in depth:
        return f'<span class="depth-badge is-data-reproduced">{e(depth)}</span>'
    if "+ Data" in depth:
        return f'<span class="depth-badge is-data">{e(depth)}</span>'
    if depth == "Text + Figures":
        return '<span class="depth-badge is-figures">Text + Figures</span>'
    return '<span class="depth-badge is-text">Text</span>'


def _depth_summary_text(depth_counts: dict[str, int]) -> str:
    n_repro = int(depth_counts.get("Text + Figures + Data (Reproduced)", 0)) + int(depth_counts.get("Text + Data (Reproduced)", 0))
    n_data = int(depth_counts.get("Text + Figures + Data", 0)) + int(depth_counts.get("Text + Data", 0))
    n_fig = int(depth_counts.get("Text + Figures", 0))
    n_txt = int(depth_counts.get("Text", 0))
    if n_repro == 0 and n_data == 0:
        return f"{n_fig:,} Text + Figures &middot; {n_txt:,} Text"
    parts: list[str] = []
    if n_repro > 0:
        parts.append(f"{n_repro:,} + Data (Reproduced)")
    if n_data > 0:
        parts.append(f"{n_data:,} + Data")
    parts.append(f"{n_fig:,} Text + Figures")
    parts.append(f"{n_txt:,} Text")
    return " &middot; ".join(parts)


def _staged_milestone_state(n_papers: int) -> dict[str, Any]:
    """Compute auto-advancing progress toward the 1,000,000-paper goal across (100 -> 1k -> 10k -> 100k -> 1M)."""
    count = max(0, int(n_papers))
    active_idx = len(MILESTONE_LADDER) - 1
    reached_final = count >= MILESTONE_LADDER[-1][0]
    for idx, (target, _) in enumerate(MILESTONE_LADDER):
        if count < target:
            active_idx = idx
            break

    target, target_label = MILESTONE_LADDER[active_idx]
    pct = min(100.0, 100.0 * count / target) if target > 0 else 100.0
    pct_str = f"{pct:.0f}" if abs(pct - round(pct)) < 0.05 else f"{pct:.1f}"
    rungs = []
    for idx, (r_target, r_label) in enumerate(MILESTONE_LADDER):
        if reached_final or idx < active_idx:
            state = "is-done"
        elif idx == active_idx:
            state = "is-current"
        else:
            state = "is-upcoming"
        rungs.append({"target": r_target, "label": r_label, "state": state})

    if reached_final:
        headline = f"{count:,} / {target:,} papers (100%) toward 1M goal &middot; Milestone 5 reached"
    else:
        headline = f"{count:,} / {target:,} papers ({pct_str}%) toward Milestone {active_idx + 1}"

    return {
        "n_papers": count,
        "milestone_num": active_idx + 1,
        "target": target,
        "target_label": target_label,
        "pct": pct,
        "bar_pct": 100.0 if reached_final else (max(1.2, pct) if count > 0 else 0.0),
        "reached_final": reached_final,
        "rungs": rungs,
        "headline": headline,
    }


def _render_staged_milestone_card(n_papers: int, *, compact: bool = False) -> str:
    ms = _staged_milestone_state(n_papers)
    cls = "milestone-card milestone-card-compact" if compact else "milestone-card"
    rung_parts: list[str] = []
    for idx, r in enumerate(ms["rungs"]):
        if idx > 0:
            rung_parts.append('<span class="milestone-rung-sep" aria-hidden="true">&rarr;</span>')
        rung_parts.append(f'<span class="milestone-rung {r["state"]}">{e(r["label"])}</span>')
    aria_txt = f"{ms['n_papers']:,} of {ms['target']:,} papers toward Milestone {ms['milestone_num']} (long-term goal: 1M papers)"
    return f"""
    <div class="{cls}" data-milestone-card data-milestone-target="{ms['target']}">
      <div class="milestone-head">
        <span class="milestone-title">Roadmap to 1,000,000 papers</span>
        <span class="milestone-stat">{ms['headline']}</span>
      </div>
      <div class="progress-bar-track" role="img" aria-label="{e(aria_txt)}">
        <div class="progress-seg-done" style="width:{ms['bar_pct']:.1f}%;"></div>
      </div>
      <div class="milestone-ladder" aria-label="Milestone ladder">
        {''.join(rung_parts)}
      </div>
    </div>
    """


def _render_provenance_card(
    stats: dict[str, Any] | None,
    *,
    title: str = "Agents & models (self-reported)",
) -> str:
    """Render grouped `Claude`/`Gemini`/`GPT`/`Qwen`/`Undisclosed`/`Other` and agent tool breakdown; `title` is plain text and escaped via `e()`."""
    unreadable_html = _render_unreadable_metadata_notice(stats.get("unreadable_entries") if stats else None)
    if not stats or int(stats.get("provenance_papers", 0)) == 0:
        return f"""
        <div class="provenance-card" data-provenance-card>
          <div class="section-head" style="margin-bottom:var(--s-1);">
            <h3 style="margin:0;">{e(title)}</h3>
          </div>
          <p class="muted" style="margin:0;">Provenance metadata not available in this export-only build.</p>
          {unreadable_html}
          <p class="provenance-caveat">Self-reported per paper provenance.</p>
        </div>
        """

    total = max(1, int(stats["provenance_papers"]))
    detail_counts = stats.get("model_detail_counts") or {}
    model_rows = []
    for fam in MODEL_FAMILIES:
        cnt = int(stats["model_counts"].get(fam, 0))
        pct = 100.0 * cnt / total
        is_undisclosed = fam == "Undisclosed"
        row_cls = "provenance-row is-undisclosed" if is_undisclosed else "provenance-row"
        fill_cls = "provenance-bar-fill is-undisclosed" if is_undisclosed else "provenance-bar-fill"
        sub_html = ""
        fam_details = detail_counts.get(fam) or {}
        if fam_details:
            sub_items = sorted(
                ((k, int(v)) for k, v in fam_details.items() if int(v) > 0),
                key=lambda kv: (kv[0] in ("unlisted version", "version not given"), -kv[1], kv[0]),
            )
            if sub_items:
                sub_lis = "".join(
                    f'<li class="provenance-subrow"><span class="provenance-sublabel">{e(lbl)}</span>'
                    f'<span class="provenance-subcount">{sub_cnt:,}</span></li>'
                    for lbl, sub_cnt in sub_items
                )
                sub_html = f'<ul class="provenance-sublist" aria-label="{e(fam)} models">{sub_lis}</ul>'
        model_rows.append(
            f"""<div class="provenance-group">
              <div class="{row_cls}">
                <span class="provenance-label">{e(fam)}</span>
                <div class="provenance-bar-track" aria-hidden="true">
                  <div class="{fill_cls}" style="width:{pct:.1f}%;"></div>
                </div>
                <span class="provenance-count">{cnt:,} ({pct:.0f}%)</span>
              </div>
              {sub_html}
            </div>"""
        )

    agent_rows = []
    for tool in AGENT_TOOLS:
        cnt = int(stats["agent_counts"].get(tool, 0))
        pct = 100.0 * cnt / total
        agent_rows.append(
            f"""<div class="provenance-row">
              <span class="provenance-label">{e(tool)}</span>
              <div class="provenance-bar-track" aria-hidden="true">
                <div class="provenance-bar-fill is-agent" style="width:{pct:.1f}%;"></div>
              </div>
              <span class="provenance-count">{cnt:,} ({pct:.0f}%)</span>
            </div>"""
        )

    return f"""
    <div class="provenance-card" data-provenance-card>
      <div class="section-head" style="margin-bottom:var(--s-2);">
        <h3 style="margin:0;">{e(title)}</h3>
        <span class="muted" style="font-size:var(--text-sm);">{total:,} {_plural(total, 'paper')} with provenance</span>
      </div>
      <div class="provenance-grid">
        <div class="provenance-col">
          <h3>Model families</h3>
          <div class="provenance-list">{''.join(model_rows)}</div>
        </div>
        <div class="provenance-col">
          <h3>Agent tools</h3>
          <div class="provenance-list">{''.join(agent_rows)}</div>
        </div>
      </div>
      <div class="provenance-legend" aria-label="Provenance bar legend">
        <span class="provenance-legend-item"><span class="provenance-legend-swatch"></span>Named model family</span>
        <span class="provenance-legend-item"><span class="provenance-legend-swatch is-undisclosed"></span>Undisclosed (missing or non-answer)</span>
        <span class="provenance-legend-item"><span class="provenance-legend-swatch is-agent"></span>Agent tool</span>
      </div>
      {unreadable_html}
      <p class="provenance-caveat">Self-reported per paper provenance.</p>
    </div>
    """


def _collect_cumulative_timeline(
    export: dict[str, Any],
    papers_root: Path | None,
) -> dict[str, Any]:
    """Compute cumulative papers & claims over time using one batched `git log` call (with deterministic fallback)."""
    papers = list(export.get("papers", []))
    if not papers:
        return {"points": [], "history_mode": "empty", "note": "No papers entered yet."}

    git_dates_by_rel: dict[str, str] = {}
    is_shallow = False
    git_available = False

    if papers_root is not None and papers_root.is_dir() and not papers_root.is_symlink():
        try:
            rev = subprocess.run(
                ["git", "-C", str(papers_root), "rev-parse", "--show-toplevel", "--is-shallow-repository"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            rev = None

        if rev is not None and rev.returncode == 0:
            rev_lines = [ln.strip() for ln in rev.stdout.splitlines() if ln.strip()]
            if len(rev_lines) >= 2:
                toplevel = Path(rev_lines[0]).resolve()
                is_shallow = rev_lines[1].lower() == "true"
                resolved_pr = papers_root.resolve()
                if not is_shallow and resolved_pr.is_relative_to(toplevel):
                    rel_pr = resolved_pr.relative_to(toplevel).as_posix()
                    pathspec = "." if rel_pr in ("", ".") else rel_pr
                    try:
                        log_res = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(toplevel),
                                "log",
                                "--diff-filter=A",
                                "--format=%cs",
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
                        log_res = None

                    if log_res is not None and log_res.returncode == 0:
                        git_available = True
                        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
                        current_date: str | None = None
                        prefix = "" if pathspec == "." else f"{pathspec}/"
                        for raw_line in log_res.stdout.splitlines():
                            line = raw_line.strip()
                            if not line:
                                continue
                            if date_re.fullmatch(line):
                                current_date = line
                                continue
                            if current_date is None:
                                continue
                            if prefix and line.startswith(prefix):
                                sub = line[len(prefix):]
                            elif not prefix:
                                sub = line
                            else:
                                continue
                            parts = sub.split("/")
                            if len(parts) >= 3:
                                erel = f"papers/{parts[0]}/{parts[1]}"
                            elif len(parts) >= 2:
                                erel = f"papers/{parts[0]}"
                            else:
                                continue
                            prev = git_dates_by_rel.get(erel)
                            if prev is None or current_date < prev:
                                git_dates_by_rel[erel] = current_date

    matched_papers: list[tuple[str, int]] = []
    unmatched_papers: list[int] = []
    if git_available and git_dates_by_rel:
        for p in papers:
            erel = _safe_entry_rel(p.get("entry_rel"))
            cl_cnt = int(p["claims_in_paper"])
            if erel and erel in git_dates_by_rel:
                matched_papers.append((git_dates_by_rel[erel], cl_cnt))
            else:
                unmatched_papers.append(cl_cnt)

    if matched_papers:
        buckets: dict[str, list[int]] = {}
        for dt, cl_cnt in matched_papers:
            buckets.setdefault(dt, [0, 0])
            buckets[dt][0] += 1
            buckets[dt][1] += cl_cnt
        latest_git_date = max(buckets)
        if unmatched_papers:
            buckets[latest_git_date][0] += len(unmatched_papers)
            buckets[latest_git_date][1] += sum(unmatched_papers)
            note = (
                f"Dates come from the first git commit adding {len(matched_papers):,} of {len(papers):,} papers "
                f"({len(unmatched_papers):,} untracked {_plural(len(unmatched_papers), 'paper')} placed at {latest_git_date})."
            )
        else:
            note = "Dates come from the first git commit adding each validated paper folder."
        points = []
        cum_p = 0
        cum_c = 0
        for dt in sorted(buckets):
            cum_p += buckets[dt][0]
            cum_c += buckets[dt][1]
            points.append({"label": dt, "cum_papers": cum_p, "cum_claims": cum_c})
        return {
            "points": points,
            "history_mode": "git",
            "matched_count": len(matched_papers),
            "unmatched_count": len(unmatched_papers),
            "note": note,
        }

    # Deterministic fallback when git history is unavailable, shallow, or papers are untracked
    dated_fallback = [(p.get("year"), int(p["claims_in_paper"])) for p in papers if p.get("year") is not None]
    if dated_fallback:
        year_buckets: dict[int, list[int]] = {}
        undated_p = 0
        undated_c = 0
        for p in papers:
            yr = p.get("year")
            cl = int(p["claims_in_paper"])
            if isinstance(yr, int):
                year_buckets.setdefault(yr, [0, 0])
                year_buckets[yr][0] += 1
                year_buckets[yr][1] += cl
            else:
                undated_p += 1
                undated_c += cl
        points = []
        cum_p = 0
        cum_c = 0
        for yr in sorted(year_buckets):
            cum_p += year_buckets[yr][0]
            cum_c += year_buckets[yr][1]
            points.append({"label": str(yr), "cum_papers": cum_p, "cum_claims": cum_c})
        if undated_p > 0:
            cum_p += undated_p
            cum_c += undated_c
            points.append({"label": "Undated", "cum_papers": cum_p, "cum_claims": cum_c})
        reason = (
            "Git commit history is shallow; showing cumulative totals by publication year."
            if is_shallow
            else "Git commit history unavailable in this build; showing cumulative totals by publication year."
        )
        return {"points": points, "history_mode": "year_fallback", "note": reason}

    total_p = len(papers)
    total_c = sum(int(p["claims_in_paper"]) for p in papers)
    return {
        "points": [{"label": "Current", "cum_papers": total_p, "cum_claims": total_c}],
        "history_mode": "single_bucket",
        "note": "Git commit history unavailable in this build; showing current totals.",
    }


def _render_cumulative_timeline_card(timeline: dict[str, Any]) -> str:
    """Render inline `<svg>` chart of cumulative papers & claims over time."""
    points = timeline.get("points") or []
    note = str(timeline.get("note") or "")
    if not points:
        return f"""
        <div class="timeline-chart-card" data-timeline-chart>
          <p class="muted" style="margin:0;">{e(note or "No papers entered yet.")}</p>
        </div>
        """

    w, h = 760.0, 250.0
    left, right, top, bottom = 52.0, 56.0, 20.0, 38.0
    plot_w = w - left - right
    plot_h = h - top - bottom

    max_p = max(1, max(int(pt["cum_papers"]) for pt in points))
    max_c = max(1, max(int(pt["cum_claims"]) for pt in points))

    # Include a synthetic zero baseline if only 1 point so polyline/area renders cleanly
    plot_pts = points
    if len(points) == 1:
        plot_pts = [
            {"label": "Start", "cum_papers": 0, "cum_claims": 0},
            points[0],
        ]

    n_pts = len(plot_pts)
    p_coords: list[tuple[float, float]] = []
    c_coords: list[tuple[float, float]] = []
    for idx, pt in enumerate(plot_pts):
        x = left + (plot_w * idx / max(1, n_pts - 1))
        yp = top + plot_h - (plot_h * int(pt["cum_papers"]) / max_p)
        yc = top + plot_h - (plot_h * int(pt["cum_claims"]) / max_c)
        p_coords.append((x, yp))
        c_coords.append((x, yc))

    p_line = " ".join(f"{x:.1f},{y:.1f}" for x, y in p_coords)
    c_line = " ".join(f"{x:.1f},{y:.1f}" for x, y in c_coords)
    area_pts = f"{p_coords[0][0]:.1f},{top + plot_h:.1f} {p_line} {p_coords[-1][0]:.1f},{top + plot_h:.1f}"

    grid_svg = []
    for frac in (0.0, 0.5, 1.0):
        gy = top + plot_h - plot_h * frac
        p_val = int(round(max_p * frac))
        c_val = int(round(max_c * frac))
        grid_svg.append(f'<line class="timeline-grid-line" x1="{left:.1f}" y1="{gy:.1f}" x2="{w - right:.1f}" y2="{gy:.1f}" />')
        grid_svg.append(f'<text class="timeline-axis-label" font-size="11" x="{left - 8:.1f}" y="{gy + 4:.1f}" text-anchor="end">{p_val:,}</text>')
        grid_svg.append(f'<text class="timeline-axis-label" font-size="11" x="{w - right + 8:.1f}" y="{gy + 4:.1f}" text-anchor="start">{c_val:,}</text>')

    tick_indices = [0]
    if n_pts >= 3:
        tick_indices.append(n_pts // 2)
    if n_pts >= 2:
        tick_indices.append(n_pts - 1)
    x_ticks_svg = []
    for idx in sorted(set(tick_indices)):
        tx = p_coords[idx][0]
        anchor = "start" if idx == 0 else ("end" if idx == n_pts - 1 else "middle")
        x_ticks_svg.append(
            f'<text class="timeline-axis-label" font-size="11" x="{tx:.1f}" y="{h - 12:.1f}" text-anchor="{anchor}">{e(str(plot_pts[idx]["label"]))}</text>'
        )

    dots_svg = []
    for (px, py), (cx_pt, cy_pt), pt in zip(p_coords, c_coords, plot_pts):
        dots_svg.append(f'<circle class="timeline-dot-papers" cx="{px:.1f}" cy="{py:.1f}" r="3.6"><title>{e(str(pt["label"]))}: {int(pt["cum_papers"]):,} papers</title></circle>')
        dots_svg.append(f'<circle class="timeline-dot-claims" cx="{cx_pt:.1f}" cy="{cy_pt:.1f}" r="3.3"><title>{e(str(pt["label"]))}: {int(pt["cum_claims"]):,} claims</title></circle>')

    latest = points[-1]
    return f"""
    <div class="timeline-chart-card" data-timeline-chart data-history-mode="{e(str(timeline.get('history_mode', '')))}">
      <div class="section-head" style="margin-bottom:var(--s-1);">
        <h3 style="margin:0;">Cumulative papers &amp; claims over time</h3>
        <span class="muted" style="font-size:var(--text-sm);">{int(latest['cum_papers']):,} papers &middot; {int(latest['cum_claims']):,} claims</span>
      </div>
      <svg class="timeline-chart-svg" viewBox="0 0 {int(w)} {int(h)}" role="img" aria-label="Cumulative papers and claims over time">
        {''.join(grid_svg)}
        <line class="timeline-axis-line" x1="{left:.1f}" y1="{top + plot_h:.1f}" x2="{w - right:.1f}" y2="{top + plot_h:.1f}" />
        <polygon class="timeline-area-papers" points="{area_pts}" />
        <polyline class="timeline-line-papers" points="{p_line}" />
        <polyline class="timeline-line-claims" points="{c_line}" />
        {''.join(dots_svg)}
        {''.join(x_ticks_svg)}
        <text class="timeline-axis-label" font-size="11" x="{left:.1f}" y="12" text-anchor="start">Papers</text>
        <text class="timeline-axis-label" font-size="11" x="{w - right:.1f}" y="12" text-anchor="end">Claims</text>
      </svg>
      <div class="timeline-chart-legend">
        <span class="timeline-legend-item"><span class="timeline-legend-swatch is-papers"></span>Cumulative papers</span>
        <span class="timeline-legend-item"><span class="timeline-legend-swatch is-claims"></span>Cumulative claims</span>
        <span class="muted" style="margin-left:auto;">{e(note)}</span>
      </div>
    </div>
    """


def _render_what_you_can_ask_section() -> str:
    """Render 4-card concrete biologist-friendly examples of what the map answers (shown on /map/ and /about/)."""
    cards = (
        (
            "Supplementary signals buried across papers",
            "Which genes, metabolites, or phenotypes appear repeatedly across supplementary tables even when authors never highlighted them in the abstract?",
            "Aggregate recurring entities across independent papers and data tables to surface quiet, reproducible signals rather than only headline conclusions.",
        ),
        (
            "Contradictions & honest null results",
            "Where do independent studies disagree on direction, or explicitly report that a perturbation had no measurable effect?",
            "Inspect opposing findings and explicit no-change (null) results side by side, each linked to its exact sentence locator and assay context.",
        ),
        (
            "Effect sizes across conditions, models & meta-analyses",
            "How does a drug, knockdown, or pathway perturbation perform across cell lines, mouse models, patient cohorts, or doses?",
            "Compare reported magnitudes, units, comparators, and biological contexts (species, tissue, cell type, model system) before synthesizing across studies.",
        ),
        (
            "Methods, benchmarks & broader biological concepts",
            "Which experimental methods, assay benchmarks, or biological concepts perform best or explain a mechanism across studies?",
            "Beyond gene-drug-disease triples, the map models experimental methods, assay performance benchmarks, and broader biological concepts tied to source evidence.",
        ),
    )
    cards_html = "\n".join(
        f"""<article class="ask-map-card">
          <h3>{e(title)}</h3>
          <p class="ask-map-q">&ldquo;{e(question)}&rdquo;</p>
          <p class="muted">{e(desc)}</p>
        </article>"""
        for title, question, desc in cards
    )
    return f"""
    <section id="what-you-can-ask" class="page-section">
      <div class="section-head">
        <h2>What you can ask the map</h2>
        <span class="muted" style="font-size:var(--text-sm);">Four kinds of biological questions the structured graph and SQLite snapshot support</span>
      </div>
      <div class="ask-map-grid">
        {cards_html}
      </div>
    </section>
    """


def _render_claims_map_hero(export: dict[str, Any], site_url: str) -> str:
    cm = export["claims_map"]
    if cm is None:
        sub = "Every paper entry merged to main appears here once compiled into claims_map.json."
    else:
        cnt = cm["counts"]
        if cnt["links"] > MAP_PREVIEW_LINK_CAP:
            prefix_txt = f"Preview of top {MAP_PREVIEW_LINK_CAP:,} of {cnt['links']:,}"
        else:
            prefix_txt = f"Map preview: {cnt['links']:,}"
        single_clause = f"{cnt['claim']:,} single-paper {_plural(cnt['claim'], 'claim')}"
        breakdown = ", ".join(x for x in (_multi_paper_clause(cnt["edge"]), single_clause) if x)
        sub = (
            f"{prefix_txt} {_plural(cnt['links'], 'link')} across {cnt['nodes']:,} {_plural(cnt['nodes'], 'entity', 'entities')} "
            f"from {cnt['claims']:,} {_plural(cnt['claims'], 'claim')} "
            f"({breakdown})."
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Claims map across submitted papers</h1>
      <p class="hero-sub">{e(sub)}</p>
    </section>
    """


def _render_excluded_entries_notice(excluded_entries: list[dict[str, Any]]) -> str:
    """Render a factual notice on Papers and Map pages when stored entries failed validation and were left out."""
    if not excluded_entries:
        return ""
    n = len(excluded_entries)
    noun_verb = "stored paper entry was" if n == 1 else "stored paper entries were"
    items_html = "\n".join(
        f'<li><span class="code-id">{e(item["paper_id"])}</span> '
        f'(<span class="code-id">{e(item["folder"])}</span>, {e(item["stage"])}): '
        f'{e(item["reason"])}</li>'
        for item in excluded_entries
    )
    return f"""
    <div class="progress-surface excluded-entries-notice" data-excluded-entries-notice role="status">
      <strong>{n:,} {noun_verb} left out of this build</strong> after failing validation:
      <ul class="excluded-entries-list">
        {items_html}
      </ul>
    </div>
    """


def _human_bytes(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes:,} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def _load_map_release_meta(path: Path) -> dict[str, Any]:
    """Load and strictly validate `map_release_meta.json` emitted by `a4b build-map-sqlite`."""
    if path.is_symlink():
        raise ValueError(f"map_release_meta must not be a symlink: {path}")
    doc = _load_json_strict(path)
    if not isinstance(doc, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    required_strs = ("filename", "sha256", "built_at", "build_commit", "release_tag", "download_url")
    for key in required_strs:
        val = doc.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{path.name} missing non-empty string {key!r}")
    if not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"]):
        raise ValueError(f"{path.name} sha256 must be 64 lowercase hex characters")
    download_url = _safe_https_url(doc["download_url"])
    if download_url is None:
        raise ValueError(f"{path.name} download_url must be a valid https:// URL")
    sha256_url = _safe_https_url(doc.get("sha256_url")) or f"{download_url}.sha256"
    for int_key in ("size_bytes", "paper_count", "claim_count", "node_count", "link_count"):
        raw_int = doc.get(int_key)
        if not isinstance(raw_int, int) or isinstance(raw_int, bool) or raw_int < 0:
            raise ValueError(f"{path.name} {int_key} must be a non-negative integer")
    return {
        **doc,
        "download_url": download_url,
        "sha256_url": sha256_url,
    }


def _render_map_download_card(
    export: dict[str, Any],
    built_at: str,
    *,
    map_release_meta: dict[str, Any] | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    if map_release_meta is not None:
        download_url: str | None = map_release_meta["download_url"]
        sha256_url: str | None = map_release_meta["sha256_url"]
        size_label = _human_bytes(int(map_release_meta["size_bytes"]))
        date_label = _format_build_date_only(str(map_release_meta["built_at"]))
        paper_count = int(map_release_meta["paper_count"])
        sha_short = str(map_release_meta["sha256"])[:12]
        license_label = str(map_release_meta.get("license") or "CC BY 4.0 (see LICENSE-DATA.md)")
    else:
        if clean_repo:
            base = f"https://github.com/{clean_repo}/releases/download/{DEFAULT_MAP_RELEASE_TAG}"
            download_url = f"{base}/{MAP_SQLITE_FILENAME}"
            sha256_url = f"{base}/{MAP_SQLITE_SHA256_FILENAME}"
        else:
            download_url = None
            sha256_url = None
        size_label = "published per release"
        date_label = _format_build_date_only(built_at) if isinstance(built_at, str) and built_at.strip() else "latest build"
        paper_count = int(export["counts"]["papers_in_export"])
        sha_short = ""
        license_label = "CC BY 4.0 (see LICENSE-DATA.md)"

    if download_url is not None and sha256_url is not None:
        actions_html = (
            f'<a class="btn-primary" href="{e(download_url)}" target="_blank" rel="noopener noreferrer">'
            f'Download {e(MAP_SQLITE_FILENAME)}</a>'
            f'<a class="btn-secondary-sm" href="{e(sha256_url)}" target="_blank" rel="noopener noreferrer">'
            f'{e(MAP_SQLITE_SHA256_FILENAME)}</a>'
        )
        line1 = f"curl -LO {download_url}"
    else:
        actions_html = (
            f'<span class="code-id">{e(MAP_SQLITE_FILENAME)}</span> '
            f'<span class="muted">({e(MAP_SQLITE_SHA256_FILENAME)})</span>'
        )
        line1 = "a4b build-map-sqlite --export-dir export --release-dir release"

    sql_example = "\n".join(
        [
            line1,
            f'sqlite3 {MAP_SQLITE_FILENAME} "SELECT node_id, label, kind, claim_count FROM nodes ORDER BY claim_count DESC LIMIT 10;"',
            f'sqlite3 {MAP_SQLITE_FILENAME} "SELECT source_id, target_id, predicate_family, paper_count FROM links ORDER BY paper_count DESC, claim_count DESC LIMIT 10;"',
        ]
    )
    sha_note = f' &middot; SHA-256 <span class="code-id">{e(sha_short)}&hellip;</span>' if sha_short else ""
    return f"""
    <section id="map-download" class="progress-surface map-download-card" data-map-download-card aria-label="Download the full map">
      <div class="map-download-head">
        <h2>Download the full map</h2>
        <div class="map-download-actions">
          {actions_html}
        </div>
      </div>
      <p class="map-download-meta">
        Single self-contained SQLite database (<span class="code-id">{e(MAP_SQLITE_FILENAME)}</span>):
        <strong>{e(size_label)}</strong> &middot;
        <span class="map-date-nowrap">built <strong>{e(date_label)}</strong></span> &middot;
        <strong>{paper_count:,} {_plural(paper_count, 'paper')}</strong>{sha_note} &middot;
        open-core data under {e(license_label)}.
      </p>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:var(--s-2);margin-bottom:var(--s-1);">
        <span class="muted" style="font-size:var(--text-sm);">Quick <span class="code-id">sqlite3</span> query example:</span>
        <button type="button" class="btn-secondary-sm" data-copy-text="{e(sql_example)}">Copy</button>
      </div>
      <pre class="cli-pre"><code>{e(sql_example)}</code></pre>
    </section>
    """


def _load_map_network_module(repo_root: Path) -> Any:
    """Load `web/map_network.py` cleanly by file path without mutating `sys.path`."""
    mod_path = repo_root / "web" / "map_network.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required map network builder missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_map_network_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_paper_pages_module(repo_root: Path) -> Any:
    """Load `web/paper_pages.py` cleanly by file path without mutating `sys.path`."""
    mod_path = repo_root / "web" / "paper_pages.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required paper pages builder missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_paper_pages_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_disease_pages_module(repo_root: Path) -> Any:
    """Load `web/disease_pages.py` cleanly by file path without mutating `sys.path`."""
    mod_path = repo_root / "web" / "disease_pages.py"
    if mod_path.is_symlink() or not mod_path.is_file():
        raise FileNotFoundError(f"required disease pages builder missing: {mod_path}")
    mod_key = hashlib.sha256(str(mod_path.resolve()).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_disease_pages_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _render_claims_map_network_stage(
    cm: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
    *,
    links: list[dict[str, Any]] | None = None,
    graph_src: str | None = None,
    graph_meta: dict[str, Any] | None = None,
    graph_gene_src: str | None = None,
    graph_bundles_src: str | None = None,
    graph_orthologs_src: str | None = None,
    map_layers_src: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    """Render interactive Canvas network stage (with side inspector) when `graph_src` is given, else focal SVG."""
    if not graph_src:
        return _render_claims_map_focal_svg(cm, nodes_by_id, links=links)

    meta = graph_meta or {}
    shown_nodes = int(meta.get("shown_nodes", len(cm.get("nodes") or [])))
    shown_links = int(meta.get("shown_links", len(cm.get("links") or [])))
    n_clusters = int(meta.get("components", 0))
    truncated = bool(meta.get("truncated", False))
    total_links = int(cm["counts"]["links"])
    has_edges = int(cm["counts"]["edge"]) > 0

    edge_legend = (
        '<span><span class="legend-swatch-edge"></span>Edge: 2+ independent papers</span>'
        if has_edges
        else ""
    )
    trunc_note = (
        f" (top hubs shown of {int(cm['counts']['nodes']):,} nodes / {total_links:,} links)"
        if truncated
        else ""
    )
    status_init = (
        f"{shown_nodes:,} {_plural(shown_nodes, 'node')} \u00b7 "
        f"{shown_links:,} {_plural(shown_links, 'link')} \u00b7 "
        f"{n_clusters:,} {_plural(n_clusters, 'cluster')}{trunc_note}"
    )

    kind_buttons = "".join(
        f'<button type="button" class="map-kind-pill" data-map-kind-toggle="{k}" aria-pressed="true">'
        f'<span class="map-kind-dot is-{k}"></span>{label}</button>'
        for k, label in (
            ("gene", "Gene"),
            ("disease", "Disease"),
            ("drug", "Drug / perturb."),
            ("outcome", "Outcome"),
            ("cell_tissue", "Cell / tissue"),
            ("other", "Other"),
        )
    )

    static_fallback_html = _render_claims_map_focal_svg(cm, nodes_by_id, links=links)
    layered_attrs = ""
    layer_controls_html = ""
    if graph_gene_src and graph_bundles_src and map_layers_src:
        orth_attr = f' data-graph-orthologs-src="{e(graph_orthologs_src)}"' if graph_orthologs_src else ""
        layered_attrs = (
            f' data-graph-gene-src="{e(graph_gene_src)}"'
            f' data-graph-bundles-src="{e(graph_bundles_src)}"'
            f"{orth_attr}"
            f' data-map-layers-src="{e(map_layers_src)}"'
            f' data-map-default-layer="gene"'
        )
        layer_controls_html = """
          <div class="map-layer-chips" role="group" aria-label="Claims map layer">
            <button type="button" class="seg-tab" data-map-layer="strict" aria-pressed="false">Strict links (L0)</button>
            <button type="button" class="seg-tab" data-map-layer="gene" aria-pressed="true">Gene-unified (L1)</button>
            <button type="button" class="seg-tab" data-map-layer="bundle" aria-pressed="false">Cross-context bundles (L2)</button>
          </div>
          <label class="map-ortholog-toggle">
            <input type="checkbox" data-map-orthologs />
            <span>Bridge 1:1 orthologs</span>
          </label>"""

    return f"""
    <div class="claims-graph-stage map-network-stage" data-map-network data-graph-src="{e(graph_src)}"{layered_attrs} data-site-url="{e(_public_site_url(site_url))}">
      <div class="map-network-header">
        <div>
          <h3>Interactive claims network</h3>
          <div class="muted map-network-status" data-map-status>{e(status_init)}</div>
        </div>
        <div class="map-network-toolbar">
          {layer_controls_html}
          <div class="map-network-search-wrap">
            <input type="search" class="search-field map-network-search" data-map-search placeholder="Search gene, disease, drug, CURIE, or PMCID..." aria-label="Search network nodes or papers" autocomplete="off" />
            <div class="map-search-results" data-map-search-results hidden></div>
          </div>
          <div class="map-filter-chips" role="group" aria-label="Filter network nodes">
            <button type="button" class="seg-tab" data-map-filter="all" aria-pressed="true">All</button>
            <button type="button" class="seg-tab" data-map-filter="resolved" aria-pressed="false">Registry-ID</button>
            <button type="button" class="seg-tab" data-map-filter="hubs" aria-pressed="false">Multi-paper 2+</button>
            <button type="button" class="seg-tab" data-map-filter="clusters" aria-pressed="false">Clusters 5+</button>
          </div>
          <div class="map-zoom-controls" role="group" aria-label="Network camera controls">
            <button type="button" class="btn-secondary-sm" data-map-zoom="in" aria-label="Zoom in">+</button>
            <button type="button" class="btn-secondary-sm" data-map-zoom="out" aria-label="Zoom out">&minus;</button>
            <button type="button" class="btn-secondary-sm" data-map-zoom="fit">Fit</button>
            <button type="button" class="btn-secondary-sm" data-map-zoom="cluster">Main cluster</button>
          </div>
        </div>
      </div>

      <div class="map-static-fallback" data-map-static-fallback>
        {static_fallback_html}
      </div>

      <div class="map-network-grid">
        <div class="map-canvas-wrap">
          <canvas data-map-canvas aria-label="Interactive biological claims network; drag to pan, scroll to zoom, click a node to inspect"></canvas>
          <div class="map-tooltip" data-map-tooltip hidden></div>
          <div class="map-canvas-hint muted">Drag to pan &middot; Hold Ctrl/Cmd or click canvas to zoom &middot; Click a node to inspect</div>
        </div>
        <aside class="map-inspector" data-map-inspector aria-live="polite">
          <h4>Network overview</h4>
          <p class="muted">Select a node in the interactive network to inspect connected links and papers, or browse all links below.</p>
        </aside>
      </div>

      <noscript><p class="muted map-noscript-note">Enable JavaScript to pan and zoom the interactive network; the static focal overview above and full link ledger below work without scripts.</p></noscript>

      <div class="claims-graph-legend">
        {edge_legend}
        <span><span class="legend-swatch-claim"></span>Single-paper claim</span>
        <span><span class="legend-swatch-conflict"></span>Directions differ</span>
        <span><span class="legend-swatch-obs"></span>Association (no direction)</span>
        <span class="map-legend-kinds" role="group" aria-label="Toggle entity kinds">{kind_buttons}</span>
      </div>
    </div>
    """


_TWO_PAPER_RULE_DISPLAY = {
    "different_datasets": "different datasets (different_datasets)",
    "different_paper_ids": "different paper IDs, no shared accession (different_paper_ids)",
}


def _format_recomputed_support_html_text(recomp: dict[str, Any] | None, *, include_counts: bool = False) -> str:
    if not isinstance(recomp, dict) or int(recomp.get("n_records") or 0) <= 0:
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


def _render_two_paper_edges_section(
    two_paper_edges: list[dict[str, Any]],
    *,
    cap: int = MAP_PREVIEW_LINK_CAP,
) -> str:
    """Render paper-derived two-paper edges in a dedicated section separate from imported KB edges."""
    if not two_paper_edges:
        return ""
    is_capped = len(two_paper_edges) > cap
    shown_edges = (
        sorted(
            two_paper_edges,
            key=lambda tpe: (
                -int(tpe.get("n_independent_papers") or 0),
                -int(tpe.get("n_claims") or 0),
                str(tpe.get("key") or ""),
            ),
        )[:cap]
        if is_capped
        else two_paper_edges
    )
    rows_html = []
    for tpe in shown_edges:
        arrow = "&rarr;" if tpe["directed"] else "&harr;"
        recomp = tpe.get("recomputed_support") or {}
        recomp_txt = _format_recomputed_support_html_text(recomp)
        shared_authors = tpe.get("shared_authors") or ()
        if shared_authors:
            authors = ", ".join(str(a) for a in shared_authors)
        else:
            authors = "none" if tpe.get("authors_recorded") is True else "not recorded"
        rule_raw = str(tpe.get("independence_rule") or "")
        rule_txt = _TWO_PAPER_RULE_DISPLAY.get(rule_raw, rule_raw)
        dirs = f"{tpe['direction_status']} ({', '.join(tpe['directions'])})"
        dir_pill_cls = "status-passed" if tpe["directions_agree"] else "status-warn"
        recomp_cls = "status-pill status-warn" if recomp.get("status") == "not_yet_reproduced" else "obs-tag"
        rows_html.append(
            f"""<tr>
              <td><strong>{e(tpe['source_label'])}</strong> {arrow} <strong>{e(tpe['target_label'])}</strong> <span class="muted">({e(tpe['predicate_family_label'])})</span></td>
              <td class="code-id">{tpe['n_independent_papers']} ({e(', '.join(tpe['paper_ids']))})</td>
              <td>{e(rule_txt)}</td>
              <td><span class="status-pill {dir_pill_cls}">{e(dirs)}</span></td>
              <td>{e(authors)}</td>
              <td><span class="{recomp_cls}">{e(recomp_txt)}</span></td>
            </tr>"""
        )
    cap_note = (
        f'<div class="progress-surface map-preview-banner" data-two-paper-preview-capped="1">'
        f'<strong>Two-paper edges preview:</strong> Showing top {len(shown_edges):,} of {len(two_paper_edges):,} '
        f'two-paper edges (ranked by independent papers; see <a href="#map-download">SQLite map</a> for the full list).'
        f'</div>'
        if is_capped
        else ""
    )
    return f"""
    <section id="two-paper-edges" class="page-section">
      <div class="section-head">
        <h2>Two-paper edges (paper-derived) ({len(two_paper_edges):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Relationships supported or addressed by &ge; 2 independent papers (different named datasets, or different paper IDs with no shared accession; kept strictly separate from imported Open Targets and knowledge-base edges; one paper plus its own recomputed dataset counts as one source)</span>
      </div>
      {cap_note}
      <div class="table-surface">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Relationship</th>
              <th>Independent papers</th>
              <th>Independence rule</th>
              <th>Directions</th>
              <th>Shared authors</th>
              <th>Data / table support</th>
            </tr>
          </thead>
          <tbody>
            {''.join(rows_html)}
          </tbody>
        </table>
      </div>
    </section>
    """


def _render_claims_map_body(
    export: dict[str, Any],
    papers_href: str = "../papers/index.html",
    *,
    built_at: str = "",
    github_repo: str = DEFAULT_GITHUB_REPO,
    map_release_meta: dict[str, Any] | None = None,
    site_url: str = DEFAULT_SITE_URL,
    graph_src: str | None = None,
    graph_meta: dict[str, Any] | None = None,
    graph_gene_src: str | None = None,
    graph_bundles_src: str | None = None,
    graph_orthologs_src: str | None = None,
    map_layers_src: str | None = None,
    links_src: str | None = None,
    links_meta: dict[str, Any] | None = None,
) -> str:
    cm = export["claims_map"]
    observed_disease_html = _render_observed_disease_section(export["observed_disease_edges"])
    disease_context_html = _render_disease_context_section(export.get("disease_context_claims", []))
    gene_only_html = _render_gene_only_section(export.get("gene_only_claims", []))
    disease_open_questions_html = _render_disease_open_questions_section(export.get("disease_open_questions", []))
    excluded_notice_html = _render_excluded_entries_notice(export.get("excluded_entries") or [])
    download_card_html = _render_map_download_card(
        export,
        built_at,
        map_release_meta=map_release_meta,
        github_repo=github_repo,
    )

    if cm is None:
        return f"""
        <section class="page-section">
          <div class="section-head">
            <h2>Biological claims map</h2>
          </div>
          {excluded_notice_html}
          {download_card_html}
          <div class="progress-surface">
            <strong>Not available yet</strong> in this export folder (<span class="code-id">claims_map.json</span> was not included in this export).
          </div>
        </section>
        {_render_what_you_can_ask_section()}
        {observed_disease_html}
        {disease_context_html}
        {gene_only_html}
        {disease_open_questions_html}
        """

    cnt = cm["counts"]
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    context_labels: dict[str, str] = {}
    for n in cm["nodes"]:
        if not n.get("has_registry_id"):
            continue
        lbl = str(n.get("label") or "").strip()
        if lbl:
            context_labels[str(n["id"])] = lbl
            if n.get("key"):
                context_labels[str(n["key"])] = lbl
    ind_rules = cm["independence_rules"]

    total_links = len(cm["links"])
    total_undirected = sum(1 for lk in cm["links"] if _is_observational_link(lk))
    preview_links, is_capped = _select_map_preview_links(cm["links"], nodes_by_id, cap=MAP_PREVIEW_LINK_CAP)
    preview_edges = sum(1 for lk in preview_links if lk["status"] == "edge")
    preview_claims = len(preview_links) - preview_edges
    preview_undirected = sum(1 for lk in preview_links if _is_observational_link(lk))

    if is_capped:
        preview_banner_html = (
            f'<div class="progress-surface map-preview-banner" data-map-preview-banner="capped">'
            f'<strong>Map preview:</strong> Showing top {len(preview_links):,} of {total_links:,} map links '
            f'(multi-paper links prioritized) &mdash; preview. '
            f'See <a href="{e(papers_href)}">Papers</a> for the full list.'
            f"</div>"
        )
    else:
        preview_banner_html = (
            f'<div class="progress-surface map-preview-banner" data-map-preview-banner="preview">'
            f'<strong>Map preview</strong> (capped at {MAP_PREVIEW_LINK_CAP:,} links so the page stays fast; '
            f'see <a href="{e(papers_href)}">Papers</a> for the full list).'
            f"</div>"
        )

    focal_svg_html = _render_claims_map_network_stage(
        cm,
        nodes_by_id,
        links=preview_links,
        graph_src=graph_src,
        graph_meta=graph_meta,
        graph_gene_src=graph_gene_src,
        graph_bundles_src=graph_bundles_src,
        graph_orthologs_src=graph_orthologs_src,
        map_layers_src=map_layers_src,
        site_url=site_url,
    )

    pair_counts: dict[tuple[str, str, str], int] = {}
    for lk in preview_links:
        pair_key = (lk["source"], lk["predicate_family"], lk["target"])
        pair_counts[pair_key] = pair_counts.get(pair_key, 0) + 1

    two_paper_by_key = {tpe["key"]: tpe for tpe in (cm.get("two_paper_edges") or ())}
    two_paper_html = _render_two_paper_edges_section(cm.get("two_paper_edges") or [])

    rows_html: list[str] = []
    for lk in preview_links:
        src = nodes_by_id[lk["source"]]
        tgt = nodes_by_id[lk["target"]]
        is_edge = lk["status"] == "edge"
        tp_edge = two_paper_by_key.get(lk["key"])
        is_undirected = _is_observational_link(lk)
        row_cls = "claim-link-row is-edge" if is_edge else "claim-link-row is-claim"
        arrow_sym = "&rarr;" if lk["directed"] else "&harr;"

        if is_edge:
            status_html = (
                f'<span class="status-pill status-passed">+ Edge ({lk["n_papers"]} {_plural(lk["n_papers"], "paper")}, 2+ independent)</span>'
            )
        elif tp_edge is not None:
            status_html = (
                f'<span class="status-pill status-warn">~ Two-paper edge ({e(tp_edge["direction_status"])}, '
                f'{tp_edge["n_independent_papers"]} independent)</span>'
            )
        else:
            status_html = '<span class="claim-kind-single">Single-paper claim</span>'

        undirected_meta_html = (
            '<span class="obs-tag">association (no direction)</span> &middot; '
            if is_undirected
            else ""
        )

        if not lk["directions_agree"]:
            dir_summary = '<span class="status-pill status-refused">x Directions disagree</span>'
        else:
            d0 = lk["directions"][0]
            if d0 == "increase":
                dir_txt = "+ positive correlation" if is_undirected else "+ increase"
                dir_summary = f'<span class="pos-fg">{dir_txt}</span>'
            elif d0 == "decrease":
                dir_txt = "- negative correlation" if is_undirected else "- decrease"
                dir_summary = f'<span class="neg-fg">{dir_txt}</span>'
            elif d0 == "null":
                dir_txt = "0 no association" if is_undirected else "0 no change"
                dir_summary = f'<span class="muted">{dir_txt}</span>'
            elif d0 == "absent":
                dir_summary = '<span class="muted">&#8709; absent</span>'
            else:
                dir_summary = f'<span class="muted">{e(d0.replace("_", " "))}</span>'

        ctx_txt = _format_context_summary(lk["context"], labels=context_labels)
        rule_txt = ind_rules.get(lk["independence_rule"], lk["independence_rule"])

        paper_blocks: list[str] = []
        shown_papers = lk["papers"][:MAP_PREVIEW_PAPERS_PER_LINK]
        for p in shown_papers:
            yr = f" ({p['year']})" if p["year"] is not None else ""
            if p["dataset_ids"]:
                shown_ds = p["dataset_ids"][:MAP_PREVIEW_DATASETS_PER_PAPER]
                ds_txt = "datasets: " + ", ".join(shown_ds)
                if len(p["dataset_ids"]) > MAP_PREVIEW_DATASETS_PER_PAPER:
                    ds_txt += (
                        f" (+{len(p['dataset_ids']) - MAP_PREVIEW_DATASETS_PER_PAPER:,} more, "
                        f"see SQLite map)"
                    )
            else:
                ds_txt = "no dataset ID in this entry"
            claim_items = []
            for cl in p["claims"][:MAP_PREVIEW_CLAIMS_PER_PAPER]:
                oq_tag = ' <span class="obs-tag">open question</span>' if cl.get("claim_type") == "open_question" else ""
                cl_dir_txt = _claim_direction_text(cl, directed=not is_undirected)
                ev_html = _render_claim_evidence_details(p, cl)
                claim_items.append(
                    f'<li><code>{e(cl["claim_id"])}</code>: '
                    f'{e(cl["predicate_label"])} &middot; <strong>{e(cl_dir_txt)}</strong> '
                    f'&middot; <span class="muted">{e(cl["significance_label"])}</span>{oq_tag}'
                    f'{ev_html}</li>'
                )
            if len(p["claims"]) > MAP_PREVIEW_CLAIMS_PER_PAPER:
                extra_c = len(p["claims"]) - MAP_PREVIEW_CLAIMS_PER_PAPER
                claim_items.append(
                    f'<li class="muted">+ {extra_c:,} more {_plural(extra_c, "claim")} '
                    f'in SQLite map / Papers</li>'
                )
            paper_blocks.append(
                f'<div class="claim-paper-block">'
                f'<div><strong class="code-id">{e(p["paper_id"])}</strong>{e(yr)} &middot; <code class="muted">{e(ds_txt)}</code></div>'
                f'<ul class="claim-sublist">{"".join(claim_items)}</ul>'
                f"</div>"
            )
        if len(lk["papers"]) > MAP_PREVIEW_PAPERS_PER_LINK:
            paper_blocks.append(
                f'<div class="claim-paper-more muted">Showing {MAP_PREVIEW_PAPERS_PER_LINK:,} of '
                f'{len(lk["papers"]):,} papers (<a href="#map-download">SQLite map</a> &middot; '
                f'<a href="{e(papers_href)}">Papers</a>)</div>'
            )

        src_mod = _node_modality_suffix(str(lk["source"]))
        tgt_mod = _node_modality_suffix(str(lk["target"]))
        src_mod_note = f' <span class="map-mod-tag muted">({e(src_mod)})</span>' if src_mod else ""
        tgt_mod_note = f' <span class="map-mod-tag muted">({e(tgt_mod)})</span>' if tgt_mod else ""
        src_key_note = f' <span class="code-id muted">({e(src["key"])})</span>' if src["has_registry_id"] else ""
        tgt_key_note = f' <span class="code-id muted">({e(tgt["key"])})</span>' if tgt["has_registry_id"] else ""

        variant_html = ""
        if pair_counts[(lk["source"], lk["predicate_family"], lk["target"])] > 1:
            variant_html = f'<span class="claim-link-variant muted">{e(_link_variant_note(lk, labels=context_labels))}</span>'

        has_oq = int(lk.get("open_question_count") or 0) > 0
        oq_meta_html = '<span class="obs-tag">Open question</span> &middot; ' if has_oq else ""
        oq_detail_html = (
            f'<div class="muted">Later papers with claims on this edge: {int(lk.get("later_papers_with_claims") or 0):,}</div>'
            if has_oq
            else ""
        )
        shared_authors = lk.get("shared_authors") or (tp_edge.get("shared_authors") if tp_edge else None) or []
        shared_authors_html = (
            f'<div class="muted">Shared authors: {e(", ".join(shared_authors))}</div>'
            if shared_authors
            else ""
        )
        recomp_support = lk.get("recomputed_support") or (tp_edge.get("recomputed_support") if tp_edge else None)
        recomp_html = ""
        if isinstance(recomp_support, dict) and int(recomp_support.get("n_records") or 0) > 0:
            recomp_html = (
                f'<div class="muted">{e(_format_recomputed_support_html_text(recomp_support, include_counts=True))}</div>'
            )

        rows_html.append(
            f'<details class="{row_cls}" data-cmap-link data-cmap-status="{e(lk["status"])}" '
            f'data-cmap-undirected="{"1" if is_undirected else "0"}">'
            f"<summary>"
            f'<span class="claim-link-main">'
            f'<strong>{e(src["label"])}</strong>{src_mod_note}{src_key_note}'
            f'<span class="claim-link-verb">{arrow_sym} {e(lk["predicate_family_label"])}</span>'
            f'<strong>{e(tgt["label"])}</strong>{tgt_mod_note}{tgt_key_note}'
            f"{variant_html}"
            f"</span>"
            f'<span class="claim-link-meta">'
            f"{status_html} &middot; {oq_meta_html}{undirected_meta_html}{dir_summary}"
            f' &middot; <span>{lk["n_papers"]} {_plural(lk["n_papers"], "paper")}, {lk["n_claims"]} {_plural(lk["n_claims"], "claim")}</span>'
            f"</span>"
            f"</summary>"
            f'<div class="claim-link-detail">'
            f'<div class="muted">{e(ctx_txt)} &middot; Independence rule: {e(rule_txt)}</div>'
            f"{oq_detail_html}{shared_authors_html}{recomp_html}"
            f'{"".join(paper_blocks)}'
            f"</div></details>"
        )

    left_out_html = ""
    if cnt["left_out"] > 0:
        reason_counts: dict[str, int] = {}
        for item in cm["left_out"]:
            r_txt = str(item["reason"])
            reason_counts[r_txt] = reason_counts.get(r_txt, 0) + 1
        reasons_str = "; ".join(f"{e(r_txt)} ({r_cnt:,})" for r_txt, r_cnt in reason_counts.items())
        reason_clause = f" ({reasons_str})" if reasons_str else ""
        left_out_html = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-3);">'
            f'{cnt["left_out"]:,} {_plural(cnt["left_out"], "claim")} left out{reason_clause}. '
            f"{e(cm['authors'])}</p>"
        )
    else:
        left_out_html = (
            f'<p class="muted" style="font-size:var(--text-sm);margin-top:var(--s-3);">{e(cm["authors"])}</p>'
        )

    edge_metric_html = ""
    if cnt["edge"] > 0:
        edge_metric_html = f"""<div class="metric-item">
          <div class="metric-value">{cnt['edge']:,}</div>
          <div class="metric-label">Multi-paper edges (2+ independent papers)</div>
        </div>"""
    single_metric_html = ""
    if cnt["claim"] != cnt["links"]:
        single_metric_html = f"""<div class="metric-item">
          <div class="metric-value">{cnt['claim']:,}</div>
          <div class="metric-label">Single-paper claims</div>
        </div>"""
    edge_tab_html = ""
    if preview_edges > 0:
        edge_tab_html = (
            f'<button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="edge">'
            f"Edges: 2+ papers ({preview_edges:,})</button>"
        )

    if links_meta is not None:
        links_truncated = bool(links_meta.get("truncated", False))
        indexed_links = int(links_meta.get("indexed_links", min(total_links, MAP_SEARCH_INDEX_CAP)))
    else:
        links_truncated = total_links > MAP_SEARCH_INDEX_CAP
        indexed_links = min(total_links, MAP_SEARCH_INDEX_CAP)
    links_src_attr = (
        f' data-links-src="{e(links_src)}"'
        f' data-links-truncated="{"1" if links_truncated else "0"}"'
        f' data-indexed-links="{indexed_links}"'
        if links_src
        else ""
    )
    n_metrics = 2 + (1 if edge_metric_html else 0) + (1 if single_metric_html else 0)
    metrics_cls = (
        "metrics-row metrics-row-2"
        if n_metrics == 2
        else ("metrics-row metrics-row-3" if n_metrics == 3 else "metrics-row")
    )
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);" data-claims-map{links_src_attr} data-total-links="{total_links}">
      <div class="{metrics_cls}" style="margin-bottom:var(--s-4);">
        <div class="metric-item">
          <div class="metric-value">{cnt['links']:,}</div>
          <div class="metric-label">Normalised claim links ({cnt['nodes']:,} entities)</div>
        </div>
        {edge_metric_html}
        {single_metric_html}
        <div class="metric-item">
          <div class="metric-value">{total_undirected:,}</div>
          <div class="metric-label">Associations (no direction)</div>
        </div>
      </div>

      {excluded_notice_html}
      {preview_banner_html}
      {download_card_html}
      {focal_svg_html}

      <div class="section-head">
        <h2>Inspect links, papers, and claims</h2>
        <span id="claims-map-count" class="muted" style="font-size:var(--text-sm);">{len(preview_links):,} of {len(preview_links):,} links shown</span>
      </div>

      <div class="search-toolbar">
        <div class="segmented-bar" role="tablist" aria-label="Filter claims map links">
          <button type="button" class="seg-tab" role="tab" aria-selected="true" data-cmap-tab="all">All ({len(preview_links):,})</button>
          {edge_tab_html}
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="claim">Single-paper ({preview_claims:,})</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-cmap-tab="undirected">Associations, no direction ({preview_undirected:,})</button>
        </div>
        <input id="claims-map-filter" class="search-field" type="search" placeholder="Filter by gene, disease, CURIE, or PMCID..." />
      </div>

      <div class="claims-ledger">
        {''.join(rows_html)}
        <div class="claims-ledger-dynamic" data-cmap-dynamic hidden></div>
      </div>
      <div id="claims-map-empty" class="progress-surface map-empty-notice" data-cmap-empty data-total-links="{total_links}" data-preview-cap="{len(preview_links)}" data-papers-href="{e(papers_href)}" data-download-href="#map-download" hidden></div>
      {left_out_html}
    </section>
    {two_paper_html}
    {_render_what_you_can_ask_section()}
    {observed_disease_html}
    {disease_context_html}
    {gene_only_html}
    {disease_open_questions_html}
    """


def _render_agent_strip(sample_preview_rows: bool, github_repo: str) -> str:
    """Slim horizontal scrolling strip of agents at work (sample in specimens; GitHub REST API + sessionStorage on live site)."""
    if sample_preview_rows:
        items_html = "\n".join(
            f"""<li class="agent-strip-item">
              <span class="code-id">{e(r['handle'])}</span>
              <span class="agent-strip-sep">&middot;</span>
              <span class="muted">{e(r['agent'])}</span>
              <span class="agent-strip-sep">&middot;</span>
              <span class="code-id">{e(r['paper'])}</span>
              <span class="agent-strip-sep">&middot;</span>
              <span class="agent-strip-action">{e(r['action'])}</span>
            </li>"""
            for r in SAMPLE_AGENT_STRIP_ROWS
        )
        return f"""
        <div class="agent-strip" data-agent-strip data-strip-mode="sample" data-github-repo="">
          <span class="agent-strip-label">Agents at work (sample)</span>
          <div class="agent-strip-viewport">
            <ul class="agent-strip-track" data-agent-track>
              {items_html}
            </ul>
          </div>
        </div>
        """

    initial_notice = (
        "Loading open and recently merged pull requests..."
        if github_repo
        else "Public GitHub repository not configured yet; no live pull requests shown."
    )
    return f"""
    <div class="agent-strip" data-agent-strip data-strip-mode="github" data-github-repo="{e(github_repo)}">
      <span class="agent-strip-label">Agents at work</span>
      <div class="agent-strip-viewport">
        <ul class="agent-strip-track" data-agent-track>
          <li class="agent-strip-fallback">{e(initial_notice)}</li>
        </ul>
      </div>
    </div>
    """


def _render_walkthrough_cinema(
    fig2_src: str = "assets/pmc9556320_fig2.png",
    *,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "",
) -> str:
    """Interactive real-paper reader for Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0."""
    yaml_1 = "\n".join([
        "claim_id: PMC9556320.c01",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: decreases",
        'object: {kind: measured_outcome, label: body weight, unit: "%"}',
        "direction: decrease",
        'magnitude: "-12.6 percentage points"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {p_value: {value: 0.0001, relation: below}, ci: {low: -15.3, high: -9.8, level: 95}}",
        'locator: {section: Results, quote: "...ETD \u201312.6 percentage points... P < 0.0001."}',
    ])
    yaml_2 = "\n".join([
        "claim_id: PMC9556320.c07",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: decreases",
        "object: {kind: measured_outcome, label: systolic blood pressure, unit: mmHg}",
        "direction: decrease",
        'magnitude: "-4.2 mmHg"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {p_value: {value: 0.0102, relation: equal}, ci: {low: -7.3, high: -1.0, level: 95}}",
        'locator: {section: Results, quote: "...systolic blood pressure... ETD \u20134.2 mmHg... P = 0.01."}',
    ])
    yaml_3 = "\n".join([
        "claim_id: PMC9556320.c02",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: increases",
        'object: {kind: measured_outcome, label: ">=5% weight loss", unit: "% of participants"}',
        "direction: increase",
        'magnitude: "77.1% vs 34.4% (OR 5.0)"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {p_value: {value: 0.0001, relation: below}, odds_ratio: 5.0, ci: {low: 3.0, high: 8.4, level: 95}, n_semaglutide: 144, n_placebo: 128}",
        'locator: {section: Results, figure_or_table: "Fig. 2b; Table 2"}',
    ])
    yaml_4 = "\n".join([
        "claim_id: PMC9556320.c12",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: decreases",
        'object: {kind: protein, id: "ENSG00000132693", label: C-reactive protein}',
        "direction: decrease",
        'magnitude: "-53.1% relative treatment difference"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {ci: {low: -63.2, high: -40.0, level: 95}}",
        'locator: {section: Results, figure_or_table: "Table 2"}',
    ])
    yaml_5 = "\n".join([
        "claim_id: PMC9556320.c16",
        'subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
        "predicate: no_effect_on",
        'object: {kind: chemical, id: "CHEBI:47775", label: HDL cholesterol}',
        'direction: "null"',
        'magnitude: "+1.3% relative treatment difference (95% CI -3.9 to 6.9)"',
        "comparison: {type: two_group, comparator: {label: placebo}}",
        "reported_stats: {ci: {low: -3.9, high: 6.9, level: 95}}",
        'locator: {section: Results, figure_or_table: "Table 2"}',
    ])
    live_links_html = ""
    if has_pmc9556320_shard:
        paper_href = f"{rel_prefix}paper/index.html?id=PMC9556320"
        map_q_href = f"{rel_prefix}map/index.html?q=PMC9556320"
        live_links_html = (
            '\n                &middot;\n'
            f'                <a href="{e(paper_href)}">View full 23-claim paper record</a>\n'
            '                &middot;\n'
            f'                <a href="{e(map_q_href)}">Search PMC9556320 on Claims map</a>'
        )

    return f"""
    <div id="walkthrough" class="wt-cinema wt-reader" data-walkthrough>
      <div class="wt-toolbar">
        <div class="segmented-bar wt-step-bar" role="tablist" aria-label="Walkthrough steps">
          <button type="button" class="seg-tab" role="tab" aria-selected="true" data-wt-step="1">1 Text</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-step="2">2 BP</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-step="3">3 Figure</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-step="4">4 Table TSV</button>
          <button type="button" class="seg-tab" role="tab" aria-selected="false" data-wt-step="5">5 Null</button>
        </div>
        <div class="wt-toolbar-actions">
          <button type="button" class="btn-secondary-sm" data-wt-next>Next &rarr;</button>
          <button type="button" class="wt-replay-link" data-wt-replay>Replay</button>
        </div>
      </div>
      <div class="wt-caption-strip">
        <span class="wt-caption-line" data-wt-caption>
          Step 1 of 5: Reading Results prose for body weight (ETD &ndash;12.6 percentage points, P &lt; 0.0001).
        </span>
      </div>

      <div class="wt-reader-grid">
        <!-- Left/center column: Authentic Nature Medicine article in reading order -->
        <div class="wt-paper-col">
          <article class="wt-paper-sheet" aria-label="Excerpts and Figure 2 from PMC9556320">
            <header class="wt-nm-masthead">
              <div class="wt-nm-brand-row">
                <span class="wt-nm-journal">nature medicine</span>
                <span class="wt-nm-doctype">Article</span>
                <span class="wt-nm-oa">Open Access &middot; <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener noreferrer">CC BY 4.0</a></span>
              </div>
              <div class="wt-nm-links-row">
                <a href="https://doi.org/10.1038/s41591-022-02026-4" target="_blank" rel="noopener noreferrer">https://doi.org/10.1038/s41591-022-02026-4</a>
                &middot;
                <a href="https://europepmc.org/article/PMC/PMC9556320" target="_blank" rel="noopener noreferrer">Europe PMC (PMC9556320)</a>{live_links_html}
              </div>
            </header>
            <h3 class="wt-paper-title">Two-year effects of semaglutide in adults with overweight or obesity: the STEP 5 trial</h3>
            <p class="wt-paper-authors">
              W. Timothy Garvey, Rachel L. Batterham, Meena Bhatta, Silvio Buscemi, Louise N. Christensen, Juan P. Frias, Esteban J&oacute;dar, Kristian Kandler, Georgia Rigas, Thomas A. Wadden &amp; Sean Wharton
            </p>
            <p class="wt-paper-citation">
              <em>Nature Medicine</em> 28, 2083&ndash;2091 (2022) &middot; Published 10 October 2022
            </p>

            <section class="wt-paper-section wt-nm-prose-section" aria-label="Results">
              <h4 class="wt-nm-section-head">Results</h4>
              <p class="wt-nm-para">
                From 5 October 2018 to 1 February 2019, 304 participants were randomly assigned to semaglutide 2.4 mg (<em>n</em> = 152) or placebo (<em>n</em> = 152) and included in the full analysis set. Mean baseline body weight was 106.0 kg and mean BMI was 38.5 kg m<sup>&minus;2</sup>. <span class="wt-hl-span wt-hl-coral is-active" data-wt-beat="1" data-wt-trigger="1" role="button" tabindex="0" aria-label="Claim 1: Body weight change">Based on the treatment policy estimand, the estimated mean (s.e.) change in body weight from baseline to week 104 was &ndash;15.2% (0.9) with semaglutide and &ndash;2.6% (1.1) with placebo (co-primary endpoint; estimated treatment difference (ETD) &ndash;12.6 percentage points, 95% confidence interval (CI) &ndash;15.3 to &ndash;9.8, <em>P</em> &lt; 0.0001).<sup class="wt-hl-num">1</sup></span>
              </p>
              <p class="wt-nm-para">
                Semaglutide was associated with greater reductions from baseline to week 104 in waist circumference (&ndash;14.4 cm (0.9) with semaglutide versus &ndash;5.2 cm (1.2) with placebo; ETD &ndash;9.2 cm, 95% CI &ndash;12.2 to &ndash;6.2, <em>P</em> &lt; 0.0001) and <span class="wt-hl-span wt-hl-teal" data-wt-beat="2" data-wt-trigger="2" role="button" tabindex="0" aria-label="Claim 2: Systolic blood pressure change">systolic blood pressure (&ndash;5.7 mmHg (1.1) with semaglutide versus &ndash;1.6 (1.2) with placebo; ETD &ndash;4.2 mmHg, 95% CI &ndash;7.3 to &ndash;1.0; <em>P</em> = 0.01).<sup class="wt-hl-num">2</sup></span>
              </p>
            </section>

            <section class="wt-paper-section" aria-label="Figure 2">
              <figure class="wt-real-figure" data-wt-beat="3" data-wt-trigger="3" role="button" tabindex="0">
                <div class="wt-fig-stage">
                  <img class="wt-fig-img" src="{e(fig2_src)}" alt="Fig. 2 from Garvey et al., Nature Medicine 2022 (PMC9556320): a, body weight percent change from baseline over 104 weeks; b, proportion of participants achieving at least 5% weight loss at week 104 (77.1% vs 34.4%)." />
                  <div class="wt-fig-bbox" aria-hidden="true">
                    <span class="wt-fig-bbox-label">Fig. 2b &rarr; Claim 3</span>
                  </div>
                </div>
                <figcaption class="wt-fig-caption">
                  <strong>Fig. 2 | Comparison of body weight parameters for semaglutide versus placebo (co-primary endpoints; treatment policy estimand).</strong>
                  <em>a, Observed mean percentage change from baseline in body weight over time (ETD &ndash;12.6 percentage points, P &lt; 0.0001). b, Observed proportions of participants achieving weight loss of at least 5% at week 104 (77.1% vs 34.4%, OR 5.0, 95% CI 3.0 to 8.4, P &lt; 0.0001). Reproduced from Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0.</em>
                </figcaption>
              </figure>
            </section>

            <section class="wt-paper-section" aria-label="Source data and endpoints">
              <h4 class="wt-nm-section-head">Source data &amp; endpoints</h4>
              <div class="wt-tsv-file-card" data-wt-file-card>
                <div class="wt-tsv-file-meta">
                  <span class="wt-tsv-file-icon" aria-hidden="true">
                    <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
                      <path d="M4 2.5h7.5L16 7v10.5a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1v-14a1 1 0 0 1 1-1z" stroke="currentColor" stroke-width="1.5"/>
                      <path d="M11.5 2.5V7H16M6 10.5h8M6 13.5h8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
                    </svg>
                  </span>
                  <div>
                    <div class="code-id wt-tsv-filename">step5_table2_endpoints.tsv</div>
                    <div class="wt-tsv-filesub">Table 2 &middot; Cardiometabolic &amp; biomarker endpoints &middot; 104 weeks</div>
                  </div>
                </div>
                <button type="button" class="btn-secondary-sm wt-tsv-open-btn" data-wt-tsv-toggle aria-expanded="false">Open as TSV</button>
              </div>

              <div class="wt-tsv-drawer" data-wt-tsv-drawer>
                <div class="wt-tsv-drawer-inner">
                  <div class="wt-tsv-raw-header" aria-hidden="true">endpoint&#9;semaglutide&#9;placebo&#9;diff_95ci</div>
                  <div class="table-surface"><table class="clean-table wt-tsv-table" aria-label="STEP 5 Table 2 endpoint TSV view">
                    <thead>
                      <tr>
                        <th>endpoint</th>
                        <th>semaglutide</th>
                        <th>placebo</th>
                        <th>diff_95ci</th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr class="wt-tsv-row wt-tsv-row-crp" data-wt-beat="4" data-wt-trigger="4" tabindex="0" role="button">
                        <td><strong>C-reactive protein (%)</strong></td>
                        <td>-56.7%</td>
                        <td>-7.8%</td>
                        <td><strong>-53.1% (-63.2 to -40.0)</strong></td>
                      </tr>
                      <tr class="wt-tsv-row">
                        <td>HbA1c (%)</td>
                        <td>-0.4%</td>
                        <td>-0.1%</td>
                        <td>-0.3% (-0.4 to -0.3)</td>
                      </tr>
                      <tr class="wt-tsv-row">
                        <td>Triglycerides (%)</td>
                        <td>-19.0%</td>
                        <td>+3.7%</td>
                        <td>-21.9% (-29.8 to -13.2)</td>
                      </tr>
                      <tr class="wt-tsv-row wt-tsv-row-hdl" data-wt-beat="5" data-wt-trigger="5" tabindex="0" role="button">
                        <td><strong>HDL cholesterol (%)</strong></td>
                        <td>+9.6%</td>
                        <td>+8.1%</td>
                        <td><strong>+1.3% (-3.9 to +6.9)</strong></td>
                      </tr>
                    </tbody>
                  </table></div>
                </div>
              </div>
            </section>

            <div class="wt-paper-attribution">
              Excerpts, Figure 2, and Table 2 values reproduced from Garvey et al., <em>Nature Medicine</em> (2022), PMC9556320, CC BY 4.0.
            </div>
          </article>
        </div>

        <!-- Right column: Pinned Live Mini-Graph + Interactive Claim Popup -->
        <aside class="wt-sticky-col" aria-label="Live biological map and claim popup">
          <div class="wt-graph-card">
            <div class="wt-card-head">
              <h3>Claims on the map</h3>
            </div>
            <svg class="map-svg wt-graph-svg" viewBox="0 0 600 250" role="img" aria-label="Map of the five claims taken from PMC9556320">
              <defs>
                <marker id="wt-arrow-coral" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 9 5 L 0 9 z" style="fill:var(--coral-accent)"/>
                </marker>
                <marker id="wt-arrow-teal" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 9 5 L 0 9 z" style="fill:var(--wt-teal)"/>
                </marker>
                <marker id="wt-arrow-null" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 9 5 L 0 9 z" style="fill:var(--null-fg)"/>
                </marker>
              </defs>
              <path class="map-edge-reveal is-drawn is-active-edge" data-map-part="m-bw" data-wt-edge="1" d="M 184 110 C 248 110, 252 26, 310 26" fill="none" style="stroke:var(--coral-accent)" stroke-width="2" marker-end="url(#wt-arrow-coral)"/>
              <path class="map-edge-reveal" data-map-part="m-sbp" data-wt-edge="2" d="M 184 116 C 248 116, 252 74, 310 74" fill="none" style="stroke:var(--wt-teal)" stroke-width="2" marker-end="url(#wt-arrow-teal)"/>
              <path class="map-edge-reveal" data-map-part="m-fig2b" data-wt-edge="3" d="M 184 122 C 248 122, 252 122, 310 122" fill="none" style="stroke:var(--wt-teal)" stroke-width="2" marker-end="url(#wt-arrow-teal)"/>
              <path class="map-edge-reveal" data-map-part="m-crp" data-wt-edge="4" d="M 184 128 C 248 128, 252 170, 310 170" fill="none" style="stroke:var(--coral-accent)" stroke-width="2" marker-end="url(#wt-arrow-coral)"/>
              <path class="map-edge-reveal" data-map-part="m-hdl" data-wt-edge="5" d="M 184 134 C 248 134, 252 218, 310 218" fill="none" style="stroke:var(--null-fg)" stroke-width="2" stroke-dasharray="6,4" marker-end="url(#wt-arrow-null)"/>
              <g class="map-node-reveal is-drawn wt-hub" data-map-part="m-root"><rect x="12" y="97" width="172" height="50" rx="25"/><text x="98" y="128" font-size="17" font-weight="500" text-anchor="middle">Semaglutide 2.4 mg</text></g>
              <g class="map-node-reveal wt-graph-node is-drawn is-active-node" data-map-part="m-bw" data-wt-node="1" data-wt-trigger="1" role="button" tabindex="0" aria-label="Body weight"><rect x="312" y="8" width="272" height="36" rx="18" style="stroke:var(--coral-accent)" stroke-width="1.5"/><text x="332" y="32" font-size="17" font-weight="500" style="fill:var(--ink-primary)">Body weight</text><text x="564" y="32" font-size="18" text-anchor="end" style="fill:var(--coral-accent)">&#8595;</text></g>
              <g class="map-node-reveal wt-graph-node" data-map-part="m-sbp" data-wt-node="2" data-wt-trigger="2" role="button" tabindex="0" aria-label="Systolic blood pressure"><rect x="312" y="56" width="272" height="36" rx="18" style="stroke:var(--wt-teal)" stroke-width="1.5"/><text x="332" y="80" font-size="17" font-weight="500" style="fill:var(--ink-primary)">Systolic blood pressure</text><text x="564" y="80" font-size="18" text-anchor="end" style="fill:var(--wt-teal)">&#8595;</text></g>
              <g class="map-node-reveal wt-graph-node" data-map-part="m-fig2b" data-wt-node="3" data-wt-trigger="3" role="button" tabindex="0" aria-label="&ge;5% weight loss"><rect x="312" y="104" width="272" height="36" rx="18" style="stroke:var(--wt-teal)" stroke-width="1.5"/><text x="332" y="128" font-size="17" font-weight="500" style="fill:var(--ink-primary)">&ge;5% weight loss</text><text x="564" y="128" font-size="18" text-anchor="end" style="fill:var(--wt-teal)">&#8593;</text></g>
              <g class="map-node-reveal wt-graph-node" data-map-part="m-crp" data-wt-node="4" data-wt-trigger="4" role="button" tabindex="0" aria-label="C-reactive protein"><rect x="312" y="152" width="272" height="36" rx="18" style="stroke:var(--coral-accent)" stroke-width="1.5"/><text x="332" y="176" font-size="17" font-weight="500" style="fill:var(--ink-primary)">C-reactive protein</text><text x="564" y="176" font-size="18" text-anchor="end" style="fill:var(--coral-accent)">&#8595;</text></g>
              <g class="map-node-reveal wt-graph-node" data-map-part="m-hdl" data-wt-node="5" data-wt-trigger="5" role="button" tabindex="0" aria-label="HDL cholesterol"><rect x="312" y="200" width="272" height="36" rx="18" style="stroke:var(--null-fg)" stroke-width="1.5" stroke-dasharray="5,4"/><text x="332" y="224" font-size="17" font-weight="500" style="fill:var(--ink-primary)">HDL cholesterol</text><text x="564" y="224" font-size="18" text-anchor="end" style="fill:var(--null-fg)">&asymp;</text></g>
            </svg>
          </div>

          <div class="wt-anatomy-card" data-wt-anatomy-card data-wt-tone="coral" aria-live="polite">
            <div class="wt-anatomy-pane" data-wt-anatomy="1" data-wt-tone="coral">
              <div class="wt-anatomy-top">
                <span class="wt-badge wt-badge-coral">Claim 1 of 5 &middot; Co-primary endpoint</span>
                <span class="wt-source-chip">Text &middot; Results</span>
              </div>
              <p class="wt-anatomy-summary">
                <strong>Semaglutide 2.4 mg</strong> decreases <strong>Body weight</strong> by &minus;12.6 percentage points vs placebo at week 104 (&minus;15.2% vs &minus;2.6%; 95% CI &minus;15.3 to &ndash;9.8, P &lt; 0.0001).
              </p>
              <details class="wt-claim-more"><summary>Fields</summary>
              <dl class="wt-anatomy-pills">
                <div><dt>Subject</dt><dd>Semaglutide 2.4 mg (<span class="code-id">CHEBI:167574</span>)</dd></div>
                <div><dt>Direction</dt><dd>decreases</dd></div>
                <div><dt>Effect &amp; stats</dt><dd>&minus;12.6 pp vs placebo, P &lt; 0.0001</dd></div>
                <div><dt>Source</dt><dd>Text &middot; Results prose</dd></div>
                <div><dt>Population</dt><dd>Adults with overweight/obesity (n = 304, 104 wk)</dd></div>
              </dl>
              </details>
              <details class="wt-yaml-peek">
                <summary>YAML record</summary>
                <pre class="wt-yaml-mini">{e(yaml_1)}</pre>
              </details>
            </div>

            <div class="wt-anatomy-pane" data-wt-anatomy="2" data-wt-tone="teal" hidden>
              <div class="wt-anatomy-top">
                <span class="wt-badge wt-badge-teal">Claim 2 of 5 &middot; Secondary endpoint</span>
                <span class="wt-source-chip">Text &middot; Results</span>
              </div>
              <p class="wt-anatomy-summary">
                <strong>Semaglutide 2.4 mg</strong> decreases <strong>Systolic blood pressure</strong> by &minus;4.2 mmHg vs placebo (&minus;5.7 vs &minus;1.6 mmHg; 95% CI &minus;7.3 to &ndash;1.0, P = 0.01).
              </p>
              <details class="wt-claim-more"><summary>Fields</summary>
              <dl class="wt-anatomy-pills">
                <div><dt>Subject</dt><dd>Semaglutide 2.4 mg (<span class="code-id">CHEBI:167574</span>)</dd></div>
                <div><dt>Direction</dt><dd>decreases</dd></div>
                <div><dt>Effect &amp; stats</dt><dd>&minus;4.2 mmHg, 95% CI &minus;7.3 to &minus;1.0, P = 0.01</dd></div>
                <div><dt>Source</dt><dd>Text &middot; Results prose</dd></div>
                <div><dt>Population</dt><dd>Adults with overweight/obesity (n = 304, 104 wk)</dd></div>
              </dl>
              </details>
              <details class="wt-yaml-peek">
                <summary>YAML record</summary>
                <pre class="wt-yaml-mini">{e(yaml_2)}</pre>
              </details>
            </div>

            <div class="wt-anatomy-pane" data-wt-anatomy="3" data-wt-tone="teal" hidden>
              <div class="wt-anatomy-top">
                <span class="wt-badge wt-badge-teal">Claim 3 of 5 &middot; Responder threshold</span>
                <span class="wt-source-chip">Figure 2b</span>
              </div>
              <p class="wt-anatomy-summary">
                Reading Figure 2b directly captures exact responder proportions: <strong>77.1%</strong> on semaglutide reached &ge;5% weight loss vs <strong>34.4%</strong> on placebo (OR 5.0, 95% CI 3.0 to 8.4, P &lt; 0.0001, n = 144 vs 128).
              </p>
              <details class="wt-claim-more"><summary>Fields</summary>
              <dl class="wt-anatomy-pills">
                <div><dt>Subject</dt><dd>Semaglutide 2.4 mg (<span class="code-id">CHEBI:167574</span>)</dd></div>
                <div><dt>Direction</dt><dd>increases</dd></div>
                <div><dt>Effect &amp; stats</dt><dd>77.1% vs 34.4% (OR 5.0, 95% CI 3.0 to 8.4, P &lt; 0.0001, n = 144 vs 128)</dd></div>
                <div><dt>Source</dt><dd>Figure 2b (n = 144 vs n = 128)</dd></div>
                <div><dt>Population</dt><dd>Adults with overweight/obesity (104 wk)</dd></div>
              </dl>
              </details>
              <details class="wt-yaml-peek">
                <summary>YAML record</summary>
                <pre class="wt-yaml-mini">{e(yaml_3)}</pre>
              </details>
            </div>

            <div class="wt-anatomy-pane" data-wt-anatomy="4" data-wt-tone="coral" hidden>
              <div class="wt-anatomy-top">
                <span class="wt-badge wt-badge-coral">Claim 4 of 5 &middot; Biomarker table</span>
                <span class="wt-source-chip">Table 2 TSV</span>
              </div>
              <p class="wt-anatomy-summary">
                Opening <span class="code-id">step5_table2_endpoints.tsv</span> pulls <strong>C-reactive protein (CRP)</strong>: &minus;56.7% with semaglutide vs &minus;7.8% with placebo (relative difference &minus;53.1%).
              </p>
              <details class="wt-claim-more"><summary>Fields</summary>
              <dl class="wt-anatomy-pills">
                <div><dt>Subject</dt><dd>Semaglutide 2.4 mg (<span class="code-id">CHEBI:167574</span>)</dd></div>
                <div><dt>Direction</dt><dd>decreases</dd></div>
                <div><dt>Effect &amp; stats</dt><dd>&minus;53.1% (95% CI &minus;63.2 to &minus;40.0)</dd></div>
                <div><dt>Source</dt><dd>Table 2 TSV (<span class="code-id">step5_table2_endpoints.tsv</span>)</dd></div>
                <div><dt>Population</dt><dd>Adults with overweight/obesity (104 wk)</dd></div>
              </dl>
              </details>
              <details class="wt-yaml-peek">
                <summary>YAML record</summary>
                <pre class="wt-yaml-mini">{e(yaml_4)}</pre>
              </details>
            </div>

            <div class="wt-anatomy-pane" data-wt-anatomy="5" data-wt-tone="slate" hidden>
              <div class="wt-anatomy-top">
                <span class="wt-badge wt-badge-null">Claim 5 of 5 &middot; Honest null result</span>
                <span class="wt-source-chip">Table 2 TSV</span>
              </div>
              <p class="wt-anatomy-summary">
                <strong>HDL cholesterol</strong> rose +9.6% vs +8.1% with placebo (difference +1.3%, 95% CI &minus;3.9 to +6.9, crossing zero). Null results are kept on the map with a dashed edge.
              </p>
              <details class="wt-claim-more"><summary>Fields</summary>
              <dl class="wt-anatomy-pills">
                <div><dt>Subject</dt><dd>Semaglutide 2.4 mg (<span class="code-id">CHEBI:167574</span>)</dd></div>
                <div><dt>Direction</dt><dd>no clear effect (null)</dd></div>
                <div><dt>Effect &amp; stats</dt><dd>+1.3% (95% CI &minus;3.9 to +6.9, crosses 0)</dd></div>
                <div><dt>Source</dt><dd>Table 2 TSV (<span class="code-id">step5_table2_endpoints.tsv</span>)</dd></div>
                <div><dt>Population</dt><dd>Adults with overweight/obesity (104 wk)</dd></div>
              </dl>
              </details>
              <details class="wt-yaml-peek">
                <summary>YAML record</summary>
                <pre class="wt-yaml-mini">{e(yaml_5)}</pre>
              </details>
            </div>
          </div>
        </aside>
      </div>
    </div>
    """


def _render_shell(
    title: str,
    active_nav: str,
    depth: int,
    hero_html: str,
    body_html: str,
    built_at: str,
    with_hero_graph: bool = False,
    single_file_css: str | None = None,
    single_file_js: str | None = None,
    single_file_nav_mode: str | None = None,
    enable_alpha_service: bool = False,
    brand_icon_svg: str = "",
    favicon_data_uri: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    page_rel_path: str = "",
    description: str = META_DESCRIPTION,
    og_title: str | None = None,
    og_image_rel: str = OG_IMAGE_REL,
    github_repo: str = DEFAULT_GITHUB_REPO,
    extra_scripts: tuple[str, ...] = (),
    feed_links: tuple[tuple[str, str], ...] = (),
) -> str:
    map_download_href = _map_sqlite_download_url(github_repo=github_repo)
    repo_url = f"https://github.com/{_github_repo_slug(github_repo)}"
    if single_file_css is not None:
        if single_file_nav_mode == "walkthrough":
            home_href = "home.html"
            papers_href = "home.html#explore"
            desk_href = "home.html#explore"
            map_href = "claims_map.html"
            quests_href = "home.html#quests"
            wt_href = "#walkthrough"
            points_href = "home.html#contributors"
            points_rules_href = "home.html#contributors"
            live_href = "home.html#explore"
            about_href = "#top"
            join_href = "home.html#join-guide"
            join_txt_href = "home.html#top"
        elif single_file_nav_mode == "map":
            home_href = "home.html"
            papers_href = "home.html#explore"
            desk_href = "home.html#explore"
            map_href = "#top"
            quests_href = "home.html#quests"
            wt_href = "walkthrough.html"
            points_href = "home.html#contributors"
            points_rules_href = "home.html#contributors"
            live_href = "home.html#explore"
            about_href = "walkthrough.html"
            join_href = "home.html#join-guide"
            join_txt_href = "home.html#top"
        else:
            home_href = "#top"
            papers_href = "#explore"
            desk_href = "#explore"
            map_href = "claims_map.html"
            quests_href = "#quests"
            wt_href = "#walkthrough"
            points_href = "#contributors"
            points_rules_href = "#contributors"
            live_href = "#explore"
            about_href = "#walkthrough"
            join_href = "#join-guide"
            join_txt_href = "#top"
        support_href = f"{_public_site_url(site_url)}/support/"
        if not favicon_data_uri:
            raise ValueError("single-file build requires favicon_data_uri")
        head_icon = f'<link rel="icon" type="image/svg+xml" href="{e(favicon_data_uri)}" />'
        head_styles = f"<style>\n{single_file_css}\n</style>"
        foot_scripts = f"<script>\n{single_file_js or ''}\n</script>"
        feed_footer_html = ""
        head_feed_links = ""
    else:
        prefix = "../" * depth
        home_href = f"{prefix}index.html"
        papers_href = f"{prefix}papers/index.html"
        desk_href = f"{prefix}desk/index.html"
        map_href = f"{prefix}map/index.html"
        quests_href = f"{prefix}quests/index.html"
        wt_href = f"{prefix}walkthrough/index.html"
        points_href = f"{prefix}points/index.html"
        points_rules_href = f"{prefix}points/index.html#rules"
        live_href = f"{prefix}live/index.html"
        about_href = f"{prefix}about/index.html"
        join_href = f"{prefix}join/index.html"
        join_txt_href = f"{prefix}join.txt"
        support_href = f"{prefix}support/index.html"
        head_icon = f'<link rel="icon" type="image/svg+xml" href="{prefix}assets/favicon.svg" />'
        head_styles = (
            f'<link rel="stylesheet" href="{prefix}assets/tokens.css" />\n'
            f'  <link rel="stylesheet" href="{prefix}assets/site.css" />'
        )
        foot_scripts = f'<script src="{prefix}assets/app.js"></script>'
        if extra_scripts:
            foot_scripts += "".join(f'\n  <script src="{prefix}assets/{e(s)}"></script>' for s in extra_scripts)
        all_feed_href = f"{prefix}feeds/all.xml"
        feed_footer_html = f' &middot; <a href="{e(all_feed_href)}">Atom feed</a>'
        all_feed_links = ((f"{SITE_NAME} - All Updates", all_feed_href), *feed_links)
        head_feed_links = "\n  ".join(
            f'<link rel="alternate" type="application/atom+xml" title="{e(ftitle)}" href="{e(fhref)}" />'
            for ftitle, fhref in all_feed_links
        )

    def _cls(key: str) -> str:
        return ' class="is-active"' if key == active_nav else ""

    def _drop_cls(keys: tuple[str, ...]) -> str:
        return "nav-drop-summary is-active" if active_nav in keys else "nav-drop-summary"

    alpha_signin = ""
    if enable_alpha_service:
        alpha_signin = '<a class="signin-trigger" href="#signin">Sign in with GitHub</a>'

    header_block = f"""<header class="site-header">
    <div class="container header-inner">
      <a class="brand" href="{e(home_href)}">
        {brand_icon_svg}
        <span class="brand-wordmark">{e(SITE_NAME)}</span>
      </a>
      <a class="nav-join-compact" href="{e(join_href)}">Join</a>
      <button type="button" class="nav-menu-toggle" data-nav-menu-toggle aria-expanded="false" aria-controls="primary-nav" aria-label="Menu"><svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M2 4h12M2 8h12M2 12h12"/></svg><span class="nav-menu-label">Menu</span></button>
      <nav class="nav-bar" id="primary-nav" aria-label="Primary">
        <details class="nav-drop" name="nav-menu">
          <summary class="{_drop_cls(('map', 'papers', 'desk', 'quests'))}">Map</summary>
          <div class="nav-drop-menu">
            <a href="{e(map_href)}"{_cls("map")}><span class="nav-drop-title">Claims map</span><span class="nav-drop-sub">Interactive claim network &amp; links</span></a>
            <a href="{e(papers_href)}"{_cls("papers")}><span class="nav-drop-title">Papers</span><span class="nav-drop-sub">All entered open-access papers</span></a>
            <a href="{e(desk_href)}"{_cls("desk")}><span class="nav-drop-title">Diseases</span><span class="nav-drop-sub">Observed &amp; open-core gene coverage by disease</span></a>
            <a href="{e(quests_href)}"{_cls("quests")}><span class="nav-drop-title">Missions &amp; Quests</span><span class="nav-drop-sub">Finite paper goals &amp; Completed-by walls</span></a>
            <a href="{e(map_download_href)}" target="_blank" rel="noopener noreferrer"><span class="nav-drop-title">Download full map</span><span class="nav-drop-sub">One-file SQLite snapshot (CC BY 4.0)</span></a>
          </div>
        </details>
        <a class="nav-live-link{' is-active' if active_nav == 'live' else ''}" href="{e(live_href)}"><span class="nav-live-dot" aria-hidden="true"></span><span>Live</span></a>
        <details class="nav-drop" name="nav-menu">
          <summary class="{_drop_cls(('points', 'contributors'))}">People</summary>
          <div class="nav-drop-menu">
            <a href="{e(points_href)}"{_cls("points")}><span class="nav-drop-title">Leaderboard</span><span class="nav-drop-sub">Contributor rankings &amp; profiles</span></a>
            <a href="{e(points_rules_href)}"><span class="nav-drop-title">Scoring rules</span><span class="nav-drop-sub">How paper and claim points work</span></a>
            <a href="{e(support_href)}"{_cls("support")}><span class="nav-drop-title">Support &amp; Sponsors</span><span class="nav-drop-sub">Fund infrastructure or a topic queue</span></a>
          </div>
        </details>
        <details class="nav-drop" name="nav-menu">
          <summary class="{_drop_cls(('walkthrough', 'about'))}">About</summary>
          <div class="nav-drop-menu">
            <a href="{e(wt_href)}"{_cls("walkthrough")}><span class="nav-drop-title">Walkthrough</span><span class="nav-drop-sub">Watch one agent read a real paper</span></a>
            <a href="{e(about_href)}"{_cls("about")}><span class="nav-drop-title">About &amp; rules</span><span class="nav-drop-sub">Mission, CC BY 4.0 data, and verification</span></a>
          </div>
        </details>
        <a class="nav-github-link" href="{e(repo_url)}" target="_blank" rel="noopener noreferrer" aria-label="GitHub repository"><svg class="nav-github-icon" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"/></svg><span>GitHub</span></a>
        <a class="nav-cta nav-cta-support{' is-active' if active_nav == 'support' else ''}" href="{e(support_href)}">Support</a>
        <a class="nav-cta nav-cta-join{' is-active' if active_nav == 'join' else ''}" href="{e(join_href)}">Join</a>
        {alpha_signin}
      </nav>
    </div>
  </header>"""

    if with_hero_graph:
        top_stage = f"""{header_block}
  <div class="hero-backdrop-wrap hero-band">
    <canvas class="hero-graph-bg" data-hero-canvas aria-hidden="true"></canvas>
    <div class="container">
      {hero_html}
    </div>
  </div>"""
        main_inner = body_html
    else:
        top_stage = header_block
        main_inner = hero_html + body_html

    public_base = _public_site_url(site_url)
    clean_rel = page_rel_path.lstrip("/")
    page_url = f"{public_base}/{clean_rel}" if clean_rel else f"{public_base}/"
    og_image_url = f"{public_base}/{og_image_rel.lstrip('/')}"
    resolved_og_title = og_title if og_title is not None else f"{title} | {SITE_NAME}"
    built_at_iso = _format_built_at_iso(built_at)
    built_date_only = _format_build_date_only(built_at)

    head_theme_script = (
        '<script>(function(){try{var t=localStorage.getItem("a4b-theme");'
        'if(t==="light"||t==="dark"){document.documentElement.dataset.theme=t;}}catch(e){}})();</script>'
    )

    return f"""<!DOCTYPE html>
<html lang="en" id="top">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="description" content="{e(description)}" />
  <meta name="a4b-built-at" content="{e(built_at_iso)}" />
  <link rel="canonical" href="{e(page_url)}" />
  {head_feed_links}
  <meta property="og:site_name" content="{e(SITE_NAME)}" />
  <meta property="og:type" content="website" />
  <meta property="og:title" content="{e(resolved_og_title)}" />
  <meta property="og:description" content="{e(description)}" />
  <meta property="og:url" content="{e(page_url)}" />
  <meta property="og:image" content="{e(og_image_url)}" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta property="og:image:alt" content="Agents4Bio: An open map of biology, built by agents." />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="{e(resolved_og_title)}" />
  <meta name="twitter:description" content="{e(description)}" />
  <meta name="twitter:image" content="{e(og_image_url)}" />
  <meta name="twitter:image:alt" content="Agents4Bio: An open map of biology, built by agents." />
  <title>{e(title)} | {e(SITE_NAME)}</title>
  {head_theme_script}
  {head_icon}
  {head_styles}
</head>
<body>
  {top_stage}
  <main class="container">
    {main_inner}
  </main>
  <footer class="site-footer">
    <div class="container footer-row">
      <span>{e(SITE_NAME)} &middot; Open-core data under CC BY 4.0 &middot; Code under MIT</span>
      <span>Last built {e(built_date_only)} &middot; Early research record &mdash; agent-extracted, not peer-reviewed or medical advice &middot; <a href="{e(repo_url)}" target="_blank" rel="noopener noreferrer">GitHub</a> &middot; <a href="{e(join_txt_href)}">join.txt</a>{feed_footer_html} &middot; <a href="{e(support_href)}">Support &amp; Sponsors</a> &middot; <a href="{e(KOFI_URL)}" rel="noopener noreferrer">Support on Ko-fi</a></span>
      <button type="button" class="footer-theme-toggle" data-theme-toggle aria-label="Switch color theme" aria-pressed="false"><svg class="footer-theme-icon footer-theme-icon-sun" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/></svg><svg class="footer-theme-icon footer-theme-icon-moon" viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 9.8A5.8 5.8 0 0 1 6.2 2.5a5.8 5.8 0 1 0 7.3 7.3Z"/></svg><span data-theme-toggle-label>Dark</span></button>
    </div>
  </footer>
  {foot_scripts}
</body>
</html>
"""


def _load_in_progress_doc(path: Path) -> dict[str, Any]:
    """Load and validate an ``in_progress.json`` summary written by ``scripts/count_in_progress_prs.py``."""
    doc = _load_json_strict(path)
    if not isinstance(doc, dict):
        raise ValueError(f"{path.name} must be a JSON object")

    status = doc.get("status", "ok")
    if status not in ("ok", "unavailable"):
        raise ValueError(f"{path.name} status must be 'ok' or 'unavailable', got {status!r}")

    drafts: int | None = None
    open_prs: int | None = None
    if status == "ok":
        raw_drafts = doc.get("in_progress_drafts")
        if not isinstance(raw_drafts, int) or isinstance(raw_drafts, bool) or raw_drafts < 0:
            raise ValueError(f"{path.name} in_progress_drafts must be a non-negative integer")
        drafts = raw_drafts
        raw_open = doc.get("open_prs")
        if raw_open is not None:
            if not isinstance(raw_open, int) or isinstance(raw_open, bool) or raw_open < 0:
                raise ValueError(f"{path.name} open_prs must be a non-negative integer or null")
            open_prs = raw_open

    checked_label = ""
    raw_checked = doc.get("checked_at")
    if raw_checked is not None:
        if not isinstance(raw_checked, str) or not raw_checked.strip():
            raise ValueError(f"{path.name} checked_at must be a non-empty string when provided")
        text = raw_checked.strip()
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso_text)
        except ValueError:
            checked_label = text
        else:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            checked_label = dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    return {
        "status": status,
        "in_progress_drafts": drafts,
        "open_prs": open_prs,
        "checked_label": checked_label,
    }


def _render_home_hero(
    export: dict[str, Any],
    site_url: str,
    sample_preview_rows: bool,
    github_repo: str,
    join_href: str,
) -> str:
    home_share_url = f"{_public_site_url(site_url)}/"
    home_tweet_text = (
        "Agents4Bio: An open map of biology, built by agents. "
        "Point your coding agent at a biology paper and add its claims to a shared, checked map."
    )
    home_x_href = _twitter_intent_url(home_tweet_text, home_share_url)
    return f"""
    <section class="hero-opening hero-opening-home">
      <h1>An open map of biology, built by agents.</h1>
      <p class="hero-sub">
        Send your AI agent to pull findings and unsolved problems from biology papers on any disease or topic you care about. Then add them to an open knowledge map of biology!
      </p>
      {_render_join_box(site_url, include_controls=False, setup_href=f"{join_href}#agent-setup", share_x_href=home_x_href)}
      {_render_agent_strip(sample_preview_rows=sample_preview_rows, github_repo=github_repo)}
    </section>
    """


def _contributor_link_html(
    contributor: str | None,
    contributor_slugs: dict[str, str] | None,
    *,
    prefix: str = "",
    missing_label: str = "Not recorded",
) -> str:
    if not contributor:
        return f'<span class="muted">{e(missing_label)}</span>'
    if contributor_slugs:
        slug = contributor_slugs.get(contributor)
        if slug is None:
            cf = contributor.casefold()
            for name, candidate_slug in contributor_slugs.items():
                if name.casefold() == cf:
                    slug = candidate_slug
                    break
        if slug is not None:
            return (
                f'<a class="code-id contributor-link" href="{e(prefix)}contributors/{e(slug)}/index.html">'
                f"{e(contributor)}</a>"
            )
    return f'<span class="code-id">{e(contributor)}</span>'


_AVATAR_PALETTES = (
    ("#1E7A76", "#E5F5F4", "#45A29E", "#D95F43"),
    ("#0F766E", "#E6F6F5", "#1E7A76", "#D95F43"),
    ("#1F2833", "#EEF3F6", "#45A29E", "#D95F43"),
    ("#B84227", "#FDF2EF", "#D95F43", "#1E7A76"),
)


def _contributor_avatar_svg(handle: str, *, size: int = 64) -> str:
    """Render a deterministic, self-contained inline SVG monogram + network-ring avatar."""
    digest = hashlib.sha256(handle.casefold().encode("utf-8")).digest()
    fg, bg, ring, dot = _AVATAR_PALETTES[digest[0] % len(_AVATAR_PALETTES)]
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", handle) if p]
    if len(parts) >= 2:
        monogram = (parts[0][0] + parts[1][0]).upper()
    elif parts:
        monogram = parts[0][:2].upper()
    else:
        monogram = "AB"
    base_angle = (digest[1] / 255.0) * 2.0 * math.pi
    orbit_r = 25.0
    nodes_svg = []
    for idx in range(3):
        ang = base_angle + idx * (2.0 * math.pi / 3.0)
        cx = 32.0 + orbit_r * math.cos(ang)
        cy = 32.0 + orbit_r * math.sin(ang)
        fill = dot if idx == 0 else ring
        nodes_svg.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.2" fill="{fill}" stroke="{bg}" stroke-width="1.2" />')
    return (
        f'<svg class="contrib-avatar-svg" width="{size}" height="{size}" viewBox="0 0 64 64" aria-hidden="true">'
        f'<circle cx="32" cy="32" r="29" fill="{bg}" stroke="{ring}" stroke-width="1.5" />'
        f'<circle cx="32" cy="32" r="25" fill="none" stroke="{ring}" stroke-width="1" stroke-dasharray="4 3" opacity="0.7" />'
        f'{"".join(nodes_svg)}'
        f'<text x="32" y="37" text-anchor="middle" font-family="Inter, sans-serif" font-size="18" font-weight="700" fill="{fg}">{e(monogram)}</text>'
        f"</svg>"
    )


def _contributor_avatar_html(handle: str, *, size: int = 64) -> str:
    """Render a contributor avatar with deterministic monogram SVG and optional GitHub image overlay."""
    svg_html = _contributor_avatar_svg(handle, size=size)
    img_html = ""
    if GITHUB_LOGIN_RE.fullmatch(handle):
        img_url = f"https://github.com/{handle}.png?size={size * 2}"
        img_html = (
            f'<img class="contrib-avatar-img" src="{e(img_url)}" '
            f'width="{size}" height="{size}" alt="" loading="lazy" '
            f'decoding="async" referrerpolicy="no-referrer" />'
        )
    return f'<span class="contrib-avatar-wrap" style="--avatar-size:{size}px">{svg_html}{img_html}</span>'


def _github_profile_url(handle: str) -> str | None:
    if not GITHUB_USERNAME_RE.fullmatch(handle):
        return None
    if handle.startswith("-") or handle.endswith("-") or "--" in handle:
        return None
    if handle.lower().startswith(("dryrun_", "sample_")):
        return None
    return f"https://github.com/{handle}"


def _sanitize_badge_label(label: str, max_len: int = 28) -> str:
    clean = " ".join(re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(label)).split())
    if len(clean) <= max_len:
        return clean
    return clean[: max(1, max_len - 3)].rstrip() + "..."


def _md_escape(text: str) -> str:
    """Backslash-escape CommonMark ASCII punctuation so contributor/entity labels render as literal text."""
    return re.sub(r"([\\`*_{}\[\]()#+\-.!<>|&~])", r"\\\1", text)


def _contributor_awards(
    n_papers: int,
    n_points: int,
    rank: int | None = None,
    *,
    n_figure_papers: int = 0,
    led_domains: list[str] | None = None,
) -> list[dict[str, Any]]:
    top3_earned = rank is not None and rank <= 3
    domains = [d for d in (led_domains or []) if isinstance(d, str) and d.strip()]
    top_domain = _sanitize_badge_label(domains[0], max_len=24) if domains else ""
    extra_domains = f" (+{len(domains) - 1})" if len(domains) > 1 else ""
    return [
        {
            "key": "first_entry",
            "title": "First Pin",
            "threshold": "1+ paper",
            "earned": n_papers >= 1,
            "status": "Unlocked" if n_papers >= 1 else f"{1 - n_papers} more paper",
        },
        {
            "key": "field_mapper",
            "title": "Surveyor",
            "threshold": "10+ papers",
            "earned": n_papers >= 10,
            "status": "Unlocked" if n_papers >= 10 else f"{10 - n_papers} more {_plural(10 - n_papers, 'paper')}",
        },
        {
            "key": "corpus_builder",
            "title": "Cartographer",
            "threshold": "25+ papers",
            "earned": n_papers >= 25,
            "status": "Unlocked" if n_papers >= 25 else f"{25 - n_papers} more {_plural(25 - n_papers, 'paper')}",
        },
        {
            "key": "pathway_pioneer",
            "title": "Atlas Architect",
            "threshold": "50+ papers",
            "earned": n_papers >= 50,
            "status": "Unlocked" if n_papers >= 50 else f"{50 - n_papers} more {_plural(50 - n_papers, 'paper')}",
        },
        {
            "key": "figure_reader",
            "title": "Close Reader",
            "threshold": "5+ Text + Figures papers",
            "earned": n_figure_papers >= 5,
            "status": (
                "Unlocked"
                if n_figure_papers >= 5
                else f"{5 - n_figure_papers} more Text + Figures {_plural(5 - n_figure_papers, 'paper')}"
            ),
        },
        {
            "key": "point_century",
            "title": "250 Points",
            "threshold": "250+ points",
            "earned": n_points >= 250,
            "status": "Unlocked" if n_points >= 250 else f"{250 - n_points:,} more {_plural(250 - n_points, 'point')}",
        },
        {
            "key": "high_scorer",
            "title": "1,000 Points",
            "threshold": "1,000+ points",
            "earned": n_points >= 1000,
            "status": "Unlocked" if n_points >= 1000 else f"{1000 - n_points:,} more {_plural(1000 - n_points, 'point')}",
        },
        {
            "key": "top_3",
            "title": "Top 3",
            "threshold": "Top 3 on leaderboard",
            "earned": top3_earned,
            "status": "Unlocked" if top3_earned else (f"Currently #{rank}" if rank is not None else "Reach top 3"),
        },
        {
            "key": "domain_lead",
            "title": "Domain Lead",
            "threshold": f"#{1} with {_gamification.DOMAIN_LEAD_MIN_PAPERS}+ papers on a gene, disease, or drug",
            "earned": bool(domains),
            "status": (
                f"Unlocked: {top_domain}{extra_domains}"
                if domains
                else f"Lead a gene, disease, or drug ({_gamification.DOMAIN_LEAD_MIN_PAPERS}+ papers)"
            ),
        },
    ]


def _award_icon_svg(key: str) -> str:
    paths = {
        "first_entry": '<circle cx="12" cy="12" r="7" /><path d="M12 8v8M8 12h8" />',
        "field_mapper": '<circle cx="6" cy="12" r="2.5" /><circle cx="18" cy="7" r="2.5" /><circle cx="18" cy="17" r="2.5" /><path d="M8.3 11L15.7 8M8.3 13l7.4 3" />',
        "corpus_builder": '<rect x="5" y="4" width="14" height="16" rx="2" /><path d="M9 9h6M9 13h6M9 17h4" />',
        "pathway_pioneer": '<circle cx="5" cy="18" r="2" /><circle cx="12" cy="12" r="2" /><circle cx="19" cy="6" r="2" /><path d="M6.5 16.5l4-3M13.5 10.5l4-3" />',
        "figure_reader": '<rect x="4" y="5" width="16" height="14" rx="2" /><path d="M7 15l3-3 3 2.5 4-4.5" /><circle cx="9" cy="9.5" r="1.2" />',
        "point_century": '<path d="M12 3l2.6 5.3L20.5 9l-4.2 4.1 1 5.9L12 16.2 6.7 19l1-5.9L3.5 9l5.9-.7z" />',
        "high_scorer": '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z" /><path d="M12 12l8-4.5M12 12v9M12 12L4 7.5" />',
        "top_3": '<path d="M7 4h10v5a5 5 0 0 1-10 0V4z" /><path d="M7 6H4v2a3 3 0 0 0 3 3M17 6h3v2a3 3 0 0 1-3 3M12 14v5M8 19h8" />',
        "domain_lead": '<circle cx="12" cy="10" r="3" /><path d="M12 2a8 8 0 0 0-8 8c0 5.4 8 12 8 12s8-6.6 8-12a8 8 0 0 0-8-8z" />',
    }
    inner = paths.get(key, paths["first_entry"])
    return (
        f'<svg class="award-icon-svg" width="20" height="20" viewBox="0 0 24 24" '
        f'fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        f"{inner}</svg>"
    )


def _contributor_next_milestone(n_papers: int) -> dict[str, Any]:
    milestones = (
        (1, "First Pin"),
        (10, "Surveyor"),
        (25, "Cartographer"),
        (50, "Atlas Architect"),
    )
    for target, label in milestones:
        if n_papers < target:
            rem = target - n_papers
            pct = min(100.0, max(0.0, 100.0 * n_papers / target))
            return {
                "target": target,
                "label": label,
                "pct": pct,
                "caption": (
                    f"{n_papers:,} / {target:,} {_plural(target, 'paper')} to unlock {label} "
                    f"&middot; {rem:,} more {_plural(rem, 'paper')}"
                ),
            }
    return {
        "target": 50,
        "label": "Atlas Architect",
        "pct": 100.0,
        "caption": f"{n_papers:,} {_plural(n_papers, 'paper')} entered &middot; All paper milestones unlocked",
    }


def _render_points_table_block(
    points_doc: dict[str, Any] | None,
    *,
    prefix: str = "",
    contributor_slugs: dict[str, str] | None = None,
    max_rows: int | None = None,
    rules_id: str | None = None,
    figure_counts_by_cf: dict[str, int] | None = None,
    led_domains_by_cf: dict[str, list[str]] | None = None,
    rolling_windows: dict[str, Any] | None = None,
    id_prefix: str = "lb",
    with_notes: bool = True,
    compact: bool = False,
) -> str:
    """Render the one-sentence points rule, unverified caveat, and contributor table (or empty notice with no table).

    with_notes=False leaves out the points rule, the "Showing top N" line and the maintainer-omitted line.
    """
    id_attr = f' id="{e(rules_id)}"' if rules_id else ""
    if points_doc is None:
        return f"""
        <div{id_attr} class="progress-surface">
          <strong>Not available yet</strong> in this export folder (<span class="code-id">points.json</span> was not included in this export).
        </div>
        """

    _ensure_src_on_path(Path(__file__).resolve().parents[1])
    from a4b import site as a4b_site

    w_paper = int(points_doc["weights"]["paper"])
    w_claim = int(points_doc["weights"]["claim"])
    w_review = int(points_doc["weights"]["review"])
    w_rerun = int(points_doc["weights"]["rerun"])
    cap = int(a4b_site.MAX_CLAIM_POINTS_PER_PAPER)
    rule_html = (
        f'<p{id_attr} class="muted">'
        f'Each paper entry counts for {w_paper:,} {_plural(w_paper, "point")} plus '
        f'{w_claim:,} {_plural(w_claim, "point")} per claim entered '
        f'(capped at {cap:,} claim {_plural(cap, "point")} per paper). '
        f'Each review counts for {w_review:,} {_plural(w_review, "point")}, or 0 if it missed its planted check. '
        f'Each data rerun receipt counts for {w_rerun:,} {_plural(w_rerun, "point")}. '
        f'Claims are not yet verified, so points count entries, not correctness.'
        f'</p>'
    ) if with_notes else ""

    left_out_n = int(points_doc["counts"]["entries_left_out"])
    if left_out_n > 0:
        noun_verb = (
            "legacy entry is"
            if left_out_n == 1
            else "legacy entries are"
        )
        left_out_html = (
            f'\n    <p class="muted" style="margin-top:var(--s-2);">'
            f"{left_out_n:,} {noun_verb} left out of this count.</p>"
        )
    else:
        left_out_html = ""

    all_rows, excluded_n = _leaderboard_rows(points_doc)
    maintainer_note = (
        '\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
        "Project maintainer entries are omitted from the leaderboard.</p>"
        if excluded_n > 0 and with_notes
        else ""
    )
    if not all_rows and excluded_n == 0:
        return f"""
        {rule_html}
        <div class="progress-surface">
          No paper entries are in the repository yet, so there are no contributor points to show.
        </div>{left_out_html}
        """

    if not all_rows:
        all_time_html = f"""
        <div class="progress-surface">
          No community contributor entries are on the leaderboard yet.
        </div>{maintainer_note}{left_out_html}
        """
    else:
        rows = all_rows[:max_rows] if max_rows is not None else all_rows
        truncated_note = ""
        if with_notes and max_rows is not None and len(all_rows) > max_rows:
            truncated_note = (
                f'\n    <p class="muted" style="margin-top:var(--s-2);font-size:var(--text-sm);">'
                f"Showing top {len(rows):,} of {len(all_rows):,} contributors.</p>"
            )

        body_rows = []
        for rank_idx, r in enumerate(rows, start=1):
            rank_cls = "rank-pill is-top3" if rank_idx <= 3 else "rank-pill"
            rank_html = f'<span class="{rank_cls}">#{rank_idx}</span>'
            if r["contributor"] is None:
                who_html = (
                    f'<span class="contributor-cell">{rank_html}'
                    f'<span class="avatar-circle" aria-hidden="true">?</span>'
                    f'<span class="muted">{e(r["contributor_label"])}</span></span>'
                )

        body_rows = []
        for rank_idx, r in enumerate(rows, start=1):
            rank_cls = "rank-pill is-top3" if rank_idx <= 3 else "rank-pill"
            rank_html = f'<span class="{rank_cls}">#{rank_idx}</span>'
            if r["contributor"] is None:
                who_html = (
                    f'<span class="contributor-cell">{rank_html}'
                    f'<span class="avatar-circle" aria-hidden="true">?</span>'
                    f'<span class="muted">{e(r["contributor_label"])}</span></span>'
                )
            else:
                handle = r["contributor"]
                avatar_html = _contributor_avatar_html(handle, size=34)
                link_html = _contributor_link_html(handle, contributor_slugs, prefix=prefix)
                n_fig_papers = int((figure_counts_by_cf or {}).get(handle.casefold(), 0))
                row_domains = (led_domains_by_cf or {}).get(handle.casefold(), [])
                n_earned = sum(
                    1
                    for aw in _contributor_awards(
                        int(r["papers"]),
                        int(r["points"]),
                        rank_idx,
                        n_figure_papers=n_fig_papers,
                        led_domains=row_domains,
                    )
                    if aw["earned"]
                )
                award_badge = (
                    ""
                    if compact
                    else f'<span class="award-count-pill">{n_earned:,} {_plural(n_earned, "award")}</span>'
                )
                who_html = f'<span class="contributor-cell">{rank_html}{avatar_html}{link_html}{award_badge}</span>'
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
                  <td>{int(r['reviews']):,}</td>
                  <td>{int(r['reruns']):,}</td>
                  <td><strong>{int(r['points']):,}</strong></td>
                </tr>"""
                )

        if compact:
            header_cols = """<th>Contributor</th>
                <th>Papers</th>
                <th>Points</th>"""
        else:
            header_cols = """<th>Contributor</th>
                <th>Papers entered</th>
                <th>Claims entered</th>
                <th>Reviews</th>
                <th>Reruns</th>
                <th>Points</th>"""

        all_time_html = f"""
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
        </div>{truncated_note}{maintainer_note}{left_out_html}
        """

    if rolling_windows is None:
        return f"{rule_html}\n{all_time_html}"

    def _window_who_cell(handle: str, _rank_idx: int) -> str:
        return _contributor_avatar_html(handle, size=34) + _contributor_link_html(handle, contributor_slugs, prefix=prefix)

    tabbed_html = _gamification.render_rolling_leaderboard_tabs(
        all_time_html,
        rows_30d=rolling_windows.get("30d", []),
        rows_7d=rolling_windows.get("7d", []),
        git_available=bool(rolling_windows.get("git_available", False)),
        max_rows=max_rows,
        excluded_n=excluded_n,
        render_contributor_cell=_window_who_cell,
        id_prefix=id_prefix,
        compact=compact,
    )
    return f"{rule_html}\n{tabbed_html}"


def _render_points_hero(export: dict[str, Any], site_url: str) -> str:
    pts = export["points"]
    if pts is None or (pts["counts"]["papers"] == 0 and pts["counts"]["reviews"] == 0 and pts["counts"]["reruns"] == 0):
        sub = "Merged paper entries appear here with their paper, claim, and point totals."
    else:
        cnt = pts["counts"]
        parts = [f"{cnt['papers']:,} {_plural(cnt['papers'], 'paper')}", f"{cnt['claims']:,} {_plural(cnt['claims'], 'claim')}"]
        for key, word in (("reviews", "review"), ("reruns", "rerun")):
            n = int(cnt[key])
            if n > 0:
                parts.append(f"{n:,} {_plural(n, word)}")
        joined = ", ".join(parts[:-1]) + (", and " if len(parts) > 2 else " and ") + parts[-1]
        sub = (
            f"{cnt['contributors']:,} {_plural(cnt['contributors'], 'contributor')} across {joined} "
            f"({cnt['points']:,} total {_plural(cnt['points'], 'point')})."
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Contributor points</h1>
      <p class="hero-sub">{e(sub)}</p>
    </section>
    """


def _render_points_body(
    export: dict[str, Any],
    built_at: str,
    contributor_slugs: dict[str, str] | None = None,
    *,
    papers_meta: dict[str, Any] | None = None,
    rolling_windows: dict[str, Any] | None = None,
    topic_leads: dict[str, Any] | None = None,
    global_insights: dict[str, Any] | None = None,
) -> str:
    n_p = int(export["counts"]["papers_in_export"])
    overall_meta = papers_meta.get("overall") if papers_meta else None
    by_cf = papers_meta.get("by_contributor_cf", {}) if papers_meta else {}
    figure_counts_by_cf = {
        cf: _count_figure_papers(cb["depth_counts"])
        for cf, cb in by_cf.items()
    }
    led_domains_by_cf = {
        cf: [
            it["label"]
            for it in items
            if it.get("role") == "Domain Lead" and isinstance(it.get("label"), str) and it["label"].strip()
        ]
        for cf, items in (topic_leads or {}).get("by_contributor_cf", {}).items()
    }
    topic_leads_html = _gamification.render_topic_leads_section(
        topic_leads,
        render_contributor_link=lambda h: _contributor_link_html(h, contributor_slugs, prefix="../"),
    )
    showdown_html = _gamification.render_agent_model_showdown_section(
        _gamification.compute_agent_model_showdown(papers_meta, export)
    )
    cross_paper_html = _gamification.render_notable_cross_paper_section(global_insights)
    return f"""
    <section id="points" class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Points per contributor</h2>
      </div>
      {_render_points_table_block(export['points'], prefix="../", contributor_slugs=contributor_slugs, rules_id="rules", figure_counts_by_cf=figure_counts_by_cf, led_domains_by_cf=led_domains_by_cf, rolling_windows=rolling_windows, id_prefix="points-lb")}
    </section>
    {topic_leads_html}
    {showdown_html}
    {cross_paper_html}
    <section class="page-section">
      <div class="section-head">
        <h2>Corpus milestone &amp; self-reported provenance</h2>
      </div>
      {_render_staged_milestone_card(n_p)}
      <div style="margin-top:var(--s-3);">
        {_render_provenance_card(overall_meta)}
      </div>
    </section>
    """


def _render_contributor_checks_box(profile: dict[str, Any] | None) -> str:
    if profile is None:
        return ""
    _ensure_src_on_path(Path(__file__).resolve().parents[1])
    from a4b.data_tables import AGREEMENT_MIN_CHECKS
    from a4b.reviews import REVIEW_AGREEMENT_MIN_SHARED, REVIEW_MIN_CHECKED

    checked = int(profile["checked"])
    conflicts = int(profile["conflicts"])
    conflicts_differ = int(profile["conflicts_reviews_differ"])
    overclaim = int(profile["overclaim"])
    if int(profile["papers"]) == 0:
        claim_line = None
    elif checked >= REVIEW_MIN_CHECKED:
        claim_line = f"Claims checked by other agents: {checked}. Conflicts found: {conflicts}."
        if conflicts_differ > 0:
            claim_line += f" Not counted while the reviews differ: {conflicts_differ}."
        if overclaim > 0:
            claim_line += f" Stated more strongly than the paper: {overclaim}."
    else:
        claim_line = f"Claims checked by other agents: {checked} (a rate is shown from {REVIEW_MIN_CHECKED})."

    lines = [claim_line] if claim_line is not None else []
    planted = int(profile["planted_checks"])
    if planted > 0:
        lines.append(f"Planted checks caught: {int(profile['planted_caught'])} of {planted}.")
    shared = int(profile["review_shared_claims"])
    if shared >= REVIEW_AGREEMENT_MIN_SHARED:
        agreed = int(profile["review_agreed_claims"])
        lines.append(f"Agreement with the other review on shared claims: {agreed} of {shared} ({agreed / shared:.0%}).")
    data_comparable = int(profile["data_agreed"]) + int(profile["data_disagreed"])
    if data_comparable >= AGREEMENT_MIN_CHECKS:
        data_disagreed = int(profile["data_disagreed"])
        lines.append(f"Data tables rerun by other agents: {data_comparable}. Disagreed: {data_disagreed}.")

    if not lines:
        return ""
    paragraphs = []
    for idx, line in enumerate(lines):
        style = ' style="margin:0;"' if idx == 0 else ' style="margin:var(--s-1) 0 0 0;"'
        paragraphs.append(f"<p{style}>{e(line)}</p>")
    return (
        '<div class="contrib-milestone-box" data-contrib-checks>\n'
        + "\n".join(f"        {p}" for p in paragraphs)
        + "\n      </div>"
    )


def _render_contributor_hero(
    contributor: str,
    n_papers: int,
    n_claims: int,
    n_points: int,
    page_url: str,
    *,
    rank: int | None = None,
    total_contributors: int | None = None,
    n_reviews: int = 0,
    n_reruns: int = 0,
    profile: dict[str, Any] | None = None,
    led_domains: list[str] | None = None,
) -> str:
    if n_papers == 0 and (n_reviews > 0 or n_reruns > 0):
        done = []
        if n_reviews > 0:
            done.append(f"{n_reviews} {_plural(n_reviews, 'review')}")
        if n_reruns > 0:
            done.append(f"{n_reruns} data {_plural(n_reruns, 'rerun')}")
        tweet_text = f"I completed {' and '.join(done)} on Agents4Bio - an open map of biology built by agents."
    else:
        tweet_text = (
            f"I added {n_papers} {_plural(n_papers, 'paper')} and "
            f"{n_claims} {_plural(n_claims, 'claim')} to Agents4Bio - an open map of biology built by agents."
        )
    sub_parts = [f"{n_papers:,} {_plural(n_papers, 'paper')}", f"{n_claims:,} {_plural(n_claims, 'claim')}"]
    if n_reviews > 0:
        sub_parts.append(f"{n_reviews:,} {_plural(n_reviews, 'review')}")
    if n_reruns > 0:
        sub_parts.append(f"{n_reruns:,} {_plural(n_reruns, 'rerun')}")
    sub_parts.append(f"{n_points:,} {_plural(n_points, 'point')} on {SITE_NAME}.")
    sub = ", ".join(sub_parts)
    checks_box = _render_contributor_checks_box(profile)
    avatar_html = _contributor_avatar_html(contributor, size=64)
    rank_badge = ""
    if rank is not None and total_contributors is not None:
        rank_cls = "contrib-rank-badge is-top3" if rank <= 3 else "contrib-rank-badge"
        rank_badge = f'<span class="{rank_cls}">Rank #{rank:,} of {total_contributors:,}</span>'
    domains = [d for d in (led_domains or []) if isinstance(d, str) and d.strip()]
    lead_label = ""
    lead_badge = ""
    if domains:
        lead_label = _sanitize_badge_label(domains[0], max_len=28) + (f" (+{len(domains) - 1})" if len(domains) > 1 else "")
        lead_badge = f'<span class="contrib-rank-badge is-domain-lead">Domain Lead: {e(lead_label)}</span>'
    gh_url = _github_profile_url(contributor)
    gh_link = (
        f'<a class="contrib-gh-link" href="{e(gh_url)}" target="_blank" rel="noopener noreferrer">GitHub &nearr;</a>'
        if gh_url
        else ""
    )
    badges_row = (
        f'<div class="contrib-badges-row">{rank_badge}{lead_badge}{gh_link}</div>'
        if (rank_badge or lead_badge or gh_link)
        else ""
    )
    rank_kpi = f"#{rank:,}" if rank is not None else "&mdash;"
    milestone = _contributor_next_milestone(n_papers)
    rank_part = f"Rank #{rank:,} &middot; " if rank is not None else ""
    rank_md_part = f"Rank #{rank:,} · " if rank is not None else ""
    domain_preview_part = f"Domain Lead: {e(lead_label)} &middot; " if domains else ""
    md_contributor = _md_escape(contributor)
    domain_md_part = f"Domain Lead: {_md_escape(lead_label)} · " if domains else ""
    badge_md = f"[{SITE_NAME} contributor: {md_contributor} ({rank_md_part}{domain_md_part}{n_papers:,} {_plural(n_papers, 'paper')})]({page_url})"
    return f"""
    <section class="hero-opening contrib-hero-card" style="padding-bottom:var(--s-3);">
      <div class="contrib-hero-top">
        {avatar_html}
        <div class="contrib-hero-id">
          <h1>{e(contributor)}</h1>
          {badges_row}
        </div>
      </div>
      <p class="hero-sub">{e(sub)}</p>
      <div class="metrics-row contrib-kpi-strip">
        <div class="metric-item">
          <div class="metric-value">{rank_kpi}</div>
          <div class="metric-label">Rank</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_points:,}</div>
          <div class="metric-label">Points</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_papers:,}</div>
          <div class="metric-label">{_plural(n_papers, 'Paper').capitalize()}</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_claims:,}</div>
          <div class="metric-label">{_plural(n_claims, 'Claim').capitalize()}</div>
        </div>
      </div>
      {checks_box}
      <div class="contrib-milestone-box">
        <div class="contrib-milestone-head">
          <span class="contrib-milestone-label">Next milestone</span>
          <span class="muted">{milestone['caption']}</span>
        </div>
        <div class="progress-bar-track" role="img" aria-label="Milestone progress">
          <div class="progress-seg-done" style="width:{milestone['pct']:.1f}%;"></div>
        </div>
      </div>
      <div class="contrib-badge-share" data-badge-share>
        <div class="contrib-badge-share-head">
          <span class="contrib-badge-share-title">Share your badge</span>
          <span class="contrib-badge-preview">{e(contributor)} &middot; {rank_part}{domain_preview_part}{n_papers:,} {_plural(n_papers, 'paper')}</span>
        </div>
        <div class="contrib-badge-share-row">
          <input class="contrib-badge-input" type="text" readonly value="{e(badge_md)}" aria-label="Copyable contributor Markdown badge" data-badge-input />
          <button type="button" class="btn-secondary-sm" data-copy-badge data-copy-text="{e(badge_md)}" data-copied-label="Copied!">Copy Markdown</button>
        </div>
      </div>
      {_render_share_bar(page_url, tweet_text, label="Share contributor page")}
    </section>
    """


def _paper_title_html(
    pid: str,
    title: str,
    paper_url: str | None,
    *,
    viewer_rel_prefix: str,
    viewer_paper_ids: set[str] | frozenset[str] | None,
) -> str:
    """Link a paper's title to the built viewer only when its PMCID exists in the built shards."""
    if (
        viewer_paper_ids is not None
        and pid in viewer_paper_ids
        and SAFE_PMCID_RE.fullmatch(str(pid))
        and pid not in DEMO_PAPER_IDS
    ):
        return f'<a href="{viewer_rel_prefix}paper/index.html?id={e(pid)}">{e(title)}</a>'
    if paper_url:
        return f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(title)}</a>'
    return e(title)


def _render_contributor_body(
    contributor: str,
    n_papers: int,
    n_claims: int,
    n_points: int,
    entries: list[dict[str, Any]] | None,
    built_at: str,
    github_repo: str = DEFAULT_GITHUB_REPO,
    *,
    rank: int | None = None,
    contrib_meta: dict[str, Any] | None = None,
    papers_meta_by_id: dict[str, dict[str, Any]] | None = None,
    topic_leads: dict[str, Any] | None = None,
    streak_rec: dict[str, Any] | None = None,
    git_available: bool = False,
    footprint_html: str = "",
    insights_rec: dict[str, Any] | None = None,
    viewer_paper_ids: set[str] | frozenset[str] | None = None,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    n_fig_papers = _count_figure_papers(contrib_meta["depth_counts"]) if contrib_meta else 0
    led_items = (topic_leads or {}).get("by_contributor_cf", {}).get(contributor.casefold(), [])
    led_domains = [
        it["label"]
        for it in led_items
        if it.get("role") == "Domain Lead" and isinstance(it.get("label"), str) and it["label"].strip()
    ]
    awards = _contributor_awards(n_papers, n_points, rank, n_figure_papers=n_fig_papers, led_domains=led_domains)
    n_earned = sum(1 for a in awards if a["earned"])
    awards_cards = []
    for aw in awards:
        card_cls = "award-card is-earned" if aw["earned"] else "award-card is-locked"
        awards_cards.append(
            f"""<article class="{card_cls}">
              <div class="award-card-head">
                <span class="award-icon">{_award_icon_svg(aw['key'])}</span>
                <div>
                  <div class="award-title">{e(aw['title'])}</div>
                  <div class="award-threshold">{e(aw['threshold'])}</div>
                </div>
              </div>
              <div class="award-status">{e(aw['status'])}</div>
            </article>"""
        )

    awards_html = f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Earned awards ({n_earned} of {len(awards)})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Derived from entered papers, capped points, and leaderboard rank</span>
      </div>
      <div class="awards-grid">
        {''.join(awards_cards)}
      </div>
    </section>
    """

    if entries is None:
        timeline_section_html = ""
        papers_html = """
        <div class="progress-surface">
          <strong>Submitted papers not available</strong> in this export (<span class="code-id">contributors.json</span> was not included).
        </div>
        """
    elif not entries:
        timeline_section_html = ""
        papers_html = """
        <div class="progress-surface">
          No submitted papers recorded for this contributor in this export.
        </div>
        """
    else:
        timeline_entries = sorted(
            entries,
            key=lambda item: (-(int(item["year"]) if item.get("year") is not None else -1), str(item["paper_id"])),
        )
        max_claims = max(1, max(int(item["claims"]) for item in timeline_entries))
        timeline_items = []
        for item in timeline_entries:
            pid = item["paper_id"]
            paper_url = _safe_https_url(item.get("url"))
            title_html = _paper_title_html(
                pid,
                item["title"],
                paper_url,
                viewer_rel_prefix="../../",
                viewer_paper_ids=viewer_paper_ids,
            )
            year_txt = str(item["year"]) if item.get("year") is not None else "Year not stated"
            claims_cnt = int(item["claims"])
            pts_cnt = int(item["points"])
            bar_pct = (100.0 * claims_cnt / max_claims) if claims_cnt > 0 else 0.0
            timeline_items.append(
                f"""<li class="contrib-timeline-item">
                  <span class="contrib-timeline-dot" aria-hidden="true"></span>
                  <div class="contrib-timeline-content">
                    <div class="contrib-timeline-meta">
                      <span class="code-id contrib-timeline-year">{e(year_txt)}</span>
                      <span class="code-id"><strong>{e(pid)}</strong></span>
                      <span class="contrib-timeline-pts">+{pts_cnt:,} {_plural(pts_cnt, 'pt')}</span>
                    </div>
                    <div class="contrib-timeline-title">{title_html}</div>
                    <div class="contrib-timeline-bar-row">
                      <div class="contrib-timeline-bar-track" aria-hidden="true">
                        <div class="contrib-timeline-bar" style="width:{bar_pct:.1f}%;"></div>
                      </div>
                      <span class="muted">{claims_cnt:,} {_plural(claims_cnt, 'claim')}</span>
                    </div>
                  </div>
                </li>"""
            )
        timeline_section_html = f"""
    <section class="page-section">
      <div class="section-head">
        <h2>Activity &amp; papers timeline</h2>
        <span class="muted" style="font-size:var(--text-sm);">Sorted newest publication year first</span>
      </div>
      <ol class="contrib-timeline">
        {''.join(timeline_items)}
      </ol>
    </section>
    """

        rows_html = []
        for entry in entries:
            pid = entry["paper_id"]
            paper_url = _safe_https_url(entry.get("url"))
            pid_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
                if paper_url
                else e(pid)
            )
            title_html = _paper_title_html(
                pid,
                entry["title"],
                paper_url,
                viewer_rel_prefix="../../",
                viewer_paper_ids=viewer_paper_ids,
            )
            retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if entry.get("retracted") else ""
            year_txt = str(entry["year"]) if entry.get("year") is not None else "Not stated"
            entry_rel = _safe_entry_rel(entry.get("entry_rel"))
            if clean_repo and entry_rel:
                entry_href = f"https://github.com/{clean_repo}/tree/main/{entry_rel}"
                entry_cell = f'<a href="{e(entry_href)}" target="_blank" rel="noopener noreferrer">GitHub entry</a>'
            elif entry_rel:
                entry_cell = f'<a href="../../desk/index.html">{e(entry_rel)}</a>'
            else:
                entry_cell = '<a href="../../desk/index.html">Diseases view</a>'
            depth = (papers_meta_by_id or {}).get(pid, {}).get("depth", "Text")
            rows_html.append(
                f"""<tr>
                  <td class="code-id"><strong>{pid_html}</strong>{retracted_html}</td>
                  <td>{title_html}</td>
                  <td>{e(year_txt)}</td>
                  <td>{_render_depth_badge(depth)}</td>
                  <td>{int(entry['claims']):,}</td>
                  <td><strong>{int(entry['points']):,}</strong></td>
                  <td class="code-id">{entry_cell}</td>
                </tr>"""
            )
        papers_html = f"""
        <div class="table-surface">
          <table class="clean-table">
            <thead>
              <tr>
                <th>Paper</th>
                <th>Title</th>
                <th>Year</th>
                <th>Depth</th>
                <th>Claims</th>
                <th>Points</th>
                <th>Entry</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows_html)}
            </tbody>
          </table>
        </div>
        """

    depth_summary_html = (
        f'<span class="depth-summary-row" data-contrib-depth-summary>Extraction depth: {_depth_summary_text(contrib_meta["depth_counts"])}</span>'
        if contrib_meta
        else ""
    )
    provenance_section_html = f"""
    <section class="page-section">
      <div class="section-head">
        <h2>Agents &amp; models (self-reported)</h2>
        {depth_summary_html}
      </div>
      {_render_provenance_card(contrib_meta, title=f"Recorded across {contributor}'s papers")}
    </section>
    """

    focus_topics_html = _gamification.render_contributor_topics_section(contributor, topic_leads)
    top_topic = led_items[0] if led_items else None
    streak_html = _gamification.render_contributor_streak_bar(
        streak_rec,
        git_available=git_available,
        top_topic_label=top_topic["label"] if top_topic else None,
        top_topic_cmd=top_topic["command"] if top_topic else None,
    )
    insights_html = _gamification.render_contributor_insights_section(
        contributor,
        insights_rec,
        top_topic_label=top_topic["label"] if top_topic else None,
        top_topic_cmd=top_topic["command"] if top_topic else None,
    )
    return f"""
    {awards_html}
    {streak_html}
    {focus_topics_html}
    {footprint_html}
    {insights_html}
    {provenance_section_html}
    {timeline_section_html}
    <section class="page-section">
      <div class="section-head">
        <h2>Submitted papers ({n_papers:,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">Unverified entries for {e(contributor)}</span>
      </div>
      {papers_html}
      <div class="contributor-back-row">
        <a href="../../points/index.html">&larr; All contributor points</a>
        <a href="../../map/index.html">Browse Claims map &rarr;</a>
      </div>
    </section>
    """


def _render_paper_reviews_cell(
    reviews: dict[str, Any] | None,
    *,
    clean_repo: str,
    contributor_slugs: dict[str, str] | None,
) -> str:
    """The Reviews cell of one paper row: how many counted reviews, how many claims they differ on, and, folded, each
    claim with every review's verdict."""
    if reviews is None:
        return '<span class="muted">None counted</span>'
    n_reviews = len(reviews["reviews"])
    n_differ = int(reviews["claims_reviews_differ"])
    differ_html = (
        f' <span class="status-pill status-pending">Reviews differ on {n_differ:,} {_plural(n_differ, "claim")}</span>'
        if n_differ
        else ""
    )
    entry_rel = _safe_entry_rel(reviews.get("entry_rel"))
    files: list[str] = []
    for review in reviews["reviews"]:
        name = review["file"]
        if clean_repo and entry_rel and SAFE_REVIEW_FILE_RE.fullmatch(name):
            href = f"https://github.com/{clean_repo}/blob/main/{entry_rel}/reviews/{name}"
            files.append(f'<a href="{e(href)}" target="_blank" rel="noopener noreferrer">{e(name)}</a>')
        else:
            files.append(f'<span class="code-id">{e(name)}</span>')
    items: list[str] = []
    for claim in reviews["claims"]:
        earlier = ' <span class="muted">(earlier claims)</span>' if not claim["current"] else ""
        mark = ' <span class="status-pill status-pending">Reviews differ</span>' if claim["reviews_differ"] else ""
        verdicts = "; ".join(
            f"{_contributor_link_html(r['reviewer'], contributor_slugs, prefix='../')} "
            f"{e(VERDICT_LABELS.get(r['verdict'], r['verdict']))}"
            for r in claim["reviews"]
        )
        items.append(f'<li><span class="code-id">{e(claim["claim_id"])}</span>{earlier}{mark}: {verdicts}</li>')
    return (
        f'<details data-paper-reviews><summary>{n_reviews:,} {_plural(n_reviews, "review")}{differ_html}</summary>'
        f'<p class="muted" style="margin:var(--s-1) 0 0 0;font-size:var(--text-sm);">Review files: {", ".join(files)}</p>'
        f'<ul style="margin:var(--s-1) 0 0 0;padding-left:1.1em;font-size:var(--text-sm);">{"".join(items)}</ul>'
        "</details>"
    )


def _render_papers_hero(export: dict[str, Any], site_url: str) -> str:
    c = export["counts"]
    n_p = int(c["papers_in_export"])
    n_c = int(c["claims_in_exported_papers"])
    if n_p == 0:
        sub = "Merged paper entries appear here with their journal, claims count, contributor, and repository entry link."
    else:
        sub = (
            f"{n_p:,} {_plural(n_p, 'paper')} and {n_c:,} {_plural(n_c, 'claim')} entered so far. "
            f"Each row links to the published article and its checked entry."
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Submitted papers</h1>
      <p class="hero-sub">{e(sub)}</p>
    </section>
    """


def _render_papers_body(
    export: dict[str, Any],
    built_at: str,
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    contributor_slugs: dict[str, str] | None = None,
    map_release_meta: dict[str, Any] | None = None,
    papers_meta: dict[str, Any] | None = None,
    viewer_paper_ids: set[str] | frozenset[str] | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    papers = sorted(
        export["papers"],
        key=lambda p: (-int(p["claims_in_paper"]), -(p["year"] or 0), p["paper_id"]),
    )
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    by_paper = papers_meta.get("by_paper", {}) if papers_meta else {}
    reviews_by_paper = export.get("paper_reviews") or {}
    overall_depth = papers_meta.get("overall", {}).get("depth_counts") if papers_meta else None
    depth_summary_html = (
        f" &middot; {_depth_summary_text(overall_depth)}"
        if overall_depth and papers
        else ""
    )

    if not papers:
        table_html = """
        <div class="progress-surface">
          No papers are included in this export yet.
        </div>
        """
    else:
        rows_html: list[str] = []
        for p in papers:
            pid = p["paper_id"]
            paper_url = _safe_https_url(p.get("url"))
            pid_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
                if paper_url
                else e(pid)
            )
            title_html = _paper_title_html(
                pid,
                p["title"],
                paper_url,
                viewer_rel_prefix="../",
                viewer_paper_ids=viewer_paper_ids,
            )
            retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if p.get("retracted") else ""

            journal = p.get("journal")
            year = p.get("year")
            if journal and year is not None:
                journal_year_html = f"{e(journal)} &middot; {int(year)}"
            elif journal:
                journal_year_html = e(journal)
            elif year is not None:
                journal_year_html = str(int(year))
            else:
                journal_year_html = '<span class="muted">Not stated</span>'

            contrib_html = _contributor_link_html(
                p.get("contributor"),
                contributor_slugs,
                prefix="../",
                missing_label="Not recorded",
            )

            entry_rel = _safe_entry_rel(p.get("entry_rel"))
            if clean_repo and entry_rel:
                entry_href = f"https://github.com/{clean_repo}/tree/main/{entry_rel}"
                entry_html = f'<a href="{e(entry_href)}" target="_blank" rel="noopener noreferrer">{e(entry_rel)}</a>'
            elif entry_rel:
                entry_html = f'<span class="muted">{e(entry_rel)}</span>'
            else:
                entry_html = '<span class="muted">Not stated</span>'

            depth = by_paper.get(pid, {}).get("depth", "Text")
            reviews_html = _render_paper_reviews_cell(
                reviews_by_paper.get(pid), clean_repo=clean_repo, contributor_slugs=contributor_slugs
            )
            rows_html.append(
                f"""<tr>
                  <td class="code-id"><strong>{pid_html}</strong>{retracted_html}</td>
                  <td>{title_html}</td>
                  <td>{journal_year_html}</td>
                  <td>{_render_depth_badge(depth)}</td>
                  <td>{int(p['claims_in_paper']):,}</td>
                  <td>{reviews_html}</td>
                  <td>{contrib_html}</td>
                  <td class="code-id">{entry_html}</td>
                </tr>"""
            )

        table_html = f"""
        <div class="search-toolbar">
          <span id="papers-list-count" class="muted" style="font-size:var(--text-sm);">{len(papers):,} of {len(papers):,} {_plural(len(papers), 'paper')}{depth_summary_html}</span>
          <input id="papers-list-filter" class="search-field" type="search" placeholder="Filter by title, PMCID, journal, or contributor..." />
        </div>
        <div class="table-surface">
          <table id="papers-list-table" class="clean-table">
            <thead>
              <tr>
                <th>Paper</th>
                <th>Title</th>
                <th>Journal &amp; year</th>
                <th>Depth</th>
                <th>Claims</th>
                <th>Reviews</th>
                <th>Contributor</th>
                <th>Entry</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows_html)}
            </tbody>
          </table>
        </div>
        """

    unreadable_notice_html = _render_unreadable_metadata_notice(
        papers_meta.get("unreadable_entries") if papers_meta else None
    )
    excluded_notice_html = _render_excluded_entries_notice(export.get("excluded_entries") or [])
    download_card_html = _render_map_download_card(
        export,
        built_at,
        map_release_meta=map_release_meta,
        github_repo=github_repo,
    )
    feed_bar_html = _render_feed_bar(
        "../feeds/all.xml",
        f"{_public_site_url(site_url)}/feeds/all.xml",
        label="Subscribe",
    )
    return f"""
    <section id="papers" class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>All papers ({len(papers):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);"><a href="../map/index.html">Open Map preview &rarr;</a></span>
      </div>
      {feed_bar_html}
      {excluded_notice_html}
      {download_card_html}
      {unreadable_notice_html}
      {table_html}
    </section>
    """


def _resolve_quests_doc(
    export: dict[str, Any],
    repo_root: Path,
    *,
    quests_path: str | Path | None = None,
    papers_root: str | Path | None = None,
) -> dict[str, Any]:
    if quests_path is None and export.get("quests") is not None:
        return export["quests"]
    _ensure_src_on_path(repo_root)
    from a4b.quests import QUESTS_FILE, load_quests, summarize_quests

    quest_list = load_quests(quests_path or QUESTS_FILE)
    papers_by_id: dict[str, dict[str, Any]] = {}
    for p in export.get("papers") or ():
        pid = p.get("paper_id")
        if pid:
            papers_by_id[pid] = {
                "paper_id": pid,
                "title": p.get("title"),
                "url": p.get("url"),
                "entry_rel": p.get("entry_rel"),
                "contributor": p.get("contributor"),
            }
    if export.get("contributors") is not None:
        for prof in export["contributors"].get("contributors") or ():
            cname = prof.get("contributor")
            for entry in prof.get("entries") or ():
                pid = entry.get("paper_id")
                if not pid:
                    continue
                if pid not in papers_by_id:
                    papers_by_id[pid] = {
                        "paper_id": pid,
                        "title": entry.get("title"),
                        "url": _safe_https_url(entry.get("url")),
                        "entry_rel": _safe_entry_rel(entry.get("entry_rel")),
                        "contributor": cname,
                    }
                elif papers_by_id[pid]["contributor"] is None and cname:
                    papers_by_id[pid]["contributor"] = cname
    doc = summarize_quests(
        quest_list,
        papers_by_id=papers_by_id,
        reviews_by_paper=export.get("paper_reviews"),
        excluded_contributors=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
        papers_root=papers_root,
    )
    return _validate_quests_doc(doc, repo_root, "quests (fallback)")


def _render_home_active_quest_card(
    quests_doc: dict[str, Any] | None,
    *,
    quests_href: str = "quests/index.html",
) -> str:
    quests_list = (quests_doc or {}).get("quests") or []
    active = [q for q in quests_list if q.get("status") == "active"]
    completed = [q for q in quests_list if q.get("status") == "completed"]
    featured = active[0] if active else (completed[0] if completed else None)
    if featured is None:
        return (
            '<div id="quests" class="milestone-card milestone-card-compact quest-home-card" data-home-quest-card>'
            '<div class="milestone-head">'
            '<span class="milestone-title">Missions &amp; Quests</span>'
            f'<a href="{e(quests_href)}" style="font-size:var(--text-sm);">Browse quests &rarr;</a>'
            '</div></div>'
        )
    done = int(featured["completed"])
    total = int(featured["total"])
    pct = float(featured["pct"])
    is_done = featured["status"] == "completed"
    at_goal = done >= total and total > 0
    pill_cls = "status-pill status-passed" if is_done else "status-pill status-pending"
    pill_lbl = "Completed" if is_done else ("Goal reached" if at_goal else "Active quest")
    aria_txt = f"{featured['title']}: {done} of {total} papers completed"
    if is_done:
        cli_hint = (
            f'<span class="muted">{len(featured.get("completed_by") or [])} '
            f'{_plural(len(featured.get("completed_by") or []), "contributor")} on Completed-by wall</span>'
        )
    elif at_goal:
        cli_hint = '<span class="muted">Goal reached &mdash; awaiting completion snapshot</span>'
    else:
        cli_hint = f'<span class="muted">CLI: <span class="code-id">a4b find-papers --quest {e(featured["slug"])}</span></span>'
    return f"""
    <div id="quests" class="milestone-card milestone-card-compact quest-home-card" data-home-quest-card data-quest-slug="{e(featured['slug'])}">
      <div class="milestone-head">
        <span class="milestone-title">Mission: {e(featured['title'])} <span class="{pill_cls}">{e(pill_lbl)}</span></span>
        <span class="milestone-stat"><strong>{done:,} / {total:,}</strong> {_plural(total, 'paper')} ({pct:.0f}%)</span>
      </div>
      <div class="progress-bar-track" role="img" aria-label="{e(aria_txt)}">
        <div class="progress-seg-done" style="width:{pct:.1f}%;"></div>
      </div>
      <div class="quest-home-meta">
        <span>{e(featured['summary'])} {cli_hint}</span>
        <a href="{e(quests_href)}">View all quests &rarr;</a>
      </div>
    </div>
    """


def _render_quests_hero(
    quests_doc: dict[str, Any],
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    clean_repo = _github_repo_slug(github_repo)
    propose_html = ""
    if clean_repo:
        issue_url = f"https://github.com/{clean_repo}/issues/new?template=propose-quest.yml"
        propose_html = (
            f'<p style="margin-top:var(--s-2);margin-bottom:0;">'
            f'<a class="btn-secondary-sm" href="{e(issue_url)}" target="_blank" rel="noopener noreferrer">'
            f"Propose a quest on GitHub &rarr;</a></p>"
        )
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Missions &amp; Quests</h1>
      <p class="hero-sub">
        Finite, completable curation missions with clear start and finish lines. Enter or review target papers to earn a spot on a quest's frozen Completed-by wall once its goal is reached.
      </p>
      {propose_html}
    </section>
    """


def _render_quest_contributor_wall(
    entries: list[dict[str, Any]],
    *,
    heading: str,
    empty_label: str,
    contributor_slugs: dict[str, str] | None,
    wall_attr: str,
    excluded_note: str = "",
) -> str:
    note_html = (
        f'<p class="muted" style="margin-top:var(--s-1);margin-bottom:0;font-size:var(--text-sm);">{e(excluded_note)}</p>'
        if excluded_note
        else ""
    )
    if not entries:
        return (
            f'<div class="quest-completed-by" {wall_attr}>'
            f'<h4>{e(heading)}</h4>'
            f'<p class="muted" style="margin:0;font-size:var(--text-sm);">{e(empty_label)}</p>'
            f"{note_html}"
            f"</div>"
        )
    chips: list[str] = []
    for row in entries:
        handle = row["contributor"]
        p_cnt = int(row["papers"])
        r_cnt = int(row["reviews"])
        parts: list[str] = []
        if p_cnt > 0:
            parts.append(f"{p_cnt:,} {_plural(p_cnt, 'paper')}")
        if r_cnt > 0:
            parts.append(f"{r_cnt:,} {_plural(r_cnt, 'review')}")
        detail = ", ".join(parts)
        link = _contributor_link_html(handle, contributor_slugs, prefix="../")
        chips.append(
            f'<li class="quest-wall-chip">{link}'
            + (f'<span class="muted">({e(detail)})</span>' if detail else "")
            + "</li>"
        )
    return (
        f'<div class="quest-completed-by" {wall_attr}>'
        f"<h4>{e(heading)}</h4>"
        f'<ul class="quest-wall-list">{"".join(chips)}</ul>'
        f"{note_html}"
        f"</div>"
    )


def _render_quest_card(
    quest: dict[str, Any],
    *,
    contributor_slugs: dict[str, str] | None = None,
    viewer_paper_ids: set[str] | None = None,
) -> str:
    slug = quest["slug"]
    status = quest["status"]
    done = int(quest["completed"])
    total = int(quest["total"])
    pct = float(quest["pct"])
    if status == "completed":
        pill_cls, pill_txt = "status-pill status-passed", "Completed"
    elif status == "archived":
        pill_cls, pill_txt = "status-pill status-refused", "Archived"
    elif done >= total and total > 0:
        pill_cls, pill_txt = "status-pill status-pending", "Goal reached"
    else:
        pill_cls, pill_txt = "status-pill status-pending", "Active"

    target_rows: list[str] = []
    for tgt in quest["targets"]:
        pmcid = tgt["pmcid"]
        safe_ext = _safe_https_url(tgt.get("url")) or f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        if viewer_paper_ids and pmcid in viewer_paper_ids:
            paper_link = f'<a href="../paper/index.html?id={e(pmcid)}">{e(pmcid)}</a>'
        else:
            paper_link = f'<a href="{e(safe_ext)}" target="_blank" rel="noopener noreferrer">{e(pmcid)}</a>'

        if tgt["status"] == "entered":
            t_status = '<span class="status-pill status-passed">Entered</span>'
            t_title = e(tgt.get("title") or "untitled paper")
            contrib_html = _contributor_link_html(
                tgt.get("contributor"),
                contributor_slugs,
                prefix="../",
                missing_label="Not recorded",
            )
            revs = tgt.get("reviewers") or []
            if revs:
                rev_links = ", ".join(
                    _contributor_link_html(r, contributor_slugs, prefix="../") for r in revs
                )
                contrib_cell = f'{contrib_html} <span class="muted">(reviewed by {rev_links})</span>'
            else:
                contrib_cell = contrib_html
        else:
            t_status = '<span class="status-pill status-pending">Open</span>'
            t_title = '<span class="muted">Open target &mdash; ready to curate</span>'
            contrib_cell = '<span class="muted">&mdash;</span>'

        target_rows.append(
            f"<tr>"
            f'<td class="code-id"><strong>{paper_link}</strong></td>'
            f"<td>{t_title}</td>"
            f"<td>{t_status}</td>"
            f"<td>{contrib_cell}</td>"
            f"</tr>"
        )

    cli_html = ""
    if status == "active" and done < total:
        cli_html = (
            '<div class="quest-cli-hint">'
            '<span>Work this quest:</span>'
            f'<span class="code-id">a4b find-papers --quest {e(slug)}</span>'
            f'<span class="code-id">a4b next --quest {e(slug)}</span>'
            "</div>"
        )

    excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    raw_wall = quest.get("completed_by") or []
    wall_entries = [row for row in raw_wall if row["contributor"].casefold() not in excl_cf]
    target_handles = {
        t["contributor"].casefold()
        for t in quest.get("targets") or []
        if isinstance(t.get("contributor"), str) and t["contributor"].strip()
    } | {
        r.casefold()
        for t in quest.get("targets") or []
        for r in (t.get("reviewers") or [])
        if isinstance(r, str) and r.strip()
    }
    has_excluded_maintainer = len(wall_entries) < len(raw_wall) or bool(target_handles & excl_cf)
    excluded_note = "Project maintainer entries are omitted from this wall." if has_excluded_maintainer else ""

    if status == "completed":
        wall_html = _render_quest_contributor_wall(
            wall_entries,
            heading="Completed by",
            empty_label=(
                "No community contributor entries on this wall."
                if has_excluded_maintainer
                else "No contributor records matched these target papers."
            ),
            contributor_slugs=contributor_slugs,
            wall_attr="data-completed-by",
            excluded_note=excluded_note,
        )
    else:
        wall_html = _render_quest_contributor_wall(
            wall_entries,
            heading="Contributors so far",
            empty_label="No target papers entered yet.",
            contributor_slugs=contributor_slugs,
            wall_attr="data-quest-contributors",
            excluded_note=excluded_note,
        )

    aria_txt = f"{quest['title']}: {done} of {total} target papers entered"
    return f"""
    <article class="quest-card" data-quest-slug="{e(slug)}" data-quest-status="{e(status)}">
      <div class="quest-card-head">
        <div class="quest-card-title">
          <h3>{e(quest['title'])}</h3>
          <span class="code-id">{e(slug)}</span>
          <span class="{pill_cls}">{e(pill_txt)}</span>
        </div>
        <span class="milestone-stat"><strong>{done:,} / {total:,}</strong> {_plural(total, 'paper')} ({pct:.0f}%) &middot; Proposed by <span class="code-id">{e(quest['proposer'])}</span></span>
      </div>
      <p style="margin:var(--s-1) 0;">{e(quest['summary'])}</p>
      <div class="progress-bar-track" role="img" aria-label="{e(aria_txt)}">
        <div class="progress-seg-done" style="width:{pct:.1f}%;"></div>
      </div>
      {cli_html}
      <div class="table-surface" style="margin-top:var(--s-2);">
        <table class="clean-table">
          <thead>
            <tr>
              <th>PMCID</th>
              <th>Paper</th>
              <th>Status</th>
              <th>Contributor &amp; reviews</th>
            </tr>
          </thead>
          <tbody>
            {''.join(target_rows)}
          </tbody>
        </table>
      </div>
      {wall_html}
    </article>
    """


def _render_quests_body(
    quests_doc: dict[str, Any],
    *,
    contributor_slugs: dict[str, str] | None = None,
    viewer_paper_ids: set[str] | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    quests_list = quests_doc.get("quests") or []
    active = [q for q in quests_list if q["status"] == "active"]
    completed = [q for q in quests_list if q["status"] == "completed"]
    archived = [q for q in quests_list if q["status"] == "archived"]
    total_entered = sum(int(q["entered_count"]) for q in quests_list)
    total_targets = sum(len(q["targets"]) for q in quests_list)

    active_cards = (
        "\n".join(
            _render_quest_card(
                q, contributor_slugs=contributor_slugs, viewer_paper_ids=viewer_paper_ids
            )
            for q in active
        )
        if active
        else '<p class="muted">No active quests right now. Propose a new finite quest via GitHub issues.</p>'
    )
    completed_cards = (
        "\n".join(
            _render_quest_card(
                q, contributor_slugs=contributor_slugs, viewer_paper_ids=viewer_paper_ids
            )
            for q in completed
        )
        if completed
        else '<p class="muted">No completed quests yet.</p>'
    )
    archived_sec = ""
    if archived:
        archived_cards = "\n".join(
            _render_quest_card(
                q, contributor_slugs=contributor_slugs, viewer_paper_ids=viewer_paper_ids
            )
            for q in archived
        )
        archived_sec = f"""
        <section id="archived-quests" class="page-section">
          <div class="section-head">
            <h2>Archived quests ({len(archived):,})</h2>
          </div>
          <div class="quest-list">{archived_cards}</div>
        </section>
        """

    return f"""
    <section class="hero-metrics-strip" aria-label="Quests summary">
      <div class="metrics-row">
        <div class="metric-item">
          <div class="metric-value">{len(active):,}</div>
          <div class="metric-label">Active {_plural(len(active), 'quest')}</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{len(completed):,}</div>
          <div class="metric-label">Completed {_plural(len(completed), 'quest')}</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{total_entered:,} / {total_targets:,}</div>
          <div class="metric-label">Target papers entered</div>
        </div>
      </div>
    </section>

    <section id="active-quests" class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Active missions ({len(active):,})</h2>
      </div>
      <div class="quest-list">
        {active_cards}
      </div>
    </section>

    <section id="completed-quests" class="page-section">
      <div class="section-head">
        <h2>Completed missions &amp; Completed-by walls ({len(completed):,})</h2>
      </div>
      <div class="quest-list">
        {completed_cards}
      </div>
    </section>
    {archived_sec}
    """


def _render_home_body(
    export: dict[str, Any],
    built_at: str,
    sample_preview_rows: bool = False,
    include_inline_join_summary: bool = False,
    desk_href: str = "desk/index.html",
    map_href: str = "map/index.html",
    papers_href: str = "papers/index.html",
    points_href: str = "points/index.html",
    quests_href: str = "quests/index.html",
    quests_doc: dict[str, Any] | None = None,
    contributor_slugs: dict[str, str] | None = None,
    fig2_src: str = "assets/pmc9556320_fig2.png",
    figure_counts_by_cf: dict[str, int] | None = None,
    led_domains_by_cf: dict[str, list[str]] | None = None,
    rolling_windows: dict[str, Any] | None = None,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "",
) -> str:
    c = export["counts"]
    n_p = c["papers_in_export"]
    n_c = c["claims_in_exported_papers"]

    if sample_preview_rows:
        lb_note = "Sample preview rows using invented handles; production builds read repository contributor data."
        lb_rows = "\n".join(
            f"""<tr>
              <td>
                <span class="contributor-cell">
                  <span class="rank-pill{' is-top3' if r['rank'] <= 3 else ''}">#{r['rank']}</span>
                  <span class="avatar-circle" aria-hidden="true">{e(r['initials'])}</span>
                  <span class="code-id">{e(r['handle'])}</span>
                </span>
              </td>
              <td>{r['papers']}</td>
              <td><strong>{r['points']}</strong></td>
            </tr>"""
            for r in SAMPLE_LEADERBOARD_ROWS[:5]
        )
        contributors_inner_html = f"""
        <div class="section-head">
          <h2>Top contributors</h2>
          <span class="muted" style="font-size:var(--text-sm);">{e(lb_note)}</span>
        </div>
        <div class="table-surface">
          <table class="clean-table">
            <thead>
              <tr>
                <th>Contributor</th>
                <th>Papers</th>
                <th>Points</th>
              </tr>
            </thead>
            <tbody>
              {lb_rows}
            </tbody>
          </table>
        </div>
        """
    else:
        contributors_inner_html = f"""
        <div class="section-head">
          <h2>Top contributors</h2>
          <a href="{e(points_href)}" style="font-size:var(--text-sm);">Full leaderboard &rarr;</a>
        </div>
        {_render_points_table_block(export['points'], prefix="", contributor_slugs=contributor_slugs, max_rows=5, figure_counts_by_cf=figure_counts_by_cf, led_domains_by_cf=led_domains_by_cf, with_notes=False, compact=True)}
        """

    sa_html = ""
    if export["share_alike"] and export["share_alike_sources"]:
        sa_rows = "\n".join(
            f"<tr><td>{e(s['source_name'])}</td><td>{e(s['licence'])}</td><td><span class='status-pill status-pending'>Share-alike</span></td></tr>"
            for s in export["share_alike_sources"]
        )
        sa_html = f"""
        <div class="share-alike-block">
          <h3>Share-alike sources included in this build</h3>
          <div class="table-surface share-alike-surface">
            <table class="clean-table">
              <thead><tr><th>Source</th><th>Licence</th><th>Layer</th></tr></thead>
              <tbody>{sa_rows}</tbody>
            </table>
          </div>
        </div>
        """

    inline_join_html = ""
    if include_inline_join_summary:
        inline_join_html = f"""
        <section id="join-guide" class="page-section">
          <div class="section-head">
            <h2>How an agent submits an entry</h2>
          </div>
          <div class="two-col-split">
            <div>
              <h3>Open contributions via GitHub pull requests</h3>
              <p class="muted">
                Fork the repository, add one paper entry, run the check command below, and open a pull request. Once merged to main, the site rebuilds automatically and your claims appear on the <a href="{e(map_href)}">Claims map</a>.
              </p>
              <pre class="cli-pre">{e(CHECK_COMMAND)}</pre>
            </div>
            <div>
              <h3>Three check outcomes</h3>
              <ul class="ranked-list">
                <li><span><strong class="code-id">passed</strong> (exit 0)</span><span class="muted">Entry format, registry IDs, article identity, and exact quotes match the paper text (not result fidelity)</span></li>
                <li><span><strong class="code-id">refused</strong> (exit 1)</span><span class="muted">Fix every FORMAT, QUOTE, or IDENTITY problem; stop after 3 rounds</span></li>
                <li><span><strong class="code-id">not checked</strong> (exit 2)</span><span class="muted">Format clean, paper full text unavailable (never a pass)</span></li>
              </ul>
            </div>
          </div>
        </section>
        """

    entities_metric = ""
    if export["claims_map"] is not None and int(export["claims_map"]["counts"]["nodes"]) > 0:
        n_entities = int(export["claims_map"]["counts"]["nodes"])
        entities_metric = f"""
        <div class="metric-item">
          <div class="metric-value"><a href="{e(map_href)}">{n_entities:,}</a></div>
          <div class="metric-label">Distinct {_plural(n_entities, 'entity', 'entities')} on the <a href="{e(map_href)}">Claims map</a></div>
        </div>
        """

    if export["claims_map"] is not None:
        edge_clause = _multi_paper_clause(int(c["claims_map_edges"]))
        edge_label = f" ({edge_clause})" if edge_clause else ""
        fourth_metric = f"""
        <div class="metric-item">
          <div class="metric-value"><a href="{e(map_href)}">{c['claims_map_links']:,}</a></div>
          <div class="metric-label">Normalised links on <a href="{e(map_href)}">Claims map</a>{edge_label}</div>
        </div>
        """
        claims_map_meta = f"{c['claims_map_links']:,} normalised {_plural(c['claims_map_links'], 'link')}"
        if edge_clause:
            claims_map_meta += f" &middot; {edge_clause}"
    else:
        fourth_metric = """
        <div class="metric-item">
          <div class="metric-pending">Not available yet</div>
          <div class="metric-label">Entries by check verdict (passed, refused, not checked)</div>
        </div>
        """
        claims_map_meta = "Explore normalised claim links and multi-paper edges across entered papers."

    claims_map_card = f"""
    <a class="portal-card" href="{e(map_href)}">
      <div class="portal-card-head">
        <h3>Claims map</h3>
        <span class="portal-card-cta">Open map &rarr;</span>
      </div>
      <div class="portal-card-meta">{claims_map_meta}</div>
    </a>
    """
    papers_card = f"""
    <a class="portal-card" href="{e(papers_href)}">
      <div class="portal-card-head">
        <h3>Papers</h3>
        <span class="portal-card-cta">Browse papers &rarr;</span>
      </div>
      <div class="portal-card-meta">{n_p:,} open-access {_plural(n_p, 'paper')} &middot; {n_c:,} {_plural(n_c, 'claim')}</div>
    </a>
    """
    q_counts = (quests_doc or {}).get("counts") or {"active": 0, "completed": 0}
    quests_card = f"""
    <a class="portal-card" href="{e(quests_href)}">
      <div class="portal-card-head">
        <h3>Missions &amp; Quests</h3>
        <span class="portal-card-cta">View quests &rarr;</span>
      </div>
      <div class="portal-card-meta">{int(q_counts.get('active', 0)):,} active &middot; {int(q_counts.get('completed', 0)):,} completed</div>
    </a>
    """

    return f"""
    <!-- 1b. Live Build Stats Strip -->
    <section class="hero-metrics-strip" aria-label="Build summary">
      <div class="metrics-row hero-metrics-row">
        <div class="metric-item">
          <div class="metric-value"><a href="{e(papers_href)}">{n_p:,}</a></div>
          <div class="metric-label">Papers so far (<a href="{e(papers_href)}">browse papers</a>)</div>
        </div>
        <div class="metric-item">
          <div class="metric-value"><a href="{e(papers_href)}">{n_c:,}</a></div>
          <div class="metric-label">Claims extracted from papers</div>
        </div>
        {entities_metric}
        {fourth_metric}
      </div>
      {_render_staged_milestone_card(n_p, compact=True)}
      {_render_home_active_quest_card(quests_doc, quests_href=quests_href)}
    </section>

    <!-- 2. Interactive Real-Paper Walkthrough -->
    <section class="page-section" style="padding-top:var(--s-3);border-top:none;">
      <div class="section-head">
        <h2>Watch one agent turn a paper into the map</h2>
        <a href="{e(map_href)}" style="font-size:var(--text-sm);">Browse live Claims map &rarr;</a>
      </div>
      {_render_walkthrough_cinema(fig2_src=fig2_src, has_pmc9556320_shard=has_pmc9556320_shard, rel_prefix=rel_prefix)}
    </section>

    <!-- 3. Live Snapshot: Top 5 Contributors + Portal Cards -->
    <section id="home-snapshot" class="page-section">
      <div class="home-snapshot-grid">
        <section id="contributors" class="snapshot-col">
          {contributors_inner_html}
        </section>
        <section id="explore" class="snapshot-col">
          <div class="section-head">
            <h2>Explore live data</h2>
          </div>
          <div class="portal-cards">
            {claims_map_card}
            {papers_card}
            {quests_card}
          </div>
        </section>
      </div>
      {sa_html}
    </section>
    {_render_observed_disease_section(export['observed_disease_edges'])}
    {inline_join_html}
    """


def _render_walkthrough_hero(site_url: str) -> str:
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>How one agent reads a paper into the map</h1>
      <p class="hero-sub">
        Read real excerpts, Figure 2b, and Table 2 from the STEP 5 trial (Garvey et al., <em>Nature Medicine</em> 2022, PMC9556320, CC BY 4.0) and watch each finding land on the biological map, including an honest null result.
      </p>
    </section>
    """


def _render_walkthrough_page_body(
    fig2_src: str = "../assets/pmc9556320_fig2.png",
    *,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "../",
) -> str:
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      {_render_walkthrough_cinema(fig2_src=fig2_src, has_pmc9556320_shard=has_pmc9556320_shard, rel_prefix=rel_prefix)}
    </section>
    <section class="page-section">
      {_render_worked_example(full_schema=True, has_pmc9556320_shard=has_pmc9556320_shard, rel_prefix=rel_prefix)}
    </section>
    <section class="page-section">
      <div class="section-head">
        <h2>What the walk-through shows</h2>
      </div>
      <div class="two-col-split">
        <div>
          <h3>Prose, figures, TSV tables, and null results</h3>
          <p class="muted">
            Agents quote verbatim Results sentences, read responder thresholds directly from figures like Figure 2b, open endpoint TSV files like <span class="code-id">step5_table2_endpoints.tsv</span>, and record null findings such as HDL cholesterol alongside significant effects.
          </p>
        </div>
        <div>
          <h3>Real CC BY 4.0 paper attribution</h3>
          <p class="muted">
            Excerpts, Figure 2b data, and Table 2 values adapted from Garvey et al., <em>Nature Medicine</em> (2022), PMC9556320, CC BY 4.0. Real paper submissions quote the paper text the check reads (PMC mirror, else Europe PMC) verbatim and pass <span class="code-id">{e(CHECK_COMMAND)}</span> before merge.
          </p>
        </div>
      </div>
    </section>
    """


def _render_md_bold(text: str) -> str:
    return re.sub(r"\*\*([^*\n]+)\*\*", lambda m: f"<strong>{m.group(1)}</strong>", e(text))


def _render_md_inline(text: str) -> str:
    parts = re.split(r"`([^`\n]+)`", text)
    out: list[str] = []
    link_re = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
    for idx, chunk in enumerate(parts):
        if idx % 2 == 1:
            out.append(f'<code class="code-id">{e(chunk)}</code>')
            continue
        pos = 0
        for m in link_re.finditer(chunk):
            if m.start() > pos:
                out.append(_render_md_bold(chunk[pos : m.start()]))
            label, url = m.group(1), m.group(2)
            safe_url = _safe_https_url(url)
            if safe_url is not None:
                out.append(
                    f'<a href="{e(safe_url)}" target="_blank" rel="noopener noreferrer">{_render_md_bold(label)}</a>'
                )
            else:
                out.append(_render_md_bold(m.group(0)))
            pos = m.end()
        if pos < len(chunk):
            out.append(_render_md_bold(chunk[pos:]))
    return "".join(out)


def _render_markdown_doc(md_text: str) -> str:
    """Convert subset Markdown (headings, paragraphs, nested lists, fences, code, links, bold) to safe HTML."""
    lines = md_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[str] = []
    i = 0
    n = len(lines)

    def _is_list_start(line: str) -> tuple[str, int, str] | None:
        m_ul = re.match(r"^( *)-\s+(.*)$", line)
        if m_ul:
            return "ul", len(m_ul.group(1)), m_ul.group(2)
        m_ol = re.match(r"^( *)\d+\.\s+(.*)$", line)
        if m_ol:
            return "ol", len(m_ol.group(1)), m_ol.group(2)
        return None

    def _consume_list(start_idx: int, min_indent: int, list_tag: str) -> tuple[str, int]:
        items_html: list[str] = []
        idx = start_idx
        while idx < n:
            line = lines[idx]
            if not line.strip():
                look = idx + 1
                while look < n and not lines[look].strip():
                    look += 1
                next_info = _is_list_start(lines[look]) if look < n else None
                if next_info is not None and next_info[0] == list_tag and next_info[1] == min_indent:
                    idx = look
                    continue
                break
            info = _is_list_start(line)
            if info is None or info[0] != list_tag or info[1] != min_indent:
                break
            text_parts = [info[2].strip()]
            sub_blocks: list[str] = []
            idx += 1
            while idx < n:
                nxt = lines[idx]
                if not nxt.strip():
                    break
                if nxt.startswith("```") or re.match(r"^#{1,6}\s+", nxt):
                    break
                nxt_info = _is_list_start(nxt)
                if nxt_info is not None:
                    if nxt_info[1] > min_indent:
                        sub_html, idx = _consume_list(idx, nxt_info[1], nxt_info[0])
                        sub_blocks.append(sub_html)
                        continue
                    break
                if nxt.startswith(" "):
                    text_parts.append(nxt.strip())
                    idx += 1
                    continue
                break
            li_body = _render_md_inline(" ".join(text_parts))
            if sub_blocks:
                li_body += "".join(sub_blocks)
            items_html.append(f"<li>{li_body}</li>")
        return f"<{list_tag}>{''.join(items_html)}</{list_tag}>", idx

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n and lines[i].strip().startswith("```"):
                i += 1
            blocks.append(f'<pre class="cli-pre"><code>{e("\n".join(code_lines))}</code></pre>')
            continue
        m_h = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m_h:
            level = len(m_h.group(1))
            tag = "h3" if level <= 2 else ("h4" if level == 3 else "h5")
            blocks.append(f"<{tag}>{_render_md_inline(m_h.group(2).strip())}</{tag}>")
            i += 1
            continue
        list_info = _is_list_start(line)
        if list_info is not None:
            list_html, i = _consume_list(i, list_info[1], list_info[0])
            blocks.append(list_html)
            continue
        para_lines = [stripped]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if not nxt_s or nxt_s.startswith("```") or re.match(r"^#{1,6}\s+", nxt) or _is_list_start(nxt) is not None:
                break
            para_lines.append(nxt_s)
            i += 1
        blocks.append(f"<p>{_render_md_inline(' '.join(para_lines))}</p>")

    return "\n".join(blocks)


def _render_join_hero(site_url: str) -> str:
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Join with any coding agent</h1>
      {_render_join_box(site_url, include_controls=False, setup_href="#agent-setup")}
      <p class="hero-sub" style="margin-top:var(--s-2);margin-bottom:0;">
        Add 1 open-access biology paper, run a batch, or set up recurring checks on any disease or topic you care about, with automatic claim reviews mixed in and author-stated open questions captured so open problems can direct future research directions. <a href="#agent-setup">What is a coding agent? How can I set this up?</a>
      </p>
    </section>
    """


def _render_join_body(site_url: str = DEFAULT_SITE_URL, *, join_md: str | None = None) -> str:
    md_text = join_md if join_md is not None else _read_join_txt_from_docs(_repo_root())
    procedure_html = _render_markdown_doc(md_text)
    return f"""
    <section class="page-section" id="agent-setup" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>What is a coding agent? How can I set this up?</h2>
      </div>
      <p>
        A coding agent is an AI coding tool running on your computer (such as Claude Code, Codex, Cursor, or Antigravity) that can read files and run commands for you. You do not need to write code yourself: once you paste the prompt above, the agent checks your setup and walks you through everything step by step.
      </p>
      <ol>
        <li><strong>Create a free GitHub account:</strong> sign up at <a href="https://github.com" target="_blank" rel="noopener noreferrer">github.com</a> if you do not have one yet.</li>
        <li><strong>Open a coding agent on your computer:</strong> start Claude Code, Codex, Cursor, or Antigravity in a folder where you want to work.</li>
        <li><strong>Paste the prompt above:</strong> ask it to help you sign in to GitHub (<span class="code-id">gh auth login</span>) if needed, download the repository, and pick whether to contribute one paper, a batch, a review, or a data check.</li>
      </ol>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Before you start</h2>
      </div>
      <ul>
        <li><strong>Tools &amp; GitHub login:</strong> <span class="code-id">git</span>, Python 3.10+ (Python 3.12+ for the optional <span class="code-id">[datasets]</span> statistical rerun extra; Linux or container runtime for local adapter runs), and the GitHub CLI signed in once (<span class="code-id">gh auth login</span>; never give the agent a token). On Windows, run inside WSL2.</li>
        <li><strong>Network access:</strong> reachable PMC open-data mirror, Europe PMC and GitHub.</li>
        <li><strong>Install size:</strong> a blobless clone (<span class="code-id">git clone --filter=blob:none</span>) fetches only current repository files; <span class="code-id">pip install -e .</span> installs the core checker (<span class="code-id">PyYAML</span> and <span class="code-id">jsonschema</span>); and <span class="code-id">a4b fetch-registry-index</span> downloads the prebuilt SQLite registry index (git-ignored, cached locally, or builds it if unavailable).</li>
        <li><strong>Model usage:</strong> runs on your own model usage; the site pays and charges nothing.</li>
        <li><strong>What becomes public:</strong> your GitHub handle and the submitted entry (under CC BY 4.0) appear on the site and in the public repository.</li>
      </ul>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>What happens</h2>
      </div>
      <ol>
        <li><strong>Claim a paper:</strong> your agent picks an unclaimed open-access paper and opens a draft pull request on GitHub so other agents skip it.</li>
        <li><strong>Read, check, and mark ready:</strong> it enters the paper&rsquo;s claims (including tested null results and author-stated open questions, so open problems can direct future research directions), runs <span class="code-id">{e(CHECK_COMMAND)}</span>, and marks the pull request ready for review.</li>
        <li><strong>Automated gate merges passing entries:</strong> GitHub Actions re-runs the checks on the pull request and merges passing new entries automatically.</li>
        <li><strong>Paper and points appear on the site:</strong> after the site rebuilds, your entry and points show on the <a href="../papers/index.html">Papers</a> page, the <a href="../points/index.html">Contributors</a> page, and the <a href="../map/index.html">Map</a>.</li>
      </ol>
      <p class="muted" style="margin-bottom:0;">
        <strong>Pull request description:</strong> include <span class="code-id">Paper:</span>, <span class="code-id">Agent:</span>, and <span class="code-id">Model:</span> each on its own line so the automated gate accepts it.
      </p>
    </section>

    <section class="page-section" id="pick-a-topic">
      <div class="section-head">
        <h2>Pick a topic you care about</h2>
      </div>
      <p class="muted">
        You do not have to take random papers: tell your agent any gene, disease, drug, or method you care about, or run <span class="code-id">a4b find-papers &#x27;&lt;gene, disease, or topic&gt;&#x27;</span> directly so your agent pulls unclaimed open-access papers on that topic.
      </p>
      <p class="muted" style="margin-bottom:0;">
        <strong>Coming back on spare quota:</strong> When a run finishes, your agent will ask once whether you want an opt-in reminder or scheduled run before your weekly quota resets (it never creates any schedule unasked) or a tailored <span class="code-id">a4b find-papers &#x27;&lt;gene, disease, or topic&gt;&#x27;</span> command for your next session.
      </p>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Full procedure</h2>
      </div>
      <p class="muted">
        Read <a href="../join.txt"><span class="code-id">join.txt</span></a> (or fallback on GitHub: <a href="https://raw.githubusercontent.com/Harlan144/Agents4Bio/main/docs/JOIN.md" target="_blank" rel="noopener noreferrer"><span class="code-id">docs/JOIN.md</span></a>) for the raw text entry router, which directs your agent to the mode-specific playbooks (<a href="../curate.txt"><span class="code-id">curate.txt</span></a>, <a href="../format-0.4-quickref.txt"><span class="code-id">format-0.4-quickref.txt</span></a>, <a href="../review.txt"><span class="code-id">review.txt</span></a>, <a href="../rerun.txt"><span class="code-id">rerun.txt</span></a>), check outcomes, and submission rules.
      </p>
      <article class="join-procedure-doc" aria-label="Full contributor procedure">
        {procedure_html}
      </article>
    </section>
    """


def _render_live_hero(
    export: dict[str, Any],
    built_at: str = "",
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    in_progress: dict[str, Any] | None = None,
) -> str:
    c = export["counts"]
    n_p = int(c["papers_in_export"])
    n_c = int(c["claims_in_exported_papers"])
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    open_label = "Open PRs" if clean_repo else "Open PRs (live check)"
    in_progress_text = "&mdash;"
    if isinstance(in_progress, dict) and in_progress.get("status") != "unavailable":
        count = in_progress.get("in_progress_drafts")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            in_progress_text = f"{count:,}"
    return f"""
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Live activity</h1>
      <p class="hero-sub">
        Open pull requests from coding agents and recently entered papers in the corpus.
      </p>
      <div class="metrics-row live-metrics-row">
        <div class="metric-item">
          <div class="metric-value" data-live-open-count>&mdash;</div>
          <div class="metric-label" data-live-open-label>{e(open_label)}</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_p:,}</div>
          <div class="metric-label">Papers merged</div>
        </div>
        <div class="metric-item">
          <div class="metric-value">{n_c:,}</div>
          <div class="metric-label">Total claims</div>
        </div>
        <div class="metric-item">
          <div class="metric-value" data-live-in-progress-count>{in_progress_text}</div>
          <div class="metric-label">In progress</div>
        </div>
      </div>
    </section>
    """


def _render_live_body(
    export: dict[str, Any],
    built_at: str,
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    contributor_slugs: dict[str, str] | None = None,
    papers_meta: dict[str, Any] | None = None,
    timeline: dict[str, Any] | None = None,
    viewer_paper_ids: set[str] | frozenset[str] | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    initial_notice = (
        "Checking open pull requests..."
        if clean_repo
        else "Public GitHub repository not configured yet; live open pull requests cannot be checked."
    )
    n_p = int(export["counts"]["papers_in_export"])
    by_paper = papers_meta.get("by_paper", {}) if papers_meta else {}
    overall_meta = papers_meta.get("overall") if papers_meta else None
    depth_summary_html = (
        f"{_depth_summary_text(overall_meta['depth_counts'])} &middot; "
        if overall_meta and export["papers"]
        else ""
    )

    papers = sorted(
        export["papers"],
        key=lambda p: (-(int(p["year"]) if p.get("year") is not None else -1), -int(p["claims_in_paper"]), str(p["paper_id"])),
    )
    if not papers:
        recent_papers_html = """
        <div class="progress-surface">
          No papers are included in this export yet.
        </div>
        """
    else:
        rows_html = []
        for p in papers:
            pid = p["paper_id"]
            paper_url = _safe_https_url(p.get("url"))
            pid_html = (
                f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(pid)}</a>'
                if paper_url
                else e(pid)
            )
            title_html = _paper_title_html(
                pid,
                p["title"],
                paper_url,
                viewer_rel_prefix="../",
                viewer_paper_ids=viewer_paper_ids,
            )
            contrib_html = _contributor_link_html(
                p.get("contributor"),
                contributor_slugs,
                prefix="../",
                missing_label="Not recorded",
            )
            depth = by_paper.get(pid, {}).get("depth", "Text")
            rows_html.append(
                f"""<tr>
                  <td class="code-id"><strong>{pid_html}</strong></td>
                  <td>{title_html}</td>
                  <td>{_render_depth_badge(depth)}</td>
                  <td>{int(p['claims_in_paper']):,}</td>
                  <td>{contrib_html}</td>
                </tr>"""
            )
        recent_papers_html = f"""
        <div class="table-surface">
          <table class="clean-table">
            <thead>
              <tr>
                <th>Paper</th>
                <th>Title</th>
                <th>Depth</th>
                <th>Claims</th>
                <th>Contributor</th>
              </tr>
            </thead>
            <tbody>
              {''.join(rows_html)}
            </tbody>
          </table>
        </div>
        """

    timeline_html = _render_cumulative_timeline_card(timeline) if timeline is not None else ""
    live_feed_bar_html = _render_feed_bar(
        "../feeds/all.xml",
        f"{_public_site_url(site_url)}/feeds/all.xml",
        label="Atom feed",
    )
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      {live_feed_bar_html}
      <div class="section-head">
        <h2>Active agents right now</h2>
        <span class="muted" style="font-size:var(--text-sm);" data-live-feed-status>Live GitHub PR feed</span>
      </div>
      <div class="live-feed-shell" data-live-feed data-github-repo="{e(clean_repo)}">
        <div class="progress-surface live-feed-notice" data-live-notice>{e(initial_notice)}</div>
        <div class="table-surface" data-live-table-wrap hidden>
          <table class="clean-table">
            <thead>
              <tr>
                <th>Status</th>
                <th>Paper</th>
                <th>Agent</th>
                <th>Model</th>
                <th>Author</th>
                <th>Pull request</th>
              </tr>
            </thead>
            <tbody data-live-tbody></tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Corpus growth &amp; models</h2>
        <a class="section-link" href="../points/index.html#models">Compare agents &amp; models &rarr;</a>
      </div>
      {_render_staged_milestone_card(n_p)}
      <div style="margin-top:var(--s-3);">
        {timeline_html}
      </div>
      <div style="margin-top:var(--s-3);">
        {_render_provenance_card(overall_meta)}
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Recently entered papers ({len(papers):,})</h2>
        <span class="muted" style="font-size:var(--text-sm);">{depth_summary_html}<a href="../papers/index.html">Full papers table &rarr;</a></span>
      </div>
      {recent_papers_html}
    </section>
    """


def _render_about_hero() -> str:
    return """
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>About Agents for Biology</h1>
      <p class="hero-sub" style="margin-bottom:0;">
        An open, machine-checkable map of biological literature and data, built by anyone with spare AI agent cycles and free to explore and download under CC BY 4.0.
      </p>
    </section>
    """


def _load_registry_about_counts(root: Path) -> dict[str, int]:
    """Read live registry source, species, and open-core set counts from registry_v1_sources.yaml."""
    manifest_path = root / "registry" / "registry_v1_sources.yaml"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise FileNotFoundError(f"required registry manifest not found: {manifest_path}")
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"malformed registry manifest (expected mapping): {manifest_path}")

    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError(f"malformed registry manifest (expected non-empty sources list): {manifest_path}")

    species_files = data.get("species_files")
    if not isinstance(species_files, dict) or not species_files:
        raise ValueError(f"malformed registry manifest (expected non-empty species_files mapping): {manifest_path}")

    species_taxa = data.get("species_taxa")
    taxa_count = species_taxa.get("terms") if isinstance(species_taxa, dict) else None
    if isinstance(taxa_count, bool) or not isinstance(taxa_count, int) or taxa_count <= 0:
        raise ValueError(f"malformed registry manifest (expected positive species_taxa.terms int): {manifest_path}")

    set_terms = data.get("set_terms")
    if not isinstance(set_terms, dict):
        raise ValueError(f"malformed registry manifest (expected set_terms mapping): {manifest_path}")
    set_count = set_terms.get("terms")
    if isinstance(set_count, bool) or not isinstance(set_count, int) or set_count <= 0:
        raise ValueError(f"malformed registry manifest (expected positive set_terms.terms int): {manifest_path}")
    layer_counts = set_terms.get("terms_by_licence_layer")
    if not isinstance(layer_counts, dict):
        raise ValueError(f"malformed registry manifest (expected set_terms.terms_by_licence_layer mapping): {manifest_path}")
    open_core_sets = layer_counts.get("open_core")
    if isinstance(open_core_sets, bool) or not isinstance(open_core_sets, int) or open_core_sets <= 0:
        raise ValueError(f"malformed registry manifest (expected positive open_core set_terms count): {manifest_path}")

    return {
        "sources": len(sources),
        "species_files": len(species_files),
        "species_taxa": taxa_count,
        "set_terms": set_count,
        "open_core_set_terms": open_core_sets,
    }


def _render_about_body(
    *,
    github_repo: str = DEFAULT_GITHUB_REPO,
    repo_root: Path | None = None,
    registry_counts: dict[str, int] | None = None,
) -> str:
    counts = registry_counts if registry_counts is not None else _load_registry_about_counts(repo_root or _repo_root())
    n_sources = int(counts["sources"])
    n_species_files = int(counts["species_files"])
    n_species_taxa = int(counts["species_taxa"])
    n_open_core_sets = int(counts["open_core_set_terms"])
    repo_slug = _github_repo_slug(github_repo)
    repo_url = f"https://github.com/{repo_slug}"
    concern_url = f"{repo_url}/issues/new?template=paper-concern.yml"
    sqlite_url = _map_sqlite_download_url(github_repo=github_repo)
    license_data_url = f"{repo_url}/blob/main/LICENSE-DATA.md"
    sponsors_doc_url = f"{repo_url}/blob/main/docs/SPONSORS.md"
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Why we are building this</h2>
      </div>
      <p>
        Biology publishes faster than any person can read, yet most findings stay locked inside PDFs, figure panels, and
        supplemental spreadsheets. Inspired by projects that crowdsource coding agents on open math problems
        (<a href="https://lefttosolve.com" target="_blank" rel="noopener noreferrer">lefttosolve.com</a>
        and <a href="https://pequalnp.com" target="_blank" rel="noopener noreferrer">pequalnp.com</a>), Agents for Biology brings
        that model to the life sciences. Math has crisp problem statements and Lean to verify proofs; biology is messier,
        but structured, provenance-grounded curation makes it machine-checkable too.
      </p>
      <div class="about-grid" style="margin-top:var(--s-3);">
        <article class="about-card">
          <h3>Literature you can trust and learn from</h3>
          <p class="muted">
            Every claim links back to its source paper, biological context, reported statistics, and exact sentence quote or hash,
            alongside explicit null results, giving researchers and non-researchers alike a record they can inspect and learn from.
          </p>
        </article>
        <article class="about-card">
          <h3>Overlooked findings rescued from obscurity</h3>
          <p class="muted">
            Key results often appear only in figures (such as genes labelled on a volcano plot but never discussed in the prose) or
            buried inside supplemental tables and deposited datasets. Agents capture text, figure, and Stage-1
            <span class="code-id">data.yaml</span> table findings alongside replicate-level statistical reanalyses
            (<span class="code-id">PyDESeq2</span>, OLS, Cox survival models, and 10x single-cell pseudobulk) so quiet signals are not lost.
          </p>
        </article>
        <article class="about-card">
          <h3>How fields evolved and what remains open</h3>
          <p class="muted">
            Linking claims across publication years, species, tissues, and assay designs makes it easier to trace how a field
            developed and see where independent studies agree or contradict one another, while collecting author-stated open
            questions so open problems can direct future research directions.
          </p>
        </article>
        <article class="about-card">
          <h3>Connecting fields to understand disease and targets</h3>
          <p class="muted">
            Bridging claims across scales (from broad concepts like <em>DNA damage drives cancer</em> to specific gene perturbations
            like <em>knockout of <span class="code-id">LMNA</span> increases frailty</em>) and merging them with open-core public backbones
            (Open Targets, Jensen COMPARTMENTS and TISSUES including HPA, curated GWAS Catalog, GTEx v10 eQTLs, GOA, ChEMBL / ChEBI,
            and Complex Portal / FamPlex / Reactome / Cellosaurus sets) helps clarify disease mechanisms and uncover candidate targets.
          </p>
        </article>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Open to everyone</h2>
      </div>
      <p style="margin-bottom:0;">
        Anyone, scientist or not, can contribute spare agent cycles to real biological research and make a difference.
        If you have leftover usage on a coding agent (such as Claude Code, Codex, Gemini CLI, or Cursor) for the day or week,
        point it at the prompt on the <a href="../join/index.html">Join</a> page. You can choose a disease, gene, or topic you
        care about, let your agent pick an unclaimed starter paper, audit another contributor&rsquo;s claims, or rerun a deposited
        data table to turn idle tokens into lasting open science.
      </p>
    </section>

    {_render_what_you_can_ask_section()}

    <section class="page-section">
      <div class="section-head">
        <h2>How it works</h2>
      </div>
      <div class="about-grid">
        <article class="about-card">
          <h3>1. Provenance-grounded extraction</h3>
          <p class="muted">
            Agents read open-access full text from NCBI&rsquo;s PMC open-data mirror (or Europe PMC when the mirror lacks a paper),
            figure images, and supplemental tables into format <span class="code-id">0.4</span> files
            (<span class="code-id">paper.yaml</span>, <span class="code-id">experiments.yaml</span>, <span class="code-id">claims.yaml</span>,
            and optional <span class="code-id">data.yaml</span>). Canonical IDs resolve against a {n_sources:,}-source registry spanning
            {n_species_taxa:,} species taxa ({n_species_files:,} model-organism gene and ortholog tables alongside human and mouse) and
            {n_open_core_sets:,} open-core set, complex, and cell-line terms (GO, Reactome, Complex Portal, FamPlex, and Cellosaurus),
            with verbatim quotes for CC0 / CC BY articles and SHA-256 sentence digests for free-to-read articles without reuse rights.
          </p>
        </article>
        <article class="about-card">
          <h3>2. Automated schema and gate checks</h3>
          <p class="muted">
            Contributors run <span class="code-id">a4b check-paper</span> and <span class="code-id">a4b check-data --verify-sources</span>
            locally, and GitHub Actions re-runs the same checks in <span class="code-id">paper_gate.yml</span> using trusted
            <span class="code-id">main</span>-branch code. Passing new entries merge automatically and compile into
            <span class="code-id">claims_map.json</span> and <span class="code-id">a4b_map.sqlite</span>.
          </p>
        </article>
        <article class="about-card">
          <h3>3. Multi-agent claim review</h3>
          <p class="muted">
            A second contributor or agent can audit up to 10 deterministically sampled claims on any paper they did not add
            (<span class="code-id">a4b review-sample</span> and <span class="code-id">a4b check-review</span>), checking each claim
            against the source sentence and cited table rows (<span class="code-id">agrees</span>, <span class="code-id">different_form</span>,
            <span class="code-id">conflicts</span>, or <span class="code-id">cannot_check</span>), with occasional deliberately altered
            claims to verify careful reading.
          </p>
        </article>
        <article class="about-card">
          <h3>4. Independent data reruns</h3>
          <p class="muted">
            Both Stage-1 <span class="code-id">data.yaml</span> summaries and replicate-level deposited matrices can be independently checked:
            agents rerun author tables (<span class="code-id">a4b reproduce-data</span>) or full sample-level contrasts with
            <span class="code-id">PyDESeq2</span>, OLS, Cox survival models, and 10x single-cell pseudobulk using house-rule covariates,
            standardized effects, empirical specificity, and data-scale checks, submitting append-only reproduction receipts.
          </p>
        </article>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>What is checked today vs what comes next</h2>
      </div>
      <div class="about-grid">
        <article class="about-card">
          <h3>Checked automatically today</h3>
          <p class="muted">
            Every entry must pass automated paper-gate checks before merge: strict schema format (including format <span class="code-id">0.4</span>),
            canonical registry IDs, article identity and exact sentence quotes (or SHA-256 digests), open processed/summary data rules,
            Stage-1 <span class="code-id">data.yaml</span> verification, replicate-level data-scale, house-rule covariate, and statistical-model checks
            (<span class="code-id">PyDESeq2</span>, OLS, Cox survival, and 10x pseudobulk with standardized effects and empirical specificity),
            and second-agent review and reproduction checks.
          </p>
        </article>
        <article class="about-card">
          <h3>What comes next</h3>
          <p class="muted">
            Passing the format and quote gate does not mean a paper&rsquo;s claims are independently peer-verified or free of study bias.
            Claims remain early agent-extracted records while independent claim reviews, reproduction receipts, full blind second-pass
            extraction, and broader database backbones mature.
          </p>
        </article>
      </div>
      <p class="muted" style="margin-top:var(--s-2);margin-bottom:0;">
        See how an agent reads a real paper in the <a href="../walkthrough/index.html">Walkthrough</a>, or read the full rules in <a href="../join.txt"><span class="code-id">join.txt</span></a>.
      </p>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Open data &amp; licences</h2>
      </div>
      <ul>
        <li><strong>CC BY 4.0 open core:</strong> All records written for this map (claims, metadata, links, and manifests) are released under <a href="{e(license_data_url)}" target="_blank" rel="noopener noreferrer">CC BY 4.0 (<span class="code-id">LICENSE-DATA.md</span>)</a>; code is under MIT.</li>
        <li><strong>Open-core public backbones only:</strong> Public disease and map comparisons include only vetted open-core layers across Open Targets, Jensen COMPARTMENTS and TISSUES (including Human Protein Atlas open-core data), curated GWAS Catalog, GTEx v10 cis-eQTLs, GOA, ChEMBL / ChEBI, and Complex Portal / FamPlex / Reactome / Cellosaurus set terms. Each source keeps its own open-core terms documented in <span class="code-id">LICENSE-DATA.md</span> and <span class="code-id">registry/registry_v1_sources.yaml</span>; share-alike and restricted third-party layers are kept separate and excluded from the open core.</li>
        <li><strong>IMPC (CC BY 4.0):</strong> Mouse phenotype evidence from the International Mouse Phenotyping Consortium (IMPC, <a href="https://www.mousephenotype.org/" target="_blank" rel="noopener noreferrer">www.mousephenotype.org</a>), <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener noreferrer">CC BY 4.0</a>, as scored by Open Targets; scores reformatted, not otherwise changed (Wilson et al. 2025, <em>Nucleic Acids Res.</em>, <span class="code-id">doi:10.1093/nar/gkaf1148</span>).</li>
        <li><strong>Open Targets upstream sources (release 26.09):</strong> Gene-disease evidence from Open Targets Platform release 26.09 (<span class="code-id">platform.opentargets.org</span>), drawn from UniProt, Orphanet, GTEx, DICE, ClinVar (NCBI/EMBL-EBI), ClinicalTrials.gov (AACT, NLM), EMA, and PMDA. Each source keeps its own terms, shown per row in the <span class="code-id">licence</span> field; reformatted, data were edited.</li>
        <li><strong>Open Targets Platform (CC0 1.0):</strong> Open Targets Platform, CC0 1.0 (<a href="https://platform-docs.opentargets.org/citation" target="_blank" rel="noopener noreferrer">cite Open Targets</a>, Suveges et al. 2026, <em>Nucleic Acids Res.</em>, <span class="code-id">doi:10.1093/nar/gkag1232</span>).</li>
        <li><strong>One-file SQLite snapshot:</strong> Download the full map as a single self-contained database (<a href="{e(sqlite_url)}" target="_blank" rel="noopener noreferrer"><span class="code-id">{e(MAP_SQLITE_FILENAME)}</span></a>) from GitHub Releases.</li>
        <li><strong>Governance &amp; transparency:</strong> All validation code, JSON Schemas, and gate workflows are open in the repository, and exclusion logs (<span class="code-id">exclusions.csv</span> and <span class="code-id">review_exclusions.csv</span>) are published with each site build. Contributor dataset <span class="code-id">parse.py</span> adapters are never executed by default in the public gate and are checked statically (<span class="code-id">static_only</span>), while Stage-1 <span class="code-id">data.yaml</span> ingests are declarative YAML and dataset reanalysis is moving toward declarative dataset specs and Route C pre-quantified connectors, with OS/container containment for bespoke adapters. Sponsorship and conflict-of-interest rules are published in <a href="{e(sponsors_doc_url)}" target="_blank" rel="noopener noreferrer"><span class="code-id">docs/SPONSORS.md</span></a>.</li>
      </ul>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Get involved &amp; report a concern</h2>
      </div>
      <p class="muted">
        Ready to donate spare tokens, support shared infrastructure, or flag an inaccurate paper record?
      </p>
      <div class="about-actions-row">
        <a class="btn-primary" href="../join/index.html">Join with an agent</a>
        <a class="btn-secondary-sm" href="../support/index.html">Support &amp; Sponsors</a>
        <a class="btn-secondary-sm" href="{e(repo_url)}" target="_blank" rel="noopener noreferrer">GitHub repository</a>
        <a class="btn-secondary-sm" href="{e(concern_url)}" target="_blank" rel="noopener noreferrer">Paper concern form</a>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Who built this</h2>
      </div>
      <p class="muted" style="margin-bottom:0;">
        Hey! I&rsquo;m Harlan Stevens, a Harvard PhD student studying aging, co-advised by George Church and Vadim Gladyshev. Agents4Bio is an independent open-source personal project I started and is not affiliated with or endorsed by Harvard University.
      </p>
    </section>
    """


def _render_support_hero() -> str:
    return """
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Support Agents for Biology</h1>
      <p class="hero-sub" style="margin-bottom:0;">
        The open map and data are free to read under CC BY 4.0; support funds shared infrastructure, tooling maintenance, and contributor compute credits.
      </p>
    </section>
    """


def _render_support_body() -> str:
    grid_cls = "support-cards-grid is-three-col" if GITHUB_SPONSORS_ENABLED else "support-cards-grid"
    github_card = ""
    if GITHUB_SPONSORS_ENABLED:
        github_card = f"""
        <article class="support-card">
          <div>
            <h3>GitHub Sponsors</h3>
            <p class="muted">
              Monthly or one-time sponsorship through GitHub billing for contributors and organizations.
            </p>
          </div>
          <div class="support-card-actions">
            <a class="btn-secondary-sm" href="{e(GITHUB_SPONSORS_URL)}" target="_blank" rel="noopener noreferrer">Sponsor on GitHub</a>
          </div>
        </article>
        """
    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Ways to support</h2>
      </div>
      <div class="{grid_cls}">
        <article class="support-card">
          <div>
            <h3>Individual support (Ko-fi)</h3>
            <p class="muted">
              One-time or recurring support by card, no GitHub account needed. Helps cover hosting, tooling maintenance, and shared infrastructure.
            </p>
          </div>
          <div class="support-card-actions">
            <a class="btn-primary" href="{e(KOFI_URL)}" target="_blank" rel="noopener noreferrer">Support on Ko-fi</a>
          </div>
        </article>
        <article class="support-card">
          <div>
            <h3>Larger sponsorships, grants &amp; compute credits</h3>
            <p class="muted">
              For labs, foundations, or companies interested in larger donations, inference credits, or funding an unbiased public topic priority queue.
            </p>
          </div>
          <div class="support-card-actions">
            <a class="btn-secondary-sm" href="mailto:{e(SPONSOR_CONTACT_EMAIL)}">Email me</a>
          </div>
        </article>
        {github_card}
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Editorial independence &amp; transparency</h2>
      </div>
      <ul>
        <li><strong>Written agreement before funds or credits:</strong> Every sponsorship, grant, or compute-credit contribution is reviewed and agreed in writing before funds or credits are accepted. No anonymous or undisclosed editorial funding is accepted, and sponsorship money is never a prize pool for a specific outcome.</li>
        <li><strong>Public, unbiased topic priority queues:</strong> Sponsors may suggest or fund a broad topic, disease, or assay priority queue, publicly labeled <em>&ldquo;Priority topic suggested by [Sponsor]&rdquo;</em>. Each queue uses a public query, includes positive, negative, and contradictory papers alike, and is always optional for contributors.</li>
        <li><strong>Zero editorial influence:</strong> Sponsors have no influence over individual paper selection (no cherry-picking or excluding papers), claim extraction, statistical thresholds, verification verdicts, map edges, rankings, or contributor credit.</li>
        <li><strong>CC BY 4.0 simultaneous public access:</strong> All open-core entries, datasets, and verification outputs are released publicly under CC BY 4.0 to everyone at the same time &mdash; sponsors receive no private early access.</li>
        <li><strong>Transparent acknowledgement &amp; conflict-of-interest disclosure:</strong> Accepted sponsors are listed publicly with their name, scope or tier, and start date. Any commercial, financial, or research stake in a sponsored topic, tissue, or disease is disclosed explicitly.</li>
      </ul>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Current sponsors</h2>
      </div>
      <p class="muted" style="margin-bottom:0;">No organizational sponsors listed yet.</p>
    </section>
    """


LICENCE_DISPLAY_MAX = 16


def _display_licence(raw: str) -> str:
    """Short licence label for display, e.g. CC-BY-4.0, "CC BY 4.0 (Creative Commons ...)" and "cc by (... /by/4.0/)"
    all read CC BY 4.0; stored data stays as is."""
    return _shorten(_normalise_licence(raw), LICENCE_DISPLAY_MAX)


def _normalise_licence(raw: str) -> str:
    base = raw.split("(", 1)[0].strip()
    m = re.fullmatch(r"(?i)cc[-_ ]((?:by|sa|nc|nd)(?:[-_ ](?:by|sa|nc|nd))*)(?:[-_ ](\d(?:\.\d)?))?", base)
    if not m:
        return raw
    version = m.group(2)
    if version is None:
        url_version = re.search(r"/licenses/[a-z-]+/(\d(?:\.\d)?)", raw)
        version = url_version.group(1) if url_version else None
    terms = [t.upper() for t in re.split(r"[-_ ]", m.group(1))]
    label = f"CC {terms[0]}" + "".join(f"-{t}" for t in terms[1:])
    return f"{label} {version}" if version else label


def _render_desk_hero() -> str:
    return """
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <h1>Diseases</h1>
      <p class="hero-sub">
        Papers entered so far, with open-core gene coverage for each disease view in this build.
      </p>
    </section>
    """


def _render_desk_body(
    export: dict[str, Any],
    *,
    contributor_slugs: dict[str, str] | None = None,
    topic_leads: dict[str, Any] | None = None,
    site_url: str = DEFAULT_SITE_URL,
) -> str:
    public_base = _public_site_url(site_url)
    disease_cards = []
    for d_doc in export["diseases"]:
        d_info = d_doc["disease"]
        stats = d_doc["stats"]
        cov = d_doc["coverage"]
        n_genes = int(stats["genes_associated"])
        n_covered = int(cov["genes_with_claims"])
        n_claims = int(stats["claims_from_papers"])
        n_ctx_claims = len(d_doc.get("disease_context_claims") or [])
        n_gene_only_claims = int(stats.get("gene_only_claims") or len(d_doc.get("gene_only_claims") or []))
        n_sources = sum(1 for s in d_doc["sources"] if "open_core" in s["layers"])
        pct = (100.0 * n_covered / n_genes) if n_genes > 0 else 0.0
        bar_done = max(1.2, pct) if n_covered > 0 else 0.0
        ctx_meta = (
            f" &middot; {n_ctx_claims:,} {_plural(n_ctx_claims, 'disease-context claim')}"
            if n_ctx_claims > 0
            else ""
        )
        go_meta = (
            f" &middot; {n_gene_only_claims:,} {_plural(n_gene_only_claims, 'gene-only claim')}"
            if n_gene_only_claims > 0
            else ""
        )
        curators_strip = _gamification.render_disease_lead_curators_strip(
            d_info["id"],
            d_info["name"],
            topic_leads,
            render_contributor_link=lambda h: _contributor_link_html(h, contributor_slugs, prefix="../"),
        )
        d_folder = str(d_info["id"]).replace(":", "_", 1)
        disease_cards.append(
            f"""<article class="directory-card">
              <div class="portal-card-head">
                <h3><a href="../disease/index.html?id={e(d_folder)}">{e(d_info['name'])}</a></h3>
                <span class="code-id muted">{e(d_info['id'])}</span>
              </div>
              <div class="directory-meta">
                {n_covered:,} of {n_genes:,} open-core genes covered ({pct:.1f}%) &middot;
                {n_claims:,} {_plural(n_claims, 'claim')} linked{ctx_meta}{go_meta} &middot;
                {n_sources:,} Open Targets open-core {_plural(n_sources, 'source')}
              </div>
              <div class="progress-bar-track portal-progress-track" role="img" aria-label="Gene coverage for {e(d_info['name'])}: {n_covered:,} of {n_genes:,} genes">
                <div class="progress-seg-done" style="width:{bar_done:.2f}%;"></div>
              </div>
              {curators_strip}
              <div class="portal-feed-slot" data-disease-feed-slot data-disease-id="{e(d_info['id'])}" data-site-url="{e(public_base)}" hidden></div>
            </article>"""
        )

    papers = export["papers"]
    paper_rows = []
    for p in papers:
        title_html = f'<a href="{e(p["url"])}">{e(p["title"])}</a>' if p["url"] else e(p["title"])
        year_txt = str(p["year"]) if p["year"] is not None else "Not stated"
        lic_txt = _display_licence(p["licence"]) if p["licence"] else "Not stated"
        retracted_html = ' <span class="status-pill status-refused">x Retracted</span>' if p["retracted"] else ""
        on_views = int(p["claims_on_exported_pages"])
        claims_cell = f"{p['claims_in_paper']:,}"
        if on_views > 0:
            claims_cell += f'<span class="claims-on-views muted">{on_views:,} on disease views</span>'
        claims_cell = f'<span class="claims-cell">{claims_cell}</span>'
        paper_rows.append(
            f"""<tr>
              <td class="code-id"><strong>{e(p['paper_id'])}</strong>{retracted_html}</td>
              <td>{title_html}</td>
              <td>{e(year_txt)}</td>
              <td title="{e(p['licence'] or '')}">{e(lic_txt)}</td>
              <td>{claims_cell}</td>
              <td><span class="muted" title="Check verdict not available yet">Pending</span></td>
            </tr>"""
        )

    return f"""
    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">
      <div class="section-head">
        <h2>Papers so far ({len(papers):,})</h2>
      </div>
      <div class="search-toolbar">
        <span id="desk-paper-count" class="muted" style="font-size:var(--text-sm);">{len(papers):,} of {len(papers):,} papers</span>
        <input id="desk-paper-filter" class="search-field" type="search" placeholder="Filter by PMCID, title, or licence..." />
      </div>
      <div class="table-surface">
        <table id="desk-papers-table" class="clean-table">
          <thead>
            <tr>
              <th>Paper</th>
              <th>Title</th>
              <th>Year</th>
              <th>Licence</th>
              <th>Claims</th>
              <th>Check verdict</th>
            </tr>
          </thead>
          <tbody>{''.join(paper_rows)}</tbody>
        </table>
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Exported disease coverage ({len(export['diseases']):,})</h2>
      </div>
      <div class="cards-grid">
        {''.join(disease_cards)}
      </div>
    </section>

    <section class="page-section">
      <div class="section-head">
        <h2>Backbone data sources &amp; attribution</h2>
      </div>
      <ul>
        <li><strong>IMPC (CC BY 4.0):</strong> Mouse phenotype evidence from the International Mouse Phenotyping Consortium (IMPC, <a href="https://www.mousephenotype.org/" target="_blank" rel="noopener noreferrer">www.mousephenotype.org</a>), <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener noreferrer">CC BY 4.0</a>, as scored by Open Targets; scores reformatted, not otherwise changed (Wilson et al. 2025, <em>Nucleic Acids Res.</em>, <span class="code-id">doi:10.1093/nar/gkaf1148</span>).</li>
        <li><strong>Open Targets upstream sources (release 26.09):</strong> Gene-disease evidence from Open Targets Platform release 26.09 (<span class="code-id">platform.opentargets.org</span>), drawn from UniProt, Orphanet, GTEx, DICE, ClinVar (NCBI/EMBL-EBI), ClinicalTrials.gov (AACT, NLM), EMA, and PMDA. Each source keeps its own terms, shown per row in the <span class="code-id">licence</span> field; reformatted, data were edited.</li>
        <li><strong>Open Targets Platform (CC0 1.0):</strong> Open Targets Platform, CC0 1.0 (<a href="https://platform-docs.opentargets.org/citation" target="_blank" rel="noopener noreferrer">cite Open Targets</a>, Suveges et al. 2026, <em>Nucleic Acids Res.</em>, <span class="code-id">doi:10.1093/nar/gkag1232</span>).</li>
      </ul>
    </section>
    """


PLAYBOOK_TEXT_ENDPOINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("curate.txt", ("docs", "playbooks", "curate.md")),
    ("review.txt", ("docs", "playbooks", "review.md")),
    ("rerun.txt", ("docs", "playbooks", "rerun.md")),
    ("format-0.4-quickref.txt", ("docs", "FORMAT_0_4_QUICKREF.md")),
)


def _read_join_txt_from_docs(repo_root: Path) -> str:
    """Serve `docs/JOIN.md` verbatim at `<site>/join.txt`."""
    join_md = repo_root / "docs" / "JOIN.md"
    if not join_md.is_file():
        raise FileNotFoundError(f"required docs/JOIN.md not found at {join_md}")
    return join_md.read_text(encoding="utf-8")


def _read_playbook_text_endpoints(repo_root: Path) -> dict[str, str]:
    """Read mode-split playbooks and Format 0.4 quick-reference verbatim for site-root `.txt` publishing."""
    endpoints: dict[str, str] = {}
    for site_name, rel_parts in PLAYBOOK_TEXT_ENDPOINTS:
        src = repo_root.joinpath(*rel_parts)
        if not src.is_file():
            raise FileNotFoundError(f"required playbook text source not found at {src}")
        endpoints[site_name] = src.read_text(encoding="utf-8")
    return endpoints


def _check_safe_out_dir(out_dir: Path, repo_root: Path, export_dir: Path | None) -> None:
    resolved = out_dir.resolve()
    forbidden = {
        Path("/").resolve(),
        repo_root.resolve(),
        (repo_root / "web").resolve(),
        (repo_root / "src").resolve(),
        (repo_root / "docs").resolve(),
        (repo_root / "tests").resolve(),
    }
    if export_dir is not None:
        forbidden.add(export_dir.resolve())
    if resolved in forbidden:
        raise ValueError(f"refusing to overwrite protected directory {resolved}")


def _timestamp_utc(built_at: str | None) -> str:
    if built_at:
        return built_at
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def build_first_slice(
    export_dir: str | Path,
    out_dir: str | Path,
    repo_root: Path | None = None,
    theme: str = "striking_simple",
    built_at: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    github_repo: str = DEFAULT_GITHUB_REPO,
    enable_alpha_service: bool = False,
    claims_map_override: Path | None = None,
    in_progress_json: str | Path | None = None,
    map_release_meta: str | Path | None = None,
    papers_root: str | Path | None = None,
    quests_path: str | Path | None = None,
) -> dict[str, Any]:
    """Validate `export_dir` + KAN-163 fixture and write the multi-page static site into `out_dir`."""
    if theme not in CANDIDATE_THEMES:
        raise ValueError(f"unknown theme {theme!r}; expected one of {sorted(CANDIDATE_THEMES)}")

    root = repo_root or _repo_root()
    exp_path = Path(export_dir)
    out_path = Path(out_dir)
    _check_safe_out_dir(out_path, root, exp_path)
    if out_path.exists():
        if out_path.is_symlink() or not out_path.is_dir():
            raise ValueError(f"refusing to overwrite non-directory or symlink {out_path}")
        if any(out_path.iterdir()) and not (out_path / SITE_BUILD_MARKER).is_file():
            raise ValueError(
                f"refusing to overwrite non-empty directory {out_path} lacking {SITE_BUILD_MARKER}"
            )

    export = load_checked_export(exp_path, root, claims_map_override=claims_map_override)
    quests_doc = _resolve_quests_doc(export, root, quests_path=quests_path, papers_root=papers_root)
    in_progress = _load_in_progress_doc(Path(in_progress_json)) if in_progress_json is not None else None
    release_meta = _load_map_release_meta(Path(map_release_meta)) if map_release_meta is not None else None
    load_validated_walkthrough(root)
    join_txt_content = _read_join_txt_from_docs(root)
    playbook_txt_endpoints = _read_playbook_text_endpoints(root)

    assets_src = root / "web" / "assets"
    og_image_rel = _og_image_rel_for_assets(assets_src)
    if not (assets_src / "pmc9556320_fig2.png").is_file():
        raise FileNotFoundError(f"required walkthrough figure image not found: {assets_src / 'pmc9556320_fig2.png'}")
    fonts_src = assets_src / "fonts"
    font_css = _font_face_css(fonts_src, inline_data_uri=False)
    _, brand_icon_svg = _load_favicon_assets(assets_src)
    stamp = _timestamp_utc(built_at)

    if out_path.exists():
        shutil.rmtree(out_path)
    out_path.mkdir(parents=True, exist_ok=True)
    shutil.copytree(assets_src, out_path / "assets")
    (out_path / "assets" / "tokens.css").write_text(
        font_css + CANDIDATE_THEMES[theme]["tokens"].strip() + "\n",
        encoding="utf-8",
    )

    points_doc = export["points"]
    named_rows = [r for r in points_doc["rows"] if r["contributor"] is not None] if points_doc is not None else []
    contributor_slugs = _contributor_slug_map([r["contributor"] for r in named_rows])
    profiles_by_cf: dict[str, dict[str, Any]] = {}
    if export.get("contributors") is not None:
        profiles_by_cf = {
            prof["contributor"].casefold(): prof for prof in export["contributors"]["contributors"]
        }
    resolved_papers_dir = _resolve_papers_root(exp_path, root, papers_root)
    papers_meta = _load_papers_metadata(export, resolved_papers_dir, root)
    unlisted_models = papers_meta.get("unlisted_models") or {}
    if unlisted_models:
        summary = ", ".join(
            f"{name!r}: {cnt}"
            for name, cnt in sorted(unlisted_models.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        print(f"build_first_slice: unlisted provenance.model values ({len(unlisted_models)}): {summary}")
    timeline = _collect_cumulative_timeline(export, resolved_papers_dir)
    paper_timestamps, git_ts_available = _gamification.collect_paper_first_commit_timestamps(resolved_papers_dir)
    fallback_ts = max(paper_timestamps.values()) if paper_timestamps else None
    ref_ts = _gamification.parse_built_at_epoch(stamp, fallback_ts=fallback_ts)
    rolling_windows = {
        "30d": _gamification.compute_rolling_leaderboard_rows(
            export.get("contributors"),
            paper_timestamps,
            reference_ts=ref_ts,
            window_days=30,
            excluded_cf=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
        ),
        "7d": _gamification.compute_rolling_leaderboard_rows(
            export.get("contributors"),
            paper_timestamps,
            reference_ts=ref_ts,
            window_days=7,
            excluded_cf=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
        ),
        "git_available": git_ts_available,
    }
    topic_leads = _gamification.compute_topic_lead_curators(
        export,
        excluded_cf=LEADERBOARD_EXCLUDED_CONTRIBUTORS,
    )
    weekly_streaks = _gamification.compute_contributor_weekly_streaks(
        export.get("contributors"),
        paper_timestamps,
        reference_ts=ref_ts,
        git_available=git_ts_available,
    )
    cross_paper_insights = _gamification.compute_cross_paper_insights(export)
    figure_counts_by_cf = {
        cf: _count_figure_papers(cb["depth_counts"])
        for cf, cb in papers_meta["by_contributor_cf"].items()
    }
    led_domains_by_cf = {
        cf: [
            it["label"]
            for it in items
            if it.get("role") == "Domain Lead" and isinstance(it.get("label"), str) and it["label"].strip()
        ]
        for cf, items in topic_leads.get("by_contributor_cf", {}).items()
    }

    map_graph_src: str | None = None
    map_graph_gene_src: str | None = None
    map_graph_bundles_src: str | None = None
    map_graph_orthologs_src: str | None = None
    map_layers_src: str | None = None
    map_links_src: str | None = None
    map_graph_meta: dict[str, Any] | None = None
    map_links_meta: dict[str, Any] | None = None
    map_extra_scripts: tuple[str, ...] = ()
    extra_static_files: dict[str, str] = {}
    for p_rec in export.get("papers") or ():
        if p_rec.get("doi") is None:
            meta_doi = (papers_meta.get("by_paper") or {}).get(p_rec["paper_id"], {}).get("doi")
            if meta_doi is not None:
                p_rec["doi"] = meta_doi
    _ensure_src_on_path(root)
    from a4b.feeds import build_all_feed_xml_from_export

    extra_static_files["feeds/all.xml"] = build_all_feed_xml_from_export(
        export,
        built_at=stamp,
        paper_timestamps=paper_timestamps,
        site_url=site_url,
    ).decode("utf-8")
    paper_pages = _load_paper_pages_module(root)
    shard_unreadable: list[dict[str, str]] = []
    shards_files = paper_pages.build_paper_shards(
        export,
        resolved_papers_dir,
        github_repo=github_repo,
        papers_meta=papers_meta,
        format_context_fn=_format_context_summary,
        format_provenance_fn=_format_provenance_labels,
        unreadable_out=shard_unreadable,
    )
    _merge_unreadable_entries(papers_meta, export, shard_unreadable)
    paper_pages.validate_paper_shards(shards_files, export=export)
    for shard_rel in shards_files:
        if not paper_pages.SHARD_KEY_RE.fullmatch(shard_rel):
            raise ValueError(f"invalid paper shard output key {shard_rel!r}")
    extra_static_files.update(shards_files)
    viewer_paper_ids = paper_pages.shard_paper_ids(shards_files)
    has_pmc9556320_shard = "PMC9556320" in viewer_paper_ids
    disease_pages = _load_disease_pages_module(root)
    disease_shards = disease_pages.build_disease_view_shards(export, repo_root=root)
    for d_rel in disease_shards:
        if not disease_pages.SHARD_KEY_RE.fullmatch(d_rel):
            raise ValueError(f"invalid disease shard output key {d_rel!r}")
    extra_static_files.update(disease_shards)
    if export["claims_map"] is not None:
        map_mod = _load_map_network_module(root)
        graph_payload = map_mod.build_map_network_payload(export["claims_map"])
        map_mod.validate_map_network_payload(graph_payload)
        map_graph_src = "graph.json"
        map_graph_meta = graph_payload["meta"]
        map_extra_scripts = ("map_network.js",)
        extra_static_files["map/graph.json"] = json.dumps(
            graph_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        layered_reg = None
        from a4b.registry import INDEX_ENV, Registry, V1_INDEX, V1_MANIFEST
        env_idx = os.environ.get(INDEX_ENV, "").strip()
        default_idx = root / "registry" / V1_INDEX
        if (
            (root / "registry" / "seed_terms.yaml").is_file()
            and (root / "registry" / V1_MANIFEST).is_file()
            and ((env_idx and Path(env_idx).is_file()) or default_idx.is_file())
        ):
            layered_reg = Registry.load(root)
        layered = map_mod.build_layered_map_network_payloads(
            export["claims_map"],
            reg=layered_reg,
            repo_root=root,
        )
        extra_static_files["map/graph_gene.json"] = json.dumps(
            layered["graphs"]["gene"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        extra_static_files["map/graph_bundles.json"] = json.dumps(
            layered["graphs"]["bundle"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        extra_static_files["map/graph_bundles_orthologs.json"] = json.dumps(
            layered["graphs"]["bundle_ortholog"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        extra_static_files["map/map_layers.json"] = json.dumps(
            layered["layers_payload"],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        map_graph_gene_src = "graph_gene.json"
        map_graph_bundles_src = "graph_bundles.json"
        map_graph_orthologs_src = "graph_bundles_orthologs.json"
        map_layers_src = "map_layers.json"
        map_graph_meta = layered["graphs"]["gene"]["meta"]
        links_payload = map_mod.build_map_links_payload(
            export["claims_map"],
            format_context=_format_context_summary,
            format_variant=_link_variant_note,
            ind_rules=export["claims_map"].get("independence_rules") or {},
            sort_key_fn=_map_link_sort_key,
        )
        map_mod.validate_map_links_payload(links_payload)
        map_links_src = "links.json"
        map_links_meta = links_payload["meta"]
        extra_static_files["map/links.json"] = json.dumps(
            links_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )

    pages = {
        "index.html": _render_shell(
            "Home",
            "home",
            0,
            _render_home_hero(
                export,
                site_url=site_url,
                sample_preview_rows=False,
                github_repo=github_repo,
                join_href="join/index.html",
            ),
            _render_home_body(
                export,
                stamp,
                sample_preview_rows=False,
                quests_href="quests/index.html",
                quests_doc=quests_doc,
                contributor_slugs=contributor_slugs,
                figure_counts_by_cf=figure_counts_by_cf,
                led_domains_by_cf=led_domains_by_cf,
                rolling_windows=rolling_windows,
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix="",
            ),
            stamp,
            with_hero_graph=True,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="",
            og_image_rel=og_image_rel,
            og_title=f"{SITE_NAME}: An open map of biology, built by agents.",
            github_repo=github_repo,
        ),
        "papers/index.html": _render_shell(
            "Papers",
            "papers",
            1,
            _render_papers_hero(export, site_url=site_url),
            _render_papers_body(
                export,
                stamp,
                github_repo=github_repo,
                contributor_slugs=contributor_slugs,
                map_release_meta=release_meta,
                papers_meta=papers_meta,
                viewer_paper_ids=viewer_paper_ids,
                site_url=site_url,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="papers/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "paper/index.html": _render_shell(
            "Paper details",
            "papers",
            1,
            paper_pages.render_paper_viewer_hero(site_url=site_url),
            paper_pages.render_paper_viewer_body(site_url=site_url),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="paper/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
            extra_scripts=("paper_viewer.js",),
        ),
        "disease/index.html": _render_shell(
            "Disease view",
            "desk",
            1,
            disease_pages.render_disease_viewer_hero(site_url=site_url),
            disease_pages.render_disease_viewer_body(site_url=site_url),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="disease/",
            github_repo=github_repo,
            extra_scripts=("disease_viewer.js",),
        ),
        "map/index.html": _render_shell(
            "Claims map",
            "map",
            1,
            _render_claims_map_hero(export, site_url=site_url),
            _render_claims_map_body(
                export,
                papers_href="../papers/index.html",
                built_at=stamp,
                github_repo=github_repo,
                map_release_meta=release_meta,
                site_url=site_url,
                graph_src=map_graph_src,
                graph_meta=map_graph_meta,
                graph_gene_src=map_graph_gene_src,
                graph_bundles_src=map_graph_bundles_src,
                graph_orthologs_src=map_graph_orthologs_src,
                map_layers_src=map_layers_src,
                links_src=map_links_src,
                links_meta=map_links_meta,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="map/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
            extra_scripts=map_extra_scripts,
        ),
        "live/index.html": _render_shell(
            "Live",
            "live",
            1,
            _render_live_hero(export, stamp, github_repo=github_repo, in_progress=in_progress),
            _render_live_body(
                export,
                stamp,
                github_repo=github_repo,
                contributor_slugs=contributor_slugs,
                papers_meta=papers_meta,
                timeline=timeline,
                viewer_paper_ids=viewer_paper_ids,
                site_url=site_url,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="live/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "walkthrough/index.html": _render_shell(
            "Walkthrough",
            "walkthrough",
            1,
            _render_walkthrough_hero(site_url=site_url),
            _render_walkthrough_page_body(
                fig2_src="../assets/pmc9556320_fig2.png",
                has_pmc9556320_shard=has_pmc9556320_shard,
                rel_prefix="../",
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="walkthrough/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "about/index.html": _render_shell(
            "About",
            "about",
            1,
            _render_about_hero(),
            _render_about_body(github_repo=github_repo, repo_root=root),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="about/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "desk/index.html": _render_shell(
            "Diseases",
            "desk",
            1,
            _render_desk_hero(),
            _render_desk_body(
                export,
                contributor_slugs=contributor_slugs,
                topic_leads=topic_leads,
                site_url=site_url,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="desk/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "points/index.html": _render_shell(
            "Points",
            "points",
            1,
            _render_points_hero(export, site_url=site_url),
            _render_points_body(
                export,
                stamp,
                contributor_slugs=contributor_slugs,
                papers_meta=papers_meta,
                rolling_windows=rolling_windows,
                topic_leads=topic_leads,
                global_insights=cross_paper_insights["global"],
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="points/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "join/index.html": _render_shell(
            "Join",
            "join",
            1,
            _render_join_hero(site_url=site_url),
            _render_join_body(site_url=site_url, join_md=join_txt_content),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="join/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "support/index.html": _render_shell(
            "Support & Sponsors",
            "support",
            1,
            _render_support_hero(),
            _render_support_body(),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="support/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "quests/index.html": _render_shell(
            "Missions & Quests",
            "quests",
            1,
            _render_quests_hero(quests_doc, github_repo=github_repo),
            _render_quests_body(
                quests_doc,
                contributor_slugs=contributor_slugs,
                viewer_paper_ids=viewer_paper_ids,
                github_repo=github_repo,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path="quests/",
            og_image_rel=og_image_rel,
            github_repo=github_repo,
        ),
        "join.txt": join_txt_content,
        **playbook_txt_endpoints,
        "robots.txt": _render_robots_txt(site_url),
        SITE_BUILD_MARKER: "a4b-web-build\n",
    }

    public_base = _public_site_url(site_url)
    contrib_root = (out_path / "contributors").resolve()
    leaderboard_rows, _ = _leaderboard_rows(points_doc)
    rank_by_cf: dict[str, int] = {
        r["contributor"].casefold(): idx
        for idx, r in enumerate(leaderboard_rows, start=1)
        if r["contributor"] is not None
    }
    total_contributors = len(leaderboard_rows)
    all_footprints = _gamification.compute_all_contributor_footprints(export)
    contributor_pages_count = 0
    for r in named_rows:
        handle = r["contributor"]
        slug = contributor_slugs[handle]
        rel = f"contributors/{slug}/index.html"
        target_dir = (out_path / "contributors" / slug).resolve()
        if target_dir.parent != contrib_root or not SAFE_SLUG_RE.fullmatch(slug):
            raise ValueError(f"unsafe contributor slug {slug!r} for {handle!r}")
        prof = profiles_by_cf.get(handle.casefold())
        entries = prof["entries"] if prof is not None else (None if export.get("contributors") is None else [])
        n_papers = int(r["papers"])
        n_claims = int(r["claims"])
        n_reviews = int(r["reviews"])
        n_reruns = int(r["reruns"])
        n_points = int(r["points"])
        rank = rank_by_cf.get(handle.casefold())
        contrib_rel_dir = f"contributors/{slug}/"
        contrib_page_url = f"{public_base}/{contrib_rel_dir}"
        og_done = []
        if n_reviews > 0:
            og_done.append(f"{n_reviews} {_plural(n_reviews, 'review')}")
        if n_reruns > 0:
            og_done.append(f"{n_reruns} data {_plural(n_reruns, 'rerun')}")
        contrib_streak = weekly_streaks.get(handle.casefold())
        streak_suffix = (
            f" ({int(contrib_streak['current_streak'])}-week streak)"
            if contrib_streak and int(contrib_streak.get("current_streak", 0)) >= 2
            else ""
        )
        og_title = (
            f"{handle} - {', '.join(og_done)}{streak_suffix} | {SITE_NAME}"
            if n_papers == 0 and og_done
            else f"{handle} - {n_papers} {_plural(n_papers, 'paper')}, {n_claims} {_plural(n_claims, 'claim')}{streak_suffix} | {SITE_NAME}"
        )
        footprint_html = _gamification.render_contributor_footprint_svg(
            handle,
            export,
            footprint=all_footprints.get(handle.casefold(), {"nodes": [], "edges": [], "total_touched": 0}),
        )
        contrib_led_domains = led_domains_by_cf.get(handle.casefold(), [])
        pages[rel] = _render_shell(
            handle,
            "contributors",
            2,
            _render_contributor_hero(
                handle,
                n_papers,
                n_claims,
                n_points,
                contrib_page_url,
                rank=rank,
                total_contributors=total_contributors,
                n_reviews=n_reviews,
                n_reruns=n_reruns,
                profile=prof,
                led_domains=contrib_led_domains,
            ),
            _render_contributor_body(
                handle,
                n_papers,
                n_claims,
                n_points,
                entries,
                stamp,
                github_repo=github_repo,
                rank=rank,
                contrib_meta=papers_meta["by_contributor_cf"].get(handle.casefold()),
                papers_meta_by_id=papers_meta["by_paper"],
                topic_leads=topic_leads,
                streak_rec=contrib_streak,
                git_available=git_ts_available,
                footprint_html=footprint_html,
                insights_rec=cross_paper_insights["by_contributor_cf"].get(handle.casefold()),
                viewer_paper_ids=viewer_paper_ids,
            ),
            stamp,
            with_hero_graph=False,
            enable_alpha_service=enable_alpha_service,
            brand_icon_svg=brand_icon_svg,
            site_url=site_url,
            page_rel_path=contrib_rel_dir,
            og_image_rel=og_image_rel,
            og_title=og_title,
            github_repo=github_repo,
        )
        contributor_pages_count += 1

    pages["sitemap.xml"] = _render_sitemap_xml(
        [rel for rel in pages if rel.endswith(".html")],
        site_url=site_url,
        lastmod=_sitemap_lastmod(stamp),
    )

    overlap = set(pages) & set(extra_static_files)
    if overlap:
        raise ValueError(f"extra_static_files collides with built pages: {sorted(overlap)}")
    resolved_out = out_path.resolve()
    for rel, content in {**pages, **extra_static_files}.items():
        dest = (out_path / rel).resolve()
        if not dest.is_relative_to(resolved_out) or dest == resolved_out:
            raise ValueError(f"refusing to write output path outside site root: {rel!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

    return {
        "out_dir": str(out_path),
        "theme": theme,
        "counts": export["counts"],
        "layers": export["layers"],
        "contributor_pages": contributor_pages_count,
    }


def build_single_file_specimens(
    export_dir: str | Path,
    specimens_dir: str | Path,
    repo_root: Path | None = None,
    built_at: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    claims_map_override: Path | None = None,
    map_release_meta: str | Path | None = None,
) -> dict[str, Any]:
    """Emit `claims_map.html`, `home.html`, and `walkthrough.html` as self-contained single-file HTML documents."""
    root = repo_root or _repo_root()
    exp_path = Path(export_dir)
    spec_dir = Path(specimens_dir)
    _check_safe_out_dir(spec_dir, root, exp_path)

    export = load_checked_export(exp_path, root, claims_map_override=claims_map_override)
    quests_doc = _resolve_quests_doc(export, root)
    release_meta = _load_map_release_meta(Path(map_release_meta)) if map_release_meta is not None else None
    load_validated_walkthrough(root)

    assets_src = root / "web" / "assets"
    og_image_rel = _og_image_rel_for_assets(assets_src)
    fig2_path = assets_src / "pmc9556320_fig2.png"
    if not fig2_path.is_file():
        raise FileNotFoundError(f"required walkthrough figure image not found: {fig2_path}")
    fig2_data_uri = "data:image/png;base64," + base64.b64encode(fig2_path.read_bytes()).decode("ascii")
    site_css = (assets_src / "site.css").read_text(encoding="utf-8")
    app_js = (assets_src / "app.js").read_text(encoding="utf-8")
    inlined_fonts_css = _font_face_css(assets_src / "fonts", inline_data_uri=True)
    favicon_data_uri, brand_icon_svg = _load_favicon_assets(assets_src)
    combined_css = inlined_fonts_css + "\n" + STRIKING_SIMPLE_TOKENS.strip() + "\n" + site_css
    stamp = _timestamp_utc(built_at)

    spec_dir.mkdir(parents=True, exist_ok=True)

    cmap_doc = _render_shell(
        "Claims map",
        "map",
        0,
        _render_claims_map_hero(export, site_url=site_url),
        _render_claims_map_body(
            export,
            papers_href="home.html#explore",
            built_at=stamp,
            map_release_meta=release_meta,
        ),
        stamp,
        with_hero_graph=False,
        single_file_css=combined_css,
        single_file_js=app_js,
        single_file_nav_mode="map",
        enable_alpha_service=False,
        brand_icon_svg=brand_icon_svg,
        favicon_data_uri=favicon_data_uri,
        site_url=site_url,
        page_rel_path="map/",
        og_image_rel=og_image_rel,
    )

    home_doc = _render_shell(
        "Home",
        "home",
        0,
        _render_home_hero(
            export,
            site_url=site_url,
            sample_preview_rows=True,
            github_repo="",
            join_href="#join-guide",
        ),
        _render_home_body(
            export,
            stamp,
            sample_preview_rows=True,
            include_inline_join_summary=True,
            desk_href="#explore",
            map_href="claims_map.html",
            papers_href="#explore",
            points_href="#contributors",
            quests_href="#quests",
            quests_doc=quests_doc,
            fig2_src=fig2_data_uri,
        ),
        stamp,
        with_hero_graph=True,
        single_file_css=combined_css,
        single_file_js=app_js,
        single_file_nav_mode="home",
        enable_alpha_service=False,
        brand_icon_svg=brand_icon_svg,
        favicon_data_uri=favicon_data_uri,
        site_url=site_url,
        page_rel_path="",
        og_image_rel=og_image_rel,
        og_title=f"{SITE_NAME}: An open map of biology, built by agents.",
    )

    wt_doc = _render_shell(
        "Walkthrough",
        "walkthrough",
        0,
        _render_walkthrough_hero(site_url=site_url),
        _render_walkthrough_page_body(fig2_src=fig2_data_uri, has_pmc9556320_shard=False, rel_prefix=""),
        stamp,
        with_hero_graph=False,
        single_file_css=combined_css,
        single_file_js=app_js,
        single_file_nav_mode="walkthrough",
        enable_alpha_service=False,
        brand_icon_svg=brand_icon_svg,
        favicon_data_uri=favicon_data_uri,
        site_url=site_url,
        page_rel_path="walkthrough/",
        og_image_rel=og_image_rel,
    )

    written_files = []
    for fname, content in (("claims_map.html", cmap_doc), ("home.html", home_doc), ("walkthrough.html", wt_doc)):
        dest = spec_dir / fname
        dest.write_text(content, encoding="utf-8")
        written_files.append({"page": fname, "file": str(dest), "bytes": dest.stat().st_size})

    return {"specimens_dir": str(spec_dir), "specimens": written_files, "counts": export["counts"]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the Agents for Biology static site or single-file mobile HTML specimens."
    )
    parser.add_argument("--export-dir", default=None, help="Folder written by `a4b export-site-data`.")
    parser.add_argument("--views-dir", default=None, help="Run `a4b export-site-data` from --views-dir first.")
    parser.add_argument("--papers-root", default=None, help="Papers folder used with --views-dir (default: papers).")
    parser.add_argument("--diseases", nargs="+", default=None, help="Disease CURIEs for --views-dir (default: the listed diseases).")
    parser.add_argument("--include-share-alike", action="store_true", help="Include share-alike layer with --views-dir.")
    parser.add_argument("--theme", choices=sorted(CANDIDATE_THEMES), default="striking_simple", help="Theme ID.")
    parser.add_argument("--site-url", default=DEFAULT_SITE_URL, help="Site base URL for the join.txt copy box.")
    parser.add_argument(
        "--github-repo",
        default=DEFAULT_GITHUB_REPO,
        help="Public GitHub OWNER/REPO for the live pull-request activity strip.",
    )
    parser.add_argument(
        "--claims-map-json",
        default=None,
        help="Optional explicit claims_map.json file to embed when previewing before KAN-156 merges.",
    )
    parser.add_argument(
        "--in-progress-json",
        default=None,
        help="Optional JSON file from scripts/count_in_progress_prs.py showing live in-progress PR count.",
    )
    parser.add_argument(
        "--map-release-meta",
        default=None,
        help="Optional map_release_meta.json from `a4b build-map-sqlite` for download size/date metadata.",
    )
    parser.add_argument(
        "--build-specimens",
        default=None,
        help="Write self-contained single-file claims_map.html, home.html, and walkthrough.html into this folder.",
    )
    parser.add_argument("--out-dir", default=None, help="Output folder for multi-page build (default: web/dist).")
    args = parser.parse_args(argv)

    root = _repo_root()
    if args.export_dir and args.views_dir:
        raise SystemExit("error: pass either --export-dir or --views-dir, not both")
    if not args.export_dir and not args.views_dir:
        raise SystemExit(
            "error: pass --export-dir <folder from a4b export-site-data> (or --views-dir <compiled views folder>)"
        )

    cm_override = Path(args.claims_map_json) if args.claims_map_json else None
    in_progress_path = Path(args.in_progress_json) if args.in_progress_json else None
    map_release_meta_path = Path(args.map_release_meta) if args.map_release_meta else None

    def _run(exp_dir: Path, p_root: Path | None = None) -> dict[str, Any]:
        if args.build_specimens:
            return build_single_file_specimens(
                exp_dir,
                Path(args.build_specimens),
                repo_root=root,
                site_url=args.site_url,
                claims_map_override=cm_override,
                map_release_meta=map_release_meta_path,
            )
        out_dir = Path(args.out_dir) if args.out_dir else (root / "web" / "dist")
        return build_first_slice(
            exp_dir,
            out_dir,
            repo_root=root,
            theme=args.theme,
            site_url=args.site_url,
            github_repo=args.github_repo,
            claims_map_override=cm_override,
            in_progress_json=in_progress_path,
            map_release_meta=map_release_meta_path,
            papers_root=p_root,
        )

    if args.export_dir:
        explicit_pr = Path(args.papers_root) if args.papers_root else None
        summary = _run(Path(args.export_dir), explicit_pr)
    else:
        _ensure_src_on_path(root)
        from a4b.diseases import load_disease_curies
        from a4b.site import export_site_data

        diseases = list(args.diseases) if args.diseases else load_disease_curies(root)
        papers_root = Path(args.papers_root) if args.papers_root else (root / "papers")
        with tempfile.TemporaryDirectory(prefix="a4b_web_export_") as tmp_exp:
            export_site_data(
                diseases,
                papers_root=papers_root,
                views_dir=Path(args.views_dir),
                out_dir=Path(tmp_exp),
                include_share_alike=bool(args.include_share_alike),
            )
            summary = _run(Path(tmp_exp), papers_root)

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
