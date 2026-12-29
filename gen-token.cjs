'use strict';

// TuringShield SDK token generator for official CodeBuddy CLI win32-x64 SDK under Wine.
// Writes the raw single-line v3:... token to --out (or stdout) and NEVER logs token contents.
const fs = require('node:fs');
const path = require('node:path');

const MAX_BYTES = 131072;

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const eq = a.indexOf('=');
    if (eq > 0) out[a.slice(2, eq)] = a.slice(eq + 1);
    else {
      const next = argv[i + 1];
      out[a.slice(2)] = next && !next.startsWith('--') ? (i += 1, next) : 'true';
    }
  }
  return out;
}

function isValidToken(tok) {
  if (typeof tok !== 'string') return false;
  const t = tok.trim();
  if (!t || t.length > MAX_BYTES) return false;
  for (let i = 0; i < t.length; i += 1) {
    const c = t.charCodeAt(i);
    if (c < 0x21 || c > 0x7e) return false;
  }
  return true;
}

function findEntry(sdkDir) {
  const candidates = [
    sdkDir,
    path.join(sdkDir, 'turing_sdk.node'),
    path.join(sdkDir, 'build', 'Release', 'turing_sdk.node'),
    path.join(sdkDir, 'index.cjs'),
  ];
  for (const c of candidates) {
    try {
      if (fs.existsSync(c) && fs.statSync(c).isFile()) return c;
    } catch {}
  }
  return null;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const sdkDir = args.sdk || process.env.TURING_SDK_DIR || 'Z:\\opt\\turing-vendor\\turing-sdk';
  const entry = findEntry(sdkDir) || findEntry('/opt/turing-vendor/turing-sdk');
  if (!entry) {
    throw new Error('turing SDK entry not found under ' + sdkDir);
  }
  const channelId = Number(args.channel || process.env.TURING_CHANNEL_ID || 109137);
  if (!Number.isInteger(channelId) || channelId <= 0) {
    throw new Error('invalid channel id: ' + channelId);
  }
  const timeoutMs = Number(args['timeout-ms'] || 25000);
  const noCache = args['no-cache'] === 'true' || args['no-cache'] === '1' || process.env.TURING_USE_CACHE === '0';
  const binding = require(entry);

  // Official N-API exports are non-enumerable; probe functions directly.
  if (typeof binding.isSupported === 'function' && !binding.isSupported()) {
    const why = typeof binding.getLoadError === 'function' ? binding.getLoadError() : 'unsupported';
    throw new Error('SDK unsupported: ' + why);
  }
  if (typeof binding.configure !== 'function' || typeof binding.fetchDeviceToken !== 'function') {
    throw new Error('SDK missing configure / fetchDeviceToken (' + entry + ')');
  }

  // Matches official CodeBuddy CLI 2.192.0 call signature (CN channelId 109137).
  binding.configure(channelId, undefined, undefined, false);
  const pump = typeof binding.pumpMainQueue === 'function'
    ? setInterval(() => { try { binding.pumpMainQueue(); } catch {} }, 10)
    : null;
  let raw;
  try {
    raw = await binding.fetchDeviceToken({
      usingCachedMessage: !noCache,
      includesOutdatedMessage: false,
      includesDeviceInfo: true,
      timeoutMs,
    });
  } finally {
    if (pump) clearInterval(pump);
  }

  const tok = typeof raw === 'string' ? raw.trim() : '';
  if (!isValidToken(tok)) {
    throw new Error('SDK returned empty or invalid token (must be visible ASCII, <= 131072 bytes)');
  }
  if (args.out) {
    const outPath = path.resolve(args.out);
    fs.mkdirSync(path.dirname(outPath), { recursive: true });
    fs.writeFileSync(outPath, tok + '\n', { mode: 0o600 });
    process.stdout.write(`ok len=${tok.length}\n`);
  } else {
    process.stdout.write(tok + '\n');
  }
}

main().then(() => {
  process.exit(0);
}).catch((err) => {
  process.stderr.write('gen-token failed: ' + (err && err.message ? err.message : String(err)) + '\n');
  process.exit(1);
});
