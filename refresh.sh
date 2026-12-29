#!/bin/sh
set -eu

INTERVAL="${REFRESH_INTERVAL_SECONDS:-180}"
VENDOR_DIR="${VENDOR_DIR:-/opt/turing-vendor}"
TURING_SDK_WIN="${TURING_SDK_WIN:-Z:\\opt\\turing-vendor\\turing-sdk}"
TURING_CHANNEL_ID="${TURING_CHANNEL_ID:-109137}"
OUTPUT_DIR="${OUTPUT_DIR:-/turing-token}"
OUTPUT_FILE="${OUTPUT_FILE:-$OUTPUT_DIR/device-token.txt}"
WINE_BIN="${WINE_BIN:-$(command -v wine64 2>/dev/null || command -v wine 2>/dev/null || echo /usr/lib/wine/wine64)}"
BASE_WINE_PREFIX="${WINEPREFIX:-/root/.wine}"
WINE_PROFILES="${WINE_PROFILES:-}"
WINE_PROFILES_DIR="${WINE_PROFILES_DIR:-/wine-profiles}"
MAX_BYTES=131072
STOP=0
HTTP_PID=""

export NODE_SKIP_PLATFORM_CHECK=1

trap 'STOP=1; if [ -n "${HTTP_PID:-}" ]; then kill "$HTTP_PID" 2>/dev/null || true; fi' TERM INT

mkdir -p "$OUTPUT_DIR"

if [ -n "${FEEDER_HTTP_PORT:-}" ] && [ -f /app/http_server.py ] && command -v python3 >/dev/null 2>&1; then
  python3 /app/http_server.py &
  HTTP_PID=$!
fi

valid_profile_name() {
  case "$1" in
    ""|*[!A-Za-z0-9._-]*) return 1 ;;
    *) return 0 ;;
  esac
}

ensure_wine_win10() {
  wp="$1"
  label="${2:-default}"
  if [ -f "$wp/.win10_set" ] && [ -f "$wp/drive_c/windows/system32/kernel32.dll" ]; then
    apply_wine_computer_name "$wp" "$label"
    return 0
  fi
  if [ ! -f "$wp/drive_c/windows/system32/kernel32.dll" ]; then
    rm -f "$wp/.update-timestamp" "$wp/.win10_set"
  fi
  mkdir -p "$wp"
  WINEPREFIX="$wp" timeout 90 "$WINE_BIN" wineboot -i >/dev/null 2>&1 || true
  WINEPREFIX="$wp" timeout 30 "$WINE_BIN" reg add 'HKCU\Software\Wine' /v Version /t REG_SZ /d win10 /f >/dev/null 2>&1 || true
  apply_wine_computer_name "$wp" "$label"
  WINEPREFIX="$wp" wineserver -w >/dev/null 2>&1 || true
  touch "$wp/.win10_set"
}

derive_desktop_name() {
  label="$1"
  if [ -n "${COMPUTER_NAME:-}" ]; then
    printf '%s' "$COMPUTER_NAME" | tr '[:lower:]' '[:upper:]' | cut -c1-15
    return 0
  fi
  if [ "${AUTO_DESKTOP_NAME:-1}" = "0" ]; then
    return 1
  fi
  seed="$(hostname 2>/dev/null || echo host)-$label"
  suffix="$(printf '%s' "$seed" | sha256sum | cut -c1-7 | tr '[:lower:]' '[:upper:]')"
  printf 'DESKTOP-%s' "$suffix"
}

apply_wine_computer_name() {
  wp="$1"
  label="${2:-default}"
  cname="$(derive_desktop_name "$label" || true)"
  [ -z "$cname" ] && return 0
  marker="$wp/.computer_name"
  if [ -f "$marker" ] && [ "$(cat "$marker" 2>/dev/null || true)" = "$cname" ]; then
    return 0
  fi
  WINEPREFIX="$wp" timeout 20 "$WINE_BIN" reg add 'HKLM\System\CurrentControlSet\Control\ComputerName\ComputerName' /v ComputerName /t REG_SZ /d "$cname" /f >/dev/null 2>&1 || true
  WINEPREFIX="$wp" timeout 20 "$WINE_BIN" reg add 'HKLM\System\CurrentControlSet\Control\ComputerName\ActiveComputerName' /v ComputerName /t REG_SZ /d "$cname" /f >/dev/null 2>&1 || true
  WINEPREFIX="$wp" timeout 20 "$WINE_BIN" reg add 'HKLM\System\CurrentControlSet\Services\Tcpip\Parameters' /v Hostname /t REG_SZ /d "$cname" /f >/dev/null 2>&1 || true
  WINEPREFIX="$wp" timeout 20 "$WINE_BIN" reg add 'HKLM\System\CurrentControlSet\Services\Tcpip\Parameters' /v 'NV Hostname' /t REG_SZ /d "$cname" /f >/dev/null 2>&1 || true
  printf '%s\n' "$cname" > "$marker"
}

