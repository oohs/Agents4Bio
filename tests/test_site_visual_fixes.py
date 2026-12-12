"""Site visual pass fixes: focal graph, phone header, Diseases table, zero-count hiding, variant rows, ticker."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
from test_kan213_papers_list_capped_map import (  # noqa: E402
    _make_synthetic_claims_map,
    _write_v02_entry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
SITE_CSS = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
APP_JS = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def export_dir(tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry) -> Path:
    base = tmp_path_factory.mktemp("visual_fixes")
    papers_root = base / "papers"
    _write_v02_entry(papers_root, "PMC0000961", 2, contributor="fake_alice")
    out = base / "export"
    export_site_data([SYNTH_DISEASE], papers_root, views_dir, out, reg=synth_reg)
    return out


def _build(tmp_path: Path, export_dir: Path, name: str, cm: dict | None) -> Path:
    cm_path = None
    if cm is not None:
        cm_path = tmp_path / f"{name}_cm.json"
        cm_path.write_text(json.dumps(cm), encoding="utf-8")
    site = tmp_path / name
    web_build.build_first_slice(export_dir, site, repo_root=REPO_ROOT, claims_map_override=cm_path)
    return site


def _page(site: Path, rel: str) -> str:
    return (site / rel).read_text(encoding="utf-8")


def test_display_licence_normalises_spelling_without_touching_other_values() -> None:
    for raw in ("CC-BY-4.0", "CC BY 4.0", "cc-by-4.0", "CC_BY_4.0"):
        assert web_build._display_licence(raw) == "CC BY 4.0"
    assert web_build._display_licence("CC-BY-NC-SA-4.0") == "CC BY-NC-SA 4.0"
    assert web_build._display_licence("CC0-1.0") == "CC0-1.0"
    assert web_build._display_licence("Custom <x>") == "Custom <x>"
    assert web_build._display_licence("cc by") == "CC BY"
    assert web_build._display_licence("CC-BY") == "CC BY"
    assert web_build._display_licence("CC BY 3.0 (http://creativecommons.org/licenses/by/3.0/)") == "CC BY 3.0"
    assert (
        web_build._display_licence("cc by (Creative Commons Attribution License, http://creativecommons.org/licenses/by/4.0/)")
        == "CC BY 4.0"
    )
    assert web_build._display_licence("CC BY 4.0 (Creative Commons Attribution 4.0 International License)") == "CC BY 4.0"


def _hub_cm() -> dict:
    """A hub with many leaves plus a lone linked pair that never joins the hub's component."""
    return _make_synthetic_claims_map(n_edges=0, n_single=30)


def test_focal_nodes_all_have_a_drawn_link_and_stay_within_limit() -> None:
    cm = _hub_cm()
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    # Isolated high-count nodes with no link must never be picked
    for i in range(5):
        nodes_by_id[f"n:lonely{i}"] = {
            "id": f"n:lonely{i}", "label": f"Lonely{i}", "n_papers": 99, "n_claims": 999, "has_registry_id": True,
        }
    cm["nodes"] = list(nodes_by_id.values())
    chosen = web_build._select_focal_nodes(cm["links"], nodes_by_id)
    assert 2 <= len(chosen) <= 18
    assert len(set(chosen)) == len(chosen)
    assert not any(c.startswith("n:lonely") for c in chosen)
    linked = {end for lk in cm["links"] if lk["source"] in chosen and lk["target"] in chosen for end in (lk["source"], lk["target"])}
    assert set(chosen) <= linked

    svg = web_build._render_claims_map_focal_svg(cm, nodes_by_id, links=cm["links"])
    assert svg.count('class="cmap-node-group"') == len(chosen)
    assert svg.count("<line ") >= len(chosen) - 1
    assert 'class="claims-graph-scroll"' in svg
    assert "Edge: 2+ independent papers" not in svg


def test_focal_labels_are_wrapped_and_carry_full_title() -> None:
    long_label = "classic familial adenomatous polyposis and more"
    cm = _hub_cm()
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    nodes_by_id["n:single_0000"]["label"] = long_label
    svg = web_build._render_claims_map_focal_svg(cm, nodes_by_id, links=cm["links"])
    assert f"<title>{long_label}</title>" in svg
    assert 'data-cmap-node-label="' + long_label + '"' in svg
    assert "<tspan" in svg
    assert web_build._wrap_focal_label(long_label) == ["classic familial", "adenomatous polyposis a..."]
    assert len(web_build._wrap_focal_label("x" * 80)) == 1


