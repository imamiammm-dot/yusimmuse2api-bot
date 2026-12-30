#!/usr/bin/env python3
"""Manajer Storyboard & Serial untuk muse2api + Bot Telegram.

Menyimpan storyboard permanen di data/storyboards/<id>.json,
foto referensi karakter/latar di data/storyboards/assets/,
dan hasil penggabungan video episode di data/storyboards/merged/.
"""
from __future__ import annotations

import base64
import json
import logging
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

log = logging.getLogger("storyboard")

VIDEO_VISUAL_STYLES: list[tuple[str, str, str, str]] = [
    ("", "Auto (Bebas)", "", ""),
    (
        "2d",
        "2D Animasi",
        "2D flat hand-drawn cel animation movie, fluid animated 2D cartoon characters in full continuous motion",
        "STRICT VISUAL STYLE: Pure 2D flat hand-drawn cel animation video with fluid frame-by-frame character & lip motion, clean 2D line art and flat 2D shading. "
        "Gaya wajib film animasi 2D datar murni yang bergerak hidup. "
        "DO NOT render as 3D, NO 3D CGI, NO Pixar/Unreal 3D modeling, NO static illustrations, NO comic panels, NO Ken Burns zoom/pan slideshow, NO burned-in subtitle boxes.",
    ),
    (
        "anime",
        "Anime 2D",
        "Japanese 2D anime cel animation, hand-drawn 2D linework",
        "STRICT VISUAL STYLE: Classic Japanese 2D anime cel animation (hand-drawn 2D characters and painted 2D backgrounds). "
        "Gaya wajib Anime Jepang 2D datar. Strictly 2D, DO NOT use 3D CGI, 3D modeling, or photorealistic live-action.",
    ),
    (
        "3d",
        "3D CGI",
        "3D CGI animation, Pixar/Unreal Engine style 3D render",
        "STRICT VISUAL STYLE: High-end 3D CGI animation with sculpted 3D characters, volumetric lighting, and rich 3D depth.",
    ),
    (
        "real",
        "Realistis",
        "photorealistic live-action cinema footage, real camera",
        "STRICT VISUAL STYLE: Photorealistic live-action video shot on a real cinema camera, natural textures and realistic lighting. "
        "NOT animation, NOT 3D CGI, NOT cartoon.",
    ),
    (
        "clay",
        "Stop-Motion",
        "tactile claymation stop-motion puppet animation",
        "STRICT VISUAL STYLE: Handcrafted claymation / stop-motion puppet animation with miniature physical sets and subtle clay texture.",
    ),
    (
        "pixel",
        "Pixel 2D",
        "retro 2D pixel art sprite animation, flat 16-bit 2D",
        "STRICT VISUAL STYLE: Crisp retro 16-bit 2D pixel art animation on a flat 2D plane. "
        "DO NOT use 3D CGI or smooth 3D rendering.",
    ),
    (
        "comic",
        "Komik 2D",
        "animated 2D comic graphic novel film with fluid character motion",
        "STRICT VISUAL STYLE: Fluid animated 2D comic book / graphic novel movie with bold ink outlines, flat 2D/watercolor shading, and continuous character movement. "
        "Strictly 2D animated video, NOT 3D CGI, NOT static comic panels or zoom slideshow.",
    ),
]
_VIDEO_STYLE_MAP: dict[str, tuple[str, str, str]] = {
    k: (label, prefix, directive) for k, label, prefix, directive in VIDEO_VISUAL_STYLES
}

VOICE_GENDERS: list[tuple[str, str]] = [
    ("", "Bebas (Auto)"),
    ("Laki-laki", "👨 Laki-laki"),
    ("Perempuan", "👩 Perempuan"),
]

VOICE_AGES: list[tuple[str, str]] = [
    ("", "Bebas (Auto)"),
    ("Anak-anak (5-11 tahun)", "Anak-anak"),
    ("Remaja (12-18 tahun)", "Remaja"),
    ("Dewasa muda (19-30 tahun)", "Dewasa Muda"),
    ("Dewasa matang (31-50 tahun)", "Dewasa Matang"),
    ("Orang tua / lansia (55+ tahun)", "Lansia / Tua"),
]

VOICE_ACCENTS: list[tuple[str, str]] = [
    ("", "Bebas (Auto)"),
    ("Indonesia baku / netral", "ID Netral"),
    ("Indonesia santai / Jakarta", "Jakarta / Gaul"),
    ("Logat Jawa", "Logat Jawa"),
    ("Logat Sunda", "Logat Sunda"),
    ("Logat Betawi", "Logat Betawi"),
    ("Logat Melayu", "Logat Melayu"),
    ("Logat Sumatera / Medan / Minang", "Sumatera / Medan"),
    ("Logat Indonesia Timur (Ambon / Papua / NTT)", "Timur / Ambon"),
    ("Logat Bali", "Logat Bali"),
    ("Aksen Inggris Amerika (US)", "Inggris US"),
    ("Aksen Inggris British (UK)", "Inggris UK"),
    ("Aksen Jepang", "Aksen Jepang"),
]


def format_voice_spec(gender: str = "", age: str = "", accent: str = "") -> str:
    """Bangun deskripsi suara (gender, usia, logat) yang ringkas dan konsisten."""
    parts = []
    if str(gender or "").strip():
        parts.append(f"suara {str(gender).strip()}")
    if str(age or "").strip():
        parts.append(f"usia {str(age).strip()}")
    if str(accent or "").strip():
        parts.append(f"logat/aksen {str(accent).strip()}")
    return ", ".join(parts)


