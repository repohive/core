# Tile Tangle Bot

A suggestion overlay for [Tile Tangle](https://tiletangle.stashdev.com/) (source: `stashdev-arcade/tile-tangle`). It floats on top of the game on **desktop and phone browsers**, reads the live board, and suggests the **best next letter and square** for the player. It only suggests and highlights: it never taps a square, picks a letter, drops, or passes for you.

- `tile-tangle-bot.user.js`: single-file Tampermonkey / Userscripts userscript (dictionary embedded, gzip + base64).
- `dist/bookmarklet.txt`: the same overlay as a `javascript:` bookmarklet, for phone browsers without a userscript manager.
- `src/solver.cjs`: rules-accurate solver (also used by the tests).
- `src/overlay.js`: DOM reader, floating HUD, highlights.
- `scripts/build.mjs`: rebuilds the userscript and bookmarklet (`npm run build`).

## What it reads from the game

The overlay reads the rendered page only. It does not call the room API and does not read your seat token from `sessionStorage`.

| State | Where it comes from |
| --- | --- |
| Board letters | `.board[aria-label="Game board"] button.cell`; a square counts as filled only if it has class `filled` (a picked empty square previews a letter, so its text is ignored). Board size is inferred from the cell count (5×5, 7×7, 9×9). |
| Marked square | `.cell.picked` |
| Picked letter | `.keyboard button[aria-pressed="true"]` |
| Your turn | the letter keyboard `.console .keyboard` is only rendered on your turn |
| Claimed words | `#word-stash button` text (`WORD +pts`), remembered per room so a stash search filter does not lose them |
| Round over | `.endActions` present |
| Practice / solo | scoreboard label `Practice` or a single seat |

## How the solver works

It follows `lib/game.ts` `findWords` exactly: after placing one letter in an empty square, every unclaimed word of 2+ letters from the game's own playable list (`lib/playable.json`, 45,374 words) that lies on a straight horizontal, vertical or diagonal line through the new tile, read forwards or backwards, scores its length. Each word scores once per round.

1. Candidate squares are the empty squares touching a filled square (the centre on an empty board). Every letter A–Z is tried in each.
2. Scoring moves are ranked by points. For near-best scorers it looks one move ahead: the best reply the next player could make afterwards is subtracted (skipped in solo / practice).
3. If nothing scores, it suggests a setup letter and square that gives the next player the fewest points, favouring common letters near the centre.
4. If you have marked a square, suggestions are limited to that square. If you picked only a letter, suggestions are limited to squares for that letter. If both are picked, the card also shows what your current pick would score.

The card lists the top 5 moves with points, the words formed, and what the next player could score afterwards. The suggested square gets a dashed outline with the letter, the squares of the words it would form are tinted, and the suggested key on the letter keyboard is outlined. Tap another candidate in the list to highlight that one instead.

## Overlay controls

- Starts as a small **Next: G** pill. Tap it to open the card; **–** collapses it back.
- Drag the pill or the card header with a thumb or mouse (Pointer Events, `touch-action: none`). The position is remembered.
- Before you move it, it places itself in the corner that covers the least of the board, keyboard and controls, and stays inside the screen and safe areas.
- On screens up to 480 px wide the card is compact, with the candidate list behind **Top moves**.
- Hide / show: **×** on the card, or **Alt+H** on desktop. Re-running the bookmarklet also toggles it.

## Install on desktop (Chrome, Edge, Firefox, Safari)

1. Install [Tampermonkey](https://www.tampermonkey.net/) (or Violentmonkey).
2. Open `tile-tangle-bot.user.js` from this repo (raw file) and confirm **Install**. Or create a new script and paste the file.
3. Open https://tiletangle.stashdev.com/ and start a game. The pill appears.

The script also matches `http://localhost:3000/*` and `http://127.0.0.1:3000/*` for local development.

## Install on a phone

**Firefox for Android:** install the Tampermonkey add-on from the Firefox Add-ons menu, open the raw `tile-tangle-bot.user.js`, and tap Install.

**Safari on iPhone / iPad:** install the **Userscripts** app from the App Store, enable it under Settings → Apps → Safari → Extensions, allow it for `tiletangle.stashdev.com`, and save `tile-tangle-bot.user.js` into the Userscripts folder (Files app). Then open the game in Safari.

**Kiwi Browser or Edge on Android:** install Tampermonkey from the Chrome Web Store (Kiwi) or the Edge add-ons store, then install the userscript as on desktop.

**Any phone browser, no extension (bookmarklet):**
1. Copy the full contents of `dist/bookmarklet.txt` (it starts with `javascript:`).
2. Create a bookmark for any page, edit it, and paste the copied text as the bookmark URL. Name it "TT Bot".
3. Open https://tiletangle.stashdev.com/, then open that bookmark (on iPhone: tap the address bar, type "TT Bot", and pick the bookmark; on Android Chrome: type "TT Bot" in the address bar and tap it). The pill appears. Run it again to hide or show it.

The bookmarklet is about 226 KB because it carries the whole word list, so it works offline once saved. Some browsers shorten very long pasted bookmark URLs; if the overlay does not appear, use a userscript manager instead.

## Development

```sh
npm run build   # writes tile-tangle-bot.user.js and dist/bookmarklet.txt
npm test        # node --test: solver tests + headless Chrome overlay smoke test
```

The browser smoke test uses `playwright-core` and Google Chrome if they are present (override the path with `PLAYWRIGHT_CORE`); otherwise it is skipped.

## Word list attribution

`data/playable.json` is copied from `stashdev-arcade/tile-tangle`. It is derived from the public-domain ENABLE list and Princeton WordNet 3.0; see `data/LEXICON-NOTICE.txt` and `data/WORDNET-LICENSE.txt`.
