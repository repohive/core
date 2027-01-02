// Tile Tangle Bot overlay UI + live DOM reader. Suggestion-only: it never clicks,
// types, drops or passes for the player.
(function () {
  'use strict';
  if (window.__tileTangleBotLoaded) { window.__tileTangleBotToggle && window.__tileTangleBotToggle(); return; }
  window.__tileTangleBotLoaded = true;

  const Solver = globalThis.TileTangleSolver;
  const DICT_GZ_B64 = '__TTB_DICT_GZ_B64__';
  const STORE_KEY = 'tile-tangle-bot:ui';

  // ---------------------------------------------------------------- dictionary
  let dictPromise = null;
  function loadDictionary() {
    if (dictPromise) return dictPromise;
    dictPromise = (async () => {
      const bin = Uint8Array.from(atob(DICT_GZ_B64), c => c.charCodeAt(0));
      let text;
      if (typeof DecompressionStream === 'function') {
        const stream = new Blob([bin]).stream().pipeThrough(new DecompressionStream('gzip'));
        text = await new Response(stream).text();
      } else {
        throw new Error('This browser is too old to unpack the word list (needs DecompressionStream).');
      }
      return new Set(JSON.parse(text).trim().split(' '));
    })();
    return dictPromise;
  }

  // ---------------------------------------------------------------- DOM reader
  // Selectors come from stashdev-arcade/tile-tangle components/game.tsx:
  //   .board[aria-label="Game board"] > button.cell(.filled|.picked|.latest...)
  //   .keyboard[aria-label="Letters"] button[aria-pressed]
  //   #turn-heading text "Your turn!" / "<name>’s turn" / result title
  //   #word-stash .words h2 span  -> claimed count (or "found / total" while searching)
  //   #word-stash button -> "WORD +pts"
  //   .scoreSheet .roster h2 span -> room code (or "Practice")
  //   .scoreSheet .roster li -> players
  const claimedCache = { key: '', words: new Set(), round: 0 };

  function text(el) { return el ? (el.textContent || '').trim() : ''; }

  function readRoomKey() {
    const span = document.querySelector('.scoreSheet .roster h2 span, .lobby .ticket strong');
    return text(span) || location.search || 'room';
  }

  function readClaimed(roomKey, boardEmpty) {
    const stash = document.getElementById('word-stash');
    const countText = text(stash && stash.querySelector('h2 span'));
    const total = countText.includes('/') ? parseInt(countText.split('/').pop(), 10) : parseInt(countText, 10);
    if (claimedCache.key !== roomKey || (boardEmpty && total === 0)) {
      claimedCache.key = roomKey;
      claimedCache.words = new Set();
    }
    if (stash) {
      for (const b of stash.querySelectorAll('button[aria-pressed]')) {
        const w = text(b).split(/\s+/)[0].toUpperCase();
        if (/^[A-Z]{2,}$/.test(w)) claimedCache.words.add(w);
      }
    }
    // While the stash search filters the list, keep previously seen words.
    return { used: new Set(claimedCache.words), total: Number.isFinite(total) ? total : claimedCache.words.size };
  }

  function readState() {
    const boardEl = document.querySelector('.board[aria-label="Game board"], .match .board');
    if (!boardEl) return { phase: document.querySelector('.lobby') ? 'lobby' : 'idle' };
    const cells = [...boardEl.querySelectorAll('button.cell')];
    const size = Math.round(Math.sqrt(cells.length));
    if (![5, 7, 9].includes(size)) return { phase: 'idle' };
    const board = cells.map(c => (c.classList.contains('filled') ? text(c).toUpperCase().slice(0, 1) || null : null));
    const picked = cells.findIndex(c => c.classList.contains('picked'));
    const key = document.querySelector('.keyboard button[aria-pressed="true"]');
    const selectedLetter = key ? text(key).toUpperCase().slice(0, 1) : '';
    const heading = text(document.getElementById('turn-heading'));
    const ended = !!document.querySelector('.endActions') || !document.querySelector('.console, .waiting');
    const mine = !!document.querySelector('.console .keyboard');
    const roomKey = readRoomKey();
    const boardEmpty = board.every(v => v === null);
    const claimed = readClaimed(roomKey, boardEmpty);
    const players = document.querySelectorAll('.scoreSheet .roster li').length;
    const practice = text(document.querySelector('.scoreSheet .roster h2 span')) === 'Practice';
    return {
      phase: ended ? 'finished' : 'playing',
      board, size, cells, picked, selectedLetter, mine, heading, roomKey,
      used: claimed.used, claimedTotal: claimed.total,
      solo: practice || players <= 1,
    };
  }

  // ---------------------------------------------------------------- UI
  const host = document.createElement('div');
  host.id = 'tile-tangle-bot-host';
  host.style.cssText = 'all:initial;position:fixed;z-index:2147483000;top:0;left:0;width:0;height:0;';
  const shadow = host.attachShadow({ mode: 'open' });
  shadow.innerHTML = `
  <style>
    :host { all: initial; }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    .hud { position: fixed; font-family: "Nunito", ui-rounded, system-ui, -apple-system, "Segoe UI", sans-serif;
      color: #271e39; touch-action: none; user-select: none; -webkit-user-select: none; }
    .pill { display: inline-flex; align-items: center; gap: 6px; min-height: 44px; padding: 6px 14px 6px 10px;
      border: 2.5px solid #271e39; border-radius: 999px; background: #ffde53; box-shadow: 3px 3px 0 #271e39;
      font-weight: 800; font-size: 16px; cursor: grab; line-height: 1; }
    .pill .tag { font-size: 11px; letter-spacing: .06em; text-transform: uppercase; opacity: .75; }
    .pill .big { font-family: "Fredoka", "Nunito", system-ui, sans-serif; font-size: 22px; min-width: 18px; text-align: center; }
    .pill.wait { background: #fffdf3; }
    .card { width: min(300px, calc(100vw - 16px)); max-height: min(70vh, 520px); overflow: auto; touch-action: pan-y;
      border: 2.5px solid #271e39; border-radius: 20px; background: #fffdf3; box-shadow: 4px 4px 0 #271e39; }
    .head { display: flex; align-items: center; gap: 8px; padding: 10px 12px; background: #ffde53; cursor: grab;
      border-bottom: 2.5px solid #271e39; border-radius: 17px 17px 0 0; font-weight: 800; }
    .head .title { flex: 1; font-family: "Fredoka", "Nunito", system-ui, sans-serif; }
    .iconbtn { min-width: 36px; min-height: 36px; border: 2px solid #271e39; border-radius: 10px; background: #fffdf3;
      font-weight: 800; font-size: 16px; cursor: pointer; color: #271e39; }
    .body { padding: 10px 12px 12px; font-size: 14px; }
    .status { margin: 0 0 8px; font-size: 12.5px; opacity: .8; }
    .hero { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
    .tile { width: 58px; height: 58px; display: grid; place-items: center; border: 2.5px solid #271e39; border-radius: 14px;
      background: #ffde53; box-shadow: 3px 3px 0 #271e39; font-family: "Fredoka", "Nunito", sans-serif; font-size: 34px; font-weight: 700; }
    .where { font-weight: 800; font-size: 15px; }
    .why { font-size: 13px; margin-top: 2px; }
    ol { list-style: none; margin: 8px 0 0; padding: 0; display: grid; gap: 6px; }
    li button { width: 100%; text-align: left; display: flex; gap: 8px; align-items: center; min-height: 40px; padding: 6px 8px;
      border: 2px solid #271e39; border-radius: 12px; background: #fff; color: #271e39; font: inherit; cursor: pointer; }
    li button[aria-pressed="true"] { background: #efe7ff; }
    li .l { font-family: "Fredoka", "Nunito", sans-serif; font-weight: 700; font-size: 18px; width: 22px; text-align: center; }
    li .d { flex: 1; font-size: 12.5px; }
    li .p { font-weight: 800; }
    .foot { display: flex; gap: 8px; align-items: center; margin-top: 10px; font-size: 12px; }
    .foot label { display: inline-flex; gap: 6px; align-items: center; min-height: 36px; cursor: pointer; }
    .note { margin: 8px 0 0; font-size: 11.5px; opacity: .7; }
    .more { display: none; margin-top: 6px; min-height: 36px; padding: 4px 10px; border: 2px solid #271e39; border-radius: 10px; background: #fff; font: inherit; font-weight: 800; color: #271e39; }
    @media (max-width: 480px), (max-height: 520px) {
      .card { width: min(270px, calc(100vw - 16px)); }
      .more { display: inline-block; }
      ol.folded { display: none; }
      .tile { width: 46px; height: 46px; font-size: 28px; }
    }
    [hidden] { display: none !important; }
  </style>
  <div class="hud" part="hud">
    <button class="pill" type="button" aria-expanded="false" aria-label="Tile Tangle Bot suggestion"><span class="tag">Next</span><span class="big">…</span></button>
    <section class="card" hidden aria-label="Tile Tangle Bot">
      <div class="head"><span class="title">Tile Tangle Bot</span>
        <button class="iconbtn hide" type="button" aria-label="Hide overlay (Alt+H)">×</button>
        <button class="iconbtn min" type="button" aria-label="Collapse to pill">–</button></div>
      <div class="body">
        <p class="status" role="status">Loading word list…</p>
        <div class="hero" hidden><div class="tile">?</div><div><div class="where"></div><div class="why"></div></div></div>
        <button class="more" type="button" aria-expanded="false">Top moves ▾</button>
        <ol aria-label="Top candidate moves"></ol>
        <div class="foot"><label><input type="checkbox" class="hl" checked> Highlight on board</label></div>
        <p class="note">Suggestions only — you still tap the square, letter and Drop yourself.</p>
      </div>
    </section>
  </div>`;

  const $ = (s) => shadow.querySelector(s);
  const hud = $('.hud'), pill = $('.pill'), card = $('.card');
  const ui = { expanded: false, hidden: false, highlight: true, x: null, y: null, choice: 0 };
  try { Object.assign(ui, JSON.parse(localStorage.getItem(STORE_KEY) || '{}')); } catch {}
  ui.choice = 0;
  function save() { try { localStorage.setItem(STORE_KEY, JSON.stringify({ expanded: ui.expanded, hidden: ui.hidden, highlight: ui.highlight, x: ui.x, y: ui.y })); } catch {} }

  // Pick the corner that covers the least of the board, keyboard and controls.
  function autoSpot(w, h, vw, vh) {
    const obstacles = [...document.querySelectorAll('.board, .keyboard, .controls, .console .hint')]
      .map(el => el.getBoundingClientRect()).filter(r => r.width && r.height);
    const m = 8;
    const corners = [
      { x: vw - w - m, y: m }, { x: m, y: m },
      { x: vw - w - m, y: vh - h - m }, { x: m, y: vh - h - m },
      { x: vw - w - m, y: Math.round(vh * 0.45) },
    ];
    let best = corners[0], bestScore = Infinity;
    for (const c of corners) {
      let score = 0;
      for (const o of obstacles) {
        const ix = Math.max(0, Math.min(c.x + w, o.right) - Math.max(c.x, o.left));
        const iy = Math.max(0, Math.min(c.y + h, o.bottom) - Math.max(c.y, o.top));
        score += ix * iy;
      }
      if (score < bestScore) { bestScore = score; best = c; }
    }
    return best;
  }

  function place() {
    const vw = window.innerWidth, vh = window.innerHeight;
    const rect = hud.getBoundingClientRect();
    const w = rect.width || 120, h = rect.height || 48;
    let x = ui.x, y = ui.y;
    if (x == null || y == null) {
      const spot = autoSpot(w, h, vw, vh);
      x = spot.x; y = spot.y;
    }
    x = Math.min(Math.max(4, x), Math.max(4, vw - w - 4));
    y = Math.min(Math.max(4, y), Math.max(4, vh - h - 4));
    hud.style.left = x + 'px';
    hud.style.top = y + 'px';
    // Keep safe-area padding via CSS env on the clamp bounds.
    hud.style.marginTop = 'env(safe-area-inset-top, 0px)';
  }

  function render() {
    pill.hidden = ui.hidden || ui.expanded;
    card.hidden = ui.hidden || !ui.expanded;
    pill.setAttribute('aria-expanded', String(ui.expanded));
    $('.hl').checked = ui.highlight;
    requestAnimationFrame(place);
  }

  // Dragging with Pointer Events (mouse, touch, pen).
  function makeDraggable(handle, onTap) {
    let start = null, moved = false;
    handle.addEventListener('pointerdown', (e) => {
      if (e.target.closest('.iconbtn, input, li')) return;
      start = { id: e.pointerId, px: e.clientX, py: e.clientY, x: hud.offsetLeft, y: hud.offsetTop };
      moved = false;
      try { handle.setPointerCapture(e.pointerId); } catch {}
    });
    handle.addEventListener('pointermove', (e) => {
      if (!start || e.pointerId !== start.id) return;
      const dx = e.clientX - start.px, dy = e.clientY - start.py;
      if (!moved && Math.hypot(dx, dy) < 6) return;
      moved = true;
      ui.x = start.x + dx; ui.y = start.y + dy;
      place();
    });
    const end = (e) => {
      if (!start || e.pointerId !== start.id) return;
      start = null;
      if (moved) { save(); } else if (onTap && e.type === 'pointerup') onTap();
    };
    handle.addEventListener('pointerup', end);
    handle.addEventListener('pointercancel', end);
  }
  makeDraggable(pill, () => { ui.expanded = true; save(); render(); });
  makeDraggable($('.head'), null);
  pill.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); ui.expanded = true; save(); render(); } });
  $('.min').addEventListener('click', () => { ui.expanded = false; save(); render(); });
  $('.hide').addEventListener('click', () => { ui.hidden = true; save(); render(); applyHighlights(null); });
  $('.more').addEventListener('click', () => { const ol = $('ol'); const folded = ol.classList.toggle('folded'); $('.more').setAttribute('aria-expanded', String(!folded)); $('.more').textContent = folded ? 'Top moves ▾' : 'Top moves ▴'; requestAnimationFrame(place); });
  $('ol').classList.add('folded');
  $('.hl').addEventListener('change', (e) => { ui.highlight = e.target.checked; save(); schedule(); });

  function toggle() {
    if (ui.hidden) { ui.hidden = false; }
    else if (ui.expanded) { ui.hidden = true; }
    else { ui.expanded = true; }
    save(); render(); schedule();
  }
  window.__tileTangleBotToggle = toggle;
  window.addEventListener('keydown', (e) => {
    if (e.altKey && !e.ctrlKey && !e.metaKey && (e.key === 'h' || e.key === 'H' || e.code === 'KeyH')) {
      e.preventDefault(); toggle();
    }
  }, true);
  window.addEventListener('resize', place);
  window.addEventListener('orientationchange', () => setTimeout(place, 150));

  // ---------------------------------------------------------------- highlights
  const styleTag = document.createElement('style');
  styleTag.textContent = `
    .board .cell[data-ttb-suggest] { outline: 4px dashed #e0457b !important; outline-offset: -4px; position: relative; }
    .board .cell[data-ttb-suggest]::after { content: attr(data-ttb-suggest); position: absolute; right: 2px; bottom: 0;
      font: 800 11px/1 "Nunito", system-ui, sans-serif; color: #e0457b; pointer-events: none; }
    .board .cell[data-ttb-word] { box-shadow: inset 0 0 0 3px rgba(224, 69, 123, .35) !important; }
    .keyboard button[data-ttb-key] { outline: 3px solid #e0457b !important; outline-offset: 1px; background: #ffe3ee !important; }
  `;
  let highlighted = [];
  function applyHighlights(choice, state) {
    for (const el of highlighted) { el.removeAttribute('data-ttb-suggest'); el.removeAttribute('data-ttb-word'); el.removeAttribute('data-ttb-key'); }
    highlighted = [];
    if (!choice || !state || !ui.highlight || ui.hidden) return;
    const cell = state.cells[choice.index];
    if (cell) { cell.setAttribute('data-ttb-suggest', choice.letter); highlighted.push(cell); }
    for (const w of choice.words) for (const i of w.indices) {
      const c = state.cells[i];
      if (c && c !== cell && !c.hasAttribute('data-ttb-word')) { c.setAttribute('data-ttb-word', ''); highlighted.push(c); }
    }
    for (const k of document.querySelectorAll('.keyboard button')) {
      if (text(k).toUpperCase() === choice.letter) { k.setAttribute('data-ttb-key', ''); highlighted.push(k); }
    }
  }

  // ---------------------------------------------------------------- main loop
  let dict = null, dictError = null;
  let lastSig = '', lastResult = null, lastState = null, timer = 0;

  function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

  function describe(c) {
    if (c.points > 0) {
      const words = c.words.map(w => w.word + ' +' + w.points).join(', ');
      return '+' + c.points + ' · ' + words + (c.reply ? ' · next player could get +' + c.reply : '');
    }
    return 'Setup, no points yet' + (c.reply ? ' · next player could get +' + c.reply : ' · safe');
  }

  function paint(state, result) {
    const hero = $('.hero'), list = $('ol'), status = $('.status');
    const pillBig = pill.querySelector('.big');
    list.innerHTML = '';
    hero.hidden = true;
    pill.classList.add('wait');
    if (dictError) { status.textContent = dictError; pillBig.textContent = '!'; applyHighlights(null); return; }
    if (!dict) { status.textContent = 'Loading word list…'; pillBig.textContent = '…'; return; }
    if (!state || state.phase === 'idle') { status.textContent = 'Open or create a room to get suggestions.'; pillBig.textContent = '–'; applyHighlights(null); return; }
    if (state.phase === 'lobby') { status.textContent = 'Waiting in the lobby. Suggestions start with the round.'; pillBig.textContent = '–'; applyHighlights(null); return; }
    if (state.phase === 'finished' || !result || !result.best) { status.textContent = 'Round finished.'; pillBig.textContent = '–'; applyHighlights(null); return; }

    const choice = result.candidates[Math.min(ui.choice, result.candidates.length - 1)] || result.best;
    pillBig.textContent = choice.letter;
    pill.classList.toggle('wait', !state.mine);
    const scopeNote = result.scope === 'square' ? ' for your marked square' : result.scope === 'letter' ? ' using your picked letter ' + state.selectedLetter : '';
    status.textContent = (state.mine ? 'Your turn' : 'Not your turn — preview of the best move') + scopeNote + '.';
    hero.hidden = false;
    hero.querySelector('.tile').textContent = choice.letter;
    hero.querySelector('.where').textContent = 'Drop ' + choice.letter + ' at row ' + choice.row + ', column ' + choice.col;
    let why = describe(choice);
    if (result.prepared) why += ' · your current pick ' + result.prepared.letter + ' would score +' + result.prepared.points;
    if (state.claimedTotal > state.used.size) why += ' · some claimed words are hidden by the stash search';
    hero.querySelector('.why').textContent = why;
    result.candidates.forEach((c, i) => {
      const li = document.createElement('li');
      li.innerHTML = '<button type="button" aria-pressed="' + (c === choice) + '"><span class="l">' + esc(c.letter) + '</span><span class="d">Row ' + c.row + ', col ' + c.col + ' · ' + esc(describe(c)) + '</span><span class="p">+' + c.points + '</span></button>';
      li.firstChild.addEventListener('click', () => { ui.choice = i; paint(lastState, lastResult); });
      list.appendChild(li);
    });
    applyHighlights(state.mine || true ? choice : null, state);
  }

  function tick() {
    timer = 0;
    let state;
    try { state = readState(); } catch (e) { state = { phase: 'idle' }; }
    const sig = JSON.stringify([state.phase, state.board, state.picked, state.selectedLetter, state.mine,
      state.used ? [...state.used].sort() : null, !!dict, dictError, ui.highlight, ui.hidden]);
    if (sig !== lastSig) {
      lastSig = sig;
      ui.choice = 0;
      lastState = state;
      lastResult = null;
      if (dict && state.phase === 'playing') {
        try {
          lastResult = Solver.suggest({ board: state.board, size: state.size, used: state.used, selectedIndex: state.picked,
            selectedLetter: state.selectedLetter, solo: state.solo }, dict, { top: 5 });
        } catch (e) { lastResult = null; }
      }
      paint(state, lastResult);
    } else if (lastResult && lastState && lastState.cells) {
      // React may re-render cells; re-apply highlight attributes if they were dropped.
      const c = lastResult.candidates[Math.min(ui.choice, lastResult.candidates.length - 1)];
      if (c && ui.highlight && !ui.hidden && state.cells && state.cells[c.index] && !state.cells[c.index].hasAttribute('data-ttb-suggest')) {
        lastState = state; applyHighlights(c, state);
      }
    }
  }
  function schedule() { if (!timer) timer = setTimeout(tick, 120); }

  function boot() {
    (document.body || document.documentElement).appendChild(host);
    (document.head || document.documentElement).appendChild(styleTag);
    render();
    loadDictionary().then(d => { dict = d; }, e => { dictError = e.message || String(e); }).then(() => { lastSig = ''; schedule(); });
    const mo = new MutationObserver(schedule);
    mo.observe(document.documentElement, { subtree: true, childList: true, attributes: true, characterData: true,
      attributeFilter: ['class', 'aria-pressed', 'disabled'] });
    setInterval(schedule, 1500);
    schedule();
  }
  if (document.body) boot(); else document.addEventListener('DOMContentLoaded', boot, { once: true });

  // Exposed for tests only.
  window.__tileTangleBot = { readState, suggest: (s, o) => Solver.suggest(s, dict, o), get dict() { return dict; } };
})();