def detect_visual_style_key(text: str) -> str:
    """Deteksi kunci gaya visual (2d/anime/pixel/clay/comic/3d/real) dari teks prompt/gaya."""
    low = (text or "").lower()
    if not low.strip():
        return ""
    if re.search(r"\b2d\b|animasi\s*2d|kartun|cartoon|flat\s*colors?|flat\s*2d|cel[\s-]*animation|hand[\s-]*drawn", low):
        return "2d"
    if re.search(r"\banime\b|manga", low):
        return "anime"
    if re.search(r"\bpixel(?:\s*art)?\b", low):
        return "pixel"
    if re.search(r"\bclay(?:mation)?\b|stop[\s-]*motion", low):
        return "clay"
    if re.search(r"\bkomik\b|\bcomic\b|sketsa", low):
        return "comic"
    if re.search(r"\b3d\b|pixar|unreal|\bcgi\b", low):
        return "3d"
    if re.search(r"live[\s-]*action|photorealistic|\brealistic\b|\brealistis\b", low):
        return "real"
    return ""


def resolve_visual_style(style_key: str, prompt: str, style_hint: str = "") -> tuple[str, str, str]:
    """Kembalikan (label, prompt_dengan_gaya, extra_directive). Deteksi otomatis bila Auto."""
    key = (style_key or "").strip().lower()
    if not key:
        key = detect_visual_style_key(f"{style_hint} {prompt}")
    label, prefix, directive = _VIDEO_STYLE_MAP.get(key, ("Auto (Bebas)", "", ""))
    if prefix:
        styled_prompt = f"[{prefix}] {prompt}"
    else:
        styled_prompt = prompt
    return label, styled_prompt, directive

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


_EP_HEADER_RE = re.compile(
    r"^(?:[*_#`>\-]*\s*)?(?:episode|ep)\s*#?(\d+)\s*(?:[:.\-—–]\s*(.*))?$",
    re.I,
)
_STYLE_CUE_RE = re.compile(
    r"\b(?:2d|3d|cartoon|kartun|anime|manga|flat\s*colors?|cel[\s-]*animation|pixel\s*art|"
    r"claymation|stop[\s-]*motion|comic|komik|watercolor|illustration|ilustrasi|"
    r"photorealistic|realistis|live[\s-]*action|cinematic|sinematik)\b",
    re.I,
)


def _extract_format_hints(line: str) -> tuple[str, int | None, str]:
    """Ekstrak petunjuk rasio (9:16/16:9/1:1) & durasi (detik) dari baris metadata jika ada."""
    ar = ""
    m_ar = re.search(r"\b(9:16|16:9|1:1|4:3|3:4)\b", line)
    if m_ar:
        ar = m_ar.group(1)
    dur: int | None = None
    for m_dur in re.finditer(r"(?<![:\d])\b(\d{1,2})\s*(?:seconds?|secs?|detik|dtk|s)\b", line, re.I):
        val = int(m_dur.group(1))
        if 4 <= val <= 30:
            dur = val
            break
    cleaned = re.sub(r",?\s*\b(?:9:16|16:9|1:1|4:3|3:4)\b", "", line)
    cleaned = re.sub(r",?\s*\b\d{1,2}\s*(?:seconds?|secs?|detik|dtk)\b\.?", "", cleaned, flags=re.I)
    cleaned = re.sub(r"[\s,;.\-]+$", "", cleaned).strip()
    return ar, dur, cleaned


