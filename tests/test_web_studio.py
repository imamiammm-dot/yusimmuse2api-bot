"""Tes halaman Web Studio AI (/studio & Host yusim.my.id) dan endpoint /studio/api/*."""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fastapi.testclient import TestClient
import app as m2a_app
from config import CFG

client = TestClient(m2a_app.app)

# 1. Host routing: yusim.my.id -> Studio HTML, domain lain -> Admin HTML, /studio -> Studio HTML
r_yusim = client.get("/", headers={"host": "yusim.my.id"})
assert r_yusim.status_code == 200 and "MUSE IMAM" in r_yusim.text
r_studio = client.get("/studio")
assert r_studio.status_code == 200 and "MUSE IMAM" in r_studio.text
r_admin = client.get("/admin")
assert r_admin.status_code == 200 and "muse2api" in r_admin.text
for asset_url in ("/favicon.ico", "/apple-touch-icon.png", "/studio/assets/muse-imam-icon.png", "/studio/assets/favicon-32x32.png"):
    ra = client.get(asset_url)
    assert ra.status_code == 200 and len(ra.content) > 100, asset_url
print("PASS: host routing, MUSE IMAM branding & favicon/logo assets")

# 2. Auth check: public studio mode vs locked admin/v1
os.environ["MUSE2API_STUDIO_PUBLIC"] = "0"
hdrs = {"x-api-key": CFG.api_key} if CFG.api_key else {}
if CFG.api_key:
    assert client.get("/studio/api/overview").status_code == 401
    assert client.get("/admin/status").status_code == 401

os.environ["MUSE2API_STUDIO_PUBLIC"] = "1"
r_ov_pub = client.get("/studio/api/overview")
assert r_ov_pub.status_code == 200 and r_ov_pub.json().get("public_studio") is True
if CFG.api_key:
    assert client.get("/admin/status").status_code == 401

r_sbs = client.get("/studio/api/storyboards")
assert r_sbs.status_code == 200 and "storyboards" in r_sbs.json()

# Storyboard manual create + upload-script + auto_job snapshot + delete
r_up = client.post(
    "/studio/api/storyboards/upload-script",
    files=[("file", ("script.txt", b"Serial Uji\n1. Adegan satu\n2. Adegan dua", "text/plain"))],
)
assert r_up.status_code == 200 and "Adegan satu" in r_up.json().get("text", "")
r_cr = client.post(
    "/studio/api/storyboards",
    json={"mode": "manual", "title": "Uji Auto", "prompt": "1. Adegan satu\n2. Adegan dua", "duration": 6, "aspect_ratio": "9:16"},
)
assert r_cr.status_code == 200
sb_id = r_cr.json()["id"]
r_det = client.get(f"/studio/api/storyboards/{sb_id}")
assert r_det.status_code == 200 and "auto_job" in r_det.json()
assert client.patch(f"/studio/api/storyboards/{sb_id}", json={"auto_ref": False, "genre": "Aksi"}).status_code == 200
assert client.patch(f"/studio/api/storyboards/{sb_id}/episodes/1", json={"prompt": "Adegan satu revisi", "dialog": "Halo"}).status_code == 200
assert client.post(f"/studio/api/storyboards/{sb_id}/refs", files=[("images", ("ref.jpg", b"\xff\xd8\xff\xd9", "image/jpeg"))]).status_code == 200
assert client.delete(f"/studio/api/storyboards/{sb_id}/refs").status_code == 200
assert client.post(f"/studio/api/storyboards/{sb_id}/render-auto/cancel").status_code == 200
assert client.delete(f"/studio/api/storyboards/{sb_id}").status_code == 200
assert client.get("/studio/api/tasks").status_code == 200
assert client.get("/studio/api/narration").status_code == 200
print("PASS: studio public access, storyboard parity/refs/patch, tasks, narration list, while /admin stays locked")

# 3. Edit Video Pro endpoint (/studio/api/edit-pro) with real clip (tanpa x-api-key saat public)
with tempfile.TemporaryDirectory() as tmp:
    src = os.path.join(tmp, "in.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "color=c=navy:s=640x360:d=1.5:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=1.5",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", src,
        ],
        capture_output=True, check=True,
    )
    with open(src, "rb") as f:
        r_ed = client.post(
            "/studio/api/edit-pro",
            files=[("videos", ("in.mp4", f, "video/mp4"))],
            data={"aspect_ratio": "9:16", "speed": "1.0", "color_grade": "auto", "watermark": "@yusim"},
        )
    assert r_ed.status_code == 200, r_ed.text
    body = r_ed.json()
    assert body.get("ok") and body.get("url", "").startswith("/v1/media/vedit_web_")
    out_file = os.path.join(CFG.media_dir, body["filename"])
    assert os.path.isfile(out_file)
    try:
        os.remove(out_file)
    except OSError:
        pass
print("PASS: /studio/api/edit-pro real ffmpeg processing")
print("ALL WEB STUDIO TESTS PASSED")
