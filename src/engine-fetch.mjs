import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

export const DEFAULT_ENGINE_DIR = 'engine-cache';
export const DEFAULT_SOURCE_ORIGIN = 'https://www.booxtiles.com';

const QUIET_MS = 60_000;

async function fetchBuffer(url, onBytes = () => {}) {
  // Give up when nothing arrives for a while, not on total time: slow connections need minutes for the 37 MB WASM.
  const quiet = new AbortController();
  const timer = setTimeout(() => quiet.abort(new Error(`No data for ${QUIET_MS / 1000}s from ${url}`)), QUIET_MS);
  try {
    const res = await fetch(url, { redirect: 'follow', signal: quiet.signal });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} while fetching ${url}`);
    }
    const parts = [];
    for await (const part of res.body ?? []) {
      timer.refresh();
      parts.push(part);
      onBytes(part.length);
    }
    return Buffer.concat(parts);
  } finally {
    clearTimeout(timer);
  }
}

async function mapLimit(items, limit, fn) {
  const results = new Array(items.length);
  let next = 0;
  async function worker() {
    while (next < items.length) {
      const i = next++;
      results[i] = await fn(items[i], i);
    }
  }
  const workers = Array.from({ length: Math.min(limit, items.length) }, () => worker());
  await Promise.all(workers);
  return results;
}

function sha1Hex(buf) {
  return crypto.createHash('sha1').update(buf).digest('hex');
}

export function loadEngineInfo(engineDir = DEFAULT_ENGINE_DIR) {
  const infoPath = path.join(engineDir, 'engine-info.json');
  if (!fs.existsSync(infoPath)) return null;
  try {
    return JSON.parse(fs.readFileSync(infoPath, 'utf8'));
  } catch {
    return null;
  }
}

export async function verifyEngineCache(engineDir = DEFAULT_ENGINE_DIR) {
  const info = loadEngineInfo(engineDir);
  if (!info) {
    return { ok: false, reason: `No engine cache found at ${engineDir}. Run "opub fetch-engine" once while online.` };
  }
  if (!Array.isArray(info.files) || info.files.length === 0) {
    return { ok: false, reason: 'engine-info.json is invalid or lists no files.' };
  }
  for (const rel of info.files) {
    const p = path.join(engineDir, rel);
    if (!fs.existsSync(p) || !fs.statSync(p).isFile()) {
      return { ok: false, reason: `Missing cached engine file: ${rel}` };
    }
  }
  if (info.wasmPath && info.wasmSha1) {
    const wasmBytes = fs.readFileSync(path.join(engineDir, info.wasmPath));
    const actual = sha1Hex(wasmBytes);
    if (actual !== info.wasmSha1) {
      return { ok: false, reason: `WASM SHA-1 mismatch in cache (${actual} != ${info.wasmSha1}). Re-run fetch-engine.` };
    }
  }
  return { ok: true, info };
}

export async function fetchEngine({
  engineDir = DEFAULT_ENGINE_DIR,
  sourceOrigin = DEFAULT_SOURCE_ORIGIN,
  includeFonts = true,
  onLog = console.log,
  onBytes = () => {},
} = {}) {
  const get = (url) => fetchBuffer(url, onBytes);
  const origin = sourceOrigin.replace(/\/+$/, '');
  onLog(`Discovering current engine build from ${origin} ...`);

  const indexHtml = (await get(`${origin}/`)).toString('utf8');
  const mainJsMatch = indexHtml.match(/\/assets\/index-[A-Za-z0-9_-]+\.js/);
  if (!mainJsMatch) throw new Error('Could not find /assets/index-*.js in booxtiles.com HTML');
  const mainJsPath = mainJsMatch[0];
  const mainJs = (await get(origin + mainJsPath)).toString('utf8');

  const engineJsName = (mainJs.match(/enginejs\.es-[A-Za-z0-9_-]+\.js/) || [])[0];
  if (!engineJsName) throw new Error('Could not find enginejs.es-*.js reference in index bundle');

  // _virtual_enginejs-worker-*.js is referenced via dynamic import("./_virtual_enginejs-worker-*.js")
  const workerConstName = (mainJs.match(/_virtual_enginejs-worker-[A-Za-z0-9_-]+\.js/) || [])[0];

  const assetFiles = new Map(); // relative path under engineDir -> URL
  assetFiles.set(`assets/${engineJsName}`, `${origin}/assets/${engineJsName}`);
  if (workerConstName) {
    assetFiles.set(`assets/${workerConstName}`, `${origin}/assets/${workerConstName}`);
  }

  // vendor-base and __vite-browser-external are relative imports of enginejs.es
  const engineJsBuf = await get(`${origin}/assets/${engineJsName}`);
  const engineJsCode = engineJsBuf.toString('utf8');
  fs.mkdirSync(path.join(engineDir, 'assets'), { recursive: true });
  fs.writeFileSync(path.join(engineDir, 'assets', engineJsName), engineJsBuf);

  const vendorNames = new Set();
  for (const m of indexHtml.matchAll(/vendor-base-[A-Za-z0-9_-]+\.js/g)) vendorNames.add(m[0]);
  for (const m of engineJsCode.matchAll(/vendor-base-[A-Za-z0-9_-]+\.js/g)) vendorNames.add(m[0]);
  for (const name of vendorNames) {
    assetFiles.set(`assets/${name}`, `${origin}/assets/${name}`);
  }
  for (const m of engineJsCode.matchAll(/__vite-browser-external-[A-Za-z0-9_-]+\.js/g)) {
    assetFiles.set(`assets/${m[0]}`, `${origin}/assets/${m[0]}`);
  }

  // Worker + static directory
  let staticDir = 'enginejs-static';
  let workerFile = null;
  if (workerConstName) {
    const wcCode = (await get(`${origin}/assets/${workerConstName}`)).toString('utf8');
    workerFile = (wcCode.match(/["'](fileWorker-[A-Za-z0-9_-]+\.js)["']/) || [])[1];
    const sd = (wcCode.match(/["'](enginejs-static)["']/) || [])[1];
    if (sd) staticDir = sd;
  }
  if (!workerFile) {
    workerFile = (engineJsCode.match(/["'](fileWorker-[A-Za-z0-9_-]+\.js)["']/) || [])[1];
  }
  if (!workerFile) throw new Error('Could not determine fileWorker-*.js filename');

  onLog(`Engine JS: ${engineJsName}`);
  onLog(`Worker:    ${staticDir}/${workerFile}`);

  const workerBuf = await get(`${origin}/${staticDir}/${workerFile}`);
  const workerCode = workerBuf.toString('utf8');
  assetFiles.set(`${staticDir}/${workerFile}`, `${origin}/${staticDir}/${workerFile}`);

  const docFactoryName = (workerCode.match(/documentFactory-[A-Za-z0-9_-]+\.js/) || [])[0];
  if (!docFactoryName) throw new Error('Could not find documentFactory-*.js import inside worker script');
  assetFiles.set(`${staticDir}/${docFactoryName}`, `${origin}/${staticDir}/${docFactoryName}`);

  const docFactoryCode = (await get(`${origin}/${staticDir}/${docFactoryName}`)).toString('utf8');
  const wasmName = (docFactoryCode.match(/["'](engine_sdk-[a-f0-9]+\.wasm)["']/) || [])[1];
  const wasmSha1 = (docFactoryCode.match(/WASM_SHA1\s*=\s*["']([0-9a-f]{40})["']/) || [])[1];
  if (!wasmName) throw new Error('Could not find hashed engine_sdk-*.wasm filename in documentFactory');

  assetFiles.set(`${staticDir}/static-manifest.json`, `${origin}/${staticDir}/static-manifest.json`);
  assetFiles.set(`${staticDir}/${wasmName}`, `${origin}/${staticDir}/${wasmName}`);

  // Download all non-WASM asset files
  const nonWasmEntries = [...assetFiles.entries()].filter(([, url]) => !url.endsWith('.wasm'));
  onLog(`Downloading ${nonWasmEntries.length} JS/JSON loader files ...`);
  await mapLimit(nonWasmEntries, 8, async ([rel, url]) => {
    const buf = await get(url);
    const dest = path.join(engineDir, rel);
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.writeFileSync(dest, buf);
  });

  // Download WASM and verify SHA-1 against pinned fingerprint
  onLog(`Downloading layout engine WASM (${wasmName}) ...`);
  const wasmBuf = await get(`${origin}/${staticDir}/${wasmName}`);
  const actualSha1 = sha1Hex(wasmBuf);
  if (wasmSha1 && actualSha1 !== wasmSha1) {
    throw new Error(`WASM SHA-1 mismatch: got ${actualSha1}, expected ${wasmSha1}. Refusing to cache corrupted engine.`);
  }
  const wasmRel = `${staticDir}/${wasmName}`;
  fs.writeFileSync(path.join(engineDir, wasmRel), wasmBuf);
  onLog(`WASM verified (SHA-1 ${actualSha1}, ${wasmBuf.length} bytes uncompressed).`);

  // Download static resources (fonts, hyphenation dictionaries, OpenCC, CSS norms, default cover, etc.)
  const manifest = JSON.parse(fs.readFileSync(path.join(engineDir, `${staticDir}/static-manifest.json`), 'utf8'));
  const entries = includeFonts
    ? manifest
    : manifest.filter((e) => !String(e.vfsPath || '').startsWith('/root/fonts/'));

  onLog(`Downloading ${entries.length} static resources (fonts, dictionaries, CSS normalization, cover template) ...`);
  await mapLimit(entries, 8, async (entry) => {
    const url = `${origin}/${staticDir}/${entry.file}`;
    const rel = `${staticDir}/${entry.file}`;
    const buf = await get(url);
    const dest = path.join(engineDir, rel);
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.writeFileSync(dest, buf);
    assetFiles.set(rel, url);
  });

  const allFiles = [...assetFiles.keys()].sort();
  const totalBytes = allFiles.reduce((sum, rel) => sum + fs.statSync(path.join(engineDir, rel)).size, 0);
  const info = {
    version: 1,
    fetchedAt: new Date().toISOString(),
    sourceOrigin: origin,
    staticDir,
    workerFile,
    docFactoryFile: docFactoryName,
    engineJsFile: engineJsName,
    engineJsPath: `assets/${engineJsName}`,
    wasmPath: wasmRel,
    wasmSha1: actualSha1,
    wasmBytes: wasmBuf.length,
    includeFonts,
    fileCount: allFiles.length,
    totalBytes,
    files: allFiles,
  };
  fs.writeFileSync(path.join(engineDir, 'engine-info.json'), JSON.stringify(info, null, 2) + '\n');
  onLog(`Engine mirror ready at ${path.resolve(engineDir)} (${allFiles.length} files, ${(totalBytes / 1024 / 1024).toFixed(1)} MB).`);
  return info;
}