_refresh_profile_locked() {
  label="$1"
  wp="$2"
  target_dir="$3"
  target_file="$4"

  mkdir -p "$target_dir"
  ensure_wine_win10 "$wp" "$label"

  out_file="$(mktemp)"
  err_file="$(mktemp)"
  tok_tmp="$(mktemp "$target_dir/.device-token.XXXXXX")"
  win_tmp="Z:$(printf '%s' "$tok_tmp" | tr '/' '\\')"

  cleanup() {
    rm -f "$out_file" "$err_file"
    if [ -n "$tok_tmp" ] && [ -f "$tok_tmp" ]; then
      rm -f "$tok_tmp"
    fi
  }

  # Redirect stdout/stderr to temp files so wineserver inheriting pipe FDs
  # can never block shell command substitution.
  if ! WINEPREFIX="$wp" timeout 60 "$WINE_BIN" "$VENDOR_DIR/node.exe" "Z:\\app\\gen-token.cjs" \
    --sdk "$TURING_SDK_WIN" \
    --channel "$TURING_CHANNEL_ID" \
    --out "$win_tmp" \
    >"$out_file" 2>"$err_file" </dev/null; then
    echo "[turing-feeder][$label] 生成失败：$(head -c 300 "$err_file" | tr '\r\n' ' ')" >&2
    cleanup
    return 1
  fi

  if [ ! -s "$tok_tmp" ]; then
    echo "[turing-feeder][$label] 输出文件为空：$(head -c 300 "$err_file" | tr '\r\n' ' ')" >&2
    cleanup
    return 1
  fi

  token="$(tr -d '\r\n' < "$tok_tmp")"
  byte_len="$(printf '%s' "$token" | wc -c | tr -d ' ')"
  if [ "$byte_len" -eq 0 ] || [ "$byte_len" -gt "$MAX_BYTES" ]; then
    echo "[turing-feeder][$label] 输出长度非法 (${byte_len}B，上限 ${MAX_BYTES}B)，已丢弃" >&2
    cleanup
    return 1
  fi

  printf '%s\n' "$token" > "${tok_tmp}.norm"
  chmod 0644 "${tok_tmp}.norm"
  mv -f "${tok_tmp}.norm" "$target_file"
  rm -f "$tok_tmp"
  tok_tmp=""

  echo "[turing-feeder][$label] 已刷新 $target_file (channel=$TURING_CHANNEL_ID len=${byte_len}B prefix=$wp)"
  cleanup
  return 0
}

refresh_profile() {
  label="$1"
  wp="$2"
  target_dir="$3"
  target_file="$4"

  if [ ! -f "$VENDOR_DIR/node.exe" ] || [ ! -d "$VENDOR_DIR/turing-sdk" ]; then
    echo "[turing-feeder] 缺少闭源依赖：$VENDOR_DIR/node.exe 或 $VENDOR_DIR/turing-sdk/（见 README.md）" >&2
    return 1
  fi

  mkdir -p "$wp"
  if command -v flock >/dev/null 2>&1; then
    (
      flock -w 45 9 || {
        echo "[turing-feeder][$label] 等待文件锁超时，跳过本轮" >&2
        exit 1
      }
      _refresh_profile_locked "$label" "$wp" "$target_dir" "$target_file"
    ) 9>"$wp/.wine.lock"
  else
    _refresh_profile_locked "$label" "$wp" "$target_dir" "$target_file"
  fi
}

refresh_round() {
  if [ -z "$WINE_PROFILES" ]; then
    refresh_profile "default" "$BASE_WINE_PREFIX" "$OUTPUT_DIR" "$OUTPUT_FILE" || true
    return 0
  fi
  OLD_IFS="$IFS"
  IFS=','
  for raw_p in $WINE_PROFILES; do
    p="$(printf '%s' "$raw_p" | tr -d ' \t\r\n')"
    if ! valid_profile_name "$p"; then
      echo "[turing-feeder] 跳过非法 profile 名称：$p" >&2
      continue
    fi
    refresh_profile "$p" "$WINE_PROFILES_DIR/$p" "$OUTPUT_DIR/$p" "$OUTPUT_DIR/$p/device-token.txt" || true
    [ "$STOP" -ne 0 ] && break
  done
  IFS="$OLD_IFS"
}

if [ -n "$WINE_PROFILES" ]; then
  echo "[turing-feeder] 启动多路模式，profiles=${WINE_PROFILES}，间隔 ${INTERVAL}s，channel=${TURING_CHANNEL_ID}"
else
  echo "[turing-feeder] 启动单路模式，间隔 ${INTERVAL}s，channel=${TURING_CHANNEL_ID}，输出目标 $OUTPUT_FILE"
fi

while [ "$STOP" -eq 0 ]; do
  refresh_round
  slept=0
  while [ "$STOP" -eq 0 ] && [ "$slept" -lt "$INTERVAL" ]; do
    sleep 1
    slept=$((slept + 1))
  done
done

if [ -n "${HTTP_PID:-}" ]; then
  kill "$HTTP_PID" 2>/dev/null || true
fi
echo "[turing-feeder] 收到退出信号，已停止"
