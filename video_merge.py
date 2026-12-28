#!/usr/bin/env python3
"""Utilitas penggabungan, auto-trim, audio mastering, dan transisi video FFmpeg."""
from __future__ import annotations

from collections import Counter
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
    "crossfade": "🎞 Crossfade Halus (0.35d)",
    "fadeblack": "🌑 Fade ke Hitam (0.3d)",
    "cut": "✂️ Cut Langsung",
}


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
    if fallback_w > 0 and fallback_h > 0:
        return _even(fallback_w, 720), _even(fallback_h, 1280)
    return presets.get(ar, (720, 1280))


def _xfade_batch(
    clip_paths: list[str],
    durations: list[float],
    out_path: str,
    target_fps: int,
    crf: int,
    xfade_dur: float = 0.35,
    as_mpegts: bool = False,
    timeout: int = 360,
):
    """Gabungkan 2..6 klip seragam dengan transisi xfade visual + acrossfade audio."""
    if len(clip_paths) == 1:
        if as_mpegts and not clip_paths[0].lower().endswith(".ts"):
            r1 = subprocess.run(
                [
                    "ffmpeg", "-y", "-i", clip_paths[0],
                    "-c", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "mpegts", out_path,
                ],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
            if r1.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
                raise RuntimeError(f"Gagal mengonversi klip tunggal ke mpegts: {(r1.stderr or '')[-300:]}")
        else:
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
        fc_parts.append(
            f"[{cur_v}][{i}:v]xfade=transition=fade:duration={seg_fade:.3f}:offset={offset:.3f}[{nxt_v}]"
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
    ]
    if as_mpegts:
        cmd.extend(["-f", "mpegts", out_path])
    else:
        cmd.extend(["-movflags", "+faststart", out_path])

    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if r.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError(f"Gagal menerapkan transisi crossfade: {(r.stderr or '')[-300:]}")


def merge_clips_uniform(
    files: list[str],
    out_path: str,
    aspect_ratio: str = "",
    crf: int = 21,
    timeout_per_clip: int = 240,
    normalize_audio: bool = True,
    master_audio: bool = True,
    transition_style: str = "cut",
    trim_bounds: list[tuple[float, float] | None] | None = None,
    progress_cb=None,
) -> int:
    """Gabungkan klip video secara profesional: auto-trim, audio mastering, penyamaan FPS/resolusi, & transisi."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg tidak ditemukan di sistem.")
    if len(files) < 2:
        raise ValueError("Minimal perlu 2 video untuk digabungkan.")

    style = (transition_style or "cut").strip().lower()
    if style not in ("cut", "fadeblack", "crossfade"):
        style = "cut"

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
    try:
        norm_files: list[str] = []
        norm_durs: list[float] = []
        total = len(files)

        for idx, (src, pr) in enumerate(zip(files, probes)):
            if progress_cb:
                progress_cb(f"🎛 Memproses & mastering klip {idx + 1}/{total}...")

            v_dur = pr.get("video_dur") or pr.get("format_dur") or 0.0
            a_dur = pr.get("audio_dur") or 0.0
            has_audio = bool(pr.get("has_audio"))

            if has_audio and v_dur > 0 and a_dur > 0:
                base_dur = max(v_dur, a_dur) if abs(v_dur - a_dur) <= 0.6 else min(v_dur, a_dur)
            elif v_dur > 0:
                base_dur = v_dur
            else:
                base_dur = a_dur or 6.0

            tb = trim_bounds[idx] if (trim_bounds and idx < len(trim_bounds)) else None
            ss = 0.0
            target_dur = base_dur
            if tb and len(tb) == 2:
                t_st = max(0.0, float(tb[0] or 0.0))
                t_en = min(base_dur, float(tb[1] or base_dur))
                if t_en - t_st >= 2.0:
                    ss = t_st
                    target_dur = t_en - t_st

            vf_parts = [
                f"fps={target_fps}",
                f"scale={w}:{h}:force_original_aspect_ratio=decrease",
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
                "setsar=1",
                "tpad=stop_mode=clone:stop_duration=1.0",
                "setpts=PTS-STARTPTS",
                "format=yuv420p",
            ]
            if style == "fadeblack" and target_dur > 1.0:
                if idx > 0:
                    vf_parts.append("fade=t=in:st=0:d=0.28")
                if idx < total - 1:
                    vf_parts.append(f"fade=t=out:st={max(0.0, target_dur - 0.28):.3f}:d=0.28")

            use_mp4_intermediate = (style == "crossfade")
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
                cmd = [
                    "ffmpeg", "-y", *pre_in, "-i", src,
                    "-vf", ",".join(vf_parts),
                    "-af", ",".join(af_chain),
                    "-t", f"{target_dur:.4f}",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                    "-g", str(target_fps), "-keyint_min", str(target_fps),
                    "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                ]
            else:
                cmd = [
                    "ffmpeg", "-y", *pre_in, "-i", src,
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-vf", ",".join(vf_parts),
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
            norm_files.append(norm_path)
            pr_norm = probe_streams(norm_path)
            norm_durs.append(pr_norm.get("video_dur") or target_dur)

        if progress_cb:
            progress_cb("🎞 Menyambung semua klip menjadi film utuh...")

        tmp_out = out_path + ".tmp.mp4"
        if style == "crossfade":
            if len(norm_files) <= 5:
                _xfade_batch(norm_files, norm_durs, tmp_out, target_fps, crf=crf, as_mpegts=False)
            else:
                # Gabung per batch maks 5 klip agar pemakaian RAM tetap rendah;
                # hindari batch sisa 1 klip agar tiap batch tetap mendapat transisi xfade.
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

                batch_ts: list[str] = []
                for b_idx, (sub_files, sub_durs) in enumerate(slices):
                    b_out = os.path.join(tmp_dir, f"batch_{b_idx:03d}.ts")
                    _xfade_batch(sub_files, sub_durs, b_out, target_fps, crf=crf, as_mpegts=True)
                    batch_ts.append(b_out)
                list_file = os.path.join(tmp_dir, "concat_batches.txt")
                with open(list_file, "w", encoding="utf-8") as f:
                    for ts_path in batch_ts:
                        esc = ts_path.replace("'", "'\\''")
                        f.write(f"file '{esc}'\n")
                r_cat = subprocess.run(
                    [
                        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file,
                        "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", tmp_out,
                    ],
                    capture_output=True, text=True, timeout=300, check=False,
                )
                if r_cat.returncode != 0 or not os.path.isfile(tmp_out):
                    raise RuntimeError(f"Gagal menggabungkan batch video: {(r_cat.stderr or '')[-300:]}")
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

        # Validasi hasil akhir sebelum menggantikan file lama.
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
