#!/usr/bin/env node
'use strict';
// External X-Device-Token feeder for codebuddy-cli-proxy & account-oauth-hub.
//
// Calls an official local TuringShield SDK to generate a real v3:... token,
// then atomically writes it to a file (--out) and/or pushes it to a gateway API
// (--push <base-url> --api-key <key> [--uid <uid>] [--ttl 600]).
//
// Clients:
//   cli (default): official CodeBuddy CLI 2.192.0 SDK (CN channelId 109137)
//       Uses configure(channelId, undefined, undefined, false[, tmfUrl]) + fetchDeviceToken
//   workbuddy: WorkBuddy desktop native/turing-sdk (CN channelId 109144)
//       Uses configure(channelId, 'WorkBuddy', '5.13.2', false[, tmfUrl]) + fetchDeviceToken
//   vscode: official VSCode extension @tencent/turing-shield-sdk 1.6.3 (CN channelId 109137)
//       Uses initialize / fetchRiskDetect
//
// Does NOT bundle, download, or fake any closed-source SDK binary.
// Security: only prints token byte length and redacted target, never the token value.
const fs = require('node:fs');
const path = require('node:path');

const MAX_LEN = 131072;
const DOMESTIC_CHANNELS = new Set([109144, 109137]);
const OVERSEAS_CHANNELS = new Set([400111, 400101]);

const CLIENT_PRESETS = Object.freeze({
  cli: {
    api: 'classic',
    channel: '109137',
    product: undefined,
    version: undefined,
  },
  workbuddy: {
    api: 'classic',
    channel: '109144',
    product: 'WorkBuddy',
    version: '5.13.2',
  },
  vscode: {
    api: 'shield',
    channel: '109137',
    product: 'CodeBuddy',
    version: '5.1.46889733',
  },
});

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const eq = a.indexOf('=');
    if (eq > 0) {
      out[a.slice(2, eq)] = a.slice(eq + 1);
    } else {
      const next = argv[i + 1];
      out[a.slice(2)] = next && !next.startsWith('--') ? (i += 1, next) : 'true';
    }
  }
  return out;
}

function isValidToken(tok) {
  if (typeof tok !== 'string') return false;
  const t = tok.trim();
  if (!t || t.length > MAX_LEN) return false;
  for (let i = 0; i < t.length; i += 1) {
    const code = t.charCodeAt(i);
    if (code < 0x21 || code > 0x7e) return false;
  }
  return true;
}

function detectPlatform(explicit) {
  const raw = String(explicit || '').trim().toLowerCase();
  if (raw === 'windows' || raw === 'win32' || raw === 'win') return 'windows';
  if (raw === 'macos' || raw === 'darwin' || raw === 'mac') return 'macos';
  if (process.platform === 'darwin') return 'macos';
  return 'windows';
}

function readSdkVariant(sdkPath) {
  const resolved = path.resolve(String(sdkPath));
  let baseDir = resolved;
  try {
    if (fs.existsSync(resolved) && fs.statSync(resolved).isFile()) {
      baseDir = path.dirname(resolved);
    }
  } catch {
    return '';
  }
  const candidates = [
    path.join(baseDir, 'build', 'Release', 'turing-sdk-variant.json'),
    path.join(baseDir, 'turing-sdk-variant.json'),
  ];
  for (const variantPath of candidates) {
    if (!fs.existsSync(variantPath)) continue;
    try {
      const raw = JSON.parse(fs.readFileSync(variantPath, 'utf8'));
      if (raw && typeof raw.variant === 'string') {
        return raw.variant.trim().toLowerCase();
      }
    } catch {
      return '';
    }
  }
  return '';
}

function validateSdkVariant(sdkPath, channel, allowMismatch = false) {
  const variant = readSdkVariant(sdkPath);
  const ch = Number(channel);
  if (!variant || allowMismatch || !Number.isFinite(ch)) return { variant, ok: true };
  if (variant === 'overseas' && DOMESTIC_CHANNELS.has(ch)) {
    throw new Error(`SDK variant mismatch: "overseas" with domestic channelId=${ch}`);
  }
  if (variant === 'domestic' && OVERSEAS_CHANNELS.has(ch)) {
    throw new Error(`SDK variant mismatch: "domestic" with overseas channelId=${ch}`);
  }
  return { variant, ok: true };
}

