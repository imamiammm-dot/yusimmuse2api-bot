#!/usr/bin/env python3
"""Studio Narasi -> Video (terpisah dari Storyboard serial standar).

Alur kerja:
1. Terima audio narasi panjang (mis. 7+ menit) dari Telegram atau file lokal Linux.
2. Transkrip lokal otomatis memakai faster-whisper (CPU int8) untuk mendapatkan teks + timestamp.
3. Pecah menjadi blok narasi alami (12-26 detik per blok, tepat di jeda kalimat) dan
   minta Muse AI menyusun rencana visual + titik jeda 'Sisipan Kisah' (insert).
4. Render tiap segmen:
   - Segmen 'narration': audio asli narator dipertahankan 100% (+ ambience halus dari video AI).
   - Segmen 'insert': narasi dijeda sementara, memutar video kisah + audio penuh dari Muse.
5. Gabungkan seluruh segmen menjadi 1 video utuh dan salin ke data/media/ untuk link HTTPS.
"""
from __future__ import annotations

import base64
import gc
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

import requests

from config import CFG
import video_merge
import video_qc

NAR_DIR = os.path.join(CFG.data_dir, "narration")
NAR_AUDIO_DIR = os.path.join(NAR_DIR, "audio")
NAR_ASSETS_DIR = os.path.join(NAR_DIR, "assets")
NAR_SEG_DIR = os.path.join(NAR_DIR, "segments")
NAR_MERGED_DIR = os.path.join(NAR_DIR, "merged")
_LOCK = threading.RLock()


def ensure_dirs():
    for d in (NAR_DIR, NAR_AUDIO_DIR, NAR_ASSETS_DIR, NAR_SEG_DIR, NAR_MERGED_DIR):
        os.makedirs(d, exist_ok=True)


def list_projects(owner_id: int | None = None, include_unowned: bool = False) -> list[dict]:
    ensure_dirs()
    out: list[dict] = []
    with _LOCK:
        for fn in os.listdir(NAR_DIR):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(NAR_DIR, fn), encoding="utf-8") as f:
                    obj = json.load(f)
                if owner_id is not None:
                    item_owner = obj.get("owner_id")
                    if item_owner is None:
                        if not include_unowned:
                            continue
                    elif int(item_owner) != int(owner_id):
                        continue
                out.append(obj)
            except Exception:
                continue
    out.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or 0, reverse=True)
    return out


def get_project(proj_id: str) -> dict | None:
    ensure_dirs()
    safe = re.sub(r"[^A-Za-z0-9_-]", "", proj_id or "")
    path = os.path.join(NAR_DIR, f"{safe}.json")
    if not os.path.isfile(path):
        return None
    with _LOCK:
        with open(path, encoding="utf-8") as f:
            return json.load(f)


