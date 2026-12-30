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
    "duration": 30,
    "aspect_ratio": "9:16",
    "transition": "lastframe",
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
    assert sb["duration"] == 30 and sb["aspect_ratio"] == "9:16"
    assert sb["transition"] == "lastframe"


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


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def test_extract_pdf_text():
    pdf_bytes = _minimal_pdf("EPISODE 1: Kucing Pasar Malam")
    extracted = storyboard.extract_pdf_text(pdf_bytes)
    assert "EPISODE 1: Kucing Pasar Malam" in extracted, repr(extracted)


if __name__ == "__main__":
    test_analyze_txt_ok()
    test_analyze_txt_retry_repair()
    test_analyze_txt_gagal_total()
    test_analyze_txt_truncate()
    test_extract_pdf_text()
    print("OK 5 tes analisa TXT/PDF storyboard")
