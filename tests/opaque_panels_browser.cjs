// Issue 42 (rule since 28 Oct 2026): a floating panel that carries text is never see-through. Nothing behind the
// inbox's More options menu (.nt-options) or the picture viewer (#viewer, with its Close button) may show through
// it, in any skin, hosted in Wizard (transparent canvas) or opened on its own.
// Proof (modelled on wizard-messenger tests/opaque_overlays_browser.cjs): paint each panel twice, once over loud
// text and once over nothing, and require identical pixels inside it.
// "hosted" is what Wizard's app client hands the app: its TOKENS list set inline on <html> (wizard-ux
// web/core/app-client.js applyTheme; values as web/core/appearance-host.js sends them). It never sends --wz-panel.
// "transparent page" adds the hosted block a box once ran (--nt-page: transparent, so the skin's window glass shows
// through the page): the page may go see-through, the panels may not.
// Grayscale text antialiasing (--disable-lcd-text): Chromium's LCD antialiasing colours glyph edges by what it
// thinks is behind the layer, which would differ without anything showing through.
// Env: PLAYWRIGHT_MODULE (default 'playwright'), CHROME (optional browser binary, e.g. the CI runner's Google Chrome). Run: node tests/opaque_panels_browser.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const dir = path.join(__dirname, '..', 'web', 'minimal');
const css = ['wizard-ui.css', 'styles.css'].map(f => fs.readFileSync(path.join(dir, f), 'utf8')).join('\n');
const TRANSPARENT_PAGE = 'html.wz-hosted:not([data-skin="obsidian"]):not([data-skin="obsidian-light"]):not([data-skin="landscapes"]) { --nt-page: transparent; --nt-btn: var(--wz-surface); }';
const hosted = (base, ink, accent, light) => ({canvas: 'transparent', base, chrome: 'rgba(12,8,26,.82)', overlay: 'rgba(28,19,58,.72)',
  surface: `color-mix(in srgb, ${ink} 6%, transparent)`, 'surface-raised': `color-mix(in srgb, ${ink} 10%, transparent)`, text: ink,
  'text-secondary': light ? '#5d574c' : '#b9b0d8', 'text-muted': light ? '#8a8376' : '#7d74a3', border: light ? 'rgba(40,30,10,.2)' : 'rgba(205,190,255,.24)',
  accent, 'accent-soft': `color-mix(in srgb, ${accent} 16%, transparent)`, 'on-accent': light ? '#fffdf8' : base, 'reader-surface': 'transparent'});
const SKINS = {
  nebula: {scheme: 'dark', tokens: hosted('#05030c', '#f3efff', '#b99bff', false)},
  'landscapes-light': {scheme: 'light', tokens: hosted('#f6f3ec', '#1d1b17', '#7a5cff', true)},
};
const loud = Array.from({length: 40}, (_, i) => `<p style="margin:0;font:700 26px sans-serif;color:${i % 2 ? '#f0f' : '#ff0'}">BEHIND ${i} WWWWWWWWWWWW</p>`).join('');
const root = c => c.mode === 'standalone' ? 'data-presentation="standalone"'
  : `class="wz-hosted" data-wz-hosted="" data-skin="${c.skin}" data-color-scheme="${c.scheme}" data-presentation="window" style="${Object.entries(c.tokens).map(([k, v]) => `--wz-${k}:${v}`).join(';')}"`;
const html = c => `<!doctype html><html ${root(c)}><head><style>${css}\n${c.page ? TRANSPARENT_PAGE : ''}</style></head>
<body><div id="behind" style="position:fixed;inset:0;z-index:0">${loud}</div>
<div class="wz-app" style="position:relative;z-index:1;background:transparent"><main class="wz-scroll" style="height:560px"></main>
<footer id="toolbar" class="nt-toolbar"><button type="button" id="more" class="nt-more">More</button>
<div id="options" class="nt-options"${c.panel === '#options' ? '' : ' hidden'}><button type="button">Flagged</button><button type="button">Archive</button><button type="button">Mark all read</button><button type="button">Refresh</button></div></footer>
<div id="viewer" role="dialog"${c.panel === '#viewer' ? '' : ' hidden'}><button type="button" id="viewer-close">Close</button></div></div></body></html>`;

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.CHROME || undefined, args: ['--no-sandbox', '--disable-lcd-text', '--force-color-profile=srgb']});
  const page = await browser.newPage({viewport: {width: 412, height: 800}, deviceScaleFactor: 1});
  const cases = [];
  for (const panel of ['#options', '#viewer']) {
    for (const [skin, s] of Object.entries(SKINS)) for (const pageOff of [false, true]) cases.push({mode: 'hosted', skin, scheme: s.scheme, tokens: s.tokens, page: pageOff, panel});
    cases.push({mode: 'standalone', skin: 'standalone', panel});
  }
  const failures = [];
  for (const c of cases) {
    await page.setContent(html(c));
    const b = await page.locator(c.panel).boundingBox();
    assert(b && b.width > 40 && b.height > 40, `${c.panel} rendered`);
    // Inside the rounded corners and border, so only the panel's own fill (and its text) is compared.
    const clip = {x: b.x + 12, y: b.y + 6, width: Math.min(b.width, 412 - b.x) - 24, height: Math.min(b.height, 800 - b.y) - 12};
    const shot = async vis => { await page.evaluate(v => { document.getElementById('behind').style.visibility = v; }, vis); return page.screenshot({clip}); };
    const over = await shot('visible'), empty = await shot('hidden');
    const bg = await page.evaluate(sel => getComputedStyle(document.querySelector(sel)).backgroundColor, c.panel);
    const name = `${c.panel} ${c.mode} ${c.skin}${c.page ? ' (transparent page)' : ''}`;
    if (!over.equals(empty)) failures.push(`${name}: see-through (background ${bg})`);
    else console.log(`ok   ${name}: ${bg}`);
  }
  await browser.close();
  for (const f of failures) console.log(`FAIL ${f}`);
  assert.equal(failures.length, 0, `${failures.length} panel(s) show what is behind them`);
  console.log(`opaque panels: ${cases.length} cases passed`);
})().catch(e => { console.error(e.message || e); process.exit(1); });
