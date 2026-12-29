#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { fetchEngine, verifyEngineCache, DEFAULT_ENGINE_DIR } from '../src/engine-fetch.mjs';
import { convertJobsOffline } from '../src/offline-runner.mjs';
import { pingPicco, discoverPicco, pushFileToPicco } from '../src/push.mjs';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, '..');
const INSPECTOR = path.join(REPO_ROOT, 'tools', 'opub_inspect.py');

const HELP = `
opub — Offline EPUB -> BOOX Picco OPUB converter

USAGE:
  node bin/opub.mjs fetch-engine [options]
      Download and mirror Boox's official WASM layout engine from booxtiles.com once
      while online (about 65 MB uncompressed; verifies pinned WASM SHA-1).

  node bin/opub.mjs convert <epub...|dir...> [options]
      Convert EPUB files to OPUB 100% offline using the mirrored engine and headless Chrome.

  node bin/opub.mjs status [--engine-dir DIR]
      Check that the local engine mirror is present and its WASM passes SHA-1 verification.

  node bin/opub.mjs push <opub...> (--host IP | --discover) [options]
      Send .opub files to a Picco on the same local Wi-Fi/LAN (no internet needed) while
      the Picco's "Transfer" screen is open. Uses POST /upload?fileType=0 on port 80.

  node bin/opub.mjs inspect <opub...> [options]
      Inspect .opub metadata, TOC, spine sections, text runs and cover images.
      Extra flags are passed through to tools/opub_inspect.py (e.g. --extract DIR, --json).
      Compare two .opub files:
        node bin/opub.mjs inspect --compare reference.opub converted.opub

OPTIONS FOR fetch-engine:
  --engine-dir DIR     Where to store the engine mirror (default: engine-cache/)
  --source URL         Source origin (default: https://www.booxtiles.com)
  --no-fonts           Skip mirroring bundled fonts in static-manifest.json
  --progress           Also print "progress <bytes>" lines while downloading (used by the GUI)

OPTIONS FOR convert:
  --engine-dir DIR     Engine mirror directory (default: engine-cache/)
  --out-dir DIR        Output directory for .opub files (default: output/)
  --chrome PATH        Path to Chrome/Chromium/Edge binary (or set CHROME_PATH)
  --force              Overwrite existing output files
  --progress           Also print "progress <sections done> <total>" lines (used by the GUI)

OPTIONS FOR push:
  --host IP            Picco IP address (shown on the Picco's Transfer screen)
  --discover           Scan local /24 subnets for a Picco HTTP server (HEAD /ping)
  --port N             Picco HTTP port (default: 80)
  --file-type N        0=book (default), 1=image, 2=font
`;

function parseArgs(argv) {
  const flags = {};
  const positional = [];
  const boolFlags = new Set(['no-fonts', 'progress', 'force', 'discover', 'help', 'h']);
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const eq = a.indexOf('=');
      if (eq !== -1) {
        flags[a.slice(2, eq)] = a.slice(eq + 1);
      } else {
        const key = a.slice(2);
        if (boolFlags.has(key)) {
          flags[key] = true;
        } else {
          const val = argv[i + 1];
          if (val === undefined) throw new Error(`Missing value for --${key}`);
          flags[key] = val;
          i++;
        }
      }
    } else {
      positional.push(a);
    }
  }
  return { flags, positional };
}

function collectEpubs(inputs) {
  const out = [];
  for (const input of inputs) {
    if (!fs.existsSync(input)) throw new Error(`Input path not found: ${input}`);
    const st = fs.statSync(input);
    if (st.isDirectory()) {
      const entries = fs.readdirSync(input, { withFileTypes: true });
      for (const e of entries) {
        if (e.name.startsWith('.') || e.name === '__MACOSX') continue;
        const full = path.join(input, e.name);
        if (e.isDirectory()) {
          out.push(...collectEpubs([full]));
        } else if (e.isFile() && e.name.toLowerCase().endsWith('.epub')) {
          out.push(path.resolve(full));
        }
      }
    } else if (st.isFile()) {
      out.push(path.resolve(input));
    }
  }
  // De-duplicate while preserving order
  return [...new Set(out)];
}

function runInspector(args) {
  for (const py of ['python3', 'python']) {
    const r = spawnSync(py, [INSPECTOR, ...args], { stdio: 'inherit' });
    if (r.error && r.error.code === 'ENOENT') continue;
    process.exitCode = r.status ?? 1;
    return;
  }
  console.error('Python 3 is required for inspect (could not find python3 or python in PATH).');
  process.exitCode = 1;
}

