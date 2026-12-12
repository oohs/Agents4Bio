"""Tests for Light Hero + Pathway Graph theme, dark focal blocks, and 5 wording cleanups."""

from __future__ import annotations

import html
import json
from pathlib import Path
import re
import shutil
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_DISEASE_RAW  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"


def _hex_rgb(hex_c: str) -> tuple[float, float, float]:
    h = hex_c.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _rel_lum_rgb(rgb: tuple[float, float, float]) -> float:
    lin = [(c / 255.0) / 12.92 if (c / 255.0) <= 0.04045 else (((c / 255.0) + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_rgb(rgb1: tuple[float, float, float], rgb2: tuple[float, float, float]) -> float:
    l1, l2 = _rel_lum_rgb(rgb1), _rel_lum_rgb(rgb2)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def _contrast(c1: str, c2: str) -> float:
    return _contrast_rgb(_hex_rgb(c1), _hex_rgb(c2))


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_option_a(
    tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry,
) -> tuple[Path, Path, Path, Path]:
    base, exp_dir, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "site_option_a", views_dir, synth_reg, site_url="https://example.org",
    )
    site_with_obs = base / "dist_with_obs"

    exp_obs = base / "export_obs"
    shutil.copytree(exp_dir, exp_obs)
    d_path = exp_obs / f"{SYNTH_DISEASE_RAW}.json"
    d_doc = json.loads(d_path.read_text(encoding="utf-8"))
    paper_id = d_doc["map"]["nodes"][0]["id"]
    gene_id = [n["id"] for n in d_doc["map"]["nodes"] if n["type"] == "gene"][0]
    d_doc["map"]["edges"].append(
        {
            "id": "e999",
            "source": paper_id,
            "target": gene_id,
            "kind": "claim",
            "kind_label": "Claim from a paper",
            "layer": "open_core",
            "layer_label": "Open",
            "share_alike": False,
            "observed": True,
            "claim_ids": [d_doc["claims"][0]["claim_id"]],
        }
    )
    d_path.write_text(json.dumps(d_doc, indent=1), encoding="utf-8")
    web_build.build_first_slice(exp_obs, site_with_obs, repo_root=REPO_ROOT, site_url="https://example.org")

    exp_no_cm = base / "export_no_cm"
    shutil.copytree(exp_dir, exp_no_cm)
    idx_path = exp_no_cm / "index.json"
    idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
    idx_doc.pop("claims_map", None)
    idx_path.write_text(json.dumps(idx_doc, indent=1), encoding="utf-8")
    cm_file = exp_no_cm / "claims_map.json"
    if cm_file.exists():
        cm_file.unlink()
    site_no_cm = base / "dist_no_cm"
    web_build.build_first_slice(exp_no_cm, site_no_cm, repo_root=REPO_ROOT, site_url="https://example.org")

    return site_dir, site_with_obs, site_no_cm, spec_dir


def test_light_hero_header_dark_focal_elements_and_wcag_contrast() -> None:
    tokens_css = (REPO_ROOT / "web" / "assets" / "tokens.css").read_text(encoding="utf-8")
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)

    # Zero hardcoded hex colors in site.css rules
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)

    # Light :root ground in tokens.css and STRIKING_SIMPLE_TOKENS
    for src in (tokens_css, web_build.STRIKING_SIMPLE_TOKENS):
        assert "color-scheme: light;" in src
        assert "--bg-page: #F8FAFB;" in src
        assert "--bg-surface: #FFFFFF;" in src
        assert "--ink-primary: #111820;" in src
        assert "--ink-secondary: #4B5765;" in src
        assert "--accent: #1E7A76;" in src
        assert "--palette-black: #0B0C10;" in src
        assert "--palette-slate: #1F2833;" in src
        assert "--palette-aqua: #66FCF1;" in src
        assert "--dark-stage: #151B22;" in src
        assert "--dark-ink: #F2F5F7;" in src

    # No dark override on .hero-backdrop-wrap / .site-header
    assert "color-scheme: dark" not in css_no_comments
    assert not re.search(r"\.hero-backdrop-wrap,\s*\.site-header\s*\{", site_css)

    # Light hero band with soft teal radial wash and hairline bottom border
    hero_match = re.search(r"\.hero-backdrop-wrap\s*\{([^}]+)\}", site_css)
    assert hero_match is not None
    hero_body = hero_match.group(1)
    assert "var(--bg-page)" in hero_body
    assert "rgba(69, 162, 158," in hero_body
    assert "border-bottom" not in hero_body

    # Translucent white sticky header (token-driven) with hairline bottom border
    header_match = re.search(r"(?<!\.hero-backdrop-wrap )\.site-header\s*\{([^}]+)\}", site_css)
    assert header_match is not None
    header_body = header_match.group(1)
    assert "var(--header-bg)" in header_body
    assert "border-bottom: 1px solid var(--line-hair);" in header_body
    for src in (tokens_css, web_build.STRIKING_SIMPLE_TOKENS):
        assert "--header-bg: rgba(255, 255, 255," in src
        assert "--header-bg-hero: rgba(255, 255, 255," in src

    # Clean hero transition without dark fade overlay
    assert ".hero-backdrop-fade" not in site_css

    # Dark focal code/YAML blocks and .join-command-bar
    for cls in (r"\.worked-example-yaml", r"\.cli-pre", r"\.join-command-bar"):
        m = re.search(cls + r"\s*\{([^}]+)\}", site_css)
        assert m is not None, f"missing {cls} rule"
        body = m.group(1)
        assert "background: var(--dark-stage);" in body
        assert "border: 1px solid var(--dark-line);" in body
        if cls != r"\.join-command-bar":
            assert "color: var(--dark-ink);" in body

    join_text_m = re.search(r"\.join-command-text\s*\{([^}]+)\}", site_css)
    assert join_text_m is not None
    assert "color: var(--dark-ink);" in join_text_m.group(1)

    join_btn_m = re.search(r"\.join-command-bar\s+\.btn-primary\s*\{([^}]+)\}", site_css)
    assert join_btn_m is not None
    assert "background: var(--palette-aqua);" in join_btn_m.group(1)
    assert "color: var(--palette-black);" in join_btn_m.group(1)

    # Light-mode animated pathway graph palette in app.js (teal edges/nodes + coral hub accents)
    assert "'30, 122, 118'" in app_js
    assert "'232, 93, 74'" in app_js

    # WCAG AA (>= 4.5:1) contrast checks on light hero/header & dark focal elements
    vals = dict(re.findall(r"(--[a-z-]+):\s*(#[0-9A-Fa-f]{6});", tokens_css))
    assert _contrast(vals["--ink-primary"], vals["--bg-page"]) >= 4.5
    assert _contrast(vals["--ink-secondary"], vals["--bg-page"]) >= 4.5
    assert _contrast(vals["--accent"], vals["--bg-page"]) >= 4.5
    assert _contrast(vals["--accent"], vals["--accent-soft"]) >= 4.5
    assert _contrast(vals["--accent"], vals["--bg-surface"]) >= 4.5
    assert _contrast(vals["--dark-ink"], vals["--dark-stage"]) >= 4.5
    assert _contrast(vals["--palette-black"], vals["--palette-aqua"]) >= 4.5
    assert _contrast(vals["--palette-black"], vals["--palette-teal"]) >= 4.5

    # Worst-case light canvas pixel over #F8FAFB keeps >= 4.5:1 contrast for hero headline
    bg = _hex_rgb(vals["--bg-page"])
    for fg_rgb, alpha in (((30, 122, 118), 0.36), ((232, 93, 74), 0.45)):
        px = tuple(bg[i] * (1.0 - alpha) + fg_rgb[i] * alpha for i in range(3))
        assert _contrast_rgb(_hex_rgb(vals["--ink-primary"]), px) >= 4.5


