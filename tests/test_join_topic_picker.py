"""Zero-backend optional topic picker inside the join prompt widget on / and /join/."""

from __future__ import annotations

import html.parser
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE

_NODE_HARNESS_JS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');

const appPath = process.argv[2];
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const src = fs.readFileSync(appPath, 'utf8');

function indexOnce(hay, needle) {
  const i = hay.indexOf(needle);
  if (i < 0 || hay.indexOf(needle, i + 1) >= 0) {
    throw new Error('Marker not found exactly once: ' + needle);
  }
  return i;
}

const block = src.slice(
  indexOnce(src, '  // 3. Copy buttons'),
  indexOnce(src, '  // 4. Slim Horizontal')
);

function matchesSel(el, sel) {
  return sel.split(',').map((s) => s.trim()).some((part) => {
    const m = /^\[([a-z0-9-]+)\]$/.exec(part);
    if (!m) throw new Error('Unsupported selector: ' + sel);
    return el.hasAttribute(m[1]);
  });
}

function runScenario(steps) {
  const touched = [];
  const sinks = [];
  const clip = [];

  function trap(obj, name, label) {
    Object.defineProperty(obj, name, {
      configurable: true,
      get() { touched.push(label); throw new Error('Forbidden access: ' + label); },
      set(_v) { touched.push(label + ' (set)'); throw new Error('Forbidden write: ' + label); },
    });
  }

  class El {
    constructor(attrs, text) {
      this.attrs = Object.assign({}, attrs || {});
      this.listeners = {};
      this._text = text || '';
      this.hidden = Object.prototype.hasOwnProperty.call(this.attrs, 'hidden');
      this.value = '';
      this.children = [];
      this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
    }
    getAttribute(n) { return Object.prototype.hasOwnProperty.call(this.attrs, n) ? this.attrs[n] : null; }
    setAttribute(n, v) { this.attrs[n] = String(v); }
    hasAttribute(n) { return Object.prototype.hasOwnProperty.call(this.attrs, n); }
    removeAttribute(n) { delete this.attrs[n]; }
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
    fire(t) { (this.listeners[t] || []).forEach((f) => f({ type: t, target: this, currentTarget: this, preventDefault() {} })); }
    get textContent() { return this._text; }
    set textContent(v) { this._text = String(v); }
    get innerHTML() { return this._text; }
    set innerHTML(v) { sinks.push('innerHTML'); this._text = String(v); }
    get outerHTML() { return this._text; }
    set outerHTML(_v) { sinks.push('outerHTML'); }
    insertAdjacentHTML() { sinks.push('insertAdjacentHTML'); }
    closest() { return null; }
    focus() {}
    select() {}
    querySelector(sel) { const r = this.querySelectorAll(sel); return r.length ? r[0] : null; }
    querySelectorAll(sel) { return this.children.filter((c) => matchesSel(c, sel)); }
  }

  const tabs = [
    new El({ 'data-join-mode': 'single', 'aria-selected': 'true', role: 'tab' }),
    new El({ 'data-join-mode': 'batch', 'aria-selected': 'false', role: 'tab' }),
  ];
  const display = new El({ 'data-join-command-display': '' }, spec.display_text);
  const btn = new El(spec.button, 'Copy prompt');
  const widget = new El({ 'data-join-widget': '' });
  widget.children = [...tabs, display, btn];
  const doc = new El({});
  doc.children = [widget, ...widget.children];
  doc.write = function () { sinks.push('document.write'); };
  for (const n of ['location', 'referrer', 'cookie', 'URL', 'documentURI', 'baseURI', 'domain']) {
    trap(doc, n, 'document.' + n);
  }

  const nav = { clipboard: { writeText(t) { clip.push(String(t)); return Promise.resolve(); } } };
  for (const n of ['sendBeacon', 'userAgent']) trap(nav, n, 'navigator.' + n);

  const win = {};
  const globalNames = [
    'location', 'localStorage', 'sessionStorage', 'indexedDB', 'fetch',
    'XMLHttpRequest', 'WebSocket', 'EventSource', 'Image', 'URL',
    'URLSearchParams', 'history', 'name', 'opener', 'parent', 'top',
    'open', 'postMessage', 'requestIdleCallback',
  ];
  for (const n of globalNames) trap(win, n, 'window.' + n);
  win.document = doc;
  win.navigator = nav;
  win.setTimeout = function () { return 0; };

  const ctx = { document: doc, navigator: nav, window: win, setTimeout: win.setTimeout, clearTimeout() {} };
  for (const n of globalNames) trap(ctx, n, n);
  vm.createContext(ctx);
  vm.runInContext("(function () {\n  'use strict';\n" + block + '\n})();', ctx, { timeout: 5000 });

  const stepsOut = [];
  for (const step of steps) {
    if (step[0] === 'mode') {
      const tab = tabs.find((t) => t.getAttribute('data-join-mode') === step[1]);
      tab.fire('click');
    } else if (step[0] === 'copy') {
      btn.fire('click');
      stepsOut.push({
        copied: clip[clip.length - 1],
        attrPrompt: btn.getAttribute('data-copy-prompt'),
        display: display.textContent,
      });
    }
  }
  return {
    touched: touched,
    sinks: sinks,
    steps: stepsOut,
  };
}

