# Panduan Instalasi Ulang di PC Linux Lain

## 1. Clone & Instal Dependensi
```bash
git clone <URL_REPO_GITHUB_ANDA> muse2api
cd muse2api
chmod +x install.sh start.sh launcher.sh
./install.sh
```

Skrip `./install.sh` otomatis:
- Memeriksa/menginstal `python3`, `venv`, `ffmpeg`, `chromium`, `openvpn`, `rclone`
- Membuat virtual environment `venv/` dan menginstal `requirements.txt` (termasuk `faster-whisper` & `numpy`)
- Membuat `.env` dari `.env.example`
- Mendaftarkan service `systemd --user` (`muse2api.service` & `muse2api-bot.service`)

## 2. Isi Konfigurasi `.env`
Edit `.env` lalu isi minimal:
```env
TELEGRAM_BOT_TOKEN=token_bot_dari_botfather
TELEGRAM_ADMIN_ID=user_id_telegram_anda
TEMPMAIL_BASE_URL=https://mail.xzm.web.id
```
Opsional untuk Google Drive auto-upload (`>47 MB`):
```env
MUSE2API_GDRIVE_CLIENT_ID=...
MUSE2API_GDRIVE_CLIENT_SECRET=...
```

## 3. Jalankan Layanan
```bash
systemctl --user start muse2api.service muse2api-bot.service
systemctl --user status muse2api.service muse2api-bot.service
```
Atau jalankan tanpa systemd:
```bash
./start.sh
```

## 4. (Opsional) Izin OpenVPN Tanpa Password
Jika ingin mengaktifkan/mengganti profil `.ovpn` langsung dari tombol VPN di bot Telegram:
```bash
echo "$USER ALL=(ALL) NOPASSWD: /usr/sbin/openvpn, /usr/bin/pkill" | sudo tee /etc/sudoers.d/muse2api-ovpn
```
