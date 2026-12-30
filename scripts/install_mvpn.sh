#!/usr/bin/env bash
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Jalankan script ini dengan sudo: sudo bash $0" >&2
  exit 1
fi

DIR="/home/imam/.gemini/antigravity/scratch/muse2api"
PY="$DIR/venv/bin/python"

install -m 0755 -o root -g root "$DIR/scripts/mvpn_ctl.py" /usr/local/bin/muse-mvpn-ctl.py
cat > /usr/local/bin/muse-mvpn-ctl <<EOF
#!/bin/sh
exec "$PY" /usr/local/bin/muse-mvpn-ctl.py "\$@"
EOF
chown root:root /usr/local/bin/muse-mvpn-ctl
chmod 0755 /usr/local/bin/muse-mvpn-ctl

cat > /etc/sudoers.d/muse-mvpn <<'EOF'
imam ALL=(root) NOPASSWD: /usr/local/bin/muse-mvpn-ctl
EOF
chmod 0440 /etc/sudoers.d/muse-mvpn
visudo -cf /etc/sudoers.d/muse-mvpn

echo "OK: /usr/local/bin/muse-mvpn-ctl dan /etc/sudoers.d/muse-mvpn berhasil dipasang."
