# Pelaporan Versi Terpasang & Pembaruan Eksplisit

Pengecekan versi melaporkan `version.json` terpasang dan commit lokal secara terpisah dari remote yang dikonfigurasi. Pengecekan ini hanya baca (*read-only*), tidak pernah mengunduh kode diam-diam, merestart layanan, atau menimpa SHA lokal.

`MUSE2API_REPOSITORY` mengarah ke repository sumber dan `MUSE2API_REPO_REF` default-nya adalah `main` (keduanya dapat diubah melalui environment variable). Pada deploy berbasis Docker image, `MUSE2API_MANAGED_DEPLOYMENT=1` menonaktifkan upgrade di dalam kontainer agar pembaruan dilakukan lewat build image baru.

Pembaruan eksplisit dari source mengunci commit SHA penuh yang terverifikasi, menjaga file `.env` dan folder `data/`, serta menolak dijalankan saat masih ada tugas aktif atau mengantre.
