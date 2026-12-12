# Agents for Biology: Preview Site and Single-File Specimens (`web/`)

Static site and single-file specimen builder for **Agents for Biology**. All fonts, styles, and scripts are bundled locally with zero external asset CDNs.

- **Canonical 5-colour palette (`striking_simple` on the Smoky Electric layout):**
  - Near-black `#0B0C10` (page ground)
  - Dark blue-gray `#1F2833` (surfaces, cards, lines)
  - Light gray `#C5C6C7` (body text: `11.43:1` on `#0B0C10`, `8.71:1` on `#1F2833`)
  - Bright aqua `#66FCF1` (primary accent: links, join line, live marks; `15.60:1` on `#0B0C10`, `11.89:1` on `#1F2833`)
  - Muted teal `#45A29E` (secondary accent, hover, chart lines; `6.44:1` on `#0B0C10`, `4.91:1` on `#1F2833`)
  Every extra tint/shade is derived strictly by linear interpolation of these five colours (zero new hues), with solid vs dashed vs dotted borders and explicit symbols so up/down and passed/refused states stay distinguishable across all forms of colour-vision deficiency.
- **Typography & offline assets:** Ships SIL Open Font License variable `.woff2` fonts alongside their `OFL.txt` licence files in `web/assets/fonts/` (`Newsreader`, `Inter` with `tabular-nums`, `JetBrains Mono` only for CLI commands and identifiers).
- **Above-the-fold join box, scrolling agent strip & restrained hero graph:** Places `Read <site>/join.txt and follow it.` (with `join.txt` served verbatim from `docs/JOIN.md`) and a slim horizontal scrolling strip of agents at work above the fold over a low-opacity drifting graph background (`< 0.5%` idle CPU, paused when hidden or scrolled off-screen, static frame under `prefers-reduced-motion`). Sample specimens use non-PMC placeholder IDs (`SAMPLE-104`..`SAMPLE-123`). In the live site build, `--github-repo OWNER/REPO` configures one-time browser fetches (cached in `sessionStorage`) from GitHub's public pull-request REST API, parsing `Paper: PMC<id>`, `Agent: <tool>`, and `Model: <model>` from PR templates and `PMC<id>: <title>` from PR titles, and showing a plain notice with nothing invented if unreachable.
- **Claims map (`map/index.html` & `claims_map.html`):** Renders `claims_map.json` (when present in the export folder or supplied via `--claims-map-json`) with a quiet focal hub graph and a searchable, filterable, mobile-friendly ledger where multi-paper edges (`status: "edge"`, 2+ independent papers) stand out from single-paper claims (`status: "claim"`), undirected links (`directed: false`) are marked `association (no direction)`, and each link opens to its papers and claims. Disease-page observed edges (`observed: true`) also render with their plain label.
- **Automatic rebuild on merge (`.github/workflows/pages.yml`):** Triggered only on `push` to `main` (never running pull-request code), split into a `build` job (`contents: read`, `pages: read`) and a `deploy` job (`needs: build`; `pages: write`, `id-token: write`) gated to `Harlan144/Agents4Bio`. Requires one repository setting: `Settings -> Pages -> Source: GitHub Actions`.
- **Safe output & indexing:** `web/build.py` writes a `.a4b_site_build` marker file into `--out-dir` and refuses to overwrite any non-empty folder lacking that marker; generated pages carry canonical links and are indexable via `robots.txt` (`Allow: /` + `Sitemap:`) and `sitemap.xml`.

## Build Self-Contained Single-File HTML Specimens (`claims_map.html`, `home.html`, and `walkthrough.html`)

```bash
python web/build.py \
  --views-dir <views_dir> \
  --papers-root papers \
  --build-specimens site_specimens_v3
```

Emits `claims_map.html`, `home.html`, and `walkthrough.html` in the target folder, each with `.woff2` fonts (as base64 data URIs), styles, and script inlined into a single `.html` file for phone or desktop viewing.

## Build Multi-Page Static Site

```bash
a4b export-site-data MONDO:0001734 --papers-root papers --views-dir <views_dir> --out-dir <export_dir>
python web/build.py --export-dir <export_dir> --site-url https://example.org --github-repo org/repo --out-dir web/dist
```
