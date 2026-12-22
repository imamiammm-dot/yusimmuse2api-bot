# Batas Waktu Antrean & Generasi Terpisah

Anggaran waktu pembuatan gambar/video baru mulai dihitung setelah tugas memperoleh slot konkurensi sekaligus akun aktif. Waktu tunggu slot awal maupun waktu tunggu retry akun memakai anggaran antrean terpisah, bukan jatah waktu generasi.

Panel Daftar Akun menyediakan pengaturan batas tunggu antrean tersebut. Endpoint `GET/PUT /admin/generation-queue` (dengan autentikasi) membaca atau menyimpan `{ "queue_timeout": 3600 }` ke `data/generation-queue.json`; nilai `0` berarti antre tanpa batas waktu. Perubahan berlaku untuk tugas baru tanpa mengubah batas timeout gambar/video yang ada.

Catatan tugas menyimpan akun, percobaan, error asli, durasi antre, waktu generasi murni, serta total durasi. Tugas video berjalan asinkron; untuk gambar yang mungkin menunggu lebih lama dari timeout HTTP klien, gunakan `/v1/images/tasks` lalu lakukan polling pada ID tugas yang sudah ada.
