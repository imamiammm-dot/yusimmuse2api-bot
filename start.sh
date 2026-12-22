#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

mkdir -p data/logs

HOST="${MUSE2API_HOST:-0.0.0.0}"
PORT="${MUSE2API_PORT:-18610}"

echo "[*] Menjalankan muse2api di ${HOST}:${PORT}..."
"$DIR/venv/bin/python" -m uvicorn app:app --host "$HOST" --port "$PORT" > data/logs/muse2api.log 2>&1 &
API_PID=$!

BOT_PID=""
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
  echo "[*] Menjalankan telegram_bot.py..."
  "$DIR/venv/bin/python" "$DIR/telegram_bot.py" > data/logs/telegram_bot.log 2>&1 &
  BOT_PID=$!
else
  echo "[!] TELEGRAM_BOT_TOKEN kosong di .env — bot Telegram tidak dijalankan."
fi

cleanup() {
  echo "[*] Menghentikan layanan..."
  [ -n "$BOT_PID" ] && kill "$BOT_PID" 2>/dev/null || true
  kill "$API_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

wait "$API_PID"
