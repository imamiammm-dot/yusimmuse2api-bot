#!/usr/bin/env python3
"""Utilitas penggabungan & pengeditan video FFmpeg profesional otomatis."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import re
import shutil
import subprocess
import tempfile

TARGET_LUFS = -16.0
TARGET_TP = -1.5
TARGET_LRA = 11.0

EDIT_TRANSITION_LABELS = {
    "auto": "✨ Auto Pro (Variasi Mulus)",
    "crossfade": "🎞 Crossfade Halus (0.35d)",
    "dissolve": "🌫 Dissolve Halus",
    "slideleft": "➡️ Slide Halus",
    "wipeleft": "🧹 Wipe Kiri",
    "zoomin": "🔍 Zoom In",
    "fadeblack": "🌑 Fade ke Hitam (0.3d)",
    "fadewhite": "☀️ Fade Putih (Kilas Balik)",
    "cut": "✂️ Cut Langsung",
}

COLOR_GRADE_LABELS = {
    "auto": "🎨 Auto Pro (Tajam & Seimbang)",
    "warm": "🌅 Sinematik Hangat",
    "dramatic": "🎬 Dramatis / Kontras",
    "vivid": "✨ Cerah / Vivid",
    "vintage": "🎞 Retro / Vintage",
    "off": "⚪ Natural (Tanpa Filter)",
}

_COLOR_GRADE_FILTERS = {
    "auto": "eq=contrast=1.04:saturation=1.07,unsharp=3:3:0.35:3:3:0.0",
    "warm": "colorbalance=rs=0.04:gs=0.01:bs=-0.04,eq=contrast=1.06:saturation=1.08,unsharp=3:3:0.3:3:3:0.0",
    "dramatic": "eq=contrast=1.10:brightness=-0.03:saturation=0.94,unsharp=3:3:0.35:3:3:0.0",
    "vivid": "eq=contrast=1.06:saturation=1.18:brightness=0.02,unsharp=3:3:0.35:3:3:0.0",
    "vintage": "colorbalance=rs=0.06:gs=0.02:bs=-0.06,eq=contrast=1.05:saturation=0.82",
    "off": "",
}

_XFADE_STYLE_MAP = {
    "crossfade": "fade",
    "dissolve": "dissolve",
    "slideleft": "slideleft",
    "wipeleft": "wipeleft",
    "zoomin": "zoomin",
    "fadewhite": "fadewhite",
}
_AUTO_XFADE_CYCLE = ("fade", "smoothleft", "dissolve", "smoothup")


def _is_xfade_style(style: str) -> bool:
    return style == "auto" or style in _XFADE_STYLE_MAP


def probe_streams(media_path: str) -> dict:
    """Ambil metadata stream video & audio melalui ffprobe."""
    info = {
        "width": 0,
        "height": 0,
        "fps": 24.0,
        "has_video": False,
        "has_audio": False,
        "video_dur": 0.0,
        "audio_dur": 0.0,
        "format_dur": 0.0,
    }
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate,avg_frame_rate,duration",
                "-of", "json",
                media_path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return info
        data = json.loads(r.stdout)
        fmt_dur = float(((data.get("format") or {}).get("duration")) or 0.0)
        info["format_dur"] = max(0.0, fmt_dur)
        for st in data.get("streams") or []:
            ctype = st.get("codec_type")
            try:
                sdur = float(st.get("duration") or 0.0)
            except (TypeError, ValueError):
                sdur = 0.0
            if ctype == "video" and not info["has_video"]:
                info["has_video"] = True
                info["width"] = int(st.get("width") or 0)
                info["height"] = int(st.get("height") or 0)
                info["video_dur"] = max(0.0, sdur or fmt_dur)
                fps_raw = st.get("avg_frame_rate") or st.get("r_frame_rate") or "24/1"
                try:
                    num, _, den = str(fps_raw).partition("/")
                    fps_val = float(num) / (float(den) if den else 1.0)
                    if 10.0 <= fps_val <= 120.0:
                        info["fps"] = fps_val
                except Exception:
                    pass
            elif ctype == "audio" and not info["has_audio"]:
                info["has_audio"] = True
                info["audio_dur"] = max(0.0, sdur or fmt_dur)
    except Exception:
        pass
    return info


def measure_loudnorm(media_path: str, timeout: int = 90) -> dict | None:
    """Pass-1: ukur kenyaringan audio (EBU R128) agar volume tiap klip dapat disamakan ke -16 LUFS."""
    if not shutil.which("ffmpeg") or not media_path or not os.path.isfile(media_path):
        return None
    try:
        r = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-nostats",
                "-i", media_path,
                "-vn", "-sn", "-dn",
                "-af", f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA={TARGET_LRA}:print_format=json",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stderr = r.stderr or ""
        matches = re.findall(r"\{\s*\"input_i\"[\s\S]*?\}", stderr)
        if not matches:
            return None
        stats = json.loads(matches[-1])
        input_i = float(stats.get("input_i", "-inf"))
        input_tp = float(stats.get("input_tp", "-inf"))
        input_lra = float(stats.get("input_lra", "0"))
        input_thresh = float(stats.get("input_thresh", "-70"))
        target_offset = float(stats.get("target_offset", "0"))
        if not all(math.isfinite(x) for x in (input_i, input_tp, input_lra, input_thresh, target_offset)):
            return None
        if input_i <= -65.0:
            return None
        return {
            "input_i": input_i,
            "input_tp": input_tp,
            "input_lra": input_lra,
            "input_thresh": input_thresh,
            "target_offset": target_offset,
        }
    except Exception:
        return None


def build_loudnorm_filter(stats: dict | None, fallback_single_pass: bool = False) -> str:
    """Bangun filter loudnorm EBU R128 linear 2-pass."""
    if stats:
        return (
            f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA={TARGET_LRA}"
            f":measured_I={stats['input_i']:.2f}"
            f":measured_TP={stats['input_tp']:.2f}"
            f":measured_LRA={stats['input_lra']:.2f}"
            f":measured_thresh={stats['input_thresh']:.2f}"
            f":offset={stats['target_offset']:.2f}"
            ":linear=true"
        )
    if fallback_single_pass:
        return f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA={TARGET_LRA}"
    return ""


def _even(val: int, fallback: int) -> int:
    v = int(val or fallback)
    if v < 16:
        v = fallback
    return v - (v % 2)


def _target_size_from_aspect(aspect_ratio: str, fallback_w: int, fallback_h: int) -> tuple[int, int]:
    ar = (aspect_ratio or "").strip()
    presets = {
        "9:16": (720, 1280),
        "16:9": (1280, 720),
        "1:1": (720, 720),
        "4:3": (960, 720),
        "3:4": (720, 960),
        "21:9": (1280, 548),
    }
    if ar in presets and not (fallback_w and fallback_h):
        return presets[ar]
    if ar in presets:
        # Jika rasio target eksplisit beda dengan dimensi mayoritas, ikuti preset target rasio.
        pw, ph = presets[ar]
        if fallback_w > 0 and fallback_h > 0 and abs((fallback_w / fallback_h) - (pw / ph)) > 0.05:
            return pw, ph
    if fallback_w > 0 and fallback_h > 0:
        return _even(fallback_w, 720), _even(fallback_h, 1280)
    return presets.get(ar, (720, 1280))


def _needs_blur_bg(src_w: int, src_h: int, dst_w: int, dst_h: int) -> bool:
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return False
    return abs((src_w / src_h) - (dst_w / dst_h)) > 0.03


def _build_visual_filter_args(
    src_w: int,
    src_h: int,
    w: int,
    h: int,
    target_fps: int,
    blur_bg: bool = True,
    post_filters: list[str] | None = None,
    pre_filters: list[str] | None = None,
) -> tuple[bool, str]:
    """Kembalikan (is_filter_complex_v, expr). Bila blur_bg dibutuhkan, pakai [bg][fg] -> [vout]."""
    pre = ",".join(pre_filters or [])
    post = ",".join(p for p in (post_filters or []) if p)
    if blur_bg and _needs_blur_bg(src_w, src_h, w, h):
        head = f"[0:v]{pre},fps={target_fps}" if pre else f"[0:v]fps={target_fps}"
        tail = f",{post}" if post else ""
        fc_v = (
            f"{head},split=2[bg0][fg0];"
            f"[bg0]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            f"boxblur=18:2,eq=brightness=-0.12[bg];"
            f"[fg0]scale={w}:{h}:force_original_aspect_ratio=decrease[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,tpad=stop_mode=clone:stop_duration=1.0,"
            f"setpts=PTS-STARTPTS{tail},format=yuv420p[vout]"
        )
        return True, fc_v
    parts = [*(pre_filters or []), f"fps={target_fps}", f"scale={w}:{h}:force_original_aspect_ratio=decrease", f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", "setsar=1", "tpad=stop_mode=clone:stop_duration=1.0", "setpts=PTS-STARTPTS"]
    if post:
        parts.append(post)
    parts.append("format=yuv420p")
    return False, ",".join(parts)


def _xfade_transition_for(style: str, join_index: int) -> str:
    if style == "auto":
        return _AUTO_XFADE_CYCLE[join_index % len(_AUTO_XFADE_CYCLE)]
    return _XFADE_STYLE_MAP.get(style, "fade")


def _xfade_batch(
    clip_paths: list[str],
    durations: list[float],
    out_path: str,
    target_fps: int,
    crf: int,
    xfade_dur: float = 0.38,
    style: str = "crossfade",
    join_offset: int = 0,
    timeout: int = 420,
):
    """Gabungkan 2..5 klip seragam dengan transisi xfade visual + acrossfade audio ke MP4."""
    if len(clip_paths) == 1:
        shutil.copy2(clip_paths[0], out_path)
        return

    inputs: list[str] = []
    for p in clip_paths:
        inputs.extend(["-i", p])

    fc_parts: list[str] = []
    cur_v = "0:v"
    cur_a = "0:a"
    cum_dur = durations[0]

    for i in range(1, len(clip_paths)):
        d_prev = durations[i - 1]
        d_curr = durations[i]
        seg_fade = min(xfade_dur, max(0.12, d_prev * 0.25), max(0.12, d_curr * 0.25))
        offset = max(0.05, cum_dur - seg_fade)
        nxt_v = f"xv{i}" if i < len(clip_paths) - 1 else "vout"
        nxt_a = f"xa{i}" if i < len(clip_paths) - 1 else "aout"
        tr_name = _xfade_transition_for(style, join_offset + i - 1)
        fc_parts.append(
            f"[{cur_v}][{i}:v]xfade=transition={tr_name}:duration={seg_fade:.3f}:offset={offset:.3f}[{nxt_v}]"
        )
        fc_parts.append(
            f"[{cur_a}][{i}:a]acrossfade=d={seg_fade:.3f}:c1=tri:c2=tri[{nxt_a}]"
        )
        cur_v = nxt_v
        cur_a = nxt_a
        cum_dur = offset + d_curr

    cmd = [
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(fc_parts),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-g", str(target_fps), "-keyint_min", str(target_fps),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if r.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError(f"Gagal menerapkan transisi xfade ({style}): {(r.stderr or '')[-300:]}")


def _hierarchical_xfade(
    norm_files: list[str],
    norm_durs: list[float],
    out_path: str,
    tmp_dir: str,
    target_fps: int,
    crf: int,
    style: str,
    stage: int = 0,
):
    """Gabungkan daftar klip panjang secara hierarkis per 5 klip agar xfade mulus di semua sambungan."""
    if len(norm_files) <= 5:
        _xfade_batch(norm_files, norm_durs, out_path, target_fps, crf=crf, style=style)
        return
    batch_size = 5
    slices: list[tuple[list[str], list[float]]] = []
    for b_idx in range(0, len(norm_files), batch_size):
        slices.append((
            list(norm_files[b_idx : b_idx + batch_size]),
            list(norm_durs[b_idx : b_idx + batch_size]),
        ))
    if len(slices) >= 2 and len(slices[-1][0]) == 1 and len(slices[-2][0]) >= 3:
        slices[-1][0].insert(0, slices[-2][0].pop())
        slices[-1][1].insert(0, slices[-2][1].pop())

    batch_mp4s: list[str] = []
    batch_durs: list[float] = []
    join_cursor = 0
    for b_idx, (sub_files, sub_durs) in enumerate(slices):
        b_out = os.path.join(tmp_dir, f"xf_s{stage}_b{b_idx:03d}.mp4")
        _xfade_batch(
            sub_files, sub_durs, b_out, target_fps, crf=crf, style=style, join_offset=join_cursor
        )
        join_cursor += max(0, len(sub_files) - 1)
        batch_mp4s.append(b_out)
        pr_b = probe_streams(b_out)
        batch_durs.append(pr_b.get("video_dur") or sum(sub_durs))
    _hierarchical_xfade(
        batch_mp4s, batch_durs, out_path, tmp_dir, target_fps, crf=crf, style=style, stage=stage + 1
    )


def _master_single_clip(
    idx: int,
    total: int,
    src: str,
    pr: dict,
    tmp_dir: str,
    w: int,
    h: int,
    target_fps: int,
    crf: int,
    style: str,
    use_mp4_intermediate: bool,
    normalize_audio: bool,
    master_audio: bool,
    color_grade: str,
    blur_bg: bool,
    trim_bound: tuple[float, float] | None,
    timeout_per_clip: int,
) -> tuple[int, str, float]:
    v_dur = pr.get("video_dur") or pr.get("format_dur") or 0.0
    a_dur = pr.get("audio_dur") or 0.0
    has_audio = bool(pr.get("has_audio"))

    if has_audio and v_dur > 0 and a_dur > 0:
        base_dur = max(v_dur, a_dur) if abs(v_dur - a_dur) <= 0.6 else min(v_dur, a_dur)
    elif v_dur > 0:
        base_dur = v_dur
    else:
        base_dur = a_dur or 6.0

    ss = 0.0
    target_dur = base_dur
    if trim_bound and len(trim_bound) == 2:
        t_st = max(0.0, float(trim_bound[0] or 0.0))
        t_en = min(base_dur, float(trim_bound[1] or base_dur))
        if t_en - t_st >= 1.5:
            ss = t_st
            target_dur = t_en - t_st

    post_vf: list[str] = []
    cg_flt = _COLOR_GRADE_FILTERS.get((color_grade or "auto").strip().lower(), "")
    if cg_flt:
        post_vf.append(cg_flt)
    if style == "fadeblack" and target_dur > 1.0:
        if idx > 0:
            post_vf.append("fade=t=in:st=0:d=0.28")
        if idx < total - 1:
            post_vf.append(f"fade=t=out:st={max(0.0, target_dur - 0.28):.3f}:d=0.28")

    is_fc_v, v_expr = _build_visual_filter_args(
        int(pr.get("width") or 0),
        int(pr.get("height") or 0),
        w,
        h,
        target_fps,
        blur_bg=blur_bg,
        post_filters=post_vf,
    )

    ext = "mp4" if use_mp4_intermediate else "ts"
    norm_path = os.path.join(tmp_dir, f"norm_{idx:03d}.{ext}")
    pre_in = ["-ss", f"{ss:.3f}"] if ss > 0.05 else []

    if has_audio:
        af_chain: list[str] = []
        if master_audio:
            af_chain.extend([
                "highpass=f=80",
                "afftdn=nf=-25",
                "acompressor=threshold=-20dB:ratio=2.5:attack=15:release=150:makeup=1.5",
            ])
        if normalize_audio:
            ln_stats = measure_loudnorm(src)
            ln_flt = build_loudnorm_filter(ln_stats, fallback_single_pass=False)
            if ln_flt:
                af_chain.append(ln_flt)
        af_chain.extend([
            "aresample=48000:async=1:first_pts=0",
            "aformat=sample_fmts=fltp:channel_layouts=stereo",
            "alimiter=limit=0.92:attack=5:release=50",
            "apad",
            f"atrim=0:{target_dur:.4f}",
            "asetpts=PTS-STARTPTS",
        ])
        if style == "fadeblack" and target_dur > 1.0:
            if idx > 0:
                af_chain.append("afade=t=in:st=0:d=0.28")
            if idx < total - 1:
                af_chain.append(f"afade=t=out:st={max(0.0, target_dur - 0.28):.4f}:d=0.28")
        elif target_dur > 0.2:
            fade_out_st = max(0.0, target_dur - 0.025)
            af_chain.extend([
                "afade=t=in:st=0:d=0.025",
                f"afade=t=out:st={fade_out_st:.4f}:d=0.025",
            ])
        if is_fc_v:
            fc = f"{v_expr};[0:a]{','.join(af_chain)}[aout]"
            cmd = [
                "ffmpeg", "-y", *pre_in, "-i", src,
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "[aout]",
                "-t", f"{target_dur:.4f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-g", str(target_fps), "-keyint_min", str(target_fps),
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            ]
        else:
            cmd = [
                "ffmpeg", "-y", *pre_in, "-i", src,
                "-vf", v_expr,
                "-af", ",".join(af_chain),
                "-t", f"{target_dur:.4f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-g", str(target_fps), "-keyint_min", str(target_fps),
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            ]
    else:
        if is_fc_v:
            cmd = [
                "ffmpeg", "-y", *pre_in, "-i", src,
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-filter_complex", v_expr,
                "-map", "[vout]", "-map", "1:a:0",
                "-t", f"{target_dur:.4f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-g", str(target_fps), "-keyint_min", str(target_fps),
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            ]
        else:
            cmd = [
                "ffmpeg", "-y", *pre_in, "-i", src,
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-vf", v_expr,
                "-map", "0:v:0", "-map", "1:a:0",
                "-t", f"{target_dur:.4f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-g", str(target_fps), "-keyint_min", str(target_fps),
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            ]

    if not use_mp4_intermediate:
        cmd.extend(["-f", "mpegts", norm_path])
    else:
        cmd.extend(["-movflags", "+faststart", norm_path])

    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_per_clip, check=False)
    if r.returncode != 0 or not os.path.isfile(norm_path) or os.path.getsize(norm_path) == 0:
        raise RuntimeError(f"Gagal memproses klip #{idx + 1}: {(r.stderr or '')[-300:]}")
    pr_norm = probe_streams(norm_path)
    return idx, norm_path, (pr_norm.get("video_dur") or target_dur)


def merge_clips_uniform(
    files: list[str],
    out_path: str,
    aspect_ratio: str = "",
    crf: int = 21,
    timeout_per_clip: int = 240,
    normalize_audio: bool = True,
    master_audio: bool = True,
    transition_style: str = "cut",
    color_grade: str = "auto",
    blur_bg: bool = True,
    trim_bounds: list[tuple[float, float] | None] | None = None,
    meta_out: dict | None = None,
    progress_cb=None,
) -> int:
    """Gabungkan klip video secara profesional: paralel mastering, blur BG, color grading, loudnorm & xfade."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg tidak ditemukan di sistem.")
    if len(files) < 2:
        raise ValueError("Minimal perlu 2 video untuk digabungkan.")

    style = (transition_style or "cut").strip().lower()
    if style != "cut" and style != "fadeblack" and not _is_xfade_style(style):
        style = "auto"

    probes = [probe_streams(p) for p in files]
    dims = [(pr["width"], pr["height"]) for pr in probes if pr["width"] > 0 and pr["height"] > 0]
    if dims:
        common_w, common_h = Counter(dims).most_common(1)[0][0]
    else:
        common_w, common_h = 0, 0
    w, h = _target_size_from_aspect(aspect_ratio, common_w, common_h)

    fps_counts = Counter(int(round(pr["fps"])) for pr in probes if pr.get("has_video"))
    target_fps = fps_counts.most_common(1)[0][0] if fps_counts else 24
    if target_fps not in (24, 25, 30, 50, 60):
        target_fps = 24 if abs(target_fps - 24) <= abs(target_fps - 30) else 30

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="m2a_merge_")
    use_mp4_intermediate = _is_xfade_style(style)
    try:
        total = len(files)
        if progress_cb:
            progress_cb(f"🎛 Mastering audio, warna & visual {total} klip secara paralel...")

        max_workers = min(2, max(1, total))
        results: list[tuple[int, str, float]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(
                    _master_single_clip,
                    idx,
                    total,
                    src,
                    pr,
                    tmp_dir,
                    w,
                    h,
                    target_fps,
                    crf,
                    style,
                    use_mp4_intermediate,
                    normalize_audio,
                    master_audio,
                    color_grade,
                    blur_bg,
                    (trim_bounds[idx] if (trim_bounds and idx < len(trim_bounds)) else None),
                    timeout_per_clip,
                )
                for idx, (src, pr) in enumerate(zip(files, probes))
            ]
            for fut in futs:
                results.append(fut.result())

        results.sort(key=lambda x: x[0])
        norm_files = [x[1] for x in results]
        norm_durs = [x[2] for x in results]

        if meta_out is not None:
            meta_out["clip_durations"] = list(norm_durs)
            meta_out["width"] = w
            meta_out["height"] = h
            meta_out["fps"] = target_fps

        if progress_cb:
            progress_cb("🎞 Menyambung semua klip dengan transisi halus...")

        tmp_out = out_path + ".tmp.mp4"
        if _is_xfade_style(style):
            _hierarchical_xfade(norm_files, norm_durs, tmp_out, tmp_dir, target_fps, crf=crf, style=style)
        else:
            list_file = os.path.join(tmp_dir, "concat.txt")
            with open(list_file, "w", encoding="utf-8") as f:
                for ts_path in norm_files:
                    esc = ts_path.replace("'", "'\\''")
                    f.write(f"file '{esc}'\n")
            r_cat = subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "concat", "-safe", "0", "-i", list_file,
                    "-c", "copy",
                    "-bsf:a", "aac_adtstoasc",
                    "-movflags", "+faststart",
                    tmp_out,
                ],
                capture_output=True, text=True, timeout=300, check=False,
            )
            if r_cat.returncode != 0 or not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
                raise RuntimeError(f"Gagal menggabungkan klip: {(r_cat.stderr or '')[-300:]}")

        pr_out = probe_streams(tmp_out)
        if (
            not pr_out.get("has_video")
            or not pr_out.get("has_audio")
            or (pr_out.get("format_dur") or 0) <= 0
            or not os.path.isfile(tmp_out)
            or os.path.getsize(tmp_out) == 0
        ):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
            raise RuntimeError(
                "Hasil gabungan tidak valid (stream video/audio tidak terbaca), "
                "file lama tidak diganti. Silakan gabung ulang."
            )
        os.replace(tmp_out, out_path)
        return len(norm_files)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ------------------------- Subtitle, Watermark & BGM Auto-Ducking -------------------------
