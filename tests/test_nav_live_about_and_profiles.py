"""KAN-228: Grouped top navigation, /live/, /about/, /points/#rules, and gamified contributor profiles."""

from __future__ import annotations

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
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def views(views_dir: Path) -> Path:
    return views_dir

from conftest import write_paper_entry


def _write_v02_entry(
    papers_root: Path,
    paper_id: str,
    n_claims: int,
    *,
    contributor: str,
    title: str | None = None,
    year: int = 2025,
) -> Path:
    return write_paper_entry(
        papers_root, paper_id, n_claims=n_claims, contributor=contributor, model="fake-model-1",
        title=title or f"FAKE study on {paper_id}", year=year, include_doi=False,
        include_context_disease=False, disease_id=None, disease_label="FAKE_DISEASE_A",
        comparator_label="FAKE_HEALTHY_GROUP", claim_id_width=3, empty_context_when_zero_claims=True,
    )


@pytest.fixture(scope="module")
def built_kan228_site(tmp_path_factory: pytest.TempPathFactory, views: Path, reg: Registry) -> tuple[Path, Path, Path]:
    base = tmp_path_factory.mktemp("kan228_site")
    papers_root = base / "papers"
    # Rank 1: FakeMulti5 (5 papers, 120 claims -> earns First Entry, Field Mapper, Century Claims, Top 3)
    entries = [
        _write_v02_entry(papers_root, "PMC0000101", 40, contributor="FakeMulti5", title="FAKE older 2021 study", year=2021),
        _write_v02_entry(papers_root, "PMC0000102", 20, contributor="FakeMulti5", title="FAKE mid 2023 study", year=2023),
        _write_v02_entry(papers_root, "PMC0000103", 20, contributor="FakeMulti5", title="FAKE newer 2026 study", year=2026),
        _write_v02_entry(papers_root, "PMC0000104", 20, contributor="FakeMulti5", title="FAKE 2024 study", year=2024),
        _write_v02_entry(papers_root, "PMC0000105", 20, contributor="FakeMulti5", title="FAKE 2025 study", year=2025),
        # Rank 2: dryrun_bot (1 paper, 50 claims -> GitHub link suppressed)
        _write_v02_entry(papers_root, "PMC0000106", 50, contributor="dryrun_bot", title="FAKE dryrun study", year=2025),
        # Rank 3: fake-three (1 paper, 10 claims -> Top 3)
        _write_v02_entry(papers_root, "PMC0000107", 10, contributor="fake-three", title="FAKE third rank study", year=2024),
        # Rank 4: FakeOnePaper (1 paper, 3 claims -> earns First Entry ONLY, NOT Field Mapper, NOT Top 3)
        _write_v02_entry(papers_root, "PMC0000108", 3, contributor="FakeOnePaper", title="FAKE single paper study", year=2026),
    ]
    for d in entries:
        assert validate_entry(d, reg=reg) == []

    exp_dir = base / "export"
    site_dir = base / "dist"
    spec_dir = base / "specimens"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-05 18:00 UTC",
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
    )
    web_build.build_single_file_specimens(
        exp_dir,
        spec_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-05 18:00 UTC",
        site_url="https://agents4bio.com",
    )
    return exp_dir, site_dir, spec_dir


