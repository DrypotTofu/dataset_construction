/* Static check: every $('id') / getElementById('id') used by the frontend
 * exists in index.html (catches picker/dialog id typos without a browser).
 *
 * Usage:  node tools/probes/check_dom_ids.mjs
 */
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const staticDir = resolve(here, '..', '..', 'src', 'interfaces', 'web', 'static');
const html = readFileSync(resolve(staticDir, 'index.html'), 'utf8');
const scripts = [...html.matchAll(/<script\b[^>]*\bsrc="([^"]+)"/g)].map((match) => match[1]);
if (!scripts.includes('app.js') || !scripts.includes('workbench/index.js')) {
  console.error('Missing main or workbench script in index.html');
  process.exit(1);
}

const htmlIds = new Set([...html.matchAll(/\sid=(['"])([^'"]+)\1/g)].map((m) => m[2]));
const used = new Set();
for (const script of scripts) {
  const js = readFileSync(resolve(staticDir, script), 'utf8');
  for (const match of js.matchAll(/(?<![\w$])\$\((['"])([^'"]+)\1\)/g)) used.add(match[2]);
  for (const match of js.matchAll(/getElementById\((['"])([^'"]+)\1\)/g)) used.add(match[2]);
}

const missing = [...used].filter((id) => !htmlIds.has(id)).sort();
const unused = [...htmlIds].filter((id) => !used.has(id)).sort();

console.log(`html ids: ${htmlIds.size}   js lookups: ${used.size}`);
if (missing.length) console.log('MISSING in index.html:', missing.join(', '));
if (unused.length) console.log('(note) html ids never looked up:', unused.join(', '));
if (missing.length) process.exit(1);
console.log('DOM id check OK');
