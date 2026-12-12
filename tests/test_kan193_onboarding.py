"""KAN-193: onboarding improvements from the Codex test + batch / spare-quota loop prompt toggle."""

from __future__ import annotations

import html
import json
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import cli, paper_search  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
SEED_CLAIM_FILE = REPO_ROOT / "papers" / "PMC9396" / "PMC9396789" / "claims.yaml"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_site(tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry) -> tuple[Path, Path]:
    _, _, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "kan193_site", views_dir, synth_reg, site_url="https://example.org",
    )
    return site_dir, spec_dir


def test_environment_requirement_and_join_md_fallback(built_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_site
    home = (site_dir / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    home_spec = (spec_dir / "home.html").read_text(encoding="utf-8")
    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")

    env_line = "Requires a coding agent with terminal access, signed-in GitHub access, and network access to Europe PMC."
    for html_txt in (home, home_spec):
        assert 'class="join-env-note"' not in html_txt
        assert env_line not in html_txt
        assert "Copied prompt names" not in html_txt

    for html_txt in (home, join_html, home_spec):
        assert 'data-copy-text="Read https://example.org/join.txt and follow it."' in html_txt
        assert 'data-copy-prompt="Read https://example.org/join.txt and follow it."' in html_txt
        assert "(or docs/JOIN.md if that URL cannot be fetched)" not in html_txt

    # KAN-219: Join page removes the visible docs/JOIN.md fallback note while keeping the copied prompt unchanged
    assert "Copied prompt names" not in join_html
    assert (site_dir / "join.txt").read_text(encoding="utf-8") == join_md
    assert "coding agent with terminal access, a GitHub account, network access to Europe PMC" in join_md


def test_batch_spare_quota_toggle_and_no_js_fallback(built_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_site
    home = (site_dir / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    home_spec = (spec_dir / "home.html").read_text(encoding="utf-8")
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")

    # Both Home and dedicated Join page use a single copy box without the mode toggle or duplicate batch box;
    # docs/JOIN.md (and join.txt) still documents batch mode and spare-quota loops.
    for html_txt in (home, home_spec, join_html):
        assert 'role="tablist" aria-label="Agent prompt mode"' not in html_txt
        assert "data-join-mode=" not in html_txt
        assert "data-copy-batch=" not in html_txt
        assert "Multiple papers" not in html_txt
        assert "Contribute 1 paper" not in html_txt
        assert "to add 1 paper, a batch, or set up a recurring run." in html_txt
        assert 'class="join-env-note"' not in html_txt
        assert 'class="join-batch-fallback"' not in html_txt
        assert "https://example.org/join.txt" in html_txt

    for html_txt in (home, home_spec):
        assert "Batch / spare quota" not in html_txt

    assert "1 paper" in join_html
    assert "docs/JOIN.md" in join_html
    for expected in ("run a batch", "recurring checks", "time budget", "usage-limit target", "https://example.org/join.txt"):
        assert expected in join_html

    assert "data-join-widget" in app_js
    assert "data-join-mode" in app_js
    assert "data-copy-prompt" in app_js
    assert "innerHTML" not in app_js
    assert "Batch mode (spare quota)" in join_md


def test_starter_priority_set_and_first_timer_queue_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sets = paper_search.load_sets()
    assert "starter" in sets
    assert set(sets["starter"]) == {"query", "description"}

    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    calls: list[str] = []

    def fake_get(url: str) -> bytes:
        calls.append(url)
        return json.dumps({"hitCount": 0, "resultList": {"result": []}}).encode("utf-8")

    monkeypatch.setattr(paper_search.catalogue, "http_get", fake_get)
    rc = cli.main(["find-papers", "--set", "starter", "--offline", "--papers-root", str(papers_root)])
    assert rc == 0
    assert len(calls) == 1
    out = capsys.readouterr().out
    assert "0 open papers shown" in out

    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "a4b find-papers --set starter" in join_md
    assert "focused perturbation papers" in join_md


def test_worked_example_from_cc_by_seed_and_check_caveat(built_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_site
    home = (site_dir / "index.html").read_text(encoding="utf-8")
    wt_html = (site_dir / "walkthrough" / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    home_spec = (spec_dir / "home.html").read_text(encoding="utf-8")
    wt_spec = (spec_dir / "walkthrough.html").read_text(encoding="utf-8")
    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")

    quote = (
        "Based on the treatment policy estimand, the estimated mean (s.e.) change in body weight from "
        "baseline to week 104 was \u201315.2% (0.9) with semaglutide and \u20132.6% (1.1) with placebo "
        "(co-primary endpoint; estimated treatment difference (ETD) \u201312.6 percentage points, "
        "95% confidence interval (CI) \u201315.3 to \u20139.8, P < 0.0001)."
    )

    for html_txt in (wt_html, wt_spec):
        plain_txt = html.unescape(html_txt)
        assert 'id="worked-example"' in html_txt
        assert "PMC9556320.c01" in html_txt
        assert "CHEBI:167574" in html_txt
        assert "CHEBI:190448" not in html_txt
        assert "EFO:0004338" not in html_txt
        assert "0.0001" in html_txt
        assert quote in plain_txt
        assert "RESULT: passed" in html_txt
        assert "verifies format, identifiers, article identity, and quoted text" in html_txt
        assert "whether the claim faithfully represents the result" in html_txt

    # Full claim fields are present on Walkthrough while Home and Join omit the worked-example card
    assert "claim_type: quantitative_result" in wt_html
    assert "backed_by: [PMC9556320.e01]" in wt_html
    assert "rests_on: both" in wt_html
    assert "worked-example-yaml" not in home
    assert "worked-example-yaml" not in join_html
    for non_wt_html in (home, home_spec, join_html):
        assert 'id="worked-example"' not in non_wt_html
        assert '<pre class="worked-example-yaml"' not in non_wt_html
    assert "verifies format, identifiers, article identity, and" in join_md
    assert "whether the claim faithfully represents the result" in join_md
