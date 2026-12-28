#!/usr/bin/env python3
"""Minimal zero-dependency multi-route HTTP token endpoint for turing-feeder.

Routes:
  GET /health            Unauthenticated health summary (no raw tokens)
  GET /tokens            List configured profiles & redacted status (auth required)
  GET /report            Hardware & Wine isolation diagnostic report (auth required)
                         (?format=json|md, ?probe_ip=1, ?probe_wmic=1)
  GET /token             Default single token, or first profile when WINE_PROFILES is set
  GET /token/<profile>   Token for a specific WINE_PROFILES entry (auth required)

Auth:
  When FEEDER_API_KEY is set, clients must send either
    Authorization: Bearer <key>
  or
    X-Feeder-Key: <key>

Append ?format=text to /token or /token/<profile> for plain-text output.
"""

import hmac
import json
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

try:
    import hardware_report
except Exception:
    hardware_report = None

HOST = os.environ.get("FEEDER_HTTP_HOST", "0.0.0.0")
PORT = int(os.environ.get("FEEDER_HTTP_PORT", "18790"))
API_KEY = os.environ.get("FEEDER_API_KEY", "").strip()
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/turing-token")
SINGLE_TOKEN_FILE = os.environ.get("OUTPUT_FILE") or os.path.join(OUTPUT_DIR, "device-token.txt")
CHANNEL = os.environ.get("TURING_CHANNEL_ID", "109137")
MAX_BYTES = 131072
PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _parse_profiles() -> list[str]:
    raw = os.environ.get("WINE_PROFILES", "").strip()
    if not raw:
        return []
    out = []
    for item in raw.split(","):
        nm = item.strip()
        if nm and PROFILE_RE.match(nm) and nm not in out:
            out.append(nm)
    return out


PROFILES = _parse_profiles()


def _extract_key(headers) -> str:
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (headers.get("X-Feeder-Key") or "").strip()


def _token_file_for_profile(profile: str) -> str:
    if not profile:
        if PROFILES:
            return os.path.join(OUTPUT_DIR, PROFILES[0], "device-token.txt")
        return SINGLE_TOKEN_FILE
    return os.path.join(OUTPUT_DIR, profile, "device-token.txt")


def _read_token_file(path: str):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "", 0, "token file not ready"
    except OSError as exc:
        return "", 0, str(exc)
    if st.st_size == 0:
        return "", int(st.st_mtime), "token file is empty"
    if st.st_size > MAX_BYTES + 64:
        return "", int(st.st_mtime), "token file exceeds 128KB"
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        tok = fh.read().strip()
    if not tok:
        return "", int(st.st_mtime), "token file is empty"
    return tok, int(st.st_mtime), ""


def _profiles_summary() -> list[dict]:
    names = PROFILES if PROFILES else ["default"]
    items = []
    for nm in names:
        fp = _token_file_for_profile(nm if PROFILES else "")
        tok, mtime, err = _read_token_file(fp)
        items.append(
            {
                "name": nm,
                "route": f"/token/{nm}" if PROFILES else "/token",
                "ready": bool(tok),
                "length": len(tok),
                "updatedAt": mtime,
                "error": err,
            }
        )
    return items


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write(f"[feeder-http] {self.address_string()} - {fmt % args}\n")

    def _send_json(self, code: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        if not API_KEY:
            return True
        got = _extract_key(self.headers)
        if not got:
            return False
        return hmac.compare_digest(got, API_KEY)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            items = _profiles_summary()
            return self._send_json(
                200,
                {
                    "ok": True,
                    "mode": "multi" if PROFILES else "single",
                    "ready": any(i["ready"] for i in items),
                    "readyCount": sum(1 for i in items if i["ready"]),
                    "totalCount": len(items),
                    "authRequired": bool(API_KEY),
                    "profiles": items,
                },
            )

        if path == "/tokens":
            if not self._authorized():
                return self._send_json(401, {"ok": False, "error": "unauthorized"})
            return self._send_json(
                200,
                {
                    "ok": True,
                    "mode": "multi" if PROFILES else "single",
                    "profiles": _profiles_summary(),
                },
            )

        if path == "/report":
            if not self._authorized():
                return self._send_json(401, {"ok": False, "error": "unauthorized"})
            if hardware_report is None:
                return self._send_json(500, {"ok": False, "error": "hardware_report module unavailable"})
            qs = parse_qs(parsed.query)
            probe_ip = (qs.get("probe_ip") or [""])[0].lower() in ("1", "true", "yes")
            probe_wmic = (qs.get("probe_wmic") or [""])[0].lower() in ("1", "true", "yes")
            fmt = (qs.get("format") or ["json"])[0].lower()
            report = hardware_report.build_report(
                profiles=PROFILES,
                output_dir=OUTPUT_DIR,
                single_token_file=SINGLE_TOKEN_FILE,
                probe_ip=probe_ip,
                probe_wmic=probe_wmic,
            )
            if fmt in ("md", "markdown", "text"):
                data = hardware_report.format_markdown(report).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self._send_json(200, report)

        profile = ""
        if path == "/token":
            profile = PROFILES[0] if PROFILES else ""
        elif path.startswith("/token/"):
            profile = unquote(path[len("/token/") :]).strip()
            if not PROFILE_RE.match(profile):
                return self._send_json(400, {"ok": False, "error": "invalid profile name"})
            if PROFILES and profile not in PROFILES:
                return self._send_json(404, {"ok": False, "error": f"unknown profile: {profile}"})
        else:
            return self._send_json(404, {"ok": False, "error": "not found"})

        if not self._authorized():
            return self._send_json(401, {"ok": False, "error": "unauthorized"})

        fp = _token_file_for_profile(profile)
        tok, mtime, err = _read_token_file(fp)
        if not tok:
            return self._send_json(503, {"ok": False, "error": err or "token unavailable"})

        qs = parse_qs(parsed.query)
        if (qs.get("format") or [""])[0].lower() == "text":
            data = (tok + "\n").encode("ascii", errors="ignore")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        return self._send_json(
            200,
            {
                "ok": True,
                "profile": profile or "default",
                "token": tok,
                "length": len(tok),
                "updatedAt": mtime,
                "channel": CHANNEL,
            },
        )


def main():
    mode = f"multi({','.join(PROFILES)})" if PROFILES else "single"
    auth = "key-protected" if API_KEY else "no-auth"
    print(
        f"[feeder-http] listening on http://{HOST}:{PORT} ({mode}, {auth}) dir={OUTPUT_DIR}",
        flush=True,
    )
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