def test_focal_label_text_is_escaped() -> None:
    cm = _hub_cm()
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    nodes_by_id["n:single_0000"]["label"] = "<script>alert(1)</script>"
    svg = web_build._render_claims_map_focal_svg(cm, nodes_by_id, links=cm["links"])
    assert "<script>" not in svg
    assert "&lt;script&gt;" in svg


def test_zero_multi_paper_edges_are_hidden_everywhere_and_return_when_positive(
    tmp_path: Path, export_dir: Path
) -> None:
    zero = _build(tmp_path, export_dir, "zero", _make_synthetic_claims_map(n_edges=0, n_single=6))
    home0 = _page(zero, "index.html")
    map0 = _page(zero, "map/index.html")
    assert "multi-paper" not in home0
    assert "multi-paper" not in map0.split("</header>", 1)[1].split("map-preview-banner", 1)[0]
    assert "Multi-paper edges (2+" not in map0
    assert 'data-cmap-tab="edge"' not in map0
    assert "Edges: 2+ papers" not in map0
    assert 'data-cmap-tab="claim"' in map0
    assert "6 single-paper claims)." in map0

    some = _build(tmp_path, export_dir, "some", _make_synthetic_claims_map(n_edges=3, n_single=6))
    home3 = _page(some, "index.html")
    map3 = _page(some, "map/index.html")
    assert "(3 multi-paper edges)" in home3
    assert "3 multi-paper edges" in home3.split("Explore live data", 1)[1]
    assert "3 multi-paper edges, 6 single-paper claims)." in map3
    assert "Multi-paper edges (2+ independent papers)" in map3
    assert 'data-cmap-tab="edge"' in map3
    assert "Edges: 2+ papers (3)" in map3
    assert "Edge: 2+ independent papers" in map3


def test_home_has_general_entity_stat_and_no_tuberous_sclerosis_wording(tmp_path: Path, export_dir: Path) -> None:
    cm = _make_synthetic_claims_map(n_edges=0, n_single=6)
    site = _build(tmp_path, export_dir, "entities", cm)
    home = _page(site, "index.html")
    assert "Open-core gene links on" not in home
    assert f'>{cm["counts"]["nodes"]:,}</a></div>' in home
    assert "Distinct entities on the" in home
    assert "tuberous" not in home.lower()


def test_diseases_page_leads_with_papers_and_uses_short_cells(tmp_path: Path, export_dir: Path) -> None:
    site = _build(tmp_path, export_dir, "desk", None)
    desk = _page(site, "desk/index.html")
    assert desk.index("Papers so far") < desk.index("Exported disease coverage")
    assert "Pending" in desk
    assert "<th>Check verdict</th>" in desk
    assert '<span class="muted">Not available yet</span>' not in desk
    body = desk.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    assert ">CC-BY-4.0<" not in body
    assert 'title="CC-BY-4.0">CC BY 4.0</td>' in body
    assert 'class="claims-cell"' in desk


def test_phone_header_has_accessible_menu_button_and_compact_join(tmp_path: Path, export_dir: Path) -> None:
    site = _build(tmp_path, export_dir, "hdr", None)
    for rel in ("index.html", "map/index.html", "join/index.html", "walkthrough/index.html"):
        html = _page(site, rel)
        header = html.split("<header", 1)[1].split("</header>", 1)[0]
        assert re.search(r'<button type="button" class="nav-menu-toggle"[^>]*aria-expanded="false"[^>]*aria-controls="primary-nav"', header)
        assert 'id="primary-nav"' in header
        assert 'class="nav-join-compact"' in header
        assert "data-theme-toggle" not in header
        assert "data-theme-toggle" in html.split('<footer class="site-footer">', 1)[1]
    assert "data-nav-menu-toggle" in APP_JS
    assert "aria-expanded" in APP_JS
    assert "'nav-js'" in APP_JS
    assert "innerHTML" not in APP_JS
    assert ".site-header.nav-js:not(.nav-open) .nav-bar { display: none; }" in SITE_CSS


def test_phone_menu_does_not_contain_theme_toggle() -> None:
    menu_rule = SITE_CSS.split("Phone header: one row", 1)[1]
    assert "theme" not in menu_rule


