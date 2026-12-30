"""Tes real ffmpeg untuk fitur Pro Editing di video_merge.py & storyboard."""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import video_merge


def _gen_clip(path: str, w: int, h: int, dur: float = 2.0, freq: int = 440, color: str = "navy", fps: int = 24):
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s={w}x{h}:d={dur}:r={fps}",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur}",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert r.returncode == 0, f"Gagal generate clip {path}: {r.stderr[-300:]}"


def _gen_audio(path: str, dur: float = 5.0, freq: int = 330):
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={dur}",
        "-c:a", "libmp3lame", "-b:a", "128k",
        path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert r.returncode == 0, f"Gagal generate audio {path}: {r.stderr[-300:]}"


with tempfile.TemporaryDirectory() as tmp:
    # 1. Mixed aspect ratios (16:9 + 9:16) with Blur BG + Auto Color Grade + Auto Transition
    c1 = os.path.join(tmp, "land.mp4")
    c2 = os.path.join(tmp, "port.mp4")
    _gen_clip(c1, 640, 360, dur=2.2, freq=440, color="navy")
    _gen_clip(c2, 360, 640, dur=2.2, freq=520, color="darkgreen")

    merged_mixed = os.path.join(tmp, "merged_mixed.mp4")
    meta = {}
    cnt = video_merge.merge_clips_uniform(
        [c1, c2],
        merged_mixed,
        aspect_ratio="9:16",
        transition_style="auto",
        color_grade="auto",
        blur_bg=True,
        meta_out=meta,
    )
    assert cnt == 2, cnt
    pr = video_merge.probe_streams(merged_mixed)
    assert pr["has_video"] and pr["has_audio"], pr
    assert pr["width"] == 720 and pr["height"] == 1280, pr
    assert len(meta.get("clip_durations") or []) == 2, meta
    assert 3.5 <= pr["video_dur"] <= 4.3, pr
    print("PASS: mixed aspect blur BG + auto color grade + auto xfade")

    # 2. Hierarchical xfade (>5 clips: 6 clips)
    clips6 = []
    for i in range(6):
        p = os.path.join(tmp, f"c_{i}.mp4")
        _gen_clip(p, 360, 640, dur=2.0, freq=400 + i * 30, color="maroon" if i % 2 else "teal")
        clips6.append(p)
    merged_6 = os.path.join(tmp, "merged_6.mp4")
    cnt6 = video_merge.merge_clips_uniform(
        clips6,
        merged_6,
        aspect_ratio="9:16",
        transition_style="auto",
        color_grade="vivid",
        blur_bg=True,
    )
    assert cnt6 == 6, cnt6
    pr6 = video_merge.probe_streams(merged_6)
    assert pr6["has_video"] and pr6["has_audio"], pr6
    # 6 clips * 2.0s - 5 overlaps * 0.35s ≈ 10.25s
    assert 9.4 <= pr6["video_dur"] <= 11.0, pr6
    print("PASS: hierarchical xfade 6 clips without hard seam")

    # 3. SRT sync + Subtitle Burn-in + Watermark
    items = [
        {"num": 1, "dialog": "Halo semua, selamat datang!"},
        {"num": 2, "dialog": "Mari kita lanjutkan episode kedua."},
    ]
    srt = video_merge.build_srt_from_episodes(items, meta["clip_durations"], fade_overlap=0.35)
    assert "1\n00:00:00," in srt and "Halo semua" in srt, srt
    assert "2\n00:00:" in srt and "episode kedua" in srt, srt
    subbed = os.path.join(tmp, "subbed.mp4")
    subprocess.run(["cp", merged_mixed, subbed], check=True)
    video_merge.apply_subtitles_and_watermark(
        subbed, srt_text=srt, watermark="@muse2api_test", crf=24
    )
    assert os.path.isfile(subbed)
    pr_sub = video_merge.probe_streams(subbed)
    assert pr_sub["has_video"] and pr_sub["has_audio"], pr_sub
    print("PASS: SRT subtitle burn-in + watermark")

    # 4. BGM auto-ducking
    bgm_mp3 = os.path.join(tmp, "bgm.mp3")
    _gen_audio(bgm_mp3, dur=6.0, freq=220)
    video_merge.mix_bgm_ducking(subbed, bgm_mp3, bgm_volume=0.18)
    assert os.path.isfile(subbed)
    pr_bgm = video_merge.probe_streams(subbed)
    assert pr_bgm["has_video"] and pr_bgm["has_audio"], pr_bgm
    print("PASS: BGM auto-ducking sidechaincompress")

    # 5. parse_time_range + standalone edit_video_pro (1 clip trim + speed + blur BG + watermark + BGM)
    assert video_merge.parse_time_range("0:01-0:04.5") == (1.0, 4.5)
    assert video_merge.parse_time_range("2.5-12") == (2.5, 12.0)
    assert video_merge.parse_time_range("1:02 - 2:05") == (62.0, 125.0)
    assert video_merge.parse_time_range("5-2") is None
    src_long = os.path.join(tmp, "long_land.mp4")
    _gen_clip(src_long, 640, 360, dur=4.0, freq=500, color="purple")
    pro_out = os.path.join(tmp, "vedit_out.mp4")
    cnt_ed = video_merge.edit_video_pro(
        [src_long],
        pro_out,
        aspect_ratio="9:16",
        speed=1.25,
        trim_range=(0.5, 3.0),
        color_grade="warm",
        blur_bg=True,
        bgm_path=bgm_mp3,
        watermark="Edit Pro OK",
        crf=24,
    )
    assert cnt_ed == 1 and os.path.isfile(pro_out)
    pr_ed = video_merge.probe_streams(pro_out)
    assert pr_ed["width"] == 720 and pr_ed["height"] == 1280, pr_ed
    # 2.5s trimmed / 1.25 speed = 2.0s
    assert 1.6 <= pr_ed["video_dur"] <= 2.4, pr_ed
    print("PASS: edit_video_pro standalone (trim + speed + blur BG + grade + watermark + BGM)")

print("ALL PRO VIDEO MERGE TESTS PASSED")
