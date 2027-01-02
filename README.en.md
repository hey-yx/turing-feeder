# turing-feeder

[简体中文](README.md) | **English** | [Русский](README.ru.md)

Standalone Docker + Wine64 scheduled refresh service for `X-Device-Token` (`v3:...`), split out from `workbuddy2api-pure` (formerly `codebuddy-cli-proxy`).

This repository does **not** include any proprietary SDK, `node.exe`, or Wine runtime assets, and it never fabricates fake tokens; you must mount the official `win32-x64` SDK at runtime.

## Directory Structure

```text
turing-feeder/
├── Dockerfile                    # debian:bookworm-slim + wine64 + python3
├── gen-token.cjs                 # Invokes official TuringShield SDK to emit a token (single-line v3:...)
├── refresh.sh                    # Main refresh loop (single / multi-WINEPREFIX + optional built-in HTTP server)
├── http_server.py                # Zero-dependency multi-profile HTTP server (/health, /tokens, /token, /token/<profile>)
├── docker-compose.yml            # Single-profile file output mode
├── docker-compose.http-multi.yml # Single-container multi-profile HTTP mode
├── .env.example                  # Environment variable template
├── multi/
│   ├── docker-compose.multi.yml  # Multi-container isolation mode
│   ├── refresh-multi.sh          # Multi-container refresh script
│   └── README.md                 # Multi-container isolation guide & measured boundaries (in Chinese)
└── scripts/
    └── generate.cjs              # Direct Mac/Windows runner script (supports --out / --push)
```

## 1. Prepare Proprietary Dependencies

Place the following files under `./vendor/` (already ignored in `.gitignore` — never commit them to the repository):

- `./vendor/node.exe`: Windows x64 build of Node.js `v22.21.1`
- `./vendor/turing-sdk/`: The `vendor/turing/win32-x64/` directory from official `@tencent-ai/codebuddy-code` (containing `turing_sdk.node` and `TuringShieldSDK.dll`)

## 2. Run Modes

### Mode A: Single-Profile File Output

```bash
mkdir -p ./turing-token ./vendor
docker compose up -d --build
docker logs -f turing-feeder
```

Atomically writes `./turing-token/device-token.txt` every **300 seconds** (via temp file + `mv -f`; consumers should mount the whole directory rather than the single file to avoid inode detachment).

### Mode B: Single-Container Multi-Profile HTTP Service

```bash
cp .env.example .env
# Edit .env to set FEEDER_API_KEY
mkdir -p ./turing-token ./wine-profiles ./vendor
FEEDER_API_KEY=your-random-secret docker compose -f docker-compose.http-multi.yml up -d --build
```

Listens on `127.0.0.1:18790` by default (putting an HTTPS reverse proxy such as Nginx/OpenResty in front is recommended for public exposure):

- `GET /health`: Health check and per-profile readiness (no auth required; omits raw token)
- `GET /tokens`: Per-profile status list (auth required; omits raw token)
- `GET /report`: Hardware and Wine profile isolation self-check report (auth required; supports `?format=json|md`, `?probe_ip=1`; omits raw token)
- `GET /token`: Default or first profile token (auth required)
- `GET /token/<profile>`: Token for a specific profile (auth required; append `?format=text` for plain text)

You can also run the CLI directly to generate or compare reports:

```bash
python3 hardware_report.py --format md --probe-ip
python3 hardware_report.py --compare report-a.json report-b.json --format md
```

Authentication accepts either header:

- `Authorization: Bearer <FEEDER_API_KEY>`
- `X-Feeder-Key: <FEEDER_API_KEY>`

### Mode C: Multi-Container Isolation

See [multi/README.md](./multi/README.md) (in Chinese).

### Mode D: External Mac / Windows Direct Run or Remote Push

```bash
node scripts/generate.cjs \
  --sdk /path/to/turing-sdk \
  --client cli \
  --out ./device-token.txt

# Or push to the gateway admin endpoint
node scripts/generate.cjs \
  --sdk /path/to/turing-sdk \
  --push http://<host>:20600 \
  --api-key <key>
```

Supported `--client` presets: `cli` (default, CN `109137`), `workbuddy` (CN `109144`), `vscode` (CN `109137`).

## 3. Key Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `REFRESH_INTERVAL_SECONDS` | `300` | Refresh interval (seconds) |
| `TURING_CHANNEL_ID` | `109137` | SDK channel ID |
| `VENDOR_DIR` | `/opt/turing-vendor` | Mount directory for `node.exe` and `turing-sdk/` |
| `OUTPUT_DIR` | `/turing-token` | Root output directory for tokens |
| `OUTPUT_FILE` | `$OUTPUT_DIR/device-token.txt` | Output file path in single-profile mode |
| `WINE_PROFILES` | empty | Comma-separated profile list; enables multi-profile mode when set |
| `WINE_PROFILES_DIR` | `/wine-profiles` | Root directory for `WINEPREFIX` in multi-profile mode |
| `FEEDER_HTTP_PORT` | empty | Starts built-in `http_server.py` when set |
| `FEEDER_HTTP_HOST` | `0.0.0.0` | Listen address for the HTTP server |
| `FEEDER_API_KEY` | empty | API key for HTTP endpoint authentication |

## 4. Risk Notes

- Accounts already revoked due to missing tokens or risk controls will not automatically recover by adding a token later; they must log in again with a real `X-Device-Token`.
- Running the same SDK on the same host still produces the same underlying hardware fingerprint; for large account pools, isolate deployments by group.
- Never leak raw `device-token.txt` contents, `FEEDER_API_KEY`, or proprietary `vendor/` files in logs or public repositories.

## 5. Further Reading

- [docs/workbuddy-protocol.md](docs/workbuddy-protocol.md) (in Chinese): CodeBuddy CLI `2.192.0` (WorkBuddy) protocol, header allowlist, and TuringShield spec reference.
- [docs/ab-test-and-cli-notes.md](docs/ab-test-and-cli-notes.md) (in Chinese): CodeBuddy CLI `2.192.0` source verification, Wine multi-profile characteristics, A/B route-locking survival findings, and operational red lines (sanitized).