def _parse_manual_blocks(lines: list[str], fallback_title: str = "") -> dict | None:
    """Parse skrip terstruktur berformat blok `EPISODE 1: ...` dengan beberapa baris per episode."""
    hdr_indices = [i for i, ln in enumerate(lines) if _EP_HEADER_RE.match(ln)]
    if not hdr_indices:
        return None
    # Jika tiap header hanya 1 baris tanpa isi di bawahnya (mis. "Ep 1: kucing lari"), biarkan parser baris
    has_multiline_body = False
    for pos, idx in enumerate(hdr_indices):
        nxt = hdr_indices[pos + 1] if pos + 1 < len(hdr_indices) else len(lines)
        if nxt - idx > 1:
            has_multiline_body = True
            break
    if not has_multiline_body:
        return None

    title = (fallback_title or "").strip()
    meta_style = ""
    meta_chars: list[str] = []
    seen_chars: set[str] = set()
    detected_ar = ""
    detected_dur: int | None = None

    pre_lines = lines[: hdr_indices[0]]
    in_pre_chars = False
    for ln in pre_lines:
        low = ln.lower()
        if re.match(r"^(?:judul|title|serial)\s*:", low):
            title = ln.split(":", 1)[1].strip()
            in_pre_chars = False
        elif re.match(r"^(?:gaya|style|visual\s*style)\s*:", low):
            meta_style = ln.split(":", 1)[1].strip()
            in_pre_chars = False
        elif re.match(r"^(?:karakter|characters?)\s*:", low):
            val = ln.split(":", 1)[1].strip()
            if val and val.lower() not in seen_chars:
                seen_chars.add(val.lower())
                meta_chars.append(val)
            in_pre_chars = True
        elif in_pre_chars and (ln.startswith("-") or ":" in ln):
            if ln.lower() not in seen_chars:
                seen_chars.add(ln.lower())
                meta_chars.append(ln)
        elif not title:
            title = ln.strip()
            in_pre_chars = False

    episodes: list[dict] = []
    for pos, idx in enumerate(hdr_indices):
        nxt = hdr_indices[pos + 1] if pos + 1 < len(hdr_indices) else len(lines)
        hm = _EP_HEADER_RE.match(lines[idx])
        ep_title_raw = (hm.group(2) or "").strip(" *_-`") if hm else ""
        body_lines = lines[idx + 1 : nxt]

        prompt_parts: list[str] = []
        in_chars = False
        for bi, ln in enumerate(body_lines):
            low = ln.lower()
            if re.match(r"^(?:karakter|characters?)\s*:?$", low):
                in_chars = True
                continue
            if re.match(r"^(?:karakter|characters?)\s*:", low):
                val = ln.split(":", 1)[1].strip()
                if val and val.lower() not in seen_chars:
                    seen_chars.add(val.lower())
                    meta_chars.append(val)
                in_chars = True
                continue
            if in_chars:
                if ln.startswith("-") or ln.startswith("•"):
                    if ln.lower() not in seen_chars:
                        seen_chars.add(ln.lower())
                        meta_chars.append(ln)
                    continue
                in_chars = False
            if re.match(r"^(?:gaya|style|visual\s*style)\s*:", low):
                st_val = ln.split(":", 1)[1].strip()
                ar, dur, clean_st = _extract_format_hints(st_val)
                if ar and not detected_ar:
                    detected_ar = ar
                if dur and not detected_dur:
                    detected_dur = dur
                if clean_st and not meta_style:
                    meta_style = clean_st
                continue
            if (
                bi <= 1
                and _STYLE_CUE_RE.search(ln)
                and not re.match(r"^(?:shot|scene|adegan|dialogue|dialog|narrator)\b", low)
                and len(ln) <= 180
            ):
                ar, dur, clean_st = _extract_format_hints(ln)
                if ar and not detected_ar:
                    detected_ar = ar
                if dur and not detected_dur:
                    detected_dur = dur
                if clean_st and not meta_style:
                    meta_style = clean_st
                continue
            prompt_parts.append(ln)

        prompt_text = "\n".join(prompt_parts).strip()
        if not prompt_text and ep_title_raw:
            prompt_text = ep_title_raw
        if not prompt_text:
            continue
        num = len(episodes) + 1
        ep_title = ep_title_raw or f"Episode {num}"
        summary_src = next((p for p in prompt_parts if re.match(r"^(?:shot|scene|adegan)\s*1\b", p, re.I)), prompt_text)
        episodes.append(
            {
                "num": num,
                "title": ep_title[:80],
                "prompt": prompt_text,
                "summary": f"{ep_title}: {summary_src}"[:160],
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )

    if not episodes:
        return None
    if not title:
        title = episodes[0]["title"] or "Serial Tanpa Judul"
    return {
        "title": title,
        "style": meta_style,
        "characters": "\n".join(meta_chars),
        "aspect_ratio": detected_ar,
        "duration": detected_dur,
        "episodes": episodes,
    }


def create_manual_storyboard(
    title: str,
    episodes_text: str,
    duration: int = 10,
    aspect_ratio: str = "16:9",
    style: str = "",
    characters: str = "",
    transition: str = "new",
    owner_id: int | None = None,
    visual_style: str = "",
) -> dict:
    """Buat storyboard dari teks episode tulisan pengguna (mendukung per baris maupun blok multi-baris EPISODE N)."""
    raw_lines = [ln.strip() for ln in (episodes_text or "").splitlines() if ln.strip()]
    structured = _parse_manual_blocks(raw_lines, fallback_title=title)

    final_title = (title or "").strip()
    final_style = (style or "").strip()
    final_chars = (characters or "").strip()
    final_ar = aspect_ratio or "16:9"
    final_dur = max(4, min(30, int(duration or 10)))
    eps: list[dict] = []

    if structured:
        if not final_title or _EP_HEADER_RE.match(final_title):
            final_title = structured["title"]
        if not final_style and structured["style"]:
            final_style = structured["style"]
        if not final_chars and structured["characters"]:
            final_chars = structured["characters"]
        if structured["aspect_ratio"]:
            final_ar = structured["aspect_ratio"]
        if structured["duration"]:
            final_dur = structured["duration"]
        eps = structured["episodes"]
    else:
        meta_chars: list[str] = []
        body_lines: list[str] = []
        for idx, ln in enumerate(raw_lines):
            low = ln.lower()
            if re.match(r"^(?:judul|title|serial)\s*:", low):
                if not final_title:
                    final_title = ln.split(":", 1)[1].strip()
                continue
            if re.match(r"^(?:gaya|style|visual\s*style)\s*:", low):
                if not final_style:
                    final_style = ln.split(":", 1)[1].strip()
                continue
            if re.match(r"^(?:karakter|characters?)\s*:", low):
                val = ln.split(":", 1)[1].strip()
                if val:
                    meta_chars.append(val)
                continue
            if idx == 0 and not final_title and len(raw_lines) > 1 and not re.match(r"^(?:ep(?:isode)?\s*\d+|\d+[.)\-:])", ln, re.I):
                final_title = ln
                continue
            body_lines.append(ln)

        if not final_chars and meta_chars:
            final_chars = "\n".join(meta_chars)
        for ln in body_lines:
            cleaned = re.sub(r"^(?:ep(?:isode)?\s*\d+\s*[:.\-—–]|^\d+[.)\-:])\s*", "", ln, flags=re.I).strip()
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

    resolved_vstyle = (visual_style or "").strip().lower() or detect_visual_style_key(
        f"{final_style}\n" + "\n".join(e["prompt"][:250] for e in eps[:3])
    )
    if not final_style and resolved_vstyle in _VIDEO_STYLE_MAP:
        final_style = _VIDEO_STYLE_MAP[resolved_vstyle][1]

    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": (final_title or "Serial Tanpa Judul").strip()[:80],
        "style": final_style,
        "visual_style": resolved_vstyle,
        "characters": final_chars,
        "aspect_ratio": final_ar,
        "duration": final_dur,
        "transition": transition if transition in ("new", "lastframe", "extend") else "new",
        "ref_images": [],
        "episodes": eps,
    }
    return save_storyboard(sb)


