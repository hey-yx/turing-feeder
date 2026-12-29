#!/usr/bin/env python3
"""Minimal zero-dependency multi-route HTTP token endpoint for turing-feeder.

Routes:
  GET /health            Unauthenticated health summary (no raw tokens)
  GET /tokens            List configured profiles & redacted status (auth required)
  GET /report            Hardware & Wine isolation diagnostic report (auth required)
                         (?format=json|md, ?probe_ip=1, ?probe_wmic=1)
  GET /token             Default single token, or first profile when WINE_PROFILES is set
  GET /token/<profile>   Token for a specific WINE_PROFILES entry (auth required)

Query flags on /token and /token/<profile>:
  ?format=text           Return plain-text token line instead of JSON
  ?fresh=1               Bypass cached file and generate a brand-new token on demand

Environment switches for live / per-account generation:
  FEEDER_LIVE_GEN=1            Always generate a fresh token on every /token request
  FEEDER_AUTO_PROFILES=1       Auto-create isolated WINEPREFIX (unique MachineGuid +
                               ComputerName) for any valid unseen /token/<profile>
  FEEDER_LIVE_NO_CACHE=1       Pass --no-cache to gen-token.cjs during live generation
                               (default: 1)
  FEEDER_MAX_CONCURRENT_GEN=2  Max concurrent wine64 node.exe processes (default: 2)
  FEEDER_GEN_TIMEOUT=25        Per-call live generation timeout in seconds (default: 25)

Auth:
  When FEEDER_API_KEY is set, clients must send either
    Authorization: Bearer <key>
  or
    X-Feeder-Key: <key>
"""

import hashlib
import hmac
import json
import os
try:
    import fcntl
except ImportError:
    fcntl = None
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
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
VENDOR_DIR = os.environ.get("VENDOR_DIR", "/opt/turing-vendor")
TURING_SDK_WIN = os.environ.get("TURING_SDK_WIN", r"Z:\opt\turing-vendor\turing-sdk")
BASE_WINE_PREFIX = os.environ.get("WINEPREFIX", "/root/.wine")
WINE_PROFILES_DIR = os.environ.get("WINE_PROFILES_DIR", "/wine-profiles")
MAX_BYTES = 131072
PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


LIVE_GEN_DEFAULT = _env_bool("FEEDER_LIVE_GEN", False)
AUTO_PROFILES = _env_bool("FEEDER_AUTO_PROFILES", False)
LIVE_NO_CACHE = _env_bool("FEEDER_LIVE_NO_CACHE", True)
MAX_CONCURRENT_GEN = max(1, int(os.environ.get("FEEDER_MAX_CONCURRENT_GEN", "2")))
GEN_TIMEOUT_SECONDS = max(5, int(os.environ.get("FEEDER_GEN_TIMEOUT", "25")))
GEN_TOKEN_SCRIPT_WIN = os.environ.get("GEN_TOKEN_SCRIPT_WIN", r"Z:\app\gen-token.cjs")
KEYS_FILE = os.environ.get("FEEDER_TOKEN_KEYS_FILE", "").strip()
KEYS_JSON_ENV = os.environ.get("FEEDER_TOKEN_KEYS", "").strip()
DEFAULT_RATE_LIMIT_PER_MIN = max(0, int(os.environ.get("FEEDER_RATE_LIMIT_PER_MIN", "0")))
_GEN_SEM = threading.BoundedSemaphore(MAX_CONCURRENT_GEN)
_PREFIX_LOCKS: dict[str, threading.Lock] = {}
_PREFIX_LOCKS_GUARD = threading.Lock()
_AUTH_GUARD = threading.Lock()
_KEYS_CACHE: dict = {"mtime": -1.0, "entries": []}
_RATE_BUCKETS: dict[str, list[float]] = {}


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


