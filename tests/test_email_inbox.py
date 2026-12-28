"""Inbox email mail.xzm.web.id: validasi domain + normalisasi pesan."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

with tempfile.TemporaryDirectory() as home:
    os.environ.setdefault("MUSE2API_HOME", home)
    os.environ.setdefault("MUSE2API_PROFILE_ROOT", home)
    os.environ.setdefault("MUSE2API_KEY", "test-only")
    import auto_login


def test_validate_inbox_address():
    assert auto_login.validate_inbox_address("Akun1@XZM.web.id") == "Akun1@xzm.web.id"
    assert auto_login.validate_inbox_address(" a@mail.xzm.web.id ") == "a@mail.xzm.web.id"
    for bad in ("", "bukan-email", "a@gmail.com", "a@xzm.web.id.evil.com",
                "a@evilxzm.web.id", "@xzm.web.id"):
        try:
            auto_login.validate_inbox_address(bad)
        except ValueError:
            continue
        raise AssertionError(f"seharusnya ditolak: {bad!r}")


def test_normalize_inbox_message_variants():
    m = auto_login.normalize_inbox_message({
        "id": 7,
        "sender": {"name": "Muse", "email": "noreply@muse.ai"},
        "subject": "Kode verifikasi",
        "html": "<p>Kode Anda<br><b>123456</b></p><script>x()</script>",
        "receivedAt": "2026-12-28T06:00:00Z",
    })
    assert m["id"] == "7"
    assert m["from"] == "Muse <noreply@muse.ai>"
    assert "123456" in m["body"] and "<" not in m["body"]
    assert m["received_at"] == "2026-12-28T06:00:00Z"

    m2 = auto_login.normalize_inbox_message({
        "from_address": "a@b.c", "title": "Halo", "text": "isi",
        "timestamp": 1767000000000,
    })
    assert m2["from"] == "a@b.c" and m2["subject"] == "Halo"
    assert m2["body"] == "isi"

    big = auto_login.normalize_inbox_message({"body": "x" * 30000})
    assert len(big["body"]) == 20000


def test_get_inbox_sorted_newest_first():
    client = auto_login.TempMailClient()
    client.get_messages = lambda addr: [
        {"subject": "lama", "received_at": "2026-12-27T00:00:00Z"},
        {"subject": "baru", "received_at": "2026-12-28T00:00:00Z"},
        {"subject": "tanpa waktu"},
    ]
    msgs = client.get_inbox("akun@xzm.web.id")
    assert [m["subject"] for m in msgs] == ["baru", "lama", "tanpa waktu"]
    try:
        client.get_inbox("akun@gmail.com")
    except ValueError:
        pass
    else:
        raise AssertionError("domain luar harus ditolak sebelum fetch")


if __name__ == "__main__":
    test_validate_inbox_address()
    test_normalize_inbox_message_variants()
    test_get_inbox_sorted_newest_first()
    print("OK 3/3")