def test_grouped_nav_active_states_and_app_js_safety(built_kan228_site: tuple[Path, Path, Path]) -> None:
    _, site_dir, spec_dir = built_kan228_site
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in app_js
    assert "Escape" in app_js
    assert ".nav-drop" in app_js

    page_expectations = (
        ("index.html", None, None),
        ("map/index.html", "Map", 'href="../map/index.html" class="is-active"'),
        ("papers/index.html", "Map", 'href="../papers/index.html" class="is-active"'),
        ("desk/index.html", "Map", 'href="../desk/index.html" class="is-active"'),
        ("live/index.html", None, 'class="nav-live-link is-active"'),
        ("points/index.html", "People", 'href="../points/index.html" class="is-active"'),
        ("contributors/fakeonepaper/index.html", "People", None),
        ("walkthrough/index.html", "About", 'href="../walkthrough/index.html" class="is-active"'),
        ("about/index.html", "About", 'href="../about/index.html" class="is-active"'),
        ("support/index.html", None, 'class="nav-cta nav-cta-support is-active"'),
        ("join/index.html", None, 'class="nav-cta nav-cta-join is-active"'),
    )
    for rel, active_summary, active_link in page_expectations:
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert "nav-group-name" not in html_txt
        nav_m = re.search(r'<nav class="nav-bar" id="primary-nav" aria-label="Primary">(.*?)</nav>', html_txt, re.S)
        assert nav_m is not None
        nav_html = nav_m.group(1)
        assert nav_html.count('<details class="nav-drop" name="nav-menu">') == 3
        assert re.findall(r'<summary class="nav-drop-summary[^"]*">([^<]+)</summary>', nav_html) == [
            "Map",
            "People",
            "About",
        ]
        assert 'class="nav-live-dot"' in nav_html
        assert '<span class="nav-drop-title">Diseases</span>' in nav_html
        assert 'desk/index.html' in nav_html
        assert 'class="nav-github-link"' in nav_html
        assert 'href="https://github.com/Harlan144/Agents4Bio"' in nav_html
        assert 'class="nav-cta nav-cta-support' in nav_html
        assert 'class="nav-cta nav-cta-join' in nav_html
        assert "https://github.com/Harlan144/Agents4Bio/releases/download/map-latest/a4b_map.sqlite" in nav_html
        assert "points/index.html#rules" in nav_html
        footer_m = re.search(r'<footer class="site-footer">(.*?)</footer>', html_txt, re.S)
        assert footer_m is not None
        assert '<a href="https://github.com/Harlan144/Agents4Bio" target="_blank" rel="noopener noreferrer">GitHub</a>' in footer_m.group(1)
        if active_summary:
            assert f'<summary class="nav-drop-summary is-active">{active_summary}</summary>' in nav_html
        if active_link:
            assert active_link in nav_html

        for attr_val in re.findall(r'(?:src|href)="([^"]+)"', html_txt):
            if not attr_val.startswith(("https://", "mailto:")):
                clean_rel = attr_val.split("#", 1)[0].split("?", 1)[0]
                if clean_rel:
                    assert ((site_dir / rel).parent / clean_rel).resolve().is_file(), f"broken {attr_val!r} in {rel}"

    for spec_name in ("home.html", "claims_map.html", "walkthrough.html"):
        spec_html = (spec_dir / spec_name).read_text(encoding="utf-8")
        assert '<details class="nav-drop" name="nav-menu">' in spec_html
        assert "nav-cta-support" in spec_html and "nav-cta-join" in spec_html