def _fmt_srt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    h = ms_total // 3_600_000
    m = (ms_total % 3_600_000) // 60_000
    s = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt_from_episodes(
    items: list[dict],
    clip_durations: list[float],
    fade_overlap: float = 0.35,
) -> str:
    """Bangun konten file SRT sinkron berdasarkan durasi nyata tiap episode & field dialog."""
    blocks: list[str] = []
    idx = 1
    cursor = 0.0
    total = len(items)
    for pos, item in enumerate(items):
        dur = float(clip_durations[pos]) if pos < len(clip_durations) else 10.0
        step = max(0.5, dur - (fade_overlap if (fade_overlap > 0 and pos < total - 1) else 0.0))
        dialog = re.sub(r"\s+", " ", str(item.get("dialog") or "")).strip()
        if dialog:
            words = dialog.split(" ")
            chunks = [" ".join(words[i : i + 8]) for i in range(0, len(words), 8)]
            usable_dur = max(0.8, step - 0.3)
            per_chunk = usable_dur / max(1, len(chunks))
            t0 = cursor + 0.15
            for chunk in chunks:
                t1 = min(cursor + step - 0.05, t0 + per_chunk)
                if t1 > t0 + 0.15:
                    blocks.append(f"{idx}\n{_fmt_srt_ts(t0)} --> {_fmt_srt_ts(t1)}\n{chunk}\n")
                    idx += 1
                t0 = t1
        cursor += step
    return "\n".join(blocks)