def save_project(proj: dict) -> dict:
    ensure_dirs()
    proj["updated_at"] = int(time.time())
    if not proj.get("created_at"):
        proj["created_at"] = proj["updated_at"]
    path = os.path.join(NAR_DIR, f"{proj['id']}.json")
    with _LOCK:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(proj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    return proj


def delete_project(proj_id: str) -> bool:
    ensure_dirs()
    proj = get_project(proj_id)
    if not proj:
        return False
    with _LOCK:
        ap = proj.get("audio_path") or ""
        if ap and os.path.isfile(ap) and os.path.abspath(ap).startswith(os.path.abspath(NAR_AUDIO_DIR)):
            try:
                os.remove(ap)
            except OSError:
                pass
        for rp in proj.get("ref_images") or []:
            if os.path.isfile(rp):
                try:
                    os.remove(rp)
                except OSError:
                    pass
        for seg in proj.get("segments") or []:
            for k in ("mixed_video",):
                vp = seg.get(k) or ""
                if vp and os.path.isfile(vp):
                    try:
                        os.remove(vp)
                    except OSError:
                        pass
        merged = os.path.join(NAR_MERGED_DIR, f"{proj['id']}_full.mp4")
        if os.path.isfile(merged):
            try:
                os.remove(merged)
            except OSError:
                pass
        path = os.path.join(NAR_DIR, f"{proj['id']}.json")
        if os.path.isfile(path):
            os.remove(path)
    return True


def probe_duration(media_path: str) -> float:
    """Ambil durasi media dalam detik memakai ffprobe."""
    try:
        r = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                media_path,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return max(0.0, float((r.stdout or "0").strip()))
    except Exception:
        return 0.0


def transcribe_audio(audio_path: str, model_size: str = "base", language: str = "id") -> tuple[list[dict], float]:
    """Transkrip audio menjadi daftar segmen ber-timestamp memakai faster-whisper lokal."""
    import numpy as np
    from faster_whisper import WhisperModel

    total_dur = probe_duration(audio_path)
    # Decode via ffmpeg ke PCM 16kHz mono float32 agar kompatibel semua format tanpa bug PyAV
    proc = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", audio_path,
            "-ar", "16000", "-ac", "1", "-f", "f32le", "-",
        ],
        capture_output=True,
        timeout=120,
        check=True,
    )
    audio_np = np.frombuffer(proc.stdout, dtype=np.float32)

    model = WhisperModel(model_size, device="cpu", compute_type="int8", cpu_threads=2)
    try:
        segs_iter, info = model.transcribe(
            audio_np,
            language=language or None,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
        )
        segments: list[dict] = []
        for s in segs_iter:
            txt = (s.text or "").strip()
            if not txt:
                continue
            segments.append({
                "start": round(float(s.start), 2),
                "end": round(float(s.end), 2),
                "text": txt,
            })
        if not total_dur and getattr(info, "duration", 0):
            total_dur = float(info.duration)
        return segments, round(total_dur, 2)
    finally:
        del model
        gc.collect()


def group_transcript_blocks(
    raw_segments: list[dict],
    total_duration: float,
    target_sec: float = 20.0,
    max_sec: float = 28.0,
) -> list[dict]:
    """Gabungkan kalimat transkrip menjadi blok narasi 12-28 detik tanpa memotong kalimat."""
    if not raw_segments:
        if total_duration <= 0:
            return []
        blocks: list[dict] = []
        cur = 0.0
        while cur < total_duration - 0.5:
            nxt = min(total_duration, cur + 24.0)
            blocks.append({"start": round(cur, 2), "end": round(nxt, 2), "text": "(Narasi audio)"})
            cur = nxt
        return blocks

    blocks = []
    cur_start = 0.0
    cur_texts: list[str] = []
    cur_end = 0.0

    for idx, seg in enumerate(raw_segments):
        s_start = float(seg["start"])
        s_end = float(seg["end"])
        txt = seg["text"].strip()
        if not cur_texts:
            cur_start = 0.0 if not blocks else blocks[-1]["end"]
            cur_texts = [txt]
            cur_end = s_end
        else:
            # Jika penambahan kalimat melebihi max_sec, tutup blok sebelumnya di jeda tengah antar kalimat
            if (s_end - cur_start) > max_sec:
                cut_point = round((cur_end + s_start) / 2.0, 2)
                blocks.append({
                    "start": round(cur_start, 2),
                    "end": cut_point,
                    "text": " ".join(cur_texts),
                })
                cur_start = cut_point
                cur_texts = [txt]
                cur_end = s_end
            else:
                cur_texts.append(txt)
                cur_end = s_end

        # Tutup blok jika sudah mencapai target_sec dan kalimat berakhir dengan tanda baca atau jeda
        if (cur_end - cur_start) >= target_sec and idx < len(raw_segments) - 1:
            nxt_start = float(raw_segments[idx + 1]["start"])
            cut_point = round((cur_end + nxt_start) / 2.0, 2)
            if cut_point - cur_start <= max_sec:
                blocks.append({
                    "start": round(cur_start, 2),
                    "end": cut_point,
                    "text": " ".join(cur_texts),
                })
                cur_texts = []

    if cur_texts:
        final_end = max(cur_end, total_duration) if total_duration > cur_end else cur_end
        blocks.append({
            "start": round(cur_start, 2),
            "end": round(final_end, 2),
            "text": " ".join(cur_texts),
        })

    # Pastikan blok terlalu panjang (>29s) tetap aman jika 1 kalimat sangat panjang
    safe_blocks: list[dict] = []
    for b in blocks:
        dur = b["end"] - b["start"]
        if dur <= 29.5:
            safe_blocks.append(b)
        else:
            parts = max(2, math.ceil(dur / 24.0))
            step = dur / parts
            for k in range(parts):
                st = round(b["start"] + k * step, 2)
                en = round(b["end"] if k == parts - 1 else b["start"] + (k + 1) * step, 2)
                safe_blocks.append({"start": st, "end": en, "text": b["text"]})
    return safe_blocks