def _repair_loose_json(text: str) -> str:
    """Perbaiki kutip ganda tak ter-escape di dalam string JSON (mis. dialog dalam prompt)."""
    out: list[str] = []
    n = len(text)
    in_str = False
    escaped = False
    i = 0
    while i < n:
        ch = text[i]
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
        else:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                pass
            elif ch == '"':
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                nxt = text[j] if j < n else ""
                is_closing = False
                if nxt in (":", "}", "]", ""):
                    is_closing = True
                elif nxt == ",":
                    k = j + 1
                    while k < n and text[k] in " \t\r\n":
                        k += 1
                    after_comma = text[k] if k < n else ""
                    if after_comma in ('"', "{", "[", "}", "]", ""):
                        is_closing = True
                if is_closing:
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
            else:
                out.append(ch)
        i += 1
    return "".join(out)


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
    for candidate in (text, re.sub(r",\s*([}\]])", r"\1", text), _repair_loose_json(text)):
        try:
            obj = json.loads(candidate, strict=False)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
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
    visual_style: str = "",
    video_style: str = "",
    genre: str = "",
    style_custom: str = "",
    voice_gender: str = "",
    voice_age: str = "",
    voice_accent: str = "",
) -> dict:
    """Minta Muse AI menyusun storyboard serial terstruktur dalam bahasa Indonesia."""
    num_episodes = max(2, min(12, int(num_episodes or 4)))
    duration = max(4, min(30, int(duration or 10)))
    if video_style.strip():
        # Pilihan jenis video eksplisit menggantikan preset lama agar tidak bentrok (mis. 3D vs Realistis).
        resolved_vstyle = detect_visual_style_key(f"{video_style} {style_custom}")
    else:
        resolved_vstyle = (visual_style or "").strip().lower() or detect_visual_style_key(
            f"{style_custom} {premise}"
        )
    style_hint = _VIDEO_STYLE_MAP.get(resolved_vstyle, ("", "", ""))[1]
    arahan = []
    if video_style.strip():
        arahan.append(
            f"Gaya/jenis video WAJIB: {video_style.strip()}. Seluruh episode, "
            "prompt visual, pencahayaan, dan gerakan kamera harus konsisten "
            "dengan gaya ini, dan field \"style\" harus menyebutkannya."
        )
    if "story telling" in video_style.strip().lower():
        arahan.append(
            "Format STORY TELLING NARASI WAJIB: cerita disampaikan suara pencerita "
            "(voiceover narator) yang sama di semua episode, visual hanya mengilustrasikan "
            "isi narasi. Tiap episode WAJIB punya field \"dialog\" berisi teks narasi "
            "pencerita yang diucapkan persis (cukup untuk durasi klip, kira-kira "
            "2-3 kata per detik), dan prompt visualnya menggambarkan adegan ilustrasi "
            "narasi itu TANPA dialog tokoh dan tanpa lip-sync. Episode pertama dibuka "
            "hook yang menarik, episode terakhir ditutup kesimpulan/pesan cerita. "
            "Field \"characters\" juga mendeskripsikan suara narator (mis. suara pria/"
            "wanita dewasa, hangat, jelas) agar konsisten. Jenis visual ilustrasi "
            "mengikuti pilihan pengguna pada gaya video (mis. visual Animasi 3D, "
            "Kartun 2D, Anime, Realistis sinematik) dan WAJIB konsisten di semua "
            "episode; jangan diganti realistis bila pengguna memilih selain itu."
        )
    if genre.strip():
        arahan.append(f"Genre cerita WAJIB: {genre.strip()}, sesuaikan alur, dialog, dan suasana dengannya.")
    if style_custom.strip():
        arahan.append(f"Arahan gaya tambahan dari pengguna: {style_custom.strip()}")
    voice_spec = format_voice_spec(voice_gender, voice_age, voice_accent)
    if voice_spec:
        arahan.append(
            f"Karakter suara narator/tokoh utama WAJIB konsisten di semua episode: {voice_spec}. "
            "Jelaskan detail suara ini di field \"characters\" dan pastikan dialog/narasi sesuai gaya bicaranya."
        )
    arahan_txt = ("\n\nArahan pengguna:\n- " + "\n- ".join(arahan)) if arahan else ""

    sys_prompt = (
        "Kamu adalah penulis skenario dan sutradara serial video AI. "
        "Buatlah storyboard serial video yang alurnya runtut, sinematik, dan konsisten karakternya. "
        + (f"WAJIB ikuti gaya visual berikut di seluruh episode: {style_hint}. " if style_hint else "")
        + "PENTING: Gunakan tanda kutip tunggal (') untuk dialog di dalam nilai JSON (jangan gunakan tanda kutip ganda \"). "
        + "Balas HANYA dalam format JSON valid tanpa penjelasan tambahan dengan struktur:\n"
        "{\n"
        '  "title": "Judul Serial Singkat",\n'
        '  "style": "Gaya visual tetap (pencahayaan, kamera, tone warna, gaya animasi/realistis)",\n'
        '  "characters": "Deskripsi fisik & pakaian tokoh utama agar konsisten di semua episode",\n'
        '  "episodes": [\n'
        '    {"num": 1, "title": "Judul Ep 1", "prompt": "Deskripsi adegan visual, aksi, kamera, dan suara/dialog untuk durasi klip", "dialog": "Narasi/dialog yang diucapkan di episode ini (opsional)", "summary": "Ringkasan 1 kalimat kejadian di Ep 1"}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"Buatkan storyboard serial video {num_episodes} episode (bahasa utama Indonesia, atau sesuaikan dengan bahasa input jika pengguna menulis dalam bahasa Inggris/lainnya) "
        f"(masing-masing berdurasi {duration} detik, rasio {aspect_ratio}) dari ide berikut:\n\n{premise.strip()}{arahan_txt}"
    )
    reply = _chat_reply(
        api_base, headers, sys_prompt, user_msg, timeout, label="menyusun storyboard"
    )
    parsed = _extract_json_block(reply)
    chosen_style = ", ".join(s for s in (video_style.strip(), style_custom.strip()) if s) or style_hint
    if not parsed or not parsed.get("episodes"):
        # Fallback jika model tidak mengembalikan JSON murni
        sb_fb = create_manual_storyboard(
            title=premise.strip()[:50],
            episodes_text=reply,
            duration=duration,
            aspect_ratio=aspect_ratio,
            style=chosen_style,
            owner_id=owner_id,
            visual_style=resolved_vstyle,
        )
        sb_fb["video_style"] = video_style.strip()
        sb_fb["genre"] = genre.strip()
        sb_fb["voice_gender"] = voice_gender.strip()
        sb_fb["voice_age"] = voice_age.strip()
        sb_fb["voice_accent"] = voice_accent.strip()
        return save_storyboard(sb_fb)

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
                "dialog": str(item.get("dialog") or "").strip(),
                "summary": str(item.get("summary") or p[:140]).strip(),
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise RuntimeError("Muse AI tidak mengembalikan daftar episode yang valid.")

    # Gaya pilihan pengguna tidak ditimpa style usulan AI yang bisa bertentangan (mis. 3D CGI vs realistis).
    final_style = chosen_style or str(parsed.get("style") or style_hint or "Sinematik, detail tinggi").strip()
    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": str(parsed.get("title") or premise[:50]).strip()[:80],
        "style": final_style,
        "visual_style": resolved_vstyle or detect_visual_style_key(final_style),
        "video_style": video_style.strip(),
        "genre": genre.strip(),
        "voice_gender": voice_gender.strip(),
        "voice_age": voice_age.strip(),
        "voice_accent": voice_accent.strip(),
        "characters": str(parsed.get("characters") or "").strip(),
        "aspect_ratio": aspect_ratio or "16:9",
        "duration": duration,
        "transition": "new",
        "ref_images": [],
        "episodes": eps,
    }
    return save_storyboard(sb)