function sdkCandidates(sdkPath) {
  const resolved = path.resolve(String(sdkPath));
  let stat;
  try {
    stat = fs.statSync(resolved);
  } catch {
    throw new Error('SDK path not found: ' + resolved);
  }
  if (stat.isFile()) return [resolved];
  if (!stat.isDirectory()) throw new Error('SDK path is neither file nor directory: ' + resolved);
  const rels = [
    'turing_sdk.node',
    'build/Release/turing_sdk.node',
    'vendor/turing/win32-x64/turing_sdk.node',
    'vendor/turing/darwin-arm64/turing_sdk.node',
    'vendor/turing/darwin-x64/turing_sdk.node',
    'index.cjs',
    'lib/index.js',
    'native/turing-shield/lib/index.js',
    'prebuilds/win32-x64/@tencent+turing-shield-sdk.node',
    'native/turing-shield/prebuilds/win32-x64/@tencent+turing-shield-sdk.node',
  ];
  const out = [];
  for (const rel of rels) {
    const full = path.join(resolved, rel);
    if (fs.existsSync(full) && fs.statSync(full).isFile()) out.push(full);
  }
  return out;
}

function loadSdkModule(sdkPath) {
  const candidates = sdkCandidates(sdkPath);
  if (!candidates.length) {
    throw new Error('No supported Turing SDK entry found under: ' + path.resolve(String(sdkPath)));
  }
  const errors = [];
  for (const candidate of candidates) {
    try {
      return { binding: require(candidate), entry: candidate };
    } catch (err) {
      errors.push(path.basename(candidate) + ': ' + (err && err.message ? err.message : String(err)));
    }
  }
  throw new Error('Failed to load Turing SDK: ' + errors.join(' | '));
}

function optionValue(argValue, envValue, presetValue, label) {
  const raw = argValue !== undefined ? argValue : envValue;
  if (raw === undefined || raw === '') return presetValue;
  if (raw === true) throw new Error('missing value for --' + label);
  return raw;
}

async function fetchToken({ sdkDir, client = 'cli', channel, product, version, tmfUrl, allowMismatch = false, timeoutMs = 20000 }) {
  const preset = CLIENT_PRESETS[client];
  if (!preset) throw new Error('unknown --client: ' + client);
  const channelId = Number(channel);
  if (!Number.isInteger(channelId) || channelId <= 0) {
    throw new Error('invalid channel id: ' + channel);
  }
  validateSdkVariant(sdkDir, channelId, allowMismatch);
  const { binding, entry } = loadSdkModule(sdkDir);
  // Note: official N-API exports may be non-enumerable; never rely on Object.keys(binding).
  if (typeof binding.isSupported === 'function' && !binding.isSupported()) {
    const why = typeof binding.getLoadError === 'function' ? binding.getLoadError() : 'unsupported';
    throw new Error('SDK does not support this platform: ' + why);
  }

  let raw;
  if (preset.api === 'shield') {
    const fetchRisk = typeof binding.fetchRiskDetect === 'function'
      ? binding.fetchRiskDetect.bind(binding)
      : (typeof binding.syncFetchRiskDetect === 'function' ? binding.syncFetchRiskDetect.bind(binding) : null);
    if (typeof binding.initialize !== 'function' || !fetchRisk) {
      throw new Error('VSCode SDK missing initialize / fetchRiskDetect (' + entry + ')');
    }
    if (typeof product !== 'string' || !product || typeof version !== 'string' || !version) {
      throw new Error('VSCode client requires non-empty product and version');
    }
    await binding.initialize({
      channelId,
      productName: product,
      productVersion: version,
      enableKeyChainStorage: false,
    });
    const result = await fetchRisk(true, true);
    raw = typeof result === 'string' ? result : (result && result.token);
  } else {
    if (typeof binding.configure !== 'function' || typeof binding.fetchDeviceToken !== 'function') {
      throw new Error('SDK missing configure / fetchDeviceToken (' + entry + ')');
    }
    if (tmfUrl) {
      binding.configure(channelId, product, version, false, tmfUrl);
    } else {
      binding.configure(channelId, product, version, false);
    }
    const pump = typeof binding.pumpMainQueue === 'function'
      ? setInterval(() => { try { binding.pumpMainQueue(); } catch {} }, 10)
      : null;
    try {
      raw = await binding.fetchDeviceToken({
        usingCachedMessage: true,
        includesOutdatedMessage: false,
        includesDeviceInfo: true,
        timeoutMs,
      });
    } finally {
      if (pump) clearInterval(pump);
    }
  }
  const tok = typeof raw === 'string' ? raw.trim() : '';
  if (!isValidToken(tok)) {
    throw new Error('SDK returned empty or invalid token (must be visible ASCII, <= 131072 bytes)');
  }
  return tok;
}