def _extract_json_obj(raw: str) -> dict | None:
    text = (raw or "").strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        text = m.group(1)
    else:
        s = text.find("{")
        e = text.rfind("}")
        if s != -1 and e > s:
            text = text[s : e + 1]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def create_project_from_audio(
    api_base: str,
    headers: dict,
    audio_path: str,
    theme: str,
    aspect_ratio: str = "9:16",
    ai_bg_volume: float = 0.10,
    timeout: int = 240,
    progress_cb=None,
    owner_id: int | None = None,
) -> dict:
    """Transkrip audio narasi & susun rencana Storyboard Hybrid (Narasi + Sisipan Kisah)."""
    ensure_dirs()
    proj_id = "nar_" + uuid.uuid4().hex[:8]
    if progress_cb:
        progress_cb("🎙 Membaca & mentranskrip audio narasi (faster-whisper)...")
    raw_segs, total_dur = transcribe_audio(audio_path)
    blocks = group_transcript_blocks(raw_segs, total_dur)
    if not blocks:
        raise RuntimeError("Audio terlalu pendek atau gagal dibaca durasinya.")

    if progress_cb:
        progress_cb(
            f"📝 Transkrip selesai ({len(blocks)} blok narasi, total {int(total_dur)}d).\n"
            "🧠 Muse AI sedang menyusun visual narasi & titik jeda Sisipan Kisah..."
        )

    # Susun rencana per batch maks 18 blok agar konteks LLM tetap akurat
    block_desc = "\n".join(
        f"[{i}] ({b['start']}s - {b['end']}s): {b['text']}"
        for i, b in enumerate(blocks, 1)
    )
    sys_prompt = (
        "Kamu adalah sutradara film dokumenter & storytelling AI. "
        "Pengguna memiliki audio narasi cerita dan ingin video yang MENGEMBANGKAN cerita tersebut:\n"
        "1. Setiap blok narasi [i] WAJIB dibuatkan prompt visual ilustrasi yang sesuai ucapan narator.\n"
        "2. Pada blok tertentu di mana narator menyinggung suatu peristiwa, dialog, legenda, atau kisah menarik, "
        "tandai `insert_after: true` agar NARASI DIJEDA sementara dan disisipkan klip video dramatisasi kisah tersebut (dengan dialog/SFX dari Muse), "
        "lalu setelah klip sisipan selesai, narasi lanjut ke blok berikutnya!\n"
        "Balas HANYA JSON valid dengan struktur:\n"
        "{\n"
        '  "title": "Judul Proyek",\n'
        '  "style": "Gaya visual sinematik konsisten",\n'
        '  "characters": "Deskripsi tokoh-tokoh utama agar konsisten",\n'
        '  "items": [\n'
        '    {"block": 1, "visual": "Prompt visual untuk blok narasi 1", "insert_after": false},\n'
        '    {"block": 2, "visual": "Prompt visual blok 2", "insert_after": true, "insert_title": "Judul Sisipan", "insert_duration": 15, "insert_prompt": "Adegan dramatisasi lengkap dengan aksi, dialog, dan efek suara"}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"Tema/arahan pengguna: {theme.strip() or 'Visual sinematik realistis sesuai narasi'}\n"
        f"Rasio video: {aspect_ratio}\n\n"
        f"Daftar blok transkrip narasi ({len(blocks)} blok):\n{block_desc[:12000]}"
    )

    plan_items: dict[int, dict] = {}
    proj_title = (theme.strip() or "Narasi Cerita")[:60]
    proj_style = "Sinematik realistis, pencahayaan dramatis, detail tajam"
    proj_chars = ""
    try:
        r = requests.post(
            f"{api_base.rstrip('/')}/v1/chat/completions",
            headers=headers,
            json={
                "model": "gpt-4o",
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_msg},
                ],
                "stream": False,
            },
            timeout=timeout,
        )
        if r.ok:
            reply = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
            parsed = _extract_json_obj(reply)
            if parsed:
                proj_title = str(parsed.get("title") or proj_title).strip()[:80]
                proj_style = str(parsed.get("style") or proj_style).strip()
                proj_chars = str(parsed.get("characters") or "").strip()
                for it in parsed.get("items") or []:
                    if isinstance(it, dict) and isinstance(it.get("block"), int):
                        plan_items[it["block"]] = it
    except Exception:
        pass

    segments: list[dict] = []
    for idx, b in enumerate(blocks, 1):
        plan = plan_items.get(idx) or {}
        vis = str(plan.get("visual") or f"Ilustrasi sinematik yang menggambarkan: {b['text']}").strip()
        segments.append({
            "num": len(segments) + 1,
            "kind": "narration",
            "title": f"Narasi ({int(b['start'])}s–{int(b['end'])}s)",
            "start": b["start"],
            "end": b["end"],
            "duration": round(b["end"] - b["start"], 2),
            "transcript": b["text"],
            "prompt": vis,
            "status": "pending",
            "task_id": "",
            "raw_filename": "",
            "mixed_video": "",
        })
        if plan.get("insert_after") and plan.get("insert_prompt"):
            ins_dur = max(6, min(30, int(plan.get("insert_duration") or 15)))
            segments.append({
                "num": len(segments) + 1,
                "kind": "insert",
                "title": str(plan.get("insert_title") or "Sisipan Kisah").strip()[:60],
                "start": None,
                "end": None,
                "duration": ins_dur,
                "transcript": "",
                "prompt": str(plan["insert_prompt"]).strip(),
                "status": "pending",
                "task_id": "",
                "raw_filename": "",
                "mixed_video": "",
            })

    proj = {
        "id": proj_id,
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": proj_title,
        "style": proj_style,
        "characters": proj_chars,
        "aspect_ratio": aspect_ratio,
        "ai_bg_volume": ai_bg_volume,
        "audio_path": audio_path,
        "audio_duration": total_dur,
        "ref_images": [],
        "segments": segments,
    }
    return save_project(proj)