def _escape_ffmpeg_filter_val(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace(",", "\\,")
    )


def apply_subtitles_and_watermark(
    video_path: str,
    srt_text: str = "",
    watermark: str = "",
    crf: int = 21,
    timeout: int = 360,
):
    """Burn subtitle bergaya pro dan/atau watermark teks halus langsung ke file video in-place."""
    if not os.path.isfile(video_path):
        return
    clean_srt = (srt_text or "").strip()
    clean_wm = (watermark or "").strip()[:60]
    if not clean_srt and not clean_wm:
        return

    tmp_dir = tempfile.mkdtemp(prefix="m2a_ovl_")
    tmp_out = video_path + ".ovl.mp4"
    try:
        vf_parts: list[str] = []
        if clean_srt:
            srt_path = os.path.join(tmp_dir, "subs.srt")
            with open(srt_path, "w", encoding="utf-8") as f:
                f.write(clean_srt + "\n")
            style = (
                "FontName=DejaVu Sans,FontSize=18,PrimaryColour=&H00FFFFFF,"
                "OutlineColour=&H00000000,BackColour=&H64000000,"
                "BorderStyle=1,Outline=2,Shadow=1,MarginV=36"
            )
            vf_parts.append(f"subtitles='{_escape_ffmpeg_filter_val(srt_path)}':force_style='{style}'")
        if clean_wm:
            wm_esc = _escape_ffmpeg_filter_val(clean_wm)
            vf_parts.append(
                f"drawtext=text='{wm_esc}':fontcolor=white@0.6:fontsize=20:"
                "box=1:boxcolor=black@0.3:boxborderw=6:x=w-tw-18:y=18"
            )
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-i", video_path,
                "-vf", ",".join(vf_parts),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-c:a", "copy",
                "-movflags", "+faststart",
                tmp_out,
            ],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if r.returncode != 0 or not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
            raise RuntimeError(f"Gagal memasang subtitle/watermark: {(r.stderr or '')[-300:]}")
        os.replace(tmp_out, video_path)
    finally:
        if os.path.isfile(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def mix_bgm_ducking(
    video_path: str,
    bgm_path: str,
    bgm_volume: float = 0.16,
    timeout: int = 360,
):
    """Campurkan musik latar (BGM) dengan auto-ducking otomatis saat suara narasi/dialog bicara."""
    if not os.path.isfile(video_path) or not bgm_path or not os.path.isfile(bgm_path):
        return
    pr = probe_streams(video_path)
    dur = pr.get("video_dur") or pr.get("format_dur") or 0.0
    if dur <= 0:
        return
    vol = max(0.03, min(0.5, float(bgm_volume)))
    fade_out_st = max(0.0, dur - 2.0)
    tmp_out = video_path + ".bgm.mp4"
    try:
        if pr.get("has_audio"):
            fc = (
                f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={vol:.3f},afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_st:.3f}:d=2.0,"
                f"atrim=0:{dur:.4f},asetpts=PTS-STARTPTS[bgm];"
                f"[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asplit=2[fg][sc];"
                f"[bgm][sc]sidechaincompress=threshold=0.03:ratio=6:attack=80:release=450[bgm_duck];"
                f"[fg][bgm_duck]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[aout]"
            )
        else:
            fc = (
                f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"volume={vol:.3f},afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_st:.3f}:d=2.0,"
                f"atrim=0:{dur:.4f},asetpts=PTS-STARTPTS[aout]"
            )
        r = subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", video_path,
                "-stream_loop", "-1", "-i", bgm_path,
                "-filter_complex", fc,
                "-map", "0:v:0", "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                "-shortest",
                "-movflags", "+faststart",
                tmp_out,
            ],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if r.returncode != 0 or not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
            raise RuntimeError(f"Gagal mencampur BGM: {(r.stderr or '')[-300:]}")
        os.replace(tmp_out, video_path)
    finally:
        if os.path.isfile(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass


def parse_time_range(raw: str) -> tuple[float, float] | None:
    """Parse rentang waktu seperti '00:05-00:25', '5-20', atau '1:10 - 1:45' menjadi detik."""
    txt = (raw or "").strip()
    m = re.match(r"^(\d+(?::\d{1,2}){0,2}(?:\.\d+)?)\s*[-–]\s*(\d+(?::\d{1,2}){0,2}(?:\.\d+)?)$", txt)
    if not m:
        return None

    def _to_sec(tok: str) -> float:
        parts = [float(x) for x in tok.split(":")]
        if len(parts) == 1:
            return parts[0]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0] * 3600 + parts[1] * 60 + parts[2]

    st, en = _to_sec(m.group(1)), _to_sec(m.group(2))
    if en <= st:
        return None
    return (st, en)


