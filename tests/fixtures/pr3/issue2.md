Bookmarklet too large to save as a bookmark (~226 KB), so it doesn't work
## Problem
`dist/bookmarklet.txt` is **~226 KB (226,152 chars)**. Browsers can't save a bookmark URL that long (Chrome/Edge cut it off or refuse it, Firefox and mobile Safari/Chrome are limited even further), so the saved bookmarklet gets truncated and does nothing when clicked.

## Cause
`scripts/build.mjs` inlines the whole solver, overlay and **gzipped+base64 dictionary** (`data/playable.json`, ~369 KB raw) into the bookmarklet, then `encodeURIComponent`s it, which inflates it even more.

## Expected
A short bookmarklet (**under 2,000 chars**, ideally a few hundred) that works when saved as a bookmark on desktop Chrome/Firefox/Edge and mobile Chrome/Safari.

## Suggested approach
- Make the bookmarklet a tiny **loader** that injects a `<script>` pointing at a hosted bundle (e.g. a versioned file served with the game or from a static host / jsDelivr for the repo), so the heavy code and dictionary are fetched at runtime. Check for CSP issues on `tiletangle.stashdev.com`.
- Have the build write both `dist/bookmarklet.txt` (loader) and `dist/tile-tangle-bot.bundle.js` (full body); the userscript stays self-contained.
- Avoid double-injecting if the overlay is already on the page (re-clicking should toggle or refocus it).
- Keep the README's bookmarklet instructions in sync.

## Acceptance criteria
- [ ] `npm test` passes and includes a test asserting `dist/bookmarklet.txt` length is under 2,000 chars.
- [ ] The saved bookmark opens the overlay on https://tiletangle.stashdev.com/ with suggestions working (same as the userscript).
- [ ] The userscript output and behaviour are unchanged.