def renumber_segments(proj: dict):
    for idx, s in enumerate(proj.get("segments") or [], 1):
        s["num"] = idx


def insert_story_after(proj_id: str, after_num: int, title: str, prompt: str, duration: int = 15) -> dict | None:
    proj = get_project(proj_id)
    if not proj:
        return None
    segs = list(proj.get("segments") or [])
    pos = next((i + 1 for i, s in enumerate(segs) if s.get("num") == after_num), len(segs))
    segs.insert(pos, {
        "num": 0,
        "kind": "insert",
        "title": (title or "Sisipan Kisah").strip()[:60],
        "start": None,
        "end": None,
        "duration": max(4, min(30, int(duration or 15))),
        "transcript": "",
        "prompt": prompt.strip(),
        "status": "pending",
        "task_id": "",
        "raw_filename": "",
        "mixed_video": "",
    })
    proj["segments"] = segs
    renumber_segments(proj)
    return save_project(proj)


def delete_insert_segment(proj_id: str, seg_num: int) -> tuple[bool, str]:
    proj = get_project(proj_id)
    if not proj:
        return False, "Proyek tidak ditemukan."
    segs = list(proj.get("segments") or [])
    target = next((s for s in segs if s.get("num") == seg_num), None)
    if not target:
        return False, "Segmen tidak ditemukan."
    if target.get("kind") != "insert":
        return False, "Segmen narasi asli tidak dapat dihapus agar suara tidak terputus."
    mv = target.get("mixed_video") or ""
    if mv and os.path.isfile(mv):
        try:
            os.remove(mv)
        except OSError:
            pass
    proj["segments"] = [s for s in segs if s.get("num") != seg_num]
    renumber_segments(proj)
    save_project(proj)
    return True, "Sisipan dihapus."


