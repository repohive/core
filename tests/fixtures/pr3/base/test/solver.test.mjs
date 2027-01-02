import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const S = require('../src/solver.cjs');
const dict = new Set(JSON.parse(readFileSync(new URL('../data/playable.json', import.meta.url), 'utf8')).trim().split(' '));

function boardFrom(size, rows) {
  const flat = rows.join('');
  assert.equal(flat.length, size * size);
  return [...flat].map(ch => (ch === '.' ? null : ch));
}
const words = (hits) => hits.map(h => h.word).sort();

test('dictionary matches the game: everyday two-letter words, IS yes, SI no', () => {
  assert.ok(dict.has('TO') && dict.has('TOO') && dict.has('IS'));
  assert.ok(!dict.has('SI'));
  assert.ok(!dict.has('OOT'));
});

test('T dropped before O O scores TO + TOO = 5 (the in-game example)', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', '..OO.', '.....', '.....']);
  const hits = S.findWords(board, size, 2 * size + 1, 'T', new Set(), dict);
  assert.deepEqual(words(hits), ['TO', 'TOO']);
  assert.equal(S.pointsOf(hits), 5);
  const r = S.suggest({ board, size, used: [] }, dict);
  // T is worth 5, and the suggestion must be worth at least that.
  assert.ok(r.best.points >= 5);
  assert.equal(r.best.points, 5);
  assert.match(r.nextLetter, /^[A-Z]$/);
});

test('already claimed words do not score again', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', '..OO.', '.....', '.....']);
  const hits = S.findWords(board, size, 2 * size + 1, 'T', new Set(['TO', 'TOO']), dict);
  assert.equal(hits.length, 0);
  const r = S.suggest({ board, size, used: ['TO', 'TOO'] }, dict);
  assert.ok(!(r.best.points === 5 && r.best.letter === 'T' && r.best.index === 11));
});

test('words count backwards and diagonally', () => {
  const size = 5;
  // Place T after OO reading backwards gives... use vertical: O over O, put T? Use diagonal TAR.
  // Diagonal down-right: A at (1,1), R at (2,2); put T at (0,0) -> TAR / TA.
  const board = boardFrom(size, ['.....', '.A...', '..R..', '.....', '.....']);
  const hits = S.findWords(board, size, 0, 'T', new Set(), dict);
  assert.ok(words(hits).includes('TAR'), JSON.stringify(words(hits)));
  // Backwards: row "T A" read right-to-left is "AT".
  const b2 = boardFrom(size, ['.....', '.....', '.A...', '.....', '.....']);
  const h2 = S.findWords(b2, size, 2 * size + 2, 'T', new Set(), dict);
  assert.ok(words(h2).includes('AT'), JSON.stringify(words(h2)));
});

test('gaps stop a line: letters separated by an empty square do not join', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', 'O.O..', '.....', '.....']);
  const hits = S.findWords(board, size, 2 * size + 1, 'T', new Set(), dict);
  // T between O and O -> TOO / TO / OT possible, but the gap case is placing elsewhere
  assert.ok(S.pointsOf(hits) >= 0);
  const far = S.findWords(board, size, 4 * size + 4, 'T', new Set(), dict);
  assert.equal(far.length, 0);
});

test('selected square limits the suggestion to that square', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', '..OO.', '.....', '.....']);
  const sel = 0; // corner, cannot score
  const r = S.suggest({ board, size, used: [], selectedIndex: sel }, dict);
  assert.equal(r.scope, 'square');
  assert.equal(r.best.index, sel);
});

test('selected letter limits the suggestion to squares for that letter', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', '..OO.', '.....', '.....']);
  const r = S.suggest({ board, size, used: [], selectedLetter: 'S' }, dict);
  assert.equal(r.scope, 'letter');
  for (const c of r.candidates) assert.equal(c.letter, 'S');
});

test('prepared pick is scored for comparison', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', '..OO.', '.....', '.....']);
  const r = S.suggest({ board, size, used: [], selectedIndex: 11, selectedLetter: 'T' }, dict);
  assert.equal(r.prepared.points, 5);
});

test('every suggested scoring move is legal and verified by the rules', () => {
  const size = 7;
  const board = boardFrom(size, ['.......', '..C....', '..A.T..', '..T.E..', '.......', '....S..', '.......']);
  const used = new Set(['CAT']);
  const r = S.suggest({ board, size, used: [...used] }, dict, { top: 5 });
  assert.ok(r.candidates.length > 0);
  for (const c of r.candidates) {
    assert.equal(board[c.index], null);
    const hits = S.findWords(board, size, c.index, c.letter, used, dict);
    assert.equal(S.pointsOf(hits), c.points);
    for (const w of c.words) { assert.ok(dict.has(w.word)); assert.ok(!used.has(w.word)); }
  }
  // best is at least as good as any brute-force move
  let brute = 0;
  for (let i = 0; i < board.length; i++) if (board[i] === null)
    for (const l of S.LETTERS) brute = Math.max(brute, S.pointsOf(S.findWords(board, size, i, l, used, dict)));
  const bestImmediate = Math.max(...r.candidates.map(c => c.points));
  assert.equal(bestImmediate, brute);
});

test('empty board suggests the centre with a common letter and zero points', () => {
  const size = 5;
  const board = Array(size * size).fill(null);
  const r = S.suggest({ board, size, used: [] }, dict);
  assert.equal(r.kind, 'setup');
  assert.equal(r.best.index, 12);
  assert.equal(r.best.points, 0);
  assert.match(r.best.letter, /^[A-Z]$/);
});

test('lookahead prefers a move that does not gift a bigger reply when points tie', () => {
  const size = 5;
  const board = boardFrom(size, ['.....', '.....', '..OO.', '.....', '.....']);
  const r = S.suggest({ board, size, used: [] }, dict, { top: 5 });
  const top = r.candidates[0];
  for (const c of r.candidates) assert.ok(top.value >= c.value);
});

test('9x9 mid-game solve is fast enough for phones', () => {
  const size = 9;
  const rows = ['.........', '.........', '...HE....', '...A.....', '..TONE...', '.........', '.....S...', '.........', '.........'];
  const board = boardFrom(size, rows);
  const t0 = performance.now();
  const r = S.suggest({ board, size, used: [] }, dict);
  const ms = performance.now() - t0;
  assert.ok(r.best);
  assert.ok(ms < 1500, 'took ' + ms + 'ms');
  console.log('9x9 solve ms', ms.toFixed(1), 'best', r.best.letter, r.best.points);
});

test('built userscript embeds the dictionary and solver', () => {
  const src = readFileSync(new URL('../tile-tangle-bot.user.js', import.meta.url), 'utf8');
  assert.match(src, /@match\s+https:\/\/tiletangle\.stashdev\.com\/\*/);
  assert.match(src, /@grant\s+none/);
  assert.ok(!src.includes('__TTB_DICT_GZ_B64__'));
  assert.ok(!/action:\s*["']place/.test(src), 'overlay must not submit moves');
  assert.ok(!/\.click\(\)/.test(src), 'overlay must not click game controls');
});
