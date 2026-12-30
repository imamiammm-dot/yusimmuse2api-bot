"""Akun workspace-unavailable dilewati pick_account; helper error sesi."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["MUSE2API_HOME"] = tempfile.mkdtemp(prefix="m2a-unavail-")
import app  # noqa: E402
from engine import MuseSessionUnavailable  # noqa: E402

a = app.store.add_account({"hatch_sess": "a"}, label="bad", cookies_exp={})
b = app.store.add_account({"hatch_sess": "b"}, label="good", cookies_exp={})
app.store.mark_session_unavailable(a["id"], cooldown=1800)
picked = app.store.pick_account(kind="video", record_use=False)
assert picked["id"] == b["id"], picked
picked = app.store.pick_account(record_use=False)
assert picked["id"] == b["id"], picked
app.store.clear_session_unavailable(a["id"])
assert app._is_session_unavailable_error(MuseSessionUnavailable("x"))
assert app._is_session_unavailable_error(Exception("找不到聊天输入框"))
assert not app._is_session_unavailable_error(Exception("quota habis"))
print("ALL SESSION UNAVAILABLE SKIP TESTS PASSED")
