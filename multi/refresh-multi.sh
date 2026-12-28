#!/bin/sh
# Turing Feeder 多实例：每个容器独立 WINEPREFIX / token 输出 / 进程。
# 用法：refresh-multi.sh <instance-id> <output-dir>
# 环境：
#   INSTANCE_ID        实例号（1..N），用于派生实例标识
#   REFRESH_INTERVAL_SECONDS  刷新周期，默认 180
set -eu

INSTANCE_ID="${INSTANCE_ID:-${1:?missing INSTANCE_ID}}"
OUTPUT_DIR="${OUTPUT_DIR:-${2:-/turing-token}}"
VENDOR_DIR="${VENDOR_DIR:-/opt/turing-vendor}"
TURING_SDK_WIN="${TURING_SDK_WIN:-Z:\\opt\\turing-vendor\\turing-sdk}"
TURING_CHANNEL_ID="${TURING_CHANNEL_ID:-109137}"
OUTPUT_FILE="${OUTPUT_FILE:-$OUTPUT_DIR/device-token.txt}"
WINE_BIN="${WINE_BIN:-$(command -v wine64 2>/dev/null || command -v wine 2>/dev/null || echo /usr/lib/wine/wine64)}"
WINE_PREFIX_DIR="${WINEPREFIX:-/root/.wine}"
MAX_BYTES=131072
STOP=0

export NODE_SKIP_PLATFORM_CHECK=1

trap 'STOP=1' TERM INT

mkdir -p "$OUTPUT_DIR"

ensure_wine_win10() {
  if [ -f "$WINE_PREFIX_DIR/.win10_set" ]; then
    return 0
  fi
  mkdir -p "$WINE_PREFIX_DIR"
  timeout 60 "$WINE_BIN" reg add 'HKCU\Software\Wine' /v Version /t REG_SZ /d win10 /f >/dev/null 2>&1 || true
  touch "$WINE_PREFIX_DIR/.win10_set"
}

refresh_once() {
  if [ ! -f "$VENDOR_DIR/node.exe" ] || [ ! -d "$VENDOR_DIR/turing-sdk" ]; then
    echo "[turing-feeder:$INSTANCE_ID] 缺少闭源依赖：$VENDOR_DIR/node.exe 或 $VENDOR_DIR/turing-sdk/" >&2
    return 1
  fi

  ensure_wine_win10

  out_file="$(mktemp)"
  err_file="$(mktemp)"
  tok_tmp="$(mktemp "$OUTPUT_DIR/.device-token.XXXXXX")"
  win_tmp="Z:$(printf '%s' "$tok_tmp" | tr '/' '\\')"

  cleanup() {
    rm -f "$out_file" "$err_file"
    if [ -n "$tok_tmp" ] && [ -f "$tok_tmp" ]; then rm -f "$tok_tmp"; fi
  }

  # 每个容器跑自己的 wineserver（WINEPREFIX 独立）；stdout/stderr 重定向到临时
  # 文件，避免 wineserver 继承管道 FD 阻塞命令替换。
  if ! timeout 90 "$WINE_BIN" "$VENDOR_DIR/node.exe" "Z:\\app\\gen-token.cjs" \
    --sdk "$TURING_SDK_WIN" \
    --channel "$TURING_CHANNEL_ID" \
    --out "$win_tmp" \
    >"$out_file" 2>"$err_file" </dev/null; then
    echo "[turing-feeder:$INSTANCE_ID] 生成失败：$(head -c 300 "$err_file" | tr '\r\n' ' ')" >&2
    cleanup
    return 1
  fi

  if [ ! -s "$tok_tmp" ]; then
    echo "[turing-feeder:$INSTANCE_ID] 输出文件为空：$(head -c 300 "$err_file" | tr '\r\n' ' ')" >&2
    cleanup
    return 1
  fi

  token="$(tr -d '\r\n' < "$tok_tmp")"
  byte_len="$(printf '%s' "$token" | wc -c | tr -d ' ')"
  if [ "$byte_len" -eq 0 ] || [ "$byte_len" -gt "$MAX_BYTES" ]; then
    echo "[turing-feeder:$INSTANCE_ID] 输出长度非法 (${byte_len}B，上限 ${MAX_BYTES}B)，已丢弃" >&2
    cleanup
    return 1
  fi

  # 规范化 LF + 结尾换行，并保证网关容器可读
  printf '%s\n' "$token" > "${tok_tmp}.norm"
  chmod 0644 "${tok_tmp}.norm"
  mv -f "${tok_tmp}.norm" "$OUTPUT_FILE"
  rm -f "$tok_tmp"
  tok_tmp=""

  echo "[turing-feeder:$INSTANCE_ID] 已刷新 $OUTPUT_FILE (channel=$TURING_CHANNEL_ID len=${byte_len}B)"
  cleanup
  return 0
}

INTERVAL="${REFRESH_INTERVAL_SECONDS:-180}"
echo "[turing-feeder:$INSTANCE_ID] 启动，刷新间隔 ${INTERVAL}s，输出目标 $OUTPUT_FILE，prefix=$WINE_PREFIX_DIR"
while [ "$STOP" -eq 0 ]; do
  refresh_once || true
  slept=0
  while [ "$STOP" -eq 0 ] && [ "$slept" -lt "$INTERVAL" ]; do
    sleep 1
    slept=$((slept + 1))
  done
done
echo "[turing-feeder:$INSTANCE_ID] 收到退出信号，已停止"