def test_map_rows_that_share_ends_show_what_sets_them_apart(tmp_path: Path, export_dir: Path) -> None:
    cm = _make_synthetic_claims_map(n_edges=0, n_single=3)
    nodes_by_id = {n["id"]: n for n in cm["nodes"]}
    base = copy.deepcopy(cm["links"][0])
    twin = copy.deepcopy(base)
    for lk, cell_line in ((base, "HEK293"), (twin, None)):
        lk["context"] = {"cell_line": cell_line, "taxon": "NCBITaxon:9606"}
        lk["key"] = json.dumps(["binds", ['{"node": "a"}', '{"node": "b"}'], "{}", None, []])
    twin["key"] = json.dumps(["binds", ['{"node": "a"}', '{"node": "b"}'], "{}", {"type": "two_group", "comparator": {"label": "ctrl"}}, []])
    cm["links"] = [base, twin] + cm["links"][1:]
    cm["counts"]["links"] = len(cm["links"])
    cm["counts"]["claim"] = len(cm["links"])
    assert base["source"] == twin["source"] and base["target"] == twin["target"]
    note_a = web_build._link_variant_note(base)
    note_b = web_build._link_variant_note(twin)
    assert "cell line: HEK293" in note_a
    assert "vs. ctrl" in note_b
    assert note_a != note_b

    site = _build(tmp_path, export_dir, "variants", cm)
    map_html = _page(site, "map/index.html")
    assert map_html.count('class="claim-link-variant muted"') == 2
    assert "cell line: HEK293" in map_html


def test_ticker_removes_repeats_and_does_not_loop_a_single_entry() -> None:
    assert "function interleaveStripItems" in APP_JS
    assert "if (items.length < 2) return;" in APP_JS
    assert "track.scrollWidth <= viewport.clientWidth" in APP_JS
    assert "padding-right: var(--s-4);" in SITE_CSS.split(".agent-strip-item {", 1)[1].split("}", 1)[0]
    track_rule = SITE_CSS.split(".agent-strip-track {", 1)[1].split("}", 1)[0]
    assert "gap:" not in track_rule


def test_css_selectors_for_layout_fixes_present() -> None:
    assert ".claims-graph-scroll .claims-focal-svg" in SITE_CSS
    assert "min-width: 720px;" in SITE_CSS
    assert ".metric-value.live-metric-stamp" not in SITE_CSS
    assert "live-metric-stamp" not in SITE_CSS
    assert "max-width: 96ch;" in SITE_CSS
    assert ".wt-step-bar" in SITE_CSS and "flex-wrap: nowrap;" in SITE_CSS
    assert "position: sticky;" in SITE_CSS.split("@media (max-width: 920px) {\n  .wt-sticky-col {", 1)[1].split("}", 1)[0]


def _multi_paper_cm(n_papers: int = 6, leaves: int = 10) -> tuple[list[dict], dict]:
    """One star per paper, disjoint nodes, so a paper's share of the drawn nodes is easy to count."""
    nodes: dict[str, dict] = {}
    links: list[dict] = []
    for p in range(n_papers):
        pid = f"PMC{1000 + p}"
        hub = f"gene:H{p}"
        nodes[hub] = {"id": hub, "label": f"Hub{p}", "n_papers": 1, "n_claims": 50, "has_registry_id": True, "key": f"H{p}"}
        for i in range(leaves):
            leaf = f"gene:L{p}_{i}"
            nodes[leaf] = {"id": leaf, "label": f"Leaf{p}_{i}", "n_papers": 1, "n_claims": 1, "has_registry_id": True, "key": f"L{p}_{i}"}
            links.append({
                "key": f"k{p}_{i}", "source": hub, "target": leaf, "status": "claim", "directed": True,
                "n_papers": 1, "n_claims": 10 + p, "papers": [{"paper_id": pid}],
            })
    return links, nodes