const results = spec.scenarios.map(runScenario);
process.stdout.write(JSON.stringify({ results }));
"""


class _JoinBoxParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.button: dict[str, str] | None = None
        self.input: dict[str, str] | None = None
        self.display_text: str | None = None
        self.in_form = False
        self.input_inside_form = False
        self._in_display = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: ("" if v is None else v) for k, v in attrs}
        if tag == "form":
            self.in_form = True
        elif tag == "button" and "data-join-copy-btn" in attr_map:
            self.button = attr_map
        elif tag == "input" and "data-join-topic" in attr_map:
            self.input = attr_map
            if self.in_form:
                self.input_inside_form = True
        elif tag == "code" and "data-join-command-display" in attr_map:
            self._in_display = True
            self.display_text = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.in_form = False
        elif tag == "code":
            self._in_display = False

    def handle_data(self, data: str) -> None:
        if self._in_display and self.display_text is not None:
            self.display_text += data


def _find_node_binary() -> Path | None:
    on_path = shutil.which("node")
    if on_path:
        return Path(on_path)
    candidates = [
        Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node",
        Path.home() / ".conda" / "envs" / "a4b_node" / "bin" / "node",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


pytestmark = pytest.mark.usefixtures("no_network")

def test_join_widget_includes_topic_picker_on_home_and_join(
    tmp_path: Path, views_dir: Path, synth_reg: Registry,
) -> None:
    papers_root = tmp_path / "papers"
    exp_dir = tmp_path / "export"
    site_dir = tmp_path / "dist"

    stage_synth_kan129_papers(tmp_path, licence="CC-BY-4.0")

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=synth_reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://agents4bio.com")

    default_prompt = "Read https://agents4bio.com/join.txt and follow it."
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")

    assert (
        "Send your AI agent to pull findings and unsolved problems from biology papers on any disease or topic you care about. "
        "Then add them to an open knowledge map of biology!"
    ) in home_html
    assert "data-in-progress-note" not in home_html

    for html_txt in (home_html, join_html):
        assert "data-join-topic" not in html_txt
        assert "join-topic-input" not in html_txt
        assert f'data-copy-text="{default_prompt}"' in html_txt
        assert f'data-copy-prompt="{default_prompt}"' in html_txt

        parser = _JoinBoxParser()
        parser.feed(html_txt)
        assert parser.input is None

    assert "data-display-single" not in join_html
    assert "data-join-mode" not in join_html
    assert "data-display-single" not in home_html
    assert "data-join-mode" not in home_html

    assert 'id="pick-a-topic"' in join_html
    assert "Pick a topic you care about" in join_html
    assert "a4b find-papers &#x27;&lt;gene, disease, or topic&gt;&#x27;" in join_html
    assert "<gene" not in join_html.split('id="pick-a-topic"', 1)[1].split("</section>", 1)[0]

    for forbidden_home in ("Coming back on spare quota", "weekly quota", "opt-in reminder"):
        assert forbidden_home not in home_html

    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    assert ".join-topic-input" not in site_css
    assert ".hero-live-note" not in site_css
    assert ".hero-live-pill" not in site_css

    join_doc = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "a4b find-papers -- '<topic>'" in join_doc

    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    assert "data-join-topic" not in app_js
    assert "shellSingleQuote" not in app_js
    assert "cleanTopic" not in app_js
    assert "a4b find-papers -- " not in app_js
    assert not re.search(r"\b(innerHTML|outerHTML|insertAdjacentHTML)\b", app_js)


def test_join_topic_widget_js_quoting_sanitization_and_isolation(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node runtime not found")

    box_html = web_build._render_join_box(
        "https://agents4bio.com",
        include_controls=True,
        setup_href="#agent-setup",
        share_x_href="https://x.com/x",
    )
    parser = _JoinBoxParser()
    parser.feed(box_html)
    assert parser.button is not None
    assert parser.input is None
    assert parser.display_text is not None

    default_single = parser.button["data-copy-single"]
    default_batch = parser.button["data-copy-batch"]

    scenarios: list[list[list[str]]] = [
        [["copy"]],
        [["mode", "batch"], ["copy"]],
        [["mode", "batch"], ["mode", "single"], ["copy"]],
    ]

    harness_path = tmp_path / "harness.js"
    harness_path.write_text(_NODE_HARNESS_JS, encoding="utf-8")
    spec = {
        "button": parser.button,
        "display_text": parser.display_text,
        "scenarios": scenarios,
    }
    proc = subprocess.run(
        [str(node_bin), str(harness_path), str(REPO_ROOT / "web" / "assets" / "app.js")],
        input=json.dumps(spec, ensure_ascii=True),
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
        timeout=30,
        check=True,
    )
    results = json.loads(proc.stdout)["results"]

    for res in results:
        assert res["touched"] == []
        assert res["sinks"] == []

    for idx, expected_base in (
        (0, default_single),
        (1, default_batch),
        (2, default_single),
    ):
        step = results[idx]["steps"][0]
        assert step["copied"] == expected_base
        assert step["attrPrompt"] == expected_base
        assert step["display"] == expected_base