function writeAtomic(filePath, token) {
  const resolved = path.resolve(filePath);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  const tmp = `${resolved}.${process.pid}.tmp`;
  fs.writeFileSync(tmp, token + '\n', { mode: 0o600 });
  try {
    fs.renameSync(tmp, resolved);
  } catch {
    fs.copyFileSync(tmp, resolved);
    try { fs.unlinkSync(tmp); } catch {}
  }
}

async function pushToken({ baseUrl, apiKey, uid, token, ttl, platform, pushPath, timeoutMs }) {
  const cleanBase = String(baseUrl || '').replace(/\/+$/, '');
  const basePath = pushPath ? String(pushPath).replace(/\/+$/, '') : '/api/admin/device-token';
  const suffix = uid
    ? `${basePath}/accounts/${encodeURIComponent(String(uid).trim())}`
    : basePath;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let res;
  try {
    res = await fetch(cleanBase + suffix, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': 'Bearer ' + String(apiKey || '').trim(),
      },
      body: JSON.stringify({ token, ttl_seconds: ttl, platform }),
      signal: controller.signal,
    });
  } finally {
    clearTimeout(timer);
  }
  const text = await res.text();
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${text.slice(0, 200)}`);
  }
  return text;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help || process.argv.length <= 2) {
    process.stdout.write(
      'Usage: node generate.cjs --sdk <path> [--client cli|workbuddy|vscode] [--channel 109137] ' +
      '[--platform windows|macos] [--out <file>] [--push <url> --api-key <key> [--push-path /api/admin/device-token] [--uid <uid>] [--ttl 600]]\n'
    );
    return;
  }
  const client = String(args.client || process.env.WB_TURING_CLIENT || 'cli').trim().toLowerCase();
  const preset = CLIENT_PRESETS[client];
  if (!preset) throw new Error('unknown --client: ' + client + ' (expected cli|workbuddy|vscode)');
  const sdkDir = args.sdk || process.env.WB_TURING_SDK_DIR;
  if (!sdkDir) throw new Error('missing --sdk (path to official Turing SDK)');
  if (!args.out && !args.push) throw new Error('specify at least one of --out or --push');
  if (args.push && !args['api-key']) throw new Error('--push requires --api-key');

  const timeoutMs = Number(args['timeout-ms'] || 20000);
  const channel = optionValue(args.channel, process.env.WB_TURING_CHANNEL, preset.channel, 'channel');
  const product = optionValue(args.product, process.env.WB_TURING_PRODUCT, preset.product, 'product');
  const version = optionValue(args.version, process.env.WB_TURING_VERSION, preset.version, 'version');
  const tmfUrl = args['tmf-url'] || process.env.WB_TURING_TMF_URL || '';
  const allowMismatch = args['allow-mismatch'] === 'true' || args['allow-mismatch'] === true;
  const platform = detectPlatform(args.platform || process.env.WB_TURING_PLATFORM);

  const token = await fetchToken({
    sdkDir,
    client,
    channel,
    product,
    version,
    tmfUrl,
    allowMismatch,
    timeoutMs,
  });

  const targets = [];
  if (args.out) {
    writeAtomic(args.out, token);
    targets.push('file:' + path.resolve(args.out));
  }
  if (args.push) {
    const ttl = args.ttl !== undefined ? Number(args.ttl) : 600;
    await pushToken({
      baseUrl: args.push,
      apiKey: args['api-key'],
      uid: args.uid || '',
      token,
      ttl,
      platform,
      pushPath: args['push-path'] || '',
      timeoutMs,
    });
    targets.push(args.uid ? 'push:' + args.uid : 'push:global');
  }
  // Never print token contents.
  process.stdout.write(`device token ok: client=${client} platform=${platform} len=${token.length} -> ${targets.join(', ')}\n`);
}

if (require.main === module) {
  main().then(() => {
    process.exit(0);
  }).catch((err) => {
    process.stderr.write('device token failed: ' + (err && err.message ? err.message : String(err)) + '\n');
    process.exit(1);
  });
}

module.exports = {
  CLIENT_PRESETS,
  parseArgs,
  isValidToken,
  detectPlatform,
  readSdkVariant,
  validateSdkVariant,
  sdkCandidates,
  loadSdkModule,
  fetchToken,
  writeAtomic,
  pushToken,
  main,
};