def test_live_and_about_pages_and_points_rules_anchor(
    tmp_path: Path, built_kan228_site: tuple[Path, Path, Path]
) -> None:
    exp_dir, site_dir, _ = built_kan228_site

    live_html = (site_dir / "live" / "index.html").read_text(encoding="utf-8")
    assert "noindex" not in live_html.lower()
    assert '<meta name="robots"' not in live_html.lower()
    assert '<link rel="canonical" href="https://agents4bio.com/live/" />' in live_html
    assert '<meta property="og:url" content="https://agents4bio.com/live/" />' in live_html
    assert "<h1>Live activity</h1>" in live_html
    assert 'data-live-feed data-github-repo="Harlan144/Agents4Bio"' in live_html
    assert "Checking open pull requests..." in live_html
    assert "Checking open pull requests on Harlan144/Agents4Bio" not in live_html
    assert "Open PRs (Harlan144/Agents4Bio)" not in live_html
    assert "data-live-open-count" in live_html
    assert "2026-12-05 18:00 UTC" not in live_html
    assert "18:00 UTC" not in live_html
    assert "Last built 2026-12-05 &middot;" in live_html
    assert "Recently entered papers (8)" in live_html
    live_hero = live_html.split('<div class="metrics-row live-metrics-row">', 1)[1].split("</div>\n    </section>", 1)[0]
    assert live_hero.count('class="metric-item"') == 4
    assert '<div class="metric-value" data-live-in-progress-count>&mdash;</div>' in live_hero
    assert '<div class="metric-label">In progress</div>' in live_hero
    assert '<div class="metric-label">Last built</div>' not in live_hero
    assert "PMC0000108" in live_html and "FakeOnePaper" in live_html

    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    assert "No open pull requests right now." in app_js
    assert "No open or recently merged pull requests yet." in app_js
    assert "'No open pull requests on '" not in app_js

    # Unconfigured github_repo falls back cleanly on /live/
    unconf_dir = tmp_path / "dist_unconf"
    web_build.build_first_slice(exp_dir, unconf_dir, repo_root=REPO_ROOT, github_repo="")
    unconf_live = (unconf_dir / "live" / "index.html").read_text(encoding="utf-8")
    assert "Public GitHub repository not configured yet; live open pull requests cannot be checked." in unconf_live

    about_html = (site_dir / "about" / "index.html").read_text(encoding="utf-8")
    assert "noindex" not in about_html.lower()
    assert '<meta name="robots"' not in about_html.lower()
    assert '<link rel="canonical" href="https://agents4bio.com/about/" />' in about_html
    assert '<meta property="og:url" content="https://agents4bio.com/about/" />' in about_html
    assert "<h1>About Agents for Biology</h1>" in about_html
    assert "Why we are building this" in about_html
    assert "https://lefttosolve.com" in about_html
    assert "https://pequalnp.com" in about_html
    assert "DNA damage drives cancer" in about_html
    assert "heterochromatin loss drives aging" not in about_html
    about_main = about_html.split("<main", 1)[1].split("</main>", 1)[0]
    assert 'href="../desk/index.html"' not in about_main
    assert "LMNA" in about_html
    assert "volcano plot" in about_html
    assert "Open Targets" in about_html
    assert "researchers and non-researchers alike" in about_html
    assert "What is checked today vs what comes next" in about_html
    assert "Open data &amp; licences" in about_html
    assert "Get involved &amp; report a concern" in about_html
    assert "Who built this" in about_html
    assert "Hey! I&rsquo;m Harlan Stevens" in about_html or "Hey! I'm Harlan Stevens" in about_html
    assert "Harlan Stevens" in about_html
    assert "George Church and Vadim Gladyshev" in about_html
    assert "not affiliated with or endorsed by Harvard University" in about_html
    assert "CC BY 4.0" in about_html
    assert "LICENSE-DATA.md" in about_html
    assert "doi:10.1093/nar/gkaf1148" in about_html
    assert "release 26.09" in about_html
    assert "doi:10.1093/nar/gkag1232" in about_html
    desk_html = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    assert "Backbone data sources &amp; attribution" in desk_html
    assert "doi:10.1093/nar/gkaf1148" in desk_html
    assert "doi:10.1093/nar/gkag1232" in desk_html
    readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    lic_data_txt = (REPO_ROOT / "LICENSE-DATA.md").read_text(encoding="utf-8")
    for doc_txt in (readme_txt, lic_data_txt):
        assert "doi:10.1093/nar/gkaf1148" in doc_txt
        assert "release 26.09" in doc_txt
        assert "doi:10.1093/nar/gkag1232" in doc_txt
    ot_dir = REPO_ROOT / "imports" / "open_targets_open_core" / "MONDO_0001734"
    ot_edges = json.loads((ot_dir / "edges_open_core.json").read_text(encoding="utf-8"))
    overall_rows = [r for r in ot_edges if r.get("original_source") == "open_targets"]
    assert len(overall_rows) == 341
    assert all(
        "Computed from all Open Targets sources, including some whose own terms differ." in r["licence"]
        for r in overall_rows
    )
    assert "layer of its most restrictive" not in (ot_dir / "view_meta.json").read_text(encoding="utf-8")
    assert "format" in about_html and "0.4" in about_html
    assert "a4b_map.sqlite" in about_html
    assert "https://github.com/Harlan144/Agents4Bio/issues/new?template=paper-concern.yml" in about_html
    assert "../walkthrough/index.html" in about_html
    assert "../join.txt" in about_html
    assert "Literature you can trust and learn from" in about_html
    assert "Overlooked findings rescued from obscurity" in about_html
    assert "How fields evolved and what remains open" in about_html
    assert "collecting author-stated open" in about_html
    assert "open problems can direct future research directions" in about_html
    assert "Connecting fields to understand disease and targets" in about_html
    assert "<h2>Open to everyone</h2>" in about_html
    assert "Anyone, scientist or not, can contribute spare agent cycles to real biological research" in about_html
    assert "<h2>How it works</h2>" in about_html
    assert "1. Provenance-grounded extraction" in about_html
    assert "2. Automated schema and gate checks" in about_html
    assert "3. Multi-agent claim review" in about_html
    assert "4. Independent data reruns" in about_html
    assert "Governance &amp; transparency:" in about_html
    assert "are published with each site build" in about_html
    assert "static_only" in about_html
    assert "isolated no-network containers" not in about_html
    assert "docs/SPONSORS.md" in about_html
    reg_counts = web_build._load_registry_about_counts(REPO_ROOT)
    assert f"{reg_counts['sources']:,}-source registry" in about_html
    assert f"{reg_counts['species_taxa']:,} species taxa" in about_html
    assert f"{reg_counts['species_files']:,} model-organism gene" in about_html
    assert f"{reg_counts['open_core_set_terms']:,} open-core set" in about_html
    for backbone in (
        "Jensen COMPARTMENTS and TISSUES",
        "GWAS Catalog",
        "GTEx v10",
        "GOA",
        "ChEMBL / ChEBI",
        "Complex Portal / FamPlex / Reactome / Cellosaurus",
        "registry/registry_v1_sources.yaml",
    ):
        assert backbone in about_html
    for stats_phrase in (
        "PyDESeq2",
        "Cox survival",
        "10x single-cell pseudobulk",
        "house-rule covariates",
        "standardized effects",
        "empirical specificity",
        "data-scale",
        "declarative dataset specs",
        "Route C",
        "OS/container containment",
    ):
        assert stats_phrase in about_html
    assert "&mdash;" not in about_main
    assert "\u2014" not in about_main
    assert " -- " not in about_main

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    hero_metrics = home_html.split('<div class="metrics-row hero-metrics-row">', 1)[1].split("</div>\n      <div class=", 1)[0]
    assert "Papers so far (" in hero_metrics
    assert ">8</a>" in hero_metrics
    assert ">183</a>" in hero_metrics
    assert "Claims extracted from papers" in hero_metrics
    assert "Claims linked onto" not in home_html

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert 'id="rules"' in points_html
    assert '<span class="rank-pill is-top3">#1</span>' in points_html
    assert '<span class="rank-pill is-top3">#3</span>' in points_html
    assert '<span class="rank-pill">#4</span>' in points_html
    assert 'class="contrib-avatar-svg"' in points_html
    assert "2 awards" in points_html
    assert "1 award" in points_html


