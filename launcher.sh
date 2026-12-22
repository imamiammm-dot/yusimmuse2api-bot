#!/usr/bin/env bash
set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f "$DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "$DIR/.env"
  set +a
fi

PORT="${MUSE2API_PORT:-18610}"
ADMIN_URL="${MUSE2API_PUBLIC_BASE:-http://127.0.0.1:${PORT}}"
ADMIN_URL="${ADMIN_URL%/}/admin"

SERVICES=("muse2api.service" "muse2api-bot.service")
systemctl --user list-unit-files muse2api-tunnel.service >/dev/null 2>&1 && SERVICES+=("muse2api-tunnel.service")

is_active() {
  systemctl --user is-active --quiet "$1"
}

all_active() {
  for svc in "${SERVICES[@]}"; do
    is_active "$svc" || return 1
  done
}

start_services() {
  systemctl --user start "${SERVICES[@]}"
  sleep 1
}

if ! all_active; then
  start_services
fi

if command -v zenity >/dev/null 2>&1; then
  while true; do
    if is_active "muse2api.service"; then
      S_API="🟢 Aktif (http://127.0.0.1:${PORT})"
    else
      S_API="🔴 Mati"
    fi
    if is_active "muse2api-bot.service"; then
      S_BOT="🟢 Aktif"
    else
      S_BOT="🔴 Mati"
    fi

    TUN_LINE=""
    if systemctl --user list-unit-files muse2api-tunnel.service >/dev/null 2>&1; then
      if is_active "muse2api-tunnel.service"; then
        TUN_LINE="\n• Cloudflare Tunnel: 🟢 Aktif (${ADMIN_URL%/admin})"
      else
        TUN_LINE="\n• Cloudflare Tunnel: 🔴 Mati"
      fi
    fi

    CHOICE=$(zenity --list \
      --title="Muse2API Control" \
      --text="Status Layanan Lokal:\n• Server API: $S_API\n• Bot Telegram: $S_BOT${TUN_LINE}\n\nPilih aksi:" \
      --column="Aksi" --column="Keterangan" \
      --width=480 --height=330 \
      "Aktifkan" "Nyalakan Server & Bot" \
      "Buka Admin" "Buka Panel Admin ($ADMIN_URL)" \
      "Restart" "Restart Server & Bot Telegram" \
      "Matikan" "Hentikan Server & Bot Telegram" \
      "Lihat Log" "Tampilkan log live di terminal" 2>/dev/null) || exit 0

    case "$CHOICE" in
      "Aktifkan")
        start_services
        ;;
      "Buka Admin")
        xdg-open "$ADMIN_URL" >/dev/null 2>&1 &
        exit 0
        ;;
      "Restart")
        systemctl --user restart "${SERVICES[@]}"
        sleep 1
        ;;
      "Matikan")
        systemctl --user stop "${SERVICES[@]}"
        sleep 1
        ;;
      "Lihat Log")
        xfce4-terminal -T "Muse2API Logs" -e "journalctl --user -u muse2api.service -u muse2api-bot.service -f" >/dev/null 2>&1 &
        exit 0
        ;;
      *)
        exit 0
        ;;
    esac
  done
else
  start_services
fi
