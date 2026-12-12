"""KAN-210 (link previews) + KAN-212 (Home Share bar and permanent per-contributor pages)."""

from __future__ import annotations

import copy
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import parse_qs, urlparse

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
HOSTILE = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>&acct"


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
    contributor: str | None,
    title: str | None = None,
    year: int = 2026,
) -> Path:
    return write_paper_entry(
        papers_root, paper_id, n_claims=n_claims, contributor=contributor, model="fake-model-1",
        title=title or f"FAKE study on {paper_id}", year=year, include_doi=False,
        include_context_disease=False, disease_id=None, disease_label="FAKE_DISEASE_A",
        comparator_label="FAKE_HEALTHY_GROUP", empty_context_when_zero_claims=True,
    )


def _assert_preview_tags_and_canonical(html_txt: str, *, expected_url: str, expected_image: str) -> None:
    assert "noindex" not in html_txt.lower()
    assert '<meta name="robots"' not in html_txt.lower()
    assert f'<link rel="canonical" href="{expected_url}" />' in html_txt
    assert f'<meta name="description" content="{web_build.META_DESCRIPTION}" />' in html_txt
    assert '<meta property="og:site_name" content="Agents for Biology" />' in html_txt
    assert '<meta property="og:type" content="website" />' in html_txt
    assert '<meta property="og:title" content="' in html_txt
    assert f'<meta property="og:description" content="{web_build.META_DESCRIPTION}" />' in html_txt
    assert f'<meta property="og:url" content="{expected_url}" />' in html_txt
    assert f'<meta property="og:image" content="{expected_image}" />' in html_txt
    assert '<meta property="og:image:width" content="1200" />' in html_txt
    assert '<meta property="og:image:height" content="630" />' in html_txt
    assert '<meta property="og:image:alt" content="Agents4Bio: An open map of biology, built by agents." />' in html_txt
    assert '<meta name="twitter:card" content="summary_large_image" />' in html_txt
    assert '<meta name="twitter:title" content="' in html_txt
    assert f'<meta name="twitter:description" content="{web_build.META_DESCRIPTION}" />' in html_txt
    assert f'<meta name="twitter:image" content="{expected_image}" />' in html_txt
    assert '<meta name="twitter:image:alt" content="Agents4Bio: An open map of biology, built by agents." />' in html_txt


def test_og_card_asset_is_lightweight_png_and_copied_to_dist(tmp_path: Path, views: Path, reg: Registry) -> None:
    og_src = REPO_ROOT / "web" / "assets" / "og-card.png"
    assert og_src.is_file()
    raw = og_src.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(raw) < 60_000
    assert raw[16:24] == (1200).to_bytes(4, "big") + (630).to_bytes(4, "big")

    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000901", 2, contributor="fake_alice")
    assert validate_entry(e1, reg=reg) == []
    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://agents4bio.com")
    assert (site_dir / "assets" / "og-card.png").read_bytes() == raw
    expected_hash = hashlib.sha256(raw).hexdigest()[:8]
    index_txt = (site_dir / "index.html").read_text(encoding="utf-8")
    assert f'<meta property="og:image" content="https://agents4bio.com/assets/og-card.png?v={expected_hash}" />' in index_txt
    assert f'<meta name="twitter:image" content="https://agents4bio.com/assets/og-card.png?v={expected_hash}" />' in index_txt

    # Updating og-card.png bytes changes the ?v=<8hex> cache-bust hash deterministically; missing fails loudly
    fake_repo = tmp_path / "fake_repo"
    shutil.copytree(REPO_ROOT / "web", fake_repo / "web")
    shutil.copytree(REPO_ROOT / "docs", fake_repo / "docs")
    shutil.copytree(REPO_ROOT / "schema", fake_repo / "schema")
    shutil.copytree(REPO_ROOT / "src", fake_repo / "src")
    shutil.copytree(REPO_ROOT / "tests" / "fixtures", fake_repo / "tests" / "fixtures")
    (fake_repo / "registry").mkdir()
    shutil.copy2(REPO_ROOT / "registry" / "registry_v1_sources.yaml", fake_repo / "registry" / "registry_v1_sources.yaml")
    updated_og = raw + b"\x00updated"
    (fake_repo / "web" / "assets" / "og-card.png").write_bytes(updated_og)
    updated_hash = hashlib.sha256(updated_og).hexdigest()[:8]
    assert updated_hash != expected_hash
    updated_site = tmp_path / "dist_updated_og"
    web_build.build_first_slice(exp_dir, updated_site, repo_root=fake_repo, site_url="https://agents4bio.com")
    updated_index = (updated_site / "index.html").read_text(encoding="utf-8")
    assert f'<meta property="og:image" content="https://agents4bio.com/assets/og-card.png?v={updated_hash}" />' in updated_index
    assert f'<meta name="twitter:image" content="https://agents4bio.com/assets/og-card.png?v={updated_hash}" />' in updated_index

    (fake_repo / "web" / "assets" / "og-card.png").unlink()
    with pytest.raises(FileNotFoundError, match="og-card.png"):
        web_build.build_first_slice(exp_dir, tmp_path / "dist_missing_og", repo_root=fake_repo)


