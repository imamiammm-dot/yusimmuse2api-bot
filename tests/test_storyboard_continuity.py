"""Kontinuitas storyboard: kunci akun, paket data, referensi otomatis."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as home:
    os.environ.update(MUSE2API_HOME=home, MUSE2API_PROFILE_ROOT=home,
                      MUSE2API_KEY="test-only")
    spec = importlib.util.spec_from_file_location("continuity_candidate", ROOT / "app.py")
    app = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = app
    spec.loader.exec_module(app)
    import storyboard

    a1 = app.store.add_account({"hatch_sess": "one"}, "satu")
    a2 = app.store.add_account({"hatch_sess": "two"}, "dua")
    for a in app.store.accounts:
        a["ok"] = True
    picked = app.store.pick_account(kind="video", preferred_id=a2["id"],
                                    record_use=False)
    assert picked["id"] == a2["id"], "akun terkunci harus dipilih"
    app.store.mark_video_cooldown(a2["id"], "batas 7 hari", mode="quota7d")
    picked = app.store.pick_account(kind="video", preferred_id=a2["id"],
                                    record_use=False)
    assert picked["id"] == a1["id"], "cooldown harus pindah akun"
    print("PASS: kunci akun storyboard + fallback saat cooldown")

    sb = {
        "id": "sb_test", "title": "Serial Uji", "style": "Animasi 3D hangat",
        "characters": "Bima, anak 10 tahun, kaos merah",
        "video_style": "Animasi 3D", "genre": "Keluarga",
        "aspect_ratio": "9:16", "duration": 10, "transition": "new",
        "pinned_account_id": a1["id"], "ref_images": [],
        "episodes": [
            {"num": 1, "title": "Awal", "prompt": "Bima di pasar",
             "summary": "Bima menemukan kucing", "dialog": "Halo kucing",
             "status": "done", "media_filename": ""},
            {"num": 2, "title": "Lanjut", "prompt": "Bima pulang",
             "summary": "", "status": "pending", "media_filename": ""},
        ],
    }
    payload = storyboard.build_episode_payload(sb, 2)
    assert payload["preferred_account_id"] == a1["id"]
    for needle in ("Animasi 3D", "Keluarga", "kaos merah",
                   "Bima menemukan kucing", "Halo kucing"):
        assert needle in payload["prompt"], needle
    print("PASS: paket kontinuitas lengkap ikut terkirim ke akun mana pun")

    # Non-first-frame check: auto_refs / ref_images di mode 'new' wajib pakai @Image1
    # & reference_mode='character' agar build_video_prompt tidak memaksa frame awal detik ke-0.
    ref_jpg = os.path.join(home, "char.jpg")
    with open(ref_jpg, "wb") as f:
        f.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
    sb_ref = dict(sb, ref_images=[ref_jpg], visual_style="3d", video_style="Film sinematik realistis")
    p2 = storyboard.build_episode_payload(sb_ref, 2)
    assert "@Image1" in p2["prompt"], p2["prompt"]
    assert p2.get("reference_mode") == "character", p2
    assert "photorealistic" in p2["prompt"].lower() and "3d cgi" not in p2["prompt"].lower(), p2["prompt"]
    api_prompt = app.build_video_prompt(app.VideoRequest(**p2))
    assert "JANGAN jadikan gambar referensi mana pun sebagai frame pertama" in api_prompt, api_prompt
    assert "gambar pertama sebagai frame awal" not in api_prompt, api_prompt
    # Scene Baru langsung via VideoRequest.reference_mode="character" vs default (frame pertama)
    p = app.build_video_prompt(
        app.VideoRequest(
            prompt="@Image1 scene baru",
            images=["a", "b"],
            reference_mode="character",
            aspect_ratio="9:16",
            duration=10,
        ),
        ["image", "image"],
    )
    assert "JANGAN jadikan gambar referensi mana pun sebagai frame pertama" in p
    assert "gambar pertama sebagai frame awal" not in p
    p_def = app.build_video_prompt(
        app.VideoRequest(prompt="x", images=["a"], aspect_ratio="9:16", duration=10),
        ["image"],
    )
    assert "frame pertama" in p_def
    sb_voice = dict(
        sb,
        video_style="Story telling narasi (suara pencerita + visual ilustrasi)",
        voice_gender="Perempuan",
        voice_age="Dewasa muda (19-30 tahun)",
        voice_accent="Logat Sunda",
    )
    pv = storyboard.build_episode_payload(sb_voice, 1)
    assert "suara Perempuan" in pv["prompt"] and "Logat Sunda" in pv["prompt"] and "19-30" in pv["prompt"], pv["prompt"]
    print("PASS: mode new pakai @Image1 + reference_mode=character, voice spec, & video_style realistis sinkron")
print("ALL PASS")
