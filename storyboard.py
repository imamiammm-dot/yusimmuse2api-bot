#!/usr/bin/env python3
"""Manajer Storyboard & Serial untuk muse2api + Bot Telegram.

Menyimpan storyboard permanen di data/storyboards/<id>.json,
foto referensi karakter/latar di data/storyboards/assets/,
dan hasil penggabungan video episode di data/storyboards/merged/.
"""
from __future__ import annotations

import base64
import json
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

SB_DIR = os.path.join(CFG.data_dir, "storyboards")
SB_ASSETS_DIR = os.path.join(SB_DIR, "assets")
SB_MERGED_DIR = os.path.join(SB_DIR, "merged")
_LOCK = threading.RLock()

MAX_REF_VIDEO_BYTES = 35 * 1024 * 1024


def ensure_dirs():
    for d in (SB_DIR, SB_ASSETS_DIR, SB_MERGED_DIR):
        os.makedirs(d, exist_ok=True)


def list_storyboards(owner_id: int | None = None, include_unowned: bool = False) -> list[dict]:
    ensure_dirs()
    out: list[dict] = []
    with _LOCK:
        for fn in os.listdir(SB_DIR):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(SB_DIR, fn)
            try:
                with open(path, encoding="utf-8") as f:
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


def get_storyboard(sb_id: str) -> dict | None:
    ensure_dirs()
    safe = re.sub(r"[^A-Za-z0-9_-]", "", sb_id or "")
    path = os.path.join(SB_DIR, f"{safe}.json")
    if not os.path.isfile(path):
        return None
    with _LOCK:
        with open(path, encoding="utf-8") as f:
            return json.load(f)


def save_storyboard(sb: dict) -> dict:
    ensure_dirs()
    sb["updated_at"] = int(time.time())
    if not sb.get("created_at"):
        sb["created_at"] = sb["updated_at"]
    path = os.path.join(SB_DIR, f"{sb['id']}.json")
    with _LOCK:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sb, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    return sb


def delete_storyboard(sb_id: str) -> bool:
    ensure_dirs()
    sb = get_storyboard(sb_id)
    if not sb:
        return False
    with _LOCK:
        for rp in sb.get("ref_images") or []:
            if os.path.isfile(rp):
                try:
                    os.remove(rp)
                except OSError:
                    pass
        merged = os.path.join(SB_MERGED_DIR, f"{sb['id']}_full.mp4")
        if os.path.isfile(merged):
            try:
                os.remove(merged)
            except OSError:
                pass
        path = os.path.join(SB_DIR, f"{sb['id']}.json")
        if os.path.isfile(path):
            os.remove(path)
    return True


