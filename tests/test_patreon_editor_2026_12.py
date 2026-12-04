"""Patreon editor (2026-12) selectors against the saved DOM snapshot of draft 177187951 (tier_menu.html is the real menu markup,
editor_controls.json / preview_controls.json are the control dumps). Static checks always run; the browser check needs node + the
local playwright chromium and is skipped when they are missing."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures" / "patreon_editor_2026_12"
ROOT = Path(__file__).resolve().parents[1]
BEGIN, END = "// === PATREON TIER HELPERS BEGIN ===", "// === PATREON TIER HELPERS END ==="


def _release_script(tmp_path):
    import app
    folder = tmp_path / "rel"; folder.mkdir()
    return app.write_chapter_upload_tabs_playwright_script(folder, [{"id": "t", "tiers": ["Inner Disciple"], "edit_url": "https://www.patreon.com/azureinkblade/posts/1/edit"}]).read_text(encoding="utf-8")


def test_snapshot_matches_what_the_selectors_assume():
    controls = json.loads((FIX / "editor_controls.json").read_text(encoding="utf-8"))["controls"]
    triggers = [c for c in controls if c.get("ariaHaspopup") == "menu" and re.search(r"tiers?", c.get("text", ""), re.I)]
    assert triggers and not triggers[0].get("ariaLabel")          # plain menu button, no aria-label "Select tiers"
    assert any(c.get("text") == "Next" for c in controls)          # editor's primary action is Next, no Publish button
    assert not any(c.get("text") == "Publish" for c in controls)
    preview = json.loads((FIX / "preview_controls.json").read_text(encoding="utf-8"))
    assert any(c.get("text") == "Publish" for c in preview)        # Publish exists only on the Preview step
    menu = (FIX / "tier_menu.html").read_text(encoding="utf-8")
    assert menu.count('role="menuitemcheckbox"') == 3 and "Select all tiers" in menu


def test_script_handles_new_editor(tmp_path):
    js = _release_script(tmp_path)
    block = js[js.index(BEGIN):js.index(END)]
    assert 'button[aria-label="Select tiers"]' in block                      # legacy selector kept
    assert "hasText: /^\\s*(all tiers|\\d+\\s+tiers?|inner disciple|path initiate)/i" in block   # current: text-matched menu button
    assert "allTiers ? PATREON_TIER_NAMES.length" in block
    assert "async function patreonNextReady" in js and "'NextThenPublish'" in js
    sub = js[js.index("async function submitPatreonDraft"):js.index("function patreonPostId")]
    assert sub.index("actionName === 'NextThenPublish'") < sub.index("const scheduled =")
    assert "publish step did not appear after Next" in sub and "name: /^next$/i" in sub
    # never clicks Select all tiers (unchanged) and Publish is only reachable after pre-submit verification passed
    assert sub.index("pre-submit verification failed") < sub.index("name: /^next$/i")


def test_persisted_readback_uses_edit_url_and_skips_date_for_publish_now(tmp_path):
    js = _release_script(tmp_path)
    pv = js[js.index("async function verifyPersistedPatreonPost"):js.index("async function submitPatreonDraft")]
    assert "/posts/${postId}/edit" in pv and "scheduledPost" in pv
    assert "checks.date = scheduledPost ?" in pv and "additional actions on the uploaded media" in pv


def test_reuse_path_replaces_image_instead_of_keeping_it(tmp_path):
    js = _release_script(tmp_path)
    att = js[js.index("async function attachMedia"):js.index("async function verifyPatreonDraft")]
    assert "existing draft media verified" not in att                         # old shortcut that kept the draft's image is gone
    assert "name: /^delete$/i" in att and "stale draft image could not be removed" in att
    assert "/^image\\//.test(accept)" in att                                  # toolbar Image input (image/* MIME), not the thumbnail input
    assert "patreonusercontent" in att and "attached: loaded && afterImages > beforeImages" in att
    assert att.index("stale draft image could not be removed") < att.index("setInputFiles")
    assert "HELD_IDENTITY" in att and "media missing" in att                  # fail-closed branches unchanged


def _runtime_root():
    # node_modules / ms-playwright live in the main checkout; a git worktree has none of its own.
    for cand in (ROOT, ROOT.parent / "Automation tool"):
        if (cand / "node_modules" / "playwright").exists() and (cand / "ms-playwright").exists():
            return cand
    return None


def _node():
    for cand in (shutil.which("node"), r"C:\Users\David\AppData\Local\hermes\node\node.exe"):
        if cand and Path(cand).exists():
            return cand
    return None


FIXTURE_PAGE = """<!doctype html><html><body>
<input type="radio" value="paid" checked><input id="paid-members-toggle" type="checkbox" aria-label="Toggle tier selection" checked>
<button id="trig" type="button" aria-haspopup="menu" aria-expanded="false">All tiers</button>
<button id="more" type="button" aria-label="More actions" aria-haspopup="menu">...</button>
<button id="next" type="button">Next</button><button type="button" disabled id="nextoff" style="display:none">Next</button>
<div id="portal"></div>
<script>
const MENU = %s;
window.__selectAll = 0; const STATE = [true, true, true];
function render() {
  const n = STATE.slice(1).filter(Boolean).length;
  document.getElementById('trig').textContent = n === 2 ? 'All tiers' : (n + ' tier' + (n === 1 ? '' : 's'));
}
document.getElementById('trig').addEventListener('click', () => {
  const t = document.getElementById('trig'); const open = t.getAttribute('aria-expanded') === 'true';
  t.setAttribute('aria-expanded', open ? 'false' : 'true');
  document.getElementById('portal').innerHTML = open ? '' : MENU;
  if (!open) document.querySelectorAll('#portal [role=menuitemcheckbox]').forEach((el, idx) => {
    el.setAttribute('aria-checked', String(STATE[idx]));
    el.addEventListener('click', () => {
      if (idx === 0) { window.__selectAll += 1; return; }
      STATE[idx] = !STATE[idx]; el.setAttribute('aria-checked', String(STATE[idx])); render();
    });
  });
});
</script></body></html>"""


@pytest.mark.skipif(_node() is None or _runtime_root() is None,
                    reason="node + local playwright chromium required")
def test_tier_helpers_against_snapshot_markup(tmp_path):
    js = _release_script(tmp_path)
    block = js[js.index(BEGIN):js.index(END)]
    nxt = js[js.index("async function patreonNextReady"):]
    nxt = nxt[:nxt.index("\n}\n") + 3]
    page_html = FIXTURE_PAGE % json.dumps((FIX / "tier_menu.html").read_text(encoding="utf-8"))
    (tmp_path / "page.html").write_text(page_html, encoding="utf-8")
    runner = tmp_path / "run.js"
    runner.write_text(
        "const { chromium } = require('playwright');\n" + block + "\n" + nxt + "\n"
        "(async () => {\n"
        "  const browser = await chromium.launch({ headless: true }); const page = await browser.newPage();\n"
        "  await page.goto('file:///' + process.argv[2].replace(/\\\\/g, '/'));\n"
        "  const before = await tierTriggerInfo(page);\n"
        "  const cfg = await configurePatreonTiers(page, new Set(['Inner Disciple']));\n"
        "  const state = await readPatreonTierState(page, new Set(['Inner Disciple']));\n"
        "  const wrong = await readPatreonTierState(page, new Set(['Inner Disciple', 'Path Initiate']));\n"
        "  const next = await patreonNextReady(page);\n"
        "  const selectAll = await page.evaluate(() => window.__selectAll);\n"
        "  console.log('RESULT ' + JSON.stringify({ before, ok: cfg.ok, states: cfg.states, trigger: cfg.trigger, tiersOk: state.tiersOk, tierAccess: state.tierAccess, wrongOk: wrong.tiersOk, next, selectAll }));\n"
        "  await browser.close();\n"
        "})().catch(e => { console.log('ERROR ' + e.message); process.exit(1); });\n",
        encoding="utf-8",
    )
    rt = _runtime_root()
    env = {**os.environ, "NODE_PATH": str(rt / "node_modules"), "PLAYWRIGHT_BROWSERS_PATH": str(rt / "ms-playwright")}
    out = subprocess.run([_node(), str(runner), str(tmp_path / "page.html")], capture_output=True, text=True, timeout=120, env=env, cwd=str(rt))
    line = next((l for l in out.stdout.splitlines() if l.startswith("RESULT ")), "")
    assert line, out.stdout + out.stderr
    data = json.loads(line[7:])
    assert data["before"]["found"] and data["before"]["text"] == "All tiers" and data["before"]["count"] == 2
    assert data["ok"] and data["states"] == {"Inner Disciple": True, "Path Initiate": False} and data["trigger"] == "1 tier"
    assert data["tiersOk"] and data["tierAccess"] and data["wrongOk"] is False
    assert data["next"] is True and data["selectAll"] == 0


def test_script_dismisses_first_run_popovers_before_final_click(tmp_path):
    """Live failure 2026-12-03: the 'Get more fans to join' popover backdrop swallowed the Publish click."""
    js = _release_script(tmp_path)
    assert "async function dismissPatreonPopovers(page)" in js
    assert 'button[data-tag^="popover-close-"]' in js
    submit = js[js.index("async function submitPatreonDraft"):]
    assert submit.index("await next.click") < submit.index("await dismissPatreonPopovers(page)") < submit.index("const finalButton")
    assert submit.index("await dismissPatreonPopovers(page);\n  await action.click") > 0
