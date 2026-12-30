"""Unit test untuk fitur upgrade bot Telegram & Narration Studio."""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

with tempfile.TemporaryDirectory() as home:
    os.environ["MUSE2API_HOME"] = home
    import narration_studio
    import telegram_bot

    # 1. Job persistence & recovery
    telegram_bot.JOBS_STATE_FILE = os.path.join(home, "bot_active_jobs.json")
    sent = []
    orig_send = telegram_bot.send_text
    telegram_bot.send_text = lambda cid, txt, **kw: sent.append((cid, txt, kw)) or 1
    try:
        j = telegram_bot._new_job(999, "sb_auto", "Serial Test", target_id="sb_123")
        assert os.path.isfile(telegram_bot.JOBS_STATE_FILE)
        telegram_bot._recover_interrupted_jobs()
        assert len(sent) == 1
        assert "Serial Test" in sent[0][1]
        mk_str = str(sent[0][2].get("reply_markup"))
        assert "sb_auto:sb_123" in mk_str
        telegram_bot._finish_job(j)
    finally:
        telegram_bot.send_text = orig_send
    print("PASS: job persistence & restart recovery")

    # 2. Multi-ref photo buffer (maks 5, dedup)
    for i in range(7):
        telegram_bot._add_ref_photo(555, f"data:image/jpeg;base64,{i}")
    telegram_bot._add_ref_photo(555, "data:image/jpeg;base64,6")
    refs = telegram_bot._pop_ref_photos(555)
    assert len(refs) == 5 and refs[-1].endswith(",6"), refs
    assert telegram_bot._get_ref_photos(555) == []
    print("PASS: multi-ref photo buffer max 5 + dedup")

    # 3. Cooldown label 7 hari vs normal
    now = int(time.time())
    assert "Parkir7h" in telegram_bot._format_cooldown_tag(
        {"video_cooldown_until": now + 86400, "video_cooldown_reason": "Batas video 7 hari"}, now
    )
    assert "Cooldown" in telegram_bot._format_cooldown_tag(
        {"video_cooldown_until": now + 3600, "video_cooldown_reason": "24h quota"}, now
    )
    print("PASS: cooldown tag formatting")

    # 4. Recent email memory
    telegram_bot._remember_email(777, "uji1@xzm.web.id")
    telegram_bot._remember_email(777, "uji2@xzm.web.id")
    assert telegram_bot._get_recent_email(777, 0) == "uji2@xzm.web.id"
    assert telegram_bot._get_recent_email(777, 1) == "uji1@xzm.web.id"
    print("PASS: recent email memory")

    # 5. Narration continuity payload + SRT generation
    dummy_mp4 = os.path.join(home, "seg1.mp4")
    with open(dummy_mp4, "wb") as f:
        f.write(b"00")
    proj = {
        "id": "nar_test", "title": "Kisah Uji", "style": "2D cartoon",
        "characters": "Adi, jaket biru", "aspect_ratio": "9:16",
        "pinned_account_id": "acc_pin1", "ref_images": [],
        "segments": [
            {"num": 1, "kind": "narration", "title": "Pembuka",
             "duration": 6, "transcript": "Halo selamat pagi semua pendengar setia cerita ini.",
             "prompt": "Adi berjalan di pagi hari", "mixed_video": dummy_mp4, "status": "done"},
            {"num": 2, "kind": "insert", "title": "Kilas Balik",
             "duration": 10, "prompt": "Adi di desa masa kecil", "status": "pending"},
        ],
    }
    payload = narration_studio.build_segment_payload(proj, 2)
    assert payload.get("preferred_account_id") == "acc_pin1"
    assert "Adi, jaket biru" in payload["prompt"]
    srt = narration_studio.generate_srt_from_segments(proj)
    assert "00:00:00,000 -->" in srt and "Halo selamat pagi" in srt, srt
    print("PASS: narration account lock & SRT generation")

    # 6. Storyboard option pickers (semua pilihan tampil & callback_data <= 64 byte)
    for kind in ("style", "svis", "genre"):
        ptxt, pmk = telegram_bot._sb_picker_content(kind, "", sb_id="sb_1234567890")
        btns = [b for row in pmk["inline_keyboard"] for b in row]
        assert len(btns) >= 10, (kind, len(btns))
        for b in btns:
            assert len(b["callback_data"].encode("utf-8")) <= 64, b
    _, ai_mk = telegram_bot._sb_ai_panel_content(777)
    ai_cbs = [b["callback_data"] for row in ai_mk["inline_keyboard"] for b in row]
    assert "sbopt:pick:style" in ai_cbs and "sbopt:pick:genre" in ai_cbs, ai_cbs
    o = telegram_bot._sb_opts_for(777)
    o["video_style"] = "Story telling narasi (suara pencerita + visual ilustrasi)"
    _, ai_mk2 = telegram_bot._sb_ai_panel_content(777)
    ai_cbs2 = [b["callback_data"] for row in ai_mk2["inline_keyboard"] for b in row]
    assert "sbopt:pick:svis" in ai_cbs2, ai_cbs2
    assert "sbopt:pick:voice" in ai_cbs2, ai_cbs2

    # 7. Voice picker (gender, age, accent) + callback limit <= 64 bytes
    _, v_mk = telegram_bot._video_panel_content(777)
    assert "vopt:pick:voice" in [b["callback_data"] for row in v_mk["inline_keyboard"] for b in row]
    v_opts = telegram_bot._video_opts_for(777)
    telegram_bot._apply_voice_choice(v_opts, "g", "1")
    telegram_bot._apply_voice_choice(v_opts, "a", "3")
    telegram_bot._apply_voice_choice(v_opts, "acc", "3")
    assert v_opts["voice_gender"] == "Laki-laki"
    assert "Dewasa muda" in v_opts["voice_age"]
    assert v_opts["voice_accent"] == "Logat Jawa"
    for p_args in ((v_opts, "sbvoc", ""), (v_opts, "sbmvoc", "sb_1234567890")):
        _, vpanel = telegram_bot._voice_panel_content(*p_args)
        _, apanel = telegram_bot._voice_accent_picker_content(*p_args)
        for mk in (vpanel, apanel):
            for b in (x for r in mk["inline_keyboard"] for x in r):
                assert len(b["callback_data"].encode("utf-8")) <= 64, b
    telegram_bot._apply_voice_choice(v_opts, "rst", "0")
    assert v_opts["voice_gender"] == "" and v_opts["voice_age"] == "" and v_opts["voice_accent"] == ""
    print("PASS: voice picker (gender, age, accent) & callback limits")

    # 8. Laporan & saran hapus akun blokir region + perlu login ulang (ERR)
    reg_acc = {"id": "r1", "label": "reg1@xzm", "region_restricted": True, "ok": True}
    err_acc = {"id": "e1", "label": "err1@xzm", "ok": False, "note": "Perlu login ulang"}
    txt_prob, mk_prob = telegram_bot._build_problem_accounts_alert([reg_acc], [err_acc])
    assert "reg1@xzm" in txt_prob and "err1@xzm" in txt_prob
    cbs_prob = [b["callback_data"] for r in mk_prob["inline_keyboard"] for b in r]
    assert "del_acc_region" in cbs_prob and "del_acc_err" in cbs_prob and "del_acc_problem" in cbs_prob, cbs_prob
    sent_alerts = []
    orig_send2, orig_get_prob = telegram_bot.send_text, telegram_bot._get_problem_accounts
    telegram_bot.send_text = lambda cid, t, **kw: sent_alerts.append((cid, t, kw)) or 1
    telegram_bot._get_problem_accounts = lambda cid=None, include_all_for_admin=False: ([reg_acc], [err_acc])
    try:
        telegram_bot._notify_new_problem_accounts(12345, set(), set(), label="Video Test", failed=True)
        assert len(sent_alerts) >= 1 and "err1@xzm" in sent_alerts[0][1]
    finally:
        telegram_bot.send_text = orig_send2
        telegram_bot._get_problem_accounts = orig_get_prob
    print("PASS: problem account reporting & delete suggestions (region + relogin ERR)")
    print("PASS: storyboard button-grid pickers & callback byte limit")

    # 9. Edit Video Pro UI panel & callbacks <= 64 bytes + main menu button
    main_cbs = [b["callback_data"] for row in telegram_bot._main_menu_markup()["inline_keyboard"] for b in row]
    assert "act:vedit_menu" in main_cbs, main_cbs
    fake_vid = os.path.join(home, "sample_clip.mp4")
    with open(fake_vid, "wb") as fv:
        fv.write(b"\x00\x00\x00\x18ftypmp42")
    telegram_bot.VEDIT_BUFFERS.clear()
    telegram_bot._vedit_buffer_for(777).append(
        {"path": fake_vid, "label": "sample_clip.mp4", "duration": 6.0, "w": 720, "h": 1280}
    )
    telegram_bot._vedit_opts_for(777)["watermark"] = "@uji"
    ve_txt, ve_mk = telegram_bot._vedit_panel_content(777)
    assert "Edit Video Pro" in ve_txt and "sample_clip.mp4" in ve_txt and "Smart Blur BG" in ve_txt
    ve_cbs = [b["callback_data"] for row in ve_mk["inline_keyboard"] for b in row]
    assert "vedit:run" in ve_cbs and "vedit:tone" in ve_cbs and "vedit:tr" in ve_cbs
    for cb in ve_cbs:
        assert len(cb.encode("utf-8")) <= 64, cb
    print("PASS: Edit Video Pro panel & callback byte limit")
print("ALL PASS")