def add_ref_image(sb_id: str, image_bytes: bytes, ext: str = ".jpg") -> dict | None:
    sb = get_storyboard(sb_id)
    if not sb:
        return None
    ensure_dirs()
    ext = ext if ext.startswith(".") else f".{ext}"
    refs = list(sb.get("ref_images") or [])
    fname = f"{sb_id}_ref_{len(refs) + 1}_{int(time.time())}{ext}"
    fpath = os.path.join(SB_ASSETS_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(image_bytes)
    refs.append(fpath)
    sb["ref_images"] = refs[-5:]
    return save_storyboard(sb)


def clear_ref_images(sb_id: str) -> dict | None:
    sb = get_storyboard(sb_id)
    if not sb:
        return None
    for rp in sb.get("ref_images") or []:
        if os.path.isfile(rp):
            try:
                os.remove(rp)
            except OSError:
                pass
    sb["ref_images"] = []
    return save_storyboard(sb)


def _new_sb_id() -> str:
    return "sb_" + uuid.uuid4().hex[:8]


def create_manual_storyboard(
    title: str,
    episodes_text: str,
    duration: int = 10,
    aspect_ratio: str = "16:9",
    style: str = "",
    characters: str = "",
    transition: str = "new",
    owner_id: int | None = None,
) -> dict:
    """Buat storyboard dari daftar episode tulisan pengguna."""
    raw_lines = [ln.strip() for ln in (episodes_text or "").splitlines() if ln.strip()]
    eps: list[dict] = []
    for ln in raw_lines:
        cleaned = re.sub(r"^(?:ep(?:isode)?\s*\d+\s*[:.\-]|^\d+[.)\-:])\s*", "", ln, flags=re.I).strip()
        if not cleaned:
            continue
        num = len(eps) + 1
        eps.append(
            {
                "num": num,
                "title": f"Episode {num}",
                "prompt": cleaned,
                "summary": cleaned[:160],
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise ValueError("Minimal harus ada 1 episode di dalam storyboard.")
    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": (title or "Serial Tanpa Judul").strip()[:80],
        "style": (style or "Sinematik realistis, pencahayaan alami, detail tajam").strip(),
        "characters": (characters or "").strip(),
        "aspect_ratio": aspect_ratio or "16:9",
        "duration": max(4, min(30, int(duration or 10))),
        "transition": transition if transition in ("new", "lastframe", "extend") else "new",
        "ref_images": [],
        "episodes": eps,
    }
    return save_storyboard(sb)


def _extract_json_block(raw: str) -> dict | None:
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


def generate_storyboard_via_muse(
    api_base: str,
    headers: dict,
    premise: str,
    num_episodes: int = 4,
    duration: int = 10,
    aspect_ratio: str = "16:9",
    timeout: int = 180,
    owner_id: int | None = None,
) -> dict:
    """Minta Muse AI menyusun storyboard serial terstruktur dalam bahasa Indonesia."""
    num_episodes = max(2, min(12, int(num_episodes or 4)))
    duration = max(4, min(30, int(duration or 10)))

    sys_prompt = (
        "Kamu adalah penulis skenario dan sutradara serial video AI. "
        "Gunakan Bahasa Indonesia sebagai bahasa utama, kecuali jika premis/arahan pengguna ditulis dalam bahasa Inggris atau bahasa lainnya maka ikuti bahasa input pengguna. "
        "Buatlah storyboard serial video yang alurnya runtut, sinematik, dan konsisten karakternya. "
        "Balas HANYA dalam format JSON valid tanpa penjelasan tambahan dengan struktur:\n"
        "{\n"
        '  "title": "Judul Serial Singkat",\n'
        '  "style": "Gaya visual tetap (pencahayaan, kamera, tone warna, gaya animasi/realistis)",\n'
        '  "characters": "Deskripsi fisik & pakaian tokoh utama agar konsisten di semua episode",\n'
        '  "episodes": [\n'
        '    {"num": 1, "title": "Judul Ep 1", "prompt": "Deskripsi adegan visual, aksi, kamera, dan suara/dialog untuk durasi klip", "summary": "Ringkasan 1 kalimat kejadian di Ep 1"}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"Buatkan storyboard serial video {num_episodes} episode (bahasa utama Indonesia, atau sesuaikan dengan bahasa input jika pengguna menulis dalam bahasa Inggris/lainnya) "
        f"(masing-masing berdurasi {duration} detik, rasio {aspect_ratio}) dari ide berikut:\n\n{premise.strip()}"
    )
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
    if r.status_code >= 400:
        raise RuntimeError(f"Gagal menyusun storyboard ({r.status_code}): {r.text[:300]}")
    reply = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    parsed = _extract_json_block(reply)
    if not parsed or not parsed.get("episodes"):
        # Fallback jika model tidak mengembalikan JSON murni
        return create_manual_storyboard(
            title=premise.strip()[:50],
            episodes_text=reply,
            duration=duration,
            aspect_ratio=aspect_ratio,
            owner_id=owner_id,
        )

    eps: list[dict] = []
    for idx, item in enumerate(parsed.get("episodes") or [], 1):
        if not isinstance(item, dict):
            continue
        p = str(item.get("prompt") or "").strip()
        if not p:
            continue
        eps.append(
            {
                "num": idx,
                "title": str(item.get("title") or f"Episode {idx}").strip()[:80],
                "prompt": p,
                "summary": str(item.get("summary") or p[:140]).strip(),
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise RuntimeError("Muse AI tidak mengembalikan daftar episode yang valid.")

    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": str(parsed.get("title") or premise[:50]).strip()[:80],
        "style": str(parsed.get("style") or "Sinematik, detail tinggi").strip(),
        "characters": str(parsed.get("characters") or "").strip(),
        "aspect_ratio": aspect_ratio or "16:9",
        "duration": duration,
        "transition": "new",
        "ref_images": [],
        "episodes": eps,
    }
    return save_storyboard(sb)


def append_episode_via_muse(
    api_base: str,
    headers: dict,
    sb_id: str,
    instruction: str = "",
    timeout: int = 120,
) -> tuple[dict, dict]:
    """Minta Muse AI membuat 1 episode lanjutan berdasarkan storyboard yang sudah ada."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")
    eps = list(sb.get("episodes") or [])
    next_num = (max((e.get("num", 0) for e in eps), default=0)) + 1
    history_lines = "\n".join(
        f"- Ep {e['num']} ({e.get('title', '')}): {e.get('summary') or e.get('prompt', '')[:140]}"
        for e in eps[-6:]
    )
    sys_prompt = (
        "Kamu adalah penulis skenario serial video AI. "
        "Buat 1 episode lanjutan yang nyambung dengan cerita sebelumnya. "
        "Balas HANYA JSON valid dengan format:\n"
        '{"title": "Judul Ep Baru", "prompt": "Deskripsi adegan visual, aksi, kamera, dan suara/dialog", "summary": "Ringkasan 1 kalimat"}'
    )
    user_msg = (
        f"Serial: {sb.get('title')}\n"
        f"Gaya: {sb.get('style')}\n"
        f"Karakter: {sb.get('characters')}\n"
        f"Episode sebelumnya:\n{history_lines}\n\n"
        f"Buatlah Episode {next_num} (durasi {sb.get('duration', 10)} detik, rasio {sb.get('aspect_ratio', '16:9')})."
        + (f"\nArahan tambahan pengguna: {instruction.strip()}" if instruction.strip() else "")
    )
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
    if r.status_code >= 400:
        raise RuntimeError(f"Gagal membuat episode lanjutan ({r.status_code}): {r.text[:300]}")
    reply = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    parsed = _extract_json_block(reply)
    if parsed and parsed.get("prompt"):
        new_ep = {
            "num": next_num,
            "title": str(parsed.get("title") or f"Episode {next_num}").strip()[:80],
            "prompt": str(parsed["prompt"]).strip(),
            "summary": str(parsed.get("summary") or str(parsed["prompt"])[:140]).strip(),
            "status": "pending",
            "task_id": "",
            "media_filename": "",
        }
    else:
        clean = (instruction or reply).strip()
        new_ep = {
            "num": next_num,
            "title": f"Episode {next_num}",
            "prompt": clean,
            "summary": clean[:140],
            "status": "pending",
            "task_id": "",
            "media_filename": "",
        }
    eps.append(new_ep)
    sb["episodes"] = eps
    return save_storyboard(sb), new_ep


def _file_to_data_url(path: str, mime: str) -> str:
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _extract_last_frame_data_url(video_path: str) -> str | None:
    if not os.path.isfile(video_path) or not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="sb_frame_")
    out_jpg = os.path.join(tmp_dir, "last.jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-sseof", "-0.25", "-i", video_path, "-frames:v", "1", "-q:v", "2", out_jpg],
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


def _video_to_ref_data_url(video_path: str) -> str | None:
    if not os.path.isfile(video_path):
        return None
    if os.path.getsize(video_path) <= MAX_REF_VIDEO_BYTES:
        return _file_to_data_url(video_path, "video/mp4")
    if not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="sb_vidref_")
    out_mp4 = os.path.join(tmp_dir, "ref.mp4")
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-sseof", "-12", "-i", video_path,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                "-c:a", "aac", "-b:a", "96k", out_mp4,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=False,
        )
        if os.path.isfile(out_mp4) and 0 < os.path.getsize(out_mp4) <= MAX_REF_VIDEO_BYTES:
            return _file_to_data_url(out_mp4, "video/mp4")
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


def build_episode_payload(sb: dict, ep_num: int, transition_override: str | None = None) -> dict:
    """Bangun payload /v1/videos untuk sebuah episode dari storyboard."""
    episodes = sb.get("episodes") or []
    ep = next((e for e in episodes if e.get("num") == ep_num), None)
    if not ep:
        raise ValueError(f"Episode {ep_num} tidak ditemukan.")

    prev_ep = next((e for e in episodes if e.get("num") == ep_num - 1), None)
    trans = transition_override or sb.get("transition") or "new"

    ctx_parts = [f"Serial: {sb.get('title')} (Episode {ep_num}/{len(episodes)}: {ep.get('title')})"]
    if sb.get("style"):
        ctx_parts.append(f"Gaya visual tetap: {sb['style']}")
    if sb.get("characters"):
        ctx_parts.append(f"Karakter tetap: {sb['characters']}")
    if prev_ep and prev_ep.get("summary"):
        ctx_parts.append(f"Konteks episode sebelumnya (Ep {prev_ep['num']}): {prev_ep['summary']}")

    ref_imgs: list[str] = []
    for rp in sb.get("ref_images") or []:
        if os.path.isfile(rp):
            ext = os.path.splitext(rp)[1].lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            ref_imgs.append(_file_to_data_url(rp, mime))

    payload: dict = {
        "model": "muse-video-2.0",
        "duration": int(sb.get("duration") or 10),
        "aspect_ratio": sb.get("aspect_ratio") or "16:9",
    }

    prev_file = os.path.join(CFG.media_dir, prev_ep.get("media_filename") or "") if prev_ep and prev_ep.get("media_filename") else ""
    if trans == "extend" and prev_file and os.path.isfile(prev_file):
        v_ref = _video_to_ref_data_url(prev_file)
        if v_ref:
            payload["videos"] = [v_ref]
            payload["video_mode"] = "extend"
            if ref_imgs:
                payload["images"] = ref_imgs[:3]
                ctx_parts.append("Pertahankan penampilan tokoh sesuai @Image1 dan lanjutkan mulus dari akhir @Video1")
            else:
                ctx_parts.append("Lanjutkan adegan secara mulus dari detik terakhir @Video1")
    elif trans == "lastframe" and prev_file and os.path.isfile(prev_file):
        frame_url = _extract_last_frame_data_url(prev_file)
        imgs = ([frame_url] if frame_url else []) + ref_imgs
        if imgs:
            payload["images"] = imgs[:4]
            if ref_imgs:
                ctx_parts.append("Gunakan @Image1 sebagai frame awal dan pertahankan identitas karakter dari gambar referensi")
    elif ref_imgs:
        payload["images"] = ref_imgs[:4]
        ctx_parts.append("Pertahankan konsistensi karakter & visual sesuai @Image1")

    ctx_parts.append(f"Adegan Episode {ep_num}: {ep['prompt']}")
    payload["prompt"] = ". ".join(ctx_parts)
    return payload


def merge_episodes_ffmpeg(sb_id: str) -> tuple[str, int]:
    """Gabungkan semua episode yang sudah selesai menjadi 1 file MP4 utuh."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg tidak ditemukan di sistem.")

    files: list[str] = []
    for ep in sorted(sb.get("episodes") or [], key=lambda x: x.get("num", 0)):
        fn = ep.get("media_filename") or ""
        p = os.path.join(CFG.media_dir, fn) if fn else ""
        if p and os.path.isfile(p):
            files.append(p)
    if len(files) < 2:
        raise ValueError("Minimal perlu 2 episode yang sudah selesai dirender untuk digabungkan.")

    ensure_dirs()
    out_path = os.path.join(SB_MERGED_DIR, f"{sb_id}_full.mp4")
    tmp_dir = tempfile.mkdtemp(prefix="sb_merge_")
    list_file = os.path.join(tmp_dir, "list.txt")
    try:
        with open(list_file, "w", encoding="utf-8") as f:
            for p in files:
                esc = p.replace("'", "'\\''")
                f.write(f"file '{esc}'\n")
        # Coba stream-copy cepat dulu; jika codec/resolusi beda, re-encode seragam
        r = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", "-movflags", "+faststart", out_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )
        if r.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
            inputs = []
            for p in files:
                inputs.extend(["-i", p])
            filter_in = "".join(f"[{i}:v:0][{i}:a:0]" for i in range(len(files)))
            r2 = subprocess.run(
                [
                    "ffmpeg", "-y", *inputs,
                    "-filter_complex", f"{filter_in}concat=n={len(files)}:v=1:a=1[v][a]",
                    "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                    out_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                check=False,
            )
            if r2.returncode != 0 or not os.path.isfile(out_path):
                # Fallback tanpa audio (jika salah satu klip tidak punya track audio)
                v_in = "".join(f"[{i}:v:0]" for i in range(len(files)))
                r3 = subprocess.run(
                    [
                        "ffmpeg", "-y", *inputs,
                        "-filter_complex", f"{v_in}concat=n={len(files)}:v=1:a=0[v]",
                        "-map", "[v]",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-movflags", "+faststart",
                        out_path,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=300,
                    check=True,
                )
        return out_path, len(files)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