MAX_TXT_EPISODES = 30
MAX_TXT_ANALYZE_CHARS = 60000


def _chat_reply(
    api_base: str,
    headers: dict,
    sys_prompt: str,
    user_msg: str,
    timeout: int,
    label: str = "menganalisa file TXT",
) -> str:
    """Chat ke muse2api dengan retry: timeout token pertama / 5xx dari muse.ai sering sembuh di percobaan berikutnya."""
    last_err = ""
    for attempt in range(3):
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
        except requests.RequestException as exc:
            last_err = str(exc)
            log.warning(
                "chat storyboard gagal (%s), percobaan %d/3: %s",
                label,
                attempt + 1,
                last_err[:160],
            )
            if attempt < 2:
                time.sleep(3)
            continue
        if r.status_code < 400:
            return (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
        last_err = f"({r.status_code}): {r.text[:300]}"
        log.warning(
            "chat storyboard gagal (%s), percobaan %d/3: %s",
            label,
            attempt + 1,
            last_err[:200],
        )
        if r.status_code < 500:
            break
        if attempt < 2:
            time.sleep(3)
    raise RuntimeError(f"Gagal {label} {last_err}")


def analyze_txt_storyboard(
    api_base: str,
    headers: dict,
    text: str,
    title_hint: str = "",
    duration: int | None = None,
    aspect_ratio: str = "",
    transition: str = "",
    timeout: int = 240,
    owner_id: int | None = None,
    visual_style: str = "",
    video_style: str = "",
    genre: str = "",
    voice_gender: str = "",
    voice_age: str = "",
    voice_accent: str = "",
) -> dict:
    """Analisa isi file TXT storyboard bebas menjadi proyek siap render.

    Durasi, rasio, dan transisi diambil dari isi TXT (AI mengekstraknya);
    argumen duration/aspect_ratio/transition hanya fallback bila TXT tidak menyebutkannya.
    """
    fallback_duration = max(4, min(30, int(duration or 10)))
    source_text = (text or "").strip()
    truncated = len(source_text) > MAX_TXT_ANALYZE_CHARS
    analyze_text = source_text[:MAX_TXT_ANALYZE_CHARS]
    if video_style.strip():
        resolved_vstyle = detect_visual_style_key(video_style)
    else:
        resolved_vstyle = (visual_style or "").strip().lower() or detect_visual_style_key(
            analyze_text[:1000]
        )
    style_hint = _VIDEO_STYLE_MAP.get(resolved_vstyle, ("", "", ""))[1]

    voice_spec = format_voice_spec(voice_gender, voice_age, voice_accent)
    sys_prompt = (
        "Kamu adalah analis naskah, penulis skenario, dan sutradara serial video AI. "
        "Pengguna mengunggah file TXT berisi storyboard/naskah dalam format bebas "
        "(bisa daftar scene, naskah dialog, sinopsis, atau campuran). "
        "Tugasmu: ANALISA isi teks itu lalu SUSUN ULANG menjadi storyboard serial "
        "video yang runtut dan siap dirender per episode. "
        "Pertahankan alur, tokoh, dialog penting, dan gaya yang disebut di teks asli; "
        "jangan mengarang alur baru yang menyimpang. Bila teks sudah membagi scene/episode, "
        "ikuti pembagian itu; bila belum, bagi menjadi episode/scene yang masuk akal. "
        f"Maksimal {MAX_TXT_EPISODES} episode. Durasi tiap episode, rasio video, "
        "dan transisi antar episode IKUTI yang tertulis di teks asli bila ada "
        "(mis. durasi 30 detik, rasio 9:16, transisi frame terakhir/lanjutkan video); "
        "bila teks tidak menyebutkannya, pakai durasi "
        f"{fallback_duration} detik, rasio {aspect_ratio or '16:9'}, transisi adegan baru. "
        + (f"WAJIB pertahankan gaya visual berikut: {style_hint}. " if style_hint else "")
        + (f"Gaya/jenis video: {video_style.strip()}. " if video_style.strip() else "")
        + (f"Genre cerita: {genre.strip()}. " if genre.strip() else "")
        + (f"Karakter suara narator/tokoh utama WAJIB konsisten: {voice_spec}. " if voice_spec else "")
        + "Prompt visual tiap episode harus detail dan siap render: lokasi, aksi, "
        "ekspresi, gerakan kamera, pencahayaan, dan konsistensi penampilan tokoh. "
        "Gunakan Bahasa Indonesia sebagai bahasa utama, kecuali teks asli berbahasa lain. "
        "Balas HANYA JSON valid tanpa penjelasan tambahan dengan struktur:\n"
        "{\n"
        '  "title": "Judul Serial Singkat",\n'
        '  "synopsis": "Sinopsis singkat 1-3 kalimat",\n'
        '  "style": "Gaya visual tetap (pencahayaan, kamera, tone warna, gaya animasi/realistis)",\n'
        '  "characters": "Deskripsi fisik & pakaian tokoh utama agar konsisten di semua episode",\n'
        '  "duration": 10,\n'
        '  "aspect_ratio": "16:9",\n'
        '  "transition": "new",\n'
        '  "episodes": [\n'
        '    {"num": 1, "title": "Judul Ep 1", "prompt": "Deskripsi adegan visual detail siap render", '
        '"dialog": "Dialog/narasi yang diucapkan di episode ini, kosongkan bila tidak ada", '
        '"summary": "Ringkasan 1 kalimat", "duration": 10}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        "Analisa dan susun storyboard dari file TXT berikut"
        + (f' (judul yang diinginkan pengguna: "{title_hint.strip()}")' if title_hint.strip() else "")
        + ":\n\n--- ISI FILE TXT ---\n" + analyze_text + "\n--- AKHIR FILE TXT ---"
    )
    reply = _chat_reply(api_base, headers, sys_prompt, user_msg, timeout)
    parsed = _extract_json_block(reply)
    if not parsed or not parsed.get("episodes"):
        log.warning("Analisa TXT: balasan AI bukan JSON storyboard: %r", reply[:500])
        repair_msg = (
            "Balasanmu sebelumnya tidak bisa diparsing sebagai JSON storyboard. "
            "Tulis ulang HANYA sebagai JSON valid persis struktur yang diminta "
            "(title, synopsis, style, characters, episodes berisi num/title/prompt/dialog/summary/duration), "
            "tanpa teks lain di luar JSON. Balasan sebelumnya:\n\n" + reply[:12000]
        )
        reply = _chat_reply(api_base, headers, sys_prompt, repair_msg, timeout)
        parsed = _extract_json_block(reply)
    if not parsed or not parsed.get("episodes"):
        raise RuntimeError(
            "AI tidak berhasil menyusun storyboard dari file TXT itu. "
            "Coba periksa isi file-nya lalu unggah lagi."
        )

    # Durasi/rasio/transisi dari isi TXT (hasil ekstraksi AI), fallback argumen/default bila tidak valid.
    try:
        txt_duration = max(4, min(30, int(parsed.get("duration") or fallback_duration)))
    except (TypeError, ValueError):
        txt_duration = fallback_duration
    txt_ratio = str(parsed.get("aspect_ratio") or "").strip()
    if txt_ratio not in ("16:9", "9:16", "1:1", "3:4", "4:3", "21:9"):
        txt_ratio = aspect_ratio if aspect_ratio in ("16:9", "9:16", "1:1", "3:4", "4:3", "21:9") else "16:9"
    txt_transition = str(parsed.get("transition") or "").strip().lower()
    if txt_transition not in ("new", "lastframe", "extend"):
        txt_transition = transition if transition in ("new", "lastframe", "extend") else "new"

    eps: list[dict] = []
    for item in parsed.get("episodes") or []:
        if len(eps) >= MAX_TXT_EPISODES:
            break
        if not isinstance(item, dict):
            continue
        p = str(item.get("prompt") or "").strip()
        if not p:
            continue
        try:
            ep_dur = max(4, min(30, int(item.get("duration") or txt_duration)))
        except (TypeError, ValueError):
            ep_dur = txt_duration
        num = len(eps) + 1
        eps.append(
            {
                "num": num,
                "title": str(item.get("title") or f"Episode {num}").strip()[:80],
                "prompt": p,
                "dialog": str(item.get("dialog") or "").strip(),
                "summary": str(item.get("summary") or p[:140]).strip(),
                "duration": ep_dur,
                "status": "pending",
                "task_id": "",
                "media_filename": "",
            }
        )
    if not eps:
        raise RuntimeError(
            "AI tidak menemukan episode yang bisa disusun dari file TXT itu. "
            "Coba periksa isi file-nya lalu unggah lagi."
        )

    final_style = str(parsed.get("style") or style_hint or "Sinematik, detail tinggi").strip()
    sb = {
        "id": _new_sb_id(),
        "owner_id": int(owner_id) if owner_id is not None else None,
        "title": (title_hint.strip() or str(parsed.get("title") or "Storyboard dari TXT")).strip()[:80],
        "synopsis": str(parsed.get("synopsis") or "").strip(),
        "style": final_style,
        "visual_style": resolved_vstyle or detect_visual_style_key(final_style),
        "video_style": video_style.strip(),
        "genre": genre.strip(),
        "voice_gender": voice_gender.strip(),
        "voice_age": voice_age.strip(),
        "voice_accent": voice_accent.strip(),
        "characters": str(parsed.get("characters") or "").strip(),
        "aspect_ratio": txt_ratio,
        "duration": txt_duration,
        "transition": txt_transition,
        "ref_images": [],
        "episodes": eps,
        "source": "txt",
        "source_text": source_text[:MAX_TXT_ANALYZE_CHARS],
        "source_truncated": truncated,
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
    voice_spec = format_voice_spec(sb.get("voice_gender", ""), sb.get("voice_age", ""), sb.get("voice_accent", ""))
    user_msg = (
        f"Serial: {sb.get('title')}\n"
        f"Gaya: {sb.get('style')}\n"
        f"Karakter: {sb.get('characters')}\n"
        + (f"Karakter suara wajib: {voice_spec}\n" if voice_spec else "")
        + f"Episode sebelumnya:\n{history_lines}\n\n"
        f"Buatlah Episode {next_num} (durasi {sb.get('duration', 10)} detik, rasio {sb.get('aspect_ratio', '16:9')})."
        + (f"\nArahan tambahan pengguna: {instruction.strip()}" if instruction.strip() else "")
    )
    reply = _chat_reply(
        api_base, headers, sys_prompt, user_msg, timeout, label="membuat episode lanjutan"
    )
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


def _extract_frame_data_url(video_path: str, at_sec: float = 1.0) -> str | None:
    """Ambil satu frame video sebagai referensi karakter otomatis."""
    if not os.path.isfile(video_path) or not shutil.which("ffmpeg"):
        return None
    tmp_dir = tempfile.mkdtemp(prefix="sb_frame_")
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
                "-vf", "scale='min(720,iw)':-2",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
                "-maxrate", "2500k", "-bufsize", "5000k",
                "-c:a", "aac", "-b:a", "64k", out_mp4,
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
    if sb.get("video_style"):
        # Pilihan jenis video pengguna yang berkuasa; field style lama bisa berisi tag bertentangan.
        ctx_parts.append(f"Gaya/jenis video WAJIB: {sb['video_style']}")
    elif sb.get("style"):
        ctx_parts.append(f"Gaya visual tetap: {sb['style']}")
    if sb.get("characters"):
        ctx_parts.append(f"Karakter tetap: {sb['characters']}")
    if sb.get("genre"):
        ctx_parts.append(f"Genre: {sb['genre']}")
    if "story telling" in str(sb.get("video_style") or "").lower():
        ctx_parts.append(
            "Format story telling narasi: suara pencerita (voiceover narator) yang "
            "sama seperti episode sebelumnya mengucapkan teks narasi/dialog episode "
            "ini dengan jelas; visual mengilustrasikan narasi, tokoh tidak berdialog "
            "dan tidak lip-sync"
        )
    voice_spec = format_voice_spec(sb.get("voice_gender", ""), sb.get("voice_age", ""), sb.get("voice_accent", ""))
    if voice_spec:
        role_lbl = "suara pencerita/narator" if "story telling" in str(sb.get("video_style") or "").lower() else "suara pengisi dialog/narasi utama"
        ctx_parts.append(f"Karakteristik {role_lbl} WAJIB konsisten: {voice_spec}")
    prev_done = [
        e for e in episodes
        if e.get("num", 0) < ep_num and (e.get("summary") or e.get("prompt"))
    ]
    if prev_done:
        ringkasan = " | ".join(
            f"Ep {e['num']} {e.get('title') or ''}: {(e.get('summary') or e.get('prompt') or '')[:140]}"
            for e in prev_done[-3:]
        )
        ctx_parts.append(f"Ringkasan episode sebelumnya: {ringkasan}")
    if prev_ep and prev_ep.get("dialog"):
        ctx_parts.append(f"Dialog episode sebelumnya: {str(prev_ep['dialog'])[:140]}")

    ref_imgs: list[str] = []
    for rp in sb.get("ref_images") or []:
        if os.path.isfile(rp):
            ext = os.path.splitext(rp)[1].lower()
            mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
            ref_imgs.append(_file_to_data_url(rp, mime))

    payload: dict = {
        "model": "muse-video-2.0",
        "duration": max(4, min(30, int(ep.get("duration") or sb.get("duration") or 10))),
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
                ctx_parts.append(f"Pertahankan penampilan tokoh sesuai @Image1 dan lanjutkan mulus dari akhir @Video1. Durasi video BARU ini tepat {payload['duration']} detik penuh, tidak termasuk @Video1, jangan dipersingkat")
            else:
                ctx_parts.append(f"Lanjutkan adegan secara mulus dari detik terakhir @Video1. Durasi video BARU ini tepat {payload['duration']} detik penuh, tidak termasuk @Video1, jangan dipersingkat")
    elif trans == "lastframe" and prev_file and os.path.isfile(prev_file):
        frame_url = _extract_last_frame_data_url(prev_file)
        imgs = ([frame_url] if frame_url else []) + ref_imgs
        if imgs:
            payload["images"] = imgs[:4]
            if ref_imgs:
                ctx_parts.append("Gunakan @Image1 sebagai frame awal dan pertahankan identitas karakter dari gambar referensi")
    else:
        auto_refs: list[str] = []
        if sb.get("auto_ref", True):
            done_eps = [
                e for e in episodes
                if e.get("num", 0) < ep_num and e.get("media_filename")
            ]
            # Prioritaskan frame episode sebelumnya agar alur berevolusi wajar, lalu Ep 1 bila berbeda.
            for src_ep, at in ((prev_ep, 1.0), (done_eps[0], 1.0) if done_eps else (None, 0)):
                if not src_ep or not src_ep.get("media_filename"):
                    continue
                fpath = os.path.join(CFG.media_dir, src_ep["media_filename"])
                if os.path.isfile(fpath):
                    frame = _extract_frame_data_url(fpath, at)
                    if frame and frame not in auto_refs:
                        auto_refs.append(frame)
        # Taruh foto karakter unggahan pengguna terlebih dahulu, baru frame otomatis.
        imgs = (ref_imgs + auto_refs)[:4]
        if imgs:
            payload["images"] = imgs
            payload["reference_mode"] = "character"
            refs_tok = ", ".join(f"@Image{i}" for i in range(1, len(imgs) + 1))
            ctx_parts.append(
                f"Referensi tokoh & gaya: {refs_tok} (adegan baru Episode {ep_num})"
            )

    if sb.get("pinned_account_id"):
        payload["preferred_account_id"] = sb["pinned_account_id"]
    ctx_parts.append(f"Adegan Episode {ep_num}: {ep['prompt']}")
    if str(ep.get("dialog") or "").strip():
        ctx_parts.append(f"Dialog/narasi yang diucapkan: {str(ep['dialog']).strip()}")
    raw_prompt = ". ".join(ctx_parts)
    vstyle = sb.get("visual_style") or ""
    if sb.get("video_style"):
        vs_from_type = detect_visual_style_key(str(sb["video_style"]))
        if vs_from_type:
            vstyle = vs_from_type
        elif vstyle and detect_visual_style_key(str(sb.get("style") or "")) == "":
            vstyle = ""
    _, styled_prompt, style_extra = resolve_visual_style(
        vstyle,
        raw_prompt,
        style_hint=str(sb.get("style") or ""),
    )
    payload["prompt"] = styled_prompt
    if style_extra:
        payload["extra"] = style_extra
    return payload


def set_storyboard_bgm(sb_id: str, raw_bytes: bytes, ext: str = ".mp3") -> str | None:
    sb = get_storyboard(sb_id)
    if not sb:
        return None
    ensure_dirs()
    old_bgm = str(sb.get("bgm_path") or "")
    if old_bgm and os.path.isfile(old_bgm):
        try:
            os.remove(old_bgm)
        except OSError:
            pass
    ext = ext if ext.startswith(".") else f".{ext}"
    fname = f"{sb_id}_bgm_{uuid.uuid4().hex[:6]}{ext}"
    fpath = os.path.join(SB_ASSETS_DIR, fname)
    with open(fpath, "wb") as f:
        f.write(raw_bytes)
    sb["bgm_path"] = fpath
    save_storyboard(sb)
    return fpath


def clear_storyboard_bgm(sb_id: str) -> bool:
    sb = get_storyboard(sb_id)
    if not sb:
        return False
    old_bgm = str(sb.get("bgm_path") or "")
    if old_bgm and os.path.isfile(old_bgm):
        try:
            os.remove(old_bgm)
        except OSError:
            pass
    sb.pop("bgm_path", None)
    save_storyboard(sb)
    return True


def _completed_episode_items(sb: dict) -> list[dict]:
    items: list[dict] = []
    for ep in sorted(sb.get("episodes") or [], key=lambda x: x.get("num", 0)):
        fn = ep.get("media_filename") or ""
        p = os.path.join(CFG.media_dir, fn) if fn else ""
        if p and os.path.isfile(p):
            items.append({
                "num": ep.get("num"),
                "label": f"Ep {ep.get('num')} ({str(ep.get('title') or '')[:20]})",
                "path": p,
                "dialog": str(ep.get("dialog") or "").strip(),
                "expected_text": f"{ep.get('title') or ''}. {ep.get('prompt') or ''}",
            })
    return items


def audit_storyboard_clips(
    sb_id: str,
    run_speech_audit: bool = False,
    api_base: str = "",
    auth_headers: dict | None = None,
    progress_cb=None,
) -> dict:
    """Audit kualitas teknis (glitch/freeze/black/silence/volume) & opsional dialog episode storyboard."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")
    items = _completed_episode_items(sb)
    if not items:
        raise ValueError("Belum ada episode yang selesai dirender untuk diaudit.")
    return video_qc.audit_sequence(
        items,
        run_speech_audit=run_speech_audit,
        api_base=api_base,
        auth_headers=auth_headers,
        progress_cb=progress_cb,
    )


def merge_episodes_ffmpeg(
    sb_id: str,
    transition_style: str | None = None,
    trim_bounds: list[tuple[float, float] | None] | None = None,
    progress_cb=None,
) -> tuple[str, int]:
    """Gabungkan semua episode dengan Auto Pro editing (blur BG, color pro, audio -16 LUFS, transisi, subtitle & BGM)."""
    sb = get_storyboard(sb_id)
    if not sb:
        raise ValueError("Storyboard tidak ditemukan.")

    items = _completed_episode_items(sb)
    files = [it["path"] for it in items]
    if len(files) < 2:
        raise ValueError("Minimal perlu 2 episode yang sudah selesai dirender untuk digabungkan.")

    ensure_dirs()
    out_path = os.path.join(SB_MERGED_DIR, f"{sb_id}_full.mp4")
    style = (transition_style or sb.get("edit_transition") or "auto").strip().lower()
    c_grade = (sb.get("color_grade") or "auto").strip().lower()
    blur_bg = sb.get("blur_bg", True)
    merge_meta: dict = {}
    count = video_merge.merge_clips_uniform(
        files,
        out_path,
        aspect_ratio=sb.get("aspect_ratio") or "",
        transition_style=style,
        color_grade=c_grade,
        blur_bg=blur_bg,
        trim_bounds=trim_bounds,
        master_audio=True,
        normalize_audio=True,
        meta_out=merge_meta,
        progress_cb=progress_cb,
    )
    burn_sub = sb.get("burn_sub", True)
    srt_text = ""
    if burn_sub and any(it.get("dialog") for it in items):
        fade_ov = 0.38 if video_merge._is_xfade_style(style) else 0.0
        srt_text = video_merge.build_srt_from_episodes(
            items, merge_meta.get("clip_durations") or [], fade_overlap=fade_ov
        )
    wm = str(sb.get("watermark") or "").strip()
    if srt_text or wm:
        if progress_cb:
            progress_cb("💬 Memasang subtitle / watermark pro...")
        video_merge.apply_subtitles_and_watermark(out_path, srt_text=srt_text, watermark=wm)

    bgm_path = str(sb.get("bgm_path") or "").strip()
    if bgm_path and os.path.isfile(bgm_path):
        if progress_cb:
            progress_cb("🎵 Mencampur musik latar dengan auto-ducking...")
        video_merge.mix_bgm_ducking(out_path, bgm_path, bgm_volume=float(sb.get("bgm_volume") or 0.16))
    return out_path, count


def extract_pdf_text(raw_bytes: bytes) -> str:
    """Ekstrak teks UTF-8 dari file PDF (menggunakan pdftotext / fallback Python)."""
    if not raw_bytes:
        raise ValueError("File PDF kosong.")
    text = ""
    if shutil.which("pdftotext"):
        tmp_dir = tempfile.mkdtemp(prefix="sb_pdf_")
        pdf_path = os.path.join(tmp_dir, "doc.pdf")
        try:
            with open(pdf_path, "wb") as f:
                f.write(raw_bytes)
            proc = subprocess.run(
                ["pdftotext", "-enc", "UTF-8", pdf_path, "-"],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                text = (proc.stdout or b"").decode("utf-8", errors="replace")
            else:
                err_msg = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"Gagal membaca PDF ({err_msg[:200] or 'format PDF tidak valid'}).")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    else:
        for mod_name in ("pypdf", "PyPDF2"):
            try:
                mod = __import__(mod_name)
                import io
                reader = mod.PdfReader(io.BytesIO(raw_bytes))
                text = "\n\n".join((p.extract_text() or "") for p in reader.pages)
                break
            except ImportError:
                continue
        else:
            raise RuntimeError("Pembaca PDF (pdftotext/pypdf) belum tersedia di server.")

    cleaned = text.replace("\x0c", "\n").replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        raise RuntimeError("File PDF tidak memiliki teks yang bisa diekstrak (kemungkinan berisi gambar hasil scan).")
    return cleaned
