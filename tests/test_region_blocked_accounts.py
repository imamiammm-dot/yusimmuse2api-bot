"""Saran hapus akun blokir region: flag permanen, migrasi, pemilihan akun."""
import os
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from store import Store  # noqa: E402


def _store(tmp):
    cfg = types.SimpleNamespace(
        accounts_file=os.path.join(tmp, "accounts.json"),
        tasks_file=os.path.join(tmp, "tasks.json"),
    )
    return Store(cfg)


def _acc(aid, **kw):
    base = {"id": aid, "label": aid, "cookies": {"hatch_sess": "x"},
            "enabled": True, "ok": True, "created_at": int(time.time())}
    base.update(kw)
    return base


def test_flag_persists_after_cooldown_and_ignore_clears():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.accounts = [_acc("a1")]
        assert st.mark_region_blocked("a1", "region tidak didukung")
        st.mark_video_cooldown("a1", "[REGION_RESTRICTED] x", mode="quota")
        st.accounts[0]["video_cooldown_until"] = 0
        items = st.list_region_blocked()
        assert [i["id"] for i in items] == ["a1"], items
        assert items[0]["region_blocked_reason"] == "region tidak didukung"
        assert st.clear_region_blocked("a1")
        assert st.list_region_blocked() == []
        assert st.accounts[0]["video_cooldown_reason"] == ""


def test_legacy_cooldown_reason_migrates_into_list():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.accounts = [_acc("lama", video_cooldown_reason="[REGION_RESTRICTED] negara tidak didukung",
                            video_cooldown_until=0, checked_at=123456)]
        items = st.list_region_blocked()
        assert len(items) == 1 and items[0]["id"] == "lama"
        assert items[0]["region_blocked_at"] == 123456
        assert "negara" in items[0]["region_blocked_reason"]


def test_video_pick_skips_region_blocked_but_chat_can_use():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.accounts = [_acc("blokir"), _acc("sehat")]
        st.mark_region_blocked("blokir", "region")
        picked = st.pick_account(kind="video")
        assert picked and picked["id"] == "sehat", picked
        assert st.has_non_cooling_video_account() is True
        st.accounts = [_acc("blokir")]
        st.mark_region_blocked("blokir", "region")
        assert st.pick_account(kind="video") is None
        assert st.has_non_cooling_video_account() is False
        assert st.earliest_video_cooldown() is None
        chat = st.pick_account(kind="chat")
        assert chat and chat["id"] == "blokir"


def test_video_success_clears_flag():
    with tempfile.TemporaryDirectory() as tmp:
        st = _store(tmp)
        st.accounts = [_acc("a1")]
        st.mark_region_blocked("a1", "region")
        st.record_video_success("a1")
        assert st.list_region_blocked() == []


if __name__ == "__main__":
    test_flag_persists_after_cooldown_and_ignore_clears()
    test_legacy_cooldown_reason_migrates_into_list()
    test_video_pick_skips_region_blocked_but_chat_can_use()
    test_video_success_clears_flag()
    print("OK 4 tes region_blocked")
