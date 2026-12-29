import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { launchHeadlessChrome } from './chrome.mjs';
import { verifyEngineCache } from './engine-fetch.mjs';

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.htm': 'text/html; charset=utf-8',
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.wasm': 'application/wasm',
  '.css': 'text/css; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.svg': 'image/svg+xml',
  '.ttf': 'font/ttf',
  '.otf': 'font/otf',
  '.ttc': 'font/collection',
};

function buildIndexHtml(info) {
  // Exact options from booxtiles.com web client (ex() / rx() / displayMetrics for Picco 480x800 @ 96 dpi).
  return `<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>OPUB Offline Converter Engine</title></head>
<body>
<script type="module">
import * as eng from '/${info.engineJsPath}';

const displayMetrics = {
  density: 1, densityDpi: 96, height: 800, scaledDensity: 1, width: 480, xDpi: 96, yDpi: 96,
};
const covers = {
  imageOptions: [
    { type: 1, pixelFormat: 0, channelDepth: 3, packedStorage: 1, ditherMode: 0, width: 480, height: 800 },
    { type: 2, pixelFormat: 0, channelDepth: 0, packedStorage: 1, ditherMode: 3, width: 256, height: 384 },
    { type: 3, pixelFormat: 0, channelDepth: 0, packedStorage: 1, ditherMode: 3, width: 176, height: 264 },
    { type: 4, pixelFormat: 0, channelDepth: 0, packedStorage: 1, ditherMode: 3, width: 128, height: 192 },
  ],
};
const bookImageOptions = [
  { type: 1, pixelFormat: 0, channelDepth: 3, packedStorage: 1, ditherMode: 0, width: 480, height: 800, contrast: 1, brightness: 0 },
];

eng.configureEnginejsAssets({
  workerUrl: '/${info.staticDir}/${info.workerFile}',
  staticBaseUrl: '/${info.staticDir}/',
  staticManifestUrl: '/${info.staticDir}/static-manifest.json',
});

window.opubConvertOne = async (fileName, b64) => {
  window.__opubOut = null;
  const raw = atob(b64);
  const bytes = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
  const dm = new eng.DocumentManager();
  const doc = await dm.document(fileName, true, bytes);
  try {
    await doc.openDocument({ displayMetrics });
    const outName = fileName.replace(/\\.[^.]+$/, '') + '.opub';
    const res = await doc.convertToReflowNano(
      { output: { path: '/work/out/' + outName }, covers, bookImageOptions },
      (p) => window.opubProgress(JSON.stringify(p)), // { current, total } sections
    );
    if (!res || !res.success || !(res.output instanceof Uint8Array) || res.output.byteLength === 0) {
      return JSON.stringify({ ok: false, error: (res && res.error) ? String(res.error) : 'engine returned empty output' });
    }
    window.__opubOut = res.output;
    return JSON.stringify({ ok: true, size: res.output.byteLength });
  } catch (err) {
    return JSON.stringify({ ok: false, error: (err && err.stack) ? String(err.stack) : String(err) });
  } finally {
    try { await doc.destroy(); } catch (e) {}
  }
};

window.opubGetChunk = (start, len) => {
  const src = window.__opubOut;
  if (!src) return '';
  const slice = src.subarray(start, Math.min(src.length, start + len));
  let s = '';
  for (let i = 0; i < slice.length; i += 32768) {
    s += String.fromCharCode.apply(null, slice.subarray(i, i + 32768));
  }
  return btoa(s);
};

window.__opubReady = true;
</script>
</body>
</html>
`;
}

