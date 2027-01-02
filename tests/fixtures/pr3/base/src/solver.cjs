// Tile Tangle solver: pure logic, no DOM. Shared by the userscript and the node tests.
// Mirrors stashdev-arcade/tile-tangle lib/game.ts findWords(): every unclaimed
// dictionary word (>= 2 letters) on a straight horizontal / vertical / diagonal
// line through the newly placed tile, read forwards or backwards, scores its length.
(function (root) {
  'use strict';

  const AXES = [[0, 1], [1, 0], [1, 1], [1, -1]];
  const LETTERS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
  const SEED_ORDER = 'EAOIRSTNLUDCMPGHBYFVKWZXQJ';

  function findWords(board, size, index, letter, used, dict) {
    const hits = new Map();
    const row = Math.floor(index / size);
    const col = index % size;
    for (const [dr, dc] of AXES) {
      const line = [index];
      for (const sign of [-1, 1]) {
        for (let distance = 1; distance < size; distance++) {
          const r = row + dr * distance * sign;
          const c = col + dc * distance * sign;
          if (r < 0 || c < 0 || r >= size || c >= size) break;
          const at = r * size + c;
          if (board[at] === null || board[at] === undefined) break;
          if (sign < 0) line.unshift(at); else line.push(at);
        }
      }
      if (line.length < 2) continue;
      const pivot = line.indexOf(index);
      const forward = line.map(i => (i === index ? letter : board[i])).join('');
      const backward = forward.split('').reverse().join('');
      for (let start = 0; start <= pivot; start++) {
        for (let end = Math.max(pivot + 1, start + 2); end <= line.length; end++) {
          for (const reverse of [false, true]) {
            const word = reverse
              ? backward.slice(line.length - end, line.length - start)
              : forward.slice(start, end);
            if (used.has(word) || hits.has(word) || !dict.has(word)) continue;
            const indices = line.slice(start, end);
            if (reverse) indices.reverse();
            hits.set(word, { word, points: word.length, indices });
          }
        }
      }
    }
    return [...hits.values()].sort((a, b) => b.points - a.points || (a.word < b.word ? -1 : 1));
  }

  function pointsOf(words) {
    return words.reduce((sum, w) => sum + w.points, 0);
  }

  function emptySquares(board) {
    const out = [];
    for (let i = 0; i < board.length; i++) if (board[i] == null) out.push(i);
    return out;
  }

  // Empty squares touching (8-neighbourhood) at least one filled square; the
  // centre square on an empty board. Only these can score or extend a line.
  function frontier(board, size) {
    const out = new Set();
    let filled = 0;
    for (let i = 0; i < board.length; i++) {
      if (board[i] == null) continue;
      filled++;
      const row = Math.floor(i / size), col = i % size;
      for (let dr = -1; dr <= 1; dr++) for (let dc = -1; dc <= 1; dc++) {
        if (!dr && !dc) continue;
        const r = row + dr, c = col + dc;
        if (r < 0 || c < 0 || r >= size || c >= size) continue;
        const at = r * size + c;
        if (board[at] == null) out.add(at);
      }
    }
    if (!filled) return [Math.floor(board.length / 2)];
    return [...out].sort((a, b) => a - b);
  }

  function seedRank(letter) {
    const i = SEED_ORDER.indexOf(letter);
    return i < 0 ? 99 : i;
  }

  // Best immediate reply available on a board (points only).
  function bestReply(board, size, used, dict) {
    let best = { points: 0, index: -1, letter: null, words: [] };
    for (const index of frontier(board, size)) {
      for (const letter of LETTERS) {
        const words = findWords(board, size, index, letter, used, dict);
        const points = pointsOf(words);
        if (points > best.points) best = { points, index, letter, words };
      }
    }
    return best;
  }

  /**
   * Suggest moves.
   * state: { board:(string|null)[], size, used:Set<string>|string[],
   *          selectedIndex?:number, selectedLetter?:string, solo?:boolean }
   * opts:  { top?:number, lookahead?:boolean }
   */
  function suggest(state, dict, opts = {}) {
    const size = state.size;
    const board = state.board.map(v => (v == null || v === '' ? null : String(v).toUpperCase()));
    const used = state.used instanceof Set ? new Set(state.used) : new Set(state.used || []);
    const top = opts.top || 5;
    const lookahead = opts.lookahead !== false;
    if (!emptySquares(board).length) return { best: null, candidates: [], kind: 'none', scope: 'board', reason: 'board-full' };

    const selIndex = Number.isInteger(state.selectedIndex) && state.selectedIndex >= 0 &&
      state.selectedIndex < board.length && board[state.selectedIndex] === null ? state.selectedIndex : -1;
    const selLetter = typeof state.selectedLetter === 'string' && /^[A-Z]$/.test(state.selectedLetter.toUpperCase())
      ? state.selectedLetter.toUpperCase() : '';

    let cells;
    let letters = LETTERS;
    let scope = 'board';
    if (selIndex >= 0) {
      cells = [selIndex];
      scope = 'square';
    } else {
      cells = frontier(board, size);
      if (selLetter) { letters = selLetter; scope = 'letter'; }
    }

    const moves = [];
    for (const index of cells) {
      for (const letter of letters) {
        const words = findWords(board, size, index, letter, used, dict);
        moves.push({ index, letter, points: pointsOf(words), words });
      }
    }

    const evaluate = (m) => {
      if (m.reply !== undefined) return;
      const next = board.slice();
      next[m.index] = m.letter;
      const nextUsed = new Set(used);
      for (const w of m.words) nextUsed.add(w.word);
      const reply = lookahead ? bestReply(next, size, nextUsed, dict) : { points: 0, index: -1, letter: null, words: [] };
      m.reply = reply.points;
      m.replyMove = reply.points ? { index: reply.index, letter: reply.letter, words: reply.words.map(w => w.word) } : null;
    };

    const scoring = moves.filter(m => m.points > 0);
    let ranked;
    let kind;
    if (scoring.length) {
      kind = 'score';
      scoring.sort((a, b) => b.points - a.points);
      const cutoff = scoring[0].points;
      for (const m of scoring) {
        // Look one ply ahead only for near-best scorers, so phones stay fast.
        if (m.points >= cutoff - 3) evaluate(m);
        else { m.reply = 0; m.replyMove = null; }
        // With opponents, the reply is theirs (penalty). Solo: nobody else plays it.
        m.value = state.solo ? m.points * 100 : m.points * 100 - m.reply * 45;
      }
      scoring.sort((a, b) => b.value - a.value || b.points - a.points || a.reply - b.reply ||
        seedRank(a.letter) - seedRank(b.letter) || a.index - b.index);
      ranked = scoring;
    } else {
      // Nothing scores right now: set up without gifting the next player points.
      kind = 'setup';
      const center = (size - 1) / 2;
      for (const m of moves) {
        evaluate(m);
        const r = Math.floor(m.index / size), c = m.index % size;
        const centrality = Math.abs(r - center) + Math.abs(c - center);
        m.value = -(state.solo ? 0 : m.reply * 45) - seedRank(m.letter) * 3 - centrality * 2;
      }
      moves.sort((a, b) => b.value - a.value || a.index - b.index);
      ranked = moves;
    }

    const candidates = ranked.slice(0, Math.max(top, 1)).map(m => ({
      index: m.index,
      row: Math.floor(m.index / size) + 1,
      col: (m.index % size) + 1,
      letter: m.letter,
      points: m.points,
      words: m.words.map(w => ({ word: w.word, points: w.points, indices: w.indices })),
      reply: m.reply || 0,
      replyMove: m.replyMove || null,
      value: m.value,
      kind,
    }));
    const best = candidates[0] || null;
    let prepared = null;
    if (selIndex >= 0 && selLetter) {
      const words = findWords(board, size, selIndex, selLetter, used, dict);
      prepared = { index: selIndex, letter: selLetter, points: pointsOf(words), words: words.map(w => w.word) };
    }
    return { best, candidates, kind, scope, prepared, nextLetter: best ? best.letter : null };
  }

  const api = { AXES, LETTERS, findWords, pointsOf, emptySquares, frontier, bestReply, suggest };
  root.TileTangleSolver = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