def _client_ip(handler) -> str:
    xff = (handler.headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[0].strip()
    real_ip = (handler.headers.get("X-Real-IP") or "").strip()
    if real_ip:
        return real_ip
    return str(handler.client_address[0] if handler.client_address else "")


def _load_scoped_keys() -> list[dict]:
    if KEYS_FILE:
        try:
            st = os.stat(KEYS_FILE)
        except OSError:
            return []
        with _AUTH_GUARD:
            if _KEYS_CACHE["mtime"] == st.st_mtime:
                return _KEYS_CACHE["entries"]
        try:
            with open(KEYS_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            return []
        entries = raw if isinstance(raw, list) else []
        with _AUTH_GUARD:
            _KEYS_CACHE["mtime"] = st.st_mtime
            _KEYS_CACHE["entries"] = entries
        return entries
    if KEYS_JSON_ENV:
        try:
            raw = json.loads(KEYS_JSON_ENV)
            return raw if isinstance(raw, list) else []
        except Exception:
            return []
    return []


def _check_rate_limit(bucket_key: str, limit_per_min: int) -> tuple[bool, int]:
    """Sliding 60s window rate limiter. Returns (allowed, retry_after_seconds)."""
    if limit_per_min <= 0:
        return True, 0
    now = time.monotonic()
    cutoff = now - 60.0
    with _AUTH_GUARD:
        hits = [t for t in _RATE_BUCKETS.get(bucket_key, ()) if t > cutoff]
        if len(hits) >= limit_per_min:
            oldest = hits[0]
            retry_after = max(1, int(60.0 - (now - oldest)) + 1)
            _RATE_BUCKETS[bucket_key] = hits
            return False, retry_after
        hits.append(now)
        _RATE_BUCKETS[bucket_key] = hits
    return True, 0


def _check_token_access(handler, profile: str = "") -> tuple[int, str, int]:
    """Authorize /token requests against master key or scoped expiring rate-limited keys.

    Returns (http_status, error_message, retry_after_seconds).
    http_status == 200 means allowed.
    """
    got = _extract_key(handler.headers)
    scoped_keys = _load_scoped_keys()
    if not API_KEY and not scoped_keys:
        if DEFAULT_RATE_LIMIT_PER_MIN > 0:
            ok, retry = _check_rate_limit(f"anon:{_client_ip(handler)}", DEFAULT_RATE_LIMIT_PER_MIN)
            if not ok:
                return 429, f"rate limit exceeded ({DEFAULT_RATE_LIMIT_PER_MIN}/min)", retry
        return 200, "", 0
    if not got:
        return 401, "unauthorized", 0
    if API_KEY and hmac.compare_digest(got, API_KEY):
        return 200, "", 0

    now_unix = int(time.time())
    ip = _client_ip(handler)
    for item in scoped_keys:
        if not isinstance(item, dict):
            continue
        k = str(item.get("key") or "").strip()
        if not k or not hmac.compare_digest(got, k):
            continue
        if item.get("enabled") is False:
            return 403, "key disabled", 0
        try:
            exp = int(item.get("expires_at") or item.get("expiresAt") or 0)
        except (TypeError, ValueError):
            exp = 0
        if exp > 0 and now_unix > exp:
            return 403, "key expired", 0
        allowed_ips = item.get("allowed_ips") or item.get("allowedIps") or []
        if isinstance(allowed_ips, list) and allowed_ips:
            norm_ips = {str(x).strip() for x in allowed_ips if str(x).strip()}
            if norm_ips and ip not in norm_ips:
                return 403, "ip not allowed", 0
        allowed_profiles = item.get("allowed_profiles") or item.get("allowedProfiles") or []
        if isinstance(allowed_profiles, list) and allowed_profiles:
            norm_profs = {str(x).strip() for x in allowed_profiles if str(x).strip()}
            eff_prof = profile or (PROFILES[0] if PROFILES else "default")
            if norm_profs and eff_prof not in norm_profs:
                return 403, "profile not allowed", 0
        try:
            rpm = int(item.get("rate_limit_per_min") or item.get("rateLimitPerMin") or DEFAULT_RATE_LIMIT_PER_MIN)
        except (TypeError, ValueError):
            rpm = DEFAULT_RATE_LIMIT_PER_MIN
        key_id = str(item.get("name") or hashlib.sha256(k.encode("utf-8")).hexdigest()[:12])
        ok, retry = _check_rate_limit(f"key:{key_id}", rpm)
        if not ok:
            return 429, f"rate limit exceeded ({rpm}/min)", retry
        return 200, "", 0
    return 401, "unauthorized", 0


def _token_file_for_profile(profile: str) -> str:
    if not profile:
        if PROFILES:
            return os.path.join(OUTPUT_DIR, PROFILES[0], "device-token.txt")
        return SINGLE_TOKEN_FILE
    return os.path.join(OUTPUT_DIR, profile, "device-token.txt")


def _wine_prefix_for_profile(profile: str) -> str:
    if not profile and not PROFILES:
        return BASE_WINE_PREFIX
    name = profile or PROFILES[0]
    return os.path.join(WINE_PROFILES_DIR, name)


def _prefix_lock(prefix: str) -> threading.Lock:
    with _PREFIX_LOCKS_GUARD:
        lock = _PREFIX_LOCKS.get(prefix)
        if lock is None:
            lock = threading.Lock()
            _PREFIX_LOCKS[prefix] = lock
        return lock


def _find_wine_bin() -> str:
    return (
        os.environ.get("WINE_BIN")
        or shutil.which("wine64")
        or shutil.which("wine")
        or "/usr/lib/wine/wine64"
    )


def _derive_desktop_name(label: str) -> str:
    override = (os.environ.get("COMPUTER_NAME") or "").strip()
    if override:
        return override.upper()[:15]
    seed_host = (os.environ.get("COMPUTER_NAME_SEED") or "").strip() or socket.gethostname()
    seed = f"{seed_host}-{label}".encode("utf-8", errors="ignore")
    suffix = hashlib.sha256(seed).hexdigest()[:7].upper()
    return f"DESKTOP-{suffix}"


def _ensure_wine_prefix(wp: str, label: str, wine_bin: str, env: dict):
    os.makedirs(wp, exist_ok=True)
    kernel32 = os.path.join(wp, "drive_c", "windows", "system32", "kernel32.dll")
    marker = os.path.join(wp, ".win10_set")
    if not os.path.isfile(kernel32):
        for stale in (marker, os.path.join(wp, ".update-timestamp")):
            try:
                os.unlink(stale)
            except OSError:
                pass
        subprocess.run(
            [wine_bin, "wineboot", "-i"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=False,
        )
        subprocess.run(
            [wine_bin, "reg", "add", r"HKCU\Software\Wine", "/v", "Version", "/t", "REG_SZ", "/d", "win10", "/f"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        guid = str(uuid.uuid4())
        subprocess.run(
            [
                wine_bin,
                "reg",
                "add",
                r"HKLM\Software\Microsoft\Cryptography",
                "/v",
                "MachineGuid",
                "/t",
                "REG_SZ",
                "/d",
                guid,
                "/f",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
    cname_marker = os.path.join(wp, ".computer_name")
    cname = _derive_desktop_name(label)
    if not os.path.isfile(cname_marker) or open(cname_marker, "r", encoding="utf-8", errors="ignore").read().strip() != cname:
        for reg_key, val_name in (
            (r"HKLM\System\CurrentControlSet\Control\ComputerName\ComputerName", "ComputerName"),
            (r"HKLM\System\CurrentControlSet\Control\ComputerName\ActiveComputerName", "ComputerName"),
            (r"HKLM\System\CurrentControlSet\Services\Tcpip\Parameters", "Hostname"),
            (r"HKLM\System\CurrentControlSet\Services\Tcpip\Parameters", "NV Hostname"),
        ):
            subprocess.run(
                [wine_bin, "reg", "add", reg_key, "/v", val_name, "/t", "REG_SZ", "/d", cname, "/f"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=False,
            )
        with open(cname_marker, "w", encoding="utf-8") as fh:
            fh.write(cname + "\n")
    if not os.path.isfile(marker):
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("1\n")


def _generate_live_token(profile: str, no_cache: bool = True) -> tuple[str, int, str]:
    node_exe = os.path.join(VENDOR_DIR, "node.exe")
    sdk_dir = os.path.join(VENDOR_DIR, "turing-sdk")
    if not os.path.isfile(node_exe) or not os.path.isdir(sdk_dir):
        return "", 0, f"missing vendor deps under {VENDOR_DIR}"
    wine_bin = _find_wine_bin()
    label = profile or (PROFILES[0] if PROFILES else "default")
    wp = _wine_prefix_for_profile(profile)
    target_file = _token_file_for_profile(profile)
    target_dir = os.path.dirname(target_file)
    os.makedirs(target_dir, exist_ok=True)

    env = dict(os.environ)
    env["WINEPREFIX"] = wp
    env["WINEDEBUG"] = env.get("WINEDEBUG", "-all")
    env["NODE_SKIP_PLATFORM_CHECK"] = "1"
    if no_cache:
        env["TURING_USE_CACHE"] = "0"

    lock = _prefix_lock(wp)
    if not _GEN_SEM.acquire(timeout=GEN_TIMEOUT_SECONDS):
        return "", 0, "live generator busy, please retry"
    try:
        with lock:
            os.makedirs(wp, exist_ok=True)
            flock_fh = None
            if fcntl is not None:
                flock_path = os.path.join(wp, ".wine.lock")
                flock_fh = open(flock_path, "a+")
                deadline = time.monotonic() + GEN_TIMEOUT_SECONDS
                acquired = False
                while time.monotonic() < deadline:
                    try:
                        fcntl.flock(flock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except BlockingIOError:
                        time.sleep(0.1)
                if not acquired:
                    flock_fh.close()
                    return "", 0, "profile busy, please retry"
            try:
                _ensure_wine_prefix(wp, label, wine_bin, env)
                fd, tmp_path = tempfile.mkstemp(prefix=".live-tok.", dir=target_dir)
                os.close(fd)
                win_tmp = "Z:" + tmp_path.replace("/", "\\")
                cmd = [
                    wine_bin,
                    node_exe,
                    GEN_TOKEN_SCRIPT_WIN,
                    "--sdk",
                    TURING_SDK_WIN,
                    "--channel",
                    str(CHANNEL),
                    "--out",
                    win_tmp,
                    "--timeout-ms",
                    str(max(5000, GEN_TIMEOUT_SECONDS * 1000 - 2000)),
                ]
                if no_cache:
                    cmd.append("--no-cache")
                out_fd, out_path = tempfile.mkstemp(prefix=".live-out.", dir=target_dir)
                err_fd, err_path = tempfile.mkstemp(prefix=".live-err.", dir=target_dir)
                try:
                    with os.fdopen(out_fd, "wb") as out_fh, os.fdopen(err_fd, "wb") as err_fh:
                        proc = subprocess.run(
                            cmd,
                            env=env,
                            stdin=subprocess.DEVNULL,
                            stdout=out_fh,
                            stderr=err_fh,
                            timeout=GEN_TIMEOUT_SECONDS,
                            check=False,
                        )
                    if proc.returncode != 0:
                        err = ""
                        try:
                            with open(err_path, "r", encoding="utf-8", errors="replace") as ef:
                                err = ef.read(400).strip().replace("\r", " ").replace("\n", " ")[:240]
                        except OSError:
                            pass
                        return "", 0, f"live gen failed: {err or f'exit {proc.returncode}'}"
                    with open(tmp_path, "r", encoding="utf-8", errors="replace") as fh:
                        tok = fh.read().strip()
                    if not tok or len(tok) > MAX_BYTES:
                        return "", 0, "live gen returned empty or oversized token"
                    norm_tmp = tmp_path + ".norm"
                    with open(norm_tmp, "w", encoding="utf-8") as fh:
                        fh.write(tok + "\n")
                    os.chmod(norm_tmp, 0o644)
                    os.replace(norm_tmp, target_file)
                    return tok, int(time.time()), ""
                except subprocess.TimeoutExpired:
                    return "", 0, f"live gen timed out after {GEN_TIMEOUT_SECONDS}s"
                finally:
                    for p in (tmp_path, tmp_path + ".norm", out_path, err_path):
                        try:
                            if os.path.exists(p):
                                os.unlink(p)
                        except OSError:
                            pass
            finally:
                if flock_fh is not None:
                    try:
                        fcntl.flock(flock_fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    try:
                        flock_fh.close()
                    except OSError:
                        pass
    finally:
        _GEN_SEM.release()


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

    def _send_json(self, code: int, obj: dict, extra_headers: dict | None = None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, str(hv))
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
                    "liveGen": LIVE_GEN_DEFAULT,
                    "autoProfiles": AUTO_PROFILES,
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
        is_unseen_auto = False
        if path == "/token":
            profile = PROFILES[0] if PROFILES else ""
        elif path.startswith("/token/"):
            profile = unquote(path[len("/token/") :]).strip()
            if not PROFILE_RE.match(profile):
                return self._send_json(400, {"ok": False, "error": "invalid profile name"})
            if PROFILES and profile not in PROFILES:
                if not AUTO_PROFILES:
                    return self._send_json(404, {"ok": False, "error": f"unknown profile: {profile}"})
                is_unseen_auto = True
            elif not PROFILES and AUTO_PROFILES:
                is_unseen_auto = True
        else:
            return self._send_json(404, {"ok": False, "error": "not found"})

        auth_code, auth_err, retry_after = _check_token_access(self, profile)
        if auth_code != 200:
            hdrs = {"Retry-After": retry_after} if retry_after > 0 else None
            return self._send_json(auth_code, {"ok": False, "error": auth_err}, extra_headers=hdrs)

        qs = parse_qs(parsed.query)
        fresh_q = (qs.get("fresh") or [""])[0].strip().lower()
        want_fresh = LIVE_GEN_DEFAULT or fresh_q in ("1", "true", "yes", "on")
        generated_fresh = False

        fp = _token_file_for_profile(profile)
        if want_fresh:
            tok, mtime, err = _generate_live_token(profile, no_cache=LIVE_NO_CACHE)
            generated_fresh = bool(tok)
        else:
            tok, mtime, err = _read_token_file(fp)
            if not tok and is_unseen_auto:
                tok, mtime, err = _generate_live_token(profile, no_cache=LIVE_NO_CACHE)
                generated_fresh = bool(tok)

        if not tok:
            return self._send_json(503, {"ok": False, "error": err or "token unavailable"})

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
                "fresh": generated_fresh,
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
