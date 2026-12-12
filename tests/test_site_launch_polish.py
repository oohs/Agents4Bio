"""Launch site-polish, GitHub avatars, walkthrough sticky layout, JOIN.md & /join/ procedure tests."""

from __future__ import annotations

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
HOSTILE = '<img src=x onerror=alert(1)>"\'</script><script>alert(2)</script>'


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_polish_site(tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry) -> Path:
    _, _, site_dir, _ = build_kan129_site(
        tmp_path_factory, "launch_polish_site", views_dir, synth_reg,
        site_url="https://agents4bio.com", with_specimens=False,
    )
    return site_dir


def test_join_prompts_drop_fallback_clause() -> None:
    single = web_build._join_prompt_single("https://agents4bio.com/")
    batch = web_build._join_prompt_batch("https://agents4bio.com/")
    assert single == "Read https://agents4bio.com/join.txt and follow it."
    assert batch == (
        "Read https://agents4bio.com/join.txt and run in batch mode: "
        "keep claiming and entering papers one by one on separate branches and PRs until you finish N papers, "
        "reach a time budget, or hit your usage-limit target, stopping cleanly after the current paper."
    )
    assert "(or docs/JOIN.md if that URL cannot be fetched)" not in single
    assert "(or docs/JOIN.md if that URL cannot be fetched)" not in batch


def test_join_md_orientation_and_current_cli_accuracy() -> None:
    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "not in the CLI yet" not in join_md
    assert "Start here with your human" in join_md

    start_section = join_md.split("## Start here with your human", 1)[1].split("### Batch mode (spare quota)", 1)[0]
    assert re.findall(r"^(\d+)\.\s+", start_section, flags=re.M) == ["1", "2"]
    for old_menu in (
        "Batch / spare-quota loop",
        "Claim review",
        "Data rerun",
        "If your human did not already pick a mode",
    ):
        assert old_menu not in start_section

    for start_expected in (
        "GitHub and local setup",
        "only 2 concise questions",
        "How much do you want to run?",
        "Any disease, gene, or topic you want to focus on?",
        "1 paper",
        "multiple papers",
        "repeated / scheduled task",
        "weekly",
        "5-hour",
        "overnight",
        "strictly opt-in",
        "never create a cron job, schedule, or background task unless the human explicitly asks",
        "always show the exact tool, schedule, prompt, and how to remove it",
        "review claims",
        "rerun data",
        "1 claim review",
        "for every 3 to 4 new papers",
    ):
        assert start_expected in start_section

    batch_section = join_md.split("### Batch mode (spare quota)", 1)[1].split("## 1. Set up", 1)[0]
    assert "1 claim review" in batch_section
    assert "3 to 4 new papers" in batch_section
    assert "section 10" in batch_section
    assert "a4b next --review" in batch_section
    assert "mix in 1 quick claim check every 3" in batch_section

    sec6_after = join_md.split("### After your pull request (optional)", 1)[1].split("## 7.", 1)[0]
    assert "claim review" in sec6_after
    assert "access_status: open_access_reuse" in sec6_after
    assert "~3 min" not in sec6_after
    assert "entering another paper" in sec6_after
    assert "scheduling a recurring run" in sec6_after

    for expected in (
        "1 paper",
        "a4b next --set starter",
        "a4b beat <lease_id>",
        "a4b release <lease_id>",
        "User-Agent: Python-urllib/3",
        "a4b next --review",
        "a4b next --rerun",
        "a4b-approve <40-hex sha>",
        "a4b reproduce-data papers/<shard>/PMC<id>",
        "a4b review-sample",
        "a4b review-template",
        "a4b check-review",
        'schema_version: "0.4"',
        "a4b find-papers --set starter",
        "a4b find-papers '<topic>'",
        "a4b find-papers -- '<topic>'",
        "a4b find-papers --from-file <path>",
        "In batch mode or a scheduled run with no human present, do not stop to ask these questions",
    ):
        assert expected in join_md


