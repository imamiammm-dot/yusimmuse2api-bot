#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "=== Instalasi muse2api + Bot Telegram + Studio Narasi ==="

if command -v apt-get >/dev/null 2>&1; then
  echo "[*] Memeriksa paket sistem (python3-venv, ffmpeg, chromium, openvpn, unzip)..."
  sudo apt-get update -qq || true
  sudo apt-get install -y python3 python3-venv python3-pip ffmpeg openvpn unzip curl || true
  if ! command -v chromium >/dev/null 2>&1 && ! command -v chromium-browser >/dev/null 2>&1 && ! command -v google-chrome >/dev/null 2>&1; then
    sudo apt-get install -y chromium || sudo apt-get install -y chromium-browser || true
  fi
fi

if [ ! -d "$DIR/venv" ]; then
  echo "[*] Membuat Python virtual environment..."
  python3 -m venv "$DIR/venv"
fi

echo "[*] Menginstal dependensi Python..."
"$DIR/venv/bin/pip" install --upgrade pip
"$DIR/venv/bin/pip" install -r "$DIR/requirements.txt"

if ! command -v rclone >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/rclone" ]; then
  echo "[*] Menginstal rclone untuk upload Google Drive..."
  mkdir -p "$HOME/.local/bin"
  TMP_RC="$(mktemp -d)"
  ARCH="$(uname -m)"
  RC_ARCH="amd64"
  [ "$ARCH" = "aarch64" ] && RC_ARCH="arm64"
  curl -fsSL "https://downloads.rclone.org/rclone-current-linux-${RC_ARCH}.zip" -o "$TMP_RC/rclone.zip"
  unzip -q "$TMP_RC/rclone.zip" -d "$TMP_RC"
  cp "$TMP_RC"/rclone-*/rclone "$HOME/.local/bin/rclone"
  chmod +x "$HOME/.local/bin/rclone"
  rm -rf "$TMP_RC"
fi

mkdir -p "$DIR/data/logs" "$DIR/data/media" "$DIR/data/downloads" "$DIR/data/ovpn" "$DIR/data/sessions"

if [ ! -f "$DIR/.env" ]; then
  cp "$DIR/.env.example" "$DIR/.env"
  echo "[*] File .env dibuat dari .env.example — silakan isi TELEGRAM_BOT_TOKEN & TELEGRAM_ADMIN_ID di $DIR/.env"
fi

if command -v systemctl >/dev/null 2>&1; then
  UNIT_DIR="$HOME/.config/systemd/user"
  mkdir -p "$UNIT_DIR"

  cat > "$UNIT_DIR/muse2api.service" <<EOF
[Unit]
Description=muse2api API Server
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$DIR/venv/bin/python -m uvicorn app:app --host 0.0.0.0 --port 18610
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

  cat > "$UNIT_DIR/muse2api-bot.service" <<EOF
[Unit]
Description=muse2api Telegram Bot
After=network-online.target muse2api.service
Wants=muse2api.service

[Service]
Type=simple
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=$DIR/venv/bin/python $DIR/telegram_bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

  systemctl --user daemon-reload || true
  systemctl --user enable muse2api.service muse2api-bot.service || true
  echo "[*] Service systemd user terpasang (muse2api.service & muse2api-bot.service)."
fi

echo ""
echo "=== Instalasi Selesai ==="
echo "1. Edit $DIR/.env (isi TELEGRAM_BOT_TOKEN, TELEGRAM_ADMIN_ID, TEMPMAIL_BASE_URL, dll)."
echo "2. Jalankan layanan:"
echo "   systemctl --user start muse2api.service muse2api-bot.service"
echo "   atau manual: ./start.sh"
echo "3. (Opsional untuk fitur VPN di bot) izinkan sudo OpenVPN tanpa password:"
echo '   echo "$USER ALL=(ALL) NOPASSWD: /usr/sbin/openvpn, /usr/bin/pkill" | sudo tee /etc/sudoers.d/muse2api-ovpn'
