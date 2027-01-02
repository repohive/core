// Builds tile-tangle-bot.user.js and dist/bookmarklet.txt from src/ + data/playable.json.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { gzipSync } from 'node:zlib';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const VERSION = '1.0.0';
const playable = JSON.parse(readFileSync(join(root, 'data/playable.json'), 'utf8'));
const gz = gzipSync(Buffer.from(JSON.stringify(playable)), { level: 9 }).toString('base64');

const header = `// ==UserScript==
// @name         Tile Tangle Bot — next-letter suggestion overlay
// @namespace    https://github.com/stashdev-arcade/tile-tangle-bot
// @version      ${VERSION}
// @description  Floating, draggable helper for Tile Tangle (desktop + phone browsers). Reads the live board and suggests the best next letter and square. Suggestions only; never plays for you.
// @author       stashdev-arcade
// @match        https://tiletangle.stashdev.com/*
// @match        http://localhost:3000/*
// @match        http://127.0.0.1:3000/*
// @match        http://localhost:3037/*
// @run-at       document-idle
// @grant        none
// @noframes
// ==/UserScript==
`;

const solver = readFileSync(join(root, 'src/solver.cjs'), 'utf8');
const overlay = readFileSync(join(root, 'src/overlay.js'), 'utf8').replace('__TTB_DICT_GZ_B64__', gz);
const body = `(function () {\n'use strict';\n${solver}\n${overlay}\n})();\n`;
const userscript = header + body;
mkdirSync(join(root, 'dist'), { recursive: true });
writeFileSync(join(root, 'tile-tangle-bot.user.js'), userscript);

const bookmarklet = 'javascript:' + encodeURIComponent(body);
writeFileSync(join(root, 'dist/bookmarklet.txt'), bookmarklet + '\n');
console.log('userscript bytes', Buffer.byteLength(userscript));
console.log('bookmarklet chars', bookmarklet.length);
console.log('words', playable.trim().split(' ').length);