def test_focal_overview_spreads_across_papers_and_every_node_has_an_edge() -> None:
    links, nodes = _multi_paper_cm()
    chosen = web_build._select_focal_nodes(links, nodes)
    assert len(chosen) == 18
    share_cap = -(-18 // 3)
    papers_seen = set()
    for p in range(6):
        mine = {lk["source"] for lk in links if lk["papers"][0]["paper_id"] == f"PMC{1000 + p}"} | {
            lk["target"] for lk in links if lk["papers"][0]["paper_id"] == f"PMC{1000 + p}"
        }
        supplied = [c for c in chosen if c in mine]
        assert len(supplied) <= share_cap
        if supplied:
            papers_seen.add(p)
    assert len(papers_seen) >= 4
    linked = {end for lk in links if lk["source"] in chosen and lk["target"] in chosen for end in (lk["source"], lk["target"])}
    assert set(chosen) == linked


def test_focal_nodes_with_the_same_label_get_a_short_disambiguator() -> None:
    nodes = {
        "gene:ENSG1": {"id": "gene:ENSG1", "label": "EREG", "key": "ENSG1"},
        "protein:ENSG1": {"id": "protein:ENSG1", "label": "EREG", "key": "ENSG1"},
        "gene:ENSG2": {"id": "gene:ENSG2", "label": "TSC1", "key": "ENSG2"},
        "PMC1:other:abcd": {"id": "PMC1:other:abcd", "label": "X", "key": "abcd"},
        "PMC1:other:wxyz": {"id": "PMC1:other:wxyz", "label": "X", "key": "wxyz"},
    }
    labels = web_build._focal_display_labels(list(nodes), nodes)
    assert labels["gene:ENSG1"] == "EREG (gene)"
    assert labels["protein:ENSG1"] == "EREG (protein)"
    assert labels["gene:ENSG2"] == "TSC1"
    assert labels["PMC1:other:abcd"] == "X (other abcd)"
    assert labels["PMC1:other:wxyz"] == "X (other wxyz)"


def test_single_paper_stat_card_hidden_while_it_repeats_the_total(tmp_path: Path, export_dir: Path) -> None:
    zero = _page(_build(tmp_path, export_dir, "allsingle", _make_synthetic_claims_map(n_edges=0, n_single=6)), "map/index.html")
    assert "Single-paper claims</div>" not in zero
    some = _page(_build(tmp_path, export_dir, "mixed", _make_synthetic_claims_map(n_edges=2, n_single=6)), "map/index.html")
    assert "Single-paper claims</div>" in some


def test_home_hero_has_no_parenthetical_and_join_uses_single_prompt_bar(tmp_path: Path, export_dir: Path) -> None:
    site = _build(tmp_path, export_dir, "hero", None)
    home = _page(site, "index.html")
    hero = home.split('<p class="hero-sub">', 1)[1].split("</p>", 1)[0]
    assert hero.strip().endswith("an open knowledge map of biology!")
    assert "how to join" not in hero
    assert "data-join-mode" not in home
    assert "Contribute 1 paper" not in home
    assert "Multiple papers" not in home
    join_html = _page(site, "join/index.html")
    assert "data-join-mode" not in join_html
    assert "Contribute 1 paper" not in join_html
    assert "Multiple papers" not in join_html
    assert ">Copy prompt</button>" in join_html


def test_phone_header_row_css_and_320px_fit_rules() -> None:
    phone = SITE_CSS.split("Phone header: one row", 1)[1]
    assert ".brand { order: 1; flex: 1 1 0; min-width: 0; }" in phone
    assert "text-overflow: ellipsis" in phone
    assert "@media (max-width: 420px)" in phone
    assert ".nav-menu-label { display: none; }" in phone
    assert "min-height: 44px;" in phone
    assert ".milestone-ladder { flex-wrap: nowrap;" in phone
    assert ".join-mode-row .seg-tab { flex: 1 1 auto; padding-inline: 6px; white-space: nowrap; }" in phone
    col4 = SITE_CSS.split("#desk-papers-table th:nth-child(4),", 1)[1].split("}", 1)[0]
    assert "white-space: nowrap;" in col4
    assert "overflow-wrap" not in col4
    assert "overflow-wrap: anywhere" not in SITE_CSS.split("#desk-papers-table", 1)[1].split("/* Worked example", 1)[0]


def test_long_licence_is_shortened_with_ellipsis() -> None:
    raw = "Custom institutional licence with unusual long terms of reuse"
    shown = web_build._display_licence(raw)
    assert len(shown) <= 16
    assert shown.endswith("...")
    assert web_build._display_licence("CC BY 4.0") == "CC BY 4.0"


def test_desk_licence_title_keeps_the_full_raw_string(tmp_path: Path, export_dir: Path) -> None:
    desk = _page(_build(tmp_path, export_dir, "deskraw", None), "desk/index.html")
    body = desk.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    assert 'title="CC-BY-4.0">CC BY 4.0</td>' in body


def test_focal_ring_puts_each_cluster_in_consecutive_positions_hub_in_the_middle() -> None:
    clusters = {"a": ["a0", "a1", "a2", "a3", "a4"], "b": ["b0", "b1", "b2", "b3", "b4"], "c": ["c0", "c1", "c2", "c3", "c4"]}
    links = [
        {"source": f"{k}0", "target": m, "status": "claim"} for k, members in clusters.items() for m in members[1:]
    ]
    scrambled = [m for i in range(5) for k in ("c", "a", "b") for m in [clusters[k][(i + 2) % 5]]]
    ring = web_build._order_focal_ring(scrambled, links)
    assert sorted(ring) == sorted(scrambled)
    for k, members in clusters.items():
        idx = sorted(ring.index(m) for m in members)
        assert idx == list(range(idx[0], idx[0] + 5)), (k, idx)
        assert ring[idx[0] + 2] == f"{k}0"