def test_kan210_link_previews_and_kan212_sharing_and_contributor_pages(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000911", 3, contributor="Fake_Alice", title="FAKE first paper", year=2025)
    e2 = _write_v02_entry(papers_root, "PMC0000912", 2, contributor="fake_alice", title="FAKE second paper", year=2026)
    e3 = _write_v02_entry(papers_root, "PMC0000913", 1, contributor="fake_bob", title="FAKE third paper", year=2024)
    e4 = _write_v02_entry(papers_root, "PMC0000914", 1, contributor=None, title="FAKE unattributed paper")
    for d in (e1, e2, e3, e4):
        assert validate_entry(d, reg=reg) == []

    exp_dir = tmp_path / "export"
    exp_summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    assert exp_summary["contributors"]["file"] == "contributors.json"
    assert exp_summary["contributors"]["count"] == 2
    assert json.loads((exp_dir / "index.json").read_text(encoding="utf-8"))["contributors"] == "contributors.json"

    site_dir = tmp_path / "dist"
    summary = web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        site_url="https://agents4bio.com",
        github_repo="example-org/Agents4Bio",
        built_at="2026-12-04 18:00 UTC",
    )
    assert summary["contributor_pages"] == 2
    assert (site_dir / "robots.txt").read_text(encoding="utf-8") == (
        "User-agent: *\nAllow: /\n\nSitemap: https://agents4bio.com/sitemap.xml\n"
    )
    assert (site_dir / "sitemap.xml").is_file()

    expected_pages = {
        "index.html": "https://agents4bio.com/",
        "map/index.html": "https://agents4bio.com/map/",
        "live/index.html": "https://agents4bio.com/live/",
        "walkthrough/index.html": "https://agents4bio.com/walkthrough/",
        "about/index.html": "https://agents4bio.com/about/",
        "desk/index.html": "https://agents4bio.com/desk/",
        "points/index.html": "https://agents4bio.com/points/",
        "join/index.html": "https://agents4bio.com/join/",
        "support/index.html": "https://agents4bio.com/support/",
        "contributors/fake_alice/index.html": "https://agents4bio.com/contributors/fake_alice/",
        "contributors/fake_bob/index.html": "https://agents4bio.com/contributors/fake_bob/",
    }
    og_hash = hashlib.sha256((REPO_ROOT / "web" / "assets" / "og-card.png").read_bytes()).hexdigest()[:8]
    expected_og_image = f"https://agents4bio.com/assets/og-card.png?v={og_hash}"
    for rel, page_url in expected_pages.items():
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        _assert_preview_tags_and_canonical(
            html_txt,
            expected_url=page_url,
            expected_image=expected_og_image,
        )
        # All relative href/src links on every page must resolve cleanly
        for attr_val in re.findall(r'(?:src|href)="([^"]+)"', html_txt):
            if not attr_val.startswith(("https://", "mailto:")):
                clean_rel = attr_val.split("#", 1)[0].split("?", 1)[0]
                if clean_rel:
                    assert ((site_dir / rel).parent / clean_rel).resolve().is_file(), f"broken {attr_val!r} in {rel}"

    # Home inline black Share on X pill (no separate Share row on home)
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    assert 'data-share-bar' not in home_html
    x_match = re.search(
        r'<a class="share-x-pill" href="(https://twitter\.com/intent/tweet\?[^"]+)" target="_blank" rel="noopener noreferrer" data-share-x>.*?<span>Share on X</span></a>',
        home_html,
    )
    assert x_match is not None
    qs = parse_qs(urlparse(html.unescape(x_match.group(1))).query)
    assert qs["url"] == ["https://agents4bio.com/"]
    assert "Agents4Bio" in qs["text"][0]

    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    assert "data-copied-label" in app_js

    # Points table links on both Home and Points page; No contributor recorded has no link
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert '<a class="code-id contributor-link" href="contributors/fake_alice/index.html">Fake_Alice</a>' in home_html
    assert '<a class="code-id contributor-link" href="contributors/fake_bob/index.html">fake_bob</a>' in home_html
    assert '<a class="code-id contributor-link" href="../contributors/fake_alice/index.html">Fake_Alice</a>' in points_html
    assert '<a class="code-id contributor-link" href="../contributors/fake_bob/index.html">fake_bob</a>' in points_html
    assert "contributors/no-contributor" not in points_html

    # Contributor page contents: stats, papers, PMC + GitHub entry links, Copy link, Post on X
    alice_html = (site_dir / "contributors" / "fake_alice" / "index.html").read_text(encoding="utf-8")
    assert "<h1>Fake_Alice</h1>" in alice_html
    assert "2 papers, 5 claims, 25 points" in alice_html
    assert "PMC0000911" in alice_html and "FAKE first paper" in alice_html
    assert "PMC0000912" in alice_html and "FAKE second paper" in alice_html
    assert "https://pmc.ncbi.nlm.nih.gov/articles/PMC0000911/" in alice_html
    assert "https://github.com/example-org/Agents4Bio/tree/main/papers/PMC0000/PMC0000911" in alice_html
    assert 'data-copy-text="https://agents4bio.com/contributors/fake_alice/"' in alice_html
    alice_x = re.search(
        r'href="(https://twitter\.com/intent/tweet\?[^"]+)" target="_blank" rel="noopener noreferrer">Post on X</a>',
        alice_html,
    )
    assert alice_x is not None
    alice_qs = parse_qs(urlparse(html.unescape(alice_x.group(1))).query)
    assert alice_qs["url"] == ["https://agents4bio.com/contributors/fake_alice/"]
    assert "I added 2 papers and 5 claims to Agents4Bio" in alice_qs["text"][0]

    # Single-file specimens also carry meta description, OG/Twitter tags, and canonical URL without noindex
    spec_dir = tmp_path / "specimens"
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT)
    for fname, rel_url in (
        ("home.html", "https://agents4bio.com/"),
        ("claims_map.html", "https://agents4bio.com/map/"),
        ("walkthrough.html", "https://agents4bio.com/walkthrough/"),
    ):
        spec_txt = (spec_dir / fname).read_text(encoding="utf-8")
        _assert_preview_tags_and_canonical(
            spec_txt,
            expected_url=rel_url,
            expected_image=expected_og_image,
        )