def add_ref_image(proj_id: str, image_bytes: bytes, ext: str = ".jpg") -> dict | None:
    proj = get_project(proj_id)
    if not proj:
        return None
    ensure_dirs()
    ext = ext if ext.startswith(".") else f".{ext}"
    refs = list(proj.get("ref_images") or [])
    fpath = os.path.join(NAR_ASSETS_DIR, f"{proj_id}_ref_{len(refs) + 1}_{int(time.time())}{ext}")
    with open(fpath, "wb") as f:
        f.write(image_bytes)
    refs.append(fpath)
    proj["ref_images"] = refs[-5:]
    return save_project(proj)


def clear_ref_images(proj_id: str) -> dict | None:
    proj = get_project(proj_id)
    if not proj:
        return None
    for rp in proj.get("ref_images") or []:
        if os.path.isfile(rp):
            try:
                os.remove(rp)
            except OSError:
                pass
    proj["ref_images"] = []
    return save_project(proj)


def _file_to_data_url(path: str, mime: str) -> str:
    with open(path, "rb") as f:
        return f"data:{mime};base64," + base64.b64encode(f.read()).decode("ascii")


def _extract_frame_data_url(video_path: str, at_sec: float = 1.0) -> str | None:
    """Ambil 1 frame video sebagai referensi karakter otomatis antar segmen narasi."""
    if not os.path.isfile(video_path) or not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="nar_frame_")
    out_jpg = os.path.join(tmp_dir, "frame.jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{at_sec:.2f}", "-i", video_path, "-frames:v", "1", "-q:v", "2", out_jpg],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        if os.path.isfile(out_jpg) and os.path.getsize(out_jpg) > 0:
            return _file_to_data_url(out_jpg, "image/jpeg")
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def build_segment_payload(proj: dict, seg_num: int) -> dict:
    segs = sorted(proj.get("segments") or [], key=lambda x: x.get("num", 0))
    seg = next((s for s in segs if s.get("num") == seg_num), None)
    if not seg:
        raise ValueError(f"Segmen {seg_num} tidak ditemukan.")

    dur = max(4, min(30, int(math.ceil(float(seg.get("duration") or 10)))))
    parts = [f"Proyek Cerita: {proj.get('title')} (Segmen {seg_num}/{len(segs)})"]
    if proj.get("style"):
        parts.append(f"Gaya visual tetap: {proj['style']}")
    if proj.get("characters"):
        parts.append(f"Karakter tetap: {proj['characters']}")

    prev_seg = next((s for s in segs if s.get("num") == seg_num - 1), None)
    if prev_seg:
        prev_ctx = prev_seg.get("transcript") or prev_seg.get("prompt") or ""
        if prev_ctx:
            parts.append(f"Konteks adegan sebelumnya: {prev_ctx[:180]}")

    ref_imgs: list[str] = []
    for rp in proj.get("ref_images") or []:
        if os.path.isfile(rp):
            ext = os.path.splitext(rp)[1].lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            ref_imgs.append(_file_to_data_url(rp, mime))

    auto_refs: list[str] = []
    done_prev = [
        s for s in segs
        if s.get("num", 0) < seg_num and (s.get("mixed_video") or s.get("raw_filename"))
    ]
    for src_s in ([done_prev[0], prev_seg] if done_prev else []):
        if not src_s:
            continue
        cand_path = src_s.get("mixed_video") or (
            os.path.join(CFG.media_dir, src_s["raw_filename"]) if src_s.get("raw_filename") else ""
        )
        if cand_path and os.path.isfile(cand_path):
            frame = _extract_frame_data_url(cand_path, 1.0)
            if frame and frame not in auto_refs:
                auto_refs.append(frame)

    if seg.get("kind") == "narration":
        parts.append(
            f"Ini adalah adegan ilustrasi pengiring narasi (suara narator asli akan dipasang terpisah; "
            f"isi ucapan narator: \"{seg.get('transcript', '')[:300]}\"). "
            f"Fokus pada visual atmosfer dan aksi tanpa dialog bicara: {seg['prompt']}"
        )
    else:
        parts.append(
            f"Ini adalah adegan SISIPAN KISAH dramatis (narasi dijeda sementara di sini, buat adegan penuh lengkap dengan suara/efek suara/dialog): {seg['prompt']}"
        )

    payload: dict = {
        "model": "muse-video-2.0",
        "duration": dur,
        "aspect_ratio": proj.get("aspect_ratio") or "9:16",
    }
    imgs = (ref_imgs + auto_refs)[:4]
    if imgs:
        payload["images"] = imgs
        refs_tok = ", ".join(f"@Image{i}" for i in range(1, len(imgs) + 1))
        if auto_refs:
            parts.append(
                f"Gunakan {refs_tok} HANYA sebagai referensi wajah, pakaian, dan gaya visual dari segmen sebelumnya "
                "— JANGAN jadikan frame awal detik ke-0 dan JANGAN ulangi latar lama; buat adegan baru sesuai prompt"
            )
        else:
            parts.append(
                f"Gunakan {refs_tok} HANYA sebagai referensi konsistensi karakter & gaya visual "
                "— JANGAN jadikan frame awal detik ke-0"
            )
    if proj.get("pinned_account_id"):
        payload["preferred_account_id"] = proj["pinned_account_id"]
    payload["prompt"] = ". ".join(parts)
    return payload