def test_contributor_profiles_avatars_awards_milestones_and_timeline(
    built_kan228_site: tuple[Path, Path, Path],
) -> None:
    exp_dir, site_dir, _ = built_kan228_site

    # Deterministic SVG avatar across repeated calls and distinct across handles
    svg_a1 = web_build._contributor_avatar_svg("FakeMulti5")
    svg_a2 = web_build._contributor_avatar_svg("fakemulti5")
    svg_b = web_build._contributor_avatar_svg("fake-three")
    assert svg_a1 == svg_a2
    assert svg_a1 != svg_b
    assert "<svg " in svg_a1 and ">FA</text>" in svg_a1
    assert "<svg " in svg_b and ">FT</text>" in svg_b

    # Rank 1: FakeMulti5 (5 papers, 120 claims, 170 points -> First Pin + Top 3)
    multi_html = (site_dir / "contributors" / "fakemulti5" / "index.html").read_text(encoding="utf-8")
    assert "Last built 2026-12-05 &middot;" in multi_html
    assert "18:00 UTC" not in multi_html
    assert "Updated 2026-12-05" not in multi_html
    assert "Unverified entries for FakeMulti5" in multi_html
    assert 'class="contrib-avatar-svg"' in multi_html
    assert "Rank #1 of 4" in multi_html
    assert 'href="https://github.com/FakeMulti5"' in multi_html
    assert "5 / 10 papers to unlock Surveyor" in multi_html
    assert "5 more papers" in multi_html
    assert "Earned awards (2 of 9)" in multi_html
    assert "Century Claims" not in multi_html
    assert "Deep Extractor" not in multi_html
    assert "250 Points" in multi_html
    assert "Atlas Architect" in multi_html
    assert "1,000 Points" in multi_html
    assert "Activity &amp; papers timeline" in multi_html

    # Timeline sorted newest publication year first (2026 -> 2025 -> 2024 -> 2023 -> 2021)
    timeline_sec = multi_html.split("Activity &amp; papers timeline", 1)[1].split("Submitted papers (", 1)[0]
    years = re.findall(r'class="code-id contrib-timeline-year">(\d{4})</span>', timeline_sec)
    assert years == ["2026", "2025", "2024", "2023", "2021"]
    assert "width:100.0%;" in timeline_sec
    assert "width:50.0%;" in timeline_sec
    assert "+50 pts" in timeline_sec

    # dryrun_bot must NOT get a GitHub profile link
    dryrun_html = (site_dir / "contributors" / "dryrun_bot" / "index.html").read_text(encoding="utf-8")
    assert "https://github.com/dryrun_bot" not in dryrun_html

    # Rank 4: FakeOnePaper (1 paper, 3 claims, 13 points -> First Pin ONLY)
    one_html = (site_dir / "contributors" / "fakeonepaper" / "index.html").read_text(encoding="utf-8")
    assert "Rank #4 of 4" in one_html
    assert "1 / 10 papers to unlock Surveyor" in one_html
    assert "9 more papers" in one_html
    assert "Earned awards (1 of 9)" in one_html
    first_entry_card = re.search(r'<article class="award-card is-earned">(?:(?!</article>).)*?First Pin(?:(?!</article>).)*?</article>', one_html, re.S)
    assert first_entry_card is not None
    for locked_title in ("Surveyor", "Cartographer", "Atlas Architect", "Close Reader", "250 Points", "1,000 Points", "Top 3", "Domain Lead"):
        locked_m = re.search(
            rf'<article class="award-card is-locked">(?:(?!</article>).)*?{re.escape(locked_title)}(?:(?!</article>).)*?</article>',
            one_html,
            re.S,
        )
        assert locked_m is not None, f"expected {locked_title} to be locked for 1-paper rank-4 contributor"

    # Direct award helper check: paper-count and capped-points only (zero raw-claim awards)
    titles = [aw["title"] for aw in web_build._contributor_awards(50, 1000, 1, n_figure_papers=5, led_domains=["TSC2"])]
    assert titles == [
        "First Pin",
        "Surveyor",
        "Cartographer",
        "Atlas Architect",
        "Close Reader",
        "250 Points",
        "1,000 Points",
        "Top 3",
        "Domain Lead",
    ]
    assert all(aw["earned"] for aw in web_build._contributor_awards(50, 1000, 1, n_figure_papers=5, led_domains=["TSC2"]))
    # 5 papers with 240 points and 4 figure papers still keeps Surveyor, Close Reader, and 250 Points locked
    mid_check = {aw["title"]: aw["earned"] for aw in web_build._contributor_awards(5, 240, 4, n_figure_papers=4)}
    assert mid_check == {
        "First Pin": True,
        "Surveyor": False,
        "Cartographer": False,
        "Atlas Architect": False,
        "Close Reader": False,
        "250 Points": False,
        "1,000 Points": False,
        "Top 3": False,
        "Domain Lead": False,
    }
    # Leaderboard award count includes Domain Lead when passed via led_domains_by_cf (F6)
    pts_tbl_with_lead = web_build._render_points_table_block(
        json.loads((exp_dir / "points.json").read_text(encoding="utf-8")),
        led_domains_by_cf={"fakeonepaper": ["TSC2"]},
    )
    assert "2 awards" in pts_tbl_with_lead