def test_contributor_slug_sanitization_collisions_and_xss_escaping(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    slugs = web_build._contributor_slug_map(["alice", "alice!", "../../etc/passwd", "...", HOSTILE])
    assert len(set(slugs.values())) == 5
    for name, slug in slugs.items():
        assert web_build.SAFE_SLUG_RE.fullmatch(slug), f"unsafe slug {slug!r} for {name!r}"
        assert "/" not in slug and ".." not in slug and "<" not in slug

    papers_root = tmp_path / "papers_xss"
    e1 = _write_v02_entry(papers_root, "PMC0000921", 2, contributor=HOSTILE, title=HOSTILE)
    e2 = _write_v02_entry(papers_root, "PMC0000922", 1, contributor="../../etc/passwd", title="FAKE safe title")
    assert validate_entry(e1, reg=reg) == []
    assert validate_entry(e2, reg=reg) == []

    exp_dir = tmp_path / "export_xss"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    site_dir = tmp_path / "dist_xss"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)

    contrib_dirs = sorted(p.name for p in (site_dir / "contributors").iterdir() if p.is_dir())
    assert len(contrib_dirs) == 2
    for dname in contrib_dirs:
        assert web_build.SAFE_SLUG_RE.fullmatch(dname)
        page_txt = (site_dir / "contributors" / dname / "index.html").read_text(encoding="utf-8")
        assert "<script>alert(2)</script>" not in page_txt
        assert "<img src=x" not in page_txt
        assert 'onerror="alert(1)"' not in page_txt
        assert "noindex" not in page_txt.lower()
        assert '<meta name="robots"' not in page_txt.lower()
        assert f'<link rel="canonical" href="https://agents4bio.com/contributors/{dname}/" />' in page_txt

    hostile_slug = web_build._contributor_slug_map([HOSTILE, "../../etc/passwd"])[HOSTILE]
    hostile_page = (site_dir / "contributors" / hostile_slug / "index.html").read_text(encoding="utf-8")
    assert web_build.e(HOSTILE) in hostile_page


