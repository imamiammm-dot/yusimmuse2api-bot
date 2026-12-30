#!/usr/bin/env python3
"""Audit QC otomatis untuk klip video AI (deteksi freeze, layar hitam, bisu, clipping, & kesesuaian dialog)."""
from __future__ import annotations

import gc
import html
import os
import re
import shutil
import subprocess

import requests

import video_merge

_LATIN_HINT_RE = re.compile(r"[A-Za-z]")
_NON_LATIN_SCRIPT_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff\u0600-\u06ff]")


def classify_motion(diffs: list[float], hist_1s_diffs: list[float] | None = None) -> dict:
    """Klasifikasi gerak dari MAD antar-frame dan perubahan histogram tiap 1 detik.

    Mendeteksi dua jenis video gagal dari akun region-restricted / fallback:
    1. Frame benar-benar diam/beku (MAD < 0.08 mayoritas frame).
    2. Slideshow Ken Burns (gambar diam yang cuma di-zoom/pan lambat: MAD kecil
       tapi seragam > 0.12 sementara distribusi histogram warna 1 detik hampir tetap).
    """
    if not diffs:
        return {"slide": False, "ken_burns": False, "score": None, "median_mad": None,
                "identical_frac": None, "low_frac": None, "hist_1s_median": None, "samples": 0}
    ordered = sorted(diffs)
    median = ordered[len(ordered) // 2]
    identical = sum(1 for d in diffs if d < 0.08) / len(diffs)
    low = sum(1 for d in diffs if d < 0.5) / len(diffs)
    hist_med = None
    ken_burns = False
    if hist_1s_diffs and len(hist_1s_diffs) >= 4:
        h_ord = sorted(hist_1s_diffs)
        hist_med = round(float(h_ord[len(h_ord) // 2]), 4)
        ken_burns = (median < 1.15 and hist_med < 0.06)
    slide = identical >= 0.55 or (median < 0.12 and low >= 0.90) or ken_burns
    return {"slide": bool(slide), "ken_burns": bool(ken_burns),
            "score": round(float(median), 3),
            "median_mad": round(float(median), 3),
            "identical_frac": round(identical, 3),
            "low_frac": round(low, 3),
            "hist_1s_median": hist_med,
            "samples": len(diffs)}


def motion_qc(clip_path: str, timeout: int = 120) -> dict:
    """Ukur gerak video: decode kecil grayscale, MAD antar-frame + histogram per 1 detik.

    Gagal mengukur (ffmpeg tidak ada/file rusak) mengembalikan slide=False
    agar generate tidak ikut gagal karena QC.
    """
    result = {"slide": False, "ken_burns": False, "score": None, "median_mad": None,
              "identical_frac": None, "low_frac": None, "hist_1s_median": None, "samples": 0}
    if not os.path.isfile(clip_path) or not shutil.which("ffmpeg"):
        return result
    width, height = 96, 54
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", clip_path,
             "-vf", f"scale={width}:{height},format=gray",
             "-an", "-f", "rawvideo", "-"],
            capture_output=True, timeout=timeout, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return result
    raw = proc.stdout or b""
    frame = width * height
    count = len(raw) // frame
    if count < 12:
        return result
    hist_1s_diffs: list[float] = []
    dur = probe_duration(clip_path)
    step = max(12, int(round(count / dur))) if (dur and dur >= 4.0) else 24
    try:
        import numpy as np
        arr_u8 = np.frombuffer(raw[:count * frame], dtype=np.uint8).reshape(count, frame)
        arr = arr_u8.astype(np.int16)
        diffs = np.abs(np.diff(arr, axis=0)).mean(axis=1).tolist()
        if count >= step * 5:
            q = (arr_u8[::step] >> 4)
            hists = np.array([np.bincount(row, minlength=16) for row in q], dtype=np.float32)
            hist_1s_diffs = (np.abs(np.diff(hists, axis=0)).sum(axis=1) / float(frame)).tolist()
    except Exception:
        diffs = []
        prev = None
        for i in range(count):
            cur = raw[i * frame:(i + 1) * frame]
            if prev is not None:
                diffs.append(sum(abs(a - b) for a, b in zip(cur, prev)) / frame)
            prev = cur
        if count >= step * 5:
            idxs = range(0, count, step)
            hists_py = []
            for idx in idxs:
                fr = raw[idx * frame:(idx + 1) * frame]
                bins = [0] * 16
                for b in fr:
                    bins[b >> 4] += 1
                hists_py.append(bins)
            hist_1s_diffs = [
                sum(abs(hists_py[i][k] - hists_py[i + 1][k]) for k in range(16)) / float(frame)
                for i in range(len(hists_py) - 1)
            ]
    return classify_motion([float(d) for d in diffs], [float(h) for h in hist_1s_diffs])


def probe_duration(clip_path: str) -> float | None:
    """Durasi file video (detik) via ffprobe; None bila gagal diukur."""
    if not os.path.isfile(clip_path) or not shutil.which("ffprobe"):
        return None
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", clip_path],
            capture_output=True, timeout=30, check=False)
        return float((proc.stdout or b"").decode().strip())
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def duration_qc(clip_path: str, requested: float | None) -> dict:
    """Cek hasil tidak jauh lebih pendek dari durasi yang diminta.

    Transisi extend kadang membuat model memersingkat hasil bertahap
    (minta 30 detik keluar 20 lalu 10). Hasil di bawah 70% durasi
    permintaan dianggap kependekan dan layak dicoba ulang akun lain.
    Gagal mengukur = tidak menolak, agar QC tidak menggagalkan generate.
    """
    actual = probe_duration(clip_path)
    result = {"requested": requested, "actual": actual, "too_short": False}
    if not requested or actual is None:
        return result
    result["too_short"] = actual < max(4.0, float(requested) * 0.7)
    return result


def _parse_intervals(text: str, start_pat: str, end_pat: str, total_dur: float) -> list[tuple[float, float]]:
    starts = [float(m.group(1)) for m in re.finditer(start_pat, text)]
    ends = [float(m.group(1)) for m in re.finditer(end_pat, text)]
    intervals: list[tuple[float, float]] = []
    for idx, st in enumerate(starts):
        en = ends[idx] if idx < len(ends) else total_dur
        en = max(st, min(total_dur or en, en))
        if en - st > 0.05:
            intervals.append((round(st, 3), round(en, 3)))
    return intervals


def compute_trim_bounds(
    duration: float,
    freezes: list[tuple[float, float]],
    blacks: list[tuple[float, float]],
    silences: list[tuple[float, float]],
    max_head_trim: float = 2.5,
    max_tail_trim: float = 3.0,
) -> tuple[float, float]:
    """Hitung batas auto-trim yang aman hanya pada jeda mati/beku/hitam di awal atau akhir klip."""
    if duration <= 3.0:
        return 0.0, duration

    trim_start = 0.0
    trim_end = duration

    # Awal klip: hitam atau beku dari detik 0..0.15
    head_cands = []
    for st, en in blacks + freezes:
        if st <= 0.15 and en > 0.25:
            head_cands.append(min(en, max_head_trim))
    # Hening awal murni (jika di luar fade 0.15s)
    for st, en in silences:
        if st <= 0.15 and en > 0.6:
            head_cands.append(min(max(0.0, en - 0.15), max_head_trim))
    if head_cands:
        trim_start = max(trim_start, max(head_cands))

    # Akhir klip: hitam atau beku yang menyentuh ujung video
    tail_cands = []
    for st, en in blacks + freezes:
        if en >= duration - 0.25 and st < duration - 0.25:
            cut = max(st, duration - max_tail_trim)
            tail_cands.append(cut)
    for st, en in silences:
        if en >= duration - 0.25 and (en - st) >= 1.2:
            cut = max(st + 0.15, duration - max_tail_trim)
            tail_cands.append(cut)
    if tail_cands:
        trim_end = min(trim_end, min(tail_cands))

    if trim_end - trim_start < max(2.0, duration * 0.45):
        return 0.0, duration
    return round(trim_start, 3), round(trim_end, 3)


def _transcribe_clip_speech(clip_path: str) -> tuple[str, str, float]:
    """Transkrip audio klip memakai faster-whisper lokal untuk cek bahasa & kecocokan dialog."""
    import numpy as np
    from faster_whisper import WhisperModel

    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", clip_path, "-ar", "16000", "-ac", "1", "-f", "f32le", "-"],
        capture_output=True,
        timeout=90,
        check=True,
    )
    if not proc.stdout:
        return "", "", 0.0
    audio_np = np.frombuffer(proc.stdout, dtype=np.float32)
    model = WhisperModel("base", device="cpu", compute_type="int8", cpu_threads=2)
    try:
        segs, info = model.transcribe(
            audio_np,
            language=None,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        texts = [(s.text or "").strip() for s in segs if (s.text or "").strip()]
        lang = str(getattr(info, "language", "") or "")
        prob = float(getattr(info, "language_probability", 0.0) or 0.0)
        return " ".join(texts), lang, prob
    finally:
        del model
        gc.collect()


def _check_speech_mismatch(
    transcript: str,
    lang: str,
    prob: float,
    expected_text: str,
    api_base: str = "",
    auth_headers: dict | None = None,
) -> tuple[str | None, str | None]:
    """Periksa apakah bahasa/isi ucapan bertabrakan dengan naskah episode."""
    t_clean = (transcript or "").strip()
    if not t_clean:
        return None, None

    exp = (expected_text or "").strip()
    # 1) Cek jika naskah Latin (Indonesia/Inggris), tapi audio terdeteksi non-Latin/asing kuat
    if exp and _LATIN_HINT_RE.search(exp) and not _NON_LATIN_SCRIPT_RE.search(exp):
        if _NON_LATIN_SCRIPT_RE.search(t_clean) or (lang not in ("id", "ms", "en", "jv", "su", "tl", "") and prob >= 0.72):
            return (
                "warn",
                f"Bahasa ucapan terdeteksi '{lang}' ({int(prob * 100)}%): \"{t_clean[:90]}\" (berbeda dari naskah)",
            )

    # 2) Opsional cek cepat via Muse AI jika naskah panjang & transkrip cukup jelas
    if api_base and auth_headers and len(t_clean) >= 12 and len(exp) >= 15:
        try:
            r = requests.post(
                f"{api_base.rstrip('/')}/v1/chat/completions",
                headers=auth_headers,
                json={
                    "model": "gpt-4o",
                    "stream": False,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Bandingkan naskah adegan dengan transkrip audio video. "
                                "Balas HANYA 'OK' jika nyambung atau tidak bertentangan, "
                                "atau 'MISMATCH: <alasan singkat 1 kalimat bahasa Indonesia>' "
                                "jika bahasa ngaco / dialog salah total / tidak cocok."
                            ),
                        },
                        {
                            "role": "user",
                            "content": f"Naskah adegan:\n{exp[:500]}\n\nTranskrip audio ({lang}):\n{t_clean[:500]}",
                        },
                    ],
                },
                timeout=35,
            )
            if r.ok:
                ans = ((((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
                if ans.upper().startswith("MISMATCH"):
                    reason = ans.split(":", 1)[1].strip() if ":" in ans else ans
                    return "warn", f"Dialog kurang cocok: {reason[:140]}"
        except Exception:
            pass
    return None, None


def audit_clip(
    clip_path: str,
    label: str = "Klip",
    expected_text: str = "",
    run_speech_audit: bool = False,
    api_base: str = "",
    auth_headers: dict | None = None,
) -> dict:
    """Jalankan audit teknis 1-pass FFmpeg + opsional audit dialog pada 1 file video."""
    result: dict = {
        "label": label,
        "path": clip_path,
        "severity": "ok",
        "issues": [],
        "notes": [],
        "duration": 0.0,
        "fps": 0.0,
        "width": 0,
        "height": 0,
        "has_audio": False,
        "mean_volume": None,
        "max_volume": None,
        "trim_start": 0.0,
        "trim_end": 0.0,
        "transcript": "",
        "speech_lang": "",
    }
    if not os.path.isfile(clip_path):
        result["severity"] = "fail"
        result["issues"].append("File video tidak ditemukan")
        return result
    if not shutil.which("ffmpeg"):
        result["severity"] = "warn"
        result["notes"].append("ffmpeg tidak tersedia untuk audit")
        return result

    pr = video_merge.probe_streams(clip_path)
    dur = float(pr.get("video_dur") or pr.get("format_dur") or 0.0)
    result["duration"] = round(dur, 2)
    result["fps"] = round(float(pr.get("fps") or 0.0), 2)
    result["width"] = int(pr.get("width") or 0)
    result["height"] = int(pr.get("height") or 0)
    result["has_audio"] = bool(pr.get("has_audio"))

    if not pr.get("has_video") or dur < 1.0:
        result["severity"] = "fail"
        result["issues"].append(f"Video tidak valid atau terlalu pendek ({dur:.1f}d)")
        return result

    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", clip_path,
        "-vf", "blackdetect=d=0.4:pix_th=0.10,freezedetect=n=-60dB:d=1.2",
    ]
    if result["has_audio"]:
        cmd.extend(["-af", "silencedetect=n=-45dB:d=1.2,volumedetect"])
    cmd.extend(["-f", "null", "-"])

    run = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
    err_txt = run.stderr or ""

    blacks: list[tuple[float, float]] = []
    for m in re.finditer(r"black_start:([\d.]+)\s+black_end:([\d.]+)", err_txt):
        st, en = float(m.group(1)), float(m.group(2))
        if en > st:
            blacks.append((round(st, 3), round(en, 3)))

    freezes = _parse_intervals(err_txt, r"freeze_start:\s*([\d.]+)", r"freeze_end:\s*([\d.]+)", dur)
    silences = _parse_intervals(err_txt, r"silence_start:\s*([\d.]+)", r"silence_end:\s*([\d.]+)", dur) if result["has_audio"] else []

    m_mean = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", err_txt)
    m_max = re.search(r"max_volume:\s*([-\d.]+)\s*dB", err_txt)
    mean_v = float(m_mean.group(1)) if m_mean else None
    max_v = float(m_max.group(1)) if m_max else None
    result["mean_volume"] = mean_v
    result["max_volume"] = max_v

    trim_st, trim_en = compute_trim_bounds(dur, freezes, blacks, silences)
    result["trim_start"] = trim_st
    result["trim_end"] = trim_en
    if trim_st > 0.2 or (dur - trim_en) > 0.25:
        cut_front = f"{trim_st:.1f}d awal" if trim_st > 0.2 else ""
        cut_back = f"{(dur - trim_en):.1f}d akhir" if (dur - trim_en) > 0.25 else ""
        parts_cut = ", ".join(x for x in (cut_front, cut_back) if x)
        result["notes"].append(f"Auto-trim ujung beku/hening ({parts_cut})")

    # Cek glitch di bagian tengah klip (di luar area auto-trim)
    for st, en in blacks:
        inner_st, inner_en = max(st, trim_st), min(en, trim_en)
        span = inner_en - inner_st
        if span >= 1.2 or (en - st) >= dur * 0.4:
            result["severity"] = "fail"
            result["issues"].append(f"Layar hitam {en - st:.1f}d ({st:.1f}–{en:.1f}d)")

    for st, en in freezes:
        inner_st, inner_en = max(st, trim_st), min(en, trim_en)
        span = inner_en - inner_st
        if span >= 2.5 or (en - st) >= dur * 0.5:
            result["severity"] = "fail"
            result["issues"].append(f"Video freeze/macet {en - st:.1f}d ({st:.1f}–{en:.1f}d)")
        elif span >= 1.5 and result["severity"] == "ok":
            result["severity"] = "warn"
            result["issues"].append(f"Gambar nyaris diam {en - st:.1f}d ({st:.1f}–{en:.1f}d)")

    if not result["has_audio"]:
        if result["severity"] == "ok":
            result["severity"] = "warn"
        result["issues"].append("Tidak ada track audio (akan diisi audio hening)")
    else:
        if mean_v is not None and mean_v <= -65.0:
            if result["severity"] == "ok":
                result["severity"] = "warn"
            result["issues"].append("Audio bisu total")
        else:
            silence_total = sum(max(0.0, min(en, trim_en) - max(st, trim_st)) for st, en in silences)
            if dur > 0 and silence_total >= dur * 0.75 and result["severity"] == "ok":
                result["severity"] = "warn"
                result["issues"].append(f"Mayoritas klip hening ({silence_total:.1f}/{dur:.1f}d)")
            if mean_v is not None and mean_v <= -30.0:
                result["notes"].append(f"Volume asli sangat pelan ({mean_v:.1f} dB → akan dinaikkan)")
            elif max_v is not None and max_v >= -0.05:
                result["notes"].append(f"Audio asli clipping ({max_v:.1f} dB → dirapikan limiter)")

    if run_speech_audit and result["has_audio"] and (mean_v is None or mean_v > -60.0):
        try:
            transcript, lang, prob = _transcribe_clip_speech(clip_path)
            result["transcript"] = transcript
            result["speech_lang"] = lang
            if transcript:
                sev, msg = _check_speech_mismatch(
                    transcript, lang, prob, expected_text, api_base=api_base, auth_headers=auth_headers
                )
                if sev:
                    if sev == "fail" or (sev == "warn" and result["severity"] == "ok"):
                        result["severity"] = sev
                    result["issues"].append(msg)
                else:
                    result["notes"].append(f"Dialog [{lang}]: \"{transcript[:55]}\"")
            else:
                result["notes"].append("Hanya musik/SFX (tanpa ucapan)")
        except Exception as exc:
            result["notes"].append(f"Audit dialog dilewati: {str(exc)[:60]}")

    return result


def audit_sequence(
    items: list[dict],
    run_speech_audit: bool = False,
    api_base: str = "",
    auth_headers: dict | None = None,
    progress_cb=None,
) -> dict:
    """Audit sekumpulan episode/segmen berurutan."""
    results: list[dict] = []
    trim_bounds: list[tuple[float, float] | None] = []
    fps_set: set[int] = set()
    res_set: set[tuple[int, int]] = set()

    total = len(items)
    for idx, it in enumerate(items, 1):
        lbl = it.get("label") or f"Klip {idx}"
        if progress_cb:
            progress_cb(f"🔍 Mengaudit {lbl} ({idx}/{total})...")
        r = audit_clip(
            it["path"],
            label=lbl,
            expected_text=it.get("expected_text") or "",
            run_speech_audit=run_speech_audit,
            api_base=api_base,
            auth_headers=auth_headers,
        )
        r["num"] = it.get("num", idx)
        results.append(r)
        if r["trim_end"] > r["trim_start"] and (r["trim_start"] > 0.1 or (r["duration"] - r["trim_end"]) > 0.15):
            trim_bounds.append((r["trim_start"], r["trim_end"]))
        else:
            trim_bounds.append(None)
        if r["fps"] > 0:
            fps_set.add(int(round(r["fps"])))
        if r["width"] > 0 and r["height"] > 0:
            res_set.add((r["width"], r["height"]))

    fail_cnt = sum(1 for r in results if r["severity"] == "fail")
    warn_cnt = sum(1 for r in results if r["severity"] == "warn")
    return {
        "results": results,
        "trim_bounds": trim_bounds,
        "fail_count": fail_cnt,
        "warn_count": warn_cnt,
        "ok_count": len(results) - fail_cnt - warn_cnt,
        "mixed_fps": len(fps_set) > 1,
        "mixed_res": len(res_set) > 1,
        "fps_values": sorted(fps_set),
    }


def format_audit_report_html(audit: dict, title: str = "Laporan Audit QC") -> str:
    lines = [f"🔍 <b>{html.escape(title)}</b>\n"]
    lines.append(
        f"• Ringkasan: 🟢 <b>{audit['ok_count']}</b> Bagus | "
        f"⚠️ <b>{audit['warn_count']}</b> Peringatan | "
        f"🔴 <b>{audit['fail_count']}</b> Glitch Berat"
    )
    if audit.get("mixed_fps"):
        fps_txt = ", ".join(f"{f} fps" for f in audit.get("fps_values") or [])
        lines.append(f"• Perbedaan FPS ({fps_txt}) → <i>otomatis diseragamkan saat gabung</i>")
    lines.append("")

    for r in audit.get("results") or []:
        ic = "🟢" if r["severity"] == "ok" else ("⚠️" if r["severity"] == "warn" else "🔴")
        vol_s = f"{r['mean_volume']:.1f} dB" if r.get("mean_volume") is not None else "no-audio"
        head = f"{ic} <b>{html.escape(str(r['label']))}</b> ({r['duration']}d, {int(round(r['fps']))}fps, {vol_s})"
        lines.append(head)
        for iss in r.get("issues") or []:
            lines.append(f"   ↳ ❌ {html.escape(str(iss))}")
        for nt in r.get("notes") or []:
            lines.append(f"   ↳ ✨ {html.escape(str(nt))}")

    return "\n".join(lines)