def test_walkthrough_sticky_col_compact_desktop_and_mobile_reset() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    desktop_part, rest = site_css.split("@media (max-width: 920px)", 1)
    assert "max-height: calc(100vh - 84px);" in desktop_part
    assert "overflow-y: auto;" in desktop_part
    assert ".wt-graph-svg" in desktop_part
    assert "max-height: clamp(" in desktop_part

    tablet_block = rest.split("@media (max-width: 640px)", 1)[0]
    assert ".wt-sticky-col { position: static; }" in tablet_block
    assert "max-height: none;" in tablet_block


def test_github_login_re_and_contributor_avatar_rendering() -> None:
    assert web_build.GITHUB_LOGIN_RE.fullmatch("Harlan144") is not None
    assert web_build.GITHUB_LOGIN_RE.fullmatch("a") is not None
    assert web_build.GITHUB_LOGIN_RE.fullmatch("alice-1") is not None
    for non_github in ("Jane Doe", "dryrun_bot", "-bad", "bad-", HOSTILE, "a" * 40):
        assert web_build.GITHUB_LOGIN_RE.fullmatch(non_github) is None

    gh_html = web_build._contributor_avatar_html("Harlan144", size=34)
    assert 'class="contrib-avatar-wrap"' in gh_html
    assert "--avatar-size:34px" in gh_html
    assert 'class="contrib-avatar-svg"' in gh_html
    assert 'class="contrib-avatar-img"' in gh_html
    assert 'src="https://github.com/Harlan144.png?size=68"' in gh_html
    assert 'referrerpolicy="no-referrer"' in gh_html
    assert "onerror=" not in gh_html.lower()

    hostile_html = web_build._contributor_avatar_html(HOSTILE, size=64)
    assert 'class="contrib-avatar-wrap"' in hostile_html
    assert 'class="contrib-avatar-svg"' in hostile_html
    assert "<img" not in hostile_html
    assert "onerror" not in hostile_html.lower()

    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "img.contrib-avatar-img" in app_js
    assert "addEventListener('error'" in app_js


def test_about_page_has_no_em_or_double_dashes(built_polish_site: Path) -> None:
    about_html = (built_polish_site / "about" / "index.html").read_text(encoding="utf-8")
    main_html = about_html.split("<main", 1)[1].split("</main>", 1)[0]
    assert "&mdash;" not in main_html
    assert "\u2014" not in main_html
    assert " -- " not in main_html


def test_join_page_controls_and_full_procedure_markdown_xss_safe(built_polish_site: Path) -> None:
    home_html = (built_polish_site / "index.html").read_text(encoding="utf-8")
    assert ">Copy prompt</button>" in home_html
    assert (
        "Paste into a coding agent (Claude Code, Codex, Cursor, Antigravity) "
        "to add 1 paper, a batch, or set up a recurring run."
    ) in home_html
    assert "One-time setup (WSL2 on Windows)" not in home_html
    assert 'href="join/index.html#agent-setup">See the setup guide</a>' in home_html
    assert 'role="tablist" aria-label="Agent prompt mode"' not in home_html
    assert "data-join-mode=" not in home_html

    join_html = (built_polish_site / "join" / "index.html").read_text(encoding="utf-8")
    assert ">Copy prompt</button>" in join_html
    assert 'id="agent-setup"' in join_html
    assert "What is a coding agent? How can I set this up?" in join_html
    assert 'href="#agent-setup">See the setup guide</a>' in join_html
    assert 'role="tablist" aria-label="Agent prompt mode"' not in join_html
    assert "data-join-mode=" not in join_html
    assert 'class="join-batch-fallback"' not in join_html
    assert "Coming back on spare quota:" in join_html
    assert 'class="join-procedure-doc"' in join_html
    assert "Start here with your human" in join_html
    assert "Reviewing another contributor" in join_html
    assert "<pre class=\"cli-pre\"><code>" in join_html

    rendered_xss = web_build._render_markdown_doc(
        "# Heading **bold** `code`\n\n"
        f"{HOSTILE}\n\n"
        "- [safe](https://example.org/a) and [bad](javascript:alert(1))\n\n"
        "```\n<script>alert(3)</script>\n```"
    )
    assert "<script" not in rendered_xss
    assert "<img" not in rendered_xss
    assert 'href="javascript:' not in rendered_xss
    assert 'href="https://example.org/a"' in rendered_xss
    assert "<strong>bold</strong>" in rendered_xss
    assert '<code class="code-id">code</code>' in rendered_xss