def test_contributors_json_validation_refuses_tampering_and_optional_fallback(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000931", 2, contributor="fake_carol")
    assert validate_entry(e1, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    base_contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))

    # Unsafe entry_rel rejected
    bad_rel = copy.deepcopy(base_contribs)
    bad_rel["contributors"][0]["entries"][0]["entry_rel"] = "papers/../secret"
    exp_bad = tmp_path / "exp_bad_rel"
    shutil.copytree(exp_dir, exp_bad)
    (exp_bad / "contributors.json").write_text(json.dumps(bad_rel, indent=1), encoding="utf-8")
    with pytest.raises(ValueError, match="unsafe entry_rel"):
        web_build.build_first_slice(exp_bad, tmp_path / "out_bad_rel", repo_root=REPO_ROOT)

    # demo_seed rejected
    bad_demo = copy.deepcopy(base_contribs)
    bad_demo["contributors"][0]["contributor"] = "demo_seed"
    exp_demo = tmp_path / "exp_demo"
    shutil.copytree(exp_dir, exp_demo)
    (exp_demo / "contributors.json").write_text(json.dumps(bad_demo, indent=1), encoding="utf-8")
    with pytest.raises(ValueError, match="demo contributor"):
        web_build.build_first_slice(exp_demo, tmp_path / "out_demo", repo_root=REPO_ROOT)

    # Path traversal in index.json contributors field rejected
    exp_trav = tmp_path / "exp_trav"
    shutil.copytree(exp_dir, exp_trav)
    idx_trav = json.loads((exp_trav / "index.json").read_text(encoding="utf-8"))
    idx_trav["contributors"] = "../contributors.json"
    (exp_trav / "index.json").write_text(json.dumps(idx_trav, indent=1), encoding="utf-8")
    with pytest.raises(ValueError, match="not a safe plain .json filename"):
        web_build.build_first_slice(exp_trav, tmp_path / "out_trav", repo_root=REPO_ROOT)

    # Export without contributors.json still builds contributor page cleanly from points.json
    exp_no_c = tmp_path / "exp_no_c"
    shutil.copytree(exp_dir, exp_no_c)
    (exp_no_c / "contributors.json").unlink()
    idx_no_c = json.loads((exp_no_c / "index.json").read_text(encoding="utf-8"))
    del idx_no_c["contributors"]
    (exp_no_c / "index.json").write_text(json.dumps(idx_no_c, indent=1), encoding="utf-8")
    out_no_c = tmp_path / "out_no_c"
    web_build.build_first_slice(exp_no_c, out_no_c, repo_root=REPO_ROOT)
    carol_page = (out_no_c / "contributors" / "fake_carol" / "index.html").read_text(encoding="utf-8")
    assert "Submitted papers not available" in carol_page


def test_css_has_zero_hardcoded_hex_and_mobile_tap_targets() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)
    mobile_tail = site_css.split("@media (max-width: 640px)", 1)[1]
    assert ".share-bar" in mobile_tail
    assert "min-height: 44px;" in mobile_tail
