#!/usr/bin/env python3
"""Manajemen akses, persetujuan admin, billing durasi, dan isolasi sesi per user Telegram."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime

from config import CFG

USERS_FILE = os.path.join(CFG.data_dir, "bot_users.json")
MEDIA_OWNERS_FILE = os.path.join(CFG.data_dir, "media_owners.json")
SESSIONS_DIR = os.path.join(CFG.data_dir, "sessions")

_LOCK = threading.RLock()

DURATION_PRESETS: list[tuple[str, int | None, str]] = [
    ("1j", 3600, "1 Jam"),
    ("6j", 21600, "6 Jam"),
    ("1h", 86400, "1 Hari"),
    ("3h", 259200, "3 Hari"),
    ("7h", 604800, "7 Hari"),
    ("30h", 2592000, "30 Hari"),
    ("perm", None, "Permanen"),
]

_PRESET_MAP: dict[str, tuple[int | None, str]] = {
    code: (sec, label) for code, sec, label in DURATION_PRESETS
}


def get_admin_id() -> int:
    raw = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
    if raw.lstrip("-").isdigit():
        return int(raw)
    return 0


def is_admin(user_id: int | None) -> bool:
    if user_id is None:
        return False
    return int(user_id) == get_admin_id()


def _load_json(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path: str, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def format_ts(ts: int | float | None) -> str:
    if ts is None:
        return "Permanen"
    return datetime.fromtimestamp(int(ts)).strftime("%d-%m-%Y %H:%M")


def format_remaining(expires_at: int | float | None, now: float | None = None) -> str:
    if expires_at is None:
        return "Permanen (Unlimited)"
    cur = time.time() if now is None else now
    rem = int(expires_at - cur)
    if rem <= 0:
        return "Habis"
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} hari")
    if hours:
        parts.append(f"{hours} jam")
    if mins and not days:
        parts.append(f"{mins} menit")
    if not parts:
        parts.append(f"{secs} detik")
    return " ".join(parts)


def format_duration_seconds(seconds: int | None) -> str:
    if seconds is None:
        return "Permanen"
    sec = max(1, int(seconds))
    if sec % 2592000 == 0:
        return f"{sec // 2592000} Bulan"
    if sec % 604800 == 0:
        return f"{sec // 604800} Minggu"
    if sec % 86400 == 0:
        return f"{sec // 86400} Hari"
    if sec % 3600 == 0:
        return f"{sec // 3600} Jam"
    if sec % 60 == 0:
        return f"{sec // 60} Menit"
    return f"{sec} Detik"


def resolve_preset(code: str) -> tuple[int | None, str] | None:
    return _PRESET_MAP.get((code or "").strip().lower())


def parse_duration_text(raw: str) -> tuple[int | None, str]:
    """Parse input durasi fleksibel dari admin, misal: '30m', '12j', '5 hari', '2 minggu', '1 bulan', 'permanen'."""
    text = (raw or "").strip().lower()
    if not text:
        raise ValueError(
            "Durasi kosong.\nContoh format: <code>30m</code>, <code>12j</code>, "
            "<code>5 hari</code>, <code>2 minggu</code>, <code>1 bulan</code>, atau <code>permanen</code>."
        )
    if text in ("permanen", "permanent", "unlimited", "unli", "selamanya", "perm", "forever", "infinity", "inf"):
        return None, "Permanen"

    matches = re.findall(r"(\d+)\s*([a-zA-Z]+)", text)
    if not matches or re.sub(r"(\d+)\s*([a-zA-Z]+)|\s+|[,+]", "", text):
        raise ValueError(
            "Format durasi tidak dikenali.\n"
            "Contoh yang valid: <code>30m</code>, <code>6j</code>, <code>3 hari</code>, "
            "<code>2 minggu</code>, <code>1 bulan</code>, <code>1 hari 12 jam</code>, atau <code>permanen</code>."
        )

    unit_map = {
        "d": 86400, "day": 86400, "days": 86400, "hari": 86400, "hr": 86400,
        "j": 3600, "jam": 3600, "hour": 3600, "hours": 3600, "hrs": 3600,
        "m": 60, "min": 60, "mins": 60, "mnt": 60, "menit": 60, "minute": 60, "minutes": 60,
        "w": 604800, "wk": 604800, "wks": 604800, "week": 604800, "weeks": 604800, "mg": 604800, "minggu": 604800,
        "mo": 2592000, "month": 2592000, "months": 2592000, "bln": 2592000, "bulan": 2592000,
        "s": 1, "sec": 1, "dtk": 1, "detik": 1,
    }
    total_sec = 0
    for num_s, unit in matches:
        mult = unit_map.get(unit.lower())
        if mult is None:
            raise ValueError(
                f"Satuan <code>{unit}</code> tidak dikenali.\n"
                "Gunakan: <code>m</code>/<code>menit</code>, <code>j</code>/<code>jam</code>, "
                "<code>hari</code>/<code>d</code>, <code>minggu</code>, <code>bulan</code>, atau <code>permanen</code>."
            )
        total_sec += int(num_s) * mult

    if total_sec < 60:
        raise ValueError("Durasi minimal adalah 1 menit (<code>1m</code>).")
    return total_sec, format_duration_seconds(total_sec)


def _extract_user_meta(user_id: int, chat_id: int | None, from_user: dict | None) -> dict:
    from_user = from_user or {}
    first = (from_user.get("first_name") or "").strip()
    last = (from_user.get("last_name") or "").strip()
    full_name = " ".join(x for x in (first, last) if x).strip()
    return {
        "user_id": int(user_id),
        "chat_id": int(chat_id if chat_id is not None else user_id),
        "username": (from_user.get("username") or "").strip(),
        "full_name": full_name,
    }


def _effective_status(rec: dict, now: float | None = None) -> str:
    cur = time.time() if now is None else now
    st = rec.get("status") or "pending"
    if st == "approved":
        exp = rec.get("expires_at")
        if exp is not None and cur > float(exp):
            return "expired"
    return st


def get_user(user_id: int) -> dict | None:
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        rec = data.get(str(int(user_id)))
        if not rec:
            return None
        out = dict(rec)
        out["effective_status"] = _effective_status(out)
        return out


def list_users() -> list[dict]:
    now = time.time()
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        out: list[dict] = []
        for rec in data.values():
            if not isinstance(rec, dict) or not rec.get("user_id"):
                continue
            item = dict(rec)
            item["effective_status"] = _effective_status(item, now)
            out.append(item)
    order = {"pending": 0, "approved": 1, "expired": 2, "blocked": 3}
    out.sort(key=lambda x: (order.get(x["effective_status"], 9), -(x.get("last_seen") or x.get("requested_at") or 0)))
    return out


def check_access(user_id: int | None, chat_id: int | None, from_user: dict | None = None) -> dict:
    if user_id is None:
        return {"allowed": False, "is_admin": False, "status": "pending", "record": {}, "notify_admin": False, "remaining_text": "-"}

    uid = int(user_id)
    now = int(time.time())
    if is_admin(uid):
        return {
            "allowed": True,
            "is_admin": True,
            "status": "admin",
            "record": _extract_user_meta(uid, chat_id, from_user),
            "notify_admin": False,
            "remaining_text": "Admin Permanen (Full Akses)",
        }

    meta = _extract_user_meta(uid, chat_id, from_user)
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        key = str(uid)
        rec = data.get(key)
        created = rec is None
        if rec is None:
            rec = {
                "user_id": uid,
                "chat_id": meta["chat_id"],
                "username": meta["username"],
                "full_name": meta["full_name"] or f"User {uid}",
                "status": "pending",
                "expires_at": None,
                "duration_label": "",
                "requested_at": now,
                "approved_at": None,
                "approved_by": None,
                "last_seen": now,
                "last_notified_admin_at": 0,
            }
        else:
            rec["chat_id"] = meta["chat_id"]
            if meta["username"]:
                rec["username"] = meta["username"]
            if meta["full_name"]:
                rec["full_name"] = meta["full_name"]
            rec["last_seen"] = now

        eff = _effective_status(rec, now)
        notify_admin = False
        if eff in ("pending", "expired"):
            last_n = int(rec.get("last_notified_admin_at") or 0)
            if created or (now - last_n >= 300):
                notify_admin = True
                rec["last_notified_admin_at"] = now
                if eff == "expired":
                    rec["requested_at"] = now

        data[key] = rec
        _save_json(USERS_FILE, data)
        out = dict(rec)
        out["effective_status"] = eff

    return {
        "allowed": eff == "approved",
        "is_admin": False,
        "status": eff,
        "record": out,
        "notify_admin": notify_admin,
        "remaining_text": format_remaining(out.get("expires_at"), now) if eff == "approved" else "Tidak aktif",
    }


def can_manual_request(user_id: int, cooldown_sec: int = 30) -> tuple[bool, int]:
    now = int(time.time())
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        key = str(int(user_id))
        rec = data.get(key)
        if not rec:
            return True, 0
        last_n = int(rec.get("last_manual_request_at") or 0)
        wait = cooldown_sec - (now - last_n)
        if wait > 0:
            return False, wait
        rec["last_manual_request_at"] = now
        rec["last_notified_admin_at"] = now
        data[key] = rec
        _save_json(USERS_FILE, data)
        return True, 0


def ensure_user_stub(user_id: int) -> dict:
    uid = int(user_id)
    now = int(time.time())
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        key = str(uid)
        if key not in data:
            data[key] = {
                "user_id": uid,
                "chat_id": uid,
                "username": "",
                "full_name": f"User {uid}",
                "status": "pending",
                "expires_at": None,
                "duration_label": "",
                "requested_at": now,
                "approved_at": None,
                "approved_by": None,
                "last_seen": 0,
                "last_notified_admin_at": 0,
            }
            _save_json(USERS_FILE, data)
        out = dict(data[key])
        out["effective_status"] = _effective_status(out, now)
        return out


def approve_user(
    user_id: int,
    duration_seconds: int | None,
    label: str,
    admin_id: int | None = None,
    extend: bool = False,
) -> dict:
    uid = int(user_id)
    now = int(time.time())
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        key = str(uid)
        rec = data.get(key) or {
            "user_id": uid,
            "chat_id": uid,
            "username": "",
            "full_name": f"User {uid}",
            "requested_at": now,
            "last_seen": 0,
        }
        if duration_seconds is None:
            new_exp = None
            dur_lbl = "Permanen"
        else:
            base = now
            if extend and rec.get("status") == "approved" and rec.get("expires_at"):
                base = max(now, int(rec["expires_at"]))
            new_exp = base + int(duration_seconds)
            dur_lbl = label or format_duration_seconds(duration_seconds)

        rec["status"] = "approved"
        rec["expires_at"] = new_exp
        rec["duration_label"] = dur_lbl
        rec["approved_at"] = now
        rec["approved_by"] = int(admin_id or get_admin_id())
        data[key] = rec
        _save_json(USERS_FILE, data)
        out = dict(rec)
        out["effective_status"] = _effective_status(out, now)
        return out


def block_user(user_id: int) -> dict | None:
    uid = int(user_id)
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        key = str(uid)
        rec = data.get(key)
        if not rec:
            return None
        rec["status"] = "blocked"
        rec["expires_at"] = None
        data[key] = rec
        _save_json(USERS_FILE, data)
        out = dict(rec)
        out["effective_status"] = "blocked"
        return out


def delete_user(user_id: int) -> bool:
    uid = int(user_id)
    with _LOCK:
        data = _load_json(USERS_FILE, {})
        key = str(uid)
        if key not in data:
            return False
        del data[key]
        _save_json(USERS_FILE, data)
        return True


def record_media_owner(filename_or_path: str, owner_id: int | None):
    if not filename_or_path or owner_id is None:
        return
    bname = os.path.basename(filename_or_path)
    with _LOCK:
        data = _load_json(MEDIA_OWNERS_FILE, {})
        data[bname] = int(owner_id)
        if len(data) > 5000:
            # Pangkas entri tertua secara ringan agar ukuran tetap ringkas
            keys = list(data.keys())[-4000:]
            data = {k: data[k] for k in keys}
        _save_json(MEDIA_OWNERS_FILE, data)


def get_media_owner(filename_or_path: str) -> int | None:
    if not filename_or_path:
        return None
    bname = os.path.basename(filename_or_path)
    with _LOCK:
        data = _load_json(MEDIA_OWNERS_FILE, {})
        val = data.get(bname)
        return int(val) if val is not None else None


def _session_path(session_id: int) -> str:
    return os.path.join(SESSIONS_DIR, f"{int(session_id)}.json")


def _sanitize_history_for_disk(history: list[dict]) -> list[dict]:
    cleaned: list[dict] = []
    for item in history[-20:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, dict) and p.get("type") == "text":
                    parts.append(p.get("text") or "")
                elif isinstance(p, dict) and p.get("type") == "image_url":
                    parts.append("[gambar terlampir]")
            content_out = "\n".join(x for x in parts if x).strip()
        else:
            content_out = str(content or "")
        cleaned.append({"role": role, "content": content_out[:8000]})
    return cleaned


def load_user_session(session_id: int) -> dict:
    with _LOCK:
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        d = _load_json(_session_path(session_id), {})
        return d if isinstance(d, dict) else {}


def save_user_session(session_id: int, data: dict):
    with _LOCK:
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        payload = dict(data)
        if "chat_history" in payload and isinstance(payload["chat_history"], list):
            payload["chat_history"] = _sanitize_history_for_disk(payload["chat_history"])
        _save_json(_session_path(session_id), payload)
