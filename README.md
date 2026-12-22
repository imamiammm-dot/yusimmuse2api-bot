# MUSE2API + Bot Telegram (Bahasa Indonesia & Multibahasa)

Platform otomasi & API yang membungkus **[muse.ai](https://muse.ai/)** menjadi layanan **RESTful API kompatibel OpenAI**, dilengkapi **Panel Admin Web**, **Bot Telegram interaktif**, **Auto-Login OTP TempMail**, **Storyboard Serial**, **Studio Narasi**, **Google Drive Auto-Upload**, **VPN OpenVPN**, dan **Sistem Billing & Isolasi Sesi per User ID**.

> **Bahasa Utama: Bahasa Indonesia**, sekaligus tetap mendukung deteksi otomatis & antarmuka **English**, **中文 (Mandarin)**, dan bahasa lainnya (baik pada Panel Admin, Ekstensi Browser, transkrip audio Whisper, penyusunan Storyboard/Narasi, maupun deteksi pesan error Muse AI).

---

## Fitur Utama

### 1. API Kompatibel OpenAI + Panel Web Admin
- **Chat & Kode (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`)**: mendukung teks, gambar (multimodal), dan output streaming SSE.
- **Buat & Edit Gambar (`/v1/images/generations`, `/v1/images/edits`, `/v1/images/tasks`)**.
- **Buat Video (`/v1/videos`, `/v1/videos/{task_id}/cancel`)**: mendukung text-to-video, image-to-video, kontrol durasi/rasio, rotasi multi-akun otomatis, cooldown 24 jam, dan pembatalan tugas live.
- **Panel Admin Web (`/admin`)**: berbahasa utama **Bahasa Indonesia** dengan opsi ganti bahasa ke **English** dan **中文** di pojok kanan atas.

### 2. Bot Telegram Interaktif (`telegram_bot.py`)
- **Auto-Login OTP Otomatis (`auto_login.py`)**: mendukung login 1 akun maupun banyak akun berurutan (*multi-login 1 per 1*) dengan pencarian OTP otomatis dari `mail.xzm.web.id` (TempMail).
- **Sistem Billing & Isolasi Sesi per User ID (`bot_access.py`)**:
  - `TELEGRAM_ADMIN_ID` memiliki akses Admin Permanen penuh.
  - ID Telegram lain otomatis menunggu persetujuan Admin melalui notifikasi interaktif (preset durasi **1 Jam – 30 Hari, Permanen**, atau **Durasi Custom** sesuai keinginan Admin).
  - Setiap User ID memiliki **sesi, riwayat chat, daftar akun `muse.ai`, koneksi Google Drive, storyboard, proyek narasi, dan file media yang terpisah**.
- **Storyboard & Serial Video (`storyboard.py`)**: menyusun naskah multi-episode otomatis dengan AI atau manual, menjaga konsistensi gaya & foto karakter, serta menggabungkan episode menjadi 1 video via FFmpeg.
- **Studio Narasi (`narration_studio.py`)**: kirim audio narasi panjang (mis. 7+ menit) → transkrip otomatis lokal pakai `faster-whisper` (deteksi otomatis Bahasa Indonesia, Inggris, dan bahasa lainnya) → AI merancang visual & titik jeda **Sisipan Kisah** → penggabungan video menjaga suara asli narator.
- **Google Drive Auto-Upload (`gdrive_sync.py`)**: video >47 MB / 300+ MB otomatis diunggah ke Google Drive memakai `rclone` (mendukung OAuth pribadi per user).
- **VPN OpenVPN & Proxy (`vpn_ovpn.py`, `proxy.py`)**: unggah/hubungkan profil `.ovpn` atau pasang proxy HTTP/SOCKS5 langsung dari bot.
- **Tombol Stop Proses (`/stop` / `🛑 Stop Proses`)**: hentikan proses render video, serial, narasi, atau antrean login kapan saja langsung dari Telegram.

---

## Instalasi Cepat di PC Linux

Lihat panduan lengkap di **[INSTALL_ID.md](INSTALL_ID.md)**:

```bash
git clone <URL_REPO_GITHUB_ANDA> muse2api
cd muse2api
chmod +x install.sh start.sh launcher.sh
./install.sh
```

Lalu edit `.env` (dari `.env.example`), isi `TELEGRAM_BOT_TOKEN` & `TELEGRAM_ADMIN_ID`, dan jalankan:

```bash
systemctl --user start muse2api.service muse2api-bot.service
```

---

## Dokumentasi Tambahan
- [INSTALL_ID.md](INSTALL_ID.md) — Panduan instalasi lengkap & konfigurasi `.env` / `systemd`
- [GENERATION_QUEUE.md](GENERATION_QUEUE.md) — Cara kerja antrean & batas waktu generasi
- [VERSION_REPORTING.md](VERSION_REPORTING.md) — Pelaporan versi & pembaruan
- [extension/README.md](extension/README.md) — Pemasangan ekstensi Chrome impor cookie