async function startLocalServer(engineDir, info, logRequests) {
  const root = path.resolve(engineDir);
  const indexHtml = Buffer.from(buildIndexHtml(info), 'utf8');
  const requests = logRequests || [];

  const server = http.createServer((req, res) => {
    const urlPath = decodeURIComponent((req.url || '/').split('?')[0]);
    requests.push(urlPath);
    if (urlPath === '/' || urlPath === '/index.html') {
      res.writeHead(200, {
        'Content-Type': 'text/html; charset=utf-8',
        'Content-Length': indexHtml.length,
        'Cache-Control': 'no-store',
      });
      res.end(indexHtml);
      return;
    }
    const rel = path.normalize(urlPath).replace(/^([/\\]+|\.\.(\/|\\|$))+/, '');
    const file = path.join(root, rel);
    if (!file.startsWith(root + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
      res.writeHead(404, { 'Content-Type': 'text/plain' });
      res.end('not found');
      return;
    }
    const ext = path.extname(file).toLowerCase();
    const size = fs.statSync(file).size;
    res.writeHead(200, {
      'Content-Type': MIME[ext] || 'application/octet-stream',
      'Content-Length': size,
      'Cache-Control': 'public, max-age=3600',
    });
    fs.createReadStream(file).pipe(res);
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  // Use "localhost" (not 127.0.0.1) so Chrome treats it as a secure context (crypto.subtle, Cache API, IDBFS).
  const origin = `http://localhost:${port}`;
  return {
    server,
    origin,
    close: () => new Promise((resolve) => server.close(resolve)),
  };
}

async function waitForPageFlag(cdp, expression, timeoutMs = 30000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    const r = await cdp.send('Runtime.evaluate', { expression, returnByValue: true });
    if (r.result && r.result.value === true) return;
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`Timed out waiting for page condition: ${expression}`);
}

/**
 * Convert EPUB files to OPUB using a locally mirrored Boox WASM engine, fully offline.
 *
 * @param {Array<{inputPath: string, outputPath: string}>} jobs
 * @param {object} options
 */
export async function convertJobsOffline(jobs, {
  engineDir = 'engine-cache',
  chromePath,
  onProgress = () => {},
} = {}) {
  const check = await verifyEngineCache(engineDir);
  if (!check.ok) throw new Error(check.reason);
  const { info } = check;

  const httpRequests = [];
  const blockedExternal = [];
  const consoleErrors = [];

  const local = await startLocalServer(engineDir, info, httpRequests);
  const browser = await launchHeadlessChrome({ chromePath, offline: true });

  try {
    const { cdp } = browser;
    await cdp.send('Page.enable');
    await cdp.send('Runtime.enable');
    await cdp.send('Network.enable');
    await cdp.send('Runtime.addBinding', { name: 'opubProgress' });

    // Second layer of offline enforcement: abort any non-localhost request that Chrome tries to make.
    await cdp.send('Fetch.enable', { patterns: [{ urlPattern: '*' }] });
    cdp.on('Fetch.requestPaused', (params) => {
      const u = params.request.url;
      let allowed = false;
      try {
        const parsed = new URL(u);
        allowed = parsed.hostname === 'localhost' || parsed.hostname === '127.0.0.1' || parsed.protocol === 'data:' || parsed.protocol === 'blob:';
      } catch {
        allowed = u.startsWith('about:');
      }
      if (allowed) {
        cdp.send('Fetch.continueRequest', { requestId: params.requestId }).catch(() => {});
      } else {
        blockedExternal.push(u);
        cdp.send('Fetch.failRequest', { requestId: params.requestId, errorReason: 'InternetDisconnected' }).catch(() => {});
      }
    });

    cdp.on('Runtime.consoleAPICalled', (params) => {
      if (params.type === 'error') {
        consoleErrors.push(params.args.map((a) => a.value ?? a.description ?? '').join(' '));
      }
    });

    await cdp.send('Page.navigate', { url: `${local.origin}/index.html` });
    await waitForPageFlag(cdp, 'window.__opubReady === true', 30000);

    let converting = 0;
    cdp.on('Runtime.bindingCalled', ({ name, payload }) => {
      if (name !== 'opubProgress') return;
      const { current, total } = JSON.parse(payload);
      onProgress({ index: converting, total: jobs.length, phase: 'progress', sectionsDone: current, sections: total });
    });

    const results = [];
    for (let i = 0; i < jobs.length; i++) {
      const job = jobs[i];
      converting = i;
      const inputName = path.basename(job.inputPath);
      const bytes = fs.readFileSync(job.inputPath);
      onProgress({ index: i, total: jobs.length, phase: 'start', file: inputName, bytes: bytes.length });

      // Send input in 4 MiB base64 pieces to stay comfortably inside CDP message limits.
      const CHUNK_IN = 4 * 1024 * 1024;
      await cdp.send('Runtime.evaluate', { expression: 'window.__inParts = []', returnByValue: true });
      for (let off = 0; off < bytes.length; off += CHUNK_IN) {
        const part = bytes.subarray(off, Math.min(bytes.length, off + CHUNK_IN)).toString('base64');
        const r = await cdp.send('Runtime.evaluate', {
          expression: `window.__inParts.push(${JSON.stringify(part)}), true`,
          returnByValue: true,
        });
        if (!r.result || r.result.value !== true) throw new Error('Failed to stage input bytes in browser');
      }

      const t0 = Date.now();
      const evalRes = await cdp.send('Runtime.evaluate', {
        expression: `(async () => {
          const parts = window.__inParts.map(s => Uint8Array.from(atob(s), c => c.charCodeAt(0)));
          window.__inParts = null;
          const total = parts.reduce((n, p) => n + p.length, 0);
          const all = new Uint8Array(total);
          let o = 0;
          for (const p of parts) { all.set(p, o); o += p.length; }
          let bin = '';
          for (let i = 0; i < all.length; i += 32768) bin += String.fromCharCode.apply(null, all.subarray(i, i + 32768));
          return await window.opubConvertOne(${JSON.stringify(inputName)}, btoa(bin));
        })()`,
        awaitPromise: true,
        returnByValue: true,
      });
      if (evalRes.exceptionDetails) {
        throw new Error(`Conversion script exception for ${inputName}: ${JSON.stringify(evalRes.exceptionDetails)}`);
      }
      const summary = JSON.parse(evalRes.result.value);
      if (!summary.ok) {
        onProgress({ index: i, total: jobs.length, phase: 'error', file: inputName, error: summary.error });
        results.push({ ...job, ok: false, error: summary.error });
        continue;
      }

      const outChunks = [];
      const CHUNK_OUT = 4 * 1024 * 1024;
      for (let off = 0; off < summary.size; off += CHUNK_OUT) {
        const r = await cdp.send('Runtime.evaluate', {
          expression: `window.opubGetChunk(${off}, ${CHUNK_OUT})`,
          returnByValue: true,
        });
        outChunks.push(Buffer.from(r.result.value || '', 'base64'));
      }
      const outBuf = Buffer.concat(outChunks);

      // Sanity check: FlatBuffers root at u32(0) has inline "BFPE" at field 0.
      if (outBuf.length < 64 || outBuf.subarray(44, 48).toString('ascii') !== 'BFPE') {
        const err = 'Output does not have expected BFPE FlatBuffers signature';
        onProgress({ index: i, total: jobs.length, phase: 'error', file: inputName, error: err });
        results.push({ ...job, ok: false, error: err });
        continue;
      }

      fs.mkdirSync(path.dirname(job.outputPath), { recursive: true });
      fs.writeFileSync(job.outputPath, outBuf);
      const elapsedMs = Date.now() - t0;
      onProgress({ index: i, total: jobs.length, phase: 'done', file: inputName, outFile: job.outputPath, size: outBuf.length, elapsedMs });
      results.push({ ...job, ok: true, size: outBuf.length, elapsedMs });
    }

    return { results, blockedExternal, httpRequests, consoleErrors, origin: local.origin };
  } finally {
    await browser.cleanup();
    await local.close();
  }
}
