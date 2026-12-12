"""Tests for site favicon + header brand SVG mark, tagline removal, and clean user-facing copy."""

from __future__ import annotations

import base64
from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_outputs(
    tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry,
) -> tuple[Path, Path, Path]:
    _, exp_dir, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "site_icon_copy", views_dir, synth_reg, site_url="https://example.org",
    )
    return exp_dir, site_dir, spec_dir


def test_favicon_and_header_brand_svg_render_in_multipage_and_specimens(
    built_outputs: tuple[Path, Path, Path],
) -> None:
    _, site_dir, spec_dir = built_outputs
    favicon_src = REPO_ROOT / "web" / "assets" / "favicon.svg"
    assert favicon_src.is_file()
    favicon_bytes = favicon_src.read_bytes()
    assert (site_dir / "assets" / "favicon.svg").read_bytes() == favicon_bytes

    multipage_rels = (
        ("index.html", "assets/favicon.svg"),
        ("papers/index.html", "../assets/favicon.svg"),
        ("map/index.html", "../assets/favicon.svg"),
        ("walkthrough/index.html", "../assets/favicon.svg"),
        ("desk/index.html", "../assets/favicon.svg"),
        ("points/index.html", "../assets/favicon.svg"),
        ("join/index.html", "../assets/favicon.svg"),
    )
    for rel, expected_href in multipage_rels:
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert f'<link rel="icon" type="image/svg+xml" href="{expected_href}" />' in html_txt
        assert '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">' in html_txt
        assert "#34D399" in html_txt
        assert "#FF7A59" in html_txt
        assert '<span class="brand-wordmark">Agents for Biology</span>' in html_txt
        assert "brand-tag" not in html_txt

    for fname in ("home.html", "claims_map.html", "walkthrough.html"):
        html_txt = (spec_dir / fname).read_text(encoding="utf-8")
        m = re.search(r'<link rel="icon" type="image/svg\+xml" href="data:image/svg\+xml;base64,([^"]+)" />', html_txt)
        assert m is not None, f"missing data-URI SVG favicon in {fname}"
        assert base64.b64decode(m.group(1)) == favicon_bytes
        assert '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">' in html_txt
        assert "#34D399" in html_txt
        assert "#FF7A59" in html_txt
        assert '<span class="brand-wordmark">Agents for Biology</span>' in html_txt
        assert "brand-tag" not in html_txt


def test_tagline_and_internal_format_jargon_removed_while_join_md_untouched(
    built_outputs: tuple[Path, Path, Path],
) -> None:
    _, site_dir, spec_dir = built_outputs
    jargon_re = re.compile(
        r"(format\s+0\.[12]|version\s+0\.[12]|\bv0\.[12]\b|biology,\s*revisited|seed\s+entry)",
        re.IGNORECASE,
    )
    visible_seed_re = re.compile(r"\bseed\b", re.IGNORECASE)

    pages = [
        site_dir / "index.html",
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        site_dir / "walkthrough" / "index.html",
        site_dir / "about" / "index.html",
        site_dir / "desk" / "index.html",
        site_dir / "points" / "index.html",
        site_dir / "join" / "index.html",
        spec_dir / "home.html",
        spec_dir / "claims_map.html",
        spec_dir / "walkthrough.html",
    ]
    prelaunch_re = re.compile(r"(friends\s+test|from\s+alpha|during\s+the\s+friends\s+test)", re.IGNORECASE)
    for page in pages:
        txt = page.read_text(encoding="utf-8")
        match = jargon_re.search(txt)
        assert match is None, f"unexpected jargon/tagline {match.group(0)!r} in {page}"
        prelaunch_match = prelaunch_re.search(txt)
        assert prelaunch_match is None, f"unexpected pre-launch copy {prelaunch_match.group(0)!r} in {page}"
        visible_txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", txt, flags=re.S)
        seed_match = visible_seed_re.search(visible_txt)
        assert seed_match is None, f"unexpected visitor-facing {seed_match.group(0)!r} in {page}"

    join_txt = (site_dir / "join.txt").read_text(encoding="utf-8")
    assert join_txt == (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert 'schema_version: "0.4"' in join_txt


def test_missing_favicon_fails_loudly(tmp_path: Path) -> None:
    empty_assets = tmp_path / "assets"
    empty_assets.mkdir()
    with pytest.raises(FileNotFoundError, match="favicon.svg"):
        web_build._load_favicon_assets(empty_assets)


def test_about_registry_counts_fail_loudly_when_missing_or_malformed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="registry_v1_sources.yaml"):
        web_build._load_registry_about_counts(tmp_path)

    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    manifest = reg_dir / "registry_v1_sources.yaml"
    manifest.write_text("sources: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sources"):
        web_build._load_registry_about_counts(tmp_path)
