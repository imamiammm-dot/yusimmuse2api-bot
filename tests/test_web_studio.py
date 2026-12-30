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
assert r_yusim.status_code == 200 and "Yusim AI Studio" in r_yusim.text
r_studio = client.get("/studio")
assert r_studio.status_code == 200 and "Yusim AI Studio" in r_studio.text
r_admin = client.get("/admin")
assert r_admin.status_code == 200 and "muse2api" in r_admin.text
print("PASS: host routing & HTML serving (/studio, /admin, Host: yusim.my.id)")

# 2. Auth check + overview + storyboard API
hdrs = {"x-api-key": CFG.api_key} if CFG.api_key else {}
if CFG.api_key:
    r_unauth = client.get("/studio/api/overview")
    assert r_unauth.status_code == 401
r_ov = client.get("/studio/api/overview", headers=hdrs)
assert r_ov.status_code == 200 and "accounts_ok" in r_ov.json() and "media" in r_ov.json()

r_sbs = client.get("/studio/api/storyboards", headers=hdrs)
assert r_sbs.status_code == 200 and "storyboards" in r_sbs.json()
print("PASS: studio auth, overview & storyboards endpoints")

# 3. Edit Video Pro endpoint (/studio/api/edit-pro) with real clip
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
            headers=hdrs,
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
