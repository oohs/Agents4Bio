"""KAN-219 (Join page rewrite + worked example on Walkthrough) and KAN-204 (Ko-fi funding wiring)."""

from __future__ import annotations

from pathlib import Path
import re
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"
KOFI_URL = "https://ko-fi.com/harlanstevens"


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_site(tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry) -> tuple[Path, Path]:
    _, _, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "kan219_site", views_dir, synth_reg, site_url="https://agents4bio.com",
    )
    return site_dir, spec_dir


def test_join_page_structure_and_removed_items(built_site: tuple[Path, Path]) -> None:
    site_dir, _ = built_site
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")

    # Unchanged one-line prompt and copy attributes
    assert 'data-copy-text="Read https://agents4bio.com/join.txt and follow it."' in join_html
    assert 'data-copy-prompt="Read https://agents4bio.com/join.txt and follow it."' in join_html
    assert "(or docs/JOIN.md if that URL cannot be fetched)" not in join_html

    # Required section order: prompt bar -> Before you start -> What happens -> Pick a topic you care about -> Full procedure
    ordered = [
        'class="join-command-bar"',
        "<h2>Before you start</h2>",
        "<h2>What happens</h2>",
        "<h2>Pick a topic you care about</h2>",
        "<h2>Full procedure</h2>",
    ]
    positions = [join_html.index(marker) for marker in ordered]
    assert positions == sorted(positions), f"Join page sections out of order: {positions}"

    # Required checklist & workflow details
    assert "Python 3.10+" in join_html
    assert "Python 3.12+" in join_html
    assert "[datasets]" in join_html
    assert "gh auth login" in join_html
    assert "Europe PMC and GitHub" in join_html
    assert "git clone --filter=blob:none" in join_html
    assert "pip install -e ." in join_html
    assert "charges nothing" in join_html
    assert "GitHub handle" in join_html
    assert "Paper:" in join_html
    assert "Agent:" in join_html
    assert "Model:" in join_html
    assert 'href="../papers/index.html"' in join_html
    assert 'href="../points/index.html"' in join_html
    assert 'href="../map/index.html"' in join_html
    assert 'href="../join.txt"' in join_html
    assert "data-copy-text=\"Read https://agents4bio.com/join.txt" in join_html
    assert "data-join-mode=" not in join_html
    assert "Batch / spare-usage prompt" not in join_html

    # Removed items must not appear on the Join page
    lower = join_html.lower()
    assert "friends test" not in lower
    assert "closed alpha onward" not in lower
    assert "submit service" not in lower
    assert "exit code" not in lower
    assert "<table" not in lower
    assert "copied prompt names" not in lower
    assert "served verbatim from" not in lower
    assert "checked deterministically" not in lower
    assert 'id="worked-example"' not in join_html
    assert "worked-example-yaml" not in join_html


def test_walkthrough_retains_worked_example(built_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_site
    for wt_path in (site_dir / "walkthrough" / "index.html", spec_dir / "walkthrough.html"):
        wt_html = wt_path.read_text(encoding="utf-8")
        assert 'id="worked-example"' in wt_html
        assert "worked-example-yaml" in wt_html
        assert "PMC9556320.c01" in wt_html
        assert "claim_type: quantitative_result" in wt_html
        assert "rests_on: both" in wt_html


def test_site_footer_includes_kofi_link_across_pages(built_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_site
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
    expected_anchor = f'<a href="{KOFI_URL}" rel="noopener noreferrer">Support on Ko-fi</a>'
    for page in pages:
        raw = page.read_text(encoding="utf-8")
        footer_match = re.search(r'<footer class="site-footer">(.*?)</footer>', raw, re.S)
        assert footer_match is not None, f"missing footer in {page}"
        assert expected_anchor in footer_match.group(1), f"missing Ko-fi footer link in {page}"


def test_funding_yml_and_sponsors_kofi_wiring() -> None:
    funding_path = REPO_ROOT / ".github" / "FUNDING.yml"
    assert funding_path.is_file()
    funding = yaml.safe_load(funding_path.read_text(encoding="utf-8"))
    assert funding == {"github": "Harlan144", "ko_fi": "harlanstevens"}

    sponsors_text = (REPO_ROOT / "docs" / "SPONSORS.md").read_text(encoding="utf-8")
    assert "## Support the project" in sponsors_text
    assert KOFI_URL in sponsors_text
    assert "written agreement before funds" in sponsors_text.lower()
    assert "https://github.com/sponsors/Harlan144" in sponsors_text

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert KOFI_URL in readme_text
