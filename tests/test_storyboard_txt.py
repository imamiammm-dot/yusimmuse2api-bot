"""Tes analisa file TXT storyboard (tanpa jaringan: _chat_reply dimock)."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import storyboard  # noqa: E402

GOOD = json.dumps({
    "title": "Kucing Penjaga Pasar",
    "synopsis": "Kucing oren menjaga pasar malam.",
    "style": "Sinematik hangat",
    "characters": "Kucing oren gemuk kalung merah",
    "episodes": [
        {"num": 1, "title": "Pasar Dibuka", "prompt": "Kucing oren berjalan di pasar malam",
         "dialog": "Meong!", "summary": "Pembuka", "duration": 8},
        {"num": 2, "title": "Tikus Datang", "prompt": "Kucing mengejar tikus",
         "dialog": "", "summary": "Konflik", "duration": 99},
        {"num": 3, "title": "Tanpa Prompt", "prompt": "", "summary": "dilewati"},
    ],
})


def _run(replies, text="Scene 1: kucing di pasar. Scene 2: tikus datang."):
    saved = {}
    orig_chat, orig_save = storyboard._chat_reply, storyboard.save_storyboard
    calls = []

    def fake_chat(api_base, headers, sys_prompt, user_msg, timeout):
        calls.append(user_msg)
        return replies[min(len(calls) - 1, len(replies) - 1)]

    storyboard._chat_reply = fake_chat
    storyboard.save_storyboard = lambda sb: saved.update(sb) or sb
    try:
        sb = storyboard.analyze_txt_storyboard(
            "http://x", {}, text, title_hint="", duration=10)
    finally:
        storyboard._chat_reply, storyboard.save_storyboard = orig_chat, orig_save
    return sb, calls


def test_analyze_txt_ok():
    sb, calls = _run(["```json\n" + GOOD + "\n```"])
    assert len(calls) == 1
    assert sb["title"] == "Kucing Penjaga Pasar"
    assert sb["source"] == "txt" and sb["source_text"]
    assert len(sb["episodes"]) == 2
    assert sb["episodes"][0]["dialog"] == "Meong!"
    assert sb["episodes"][1]["duration"] == 30
    assert sb["episodes"][1]["num"] == 2


def test_analyze_txt_retry_repair():
    sb, calls = _run(["maaf ini bukan json", GOOD])
    assert len(calls) == 2
    assert "tidak bisa diparsing" in calls[1]
    assert len(sb["episodes"]) == 2


def test_analyze_txt_gagal_total():
    try:
        _run(["bukan json", "tetap bukan json"])
    except RuntimeError as exc:
        assert "tidak berhasil menyusun" in str(exc)
    else:
        raise AssertionError("seharusnya RuntimeError")


def test_analyze_txt_truncate():
    long_text = "a" * (storyboard.MAX_TXT_ANALYZE_CHARS + 5000)
    sb, calls = _run([GOOD], text=long_text)
    assert sb["source_truncated"] is True
    assert len(sb["source_text"]) == storyboard.MAX_TXT_ANALYZE_CHARS


if __name__ == "__main__":
    test_analyze_txt_ok()
    test_analyze_txt_retry_repair()
    test_analyze_txt_gagal_total()
    test_analyze_txt_truncate()
    print("OK 4 tes analisa TXT storyboard")
