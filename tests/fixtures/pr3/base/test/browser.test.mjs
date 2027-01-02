// Browser smoke test: loads a mock of the Tile Tangle play screen, injects the
// built userscript, and checks the overlay reads the DOM and suggests a move.
import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { readFileSync } from 'node:fs';

const pwPath = process.env.PLAYWRIGHT_CORE || '/var/tmp/sand-playwright-runtime/73ebd1807a0f876b81934b516fc49025/node_modules/playwright-core/index.js';
let chromium;
try { const m = await import(pathToFileURL(pwPath).href); chromium = m.chromium || (m.default && m.default.chromium); } catch {}

const script = readFileSync(new URL('../tile-tangle-bot.user.js', import.meta.url), 'utf8');
const page_url = pathToFileURL(new URL('./mock-game.html', import.meta.url).pathname).href;

test('overlay reads the mock board and suggests a scoring letter without playing', { skip: !chromium && 'playwright-core unavailable' }, async () => {
  const browser = await chromium.launch({ executablePath: '/usr/bin/google-chrome', args: ['--no-sandbox'] });
  try {
    for (const vp of [{ width: 1280, height: 800 }, { width: 390, height: 844, isMobile: true, hasTouch: true }]) {
      const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height }, isMobile: !!vp.isMobile, hasTouch: !!vp.hasTouch });
      const page = await ctx.newPage();
      const errors = [];
      page.on('pageerror', e => errors.push(String(e)));
      await page.goto(page_url);
      await page.addScriptTag({ content: script });
      await page.waitForFunction(() => window.__tileTangleBot && window.__tileTangleBot.dict, null, { timeout: 15000 });
      await page.waitForTimeout(600);
      const state = await page.evaluate(() => { const s = window.__tileTangleBot.readState(); return { phase: s.phase, size: s.size, board: s.board, mine: s.mine, used: [...s.used] }; });
      assert.equal(state.phase, 'playing');
      assert.equal(state.size, 5);
      assert.equal(state.board[12], 'O');
      assert.equal(state.mine, true);
      const res = await page.evaluate(() => { const s = window.__tileTangleBot.readState(); const r = window.__tileTangleBot.suggest({ board: s.board, size: s.size, used: s.used }); return { letter: r.best.letter, points: r.best.points, index: r.best.index }; });
      assert.equal(res.points, 5);
      const pill = await page.evaluate(() => { const h = document.getElementById('tile-tangle-bot-host'); const p = h.shadowRoot.querySelector('.pill'); const r = p.getBoundingClientRect(); return { text: p.textContent, hidden: p.hidden, x: r.x, y: r.y, right: r.right, w: innerWidth }; });
      assert.equal(pill.hidden, false);
      assert.ok(pill.text.includes(res.letter), pill.text);
      assert.ok(pill.right <= pill.w, 'pill inside viewport');
      const hl = await page.evaluate(() => ({ cell: document.querySelectorAll('.board .cell[data-ttb-suggest]').length, key: document.querySelectorAll('.keyboard button[data-ttb-key]').length }));
      assert.equal(hl.cell, 1);
      assert.equal(hl.key, 1);
      // expand
      await page.evaluate(() => { const h = document.getElementById('tile-tangle-bot-host'); h.shadowRoot.querySelector('.pill').dispatchEvent(new PointerEvent('pointerdown', { pointerId: 1, bubbles: true })); h.shadowRoot.querySelector('.pill').dispatchEvent(new PointerEvent('pointerup', { pointerId: 1, bubbles: true })); });
      await page.waitForTimeout(200);
      const card = await page.evaluate(() => { const c = document.getElementById('tile-tangle-bot-host').shadowRoot.querySelector('.card'); const r = c.getBoundingClientRect(); return { hidden: c.hidden, items: c.querySelectorAll('li').length, right: r.right, left: r.left, w: innerWidth, where: c.querySelector('.where').textContent }; });
      assert.equal(card.hidden, false);
      assert.ok(card.items >= 1);
      assert.ok(card.left >= 0 && card.right <= card.w, JSON.stringify(card));
      assert.match(card.where, /Drop [A-Z] at row \d, column \d/);
      // Alt+H hides
      await page.keyboard.press('Alt+H');
      await page.waitForTimeout(150);
      const hidden = await page.evaluate(() => { const s = document.getElementById('tile-tangle-bot-host').shadowRoot; return s.querySelector('.pill').hidden && s.querySelector('.card').hidden; });
      assert.equal(hidden, true);
      const clicks = await page.evaluate(() => window.__gameClicks);
      assert.equal(clicks, 0, 'overlay never clicks the game');
      assert.deepEqual(errors, []);
      await page.screenshot({ path: new URL('../dist/overlay-' + vp.width + '.png', import.meta.url).pathname });
      await ctx.close();
    }
  } finally { await browser.close(); }
});

test('bookmarklet source evaluates', () => {
  const bm = readFileSync(new URL('../dist/bookmarklet.txt', import.meta.url), 'utf8').trim();
  assert.ok(bm.startsWith('javascript:'));
  const code = decodeURIComponent(bm.slice('javascript:'.length));
  new Function(code);
});
