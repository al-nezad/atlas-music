// B1 node runner: runs the real frontend/renderer/estimate.js (optionally with constants substituted
// in its source text) over a batch of line_synced lines.
// usage: node est_runner.mjs <cases.json> <out.json> [overrides.json]
//   cases.json: [{lines:[{text,start_ms,end_ms}]}]   out.json: [[ [start_ms...] per line ] per case]
//   overrides.json: {"configs":[{"MS_PER_SYLLABLE":600,...}, ...]} -> out = [ per config: cases result ]
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { pathToFileURL, fileURLToPath } from 'node:url';
import path from 'node:path';

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, '..', '..');
const srcPath = path.join(root, 'frontend', 'renderer', 'estimate.js');
const tmpDir = path.join(root, '.eval', 'tmp');

const [casesPath, outPath, ovPath] = process.argv.slice(2);
const cases = JSON.parse(readFileSync(casesPath, 'utf8'));
const configs = ovPath ? JSON.parse(readFileSync(ovPath, 'utf8')).configs : [null];

async function load(ov, k) {
  if (!ov) return import(pathToFileURL(srcPath).href);
  let src = readFileSync(srcPath, 'utf8');
  for (const [name, val] of Object.entries(ov)) {
    if (name.startsWith('_')) continue;
    const re = new RegExp(`const ${name} = [^;]+;`);
    if (!re.test(src)) throw new Error(`constant ${name} not found in estimate.js`);
    src = src.replace(re, `const ${name} = ${JSON.stringify(val)};`);
  }
  if (ov.__body__) src += '\n' + ov.__body__;  // optional extra code (e.g. replacement function)
  mkdirSync(tmpDir, { recursive: true });
  const p = path.join(tmpDir, `estimate_cfg_${process.pid}_${k}.mjs`);
  writeFileSync(p, src);
  return import(pathToFileURL(p).href);
}

const all = [];
for (let k = 0; k < configs.length; k++) {
  const mod = await load(configs[k], k);
  if (configs[k] && configs[k].__songfn__) {  // whole-song estimator: fn(lines) -> [[{start_ms}...]...]
    const sf = mod[configs[k].__songfn__];
    all.push(cases.map((c) => sf(c.lines.map((l) => ({ text: l.text, start_ms: l.start_ms, end_ms: l.end_ms }))).map((ws) => ws.map((w) => w.start_ms))));
    continue;
  }
  const fn = configs[k] && configs[k].__fn__ ? mod[configs[k].__fn__] : mod.estimateWordTimes;
  all.push(cases.map((c) => c.lines.map((l) => fn({ text: l.text, start_ms: l.start_ms, end_ms: l.end_ms }).map((w) => w.start_ms))));
}
writeFileSync(outPath, JSON.stringify(ovPath ? all : all[0]));
