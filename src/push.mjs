import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

/**
 * Picco LAN transfer protocol (observed from booxtiles.com web client and jsvana/picco):
 * - Active only while the Picco's home-screen "Transfer" mode is open.
 * - HEAD http://<picco>/ping -> 200 when listening (GET returns 405).
 * - POST http://<picco>/upload?fileType=0 (0=book, 1=image, 2=font), multipart/form-data part named "file".
 * - mDNS service _nanoreader._tcp advertises it on the LAN.
 */
export async function pingPicco(host, port = 80, timeoutMs = 1500) {
  try {
    const res = await fetch(`http://${host}:${port}/ping`, {
      method: 'HEAD',
      signal: AbortSignal.timeout(timeoutMs),
    });
    return res.status === 200;
  } catch {
    return false;
  }
}

export async function discoverPicco({ timeoutMs = 1200, onLog = () => {} } = {}) {
  const nets = os.networkInterfaces();
  const subnets = new Set();
  for (const list of Object.values(nets)) {
    for (const n of list || []) {
      if (n.family === 'IPv4' && !n.internal) {
        const parts = n.address.split('.');
        subnets.add(parts.slice(0, 3).join('.'));
      }
    }
  }

  const candidates = [];
  for (const sub of subnets) {
    for (let i = 1; i <= 254; i++) candidates.push(`${sub}.${i}`);
  }
  if (candidates.length === 0) return [];

  onLog(`Scanning ${subnets.size} local /24 subnet(s) for Picco HTTP servers on port 80 ...`);
  const found = [];
  let idx = 0;
  const CONCURRENCY = 64;
  async function worker() {
    while (idx < candidates.length) {
      const ip = candidates[idx++];
      if (await pingPicco(ip, 80, timeoutMs)) {
        // HEAD /ping also matches generic web servers; Picco returns 405 on GET /ping per observed firmware.
        found.push(ip);
      }
    }
  }
  await Promise.all(Array.from({ length: CONCURRENCY }, () => worker()));
  return found;
}

export async function pushFileToPicco(filePath, { host, port = 80, fileType = 0, timeoutMs = 120_000 } = {}) {
  if (!host) throw new Error('Picco host IP is required (pass --host <ip> or --discover).');
  const buf = fs.readFileSync(filePath);
  const baseName = path.basename(filePath);

  // Use an ASCII-safe filename for the multipart header; Picco displays title from OPUB metadata anyway.
  // Non-ASCII characters are percent-encoded in filename* as well for compatible parsers.
  const asciiName = baseName.replace(/[^\x20-\x7e]/g, '_').replace(/"/g, '_') || 'book.opub';
  const utf8Name = encodeURIComponent(baseName).replace(/['()]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase());

  const boundary = '----OpubConverterBoundary' + Math.random().toString(16).slice(2) + Date.now().toString(16);
  const head = Buffer.from(
    `--${boundary}\r\n` +
    `Content-Disposition: form-data; name="file"; filename="${asciiName}"; filename*=UTF-8''${utf8Name}\r\n` +
    `Content-Type: application/octet-stream\r\n\r\n`,
    'utf8',
  );
  const tail = Buffer.from(`\r\n--${boundary}--\r\n`, 'utf8');
  const body = Buffer.concat([head, buf, tail]);

  const res = await fetch(`http://${host}:${port}/upload?fileType=${fileType}`, {
    method: 'POST',
    headers: {
      'Content-Type': `multipart/form-data; boundary=${boundary}`,
      'Content-Length': String(body.length),
    },
    body,
    signal: AbortSignal.timeout(timeoutMs),
  });
  const text = await res.text().catch(() => '');
  if (!res.ok) {
    throw new Error(`Upload of ${baseName} failed: HTTP ${res.status} ${text.slice(0, 200)}`);
  }
  return { status: res.status, response: text };
}