def _target_dimensions(aspect_ratio: str) -> tuple[int, int]:
    ar = (aspect_ratio or "9:16").strip()
    return {
        "9:16": (720, 1280),
        "16:9": (1280, 720),
        "1:1": (720, 720),
        "4:3": (960, 720),
        "3:4": (720, 960),
        "21:9": (1280, 548),
    }.get(ar, (720, 1280))


def mix_segment_audio(proj: dict, seg: dict, raw_video_path: str) -> str:
    """Siapkan segmen MP4 seragam (narasi asli terkalibrasi -16 LUFS + AI ambience, atau sisipan -16 LUFS)."""
    ensure_dirs()
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg tidak tersedia.")

    w, h = _target_dimensions(proj.get("aspect_ratio") or "9:16")
    out_path = os.path.join(NAR_SEG_DIR, f"{proj['id']}_seg_{seg['num']:03d}.mp4")
    v_scale = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=24,format=yuv420p"

    if seg.get("kind") == "insert":
        # Sisipan kisah: pertahankan audio penuh dari Muse & samakan volume ke -16 LUFS
        ln_flt = video_merge.build_loudnorm_filter(video_merge.measure_loudnorm(raw_video_path))
        af_parts = ([ln_flt] if ln_flt else []) + [
            "aresample=48000:async=1:first_pts=0",
            "aformat=sample_fmts=fltp:channel_layouts=stereo",
            "alimiter=limit=0.92:attack=5:release=50",
            "asetpts=PTS-STARTPTS",
        ]
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-i", raw_video_path,
                "-vf", v_scale,
                "-af", ",".join(af_parts),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                "-movflags", "+faststart", out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
        if r.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", raw_video_path,
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                    "-shortest", "-vf", v_scale,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                    "-movflags", "+faststart", out_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=180,
                check=True,
            )
        return out_path

    # Segmen narasi: potong audio asli [start .. end], sesuaikan panjang video visual agar tepat sama
    start = float(seg.get("start") or 0.0)
    end = float(seg.get("end") or (start + 10.0))
    target_dur = max(1.0, end - start)
    vid_dur = probe_duration(raw_video_path) or target_dur
    pts_factor = target_dur / max(0.5, vid_dur)
    # Batasi peregangan kecepatan 0.75x - 1.4x; jika terlalu beda, tpad atau trim
    if 0.75 <= pts_factor <= 1.4:
        vf = f"setpts={pts_factor:.4f}*PTS,{v_scale}"
    elif vid_dur < target_dur:
        pad_s = round(target_dur - vid_dur + 0.2, 2)
        vf = f"tpad=stop_mode=clone:stop_duration={pad_s},{v_scale}"
    else:
        vf = v_scale

    bg_vol = float(proj.get("ai_bg_volume") if proj.get("ai_bg_volume") is not None else 0.10)
    audio_src = proj.get("audio_path") or ""
    if not os.path.isfile(audio_src):
        raise FileNotFoundError(f"File audio narasi tidak ditemukan: {audio_src}")

    # Kalibrasi volume audio narator 1x per proyek agar seluruh blok narasi konsisten di -16 LUFS
    nar_stats = proj.get("audio_loudnorm")
    if not isinstance(nar_stats, dict):
        nar_stats = video_merge.measure_loudnorm(audio_src)
        if nar_stats:
            proj["audio_loudnorm"] = nar_stats
            save_project(proj)
    nar_ln = video_merge.build_loudnorm_filter(nar_stats)
    nar_chain = ([nar_ln] if nar_ln else []) + ["aresample=48000:async=1", "aformat=sample_fmts=fltp:channel_layouts=stereo", "volume=1.0"]

    if bg_vol > 0.01:
        bg_ln = video_merge.build_loudnorm_filter(video_merge.measure_loudnorm(raw_video_path))
        bg_parts = [f"atrim=0:{target_dur:.3f}", "asetpts=PTS-STARTPTS"]
        if bg_ln:
            bg_parts.append(bg_ln)
        bg_parts.extend(["aresample=48000:async=1", "aformat=sample_fmts=fltp:channel_layouts=stereo", f"volume={bg_vol:.2f}"])
        filter_cmp = (
            f"[0:a]{','.join(bg_parts)}[bg];"
            f"[1:a]{','.join(nar_chain)}[nar];"
            f"[nar][bg]amix=inputs=2:duration=first:dropout_transition=1,alimiter=limit=0.92:attack=5:release=50[aout]"
        )
        r = subprocess.run(
            [
                "ffmpeg", "-y",
                "-i", raw_video_path,
                "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", audio_src,
                "-filter_complex", filter_cmp,
                "-map", "0:v:0", "-map", "[aout]",
                "-vf", vf, "-t", f"{target_dur:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
                "-movflags", "+faststart", out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
        if r.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            return out_path

    # Fallback: audio murni dari potongan narasi asli (tetap terkalibrasi -16 LUFS)
    nar_only_af = ",".join(nar_chain + ["alimiter=limit=0.92:attack=5:release=50"])
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", raw_video_path,
            "-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", audio_src,
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", vf, "-af", nar_only_af, "-t", f"{target_dur:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart", out_path,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=180,
        check=True,
    )
    return out_path


def _completed_project_items(proj: dict) -> list[dict]:
    items: list[dict] = []
    for s in sorted(proj.get("segments") or [], key=lambda x: x.get("num", 0)):
        p = s.get("mixed_video") or ""
        if p and os.path.isfile(p):
            kind_lbl = "Narasi" if s.get("kind") == "narration" else "Kisah"
            exp = s.get("transcript") or s.get("prompt") or ""
            items.append({
                "num": s.get("num"),
                "label": f"Seg {s.get('num')} ({kind_lbl})",
                "path": p,
                "expected_text": exp,
            })
    return items


def audit_project_clips(
    proj_id: str,
    run_speech_audit: bool = False,
    api_base: str = "",
    auth_headers: dict | None = None,
    progress_cb=None,
) -> dict:
    """Audit kualitas teknis & opsional kesesuaian suara tiap segmen proyek narasi."""
    proj = get_project(proj_id)
    if not proj:
        raise ValueError("Proyek narasi tidak ditemukan.")
    items = _completed_project_items(proj)
    if not items:
        raise ValueError("Belum ada segmen yang selesai dirender untuk diaudit.")
    return video_qc.audit_sequence(
        items,
        run_speech_audit=run_speech_audit,
        api_base=api_base,
        auth_headers=auth_headers,
        progress_cb=progress_cb,
    )


def _fmt_srt_ts(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def _chunk_caption_words(text: str, max_words: int = 9) -> list[str]:
    words = [w for w in (text or "").strip().split() if w]
    if not words:
        return []
    return [" ".join(words[i : i + max_words]) for i in range(0, len(words), max_words)]


def generate_srt_from_segments(proj: dict, trim_bounds: list[tuple[float, float] | None] | None = None) -> str:
    """Bangun konten .srt dari transkrip segmen narasi selesai."""
    segs = sorted(proj.get("segments") or [], key=lambda x: x.get("num", 0))
    entries: list[str] = []
    cursor = 0.0
    idx = 0
    done_idx = 0
    for s in segs:
        path = s.get("mixed_video") or ""
        if not path or not os.path.isfile(path):
            continue
        dur = probe_duration(path) or float(s.get("duration") or 10.0)
        if trim_bounds and done_idx < len(trim_bounds) and trim_bounds[done_idx]:
            t0, t1 = trim_bounds[done_idx]
            dur = max(0.5, float(t1) - float(t0))
        done_idx += 1
        txt = str(s.get("transcript") or "").strip()
        if s.get("kind") == "narration" and txt and dur > 0.5:
            chunks = _chunk_caption_words(txt, max_words=9)
            step = dur / max(1, len(chunks))
            for ci, ch in enumerate(chunks):
                st = cursor + ci * step
                en = min(cursor + dur - 0.05, cursor + (ci + 1) * step)
                if en > st + 0.1:
                    idx += 1
                    entries.append(f"{idx}\n{_fmt_srt_ts(st)} --> {_fmt_srt_ts(en)}\n{ch}\n")
        cursor += dur
    return "\n".join(entries)


def _burn_srt_subtitles(video_path: str, srt_content: str) -> None:
    if not srt_content.strip() or not shutil.which("ffmpeg"):
        return
    tmp_dir = tempfile.mkdtemp(prefix="nar_sub_")
    srt_path = os.path.join(tmp_dir, "subs.srt")
    out_tmp = os.path.join(tmp_dir, "subbed.mp4")
    try:
        with open(srt_path, "w", encoding="utf-8") as f:
            f.write(srt_content)
        esc = srt_path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
        style = "FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Shadow=1,MarginV=36"
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-i", video_path,
                "-vf", f"subtitles='{esc}':force_style='{style}'",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                "-c:a", "copy", "-movflags", "+faststart", out_tmp,
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if r.returncode == 0 and os.path.isfile(out_tmp) and os.path.getsize(out_tmp) > 0:
            pr = video_merge.probe_streams(out_tmp)
            if pr.get("has_video") and pr.get("has_audio") and (pr.get("format_dur") or 0) > 0:
                os.replace(out_tmp, video_path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def merge_project_ffmpeg(
    proj_id: str,
    transition_style: str | None = None,
    trim_bounds: list[tuple[float, float] | None] | None = None,
    progress_cb=None,
) -> tuple[str, str, int]:
    """Gabungkan semua segmen yang sudah jadi secara sinkron dan salin ke data/media/."""
    proj = get_project(proj_id)
    if not proj:
        raise ValueError("Proyek narasi tidak ditemukan.")
    items = _completed_project_items(proj)
    files = [it["path"] for it in items]
    if len(files) < 2:
        raise ValueError("Minimal perlu 2 segmen yang sudah selesai dirender untuk digabungkan.")

    ensure_dirs()
    out_path = os.path.join(NAR_MERGED_DIR, f"{proj_id}_full.mp4")
    # Default narasi: cut bersih (agar kata narator tidak tumpang tindih), bisa diubah ke fadeblack/crossfade
    style = (transition_style or proj.get("edit_transition") or "cut").strip().lower()
    count = video_merge.merge_clips_uniform(
        files,
        out_path,
        aspect_ratio=proj.get("aspect_ratio") or "",
        normalize_audio=not bool(proj.get("audio_loudnorm")),
        master_audio=not bool(proj.get("audio_loudnorm")),
        transition_style=style,
        color_grade=(proj.get("color_grade") or "auto"),
        blur_bg=proj.get("blur_bg", True),
        trim_bounds=trim_bounds,
        progress_cb=progress_cb,
    )
    if proj.get("burn_subtitles"):
        if progress_cb:
            progress_cb("💬 Memasang subtitle narasi ke video...")
        srt_text = generate_srt_from_segments(proj, trim_bounds=trim_bounds)
        _burn_srt_subtitles(out_path, srt_text)
    wm = str(proj.get("watermark") or "").strip()
    if wm:
        video_merge.apply_subtitles_and_watermark(out_path, watermark=wm)
    bgm_p = str(proj.get("bgm_path") or "").strip()
    if bgm_p and os.path.isfile(bgm_p):
        video_merge.mix_bgm_ducking(out_path, bgm_p, bgm_volume=float(proj.get("bgm_volume") or 0.14))
    os.makedirs(CFG.media_dir, exist_ok=True)
    media_name = f"narasi_{proj_id}.mp4"
    shutil.copy2(out_path, os.path.join(CFG.media_dir, media_name))
    return out_path, media_name, count
