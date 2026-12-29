import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn, spawnSync } from 'node:child_process';

function which(cmd) {
  try {
    const r = spawnSync('which', [cmd], { encoding: 'utf8' });
    if (r.status === 0 && r.stdout.trim()) return r.stdout.trim().split('\n')[0].trim();
  } catch {
    // ignore
  }
  return null;
}

export function findChrome(explicitPath) {
  const candidates = [];
  if (explicitPath) candidates.push(explicitPath);
  if (process.env.CHROME_PATH) candidates.push(process.env.CHROME_PATH);

  if (process.platform === 'darwin') {
    candidates.push(
      '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
      '/Applications/Chromium.app/Contents/MacOS/Chromium',
      '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
      '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser',
    );
  } else if (process.platform === 'win32') {
    for (const base of [process.env.PROGRAMFILES, process.env['PROGRAMFILES(X86)'], process.env.LOCALAPPDATA]) {
      if (!base) continue;
      candidates.push(
        path.join(base, 'Google/Chrome/Application/chrome.exe'),
        path.join(base, 'Microsoft/Edge/Application/msedge.exe'),
        path.join(base, 'Chromium/Application/chrome.exe'),
      );
    }
  } else {
    for (const cmd of ['google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'microsoft-edge', 'brave-browser']) {
      const p = which(cmd);
      if (p) candidates.push(p);
    }
  }

  for (const c of candidates) {
    if (c && fs.existsSync(c)) return c;
  }
  throw new Error(
    'Could not find Google Chrome / Chromium / Edge. Pass --chrome /path/to/chrome or set CHROME_PATH.'
  );
}

export class CDPClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.nextId = 0;
    this.pending = new Map();
    this.listeners = new Map();
    this.closed = false;
  }

  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Timed out connecting to Chrome DevTools WebSocket')), 20000);
      this.ws.onopen = () => {
        clearTimeout(timer);
        resolve();
      };
      this.ws.onerror = (ev) => {
        clearTimeout(timer);
        reject(new Error('DevTools WebSocket error: ' + (ev.message || 'unknown')));
      };
    });
    this.ws.onmessage = (ev) => {
      let msg;
      try {
        msg = JSON.parse(typeof ev.data === 'string' ? ev.data : String(ev.data));
      } catch {
        return;
      }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(`CDP error: ${JSON.stringify(msg.error)}`));
        else resolve(msg.result);
      } else if (msg.method && this.listeners.has(msg.method)) {
        for (const fn of this.listeners.get(msg.method)) {
          try {
            fn(msg.params, msg.sessionId);
          } catch {
            // listener errors should not break protocol handling
          }
        }
      }
    };
    this.ws.onclose = () => {
      this.closed = true;
      for (const { reject } of this.pending.values()) {
        reject(new Error('DevTools connection closed unexpectedly'));
      }
      this.pending.clear();
    };
    return this;
  }

  on(method, fn) {
    if (!this.listeners.has(method)) this.listeners.set(method, new Set());
    this.listeners.get(method).add(fn);
  }

  send(method, params = {}) {
    if (this.closed) return Promise.reject(new Error('DevTools connection is closed'));
    const id = ++this.nextId;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  close() {
    if (this.ws) {
      try {
        this.ws.close();
      } catch {
        // ignore
      }
    }
  }
}

export async function launchHeadlessChrome({ chromePath, offline = true, extraArgs = [] } = {}) {
  const exe = findChrome(chromePath);
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'opub-chrome-profile-'));

  const args = [
    '--headless=new',
    '--disable-gpu',
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-component-update',
    '--disable-sync',
    '--disable-default-apps',
    '--disable-extensions',
    '--metrics-recording-only',
    '--no-pings',
    '--mute-audio',
    '--remote-allow-origins=*',
    `--user-data-dir=${profileDir}`,
    '--remote-debugging-port=0',
  ];

  if (offline) {
    // Hard network isolation inside Chrome:
    // 1. All DNS lookups fail except localhost (blocks external hostnames).
    // 2. All non-loopback HTTP/HTTPS traffic must go through a dead local proxy (blocks direct-IP URLs too).
    args.push(
      '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost',
      '--proxy-server=http://127.0.0.1:1',
      '--proxy-bypass-list=localhost;127.0.0.1',
    );
  }

  args.push(...extraArgs, 'about:blank');

  const child = spawn(exe, args, { stdio: ['ignore', 'ignore', 'pipe'] });
  let stderr = '';
  child.stderr.on('data', (d) => {
    stderr += d.toString();
    if (stderr.length > 65536) stderr = stderr.slice(-32768);
  });

  const started = Date.now();
  let debugPort = null;
  while (Date.now() - started < 20000) {
    if (child.exitCode !== null) {
      throw new Error(`Chrome exited early with code ${child.exitCode}.\n${stderr.slice(-2000)}`);
    }
    const portFile = path.join(profileDir, 'DevToolsActivePort');
    if (fs.existsSync(portFile)) {
      const lines = fs.readFileSync(portFile, 'utf8').trim().split(/\r?\n/);
      if (lines[0] && Number(lines[0]) > 0) {
        debugPort = Number(lines[0]);
        break;
      }
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  if (!debugPort) {
    try { child.kill('SIGKILL'); } catch {}
    throw new Error('Timed out waiting for Chrome DevToolsActivePort.\n' + stderr.slice(-2000));
  }

  let pageTarget = null;
  for (let i = 0; i < 100; i++) {
    try {
      const res = await fetch(`http://127.0.0.1:${debugPort}/json/list`);
      const targets = await res.json();
      pageTarget = targets.find((t) => t.type === 'page');
      if (pageTarget) break;
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 100));
  }
  if (!pageTarget) {
    try { child.kill('SIGKILL'); } catch {}
    throw new Error('Could not find a page target in headless Chrome');
  }

  const cdp = await new CDPClient(pageTarget.webSocketDebuggerUrl).connect();

  let cleaned = false;
  const cleanup = async () => {
    if (cleaned) return;
    cleaned = true;
    cdp.close();
    try { child.kill('SIGKILL'); } catch {}
    await new Promise((r) => setTimeout(r, 200));
    try {
      fs.rmSync(profileDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
    } catch {
      // best effort
    }
  };

  return { child, profileDir, debugPort, cdp, chromeExe: exe, cleanup };
}