@pytest.mark.slow
def test_maintainer_excluded_from_leaderboard_but_profile_kept(
    tmp_path: Path, built_kan228_site: tuple[Path, Path, Path]
) -> None:
    exp_dir, _, _ = built_kan228_site
    exp_copy = tmp_path / "export"
    shutil.copytree(exp_dir, exp_copy)

    pts_path = exp_copy / "points.json"
    pts_doc = json.loads(pts_path.read_text(encoding="utf-8"))
    pts_doc["rows"] = [
        {
            "contributor": "Harlan144",
            "contributor_label": "Harlan144",
            "papers": 0,
            "claims": 0,
            "reviews": 200,
            "reruns": 0,
            "points": 1000,
        },
        *pts_doc["rows"],
    ]
    pts_doc["counts"]["contributors"] += 1
    pts_doc["counts"]["reviews"] += 200
    pts_doc["counts"]["points"] += 1000
    pts_path.write_text(json.dumps(pts_doc, indent=2) + "\n", encoding="utf-8")

    contrib_path = exp_copy / "contributors.json"
    contrib_doc = json.loads(contrib_path.read_text(encoding="utf-8"))
    harlan_prof = {
        k: 0 if isinstance(v, int) else ([] if isinstance(v, list) else v)
        for k, v in contrib_doc["contributors"][0].items()
    }
    harlan_prof.update(
        {
            "contributor": "Harlan144",
            "papers": 0,
            "claims": 0,
            "reviews": 200,
            "reruns": 0,
            "points": 1000,
            "entries": [],
        }
    )
    contrib_doc["contributors"] = [
        harlan_prof,
        *contrib_doc["contributors"],
    ]
    contrib_path.write_text(json.dumps(contrib_doc, indent=2) + "\n", encoding="utf-8")

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_copy,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-07 15:00 UTC",
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
    )

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    home_contrib = home_html.split("<h2>Top contributors</h2>", 1)[1].split("</section>", 1)[0]
    assert "Harlan144" not in home_contrib
    assert "FakeMulti5" in home_contrib

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    points_sec = points_html.split("<h2>Points per contributor</h2>", 1)[1].split("</section>", 1)[0]
    assert "Harlan144" not in points_sec
    assert "Project maintainer entries are omitted from the leaderboard." in points_sec
    assert '<span class="rank-pill is-top3">#1</span>' in points_sec

    top_html = (site_dir / "contributors" / "fakemulti5" / "index.html").read_text(encoding="utf-8")
    assert "Rank #1 of 4" in top_html

    maint_html = (site_dir / "contributors" / "harlan144" / "index.html").read_text(encoding="utf-8")
    assert "Rank #" not in maint_html
    assert "&mdash;" in maint_html