def test_five_wording_cleanups_on_built_pages(built_option_a: tuple[Path, Path, Path, Path]) -> None:
    site_dir, site_with_obs, site_no_cm, spec_dir = built_option_a
    pages = [
        site_dir / "index.html",
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        site_dir / "walkthrough" / "index.html",
        site_dir / "desk" / "index.html",
        site_dir / "points" / "index.html",
        site_dir / "join" / "index.html",
        spec_dir / "home.html",
        spec_dir / "claims_map.html",
        spec_dir / "walkthrough.html",
    ]
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")

    for page in pages:
        raw = page.read_text(encoding="utf-8")
        assert ".hero-backdrop-fade" not in raw
        assert "Built from repository export at" not in raw
        assert "Compiled claims map" not in raw
        assert "Observed links on disease views" not in raw
        assert "Encoded YAML claim" not in raw
        assert "Entered record" not in raw

        visible = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S)
        assert "in export" not in visible.lower(), f"found 'in export' in {page}"

        # Cleanup 2: single clear honest caveat in footer
        footer_match = re.search(r'<footer class="site-footer">(.*?)</footer>', raw, re.S)
        assert footer_match is not None
        footer_txt = html.unescape(footer_match.group(1))
        assert "Early research record — agent-extracted, not peer-reviewed or medical advice" in footer_txt

        # "Diseases" linked in Map dropdown and desk/index.html builds cleanly
        nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', raw, re.S)
        assert nav_match is not None
        nav_html = nav_match.group(1)
        assert re.findall(r"<summary\b[^>]*>([^<]+)</summary>", nav_html) == ["Map", "People", "About"]
        assert '<span class="nav-drop-title">Diseases</span>' in nav_html
        assert '<span class="nav-drop-title">Claims map</span>' in nav_html
        assert '<span class="nav-drop-title">Papers</span>' in nav_html
        assert '<span class="nav-drop-title">Walkthrough</span>' in nav_html

    assert "Entered record" not in app_js
    assert "step5_table2_endpoints.tsv" in app_js

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    desk_html = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    wt_html = (site_dir / "walkthrough" / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")

    # Cleanup 1: "so far" and date-only footer build stamp (no redundant "Last updated ..." in body)
    assert "Papers so far (" in home_html
    assert "Last updated " not in home_html
    assert "Last updated " not in points_html
    assert "Last built " in home_html
    assert "Last built " in points_html
    assert "Papers so far (" in desk_html

    # Cleanup 2: no redundant unverified stamps in Home, Map, Points hero subtitles
    for page_txt in (home_html, map_html, points_html):
        hero_sub = re.search(r'<p class="hero-sub">(.*?)</p>', page_txt, re.S)
        assert hero_sub is not None
        assert "unverified" not in hero_sub.group(1).lower()

    # Cleanup 3: Biological claims map + Claims beside public data
    no_cm_map_html = (site_no_cm / "map" / "index.html").read_text(encoding="utf-8")
    assert "<h2>Biological claims map</h2>" in no_cm_map_html
    obs_map_html = (site_with_obs / "map" / "index.html").read_text(encoding="utf-8")
    assert "<h2>Claims beside public data (" in obs_map_html

    # Cleanup 4: Structured claim (YAML) on Walkthrough + Growing biological map (PMC9556320) on Home & Walkthrough
    assert "Structured claim (YAML)" not in home_html
    assert "Structured claim (YAML)" in wt_html
    assert "Structured claim (YAML)" not in join_html
    assert "<h3>Claims on the map</h3>" in home_html
    assert "Growing biological map (PMC9556320)" not in home_html

    # Diseases page linked from Map nav while omitted from Home explore cards
    home_main = home_html.split("<main", 1)[1].split("</main>", 1)[0]
    map_main = map_html.split("<main", 1)[1].split("</main>", 1)[0]
    assert 'href="desk/index.html"' in home_html
    assert 'href="desk/index.html"' not in home_main
    assert 'href="../desk/index.html"' in map_html
    assert 'href="../desk/index.html"' not in map_main
    assert "View diseases" not in home_html
    assert "<h1>Diseases</h1>" in desk_html

    # Animated pathway graph canvas present on Home and not on inner pages
    assert 'class="hero-graph-bg" data-hero-canvas' in home_html
    assert 'class="hero-graph-bg" data-hero-canvas' in (spec_dir / "home.html").read_text(encoding="utf-8")
    assert "data-hero-canvas" not in map_html
