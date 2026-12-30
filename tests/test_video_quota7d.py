"""Batas video 7 hari: deteksi, parkir akun dari antrian, retry akun lain."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                      MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("quota7d_candidate", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)

    texts = (
        "Maaf, Episode 2 belum berhasil dibuat — batas video 7 hari di kanal "
        "bawaan sudah tercapai, jadi belum ada file MP4.",
        "batas video 7 hari terakhir sudah tercapai",
        "Kuota video mingguan sudah habis, coba lagi minggu depan.",
        "Your 7-day video limit has been reached.",
        "Weekly video quota exhausted.",
        "Muse: Anda telah mencapai batas pembuatan video mingguan. Tingkatkan sekarang untuk membuat lebih banyak video.",
    )
    for text in texts:
        assert app._is_video_quota_7d_error(Exception(text)), text
        assert app.MuseEngine._media_quota_exhausted(text), text
    for text in ("Video berhasil dibuat.", "batas video 7 hari akan reset besok",
                 "rolling 24h video quota is exhausted"):
        assert not app._is_video_quota_7d_error(Exception(text)), text
    print("PASS: deteksi batas 7 hari (ID/EN) tanpa false positive")

    long_pending = (
        "Siap, Episode 2 “Dua Penguasa Muara” sedang dibuat sebagai adegan baru: "
        + "muara bakau masa lalu di bawah bulan purnama, Sura masuk dari laut, " * 12
    )
    assert len(long_pending) > 500
    assert app.MuseEngine._media_status_pending(long_pending) is True
    assert app.MuseEngine._media_refusal_text(long_pending, "video") == ""
    print("PASS: balasan pending panjang 'Siap, ... sedang dibuat' dikenali & tidak jadi refusal")

    a1 = app.store.add_account({"hatch_sess": "one"}, "satu")
    a2 = app.store.add_account({"hatch_sess": "two"}, "dua")
    for a in app.store.accounts:
        a["ok"] = True

    now = int(time.time())
    until = app.store.mark_video_cooldown(a1["id"], texts[0], mode="quota7d")
    assert 86000 <= until - now <= 87000, until - now
    picked = app.store.pick_account(kind="video", record_use=False)
    assert picked["id"] == a2["id"], "akun kena batas 7 hari harus disingkirkan"
    assert not app.store.has_non_cooling_video_account(exclude_ids={a2["id"]})
    print("PASS: akun diparkir 1 hari dan dilewati antrian generate video")

    until2 = app.store.mark_video_cooldown(a1["id"], texts[0], mode="quota7d")
    assert 2 * 86400 - 300 <= until2 - int(time.time()) <= 2 * 86400 + 300
    print("PASS: kena lagi saat dicoba -> parkir memanjang 2 hari")

    app.store.record_video_success(a1["id"])
    acc = next(a for a in app.store.accounts if a["id"] == a1["id"])
    assert acc["video_cooldown_until"] == 0 and acc["video_quota7d_streak"] == 0
    print("PASS: sukses video mengembalikan akun ke antrian")
print("ALL PASS")