async function main() {
  const [cmd, ...rest] = process.argv.slice(2);
  if (!cmd || cmd === '--help' || cmd === '-h' || cmd === 'help') {
    console.log(HELP);
    return;
  }

  if (cmd === 'fetch-engine') {
    const { flags } = parseArgs(rest);
    let bytes = 0;
    let printed = 0;
    await fetchEngine({
      engineDir: flags['engine-dir'] || DEFAULT_ENGINE_DIR,
      sourceOrigin: flags.source || 'https://www.booxtiles.com',
      includeFonts: !flags['no-fonts'],
      onLog: (m) => console.log(m),
      onBytes: (n) => {
        bytes += n;
        if (flags.progress && Date.now() - printed > 250) {
          printed = Date.now();
          console.log(`progress ${bytes}`);
        }
      },
    });
    return;
  }

  if (cmd === 'status') {
    const { flags } = parseArgs(rest);
    const dir = flags['engine-dir'] || DEFAULT_ENGINE_DIR;
    const check = await verifyEngineCache(dir);
    if (!check.ok) {
      console.log(`Engine cache NOT ready: ${check.reason}`);
      process.exitCode = 1;
      return;
    }
    const info = check.info;
    console.log(`Engine cache OK at ${path.resolve(dir)}`);
    console.log(`  Engine JS:    ${info.engineJsPath}`);
    console.log(`  Worker:       ${info.staticDir}/${info.workerFile}`);
    console.log(`  WASM:         ${info.wasmPath} (${info.wasmBytes} bytes)`);
    console.log(`  WASM SHA-1:   ${info.wasmSha1} (verified)`);
    console.log(`  Mirrored at:  ${info.fetchedAt} from ${info.sourceOrigin}`);
    console.log(`  Files:        ${info.fileCount} (${(info.totalBytes / 1024 / 1024).toFixed(1)} MB)`);
    return;
  }

  if (cmd === 'convert') {
    const { flags, positional } = parseArgs(rest);
    if (positional.length === 0) {
      console.error('No EPUB files or directories given.\n' + HELP);
      process.exitCode = 2;
      return;
    }
    const epubs = collectEpubs(positional);
    if (epubs.length === 0) {
      console.error('No .epub files found in the given paths.');
      process.exitCode = 1;
      return;
    }
    const engineDir = flags['engine-dir'] || DEFAULT_ENGINE_DIR;
    const outDir = flags['out-dir'] || 'output';
    const force = Boolean(flags.force);

    const jobs = [];
    for (const epub of epubs) {
      const stem = path.basename(epub, path.extname(epub));
      const outPath = path.join(outDir, `${stem}.opub`);
      if (!force && fs.existsSync(outPath) && fs.statSync(outPath).size > 0) {
        console.log(`Skip (exists, use --force to overwrite): ${outPath}`);
        continue;
      }
      jobs.push({ inputPath: epub, outputPath: outPath });
    }

    if (jobs.length === 0) {
      console.log('Nothing to do.');
      return;
    }

    console.log(`Converting ${jobs.length} book(s) OFFLINE with mirrored engine in ${engineDir} ...`);
    const t0 = Date.now();
    const { results, blockedExternal } = await convertJobsOffline(jobs, {
      engineDir,
      chromePath: flags.chrome,
      onProgress: (ev) => {
        if (ev.phase === 'start') {
          console.log(`[${ev.index + 1}/${ev.total}] Converting ${ev.file} (${(ev.bytes / 1024 / 1024).toFixed(2)} MB) ...`);
        } else if (ev.phase === 'progress') {
          if (flags.progress) console.log(`progress ${ev.sectionsDone} ${ev.sections}`);
        } else if (ev.phase === 'done') {
          console.log(`  -> OK ${ev.outFile} (${(ev.size / 1024 / 1024).toFixed(2)} MB in ${(ev.elapsedMs / 1000).toFixed(2)}s)`);
        } else if (ev.phase === 'error') {
          console.error(`  -> FAILED ${ev.file}: ${ev.error}`);
        }
      },
    });

    console.log(`Finished in ${((Date.now() - t0) / 1000).toFixed(2)}s.`);
    if (blockedExternal.length > 0) {
      console.log(`Offline guard blocked ${blockedExternal.length} non-local browser request(s) (none left the machine).`);
    } else {
      console.log('Offline guard: 0 external requests attempted.');
    }
    const failed = results.filter((r) => !r.ok);
    if (failed.length > 0) {
      console.error(`${failed.length} book(s) failed.`);
      process.exitCode = 1;
    }
    return;
  }

  if (cmd === 'push') {
    const { flags, positional } = parseArgs(rest);
    if (positional.length === 0) {
      console.error('Give at least one .opub file to push.\n' + HELP);
      process.exitCode = 2;
      return;
    }
    let host = flags.host || process.env.PICCO_HOST;
    const port = Number(flags.port || 80);
    if (!host && flags.discover) {
      const found = await discoverPicco({ onLog: (m) => console.log(m) });
      if (found.length === 0) {
        console.error('No Picco found on local subnets. Make sure the Picco "Transfer" screen is open and pass --host <ip>.');
        process.exitCode = 1;
        return;
      }
      if (found.length > 1) {
        console.log(`Found ${found.length} devices responding to /ping: ${found.join(', ')}. Using ${found[0]} (or pass --host).`);
      }
      host = found[0];
    }
    if (!host) {
      console.error('Missing --host <picco-ip> (or pass --discover).');
      process.exitCode = 2;
      return;
    }
    if (!(await pingPicco(host, port))) {
      console.error(`Picco at ${host}:${port} did not answer HEAD /ping with 200. Open "Transfer" on the Picco and check Wi-Fi.`);
      process.exitCode = 1;
      return;
    }

    const fileType = Number(flags['file-type'] ?? 0);
    let failed = 0;
    for (const file of positional) {
      try {
        const r = await pushFileToPicco(file, { host, port, fileType });
        console.log(`Uploaded ${file} -> ${host}:${port} (HTTP ${r.status})`);
      } catch (e) {
        console.error(`Failed to upload ${file}: ${e.message}`);
        failed++;
      }
    }
    if (failed > 0) process.exitCode = 1;
    return;
  }

  if (cmd === 'inspect') {
    runInspector(rest);
    return;
  }

  console.error(`Unknown command: ${cmd}\n` + HELP);
  process.exitCode = 2;
}

main().catch((err) => {
  console.error('Error:', err.message || err);
  process.exitCode = 1;
});