def _atempo_chain(speed: float) -> str:
    """Susun filter atempo berantai (FFmpeg hanya menerima rentang 0.5..2.0 per tahap)."""
    s = float(speed)
    if abs(s - 1.0) < 0.01:
        return ""
    parts: list[str] = []
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    parts.append(f"atempo={s:.4f}")
    return ",".join(parts)


def edit_video_pro(
    files: list[str],
    out_path: str,
    aspect_ratio: str = "",
    speed: float = 1.0,
    trim_range: tuple[float, float] | None = None,
    color_grade: str = "auto",
    blur_bg: bool = True,
    transition_style: str = "auto",
    bgm_path: str = "",
    watermark: str = "",
    crf: int = 21,
    progress_cb=None,
) -> int:
    """Studio Edit Video Pro mandiri: proses 1 atau gabungan beberapa klip menjadi video jadi berkualitas pro."""
    if not files:
        raise ValueError("Minimal perlu 1 video untuk diedit.")
    spd = max(0.5, min(2.5, float(speed or 1.0)))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="m2a_vedit_")
    try:
        if len(files) >= 2 and abs(spd - 1.0) < 0.01 and not trim_range:
            # Multi-klip langsung masuk ke merge_clips_uniform paralel
            count = merge_clips_uniform(
                files,
                out_path,
                aspect_ratio=aspect_ratio,
                crf=crf,
                normalize_audio=True,
                master_audio=True,
                transition_style=transition_style,
                color_grade=color_grade,
                blur_bg=blur_bg,
                progress_cb=progress_cb,
            )
        else:
            processed: list[str] = []
            for idx, src in enumerate(files):
                if progress_cb:
                    progress_cb(f"🎛 Mengedit pro klip {idx + 1}/{len(files)}...")
                pr = probe_streams(src)
                src_w, src_h = int(pr.get("width") or 0), int(pr.get("height") or 0)
                w, h = _target_size_from_aspect(aspect_ratio, src_w, src_h)
                fps_raw = int(round(pr.get("fps") or 24))
                target_fps = fps_raw if fps_raw in (24, 25, 30, 50, 60) else 24

                base_dur = pr.get("video_dur") or pr.get("format_dur") or 6.0
                ss = 0.0
                seg_dur = base_dur
                if trim_range and idx == 0:
                    t0, t1 = max(0.0, trim_range[0]), min(base_dur, trim_range[1])
                    if t1 - t0 >= 0.8:
                        ss = t0
                        seg_dur = t1 - t0

                pre_vf: list[str] = []
                if abs(spd - 1.0) >= 0.01:
                    pre_vf.append(f"setpts=PTS/{spd:.4f}")
                post_vf: list[str] = []
                cg_flt = _COLOR_GRADE_FILTERS.get((color_grade or "auto").strip().lower(), "")
                if cg_flt:
                    post_vf.append(cg_flt)

                is_fc_v, v_expr = _build_visual_filter_args(
                    src_w, src_h, w, h, target_fps, blur_bg=blur_bg, post_filters=post_vf, pre_filters=pre_vf
                )
                out_dur = seg_dur / spd
                out_item = out_path if len(files) == 1 else os.path.join(tmp_dir, f"ed_{idx:03d}.mp4")
                pre_in = ["-ss", f"{ss:.3f}", "-t", f"{seg_dur:.4f}"] if trim_range and idx == 0 else []

                if pr.get("has_audio"):
                    af_chain = [
                        "highpass=f=80",
                        "afftdn=nf=-25",
                        "acompressor=threshold=-20dB:ratio=2.5:attack=15:release=150:makeup=1.5",
                    ]
                    at_flt = _atempo_chain(spd)
                    if at_flt:
                        af_chain.append(at_flt)
                    ln_flt = build_loudnorm_filter(measure_loudnorm(src))
                    if ln_flt:
                        af_chain.append(ln_flt)
                    af_chain.extend([
                        "aresample=48000:async=1:first_pts=0",
                        "aformat=sample_fmts=fltp:channel_layouts=stereo",
                        "alimiter=limit=0.92:attack=5:release=50",
                    ])
                    if is_fc_v:
                        fc = f"{v_expr};[0:a]{','.join(af_chain)}[aout]"
                        cmd = [
                            "ffmpeg", "-y", *pre_in, "-i", src,
                            "-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
                            "-t", f"{out_dur:.4f}",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                            "-movflags", "+faststart", out_item,
                        ]
                    else:
                        cmd = [
                            "ffmpeg", "-y", *pre_in, "-i", src,
                            "-vf", v_expr, "-af", ",".join(af_chain),
                            "-t", f"{out_dur:.4f}",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                            "-movflags", "+faststart", out_item,
                        ]
                else:
                    if is_fc_v:
                        cmd = [
                            "ffmpeg", "-y", *pre_in, "-i", src,
                            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                            "-filter_complex", v_expr, "-map", "[vout]", "-map", "1:a:0",
                            "-t", f"{out_dur:.4f}",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                            "-movflags", "+faststart", out_item,
                        ]
                    else:
                        cmd = [
                            "ffmpeg", "-y", *pre_in, "-i", src,
                            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                            "-vf", v_expr, "-map", "0:v:0", "-map", "1:a:0",
                            "-t", f"{out_dur:.4f}",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                            "-movflags", "+faststart", out_item,
                        ]
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
                if r.returncode != 0 or not os.path.isfile(out_item) or os.path.getsize(out_item) == 0:
                    raise RuntimeError(f"Gagal mengedit video #{idx + 1}: {(r.stderr or '')[-300:]}")
                processed.append(out_item)
            if len(processed) >= 2:
                count = merge_clips_uniform(
                    processed,
                    out_path,
                    aspect_ratio=aspect_ratio,
                    crf=crf,
                    normalize_audio=False,
                    master_audio=False,
                    transition_style=transition_style,
                    color_grade="off",
                    blur_bg=blur_bg,
                    progress_cb=progress_cb,
                )
            else:
                count = 1

        if watermark:
            if progress_cb:
                progress_cb("🏷 Memasang watermark...")
            apply_subtitles_and_watermark(out_path, watermark=watermark, crf=crf)
        if bgm_path and os.path.isfile(bgm_path):
            if progress_cb:
                progress_cb("🎵 Mencampur musik latar (auto-ducking)...")
            mix_bgm_ducking(out_path, bgm_path)
        return count
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
