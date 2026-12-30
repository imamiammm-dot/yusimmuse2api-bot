#!/usr/bin/env python3
"""Bot Telegram terintegrasi dengan muse2api & auto-login mail.xzm.web.id.

Fitur:
- Menu tombol interaktif (Inline Keyboard + Reply Keyboard + Bot Command Menu)
- Auto-login muse.ai dengan OTP otomatis dari mail.xzm.web.id
- Generate gambar (/img), video (/video), dan chat multimodal (teks/foto)

Konfigurasi via .env / environment variables:
  TELEGRAM_BOT_TOKEN     : Token bot dari @BotFather (wajib)
  TELEGRAM_ALLOWED_USERS : Daftar user ID Telegram dipisah koma (opsional; kosong = semua user)
  MUSE2API_PORT          : Port server muse2api lokal (default 18610)
  MUSE2API_KEY           : API key muse2api (otomatis dibaca dari .env via config.py)
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import html
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

import requests

from config import CFG
from auto_login import AutoLoginError, TempMailClient, auto_login_muse, parse_proxy_string
from proxy import public_proxy
import bot_access
import gdrive_sync
import narration_studio
import storyboard
import video_merge
import video_qc
import vpn_ovpn
import vpn_proxy_pool

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_USERS_RAW = os.environ.get("TELEGRAM_ALLOWED_USERS", "").strip()
ALLOWED_USERS: set[int] = {
    int(x.strip()) for x in ALLOWED_USERS_RAW.split(",") if x.strip().lstrip("-").isdigit()
}
API_BASE = os.environ.get("MUSE2API_LOCAL_URL", f"http://127.0.0.1:{CFG.port}").rstrip("/")
TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

_STATE_LOCK = threading.RLock()
_THREAD_CTX = threading.local()
_USER_SESSIONS: dict[int, dict] = {}
ACTIVE_JOBS: dict[str, dict] = {}
PENDING_CHAT_PHOTO: dict[int, dict] = {}
PENDING_CHAT_AUDIO: dict[int, dict] = {}
REF_PHOTO_BUFFERS: dict[int, list[str]] = {}
_MEDIA_GROUPS: dict[str, dict] = {}
JOBS_STATE_FILE = os.path.join(CFG.data_dir, "bot_active_jobs.json")
MAX_HISTORY = 12
MAX_REF_PHOTOS = 5


def _persist_active_jobs():
    """Simpan daftar job aktif ke disk agar bisa dilaporkan saat bot restart."""
    try:
        os.makedirs(os.path.dirname(JOBS_STATE_FILE), exist_ok=True)
        with _STATE_LOCK:
            payload = [
                {
                    "id": j.get("id"),
                    "owner_id": j.get("owner_id"),
                    "chat_id": j.get("chat_id"),
                    "kind": j.get("kind"),
                    "title": j.get("title"),
                    "target_id": j.get("target_id") or "",
                    "started_at": j.get("started_at") or 0,
                }
                for j in ACTIVE_JOBS.values()
            ]
        tmp = JOBS_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, JOBS_STATE_FILE)
    except Exception:
        pass


def _recover_interrupted_jobs():
    """Laporkan proses yang terputus akibat server/bot restart dan beri tombol lanjut."""
    if not os.path.isfile(JOBS_STATE_FILE):
        return
    try:
        with open(JOBS_STATE_FILE, encoding="utf-8") as f:
            stale = json.load(f) or []
    except Exception:
        stale = []
    try:
        os.remove(JOBS_STATE_FILE)
    except OSError:
        pass
    if not isinstance(stale, list) or not stale:
        return

    by_chat: dict[int, list[dict]] = {}
    for item in stale:
        if isinstance(item, dict) and item.get("chat_id"):
            by_chat.setdefault(int(item["chat_id"]), []).append(item)

    for cid, items in by_chat.items():
        lines = [
            f"• <b>{_esc(it.get('title') or it.get('kind') or 'Tugas')}</b>"
            for it in items[:8]
        ]
        rows = []
        seen_btn = set()
        for it in items:
            kind = it.get("kind") or ""
            tid = it.get("target_id") or ""
            if tid and kind.startswith("sb") and ("sb", tid) not in seen_btn:
                seen_btn.add(("sb", tid))
                rows.append([
                    {"text": "⚡ Lanjut Render Storyboard", "callback_data": f"sb_auto:{tid}"},
                    {"text": "📖 Buka", "callback_data": f"sb_view:{tid}"},
                ])
            elif tid and kind.startswith("nar") and ("nar", tid) not in seen_btn:
                seen_btn.add(("nar", tid))
                rows.append([
                    {"text": "⚡ Lanjut Render Narasi", "callback_data": f"nar_auto:{tid}"},
                    {"text": "🎙 Buka", "callback_data": f"nar_view:{tid}"},
                ])
        rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
        try:
            send_text(
                cid,
                "⚠️ <b>Bot/Server Baru Saja Restart</b>\n\n"
                "Proses berikut sempat terhenti saat restart (hasil episode/segmen sebelumnya tetap tersimpan):\n"
                + "\n".join(lines),
                reply_markup={"inline_keyboard": rows},
                parse_mode="HTML",
            )
        except Exception:
            pass


def _new_job(chat_id: int, kind: str, title: str, target_id: str = "") -> dict:
    job_id = uuid.uuid4().hex[:10]
    job = {
        "id": job_id,
        "owner_id": _sid(chat_id),
        "chat_id": int(chat_id),
        "kind": kind,
        "title": (title or kind)[:48],
        "target_id": target_id,
        "cancel_event": threading.Event(),
        "task_id": "",
        "started_at": int(time.time()),
    }
    with _STATE_LOCK:
        ACTIVE_JOBS[job_id] = job
    _persist_active_jobs()
    return job


def _finish_job(job: dict | None):
    if not job:
        return
    with _STATE_LOCK:
        ACTIVE_JOBS.pop(job["id"], None)
    _persist_active_jobs()


def _list_active_jobs_for(chat_id: int) -> list[dict]:
    uid = _sid(chat_id)
    adm = bot_access.is_admin(uid)
    with _STATE_LOCK:
        items = list(ACTIVE_JOBS.values())
    if adm:
        return items
    return [j for j in items if j.get("owner_id") == uid]


def _cancel_server_task(task_id: str, chat_id: int) -> bool:
    if not task_id:
        return False
    try:
        r = requests.post(
            f"{API_BASE}/v1/videos/{task_id}/cancel",
            headers=_auth_headers(chat_id),
            timeout=10,
        )
        return r.ok
    except Exception:
        return False


def _cancel_job(job: dict, chat_id: int) -> bool:
    if not job:
        return False
    job["cancel_event"].set()
    tid = job.get("task_id") or ""
    if tid:
        _cancel_server_task(tid, chat_id)
    return True


def _stop_job_markup(job: dict | None) -> dict | None:
    if not job:
        return None
    return {"inline_keyboard": [[{"text": "🛑 Stop Proses", "callback_data": f"stop_job:{job['id']}"}]]}


def _set_thread_user(user_id: int | None, chat_id: int | None = None):
    _THREAD_CTX.user_id = int(user_id) if user_id is not None else None
    _THREAD_CTX.chat_id = int(chat_id) if chat_id is not None else None


def _sid(chat_id: int, user_id: int | None = None) -> int:
    if user_id is not None:
        return int(user_id)
    ctx_uid = getattr(_THREAD_CTX, "user_id", None)
    return int(ctx_uid if ctx_uid is not None else chat_id)


def _is_admin_ctx(chat_id: int, user_id: int | None = None) -> bool:
    return bot_access.is_admin(_sid(chat_id, user_id))


def _esc(val) -> str:
    return html.escape(str(val or ""))


class _UserScopedDict(dict):
    """Map kunci berbasis chat_id ke user_id sesi aktif secara thread-safe."""

    def _k(self, key: int) -> int:
        return _sid(int(key))

    def __getitem__(self, key):
        with _STATE_LOCK:
            return super().__getitem__(self._k(key))

    def __setitem__(self, key, value):
        with _STATE_LOCK:
            super().__setitem__(self._k(key), value)

    def get(self, key, default=None):
        with _STATE_LOCK:
            return super().get(self._k(key), default)

    def pop(self, key, *args):
        with _STATE_LOCK:
            return super().pop(self._k(key), *args)

    def setdefault(self, key, default=None):
        with _STATE_LOCK:
            return super().setdefault(self._k(key), default)


PENDING_ACTION = _UserScopedDict()


def _session_state(chat_id: int) -> dict:
    sid = _sid(chat_id)
    with _STATE_LOCK:
        sess = _USER_SESSIONS.get(sid)
        if sess is None:
            loaded = bot_access.load_user_session(sid)
            sess = {
                "chat_history": list(loaded.get("chat_history") or []),
                "video_opts": {
                    "duration": 6,
                    "aspect_ratio": "16:9",
                    "video_mode": "",
                    "visual_style": "",
                    **dict(loaded.get("video_opts") or {}),
                },
                "image_opts": dict(loaded.get("image_opts") or {"aspect_ratio": "1:1"}),
                "sb_opts": {
                    "num_episodes": 4,
                    "duration": 10,
                    "aspect_ratio": "9:16",
                    "video_style": "",
                    "genre": "",
                    **dict(loaded.get("sb_opts") or {}),
                },
                "nar_opts": dict(loaded.get("nar_opts") or {"aspect_ratio": "9:16", "ai_bg_volume": 0.10}),
                "vedit_opts": dict(loaded.get("vedit_opts") or {
                    "aspect_ratio": "",
                    "speed": 1.0,
                    "color_grade": "auto",
                    "transition": "auto",
                    "bgm_path": "",
                    "watermark": "",
                    "trim_raw": "",
                }),
                "recent_emails": list(loaded.get("recent_emails") or [])[:5],
            }
            _USER_SESSIONS[sid] = sess
        return sess


def _save_session_state(chat_id: int):
    sid = _sid(chat_id)
    with _STATE_LOCK:
        sess = _session_state(chat_id)
        bot_access.save_user_session(sid, sess)


def _clear_chat_history(chat_id: int):
    with _STATE_LOCK:
        sess = _session_state(chat_id)
        sess["chat_history"] = []
        _save_session_state(chat_id)


def _can_access_owned(item: dict | None, chat_id: int) -> bool:
    if not item:
        return False
    uid = _sid(chat_id)
    if bot_access.is_admin(uid):
        return True
    return item.get("owner_id") == uid


def _auth_headers(chat_id: int | None = None) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if CFG.api_key:
        h["Authorization"] = f"Bearer {CFG.api_key}"
    uid = _sid(chat_id) if chat_id is not None else getattr(_THREAD_CTX, "user_id", None)
    if uid is not None:
        h["X-Muse-Owner"] = str(int(uid))
        h["X-Muse-Include-Unowned"] = "1" if bot_access.is_admin(int(uid)) else "0"
    return h


def tg_call(method: str, data: dict | None = None, files: dict | None = None, timeout: int = 60) -> dict:
    url = f"{TG_API}/{method}"
    if files:
        r = requests.post(url, data=data or {}, files=files, timeout=timeout)
    else:
        r = requests.post(url, json=data or {}, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _main_menu_markup(chat_id: int | None = None) -> dict:
    rows = [
        [
            {"text": "🔐 Login Akun (OTP)", "callback_data": "act:login_prompt"},
            {"text": "📧 Buat Email Baru", "callback_data": "act:newmail"},
        ],
        [
            {"text": "🎨 Buat Gambar", "callback_data": "act:img_prompt"},
            {"text": "🎬 Buat Video", "callback_data": "act:video_prompt"},
        ],
        [
            {"text": "📖 Storyboard / Serial", "callback_data": "act:sb_menu"},
            {"text": "🎙 Studio Narasi", "callback_data": "act:nar_menu"},
        ],
        [
            {"text": "✂️ Edit Video Pro (Otomatis)", "callback_data": "act:vedit_menu"},
        ],
        [
            {"text": "👥 Daftar Akun", "callback_data": "act:accounts"},
            {"text": "📊 Status Server", "callback_data": "act:status"},
        ],
        [
            {"text": "🛡 VPN (OpenVPN)", "callback_data": "act:ovpn_menu"},
            {"text": "🌐 Proxy HTTP/SOCKS5", "callback_data": "act:proxy_menu"},
        ],
        [
            {"text": "☁️ Google Drive", "callback_data": "act:gdrive_menu"},
            {"text": "🌐 Cek IP Server", "callback_data": "act:ip"},
        ],
        [
            {"text": "🔄 Reset Chat", "callback_data": "act:reset"},
            {"text": "🛑 Stop Proses", "callback_data": "act:stop_menu"},
        ],
        [
            {"text": "❓ Panduan", "callback_data": "act:help"},
        ],
    ]
    if chat_id is not None and _is_admin_ctx(chat_id):
        pending_cnt = sum(1 for u in bot_access.list_users() if u.get("effective_status") == "pending")
        lbl = f"💳 Kelola Billing & Akses ({pending_cnt} pending)" if pending_cnt else "💳 Kelola Billing & Akses"
        rows.append([{"text": lbl, "callback_data": "act:bill_menu"}])
    elif chat_id is not None:
        rows.append([{"text": "💳 Sisa Billing Saya", "callback_data": "act:my_billing"}])
    return {"inline_keyboard": rows}


def _back_menu_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
                {"text": "🔄 Refresh", "callback_data": "act:status"},
            ]
        ]
    }


def _cancel_markup() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "❌ Batal", "callback_data": "act:cancel"}]
        ]
    }


def _reply_keyboard_markup() -> dict:
    return {
        "keyboard": [
            [{"text": "🏠 Menu"}, {"text": "🛑 Stop"}, {"text": "📧 Buat Email"}, {"text": "👥 Akun"}],
            [{"text": "🎨 Gambar"}, {"text": "🎬 Video"}, {"text": "📖 Serial"}, {"text": "🛡 VPN"}, {"text": "🌐 Cek IP"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def send_text(
    chat_id: int,
    text: str,
    reply_to: int | None = None,
    reply_markup: dict | None = None,
    parse_mode: str | None = None,
) -> int | None:
    """Kirim pesan teks (otomatis dipecah jika melebihi batas 4096 karakter Telegram)."""
    chunks = [text[i : i + 4000] for i in range(0, max(1, len(text)), 4000)]
    last_id = None
    for idx, chunk in enumerate(chunks):
        payload: dict = {"chat_id": chat_id, "text": chunk}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_to and idx == 0:
            payload["reply_to_message_id"] = reply_to
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        res = tg_call("sendMessage", payload)
        last_id = (res.get("result") or {}).get("message_id")
    return last_id


def edit_text(
    chat_id: int,
    message_id: int | None,
    text: str,
    reply_markup: dict | None = None,
    parse_mode: str | None = None,
):
    if not message_id:
        return
    try:
        payload: dict = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        tg_call("editMessageText", payload)
    except Exception:
        pass


def send_chat_action(chat_id: int, action: str = "typing"):
    try:
        tg_call("sendChatAction", {"chat_id": chat_id, "action": action}, timeout=10)
    except Exception:
        pass


def _is_allowed(user_id: int | None) -> bool:
    if not ALLOWED_USERS:
        return True
    return user_id in ALLOWED_USERS


def _download_tg_file_bytes(file_id: str) -> tuple[str, bytes]:
    info = tg_call("getFile", {"file_id": file_id})
    fpath = (info.get("result") or {}).get("file_path")
    if not fpath:
        raise RuntimeError("Gagal mendapatkan file_path dari Telegram.")
    r = requests.get(f"{TG_FILE_API}/{fpath}", timeout=30)
    r.raise_for_status()
    return fpath, r.content


def _download_tg_photo_data_url(file_id: str) -> str:
    fpath, content = _download_tg_file_bytes(file_id)
    mime = "image/png" if fpath.lower().endswith(".png") else "image/jpeg"
    b64 = base64.b64encode(content).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _user_display_html(rec: dict) -> str:
    uid = rec.get("user_id")
    name = _esc(rec.get("full_name") or f"User {uid}")
    uname = (rec.get("username") or "").strip()
    uname_str = f" (@{_esc(uname)})" if uname else ""
    return f"<b>{name}</b>{uname_str} [<code>{uid}</code>]"


def _approval_markup_for(uid: int) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "⏱ 1 Jam", "callback_data": f"bill_set:{uid}:1j"},
                {"text": "⏱ 6 Jam", "callback_data": f"bill_set:{uid}:6j"},
                {"text": "📅 1 Hari", "callback_data": f"bill_set:{uid}:1h"},
            ],
            [
                {"text": "📅 3 Hari", "callback_data": f"bill_set:{uid}:3h"},
                {"text": "📅 7 Hari", "callback_data": f"bill_set:{uid}:7h"},
                {"text": "📅 30 Hari", "callback_data": f"bill_set:{uid}:30h"},
            ],
            [
                {"text": "♾ Permanen", "callback_data": f"bill_set:{uid}:perm"},
                {"text": "✏️ Durasi Custom", "callback_data": f"bill_custom:{uid}"},
            ],
            [
                {"text": "❌ Tolak / Blokir", "callback_data": f"bill_block:{uid}"},
                {"text": "💳 Kelola Billing", "callback_data": "act:bill_menu"},
            ],
        ]
    }


def _notify_admin_access_request(rec: dict, is_renewal: bool = False):
    admin_id = bot_access.get_admin_id()
    uid = rec.get("user_id")
    title = "🔄 <b>Permintaan Perpanjangan Billing</b>" if is_renewal else "🔔 <b>Permintaan Akses Bot Baru</b>"
    status_lbl = "Masa aktif billing habis" if is_renewal else "Menunggu persetujuan Admin"
    text = (
        f"{title}\n\n"
        f"• User: {_user_display_html(rec)}\n"
        f"• Status: <b>{status_lbl}</b>\n"
        f"• Waktu: <code>{bot_access.format_ts(int(time.time()))}</code>\n\n"
        "Pilih durasi akses untuk menyetujui, atau tekan <b>Durasi Custom</b>:"
    )
    try:
        send_text(admin_id, text, reply_markup=_approval_markup_for(int(uid)), parse_mode="HTML")
    except Exception:
        pass


def _notify_user_approved(rec: dict, extended: bool = False):
    target_chat = rec.get("chat_id") or rec.get("user_id")
    if not target_chat:
        return
    exp_txt = bot_access.format_ts(rec.get("expires_at"))
    rem_txt = bot_access.format_remaining(rec.get("expires_at"))
    title = "🔄 <b>Durasi Billing Diperpanjang!</b>" if extended else "✅ <b>Akses Bot Disetujui Admin!</b>"
    text = (
        f"{title}\n\n"
        f"• Paket: <b>{_esc(rec.get('duration_label') or '-')}</b>\n"
        f"• Sisa Aktif: <b>{_esc(rem_txt)}</b>\n"
        f"• Berlaku Hingga: <code>{exp_txt}</code>\n\n"
        "Anda sekarang dapat menggunakan semua fitur bot. Setiap User ID memiliki sesi tersendiri."
    )
    try:
        send_text(
            int(target_chat),
            text,
            reply_markup={"inline_keyboard": [[{"text": "🏠 Buka Menu Utama", "callback_data": "act:menu"}]]},
            parse_mode="HTML",
        )
    except Exception:
        pass


def _send_access_blocked_message(chat_id: int, acc_res: dict, reply_to: int | None = None, edit_msg_id: int | None = None):
    rec = acc_res.get("record") or {}
    uid = rec.get("user_id") or _sid(chat_id)
    st = acc_res.get("status")
    if st == "blocked":
        txt = (
            "⛔ <b>Akses Diblokir</b>\n\n"
            f"User ID Anda (<code>{uid}</code>) diblokir oleh Admin."
        )
        markup = None
    elif st == "expired":
        exp_str = bot_access.format_ts(rec.get("expires_at"))
        txt = (
            "⌛ <b>Masa Aktif Billing Anda Telah Habis</b>\n\n"
            f"• User ID: <code>{uid}</code>\n"
            f"• Berakhir pada: <code>{exp_str}</code>\n\n"
            "Hubungi Admin atau klik tombol di bawah untuk meminta perpanjangan durasi."
        )
        markup = {
            "inline_keyboard": [
                [{"text": "📨 Minta Perpanjangan ke Admin", "callback_data": f"bill_req:{uid}"}],
                [{"text": "🔄 Cek Status Akses", "callback_data": "bill_check"}],
            ]
        }
    else:
        txt = (
            "🔒 <b>Akses Bot Memerlukan Persetujuan Admin</b>\n\n"
            f"• User ID Anda: <code>{uid}</code>\n"
            "• Status: <b>Menunggu Persetujuan & Billing Durasi</b>\n\n"
            "Permintaan Anda sudah diteruskan ke Admin. Setelah disetujui, Anda akan mendapat notifikasi otomatis."
        )
        markup = {
            "inline_keyboard": [
                [{"text": "📨 Minta Persetujuan Admin", "callback_data": f"bill_req:{uid}"}],
                [{"text": "🔄 Cek Status Akses", "callback_data": "bill_check"}],
            ]
        }
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, txt, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, txt, reply_to=reply_to, reply_markup=markup, parse_mode="HTML")


def handle_stop_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None, quick_stop: bool = False):
    PENDING_ACTION.pop(chat_id, None)
    jobs = _list_active_jobs_for(chat_id)
    srv_tasks: list[dict] = []
    try:
        r = requests.get(f"{API_BASE}/admin/tasks?limit=30", headers=_auth_headers(chat_id), timeout=8)
        if r.ok:
            known_tids = {j.get("task_id") for j in jobs if j.get("task_id")}
            for t in r.json().get("tasks") or []:
                if t.get("status") in ("queued", "processing", "pending", "running", "in_progress") and t.get("id") not in known_tids:
                    srv_tasks.append(t)
    except Exception:
        pass

    if quick_stop and (len(jobs) + len(srv_tasks)) == 1:
        if jobs:
            j = jobs[0]
            _cancel_job(j, chat_id)
            txt = f"🛑 Menghentikan proses: <b>{_esc(j['title'])}</b>..."
        else:
            t = srv_tasks[0]
            _cancel_server_task(t["id"], chat_id)
            txt = f"🛑 Menghentikan tugas server: <code>{t['id']}</code>..."
        send_text(chat_id, txt, reply_to=msg_id, reply_markup=_back_menu_markup(), parse_mode="HTML")
        return

    if not jobs and not srv_tasks:
        txt = "ℹ️ Tidak ada proses yang sedang berjalan saat ini."
        markup = _back_menu_markup()
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, txt, reply_markup=markup)
        else:
            send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup)
        return

    lines = ["🛑 <b>Proses yang Sedang Berjalan</b>\n"]
    rows = []
    for j in jobs[:8]:
        elapsed = max(0, int(time.time()) - int(j.get("started_at") or time.time()))
        lines.append(f"• <b>{_esc(j['title'])}</b> ({elapsed}d)" + (f" [<code>{j['task_id']}</code>]" if j.get("task_id") else ""))
        rows.append([{"text": f"🛑 Stop: {j['title'][:24]}", "callback_data": f"stop_job:{j['id']}"}])
    for t in srv_tasks[:6]:
        tid = t["id"]
        pr = str(t.get("prompt") or tid)[:28]
        lines.append(f"• <code>{tid}</code> — {_esc(pr)} ({t.get('status')})")
        rows.append([{"text": f"🛑 Stop Task: {tid[-8:]}", "callback_data": f"stop_srv:{tid}"}])

    rows.append([{"text": "🛑 Stop Semua Proses", "callback_data": "stop_all"}])
    rows.append([{"text": "🔄 Refresh", "callback_data": "act:stop_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    txt = "\n".join(lines)
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, txt, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def handle_my_billing(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    uid = _sid(chat_id)
    if bot_access.is_admin(uid):
        handle_billing_menu(chat_id, msg_id=msg_id, edit_msg_id=edit_msg_id)
        return
    rec = bot_access.get_user(uid) or {"user_id": uid, "effective_status": "pending"}
    eff = rec.get("effective_status")
    st_lbl = {"approved": "🟢 Aktif", "pending": "🟡 Menunggu", "expired": "⌛ Habis", "blocked": "⛔ Diblokir"}.get(eff, eff)
    rem_txt = bot_access.format_remaining(rec.get("expires_at")) if eff == "approved" else "Tidak aktif"
    exp_txt = bot_access.format_ts(rec.get("expires_at")) if rec.get("expires_at") is not None else ("Permanen" if eff == "approved" else "-")
    text = (
        "💳 <b>Status Billing & Sesi Anda</b>\n\n"
        f"• User ID: <code>{uid}</code>\n"
        f"• Status: <b>{st_lbl}</b>\n"
        f"• Paket Terakhir: <b>{_esc(rec.get('duration_label') or '-')}</b>\n"
        f"• Sisa Durasi: <b>{_esc(rem_txt)}</b>\n"
        f"• Berlaku Hingga: <code>{exp_txt}</code>"
    )
    markup = {
        "inline_keyboard": [
            [{"text": "📨 Minta Perpanjangan ke Admin", "callback_data": f"bill_req:{uid}"}],
            [{"text": "🏠 Menu Utama", "callback_data": "act:menu"}],
        ]
    }
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def handle_billing_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None, page: int = 0):
    if not _is_admin_ctx(chat_id):
        send_text(chat_id, "⛔ Menu ini khusus Admin.", reply_to=msg_id)
        return
    PENDING_ACTION.pop(chat_id, None)
    users = bot_access.list_users()
    c_pend = sum(1 for u in users if u.get("effective_status") == "pending")
    c_act = sum(1 for u in users if u.get("effective_status") == "approved")
    c_exp = sum(1 for u in users if u.get("effective_status") == "expired")
    c_blk = sum(1 for u in users if u.get("effective_status") == "blocked")

    per_page = 8
    total_pages = max(1, (len(users) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = users[page * per_page : (page + 1) * per_page]

    rows = []
    icon_map = {"pending": "🟡", "approved": "🟢", "expired": "⌛", "blocked": "⛔"}
    for u in chunk:
        uid = u["user_id"]
        eff = u.get("effective_status")
        ic = icon_map.get(eff, "•")
        name = (u.get("full_name") or u.get("username") or str(uid))[:16]
        if eff == "approved":
            tail = "Permanen" if u.get("expires_at") is None else bot_access.format_remaining(u.get("expires_at"))
        elif eff == "pending":
            tail = "Pending"
        elif eff == "expired":
            tail = "Habis"
        else:
            tail = "Blokir"
        rows.append([{"text": f"{ic} {name} ({uid}) • {tail[:14]}", "callback_data": f"bill_user:{uid}"}])

    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Prev", "callback_data": f"bill_page:{page - 1}"})
    if page + 1 < total_pages:
        nav.append({"text": "Next ➡️", "callback_data": f"bill_page:{page + 1}"})
    if nav:
        rows.append(nav)
    rows.append([
        {"text": "➕ Tambah User ID Manual", "callback_data": "bill_add_manual"},
        {"text": "🔄 Refresh", "callback_data": f"bill_page:{page}"},
    ])
    rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])

    text = (
        "💳 <b>Kelola Billing & Persetujuan Akses</b>\n\n"
        f"• Admin Permanen: <code>{bot_access.get_admin_id()}</code>\n"
        f"• Total User Lain: <b>{len(users)}</b> "
        f"(🟡 {c_pend} | 🟢 {c_act} | ⌛ {c_exp} | ⛔ {c_blk})\n\n"
        + ("Klik nama user di bawah untuk menyetujui, mengubah durasi, memperpanjang, atau memblokir:" if users else "Belum ada user Telegram lain yang membuka bot ini.")
    )
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def handle_billing_user(chat_id: int, target_uid: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    if not _is_admin_ctx(chat_id):
        send_text(chat_id, "⛔ Menu ini khusus Admin.", reply_to=msg_id)
        return
    PENDING_ACTION.pop(chat_id, None)
    rec = bot_access.get_user(target_uid)
    if not rec:
        handle_billing_menu(chat_id, msg_id=msg_id, edit_msg_id=edit_msg_id)
        return
    eff = rec.get("effective_status")
    st_lbl = {
        "pending": "🟡 Menunggu Persetujuan",
        "approved": "🟢 Aktif",
        "expired": "⌛ Masa Aktif Habis",
        "blocked": "⛔ Diblokir",
    }.get(eff, eff)
    rem_txt = bot_access.format_remaining(rec.get("expires_at")) if eff == "approved" else "-"
    exp_txt = bot_access.format_ts(rec.get("expires_at")) if eff == "approved" else "-"
    seen_txt = bot_access.format_ts(rec.get("last_seen")) if rec.get("last_seen") else "Belum pernah chat"

    text = (
        "👤 <b>Detail Akses & Billing User</b>\n\n"
        f"• User: {_user_display_html(rec)}\n"
        f"• Status: <b>{st_lbl}</b>\n"
        f"• Paket Terakhir: <b>{_esc(rec.get('duration_label') or '-')}</b>\n"
        f"• Sisa Durasi: <b>{_esc(rem_txt)}</b>\n"
        f"• Berakhir: <code>{exp_txt}</code>\n"
        f"• Terakhir Aktif: <code>{seen_txt}</code>\n\n"
        "Pilih <b>Set Durasi Baru</b> (ganti dari sekarang) atau <b>Tambah Durasi</b> (tambahkan ke sisa waktu):"
    )
    uid = rec["user_id"]
    rows = [
        [
            {"text": "⏱ Set 1 Jam", "callback_data": f"bill_set:{uid}:1j"},
            {"text": "⏱ Set 6 Jam", "callback_data": f"bill_set:{uid}:6j"},
            {"text": "📅 Set 1 Hari", "callback_data": f"bill_set:{uid}:1h"},
        ],
        [
            {"text": "📅 Set 3 Hari", "callback_data": f"bill_set:{uid}:3h"},
            {"text": "📅 Set 7 Hari", "callback_data": f"bill_set:{uid}:7h"},
            {"text": "📅 Set 30 Hari", "callback_data": f"bill_set:{uid}:30h"},
        ],
        [
            {"text": "♾ Permanen", "callback_data": f"bill_set:{uid}:perm"},
            {"text": "✏️ Set Durasi Custom", "callback_data": f"bill_custom:{uid}"},
        ],
        [
            {"text": "➕ +1 Hari", "callback_data": f"bill_add:{uid}:1h"},
            {"text": "➕ +7 Hari", "callback_data": f"bill_add:{uid}:7h"},
            {"text": "✏️ Tambah Custom", "callback_data": f"bill_add_custom:{uid}"},
        ],
        [
            {"text": "⛔ Blokir / Cabut Akses", "callback_data": f"bill_block:{uid}"},
            {"text": "🗑 Hapus Data", "callback_data": f"bill_del:{uid}"},
        ],
        [
            {"text": "⬅️ Daftar User", "callback_data": "act:bill_menu"},
            {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
        ],
    ]
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _send_main_menu_for(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    send_main_menu(chat_id, msg_id=msg_id, edit_msg_id=edit_msg_id)


def send_main_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION.pop(chat_id, None)
    uid = _sid(chat_id)
    if bot_access.is_admin(uid):
        banner = f"👑 Status: <b>Admin Permanen Full Akses</b> (<code>{uid}</code>)"
    else:
        rec = bot_access.get_user(uid) or {}
        rem = bot_access.format_remaining(rec.get("expires_at"))
        exp = bot_access.format_ts(rec.get("expires_at"))
        banner = f"💳 Billing Aktif: <b>{_esc(rem)}</b> (s/d <code>{exp}</code>)"
    text = (
        "✨ <b>MUSE2API CONTROL PANEL</b> ✨\n"
        f"{banner}\n\n"
        "Pilih fitur lewat tombol di bawah, atau langsung kirim teks / foto untuk chat dengan <b>Muse AI</b>."
    )
    markup = _main_menu_markup(chat_id)
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _get_server_version() -> str:
    try:
        vpath = os.path.join(CFG.base_dir, "version.json")
        with open(vpath, encoding="utf-8") as f:
            return json.load(f).get("version") or "-"
    except Exception:
        return "-"


def _get_ip_info() -> dict:
    local_ip = "-"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
    except Exception:
        pass

    pub_ip = "-"
    country = ""
    isp = ""
    try:
        r = requests.get("https://ipwho.is/", timeout=6)
        if r.ok:
            d = r.json()
            if d.get("success", True) and d.get("ip"):
                pub_ip = d.get("ip")
                country = ", ".join(x for x in (d.get("city"), d.get("country")) if x)
                isp = (d.get("connection") or {}).get("isp") or d.get("isp") or ""
    except Exception:
        pass
    if pub_ip == "-":
        try:
            r = requests.get("https://api.ipify.org?format=json", timeout=5)
            if r.ok:
                pub_ip = r.json().get("ip") or "-"
        except Exception:
            pass
    return {"local_ip": local_ip, "public_ip": pub_ip, "location": country, "isp": isp}


def handle_ip(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    info = _get_ip_info()
    lines = [
        "🌐 <b>Informasi IP Server</b>\n",
        f"• IP Publik: <code>{info['public_ip']}</code>",
        f"• IP Lokal: <code>{info['local_ip']}</code>",
    ]
    if info["location"]:
        lines.append(f"• Lokasi: {info['location']}")
    if info["isp"]:
        lines.append(f"• ISP: {info['isp']}")
    text = "\n".join(lines)
    markup = {
        "inline_keyboard": [
            [
                {"text": "🔄 Refresh IP", "callback_data": "act:ip"},
                {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
            ]
        ]
    }
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def handle_status(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    try:
        h = requests.get(f"{API_BASE}/healthz", timeout=10).json()
        s = requests.get(f"{API_BASE}/admin/status", headers=_auth_headers(), timeout=10).json()
        stats = s.get("stats") or {}
        tasks = s.get("tasks") or []
        active_tasks = sum(1 for t in tasks if t.get("status") in ("queued", "running", "in_progress"))
        ip_info = _get_ip_info()
        healthy_ok = h.get("status") == "ok" or bool(h.get("ok"))
        text = (
            "📊 <b>Status Server muse2api</b>\n\n"
            f"• Kesehatan: {'🟢 OK' if healthy_ok else '🔴 ERR'}\n"
            f"• Versi: <code>{_get_server_version()}</code>\n"
            f"• Browser Chromium: {'🟢 Aktif' if s.get('browser_running') else '🟡 Idle'}\n"
            f"• Akun Sehat: <b>{stats.get('healthy', 0)}/{stats.get('total', 0)}</b>\n"
            f"• Tugas Aktif: <b>{active_tasks}</b> | Media: <b>{s.get('media_count', 0)}</b>\n"
            f"• IP Publik: <code>{ip_info['public_ip']}</code>"
            + (f" ({ip_info['location']})" if ip_info["location"] else "")
        )
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, text, reply_markup=_back_menu_markup(), parse_mode="HTML")
        else:
            send_text(chat_id, text, reply_to=msg_id, reply_markup=_back_menu_markup(), parse_mode="HTML")
    except Exception as exc:
        err = f"❌ Gagal menghubungi muse2api ({API_BASE}): {exc}"
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, err, reply_markup=_back_menu_markup())
        else:
            send_text(chat_id, err, reply_to=msg_id, reply_markup=_back_menu_markup())


def _is_region_restricted_account(acc: dict) -> bool:
    if acc.get("region_restricted"):
        return True
    txt = f"{acc.get('note') or ''} {acc.get('video_cooldown_reason') or ''}"
    return bool(re.search(
        r"REGION_RESTRICTED|国家/地区暂不支持|不支持视频生成|"
        r"region.*not\s+(?:available|supported)|"
        r"(?:menolak|dibatasi|tidak|belum)[^\n]{0,120}(?:negara|wilayah)",
        txt,
        re.I,
    ))


def _is_relogin_needed_account(acc: dict) -> bool:
    return acc.get("ok") is False and not _is_region_restricted_account(acc)


def _global_admin_headers() -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if CFG.api_key:
        h["Authorization"] = f"Bearer {CFG.api_key}"
    return h


def _get_problem_accounts(chat_id: int | None = None, include_all_for_admin: bool = False) -> tuple[list[dict], list[dict]]:
    try:
        hdrs = _global_admin_headers() if (include_all_for_admin and chat_id is not None and _is_admin_ctx(chat_id)) else _auth_headers(chat_id)
        ar = requests.get(f"{API_BASE}/admin/accounts", headers=hdrs, timeout=10)
        if ar.ok:
            accs = ar.json().get("accounts") or []
            reg = [a for a in accs if _is_region_restricted_account(a)]
            err = [a for a in accs if _is_relogin_needed_account(a)]
            return reg, err
    except Exception:
        pass
    return [], []


def _get_region_restricted_accounts(chat_id: int | None = None, include_all_for_admin: bool = False) -> list[dict]:
    return _get_problem_accounts(chat_id, include_all_for_admin=include_all_for_admin)[0]


def _build_problem_accounts_alert(
    restricted_accs: list[dict],
    err_accs: list[dict] | None = None,
    include_extra_buttons: list[list[dict]] | None = None,
) -> tuple[str, dict]:
    err_list = list(err_accs or [])
    blocks: list[str] = []
    if restricted_accs:
        acc_lines = "\n".join(
            f"• <b>{html.escape(str(a.get('label') or a.get('id')))}</b> (<code>{a.get('id')}</code>)"
            for a in restricted_accs[:10]
        )
        blocks.append(f"🚫 <b>Akun terkena pembatasan region ({len(restricted_accs)}):</b>\n{acc_lines}")
    if err_list:
        err_lines = "\n".join(
            f"• <b>{html.escape(str(a.get('label') or a.get('id')))}</b> (<code>{a.get('id')}</code>)"
            + (f" — <i>{html.escape(str(a.get('note') or '')[:60])}</i>" if a.get("note") else "")
            for a in err_list[:10]
        )
        blocks.append(f"🔴 <b>Akun error / perlu login ulang ({len(err_list)}):</b>\n{err_lines}")
    if blocks:
        extra = "\n\n" + "\n\n".join(blocks) + "\n💡 <i>Saran hapus akun: hapus akun bermasalah di bawah (atau ganti server VPN untuk blokir region).</i>"
    else:
        extra = "\n\n💡 <i>Saran: hapus akun yang bermasalah di menu Akun atau ganti server VPN.</i>"

    rows: list[list[dict]] = []
    for a in restricted_accs[:3]:
        aid = a.get("id") or ""
        lbl = str(a.get("label") or aid)
        rows.append([
            {"text": f"🗑 Hapus {lbl[:14]}", "callback_data": f"del_acc:{aid}"},
            {"text": "🛡 Abaikan Flag", "callback_data": f"clr_reg:{aid}"},
        ])
    for a in err_list[:3]:
        aid = a.get("id") or ""
        lbl = str(a.get("label") or aid)
        rows.append([
            {"text": f"🗑 Hapus ERR {lbl[:12]}", "callback_data": f"del_acc:{aid}"},
        ])
    bulk_row: list[dict] = []
    if len(restricted_accs) > 1 or (restricted_accs and err_list):
        bulk_row.append({"text": f"🗑 Hapus Region ({len(restricted_accs)})", "callback_data": "del_acc_region"})
    if len(err_list) > 1 or (restricted_accs and err_list):
        bulk_row.append({"text": f"🗑 Hapus ERR ({len(err_list)})", "callback_data": "del_acc_err"})
    if bulk_row:
        rows.append(bulk_row)
    if restricted_accs and err_list:
        rows.append([{"text": f"🗑 Hapus Semua Bermasalah ({len(restricted_accs) + len(err_list)})", "callback_data": "del_acc_problem"}])
    if len(restricted_accs) > 1:
        rows.append([{"text": "🛡 Abaikan Semua Flag Region", "callback_data": "clr_acc_region"}])
    if include_extra_buttons:
        rows.extend(include_extra_buttons)
    else:
        rows.append([{"text": "👥 Daftar Akun", "callback_data": "act:accounts"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    return extra, {"inline_keyboard": rows}


def _build_region_restricted_alert(restricted_accs: list[dict], include_extra_buttons: list[list[dict]] | None = None) -> tuple[str, dict]:
    return _build_problem_accounts_alert(restricted_accs, [], include_extra_buttons=include_extra_buttons)


def _notify_new_problem_accounts(
    chat_id: int,
    before_reg_ids: set[str],
    before_err_ids: set[str],
    label: str = "Video",
    failed: bool = False,
):
    is_adm = _is_admin_ctx(chat_id)
    cur_reg, cur_err = _get_problem_accounts(chat_id, include_all_for_admin=is_adm)
    new_reg = [a for a in cur_reg if a.get("id") not in before_reg_ids]
    new_err = [a for a in cur_err if a.get("id") not in before_err_ids]
    if not (new_reg or new_err):
        return
    extra, markup = _build_problem_accounts_alert(new_reg, new_err)
    head = (
        f"⚠️ <b>Laporan Akun Bermasalah ({html.escape(label)} gagal):</b>"
        if failed
        else f"⚠️ <b>Info Failover ({html.escape(label)} berhasil memakai akun lain):</b>"
    )
    msg = f"{head}{extra}"
    try:
        send_text(chat_id, msg, reply_markup=markup, parse_mode="HTML")
    except Exception:
        pass
    adm_id = bot_access.get_admin_id()
    if adm_id and adm_id != _sid(chat_id):
        try:
            send_text(adm_id, msg, reply_markup=markup, parse_mode="HTML")
        except Exception:
            pass


def _format_cooldown_tag(acc: dict, now: float | None = None) -> str:
    cur = now if now is not None else time.time()
    until = int(acc.get("video_cooldown_until") or 0)
    if until <= cur:
        return ""
    reason = f"{acc.get('video_cooldown_reason') or ''} {acc.get('note') or ''}".lower()
    if "7 hari" in reason or "7-day" in reason or "weekly" in reason or "mingguan" in reason:
        return f" ⏳Parkir7h({time.strftime('%d/%m %H:%M', time.localtime(until))})"
    return f" ⏳Cooldown({time.strftime('%H:%M', time.localtime(until))})"


def _health_check_enabled() -> bool:
    return os.environ.get("MUSE2API_AUTO_HEALTH_CHECK", "1").strip() != "0"


def _run_account_health_check(force_notify: bool = False, notify_chat_id: int | None = None) -> str:
    """Jalankan keepalive + audit jumlah akun sehat & blokir region."""
    try:
        requests.post(f"{API_BASE}/admin/accounts/keepalive-all", headers=_global_admin_headers(), timeout=120)
    except Exception:
        pass
    try:
        r = requests.get(f"{API_BASE}/admin/accounts", headers=_global_admin_headers(), timeout=20)
        r.raise_for_status()
        accs = r.json().get("accounts") or []
    except Exception as exc:
        msg = f"❌ Gagal cek kesehatan akun: {exc}"
        if force_notify and notify_chat_id:
            send_text(notify_chat_id, msg)
        return msg

    now = time.time()
    total = len(accs)
    reg_accs = [a for a in accs if _is_region_restricted_account(a)]
    err_accs = [a for a in accs if _is_relogin_needed_account(a)]
    cooling_accs = [a for a in accs if (a.get("video_cooldown_until") or 0) > now and a not in reg_accs]
    ready_video = [
        a for a in accs
        if a.get("enabled", True) and a.get("ok") is not False
        and not _is_region_restricted_account(a)
        and (a.get("video_cooldown_until") or 0) <= now
    ]
    summary = (
        f"🩺 <b>Laporan Kesehatan Akun muse2api</b>\n\n"
        f"• Total akun: <b>{total}</b>\n"
        f"• Siap video sekarang: <b>{len(ready_video)}</b>\n"
        f"• Parkir / Cooldown: <b>{len(cooling_accs)}</b>\n"
        f"• Perlu Login Ulang (ERR): <b>{len(err_accs)}</b>\n"
        f"• Blokir Region: <b>{len(reg_accs)}</b>"
    )
    if reg_accs or err_accs:
        extra_prob, prob_markup = _build_problem_accounts_alert(
            reg_accs,
            err_accs,
            include_extra_buttons=[[{"text": "👥 Kelola Akun", "callback_data": "act:accounts"}]],
        )
        summary += extra_prob
        rows = prob_markup["inline_keyboard"]
    else:
        rows = [[{"text": "👥 Kelola Akun", "callback_data": "act:accounts"}]]
    needs_attention = bool(err_accs or reg_accs or (total > 0 and len(ready_video) <= 1))
    target_cid = notify_chat_id or (bot_access.get_admin_id() if (force_notify or needs_attention) else 0)
    if target_cid:
        try:
            send_text(target_cid, summary, reply_markup={"inline_keyboard": rows}, parse_mode="HTML")
        except Exception:
            pass
    return summary


_HEALTH_SCHED_LOCK = threading.Lock()
_HEALTH_SCHED_STARTED = False


def _start_health_scheduler():
    global _HEALTH_SCHED_STARTED
    with _HEALTH_SCHED_LOCK:
        if _HEALTH_SCHED_STARTED:
            return
        _HEALTH_SCHED_STARTED = True
    interval = max(1800, int(os.environ.get("MUSE2API_HEALTH_CHECK_INTERVAL_SEC", "14400") or 14400))

    def _loop():
        time.sleep(120)
        while True:
            try:
                if _health_check_enabled():
                    with _STATE_LOCK:
                        busy = bool(ACTIVE_JOBS)
                    if not busy:
                        _run_account_health_check(force_notify=False)
            except Exception:
                pass
            time.sleep(interval)

    threading.Thread(target=_loop, daemon=True, name="muse-health-sched").start()


def handle_accounts(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    rows = [
        [
            {"text": "🔐 Tambah / Login Akun", "callback_data": "act:login_prompt"},
            {"text": "📧 Buat Email Baru", "callback_data": "act:newmail"},
        ]
    ]
    try:
        r = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=15)
        r.raise_for_status()
        accs = r.json().get("accounts") or []
        if not accs:
            rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
            markup = {"inline_keyboard": rows}
            msg = "👥 <b>Daftar Akun muse2api</b>\n\nBelum ada akun tersimpan. Klik tombol di bawah untuk login otomatis."
            if edit_msg_id:
                edit_text(chat_id, edit_msg_id, msg, reply_markup=markup, parse_mode="HTML")
            else:
                send_text(chat_id, msg, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
            return
        lines = [f"👥 <b>Daftar Akun muse2api ({len(accs)} akun)</b>\n"]
        del_btns = []
        region_restricted_accs = []
        err_relogin_accs = []
        now_ts = time.time()
        for idx, a in enumerate(accs):
            aid = a.get("id") or ""
            label = a.get("label") or aid
            st = "🟢 OK" if a.get("ok") else ("🔴 ERR" if a.get("ok") is False else "🟡 BARU")
            is_reg = _is_region_restricted_account(a)
            is_err = _is_relogin_needed_account(a)
            if is_reg:
                st = "🚫 Region Terbatas"
                region_restricted_accs.append(a)
            elif is_err:
                err_relogin_accs.append(a)
            cd = _format_cooldown_tag(a, now_ts)
            px = " 🌐Proxy" if (a.get("proxy") or {}).get("server") else ""
            if idx < 35:
                lines.append(
                    f"• <b>{html.escape(str(label))}</b> (<code>{aid}</code>) — {st}{cd}{px} | 24h video: <code>{a.get('video_24h_count', 0)}</code>"
                )
            if is_reg or is_err or len(del_btns) < 30:
                del_btns.append({"text": f"🗑 Hapus {str(label)[:14]}", "callback_data": f"del_acc:{aid}"})
        if len(accs) > 35:
            lines.append(f"<i>... dan {len(accs) - 35} akun lainnya.</i>")
        other_restricted = []
        other_err = []
        if _is_admin_ctx(chat_id):
            own_reg_ids = {a.get("id") for a in region_restricted_accs}
            own_err_ids = {a.get("id") for a in err_relogin_accs}
            all_reg, all_err = _get_problem_accounts(chat_id, include_all_for_admin=True)
            other_restricted = [a for a in all_reg if a.get("id") not in own_reg_ids]
            other_err = [a for a in all_err if a.get("id") not in own_err_ids]
        combined_reg = region_restricted_accs + other_restricted
        combined_err = err_relogin_accs + other_err
        total_reg = len(combined_reg)
        total_err = len(combined_err)
        if total_reg or total_err:
            lines.append("\n💡 <b>Saran Hapus Akun Bermasalah:</b>")
            if total_reg:
                reg_preview = "\n".join(
                    f"  - 🚫 <b>{html.escape(str(a.get('label') or a.get('id')))}</b> (<code>{a.get('id')}</code>)"
                    + (f" [User: <code>{a.get('owner_id')}</code>]" if a.get("owner_id") else "")
                    for a in combined_reg[:10]
                )
                lines.append(f"⚠️ <b>{total_reg} akun blokir region video:</b>\n{reg_preview}")
            if total_err:
                err_preview = "\n".join(
                    f"  - 🔴 <b>{html.escape(str(a.get('label') or a.get('id')))}</b> (<code>{a.get('id')}</code>)"
                    + (f" [User: <code>{a.get('owner_id')}</code>]" if a.get("owner_id") else "")
                    for a in combined_err[:10]
                )
                lines.append(f"🔴 <b>{total_err} akun error / perlu login ulang:</b>\n{err_preview}")
            saran_row: list[dict] = []
            if total_reg:
                saran_row.append({"text": f"🗑 Hapus {total_reg} Region", "callback_data": "del_acc_region"})
            if total_err:
                saran_row.append({"text": f"🗑 Hapus {total_err} Perlu Login", "callback_data": "del_acc_err"})
            rows.append(saran_row)
            if total_reg and total_err:
                rows.append([
                    {"text": f"🗑 Hapus Semua Bermasalah ({total_reg + total_err})", "callback_data": "del_acc_problem"},
                    {"text": "🛡 Abaikan Flag Region", "callback_data": "clr_acc_region"},
                ])
            elif total_reg:
                rows.append([{"text": "🛡 Abaikan Flag Region", "callback_data": "clr_acc_region"}])
        if _is_admin_ctx(chat_id):
            rows.append([
                {"text": "🩺 Cek Kesehatan Semua", "callback_data": "act:accounts_check_all"},
                {"text": f"⏱ Auto-Cek: {'ON' if _health_check_enabled() else 'OFF'}", "callback_data": "act:health_auto_toggle"},
            ])
        for i in range(0, len(del_btns), 2):
            rows.append(del_btns[i : i + 2])
        rows.append([{"text": "🗑 Hapus Semua Akun", "callback_data": "del_acc_all_confirm"}])
        rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
        markup = {"inline_keyboard": rows}
        txt = "\n".join(lines)
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, txt, reply_markup=markup, parse_mode="HTML")
        else:
            send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
        markup = {"inline_keyboard": rows}
        err = f"❌ Gagal mengambil daftar akun: {exc}"
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, err, reply_markup=markup)
        else:
            send_text(chat_id, err, reply_to=msg_id, reply_markup=markup)


def _save_env_var(key: str, value: str):
    env_path = os.path.join(CFG.base_dir, ".env")
    lines: list[str] = []
    if os.path.isfile(env_path):
        with open(env_path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    found = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith(f"{key}="):
            new_lines.append(f"{key}={value}")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(f"{key}={value}")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(new_lines) + "\n")
    if value:
        os.environ[key] = value
    else:
        os.environ.pop(key, None)


def _format_proxy_label(proxy: dict | None) -> str:
    if not proxy or not proxy.get("server"):
        return "Tidak ada"
    pub = public_proxy(proxy) or proxy
    srv = pub.get("server") or ""
    usr = pub.get("username") or ""
    return f"{srv} (user: {usr})" if usr else srv


def handle_ovpn_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    up, iface = vpn_ovpn.is_connected()
    profiles = vpn_ovpn.list_profiles()
    st = vpn_ovpn.get_state()
    auto_on = bool(st.get("auto_reconnect", True))
    paused = bool(st.get("manual_disconnect", False))
    last_prof = st.get("last_profile") or "(belum ada)"
    ip_info = _get_ip_info()
    status_line = f"🟢 Terhubung (<code>{iface}</code>)" if up else "⚪ Tidak aktif"
    auto_line = "⏸ Dijeda (diputus manual)" if (auto_on and paused) else ("🟢 AKTIF" if auto_on else "🔴 NONAKTIF")
    text = (
        "🛡 <b>VPN OpenVPN (.ovpn)</b>\n\n"
        f"• Status: {status_line}\n"
        f"• Auto-Reconnect: <b>{auto_line}</b>\n"
        f"• Profil Terakhir: <code>{html.escape(last_prof)}</code>\n"
        f"• IP Publik: <code>{ip_info['public_ip']}</code>"
        + (f" ({ip_info['location']})" if ip_info["location"] else "")
        + f"\n• Profil tersimpan: <b>{len(profiles)}</b>\n\n"
        "<i>Jika Auto-Reconnect aktif, VPN otomatis menyala lagi saat terputus atau sesudah laptop restart. Kirim file .ovpn untuk menambah profil.</i>"
    )
    rows = []
    if up:
        pass
    rows.append([{
        "text": "🌐 Multi-VPN Proxy (Pro / Banyak IP)",
        "callback_data": "act:mvpn_menu",
    }])
    rows.append([{
        "text": f"🔄 Auto-Reconnect: {'ON ✅' if auto_on else 'OFF ❌'}",
        "callback_data": "act:ovpn_auto_toggle",
    }])
    for p in profiles[:10]:
        rows.append([{"text": f"⚡ Hubungkan {p}", "callback_data": f"ovpn_conn:{p}"}])
    ctrl = [
        {"text": "📤 Upload .ovpn", "callback_data": "act:ovpn_upload"},
        {"text": "🔑 Set User/Pass", "callback_data": "act:ovpn_auth"},
    ]
    if up:
        ctrl.append({"text": "🔌 Putuskan VPN", "callback_data": "act:ovpn_disc"})
    rows.append(ctrl)
    if profiles:
        rows.append([{"text": "🗑 Hapus Profil .ovpn", "callback_data": "act:ovpn_del_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    else:
        rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _handle_ovpn_document(chat_id: int, msg_id: int, doc: dict, caption: str):
    fname = doc.get("file_name") or "profile.ovpn"
    try:
        _, raw = _download_tg_file_bytes(doc["file_id"])
        parts = caption.strip().split(maxsplit=1)
        user = parts[0] if len(parts) == 2 else ""
        pwd = parts[1] if len(parts) == 2 else ""
        saved = vpn_ovpn.save_profile(fname, raw, username=user, password=pwd)
        PENDING_ACTION.pop(chat_id, None)
        send_text(
            chat_id,
            f"✅ Profil <code>{saved}</code> berhasil disimpan!"
            + (" (dengan kredensial auth)" if user else ""),
            reply_to=msg_id,
            reply_markup={
                "inline_keyboard": [
                    [{"text": f"⚡ Hubungkan {saved}", "callback_data": f"ovpn_conn:{saved}"}],
                    [{"text": "🛡 Menu VPN", "callback_data": "act:ovpn_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}],
                ]
            },
            parse_mode="HTML",
        )
    except Exception as exc:
        send_text(chat_id, f"❌ Gagal menyimpan file .ovpn: {exc}", reply_to=msg_id)


def _mvpn_panel_content(check_ip: bool = False) -> tuple[str, dict]:
    installed = vpn_proxy_pool.is_installed()
    st = vpn_proxy_pool.get_status(check_ip=check_ip) if installed else {"installed": False, "ok": False, "slots": []}
    slots = st.get("slots") or []
    proxy_count = 0
    total_acc = 0
    try:
        ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=10)
        if ar.ok:
            accs = ar.json().get("accounts") or []
            total_acc = len([a for a in accs if a.get("enabled", True)])
            proxy_count = sum(1 for a in accs if a.get("enabled", True) and (a.get("proxy") or {}).get("server"))
    except Exception:
        pass

    lines = [
        "🌐 <b>Multi-VPN Proxy (ProtonVPN Pro)</b>\n",
        f"• Helper Root: <b>{'✅ Terpasang' if installed else '⚠️ Belum terpasang'}</b>",
        f"• Tunnel Proxy Aktif: <b>{sum(1 for s in slots if s.get('proxy_up'))}/{len(slots)} slot</b>",
        f"• Akun Memakai Proxy: <b>{proxy_count}/{total_acc}</b>",
    ]
    if not installed or (not st.get("ok") and st.get("error")):
        hint = html.escape(str(st.get("error") or vpn_proxy_pool.install_command_hint()))
        lines.append(f"\n⚠️ <b>Setup sekali lewat terminal Linux:</b>\n<code>{hint}</code>")
    elif slots:
        lines.append("\n<b>Daftar Slot Aktif:</b>")
        for s in slots:
            icon = "🟢" if (s.get("vpn_up") and s.get("proxy_up")) else "🔴"
            ip_tag = f" → IP <code>{html.escape(str(s['exit_ip']))}</code>" if s.get("exit_ip") else (
                f" (err: {html.escape(str(s['ip_err']))})" if s.get("ip_err") else ""
            )
            lines.append(
                f"{icon} <b>Slot {s['slot']}</b>: <code>{html.escape(str(s.get('profile') or '-'))}</code>\n"
                f"    Proxy: <code>{html.escape(str(s.get('proxy_url') or ''))}</code>{ip_tag}"
            )
    else:
        lines.append("\n<i>Belum ada tunnel Multi-VPN Proxy yang dinyalakan. Klik tombol di bawah untuk menyalakan 3 atau 4 server .ovpn berbeda sekaligus.</i>")

    rows = [
        [
            {"text": "⚡ Nyalakan 3 Proxy", "callback_data": "mvpn:up:3"},
            {"text": "⚡ Nyalakan 4 Proxy", "callback_data": "mvpn:up:4"},
        ],
        [
            {"text": "🔄 Bagi Proxy ke Semua Akun", "callback_data": "mvpn:assign"},
            {"text": "🧪 Cek IP Keluar", "callback_data": "mvpn:checkip"},
        ],
        [
            {"text": "🧹 Kosongkan Proxy Akun", "callback_data": "mvpn:clear_acc"},
            {"text": "⏹ Matikan Multi-VPN", "callback_data": "mvpn:down"},
        ],
        [
            {"text": "🛡 Menu VPN", "callback_data": "act:ovpn_menu"},
            {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
        ],
    ]
    return "\n".join(lines), {"inline_keyboard": rows}


def handle_mvpn_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None, check_ip: bool = False):
    if not _is_admin_ctx(chat_id):
        send_text(chat_id, "⛔ Hanya admin yang dapat mengatur Multi-VPN Proxy.", reply_to=msg_id)
        return
    txt, markup = _mvpn_panel_content(check_ip=check_ip)
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, txt, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def handle_proxy_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    default_raw = os.environ.get("MUSE2API_DEFAULT_PROXY", "").strip()
    default_disp = _format_proxy_label(parse_proxy_string(default_raw)) if default_raw else "Belum diset"
    proxy_count = 0
    total_acc = 0
    try:
        ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=10)
        if ar.ok:
            accs = ar.json().get("accounts") or []
            total_acc = len(accs)
            proxy_count = sum(1 for a in accs if (a.get("proxy") or {}).get("server"))
    except Exception:
        pass
    text = (
        "🌐 <b>Pengaturan Proxy / VPN (HTTP & SOCKS5)</b>\n\n"
        f"• Proxy Default (Global): <code>{default_disp}</code>\n"
        f"• Akun Memakai Proxy: <b>{proxy_count}/{total_acc}</b>\n\n"
        "<i>Format yang didukung:</i>\n"
        "• <code>socks5://user:pass@ip:port</code>\n"
        "• <code>http://user:pass@ip:port</code>\n"
        "• <code>socks5://ip:port</code> atau <code>ip:port:user:pass</code>"
    )
    markup = {
        "inline_keyboard": [
            [{"text": "🌐 Multi-VPN Proxy (ProtonVPN Pro)", "callback_data": "act:mvpn_menu"}],
            [{"text": "🌐 Pasang Proxy Global (Semua Akun)", "callback_data": "act:proxy_set_all"}],
            [
                {"text": "🎯 Pasang per Akun", "callback_data": "act:proxy_pick_acc"},
                {"text": "🧪 Tes Proxy", "callback_data": "act:proxy_test"},
            ],
            [
                {"text": "🚫 Hapus Semua Proxy", "callback_data": "act:proxy_clear_all"},
                {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
            ],
        ]
    }
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _apply_proxy_all(chat_id: int, msg_id: int | None, raw_proxy: str):
    try:
        proxy_cfg = parse_proxy_string(raw_proxy)
        if not proxy_cfg or not proxy_cfg.get("server"):
            send_text(chat_id, "❌ Format proxy tidak valid.", reply_to=msg_id, reply_markup=_back_menu_markup())
            return
    except Exception as exc:
        send_text(chat_id, f"❌ Format proxy tidak valid: {exc}", reply_to=msg_id, reply_markup=_back_menu_markup())
        return

    # Simpan ke .env sebagai default untuk login baru
    srv = proxy_cfg["server"]
    if proxy_cfg.get("username"):
        scheme, _, rest = srv.partition("://")
        env_val = f"{scheme}://{proxy_cfg['username']}:{proxy_cfg.get('password', '')}@{rest}"
    else:
        env_val = srv
    _save_env_var("MUSE2API_DEFAULT_PROXY", env_val)

    updated = 0
    errors: list[str] = []
    try:
        ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=15)
        ar.raise_for_status()
        for a in ar.json().get("accounts") or []:
            aid = a["id"]
            pr = requests.patch(
                f"{API_BASE}/admin/accounts/{aid}",
                headers=_auth_headers(),
                json={"proxy": proxy_cfg},
                timeout=15,
            )
            if pr.ok:
                updated += 1
            else:
                errors.append(f"{a.get('label') or aid}: {pr.status_code}")
    except Exception as exc:
        errors.append(str(exc))

    msg = (
        f"✅ <b>Proxy Global Disimpan!</b>\n\n"
        f"• Proxy: <code>{_format_proxy_label(proxy_cfg)}</code>\n"
        f"• Diterapkan ke: <b>{updated} akun</b> (otomatis juga untuk /login baru)"
    )
    if errors:
        msg += f"\n⚠️ Sebagian gagal: {', '.join(errors[:3])}"
    send_text(
        chat_id,
        msg,
        reply_to=msg_id,
        reply_markup={
            "inline_keyboard": [
                [{"text": "🧪 Tes Proxy Sekarang", "callback_data": "act:proxy_test"}],
                [{"text": "🌐 Menu Proxy", "callback_data": "act:proxy_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}],
            ]
        },
        parse_mode="HTML",
    )


def _apply_proxy_one(chat_id: int, msg_id: int | None, aid: str, raw_proxy: str):
    try:
        proxy_cfg = parse_proxy_string(raw_proxy)
        if not proxy_cfg or not proxy_cfg.get("server"):
            send_text(chat_id, "❌ Format proxy tidak valid.", reply_to=msg_id, reply_markup=_back_menu_markup())
            return
        pr = requests.patch(
            f"{API_BASE}/admin/accounts/{aid}",
            headers=_auth_headers(),
            json={"proxy": proxy_cfg},
            timeout=15,
        )
        if pr.status_code >= 400:
            send_text(chat_id, f"❌ Gagal set proxy ({pr.status_code}): {pr.text[:200]}", reply_to=msg_id)
            return
        send_text(
            chat_id,
            f"✅ Proxy akun <code>{aid}</code> diperbarui:\n<code>{_format_proxy_label(proxy_cfg)}</code>",
            reply_to=msg_id,
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🧪 Tes Proxy", "callback_data": "act:proxy_test"}, {"text": "🌐 Menu Proxy", "callback_data": "act:proxy_menu"}]
                ]
            },
            parse_mode="HTML",
        )
    except Exception as exc:
        send_text(chat_id, f"❌ Error set proxy: {exc}", reply_to=msg_id)


def _handle_proxy_test(chat_id: int, edit_msg_id: int | None):
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, "🧪 Sedang mengetes koneksi proxy akun...")
    try:
        ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=15)
        ar.raise_for_status()
        accs = [a for a in (ar.json().get("accounts") or []) if (a.get("proxy") or {}).get("server")]
        if not accs:
            edit_text(
                chat_id,
                edit_msg_id,
                "⚠️ Belum ada akun yang memakai proxy.",
                reply_markup={"inline_keyboard": [[{"text": "🌐 Menu Proxy", "callback_data": "act:proxy_menu"}]]},
            )
            return
        lines = ["🧪 <b>Hasil Tes Proxy</b>\n"]
        for a in accs[:5]:
            aid = a["id"]
            lbl = a.get("label") or aid
            try:
                tr = requests.post(f"{API_BASE}/admin/accounts/{aid}/proxy/test", headers=_auth_headers(), json={}, timeout=25)
                d = tr.json()
                if tr.ok and d.get("proxy_reachable"):
                    lines.append(
                        f"• <b>{lbl}</b>: 🟢 IP Keluar <code>{d.get('exit_ip')}</code> | Sesi: {'OK' if d.get('session_ok') else 'Cek'}"
                    )
                else:
                    lines.append(f"• <b>{lbl}</b>: 🔴 Gagal ({d.get('detail') or d.get('error') or tr.status_code})")
            except Exception as exc:
                lines.append(f"• <b>{lbl}</b>: 🔴 Error ({exc})")
        edit_text(
            chat_id,
            edit_msg_id,
            "\n".join(lines),
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🌐 Menu Proxy", "callback_data": "act:proxy_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]
                ]
            },
            parse_mode="HTML",
        )
    except Exception as exc:
        edit_text(chat_id, edit_msg_id, f"❌ Gagal tes proxy: {exc}", reply_markup=_back_menu_markup())


def _remember_email(chat_id: int, addr: str) -> int:
    addr = (addr or "").strip()
    if not addr:
        return 0
    with _STATE_LOCK:
        sess = _session_state(chat_id)
        rec = [e for e in (sess.get("recent_emails") or []) if e.lower() != addr.lower()]
        rec.insert(0, addr)
        sess["recent_emails"] = rec[:5]
        _save_session_state(chat_id)
    return 0


def _get_recent_email(chat_id: int, idx: int) -> str | None:
    with _STATE_LOCK:
        rec = _session_state(chat_id).get("recent_emails") or []
        if 0 <= idx < len(rec):
            return rec[idx]
    return None


def _handle_mail_inbox(chat_id: int, addr: str, msg_id: int | None = None, edit_msg_id: int | None = None, idx: int = 0):
    addr = (addr or "").strip()
    if not addr:
        send_text(chat_id, "❌ Alamat email tidak ditemukan. Buat email baru di /newmail.", reply_to=msg_id)
        return
    try:
        from auto_login import extract_otp
        client = TempMailClient()
        msgs = client.get_inbox(addr, limit=5) if hasattr(client, "get_inbox") else client.get_messages(addr)
        lines = [f"📥 <b>Inbox: <code>{html.escape(addr)}</code></b>\n"]
        if not msgs:
            lines.append("<i>Belum ada email masuk saat ini.</i>")
        else:
            for m in msgs[:5]:
                subj = str(m.get("subject") or "(Tanpa Subjek)")
                body = str(m.get("body") or m.get("text") or "")
                frm = str(m.get("from") or m.get("sender") or "-")
                otp = extract_otp(subj, body)
                otp_line = f"\n  🔑 OTP: <code>{otp}</code>" if otp else ""
                snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body)).strip()[:140]
                lines.append(
                    f"• <b>{html.escape(subj[:70])}</b>\n"
                    f"  Dari: <code>{html.escape(frm[:45])}</code>{otp_line}\n"
                    f"  <i>{html.escape(snippet)}</i>"
                )
        markup = {
            "inline_keyboard": [
                [
                    {"text": "🔄 Refresh Inbox", "callback_data": f"mail_inbox_i:{idx}"},
                    {"text": "⚡ Login Pakai Email Ini", "callback_data": f"login_i:{idx}"},
                ],
                [
                    {"text": "🎲 Buat Email Baru", "callback_data": "act:newmail"},
                    {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
                ],
            ]
        }
        txt = "\n".join(lines)
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, txt, reply_markup=markup, parse_mode="HTML")
        else:
            send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        err = f"❌ Gagal memuat inbox <code>{html.escape(addr)}</code>: {exc}"
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, err, reply_markup=_back_menu_markup(), parse_mode="HTML")
        else:
            send_text(chat_id, err, reply_to=msg_id, reply_markup=_back_menu_markup(), parse_mode="HTML")


def handle_newmail(chat_id: int, msg_id: int | None = None, arg: str = "", edit_msg_id: int | None = None):
    try:
        client = TempMailClient()
        inbox = client.create_inbox(local_part=arg.strip())
        addr = inbox.get("address") or ""
        idx = _remember_email(chat_id, addr)
        text = (
            "📧 <b>Email Sementara Siap!</b>\n\n"
            f"Alamat: <code>{addr}</code>\n"
            "Inbox: <code>mail.xzm.web.id</code>\n\n"
            "Klik tombol di bawah untuk langsung login ke <b>muse.ai</b> atau memeriksa inbox OTP:"
        )
        markup = {
            "inline_keyboard": [
                [{"text": f"⚡ Login Pakai {addr[:26]}", "callback_data": f"login_i:{idx}"}],
                [
                    {"text": "📥 Cek Inbox OTP", "callback_data": f"mail_inbox_i:{idx}"},
                    {"text": "🎲 Buat Email Lain", "callback_data": "act:newmail"},
                ],
                [{"text": "🏠 Menu Utama", "callback_data": "act:menu"}],
            ]
        }
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
        else:
            send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        err = f"❌ Gagal membuat email di mail.xzm.web.id: {exc}"
        if edit_msg_id:
            edit_text(chat_id, edit_msg_id, err, reply_markup=_back_menu_markup())
        else:
            send_text(chat_id, err, reply_to=msg_id, reply_markup=_back_menu_markup())


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _extract_emails(raw: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in EMAIL_RE.findall(raw or ""):
        low = m.lower()
        if low not in seen:
            seen.add(low)
            out.append(m)
    return out


def handle_login(chat_id: int, msg_id: int | None, arg: str):
    emails = _extract_emails(arg)
    if not emails:
        PENDING_ACTION[chat_id] = "login"
        send_text(
            chat_id,
            "🔐 <b>Login Otomatis muse.ai (Single / Multi)</b>\n\n"
            "Kirimkan <b>1 atau beberapa email</b> sekaligus (pisahkan dengan enter, spasi, atau koma):\n"
            "<code>akun1@xzm.web.id\nakun2@xzm.web.id\nakun3@xzm.web.id</code>",
            reply_to=msg_id,
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
        return

    if len(emails) == 1:
        email = emails[0]
        rest = EMAIL_RE.sub("", arg, count=1).strip()
        label = rest or None
        status_msg_id = send_text(chat_id, f"⏳ Memulai auto-login untuk <code>{email}</code>...", reply_to=msg_id, parse_mode="HTML")
        last_edit = [0.0]

        def progress(txt: str):
            now = time.time()
            if now - last_edit[0] >= 2.5:
                edit_text(chat_id, status_msg_id, f"🔐 <b>Login {email}</b>\n\n{txt}", parse_mode="HTML")
                last_edit[0] = now

        try:
            res = auto_login_muse(email=email, label=label, progress_cb=progress, owner_id=_sid(chat_id))
            acc = res.get("account") or {}
            edit_text(
                chat_id,
                status_msg_id,
                "✅ <b>Login Berhasil!</b>\n\n"
                f"• Email: <code>{email}</code>\n"
                f"• Label: <b>{res.get('label')}</b>\n"
                f"• Cookie: <code>{res.get('cookie_count')}</code> (One-Tap: {'Ya' if res.get('has_one_tap') else 'Tidak'})\n"
                f"• ID Akun: <code>{acc.get('id', '-')}</code>",
                reply_markup=_back_menu_markup(),
                parse_mode="HTML",
            )
        except AutoLoginError as exc:
            edit_text(chat_id, status_msg_id, f"❌ <b>Auto-login gagal:</b>\n{exc}", reply_markup=_back_menu_markup(), parse_mode="HTML")
        except Exception as exc:
            edit_text(chat_id, status_msg_id, f"❌ <b>Error tidak terduga saat login:</b>\n{exc}", reply_markup=_back_menu_markup(), parse_mode="HTML")
        return

    # Multi-login antre berurutan 1 per 1
    total = len(emails)
    job = _new_job(chat_id, "login_multi", f"Multi-Login {total} email")
    states: dict[str, str] = {em: "⏳ Menunggu antrean..." for em in emails}
    status_msg_id = send_text(
        chat_id,
        f"🔐 <b>Multi-Login Antrean ({total} email, 1 per 1)</b>\n\n"
        + "\n".join(f"• <code>{e}</code>: {s}" for e, s in states.items()),
        reply_to=msg_id,
        reply_markup=_stop_job_markup(job),
        parse_mode="HTML",
    )
    last_edit = [0.0]

    def render_status(force: bool = False, markup: dict | None = None):
        now = time.time()
        if not force and now - last_edit[0] < 2.5:
            return
        last_edit[0] = now
        lines = [f"🔐 <b>Multi-Login Antrean ({total} email, 1 per 1)</b>\n"]
        for em in emails:
            lines.append(f"• <code>{em}</code>: {states[em]}")
        use_markup = markup if markup is not None else (_stop_job_markup(job) if not job["cancel_event"].is_set() else None)
        edit_text(chat_id, status_msg_id, "\n".join(lines), reply_markup=use_markup, parse_mode="HTML")

    ok_count = 0
    stopped = False
    try:
        for idx, em in enumerate(emails, 1):
            if job["cancel_event"].is_set():
                stopped = True
                states[em] = "🛑 Dihentikan"
                break
            states[em] = f"🌐 Memproses ({idx}/{total})..."
            render_status(force=True)
            try:
                res = auto_login_muse(
                    email=em,
                    owner_id=_sid(chat_id),
                    progress_cb=lambda m, cur=em, i=idx: (
                        states.__setitem__(cur, f"⏳ ({i}/{total}) {m[:55]}"),
                        render_status(),
                    ),
                )
                states[em] = f"✅ Berhasil (cookie: {res.get('cookie_count')})"
                ok_count += 1
            except Exception as exc:
                states[em] = f"❌ Gagal: {str(exc)[:100]}"
            render_status(force=True)
            if job["cancel_event"].is_set():
                stopped = True
                break
    finally:
        _finish_job(job)

    markup = {
        "inline_keyboard": [
            [
                {"text": "👥 Daftar Akun", "callback_data": "act:accounts"},
                {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
            ]
        ]
    }
    hdr = f"🛑 <b>Multi-Login Dihentikan ({ok_count}/{total} berhasil)</b>\n" if stopped else f"🏁 <b>Multi-Login Selesai ({ok_count}/{total} berhasil)</b>\n"
    lines = [hdr]
    for em in emails:
        lines.append(f"• <code>{em}</code>: {states[em]}")
    edit_text(chat_id, status_msg_id, "\n".join(lines), reply_markup=markup, parse_mode="HTML")


def _translate_muse_error(err: str) -> str:
    s = str(err or "").strip()
    if re.search(r"没有可用账号|没有可用的生成账号", s):
        return "Belum ada akun muse.ai di sesi Anda. Silakan buka menu 🔐 Login Akun (OTP) untuk login terlebih dahulu."
    if re.search(
        r"国家/地区暂不支持|不支持视频生成|country.*not\s+(?:available|supported)|"
        r"region.*not\s+(?:available|supported)|(?:negara|wilayah).*(?:tidak|belum)\s*(?:didukung|tersedia)|"
        r"(?:menolak|dibatasi|tidak|belum)[^\n]{0,120}(?:negara|wilayah)|"
        r"(?:generasi video|fitur video|kanal video)[^\n]{0,80}(?:tidak|belum)\s*tersedia|"
        r"gambar slide/diam|kena batasan region",
        s,
        re.I,
    ):
        return (
            "Wilayah/negara atau akun saat ini dibatasi/tidak didukung untuk fitur video muse.ai.\n"
            "Solusi: ganti ke VPN US yang aktif, pasang proxy negara yang didukung, atau hapus akun yang terkena blokir region."
        )
    if re.search(r"等待生成超时|未出现新的生成结果|timeout", s, re.I):
        return f"Waktu tunggu pembuatan video habis (timeout) sebelum video selesai dirender. Coba ulangi lagi.\nDetail: {s}"
    if re.search(
        r"(?:batas|limit|kuota)[^\n]{0,40}(?:7\s*hari|mingguan|seminggu)|"
        r"(?:7[-\s]*day|weekly)\s*(?:video\s*)?(?:quota|limit|allowance)|7\s*天[^\n]{0,30}(?:额度|限额)",
        s,
        re.I,
    ):
        return f"Batas video 7 hari (mingguan) pada akun habis; akun otomatis diparkir sementara.\nDetail: {s}"
    if re.search(r"额度已耗尽|quota|limit reached", s, re.I):
        return f"Kuota video/media akun habis sementara.\nDetail: {s}"
    if re.search(r"暂时不可用|过载|503|busy", s, re.I):
        return "Server media muse.ai sedang sibuk/overload. Coba lagi beberapa saat."
    if s.startswith("模型未生成媒体，仅返回文本:"):
        detail = s.split(":", 1)[1].strip()
        return f"Model tidak menghasilkan media, hanya membalas teks:\n{detail}"
    return s


VIDEO_VISUAL_STYLES = storyboard.VIDEO_VISUAL_STYLES
_VIDEO_STYLE_MAP = storyboard._VIDEO_STYLE_MAP
_resolve_video_visual_style = storyboard.resolve_visual_style


def _video_opts_for(chat_id: int) -> dict:
    opts = _session_state(chat_id)["video_opts"]
    opts.setdefault("visual_style", "")
    opts.setdefault("voice_gender", "")
    opts.setdefault("voice_age", "")
    opts.setdefault("voice_accent", "")
    return opts


def _video_panel_content(chat_id: int) -> tuple[str, dict]:
    opts = _video_opts_for(chat_id)
    dur = opts["duration"]
    ar = opts["aspect_ratio"]
    mode = opts["video_mode"]
    vstyle = opts.get("visual_style", "")
    style_lbl = _VIDEO_STYLE_MAP.get(vstyle, ("Auto (Bebas)", "", ""))[0]
    voice_desc = storyboard.format_voice_spec(
        opts.get("voice_gender", ""), opts.get("voice_age", ""), opts.get("voice_accent", "")
    )
    voice_short = _voice_summary_short(opts)
    refs = _get_ref_photos(chat_id)
    d_row = [
        {"text": f"{'✅ ' if dur == d else ''}{d}d", "callback_data": f"vopt:dur:{d}"}
        for d in (4, 6, 10, 15, 20, 30)
    ]
    r_row1 = [
        {"text": f"{'✅ ' if ar == r else ''}{r}", "callback_data": f"vopt:ar:{r}"}
        for r in ("16:9", "9:16", "1:1")
    ]
    r_row2 = [
        {"text": f"{'✅ ' if ar == r else ''}{r}", "callback_data": f"vopt:ar:{r}"}
        for r in ("21:9", "4:3", "3:4")
    ]
    s_row1 = [
        {"text": f"{'✅ ' if vstyle == k else ''}{lbl}", "callback_data": f"vopt:style:{k}"}
        for k, lbl in (("", "Auto"), ("2d", "🎨 2D"), ("anime", "🌸 Anime 2D"), ("3d", "🧊 3D CGI"))
    ]
    s_row2 = [
        {"text": f"{'✅ ' if vstyle == k else ''}{lbl}", "callback_data": f"vopt:style:{k}"}
        for k, lbl in (("real", "📷 Realistis"), ("clay", "🧱 Clay"), ("pixel", "👾 Pixel 2D"), ("comic", "✏️ Komik"))
    ]
    m_row = [
        {"text": f"{'✅ ' if mode == m else ''}{lbl}", "callback_data": f"vopt:mode:{m}"}
        for m, lbl in (("", "Normal"), ("edit", "Edit"), ("extend", "Extend"))
    ]
    ref_row = [{"text": f"🖼 Multi-Foto Ref ({len(refs)}/{MAX_REF_PHOTOS})", "callback_data": "act:refbuf:video"}]
    if refs:
        ref_row.append({"text": "🗑 Reset Foto", "callback_data": "act:refbuf_clr:video"})
    text = (
        "🎬 <b>Buat Video (Muse Video 2)</b>\n\n"
        f"• Durasi: <b>{dur} detik</b>\n"
        f"• Rasio: <b>{ar}</b>\n"
        f"• Jenis Visual: <b>{style_lbl}</b>\n"
        f"• Suara / Vokal: <b>{html.escape(voice_desc or 'Bebas (Auto)')}</b>\n"
        f"• Mode: <b>{mode or 'Normal'}</b> | Foto Ref: <b>{len(refs)}/{MAX_REF_PHOTOS}</b>\n\n"
        "Pilih durasi, rasio & jenis visual di bawah lalu kirim <b>prompt / 1–5 foto+caption</b>, atau klik <b>📖 Ambil dari Storyboard</b>:"
    )
    sb_row = [{"text": "📖 Ambil / Lanjut dari Storyboard", "callback_data": "act:video_from_sb"}]
    sbs = storyboard.list_storyboards(owner_id=_sid(chat_id), include_unowned=_is_admin_ctx(chat_id))
    if sbs:
        latest = sbs[0]
        next_ep = next((e for e in (latest.get("episodes") or []) if e.get("status") != "done"), None)
        if next_ep:
            sb_row.append({
                "text": f"⚡ Lanjut Ep {next_ep['num']} ({latest.get('title', 'Serial')[:12]})",
                "callback_data": f"sb_render:{latest['id']}:{next_ep['num']}",
            })
    voice_row = [{"text": f"🎙 Suara: {voice_short}", "callback_data": "vopt:pick:voice"}]
    markup = {"inline_keyboard": [d_row, r_row1, r_row2, s_row1, s_row2, m_row, voice_row, ref_row, sb_row, [{"text": "❌ Batal", "callback_data": "act:cancel"}]]}
    return text, markup


def _get_ref_photos(chat_id: int) -> list[str]:
    with _STATE_LOCK:
        return list(REF_PHOTO_BUFFERS.get(chat_id) or [])


def _add_ref_photo(chat_id: int, image_data_url: str) -> int:
    with _STATE_LOCK:
        buf = list(REF_PHOTO_BUFFERS.get(chat_id) or [])
        if image_data_url and image_data_url not in buf:
            buf.append(image_data_url)
        buf = buf[-MAX_REF_PHOTOS:]
        REF_PHOTO_BUFFERS[chat_id] = buf
        return len(buf)


def _pop_ref_photos(chat_id: int) -> list[str]:
    with _STATE_LOCK:
        return list(REF_PHOTO_BUFFERS.pop(chat_id, []) or [])


def _image_opts_for(chat_id: int) -> dict:
    return _session_state(chat_id)["image_opts"]


def _image_panel_content(chat_id: int) -> tuple[str, dict]:
    ar = _image_opts_for(chat_id)["aspect_ratio"]
    refs = _get_ref_photos(chat_id)
    r_row = [
        {"text": f"{'✅ ' if ar == r else ''}{r}", "callback_data": f"iopt:ar:{r}"}
        for r in ("1:1", "16:9", "9:16", "4:3", "3:4")
    ]
    ref_row = [{"text": f"🖼 Multi-Foto Ref ({len(refs)}/{MAX_REF_PHOTOS})", "callback_data": "act:refbuf:img"}]
    if refs:
        ref_row.append({"text": "🗑 Reset Foto", "callback_data": "act:refbuf_clr:img"})
    text = (
        "🎨 <b>Buat Gambar (Muse Image 2)</b>\n\n"
        f"• Rasio: <b>{ar}</b>\n"
        f"• Foto Referensi: <b>{len(refs)}/{MAX_REF_PHOTOS} foto</b>\n\n"
        "Pilih rasio di bawah, lalu kirimkan <b>prompt teks</b> atau <b>1–5 foto + caption</b>:"
    )
    markup = {"inline_keyboard": [r_row, ref_row, [{"text": "❌ Batal", "callback_data": "act:cancel"}]]}
    return text, markup


def handle_image(
    chat_id: int,
    msg_id: int | None,
    prompt: str,
    image_data_url: str | None = None,
    image_data_urls: list[str] | None = None,
):
    prompt = prompt.strip()
    imgs = [u for u in (image_data_urls or []) if u]
    if image_data_url and image_data_url not in imgs:
        imgs.insert(0, image_data_url)
    if not prompt and not imgs:
        PENDING_ACTION[chat_id] = "img"
        txt, markup = _image_panel_content(chat_id)
        send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
        return
    if not imgs:
        imgs = _pop_ref_photos(chat_id)
    else:
        for extra in _pop_ref_photos(chat_id):
            if extra not in imgs:
                imgs.append(extra)
    imgs = imgs[:MAX_REF_PHOTOS]
    if not prompt and imgs:
        prompt = "Edit atau kembangkan gambar referensi ini"
    ar = _image_opts_for(chat_id)["aspect_ratio"]
    ref_note = f", {len(imgs)} foto ref" if imgs else ""
    status_msg_id = send_text(chat_id, f"🎨 Sedang membuat gambar ({ar}{ref_note})...", reply_to=msg_id)
    send_chat_action(chat_id, "upload_photo")
    try:
        if imgs:
            file_parts = []
            for idx_i, u in enumerate(imgs, 1):
                raw_b64 = u.split(",", 1)[1] if "," in u else u
                img_in = base64.b64decode(raw_b64)
                file_parts.append(("image", (f"ref_{idx_i}.jpg", io.BytesIO(img_in), "image/jpeg")))
            r = requests.post(
                f"{API_BASE}/v1/images/edits",
                headers={"Authorization": f"Bearer {CFG.api_key}"} if CFG.api_key else {},
                data={"model": "muse-image-2.0", "prompt": prompt, "aspect_ratio": ar, "response_format": "b64_json"},
                files=file_parts,
                timeout=CFG.image_timeout + 30,
            )
        else:
            r = requests.post(
                f"{API_BASE}/v1/images/generations",
                headers=_auth_headers(),
                json={"model": "muse-image-2.0", "prompt": prompt, "aspect_ratio": ar, "response_format": "b64_json"},
                timeout=CFG.image_timeout + 30,
            )
        if r.status_code >= 400:
            edit_text(chat_id, status_msg_id, f"❌ Gagal membuat gambar ({r.status_code}): {r.text[:400]}", reply_markup=_back_menu_markup())
            return
        data = (r.json().get("data") or [])
        if not data:
            edit_text(chat_id, status_msg_id, "❌ Respons kosong dari muse2api.", reply_markup=_back_menu_markup())
            return
        item = data[0]
        if item.get("b64_json"):
            img_bytes = base64.b64decode(item["b64_json"])
        elif item.get("url"):
            img_bytes = requests.get(item["url"], timeout=60).content
        else:
            edit_text(chat_id, status_msg_id, "❌ Format hasil gambar tidak dikenali.", reply_markup=_back_menu_markup())
            return
        tg_call(
            "sendPhoto",
            data={
                "chat_id": chat_id,
                "caption": f"🎨 {prompt[:950]}",
                **({"reply_to_message_id": msg_id} if msg_id else {}),
            },
            files={"photo": ("image.png", io.BytesIO(img_bytes), "image/png")},
            timeout=60,
        )
        try:
            tg_call("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})
        except Exception:
            pass
    except Exception as exc:
        edit_text(chat_id, status_msg_id, f"❌ Error membuat gambar: {exc}", reply_markup=_back_menu_markup())


TG_MAX_UPLOAD_BYTES = 47 * 1024 * 1024


def _compress_video_for_telegram(video_bytes: bytes) -> bytes:
    """Kompres MP4 dengan ffmpeg jika melebihi batas upload bot Telegram (50 MB)."""
    if len(video_bytes) <= TG_MAX_UPLOAD_BYTES or not shutil.which("ffmpeg"):
        return video_bytes
    tmp_dir = tempfile.mkdtemp(prefix="tg_vid_")
    in_path = os.path.join(tmp_dir, "in.mp4")
    out_path = os.path.join(tmp_dir, "out.mp4")
    try:
        with open(in_path, "wb") as f:
            f.write(video_bytes)
        for crf in ("28", "32"):
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", in_path,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
                    "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
                    out_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=180,
                check=False,
            )
            if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                if os.path.getsize(out_path) <= TG_MAX_UPLOAD_BYTES or crf == "32":
                    with open(out_path, "rb") as f:
                        return f.read()
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return video_bytes


def _try_gdrive_upload(
    local_path: str | None,
    vid_bytes: bytes | None,
    filename_hint: str = "video.mp4",
    owner_id: int | None = None,
    is_admin: bool = True,
) -> str:
    """Upload file besar ke Google Drive jika remote user terhubung & auto-upload aktif."""
    if not (gdrive_sync.is_connected(owner_id, is_admin) and gdrive_sync.is_auto_upload_enabled(owner_id, is_admin)):
        return ""
    tmp_path = None
    try:
        src = local_path
        if not src or not os.path.isfile(src):
            if not vid_bytes:
                return ""
            tmp_dir = tempfile.mkdtemp(prefix="tg_gd_")
            tmp_path = os.path.join(tmp_dir, os.path.basename(filename_hint or "video.mp4"))
            with open(tmp_path, "wb") as f:
                f.write(vid_bytes)
            src = tmp_path
        res = gdrive_sync.upload_file(
            src,
            remote_name=os.path.basename(filename_hint or src),
            owner_id=owner_id,
            is_admin=is_admin,
        )
        return res.get("url") or f"gdrive:{res.get('remote_path')}"
    except Exception:
        return ""
    finally:
        if tmp_path:
            shutil.rmtree(os.path.dirname(tmp_path), ignore_errors=True)


def _deliver_video_bytes(
    chat_id: int,
    msg_id: int | None,
    status_msg_id: int | None,
    vid_bytes: bytes | None,
    caption: str,
    public_url: str = "",
    done_markup: dict | None = None,
    local_file_path: str | None = None,
) -> bool:
    """Kirim video ke Telegram (kompres jika 47-95 MB, upload Google Drive jika besar/gagal)."""
    if public_url.startswith("/"):
        pub_base = (CFG.public_base or "").rstrip("/")
        if pub_base:
            public_url = f"{pub_base}{public_url}"

    file_size = os.path.getsize(local_file_path) if local_file_path and os.path.isfile(local_file_path) else len(vid_bytes or b"")
    fname_hint = os.path.basename(local_file_path) if local_file_path else (os.path.basename(public_url.split("?")[0]) or "video.mp4")

    uid = _sid(chat_id)
    is_adm = _is_admin_ctx(chat_id)

    # File sangat besar (>95 MB, mis. 300 MB): langsung upload Google Drive + kirim link tanpa mengompres paksa
    if file_size > 95 * 1024 * 1024:
        gd_url = ""
        if gdrive_sync.is_connected(uid, is_adm) and gdrive_sync.is_auto_upload_enabled(uid, is_adm):
            edit_text(
                chat_id,
                status_msg_id,
                f"☁️ Video selesai ({file_size // (1024 * 1024)} MB). Mengunggah ke Google Drive...",
            )
            gd_url = _try_gdrive_upload(local_file_path, vid_bytes, fname_hint, owner_id=uid, is_admin=is_adm)
        parts = [f"✅ <b>Video selesai!</b> Ukuran: <b>{file_size // (1024 * 1024)} MB</b>"]
        if gd_url:
            parts.append(f"☁️ <b>Google Drive:</b> {gd_url}")
        elif not gdrive_sync.is_connected(uid, is_adm):
            parts.append("💡 <i>Hubungkan /gdrive agar video >47 MB otomatis tersimpan ke Google Drive Anda.</i>")
        if public_url:
            parts.append(f"🔗 <b>Unduh Langsung:</b> {public_url}")
        edit_text(
            chat_id,
            status_msg_id,
            "\n\n".join(parts),
            reply_markup=done_markup or _back_menu_markup(),
            parse_mode="HTML",
        )
        return True

    if vid_bytes is None and local_file_path and os.path.isfile(local_file_path):
        with open(local_file_path, "rb") as f:
            vid_bytes = f.read()

    raw_bytes = vid_bytes or b""
    gd_url = ""
    if len(raw_bytes) > TG_MAX_UPLOAD_BYTES:
        if gdrive_sync.is_connected(uid, is_adm) and gdrive_sync.is_auto_upload_enabled(uid, is_adm):
            edit_text(
                chat_id,
                status_msg_id,
                f"☁️ Video selesai ({len(raw_bytes) // (1024 * 1024)} MB). Mengunggah ke Google Drive & mengompres untuk Telegram...",
            )
            gd_url = _try_gdrive_upload(local_file_path, raw_bytes, fname_hint, owner_id=uid, is_admin=is_adm)
        else:
            edit_text(
                chat_id,
                status_msg_id,
                f"🎬 Video selesai ({len(raw_bytes) // (1024 * 1024)} MB). Mengompres agar muat di Telegram...",
            )
        vid_bytes = _compress_video_for_telegram(raw_bytes)

    if len(vid_bytes or b"") > 49 * 1024 * 1024:
        parts = [f"✅ <b>Video selesai!</b> Ukuran ({len(vid_bytes or b'') // (1024 * 1024)} MB) melebihi batas 50 MB Telegram."]
        if gd_url:
            parts.append(f"☁️ <b>Google Drive:</b> {gd_url}")
        if public_url:
            parts.append(f"🔗 <b>Tonton/Unduh:</b> {public_url}")
        edit_text(
            chat_id,
            status_msg_id,
            "\n\n".join(parts),
            reply_markup=done_markup or _back_menu_markup(),
            parse_mode="HTML",
        )
        return True

    full_caption = caption[:900] + (f"\n☁️ GDrive: {gd_url}" if gd_url else "")
    last_upload_err = None
    for attempt in range(3):
        try:
            send_chat_action(chat_id, "upload_video")
            data_payload: dict = {
                "chat_id": chat_id,
                "caption": full_caption[:1000],
                "supports_streaming": True,
            }
            if msg_id:
                data_payload["reply_to_message_id"] = msg_id
            if done_markup:
                data_payload["reply_markup"] = json.dumps(done_markup)
            tg_call(
                "sendVideo",
                data=data_payload,
                files={"video": ("video.mp4", io.BytesIO(vid_bytes or b""), "video/mp4")},
                timeout=300,
            )
            last_upload_err = None
            break
        except Exception as up_exc:
            last_upload_err = up_exc
            time.sleep(2 * (attempt + 1))

    if last_upload_err is not None:
        if not gd_url:
            gd_url = _try_gdrive_upload(local_file_path, raw_bytes, fname_hint, owner_id=uid, is_admin=is_adm)
        parts = [f"⚠️ <b>Video selesai dibuat</b>, tapi gagal diunggah ke Telegram ({last_upload_err})."]
        if gd_url:
            parts.append(f"☁️ <b>Google Drive:</b> {gd_url}")
        if public_url:
            parts.append(f"🔗 <b>Unduh langsung:</b> {public_url}")
        edit_text(
            chat_id,
            status_msg_id,
            "\n\n".join(parts),
            reply_markup=done_markup or _back_menu_markup(),
            parse_mode="HTML",
        )
        return False

    try:
        if status_msg_id:
            tg_call("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})
    except Exception:
        pass
    return True


def _run_video_task_and_wait(
    payload: dict,
    chat_id: int,
    status_msg_id: int | None,
    label: str = "Video",
    on_task_id=None,
    job: dict | None = None,
) -> tuple[bool, dict | bytes | str]:
    """Kirim POST /v1/videos dan polling hingga selesai; kembalikan (ok, detail)."""
    if job and job["cancel_event"].is_set():
        return False, {"cancelled": True, "error": "Proses dihentikan oleh pengguna."}
    init_reg, init_err = _get_problem_accounts(chat_id, include_all_for_admin=_is_admin_ctx(chat_id))
    before_restricted = {a.get("id") for a in init_reg}
    before_err = {a.get("id") for a in init_err}
    r = requests.post(
        f"{API_BASE}/v1/videos",
        headers=_auth_headers(chat_id),
        json=payload,
        timeout=60,
    )
    if r.status_code >= 400:
        return False, {"error": f"Gagal membuat tugas ({r.status_code}): {r.text[:400]}"}
    task = r.json()
    task_id = task.get("id")
    if not task_id:
        return False, {"error": f"Task ID tidak ditemukan: {task}"}
    if job is not None:
        job["task_id"] = task_id
    if on_task_id:
        on_task_id(task_id)
    edit_text(
        chat_id,
        status_msg_id,
        f"🎬 {label} sedang diproses (ID: <code>{task_id}</code>)...",
        reply_markup=_stop_job_markup(job),
        parse_mode="HTML",
    )
    deadline = time.time() + max(1800, CFG.video_timeout * 2)
    while time.time() < deadline:
        if job and job["cancel_event"].wait(5):
            _cancel_server_task(task_id, chat_id)
            return False, {"cancelled": True, "error": "Proses dihentikan oleh pengguna."}
        if not job:
            time.sleep(5)
        st = requests.get(f"{API_BASE}/v1/videos/{task_id}", headers=_auth_headers(chat_id), timeout=20).json()
        status = st.get("status")
        if status in ("completed", "succeeded"):
            send_chat_action(chat_id, "upload_video")
            vid = requests.get(
                f"{API_BASE}/v1/videos/{task_id}/content",
                headers=_auth_headers(chat_id),
                timeout=180,
            )
            vid.raise_for_status()
            _notify_new_problem_accounts(chat_id, before_restricted, before_err, label=label, failed=False)
            return True, {"task": st, "bytes": vid.content}
        if status == "cancelled":
            _notify_new_problem_accounts(chat_id, before_restricted, before_err, label=label, failed=True)
            return False, {"cancelled": True, "task": st, "error": st.get("error") or "Proses dihentikan oleh pengguna."}
        if status in ("failed", "error"):
            _notify_new_problem_accounts(chat_id, before_restricted, before_err, label=label, failed=True)
            return False, {"task": st, "error": st.get("error") or status}
    _notify_new_problem_accounts(chat_id, before_restricted, before_err, label=label, failed=True)
    return False, {"error": f"Timeout menunggu video {task_id}."}


def _format_video_failure(chat_id: int, status_msg_id: int | None, raw_err: str, extra_markup: dict | None = None):
    err_msg = _translate_muse_error(raw_err)
    markup = extra_markup or _back_menu_markup()
    if re.search(
        r"国家/地区暂不支持|不支持视频生成|country.*not\s+(?:available|supported)|"
        r"region.*not\s+(?:available|supported)|(?:menolak|dibatasi|tidak|belum)[^\n]{0,120}(?:negara|wilayah)|"
        r"(?:negara|wilayah)[^\n]{0,100}(?:tidak|belum)\s*(?:didukung|tersedia)|"
        r"登出|重新导入|cookie|log\s*in|sign\s*in|autentikasi|perlu login",
        str(raw_err),
        re.I,
    ):
        reg_accs, err_accs = _get_problem_accounts(chat_id, include_all_for_admin=_is_admin_ctx(chat_id))
        extra, markup = _build_problem_accounts_alert(reg_accs, err_accs)
        edit_text(
            chat_id,
            status_msg_id,
            f"❌ <b>Pembuatan video gagal:</b>\n{html.escape(err_msg)}{extra}",
            reply_markup=markup,
            parse_mode="HTML",
        )
        return
    edit_text(chat_id, status_msg_id, f"❌ Pembuatan video gagal:\n{err_msg}", reply_markup=markup)


def handle_video(
    chat_id: int,
    msg_id: int | None,
    prompt: str,
    image_data_url: str | None = None,
    image_data_urls: list[str] | None = None,
):
    prompt = prompt.strip()
    imgs = [u for u in (image_data_urls or []) if u]
    if image_data_url and image_data_url not in imgs:
        imgs.insert(0, image_data_url)
    if not prompt and not imgs:
        PENDING_ACTION[chat_id] = "video"
        txt, markup = _video_panel_content(chat_id)
        send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
        return
    if not imgs:
        imgs = _pop_ref_photos(chat_id)
    else:
        for extra in _pop_ref_photos(chat_id):
            if extra not in imgs:
                imgs.append(extra)
    imgs = imgs[:MAX_REF_PHOTOS]
    if not prompt and imgs:
        prompt = "Animasikan gambar ini secara natural"
    opts = _video_opts_for(chat_id)
    dur = opts["duration"]
    ar = opts["aspect_ratio"]
    mode = opts["video_mode"]
    vstyle = opts.get("visual_style", "")
    voice_spec = storyboard.format_voice_spec(
        opts.get("voice_gender", ""), opts.get("voice_age", ""), opts.get("voice_accent", "")
    )
    prompt_with_voice = f"{prompt}. Karakter suara/narasi wajib: {voice_spec}" if voice_spec else prompt
    style_lbl, styled_prompt, style_extra = _resolve_video_visual_style(vstyle, prompt_with_voice)
    job = _new_job(chat_id, "video", f"Video: {prompt[:26]}")
    style_info = f", {style_lbl}" if style_extra else ""
    ref_info = f", {len(imgs)} foto ref" if imgs else ""
    status_msg_id = send_text(
        chat_id,
        f"🎬 Membuat antrean video ({dur}d, {ar}{style_info}{ref_info})...",
        reply_to=msg_id,
        reply_markup=_stop_job_markup(job),
    )
    try:
        payload: dict = {
            "model": "muse-video-2.0",
            "prompt": styled_prompt,
            "duration": dur,
            "aspect_ratio": ar,
        }
        if style_extra:
            payload["extra"] = style_extra
        if mode:
            payload["video_mode"] = mode
        if len(imgs) == 1:
            payload["image"] = imgs[0]
        elif len(imgs) > 1:
            payload["images"] = imgs
        ok, res = _run_video_task_and_wait(payload, chat_id, status_msg_id, label="Video", job=job)
        if ok:
            st = res["task"]
            pub_u = st.get("url") or ""
            if pub_u:
                bot_access.record_media_owner(os.path.basename(pub_u.split("?")[0]), _sid(chat_id))
            _deliver_video_bytes(
                chat_id,
                msg_id,
                status_msg_id,
                res["bytes"],
                caption=f"🎬 {prompt[:950]}",
                public_url=pub_u,
            )
            return
        if isinstance(res, dict) and res.get("cancelled"):
            edit_text(chat_id, status_msg_id, "🛑 Pembuatan video dihentikan.", reply_markup=_back_menu_markup())
            return
        _format_video_failure(chat_id, status_msg_id, str(res.get("error") or "Error"))
    except Exception as exc:
        edit_text(chat_id, status_msg_id, f"❌ Error membuat video: {exc}", reply_markup=_back_menu_markup())
    finally:
        _finish_job(job)


# ------------------------- Storyboard & Serial -------------------------
_TRANS_LABELS = {
    "new": "🎬 Scene Baru (@Image1)",
    "lastframe": "🖼 Sambung Frame Akhir",
    "extend": "➕ Sambung Video (Extend)",
}


def _sb_opts_for(chat_id: int) -> dict:
    o = _session_state(chat_id)["sb_opts"]
    o.setdefault("visual_style", "")
    o.setdefault("story_visual", "")
    o.setdefault("voice_gender", "")
    o.setdefault("voice_age", "")
    o.setdefault("voice_accent", "")
    return o


def _sb_style_rows(prefix: str, active_key: str) -> list[list[dict]]:
    r1 = [
        {"text": f"{'✅ ' if active_key == k else ''}{lbl}", "callback_data": f"{prefix}:vstyle:{k}"}
        for k, lbl, _, _ in VIDEO_VISUAL_STYLES[:4]
    ]
    r2 = [
        {"text": f"{'✅ ' if active_key == k else ''}{lbl}", "callback_data": f"{prefix}:vstyle:{k}"}
        for k, lbl, _, _ in VIDEO_VISUAL_STYLES[4:]
    ]
    return [r1, r2]


_SB_VIDEO_STYLES = [
    "", "Film sinematik realistis", "Live action drama TV",
    "Story telling narasi (suara pencerita + visual ilustrasi)",
    "Animasi 3D", "Anime Jepang", "Kartun 2D",
    "Stop motion / claymation", "Motion comic / komik bergerak",
    "Dokumenter", "Vlog POV", "Found footage horor",
    "Iklan produk", "Video musik", "Berita / reportase",
    "Miniatur / diorama", "Wayang / animasi tradisional Indonesia",
    "Retro / vintage film lama",
]
_SB_STORY_VISUALS = [
    "", "Realistis sinematik", "Animasi 3D", "Kartun 2D",
    "Anime Jepang", "Motion comic / komik bergerak",
    "Stop motion / claymation", "Wayang / animasi tradisional Indonesia",
    "Miniatur / diorama", "Retro / vintage film lama",
    "Lukisan / ilustrasi cat air",
]
_SB_GENRES = [
    "", "Komedi", "Drama", "Horor", "Aksi", "Romantis", "Fantasi",
    "Sci-fi", "Misteri / thriller", "Sejarah / legenda",
    "Edukasi anak", "Religi / motivasi", "Keluarga",
]
_SB_SHORT_LABELS = {
    "": "Bebas (Auto)",
    "Film sinematik realistis": "Film Realistis",
    "Live action drama TV": "Drama TV Live",
    "Story telling narasi (suara pencerita + visual ilustrasi)": "Story Telling Narasi",
    "Stop motion / claymation": "Claymation",
    "Motion comic / komik bergerak": "Motion Comic",
    "Wayang / animasi tradisional Indonesia": "Wayang / Tradisional",
    "Retro / vintage film lama": "Retro / Vintage",
    "Lukisan / ilustrasi cat air": "Lukisan Cat Air",
    "Realistis sinematik": "Realistis Sinematik",
    "Misteri / thriller": "Misteri / Thriller",
    "Sejarah / legenda": "Sejarah / Legenda",
    "Religi / motivasi": "Religi / Motivasi",
}


def _sb_short_label(val: str) -> str:
    return _SB_SHORT_LABELS.get(val, val or "Bebas (Auto)")


_VOICE_GENDERS = storyboard.VOICE_GENDERS
_VOICE_AGES = storyboard.VOICE_AGES
_VOICE_ACCENTS = storyboard.VOICE_ACCENTS


def _voice_lbl(items: list[tuple[str, str]], val: str) -> str:
    for k, lbl in items:
        if k == val:
            return lbl
    return val or "Bebas (Auto)"


def _voice_summary_short(d: dict) -> str:
    parts = []
    if d.get("voice_gender"):
        parts.append(_voice_lbl(_VOICE_GENDERS, d["voice_gender"]))
    if d.get("voice_age"):
        parts.append(_voice_lbl(_VOICE_AGES, d["voice_age"]))
    if d.get("voice_accent"):
        parts.append(_voice_lbl(_VOICE_ACCENTS, d["voice_accent"]))
    return " · ".join(parts)[:24] if parts else "Bebas (Auto)"


def _voice_cb(prefix: str, sub: str, arg: str, sb_id: str = "") -> str:
    return f"{prefix}:{sub}:{arg}:{sb_id}" if sb_id else f"{prefix}:{sub}:{arg}"


def _voice_panel_content(target: dict, prefix: str, sb_id: str = "") -> tuple[str, dict]:
    vg = str(target.get("voice_gender") or "")
    va = str(target.get("voice_age") or "")
    vacc = str(target.get("voice_accent") or "")
    g_row = [
        {"text": f"{'✅ ' if vg == k else ''}{lbl}", "callback_data": _voice_cb(prefix, "g", str(idx), sb_id)}
        for idx, (k, lbl) in enumerate(_VOICE_GENDERS)
    ]
    a_btns = [
        {"text": f"{'✅ ' if va == k else ''}{lbl}", "callback_data": _voice_cb(prefix, "a", str(idx), sb_id)}
        for idx, (k, lbl) in enumerate(_VOICE_AGES)
    ]
    a_rows = [a_btns[i:i + 3] for i in range(0, len(a_btns), 3)]
    acc_lbl = _voice_lbl(_VOICE_ACCENTS, vacc)
    rows = [
        g_row,
        *a_rows,
        [{"text": f"🗣 Pilih Logat / Aksen: {acc_lbl[:18]}", "callback_data": _voice_cb(prefix, "pick", "acc", sb_id)}],
        [
            {"text": "🔄 Reset Suara", "callback_data": _voice_cb(prefix, "rst", "0", sb_id)},
            {"text": "⬅️ Kembali", "callback_data": _voice_cb(prefix, "back", "0", sb_id)},
        ],
    ]
    spec = storyboard.format_voice_spec(vg, va, vacc)
    text = (
        "🎙 <b>Pengaturan Suara (Gender, Umur & Logat)</b>\n\n"
        f"• Gender: <b>{html.escape(vg or 'Bebas')}</b>\n"
        f"• Umur Suara: <b>{html.escape(va or 'Bebas')}</b>\n"
        f"• Logat / Aksen: <b>{html.escape(vacc or 'Bebas')}</b>\n"
        f"• Ringkasan: <i>{html.escape(spec or 'Bebas — AI menyesuaikan cerita')}</i>\n\n"
        "Tap langsung tombol <b>Gender</b> atau <b>Umur</b> di bawah, atau tap <b>Pilih Logat</b> untuk melihat daftar semua logat:"
    )
    return text, {"inline_keyboard": rows}


def _voice_accent_picker_content(target: dict, prefix: str, sb_id: str = "") -> tuple[str, dict]:
    vacc = str(target.get("voice_accent") or "")
    rows: list[list[dict]] = []
    buf: list[dict] = []
    for idx, (val, lbl) in enumerate(_VOICE_ACCENTS):
        buf.append({
            "text": f"{'✅ ' if vacc == val else ''}{lbl}"[:28],
            "callback_data": _voice_cb(prefix, "acc", str(idx), sb_id),
        })
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    rows.append([{"text": "⬅️ Kembali ke Suara", "callback_data": _voice_cb(prefix, "pick", "main", sb_id)}])
    text = (
        "🗣 <b>Pilih Logat / Aksen Suara</b>\n\n"
        f"• Pilihan saat ini: <b>{html.escape(vacc or 'Bebas (Auto)')}</b>\n\n"
        "Pilih logat atau aksen bahasa untuk suara narator/tokoh:"
    )
    return text, {"inline_keyboard": rows}


def _apply_voice_choice(target: dict, sub: str, val: str):
    if sub == "g":
        idx = int(val)
        target["voice_gender"] = _VOICE_GENDERS[idx][0] if 0 <= idx < len(_VOICE_GENDERS) else ""
    elif sub == "a":
        idx = int(val)
        target["voice_age"] = _VOICE_AGES[idx][0] if 0 <= idx < len(_VOICE_AGES) else ""
    elif sub == "acc":
        idx = int(val)
        target["voice_accent"] = _VOICE_ACCENTS[idx][0] if 0 <= idx < len(_VOICE_ACCENTS) else ""
    elif sub == "rst":
        target["voice_gender"] = ""
        target["voice_age"] = ""
        target["voice_accent"] = ""


def _sb_picker_content(kind: str, current: str, sb_id: str = "") -> tuple[str, dict]:
    if kind == "style":
        items, title, hint = _SB_VIDEO_STYLES, "🎨 <b>Pilih Jenis Video</b>", "Pilih format/jenis video untuk serial ini:"
        set_code = "s"
    elif kind == "svis":
        items, title, hint = _SB_STORY_VISUALS, "🖼 <b>Pilih Visual Story Telling</b>", "Pilih gaya gambar ilustrasi untuk narasi story telling:"
        set_code = "v"
    else:
        items, title, hint = _SB_GENRES, "🎭 <b>Pilih Genre Cerita</b>", "Pilih genre utama alur cerita:"
        set_code = "g"

    rows: list[list[dict]] = []
    buf: list[dict] = []
    for idx, val in enumerate(items):
        active = (val == current) or (kind == "style" and val.startswith("Story telling") and current.startswith("Story telling"))
        lbl = f"{'✅ ' if active else ''}{_sb_short_label(val)}"
        cb = f"sb_mset:{set_code}:{idx}:{sb_id}" if sb_id else f"sbopt:set_{kind}:{idx}"
        buf.append({"text": lbl[:30], "callback_data": cb})
        if len(buf) == 2:
            rows.append(buf)
            buf = []
    if buf:
        rows.append(buf)
    back_cb = f"sb_meta_menu:{sb_id}" if sb_id else "act:sb_new_ai"
    rows.append([{"text": "⬅️ Kembali", "callback_data": back_cb}])
    text = (
        f"{title}\n\n"
        f"• Pilihan saat ini: <b>{html.escape(current or 'Bebas — AI menentukan')}</b>\n\n"
        f"{hint}"
    )
    return text, {"inline_keyboard": rows}


def _sb_ai_panel_content(chat_id: int) -> tuple[str, dict]:
    o = _sb_opts_for(chat_id)
    vstyle = o.get("visual_style", "")
    style_lbl = _VIDEO_STYLE_MAP.get(vstyle, ("Auto (Bebas)", "", ""))[0]
    is_story = "story telling" in str(o.get("video_style") or "").lower()
    svis_lbl = o.get("story_visual") or "Bebas (sesuai cerita)"
    voice_desc = storyboard.format_voice_spec(
        o.get("voice_gender", ""), o.get("voice_age", ""), o.get("voice_accent", "")
    )
    n_row = [{"text": f"{'✅ ' if o['num_episodes'] == n else ''}{n} Ep", "callback_data": f"sbopt:num:{n}"} for n in (3, 4, 5, 6)]
    d_row = [{"text": f"{'✅ ' if o['duration'] == d else ''}{d}d", "callback_data": f"sbopt:dur:{d}"} for d in (6, 10, 15, 20, 30)]
    r_row = [{"text": f"{'✅ ' if o['aspect_ratio'] == r else ''}{r}", "callback_data": f"sbopt:ar:{r}"} for r in ("9:16", "16:9", "1:1")]
    text = (
        "✨ <b>Buat Storyboard Otomatis (AI)</b>\n\n"
        f"• Jumlah Episode: <b>{o['num_episodes']} Episode</b>\n"
        f"• Durasi per Episode: <b>{o['duration']} detik</b>\n"
        f"• Rasio Video: <b>{o['aspect_ratio']}</b>\n"
        f"• Gaya Visual: <b>{style_lbl}</b>\n"
        f"• Jenis Video: <b>{html.escape(o.get('video_style') or 'Bebas — AI menentukan')}</b>\n"
        + (f"• Visual Ilustrasi Story: <b>{html.escape(svis_lbl)}</b>\n" if is_story else "")
        + f"• Genre Cerita: <b>{html.escape(o.get('genre') or 'Bebas — AI menentukan')}</b>\n"
        + f"• Suara / Vokal: <b>{html.escape(voice_desc or 'Bebas — AI menentukan')}</b>\n\n"
        "Pilih pengaturan di bawah (tap Jenis Video / Genre / Suara untuk melihat semua pilihan), lalu kirimkan <b>ide / premis cerita</b> atau <b>file <code>.txt</code> / <code>.md</code> / <code>.pdf</code> bebas</b>:"
    )
    vs_short = _sb_short_label(o.get("video_style") or "")
    gen_short = _sb_short_label(o.get("genre") or "")
    rows = [
        n_row,
        d_row,
        r_row,
        *_sb_style_rows("sbopt", vstyle),
        [
            {"text": f"🎨 Jenis: {vs_short[:15]}", "callback_data": "sbopt:pick:style"},
            {"text": f"🎭 Genre: {gen_short[:15]}", "callback_data": "sbopt:pick:genre"},
        ],
        [{"text": f"🎙 Suara: {_voice_summary_short(o)}", "callback_data": "sbopt:pick:voice"}],
    ]
    if is_story:
        rows.append([{"text": f"🖼 Visual Story Telling: {_sb_short_label(o.get('story_visual') or '')[:20]}", "callback_data": "sbopt:pick:svis"}])
    rows.append([{"text": "❌ Batal", "callback_data": "act:sb_menu"}])
    markup = {"inline_keyboard": rows}
    return text, markup


def _sb_manual_panel_content(chat_id: int) -> tuple[str, dict]:
    o = _sb_opts_for(chat_id)
    vstyle = o.get("visual_style", "")
    style_lbl = _VIDEO_STYLE_MAP.get(vstyle, ("Auto (Bebas)", "", ""))[0]
    d_row = [{"text": f"{'✅ ' if o['duration'] == d else ''}{d}d", "callback_data": f"sbmopt:dur:{d}"} for d in (6, 10, 15, 20, 30)]
    r_row = [{"text": f"{'✅ ' if o['aspect_ratio'] == r else ''}{r}", "callback_data": f"sbmopt:ar:{r}"} for r in ("9:16", "16:9", "1:1")]
    text = (
        "✍️ <b>Buat Storyboard Manual</b>\n\n"
        f"• Durasi Default: <b>{o['duration']}d</b> | Rasio Default: <b>{o['aspect_ratio']}</b> | Gaya: <b>{style_lbl}</b>\n\n"
        "Anda bisa kirim <b>teks langsung</b> atau kirim <b>file <code>.txt</code> / <code>.md</code> / <code>.pdf</code></b> (bebas panjang episode):\n"
        "1) <b>Skrip lengkap per blok</b> (<code>EPISODE 1: Judul</code>, <code>CHARACTERS:</code>, <code>Shot 1...</code> — gaya 2D/rasio/durasi otomatis terbaca), atau\n"
        "2) <b>Daftar singkat per baris</b>:\n"
        "<code>Petualangan Kucing\nGaya: 2D cartoon animation\n1. Kucing menemukan peta\n2. Kucing menyeberangi jembatan</code>"
    )
    markup = {"inline_keyboard": [d_row, r_row, *_sb_style_rows("sbmopt", vstyle), [{"text": "❌ Batal", "callback_data": "act:sb_menu"}]]}
    return text, markup


def handle_sb_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION.pop(chat_id, None)
    sbs = storyboard.list_storyboards(owner_id=_sid(chat_id), include_unowned=_is_admin_ctx(chat_id))
    rows = []
    for sb in sbs[:10]:
        eps = sb.get("episodes") or []
        done_cnt = sum(1 for e in eps if e.get("status") == "done")
        rows.append([{"text": f"📖 {sb.get('title', 'Serial')[:24]} ({done_cnt}/{len(eps)} Ep)", "callback_data": f"sb_view:{sb['id']}"}])
    rows.append([
        {"text": "✨ Buat dengan AI", "callback_data": "act:sb_new_ai"},
        {"text": "✍️ Tulis Manual", "callback_data": "act:sb_new_manual"},
    ])
    rows.append([
        {"text": "📄 Analisa TXT/PDF (AI)", "callback_data": "act:sb_txt_ai"},
    ])
    rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    text = (
        "📖 <b>Storyboard & Serial Video</b>\n\n"
        f"• Total Storyboard tersimpan: <b>{len(sbs)}</b>\n\n"
        "Muse akan membaca karakter, gaya visual, ringkasan episode sebelumnya, dan foto referensi dari Storyboard agar serial Anda konsisten."
    )
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _sb_meta_panel(chat_id: int, sb_id: str) -> tuple[str, dict]:
    sb = storyboard.get_storyboard(sb_id) or {}
    vstyle = sb.get("visual_style") or ""
    style_lbl = _VIDEO_STYLE_MAP.get(vstyle, ("Auto (Bebas)", "", ""))[0]
    vs_short = _sb_short_label(str(sb.get("video_style") or "").split(" — Visual ilustrasi:", 1)[0])
    gen_short = _sb_short_label(str(sb.get("genre") or ""))
    is_story = "story telling" in str(sb.get("video_style") or "").lower()
    vs_row = [
        {"text": f"🎨 Jenis: {vs_short[:15]}", "callback_data": f"sb_mpick:style:{sb_id}"},
        {"text": f"🎭 Genre: {gen_short[:15]}", "callback_data": f"sb_mpick:genre:{sb_id}"},
    ]
    pres_row1 = [
        {"text": f"{'✅ ' if vstyle == k else ''}{lbl}", "callback_data": f"sb_m_vs:{sb_id}:{k}"}
        for k, lbl in (("", "Auto"), ("2d", "2D"), ("anime", "Anime"), ("3d", "3D"))
    ]
    pres_row2 = [
        {"text": f"{'✅ ' if vstyle == k else ''}{lbl}", "callback_data": f"sb_m_vs:{sb_id}:{k}"}
        for k, lbl in (("real", "Real"), ("clay", "Clay"), ("pixel", "Pixel"), ("comic", "Komik"))
    ]
    burn_sub = bool(sb.get("burn_sub", True))
    c_grade = sb.get("color_grade") or "auto"
    c_lbl = video_merge.COLOR_GRADE_LABELS.get(c_grade, c_grade)
    has_bgm = bool(sb.get("bgm_path") and os.path.isfile(str(sb.get("bgm_path"))))
    wm_txt = str(sb.get("watermark") or "").strip()
    rows = [
        vs_row,
        *([[
            {"text": f"🖼 Visual Story: {_sb_short_label(str(sb.get('story_visual') or ''))[:20]}", "callback_data": f"sb_mpick:svis:{sb_id}"}
        ]] if is_story else []),
        [{"text": f"🎙 Suara: {_voice_summary_short(sb)}", "callback_data": f"sb_mpick:voice:{sb_id}"}],
        pres_row1,
        pres_row2,
        [{"text": f"🖼 Ref Otomatis Ep: {'ON' if sb.get('auto_ref', True) else 'OFF'}", "callback_data": f"sb_autoref:{sb_id}"}],
        [
            {"text": f"💬 Subtitle: {'ON' if burn_sub else 'OFF'}", "callback_data": f"sb_burnsub:{sb_id}"},
            {"text": f"🎨 Tone: {c_lbl[:16]}", "callback_data": f"sb_tone:{sb_id}"},
        ],
        [
            {"text": "🎵 Hapus BGM" if has_bgm else "🎵 Tambah BGM", "callback_data": f"sb_bgmclr:{sb_id}" if has_bgm else f"sb_bgm:{sb_id}"},
            {"text": "🏷 Hapus WM" if wm_txt else "🏷 Watermark", "callback_data": f"sb_wmclr:{sb_id}" if wm_txt else f"sb_wm:{sb_id}"},
        ],
        [{"text": "✏️ Edit Teks Gaya & Karakter", "callback_data": f"sb_edit_meta:{sb_id}"}],
    ]
    if sb.get("pinned_account_id"):
        rows.append([{"text": "🔓 Lepas Kunci Akun Proyek", "callback_data": f"sb_unpin:{sb_id}"}])
    rows.append([{"text": "⬅️ Kembali ke Storyboard", "callback_data": f"sb_view:{sb_id}"}])
    voice_desc = storyboard.format_voice_spec(
        sb.get("voice_gender", ""), sb.get("voice_age", ""), sb.get("voice_accent", "")
    )
    txt = (
        f"🎨 <b>Atur Gaya, Genre & Edit Pro — {html.escape(str(sb.get('title') or ''))}</b>\n\n"
        f"• Preset Gaya Visual: <b>{style_lbl}</b>\n"
        f"• Jenis Video: <b>{html.escape(str(sb.get('video_style') or 'Bebas'))}</b>\n"
        f"• Genre Cerita: <b>{html.escape(str(sb.get('genre') or 'Bebas'))}</b>\n"
        f"• Suara / Vokal: <b>{html.escape(voice_desc or 'Bebas')}</b>\n"
        f"• Ref Otomatis antar Episode: <b>{'ON' if sb.get('auto_ref', True) else 'OFF (Teks Murni)'}</b>\n"
        f"• Edit Pro — Subtitle Auto: <b>{'ON' if burn_sub else 'OFF'}</b> | Tone: <b>{html.escape(c_lbl)}</b>\n"
        f"• Musik BGM (Ducking): <b>{'Aktif (' + html.escape(os.path.basename(str(sb.get('bgm_path')))) + ')' if has_bgm else 'Tidak ada'}</b> | Watermark: <b>{html.escape(wm_txt) if wm_txt else '-'}</b>\n"
        f"• Akun Terkunci: <code>{html.escape(str(sb.get('pinned_account_id') or '- (Otomatis saat render)'))}</code>\n"
        f"• Deskripsi Gaya: <i>{html.escape(str(sb.get('style') or '-')[:180])}</i>\n"
        f"• Karakter: <i>{html.escape(str(sb.get('characters') or '-')[:180])}</i>"
    )
    return txt, {"inline_keyboard": rows}


def handle_sb_view(chat_id: int, sb_id: str, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION.pop(chat_id, None)
    sb = storyboard.get_storyboard(sb_id)
    if not sb or not _can_access_owned(sb, chat_id):
        handle_sb_menu(chat_id, msg_id=msg_id, edit_msg_id=edit_msg_id)
        return
    eps = sb.get("episodes") or []
    done_cnt = sum(1 for e in eps if e.get("status") == "done")
    next_ep = next((e for e in eps if e.get("status") != "done"), None)
    trans = sb.get("transition") or "new"
    edit_trans = sb.get("edit_transition") or "auto"
    c_grade = sb.get("color_grade") or "auto"
    burn_sub = bool(sb.get("burn_sub", True))
    speech_qc = bool(sb.get("speech_qc"))
    ref_cnt = len(sb.get("ref_images") or [])
    ep_lines = []
    for e in eps[:12]:
        icon = "✅" if e.get("status") == "done" else ("❌" if e.get("status") == "failed" else "⏳")
        ep_lines.append(f"{icon} <b>Ep {e['num']}</b>: {str(e.get('title') or '')[:35]} — <i>{str(e.get('prompt') or '')[:55]}...</i>")
    if len(eps) > 12:
        ep_lines.append(f"<i>... dan {len(eps) - 12} episode lainnya (klik Pilih / Edit Ep)</i>")

    extra_meta = []
    if sb.get("video_style"):
        extra_meta.append(f"Jenis: <b>{html.escape(str(sb['video_style']))}</b>")
    if sb.get("genre"):
        extra_meta.append(f"Genre: <b>{html.escape(str(sb['genre']))}</b>")
    sb_voice = storyboard.format_voice_spec(
        sb.get("voice_gender", ""), sb.get("voice_age", ""), sb.get("voice_accent", "")
    )
    if sb_voice:
        extra_meta.append(f"Suara: <b>{html.escape(sb_voice)}</b>")
    if sb.get("pinned_account_id"):
        extra_meta.append(f"Akun Terkunci: <code>{html.escape(str(sb['pinned_account_id']))}</code>")
    extra_meta_line = f"• {' | '.join(extra_meta)}\n" if extra_meta else ""
    text = (
        f"📖 <b>{sb.get('title')}</b> (<code>{sb['id']}</code>)\n\n"
        f"• Gaya: <i>{html.escape(str(sb.get('style') or 'Auto (sesuai prompt episode)')[:140])}</i>\n"
        f"{extra_meta_line}"
        f"• Karakter: <i>{html.escape(str(sb.get('characters') or '-')[:140])}</i>\n"
        f"• Format: <b>{sb.get('duration')}d</b> | <b>{sb.get('aspect_ratio')}</b> | Foto Ref: <b>{ref_cnt}</b>\n"
        f"• Transisi AI: <b>{_TRANS_LABELS.get(trans, trans)}</b>\n"
        f"• Edit Pro: <b>{video_merge.EDIT_TRANSITION_LABELS.get(edit_trans, edit_trans)}</b> | Tone: <b>{video_merge.COLOR_GRADE_LABELS.get(c_grade, c_grade)}</b> | Sub: <b>{'ON' if burn_sub else 'OFF'}</b> | Audit: <b>{'ON' if speech_qc else 'OFF'}</b>\n"
        f"• Progres: <b>{done_cnt}/{len(eps)} Episode</b>\n\n"
        + "\n".join(ep_lines)
    )
    rows = []
    if next_ep:
        rows.append([
            {"text": f"🎬 Render Ep {next_ep['num']}", "callback_data": f"sb_render:{sb['id']}:{next_ep['num']}"},
            {"text": "⚡ Render Semua Sisa", "callback_data": f"sb_auto:{sb['id']}"},
        ])
    rows.append([
        {"text": "➕ Tambah Ep (AI Lanjutkan)", "callback_data": f"sb_add_ai:{sb['id']}"},
        {"text": "📋 Pilih / Edit Ep", "callback_data": f"sb_eps:{sb['id']}"},
    ])
    rows.append([
        {"text": "🔄 Transisi AI", "callback_data": f"sb_trans:{sb['id']}"},
        {"text": f"🖼 Foto Karakter ({ref_cnt})", "callback_data": f"sb_ref:{sb['id']}"},
    ])
    rows.append([
        {"text": "🎚 Transisi Edit", "callback_data": f"sb_mtrans:{sb['id']}"},
        {"text": f"🎙 Dialog: {'ON' if speech_qc else 'OFF'}", "callback_data": f"sb_speech_qc:{sb['id']}"},
    ])
    skip_on = bool(sb.get("skip_on_fail"))
    rows.append([
        {"text": "🎨 Gaya & Edit Pro", "callback_data": f"sb_meta_menu:{sb['id']}"},
        {"text": f"⏭ Skip Gagal: {'ON' if skip_on else 'OFF'}", "callback_data": f"sb_skipfail:{sb['id']}"},
    ])
    if done_cnt >= 2:
        rows.append([
            {"text": f"🔍 Audit QC ({done_cnt})", "callback_data": f"sb_audit:{sb['id']}"},
            {"text": f"🎞 Gabung Pro ({done_cnt} Ep)", "callback_data": f"sb_merge:{sb['id']}"},
        ])
    elif done_cnt == 1:
        rows.append([{"text": "🔍 Audit QC", "callback_data": f"sb_audit:{sb['id']}"}])
    rows.append([
        {"text": "🗑 Hapus", "callback_data": f"sb_del_ask:{sb['id']}"},
        {"text": "⬅️ Daftar Storyboard", "callback_data": "act:sb_menu"},
    ])
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _render_one_sb_episode(
    chat_id: int,
    sb_id: str,
    ep_num: int,
    msg_id: int | None = None,
    show_controls: bool = True,
    job: dict | None = None,
) -> bool:
    sb = storyboard.get_storyboard(sb_id)
    if not sb or not _can_access_owned(sb, chat_id):
        send_text(chat_id, "❌ Storyboard tidak ditemukan.", reply_to=msg_id)
        return False
    eps = sb.get("episodes") or []
    ep = next((e for e in eps if e.get("num") == ep_num), None)
    if not ep:
        send_text(chat_id, f"❌ Episode {ep_num} tidak ditemukan.", reply_to=msg_id)
        return False

    own_job = None
    if job is None:
        own_job = _new_job(chat_id, "sb_ep", f"{sb.get('title', 'Serial')[:18]} Ep {ep_num}", target_id=sb_id)
        job = own_job

    status_msg_id = send_text(
        chat_id,
        f"📖 <b>{sb.get('title')}</b> — Merender <b>Episode {ep_num}/{len(eps)}</b>...",
        reply_to=msg_id,
        reply_markup=_stop_job_markup(job),
        parse_mode="HTML",
    )
    try:
        payload = storyboard.build_episode_payload(sb, ep_num)
        def _save_tid(tid: str):
            ep["task_id"] = tid
            storyboard.save_storyboard(sb)
        ok, res = _run_video_task_and_wait(payload, chat_id, status_msg_id, label=f"Ep {ep_num}", on_task_id=_save_tid, job=job)
        if ok:
            st = res["task"]
            url = st.get("url") or ""
            media_fn = os.path.basename(url.split("?")[0]) if url else ""
            acc_id = st.get("account") or ""
            if acc_id:
                ep["account_id"] = acc_id
                sb["pinned_account_id"] = acc_id
            ep["status"] = "done"
            ep["task_id"] = st.get("id") or ""
            ep["media_filename"] = media_fn
            storyboard.save_storyboard(sb)
            if media_fn:
                bot_access.record_media_owner(media_fn, _sid(chat_id))

            done_markup = None
            if show_controls:
                next_ep = next((e for e in eps if e.get("num") > ep_num and e.get("status") != "done"), None)
                d_rows = []
                if next_ep:
                    d_rows.append([{"text": f"🎬 Lanjut Render Ep {next_ep['num']}", "callback_data": f"sb_render:{sb_id}:{next_ep['num']}"}])
                done_cnt = sum(1 for e in eps if e.get("status") == "done")
                if done_cnt >= 2:
                    d_rows.append([{"text": f"🎞 Gabung {done_cnt} Episode", "callback_data": f"sb_merge:{sb_id}"}])
                d_rows.append([{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}])
                done_markup = {"inline_keyboard": d_rows}

            _deliver_video_bytes(
                chat_id,
                msg_id,
                status_msg_id,
                res["bytes"],
                caption=f"📖 {sb.get('title')} — Ep {ep_num}/{len(eps)}: {ep.get('title')}",
                public_url=url,
                done_markup=done_markup,
            )
            return True

        if isinstance(res, dict) and res.get("cancelled"):
            ep["status"] = "pending"
            storyboard.save_storyboard(sb)
            edit_text(
                chat_id,
                status_msg_id,
                f"🛑 Render Episode {ep_num} dihentikan.",
                reply_markup={"inline_keyboard": [[{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}]]},
            )
            return False

        ep["status"] = "failed"
        storyboard.save_storyboard(sb)
        _format_video_failure(
            chat_id,
            status_msg_id,
            str(res.get("error") or "Error"),
            extra_markup={"inline_keyboard": [[{"text": f"🔄 Coba Ulang Ep {ep_num}", "callback_data": f"sb_render:{sb_id}:{ep_num}"}, {"text": "📖 Storyboard", "callback_data": f"sb_view:{sb_id}"}]]},
        )
        return False
    except Exception as exc:
        ep["status"] = "failed"
        storyboard.save_storyboard(sb)
        edit_text(chat_id, status_msg_id, f"❌ Error merender Ep {ep_num}: {exc}", reply_markup={"inline_keyboard": [[{"text": "📖 Storyboard", "callback_data": f"sb_view:{sb_id}"}]]})
        return False
    finally:
        _finish_job(own_job)


def _soften_sb_episode_prompt(sb_id: str, ep_num: int) -> bool:
    """Minta AI menghaluskan prompt episode yang ditolak agar aman dirender ulang."""
    sb = storyboard.get_storyboard(sb_id)
    if not sb:
        return False
    ep = next((e for e in (sb.get("episodes") or []) if e.get("num") == ep_num), None)
    if not ep:
        return False
    sys_msg = (
        "Kamu adalah editor skrip video AI. Tulis ulang prompt adegan berikut agar 100% aman dari filter kebijakan "
        "(hindari kata kekerasan eksplisit, kecelakaan parah, atau istilah sensitif), namun tetap pertahankan tokoh, "
        "gaya visual, alur cerita, dan suasana dramatisnya secara sinematik. Balas HANYA teks prompt barunya saja."
    )
    user_msg = (
        f"Judul serial: {sb.get('title')}\nGaya: {sb.get('style')}\nKarakter: {sb.get('characters')}\n"
        f"Episode {ep_num} ({ep.get('title')}): {ep.get('prompt')}"
    )
    try:
        r = requests.post(
            f"{API_BASE}/v1/chat/completions",
            headers=_auth_headers(),
            json={
                "model": "gpt-4o",
                "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                "stream": False,
            },
            timeout=CFG.chat_timeout + 20,
        )
        if not r.ok:
            return False
        new_p = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
        new_p = new_p.strip()
        if not new_p:
            return False
        ep["prompt"] = new_p
        ep["summary"] = new_p[:160]
        ep["status"] = "pending"
        storyboard.save_storyboard(sb)
        return True
    except Exception:
        return False


def _handle_sb_auto_render(chat_id: int, sb_id: str, start_ep: int | None = None):
    sb = storyboard.get_storyboard(sb_id)
    if not sb or not _can_access_owned(sb, chat_id):
        send_text(chat_id, "❌ Storyboard tidak ditemukan.")
        return
    pending_eps = [
        e["num"] for e in (sb.get("episodes") or [])
        if e.get("status") != "done" and (start_ep is None or e.get("num", 0) >= start_ep)
    ]
    if not pending_eps:
        send_text(chat_id, "✅ Semua episode di storyboard ini sudah selesai dirender!", reply_markup={"inline_keyboard": [[{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}]]})
        return
    job = _new_job(chat_id, "sb_auto", f"Serial: {sb.get('title', 'Serial')[:22]}", target_id=sb_id)
    skip_mode = bool(sb.get("skip_on_fail"))
    send_text(
        chat_id,
        f"⚡ Memulai render berantai untuk <b>{len(pending_eps)} episode</b>..."
        + (" <i>(Mode Auto-Skip Gagal: ON)</i>" if skip_mode else ""),
        reply_markup=_stop_job_markup(job),
        parse_mode="HTML",
    )
    ok_cnt = 0
    fail_eps: list[int] = []
    try:
        for idx_p, ep_num in enumerate(pending_eps):
            if job["cancel_event"].is_set():
                send_text(
                    chat_id,
                    f"🛑 Render berantai dihentikan di Episode {ep_num}.",
                    reply_markup={"inline_keyboard": [[{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}]]},
                )
                return
            ok = _render_one_sb_episode(chat_id, sb_id, ep_num, show_controls=False, job=job)
            if ok:
                ok_cnt += 1
            elif job["cancel_event"].is_set():
                send_text(
                    chat_id,
                    f"🛑 Render berantai dihentikan di Episode {ep_num}.",
                    reply_markup={"inline_keyboard": [[{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}]]},
                )
                return
            elif skip_mode:
                fail_eps.append(ep_num)
                send_text(chat_id, f"⚠️ Episode {ep_num} gagal dirender, otomatis lanjut ke episode berikutnya...")
                continue
            else:
                next_ep = pending_eps[idx_p + 1] if idx_p + 1 < len(pending_eps) else None
                rows = [
                    [
                        {"text": f"🔄 Coba Ulang Ep {ep_num}", "callback_data": f"sb_render:{sb_id}:{ep_num}"},
                        {"text": f"✨ Haluskan AI Ep {ep_num}", "callback_data": f"sb_aifix:{sb_id}:{ep_num}"},
                    ]
                ]
                if next_ep is not None:
                    rows.append([{"text": f"⏭ Lewati Ep {ep_num} & Lanjut Ep {next_ep}", "callback_data": f"sb_autofrom:{sb_id}:{next_ep}"}])
                rows.append([{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}])
                send_text(
                    chat_id,
                    f"⚠️ Render berantai berhenti di <b>Episode {ep_num}</b>.\nPilih coba ulang, haluskan prompt via AI, atau lewati ke episode berikutnya:",
                    reply_markup={"inline_keyboard": rows},
                    parse_mode="HTML",
                )
                return
    finally:
        _finish_job(job)
    sb = storyboard.get_storyboard(sb_id)
    done_cnt = sum(1 for e in (sb.get("episodes") or []) if e.get("status") == "done")
    rows = []
    if done_cnt >= 2:
        rows.append([{"text": f"🎞 Gabung {done_cnt} Episode Jadi 1 Video", "callback_data": f"sb_merge:{sb_id}"}])
    rows.append([{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}])
    skip_note = f"\n• Dilewati (gagal): <code>{', '.join(f'Ep {n}' for n in fail_eps)}</code>" if fail_eps else ""
    send_text(
        chat_id,
        f"🏁 Selesai! <b>{ok_cnt}/{len(pending_eps)} episode</b> berhasil dirender.{skip_note}",
        reply_markup={"inline_keyboard": rows},
        parse_mode="HTML",
    )


def _make_throttled_progress_cb(chat_id: int, status_msg_id: int):
    state = {"last_ts": 0.0, "last_txt": ""}

    def _cb(msg: str):
        now = time.time()
        if msg == state["last_txt"] or (now - state["last_ts"] < 2.2):
            return
        state["last_ts"] = now
        state["last_txt"] = msg
        try:
            edit_text(chat_id, status_msg_id, msg, parse_mode="HTML")
        except Exception:
            pass

    return _cb


def _build_qc_action_markup(mode: str, obj_id: str, audit: dict, can_merge: bool) -> dict:
    view_label = "📖 Buka Storyboard" if mode == "sb" else "🎙 Buka Proyek"
    item_unit = "Ep" if mode == "sb" else "Seg"
    flagged = [r for r in (audit.get("results") or []) if r.get("severity") in ("fail", "warn")]
    rows = []
    rerender_row = []
    for item in flagged[:6]:
        num = item["num"]
        rerender_row.append({
            "text": f"🔄 Ulang {item_unit} {num}",
            "callback_data": f"{mode}_render:{obj_id}:{num}",
        })
        if len(rerender_row) == 2:
            rows.append(rerender_row)
            rerender_row = []
    if rerender_row:
        rows.append(rerender_row)

    rows.append([{"text": "🔍 Cek Ulang QC", "callback_data": f"{mode}_audit:{obj_id}"}])
    if can_merge:
        if audit.get("fail_count", 0) > 0:
            rows.append([{"text": "⚡ Tetap Gabung Paksa (Bypass Audit)", "callback_data": f"{mode}_merge_force:{obj_id}"}])
        else:
            rows.append([{"text": "🎞 Lanjut Gabung Pro", "callback_data": f"{mode}_merge_force:{obj_id}"}])
    rows.append([{"text": view_label, "callback_data": f"{mode}_view:{obj_id}"}])
    return {"inline_keyboard": rows}


def _handle_pro_audit(chat_id: int, mode: str, obj_id: str):
    if mode == "sb":
        obj = storyboard.get_storyboard(obj_id)
        not_found = "❌ Storyboard tidak ditemukan."
        audit_fn = storyboard.audit_storyboard_clips
        view_cb = f"sb_view:{obj_id}"
        view_label = "📖 Buka Storyboard"
    else:
        obj = narration_studio.get_project(obj_id)
        not_found = "❌ Proyek tidak ditemukan."
        audit_fn = narration_studio.audit_project_clips
        view_cb = f"nar_view:{obj_id}"
        view_label = "🎙 Buka Proyek"
    if not obj or not _can_access_owned(obj, chat_id):
        send_text(chat_id, not_found)
        return
    title = obj.get("title") or obj_id
    run_speech = bool(obj.get("speech_qc"))
    status_msg_id = send_text(
        chat_id,
        f"🔍 Mengaudit klip <b>{html.escape(str(title))}</b>..."
        + ("\n<i>Termasuk transkripsi & cek dialog lokal.</i>" if run_speech else ""),
        parse_mode="HTML",
    )
    try:
        cb = _make_throttled_progress_cb(chat_id, status_msg_id)
        audit = audit_fn(
            obj_id,
            run_speech_audit=run_speech,
            api_base=API_BASE,
            auth_headers=_auth_headers(chat_id),
            progress_cb=cb,
        )
        report_html = video_qc.format_audit_report_html(audit, title=f"Audit QC — {title}")
        markup = _build_qc_action_markup(mode, obj_id, audit, can_merge=len(audit.get("results") or []) >= 2)
        edit_text(chat_id, status_msg_id, report_html, reply_markup=markup, parse_mode="HTML")
    except Exception as exc:
        edit_text(
            chat_id,
            status_msg_id,
            f"❌ Gagal melakukan audit QC: {html.escape(str(exc))}",
            reply_markup={"inline_keyboard": [[{"text": view_label, "callback_data": view_cb}]]},
            parse_mode="HTML",
        )


def _handle_pro_merge(chat_id: int, mode: str, obj_id: str, force: bool = False):
    if mode == "sb":
        obj = storyboard.get_storyboard(obj_id)
        not_found = "❌ Storyboard tidak ditemukan."
        audit_fn = storyboard.audit_storyboard_clips
        view_cb = f"sb_view:{obj_id}"
        view_label = "📖 Buka Storyboard"
        default_trans = "auto"
        unit_label = "Episode"
    else:
        obj = narration_studio.get_project(obj_id)
        not_found = "❌ Proyek tidak ditemukan."
        audit_fn = narration_studio.audit_project_clips
        view_cb = f"nar_view:{obj_id}"
        view_label = "🎙 Buka Proyek"
        default_trans = "cut"
        unit_label = "Segmen Narasi & Kisah"
    if not obj or not _can_access_owned(obj, chat_id):
        send_text(chat_id, not_found)
        return

    title = str(obj.get("title") or obj_id)
    edit_trans = obj.get("edit_transition") or default_trans
    trans_label = video_merge.EDIT_TRANSITION_LABELS.get(edit_trans, edit_trans)
    c_grade = obj.get("color_grade") or "auto"
    grade_label = video_merge.COLOR_GRADE_LABELS.get(c_grade, c_grade)
    run_speech = bool(obj.get("speech_qc")) and not force
    status_msg_id = send_text(
        chat_id,
        f"🔍 <b>Audit QC & Pro Editing — {html.escape(title)}</b>\n"
        f"• Transisi: <b>{html.escape(trans_label)}</b> | Tone: <b>{html.escape(grade_label)}</b>\n"
        + ("• Mode paksa: memindai auto-trim sebelum menggabungkan..." if force else "• Memeriksa video, audio, dan sinkronisasi tiap klip..."),
        parse_mode="HTML",
    )
    try:
        cb = _make_throttled_progress_cb(chat_id, status_msg_id)
        audit = audit_fn(
            obj_id,
            run_speech_audit=run_speech,
            api_base=API_BASE,
            auth_headers=_auth_headers(chat_id),
            progress_cb=cb,
        )
        if not force and audit.get("fail_count", 0) > 0:
            report_html = video_qc.format_audit_report_html(audit, title=f"Audit QC — {title}")
            report_html += "\n\n⛔ <i>Penggabungan ditunda karena ada klip bermasalah. Render ulang klip terkait atau pilih Gabung Paksa.</i>"
            markup = _build_qc_action_markup(mode, obj_id, audit, can_merge=len(audit.get("results") or []) >= 2)
            edit_text(chat_id, status_msg_id, report_html, reply_markup=markup, parse_mode="HTML")
            return

        trim_bounds = audit.get("trim_bounds")
        edit_text(
            chat_id,
            status_msg_id,
            f"🎞 <b>Menggabungkan {html.escape(title)}</b>...\n"
            f"• Auto-trim + Blur BG + {html.escape(grade_label)} + Audio -16 LUFS\n"
            f"• Transisi: <b>{html.escape(trans_label)}</b>",
            parse_mode="HTML",
        )
        if mode == "sb":
            out_path, count = storyboard.merge_episodes_ffmpeg(
                obj_id,
                transition_style=edit_trans,
                trim_bounds=trim_bounds,
                progress_cb=cb,
            )
            os.makedirs(CFG.media_dir, exist_ok=True)
            media_name = f"serial_{obj_id}.mp4"
            shutil.copy2(out_path, os.path.join(CFG.media_dir, media_name))
        else:
            out_path, media_name, count = narration_studio.merge_project_ffmpeg(
                obj_id,
                transition_style=edit_trans,
                trim_bounds=trim_bounds,
                progress_cb=cb,
            )

        bot_access.record_media_owner(out_path, _sid(chat_id))
        bot_access.record_media_owner(media_name, _sid(chat_id))
        trimmed_cnt = sum(1 for b in (trim_bounds or []) if b is not None)
        qc_note = f"Auto-trim {trimmed_cnt} klip" if trimmed_cnt else "QC Lolos"
        caption = f"🎞 {title} ({count} {unit_label} • {trans_label} • {grade_label} • {qc_note} • -16 LUFS)"
        _deliver_video_bytes(
            chat_id,
            None,
            status_msg_id,
            None,
            caption=caption,
            public_url=f"/v1/media/{media_name}",
            done_markup={"inline_keyboard": [[{"text": view_label, "callback_data": view_cb}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
            local_file_path=out_path,
        )
    except Exception as exc:
        edit_text(
            chat_id,
            status_msg_id,
            f"❌ Gagal menggabungkan: {html.escape(str(exc))}",
            reply_markup={"inline_keyboard": [[{"text": view_label, "callback_data": view_cb}]]},
            parse_mode="HTML",
        )


VEDIT_DIR = os.path.join(CFG.data_dir, "vedit_pro")
VEDIT_BUFFERS: dict[str, list[dict]] = {}


def _vedit_opts_for(chat_id: int) -> dict:
    o = _session_state(chat_id).setdefault("vedit_opts", {})
    o.setdefault("aspect_ratio", "")
    o.setdefault("speed", 1.0)
    o.setdefault("color_grade", "auto")
    o.setdefault("transition", "auto")
    o.setdefault("bgm_path", "")
    o.setdefault("watermark", "")
    o.setdefault("trim_raw", "")
    return o


def _vedit_buffer_for(chat_id: int) -> list[dict]:
    return VEDIT_BUFFERS.setdefault(_sid(chat_id), [])


def _vedit_add_file(chat_id: int, file_path: str, label: str = "") -> dict:
    info = video_merge.probe_streams(file_path)
    item = {
        "path": file_path,
        "label": (label or os.path.basename(file_path))[:36],
        "duration": float(info.get("duration") or 0.0),
        "w": int(info.get("width") or 0),
        "h": int(info.get("height") or 0),
    }
    buf = _vedit_buffer_for(chat_id)
    buf.append(item)
    return item


def _vedit_save_tg_video(chat_id: int, video_obj: dict) -> tuple[str, str]:
    fsize = int(video_obj.get("file_size") or 0)
    if fsize > 20 * 1024 * 1024:
        raise ValueError(
            "File video melebihi batas unduh bot Telegram (20 MB). "
            "Kompres sedikit atau kirim path file lokal di server."
        )
    tg_path, raw = _download_tg_file_bytes(video_obj["file_id"])
    orig_name = str(video_obj.get("file_name") or os.path.basename(tg_path) or "clip.mp4")
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in (".mp4", ".mov", ".mkv", ".webm", ".m4v"):
        ext = ".mp4"
    udir = os.path.join(VEDIT_DIR, _sid(chat_id))
    os.makedirs(udir, exist_ok=True)
    out = os.path.join(udir, f"clip_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext}")
    with open(out, "wb") as f:
        f.write(raw)
    return out, orig_name


def _vedit_save_tg_audio(chat_id: int, audio_obj: dict) -> str:
    tg_p, raw_aud = _download_tg_file_bytes(audio_obj["file_id"])
    ext_aud = os.path.splitext(audio_obj.get("file_name") or tg_p or ".mp3")[1].lower() or ".mp3"
    udir = os.path.join(VEDIT_DIR, _sid(chat_id))
    os.makedirs(udir, exist_ok=True)
    out = os.path.join(udir, f"bgm_{int(time.time())}_{uuid.uuid4().hex[:6]}{ext_aud}")
    with open(out, "wb") as bf:
        bf.write(raw_aud)
    return out


def _vedit_panel_content(chat_id: int) -> tuple[str, dict]:
    o = _vedit_opts_for(chat_id)
    buf = [it for it in _vedit_buffer_for(chat_id) if os.path.isfile(str(it.get("path") or ""))]
    VEDIT_BUFFERS[_sid(chat_id)] = buf

    ar = o.get("aspect_ratio") or ""
    spd = float(o.get("speed") or 1.0)
    tone = o.get("color_grade") or "auto"
    tr = o.get("transition") or "auto"
    tone_lbl = video_merge.COLOR_GRADE_LABELS.get(tone, tone)
    tr_lbl = video_merge.EDIT_TRANSITION_LABELS.get(tr, tr)
    bgm_ok = bool(o.get("bgm_path") and os.path.isfile(str(o.get("bgm_path"))))
    bgm_lbl = os.path.basename(str(o.get("bgm_path")))[:20] if bgm_ok else "Tidak ada"
    wm = str(o.get("watermark") or "").strip()
    trim_raw = str(o.get("trim_raw") or "").strip()

    clip_lines = []
    for idx, it in enumerate(buf, start=1):
        res_s = f"{it['w']}x{it['h']}" if it.get("w") and it.get("h") else "?"
        clip_lines.append(
            f"  {idx}. <code>{html.escape(it['label'])}</code> ({res_s}, {it['duration']:.1f}d)"
        )
    clips_block = (
        "\n".join(clip_lines)
        if clip_lines
        else "<i>Belum ada video. Kirim 1 atau beberapa video (.mp4) langsung ke chat ini.</i>"
    )

    text = (
        "✂️ <b>Edit Video Pro (Otomatis)</b>\n\n"
        f"• Klip Antrean (<b>{len(buf)}</b>):\n{clips_block}\n\n"
        "• <b>Enhancement Otomatis Aktif:</b>\n"
        "  Smart Blur BG (anti garis hitam) + Noise Reduction + Mastering -16 LUFS\n"
        f"• Rasio Output: <b>{ar or 'Auto (Ikuti Klip 1)'}</b> | Speed: <b>{spd:g}x</b>\n"
        f"• Tone Warna: <b>{html.escape(tone_lbl)}</b> | Transisi Gabung: <b>{html.escape(tr_lbl)}</b>\n"
        f"• Trim: <b>{html.escape(trim_raw or 'Full')}</b> | BGM Ducking: <b>{html.escape(bgm_lbl)}</b> | Watermark: <b>{html.escape(wm or '-')}</b>\n\n"
        "Kirim video tambahan ke chat ini kapan saja, atur preset di bawah jika perlu, lalu klik <b>Proses Edit Pro Sekarang</b>."
    )

    ar_row = [
        {"text": f"{'✅ ' if ar == val else ''}{lbl}", "callback_data": f"vedit:ar:{val}"}
        for val, lbl in (("", "Auto"), ("9:16", "9:16"), ("16:9", "16:9"), ("1:1", "1:1"))
    ]
    spd_row = [
        {"text": f"{'✅ ' if abs(spd - val) < 0.01 else ''}{val:g}x", "callback_data": f"vedit:spd:{val:g}"}
        for val in (0.75, 1.0, 1.25, 1.5)
    ]
    rows: list[list[dict]] = [
        ar_row,
        spd_row,
        [
            {"text": f"🎨 Tone: {tone_lbl[:15]}", "callback_data": "vedit:tone"},
            {"text": f"🎚 Transisi: {tr_lbl[:13]}", "callback_data": "vedit:tr"},
        ],
        [
            {"text": "✂️ Trim" + (f" ({trim_raw})" if trim_raw else ""), "callback_data": "vedit:trim"},
            {"text": "🏷 Watermark" + (" ✅" if wm else ""), "callback_data": "vedit:wm"},
            {"text": "🎵 BGM" + (" ✅" if bgm_ok else ""), "callback_data": "vedit:bgm"},
        ],
    ]
    clear_row = []
    if trim_raw:
        clear_row.append({"text": "✖ Trim", "callback_data": "vedit:trimclr"})
    if wm:
        clear_row.append({"text": "✖ Watermark", "callback_data": "vedit:wmclr"})
    if bgm_ok:
        clear_row.append({"text": "✖ BGM", "callback_data": "vedit:bgmclr"})
    if clear_row:
        rows.append(clear_row)
    if buf:
        rows.append([
            {"text": "➖ Hapus Klip Terakhir", "callback_data": "vedit:pop"},
            {"text": "🗑 Kosongkan Antrean", "callback_data": "vedit:clr"},
        ])
        rows.append([
            {"text": f"✨ Proses Edit Pro Sekarang ({len(buf)} klip)", "callback_data": "vedit:run"},
        ])
    rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    return text, {"inline_keyboard": rows}


def handle_vedit_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION[chat_id] = "vedit"
    txt, markup = _vedit_panel_content(chat_id)
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, txt, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _handle_vedit_process(chat_id: int):
    buf = [it for it in _vedit_buffer_for(chat_id) if os.path.isfile(str(it.get("path") or ""))]
    if not buf:
        send_text(chat_id, "❌ Belum ada video dalam antrean. Kirimkan minimal 1 file video.", parse_mode="HTML")
        return
    o = dict(_vedit_opts_for(chat_id))
    files = [it["path"] for it in buf]
    ar = str(o.get("aspect_ratio") or "")
    spd = float(o.get("speed") or 1.0)
    tone = str(o.get("color_grade") or "auto")
    tr = str(o.get("transition") or "auto")
    bgm_path = str(o.get("bgm_path") or "")
    wm = str(o.get("watermark") or "")
    trim_range = video_merge.parse_time_range(str(o.get("trim_raw") or ""))

    status_msg_id = send_text(
        chat_id,
        f"✂️ <b>Memproses Edit Video Pro ({len(files)} klip)...</b>\n"
        f"• Tone: <b>{html.escape(video_merge.COLOR_GRADE_LABELS.get(tone, tone))}</b> | "
        f"Transisi: <b>{html.escape(video_merge.EDIT_TRANSITION_LABELS.get(tr, tr))}</b> | "
        f"Speed: <b>{spd:g}x</b>\n"
        "• Menerapkan Blur BG + Color Grading + Audio Mastering -16 LUFS...",
        parse_mode="HTML",
    )

    def _run():
        job = _new_job(chat_id, "vedit", f"Edit Pro ({len(files)} klip)")
        try:
            cb = _make_throttled_progress_cb(chat_id, status_msg_id)
            os.makedirs(CFG.media_dir, exist_ok=True)
            media_name = f"vedit_{int(time.time())}_{uuid.uuid4().hex[:6]}.mp4"
            out_path = os.path.join(CFG.media_dir, media_name)
            count = video_merge.edit_video_pro(
                files,
                out_path,
                aspect_ratio=ar,
                speed=spd,
                trim_range=trim_range,
                color_grade=tone,
                blur_bg=True,
                transition_style=tr,
                bgm_path=bgm_path if bgm_path and os.path.isfile(bgm_path) else "",
                watermark=wm,
                progress_cb=cb,
            )
            bot_access.record_media_owner(out_path, _sid(chat_id))
            bot_access.record_media_owner(media_name, _sid(chat_id))
            tone_lbl = video_merge.COLOR_GRADE_LABELS.get(tone, tone)
            caption = f"✂️ Edit Video Pro ({count} klip • {tone_lbl} • Speed {spd:g}x • -16 LUFS)"
            _deliver_video_bytes(
                chat_id,
                None,
                status_msg_id,
                None,
                caption=caption,
                public_url=f"/v1/media/{media_name}",
                done_markup={
                    "inline_keyboard": [
                        [
                            {"text": "✂️ Buka Editor Video", "callback_data": "act:vedit_menu"},
                            {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
                        ]
                    ]
                },
                local_file_path=out_path,
            )
        except Exception as exc:
            edit_text(
                chat_id,
                status_msg_id,
                f"❌ Gagal Edit Video Pro: {html.escape(str(exc))}",
                reply_markup={"inline_keyboard": [[{"text": "✂️ Buka Editor Video", "callback_data": "act:vedit_menu"}]]},
                parse_mode="HTML",
            )
        finally:
            _finish_job(job)

    threading.Thread(target=_run, daemon=True).start()


def _handle_sb_merge(chat_id: int, sb_id: str, force: bool = False):
    _handle_pro_merge(chat_id, "sb", sb_id, force=force)


# ------------------------- Studio Narasi (Terpisah) -------------------------
def _nar_opts_for(chat_id: int) -> dict:
    return _session_state(chat_id)["nar_opts"]


def _nar_new_panel_content(chat_id: int) -> tuple[str, dict]:
    o = _nar_opts_for(chat_id)
    r_row = [{"text": f"{'✅ ' if o['aspect_ratio'] == r else ''}{r}", "callback_data": f"naropt:ar:{r}"} for r in ("9:16", "16:9", "1:1")]
    v_row = [
        {"text": f"{'✅ ' if abs(o['ai_bg_volume'] - v) < 0.01 else ''}{lbl}", "callback_data": f"naropt:bg:{v}"}
        for v, lbl in ((0.0, "0% Murni Narasi"), (0.10, "10% Ambience"), (0.25, "25% Ambience"))
    ]
    text = (
        "🎙 <b>Buat Proyek Studio Narasi Baru</b>\n\n"
        f"• Rasio Video: <b>{o['aspect_ratio']}</b>\n"
        f"• Suara Latar Video AI saat Narasi: <b>{int(o['ai_bg_volume'] * 100)}%</b>\n\n"
        "Kirimkan <b>file audio (.mp3 / .m4a / .ogg / voice note, maks 20 MB)</b> "
        "atau <b>path file lokal Linux</b> (jika >20 MB, mis. <code>/home/imam/cerita.mp3</code>).\n"
        "<i>Tambahkan tema/arahan visual di caption atau di baris kedua teks.</i>"
    )
    markup = {"inline_keyboard": [r_row, v_row, [{"text": "❌ Batal", "callback_data": "act:nar_menu"}]]}
    return text, markup


def handle_nar_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION.pop(chat_id, None)
    projs = narration_studio.list_projects(owner_id=_sid(chat_id), include_unowned=_is_admin_ctx(chat_id))
    rows = []
    for p in projs[:10]:
        segs = p.get("segments") or []
        done_cnt = sum(1 for s in segs if s.get("status") == "done")
        rows.append([{
            "text": f"🎙 {p.get('title', 'Narasi')[:24]} ({done_cnt}/{len(segs)} seg)",
            "callback_data": f"nar_view:{p['id']}",
        }])
    rows.append([{"text": "➕ Proyek Narasi Baru (Kirim Audio)", "callback_data": "act:nar_new"}])
    rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    text = (
        "🎙 <b>Studio Narasi (Audio → Video + Sisipan Kisah)</b>\n\n"
        f"• Total Proyek: <b>{len(projs)}</b>\n\n"
        "Audio narasi asli tetap dipertahankan jernih; saat ada kisah khusus, narasi otomatis <b>dijeda</b> untuk video kisah lalu <b>lanjut lagi</b>."
    )
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def handle_nar_view(chat_id: int, proj_id: str, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION.pop(chat_id, None)
    proj = narration_studio.get_project(proj_id)
    if not proj or not _can_access_owned(proj, chat_id):
        handle_nar_menu(chat_id, msg_id=msg_id, edit_msg_id=edit_msg_id)
        return
    segs = proj.get("segments") or []
    done_cnt = sum(1 for s in segs if s.get("status") == "done")
    nar_cnt = sum(1 for s in segs if s.get("kind") == "narration")
    ins_cnt = sum(1 for s in segs if s.get("kind") == "insert")
    next_seg = next((s for s in segs if s.get("status") != "done"), None)
    ref_cnt = len(proj.get("ref_images") or [])
    edit_trans = proj.get("edit_transition") or "cut"
    speech_qc = bool(proj.get("speech_qc"))
    burn_sub = bool(proj.get("burn_subtitles"))
    skip_on = bool(proj.get("skip_on_fail"))

    lines = []
    for s in segs[:14]:
        st_ic = "✅" if s.get("status") == "done" else ("❌" if s.get("status") == "failed" else "⏳")
        tp_ic = "🎙" if s.get("kind") == "narration" else "🎭"
        lines.append(f"{st_ic} {tp_ic} <b>{s['num']}. {str(s.get('title') or '')[:28]}</b> ({int(s.get('duration') or 0)}d)")
    if len(segs) > 14:
        lines.append(f"<i>... dan {len(segs) - 14} segmen lainnya (klik Kelola Segmen)</i>")

    pin_line = f"\n• Akun Terkunci: <code>{html.escape(str(proj['pinned_account_id']))}</code>" if proj.get("pinned_account_id") else ""
    text = (
        f"🎙 <b>{proj.get('title')}</b> (<code>{proj['id']}</code>)\n\n"
        f"• Audio Asli: <b>{int(proj.get('audio_duration') or 0)} detik</b> | Rasio: <b>{proj.get('aspect_ratio')}</b>{pin_line}\n"
        f"• Segmen: <b>{nar_cnt} Narasi</b> + <b>{ins_cnt} Sisipan Kisah</b> | Foto Ref: <b>{ref_cnt}</b>\n"
        f"• Edit: <b>{video_merge.EDIT_TRANSITION_LABELS.get(edit_trans, edit_trans)}</b> | Dialog: <b>{'ON' if speech_qc else 'OFF'}</b> | Sub: <b>{'ON' if burn_sub else 'OFF'}</b>\n"
        f"• Progres: <b>{done_cnt}/{len(segs)} Segmen</b>\n\n"
        + "\n".join(lines)
    )
    rows = []
    if next_seg:
        rows.append([
            {"text": f"🎬 Render Seg {next_seg['num']}", "callback_data": f"nar_render:{proj_id}:{next_seg['num']}"},
            {"text": "⚡ Render Semua Sisa", "callback_data": f"nar_auto:{proj_id}"},
        ])
    rows.append([
        {"text": "📋 Kelola / Sisipkan Kisah", "callback_data": f"nar_segs:{proj_id}:0"},
        {"text": f"🖼 Foto Karakter ({ref_cnt})", "callback_data": f"nar_ref:{proj_id}"},
    ])
    rows.append([
        {"text": "🎚 Transisi Edit", "callback_data": f"nar_mtrans:{proj_id}"},
        {"text": f"🎙 Dialog: {'ON' if speech_qc else 'OFF'}", "callback_data": f"nar_speech_qc:{proj_id}"},
    ])
    rows.append([
        {"text": f"💬 Subtitle: {'ON' if burn_sub else 'OFF'}", "callback_data": f"nar_sub:{proj_id}"},
        {"text": f"⏭ Skip Gagal: {'ON' if skip_on else 'OFF'}", "callback_data": f"nar_skipfail:{proj_id}"},
    ])
    if proj.get("pinned_account_id"):
        rows.append([{"text": "🔓 Lepas Kunci Akun Proyek", "callback_data": f"nar_unpin:{proj_id}"}])
    if done_cnt >= 2:
        rows.append([
            {"text": f"🔍 Audit QC ({done_cnt})", "callback_data": f"nar_audit:{proj_id}"},
            {"text": f"🎞 Gabung Pro ({done_cnt} Seg)", "callback_data": f"nar_merge:{proj_id}"},
        ])
    elif done_cnt == 1:
        rows.append([{"text": "🔍 Audit QC", "callback_data": f"nar_audit:{proj_id}"}])
    rows.append([
        {"text": "🗑 Hapus", "callback_data": f"nar_del_ask:{proj_id}"},
        {"text": "⬅️ Daftar Narasi", "callback_data": "act:nar_menu"},
    ])
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _render_one_nar_segment(
    chat_id: int,
    proj_id: str,
    seg_num: int,
    msg_id: int | None = None,
    show_controls: bool = True,
    job: dict | None = None,
) -> bool:
    proj = narration_studio.get_project(proj_id)
    if not proj or not _can_access_owned(proj, chat_id):
        send_text(chat_id, "❌ Proyek narasi tidak ditemukan.", reply_to=msg_id)
        return False
    segs = proj.get("segments") or []
    seg = next((s for s in segs if s.get("num") == seg_num), None)
    if not seg:
        send_text(chat_id, f"❌ Segmen {seg_num} tidak ditemukan.", reply_to=msg_id)
        return False

    own_job = None
    if job is None:
        own_job = _new_job(chat_id, "nar_seg", f"{proj.get('title', 'Narasi')[:18]} Seg {seg_num}", target_id=proj_id)
        job = own_job

    kind_lbl = "🎙 Narasi" if seg.get("kind") == "narration" else "🎭 Sisipan Kisah"
    status_msg_id = send_text(
        chat_id,
        f"🎙 <b>{proj.get('title')}</b> — Merender Segmen {seg_num}/{len(segs)} ({kind_lbl})...",
        reply_to=msg_id,
        reply_markup=_stop_job_markup(job),
        parse_mode="HTML",
    )
    try:
        payload = narration_studio.build_segment_payload(proj, seg_num)

        def _save_tid(tid: str):
            seg["task_id"] = tid
            narration_studio.save_project(proj)

        ok, res = _run_video_task_and_wait(payload, chat_id, status_msg_id, label=f"Seg {seg_num} ({kind_lbl})", on_task_id=_save_tid, job=job)
        if not ok:
            if isinstance(res, dict) and res.get("cancelled"):
                seg["status"] = "pending"
                narration_studio.save_project(proj)
                edit_text(
                    chat_id,
                    status_msg_id,
                    f"🛑 Render Segmen {seg_num} dihentikan.",
                    reply_markup={"inline_keyboard": [[{"text": "🎙 Proyek", "callback_data": f"nar_view:{proj_id}"}]]},
                )
                return False
            seg["status"] = "failed"
            narration_studio.save_project(proj)
            _format_video_failure(
                chat_id,
                status_msg_id,
                str(res.get("error") or "Error"),
                extra_markup={"inline_keyboard": [[{"text": f"🔄 Coba Ulang Seg {seg_num}", "callback_data": f"nar_render:{proj_id}:{seg_num}"}, {"text": "🎙 Proyek", "callback_data": f"nar_view:{proj_id}"}]]},
            )
            return False

        st = res["task"]
        url = st.get("url") or ""
        raw_fn = os.path.basename(url.split("?")[0]) if url else ""
        raw_path = os.path.join(CFG.media_dir, raw_fn) if raw_fn else ""
        if not raw_path or not os.path.isfile(raw_path):
            tmp_raw = os.path.join(narration_studio.NAR_SEG_DIR, f"{proj_id}_raw_{seg_num}.mp4")
            with open(tmp_raw, "wb") as f:
                f.write(res["bytes"])
            raw_path = tmp_raw

        edit_text(chat_id, status_msg_id, f"🎚 Menyelaraskan audio narasi Segmen {seg_num}/{len(segs)}...")
        mixed_path = narration_studio.mix_segment_audio(proj, seg, raw_path)
        acc_id = st.get("account") or ""
        if acc_id:
            seg["account_id"] = acc_id
            proj["pinned_account_id"] = acc_id
        seg["status"] = "done"
        seg["task_id"] = st.get("id") or ""
        seg["raw_filename"] = raw_fn
        seg["mixed_video"] = mixed_path
        narration_studio.save_project(proj)
        if raw_fn:
            bot_access.record_media_owner(raw_fn, _sid(chat_id))
        bot_access.record_media_owner(mixed_path, _sid(chat_id))

        with open(mixed_path, "rb") as mf:
            mixed_bytes = mf.read()

        done_markup = None
        if show_controls:
            next_seg = next((s for s in segs if s.get("num") > seg_num and s.get("status") != "done"), None)
            d_rows = []
            if next_seg:
                d_rows.append([{"text": f"🎬 Lanjut Seg {next_seg['num']}", "callback_data": f"nar_render:{proj_id}:{next_seg['num']}"}])
            done_cnt = sum(1 for s in segs if s.get("status") == "done")
            if done_cnt >= 2:
                d_rows.append([{"text": f"🎞 Gabung {done_cnt} Segmen", "callback_data": f"nar_merge:{proj_id}"}])
            d_rows.append([{"text": "🎙 Buka Proyek", "callback_data": f"nar_view:{proj_id}"}])
            done_markup = {"inline_keyboard": d_rows}

        _deliver_video_bytes(
            chat_id,
            msg_id,
            status_msg_id,
            mixed_bytes,
            caption=f"🎙 {proj.get('title')} — Seg {seg_num}/{len(segs)} ({kind_lbl}): {seg.get('title')}",
            public_url=url,
            done_markup=done_markup,
        )
        return True
    except Exception as exc:
        seg["status"] = "failed"
        narration_studio.save_project(proj)
        edit_text(chat_id, status_msg_id, f"❌ Error merender Seg {seg_num}: {exc}", reply_markup={"inline_keyboard": [[{"text": "🎙 Proyek", "callback_data": f"nar_view:{proj_id}"}]]})
        return False
    finally:
        _finish_job(own_job)


def _handle_nar_auto_render(chat_id: int, proj_id: str, start_seg: int | None = None):
    proj = narration_studio.get_project(proj_id)
    if not proj or not _can_access_owned(proj, chat_id):
        send_text(chat_id, "❌ Proyek tidak ditemukan.")
        return
    pending = [
        s["num"] for s in (proj.get("segments") or [])
        if s.get("status") != "done" and (start_seg is None or s.get("num", 0) >= start_seg)
    ]
    if not pending:
        send_text(chat_id, "✅ Semua segmen sudah selesai dirender!", reply_markup={"inline_keyboard": [[{"text": "🎙 Buka Proyek", "callback_data": f"nar_view:{proj_id}"}]]})
        return
    job = _new_job(chat_id, "nar_auto", f"Narasi: {proj.get('title', 'Narasi')[:22]}", target_id=proj_id)
    skip_mode = bool(proj.get("skip_on_fail"))
    send_text(
        chat_id,
        f"⚡ Memulai render berantai untuk <b>{len(pending)} segmen</b>..."
        + (" <i>(Mode Auto-Skip Gagal: ON)</i>" if skip_mode else ""),
        reply_markup=_stop_job_markup(job),
        parse_mode="HTML",
    )
    ok_cnt = 0
    fail_segs: list[int] = []
    try:
        for idx_s, seg_num in enumerate(pending):
            if job["cancel_event"].is_set():
                send_text(
                    chat_id,
                    f"🛑 Render berantai dihentikan di Segmen {seg_num}.",
                    reply_markup={"inline_keyboard": [[{"text": "🎙 Buka Proyek", "callback_data": f"nar_view:{proj_id}"}]]},
                )
                return
            if _render_one_nar_segment(chat_id, proj_id, seg_num, show_controls=False, job=job):
                ok_cnt += 1
            elif job["cancel_event"].is_set():
                send_text(
                    chat_id,
                    f"🛑 Render berantai dihentikan di Segmen {seg_num}.",
                    reply_markup={"inline_keyboard": [[{"text": "🎙 Buka Proyek", "callback_data": f"nar_view:{proj_id}"}]]},
                )
                return
            elif skip_mode:
                fail_segs.append(seg_num)
                send_text(chat_id, f"⚠️ Segmen {seg_num} gagal dirender, lanjut ke segmen berikutnya...")
                continue
            else:
                next_seg = pending[idx_s + 1] if idx_s + 1 < len(pending) else None
                rows = [[{"text": f"🔄 Coba Ulang Seg {seg_num}", "callback_data": f"nar_render:{proj_id}:{seg_num}"}]]
                if next_seg is not None:
                    rows.append([{"text": f"⏭ Lewati Seg {seg_num} & Lanjut Seg {next_seg}", "callback_data": f"nar_autofrom:{proj_id}:{next_seg}"}])
                rows.append([{"text": "🎙 Buka Proyek", "callback_data": f"nar_view:{proj_id}"}])
                send_text(
                    chat_id,
                    f"⚠️ Render berhenti di Segmen {seg_num}.",
                    reply_markup={"inline_keyboard": rows},
                )
                return
    finally:
        _finish_job(job)
    proj = narration_studio.get_project(proj_id)
    done_cnt = sum(1 for s in (proj.get("segments") or []) if s.get("status") == "done")
    rows = []
    if done_cnt >= 2:
        rows.append([{"text": f"🎞 Gabung {done_cnt} Segmen Jadi Film Utuh", "callback_data": f"nar_merge:{proj_id}"}])
    rows.append([{"text": "🎙 Buka Proyek", "callback_data": f"nar_view:{proj_id}"}])
    skip_note = f"\n• Dilewati (gagal): <code>{', '.join(f'Seg {n}' for n in fail_segs)}</code>" if fail_segs else ""
    send_text(
        chat_id,
        f"🏁 Selesai! <b>{ok_cnt}/{len(pending)} segmen</b> berhasil dirender.{skip_note}",
        reply_markup={"inline_keyboard": rows},
        parse_mode="HTML",
    )


def _handle_nar_merge(chat_id: int, proj_id: str, force: bool = False):
    _handle_pro_merge(chat_id, "nar", proj_id, force=force)


def _start_nar_from_audio_path(chat_id: int, msg_id: int, audio_path: str, theme: str):
    o = _nar_opts_for(chat_id)
    st_id = send_text(chat_id, "🎙 Memulai analisis audio narasi (transkrip lokal + rancangan visual AI)...", reply_to=msg_id)
    last_edit = [0.0]

    def prog(t: str):
        now = time.time()
        if now - last_edit[0] >= 2.0:
            edit_text(chat_id, st_id, t)
            last_edit[0] = now

    try:
        proj = narration_studio.create_project_from_audio(
            API_BASE,
            _auth_headers(),
            audio_path=audio_path,
            theme=theme,
            aspect_ratio=o["aspect_ratio"],
            ai_bg_volume=o["ai_bg_volume"],
            timeout=CFG.chat_timeout + 60,
            progress_cb=prog,
            owner_id=_sid(chat_id),
        )
        handle_nar_view(chat_id, proj["id"], edit_msg_id=st_id)
    except Exception as exc:
        edit_text(chat_id, st_id, f"❌ Gagal memproses audio narasi: {exc}", reply_markup={"inline_keyboard": [[{"text": "🎙 Studio Narasi", "callback_data": "act:nar_menu"}]]})


def _list_local_mp4s(chat_id: int | None = None) -> list[str]:
    dirs = [CFG.media_dir, storyboard.SB_MERGED_DIR, narration_studio.NAR_MERGED_DIR]
    found: list[str] = []
    uid = _sid(chat_id) if chat_id is not None else None
    adm = bot_access.is_admin(uid)
    for d in dirs:
        if os.path.isdir(d):
            for f in os.listdir(d):
                if not f.lower().endswith(".mp4"):
                    continue
                p = os.path.join(d, f)
                if uid is not None and not adm:
                    owner = bot_access.get_media_owner(p)
                    if owner != uid:
                        continue
                found.append(p)
    found.sort(key=os.path.getmtime, reverse=True)
    return found


def handle_gdrive_menu(chat_id: int, msg_id: int | None = None, edit_msg_id: int | None = None):
    PENDING_ACTION.pop(chat_id, None)
    uid = _sid(chat_id)
    is_adm = _is_admin_ctx(chat_id)
    st = gdrive_sync.get_status(uid, is_adm)
    conn_lbl = "🟢 Terhubung" if st["connected"] else "⚪ Belum terhubung"
    auto_lbl = "🟢 ON (otomatis untuk video >47 MB)" if st["auto_upload"] else "⚪ OFF"
    cli_lbl = "🟢 Client ID Pribadi" if st.get("has_custom_client") else "⚪ Default rclone (rentan limit)"
    text = (
        "☁️ <b>Google Drive (Auto-Upload File Besar)</b>\n\n"
        f"• Status: <b>{conn_lbl}</b>\n"
        f"• OAuth App: <b>{cli_lbl}</b>\n"
        + (f"• Kuota Drive: <code>{st['quota']}</code>\n" if st.get("quota") else "")
        + f"• Folder Tujuan: <code>{st['folder']}</code>\n"
        f"• Auto-Upload: <b>{auto_lbl}</b>"
    )
    rows = [
        [
            {"text": "🆔 Set Client ID Pribadi", "callback_data": "act:gdrive_client"},
            {"text": "🔑 Hubungkan (Token)", "callback_data": "act:gdrive_auth"},
        ],
    ]
    if st["connected"]:
        rows.append([
            {"text": "📤 Upload Video Terakhir", "callback_data": "act:gdrive_upload_last"},
            {"text": "📂 Pilih Video (300MB/dll)", "callback_data": "act:gdrive_pick"},
        ])
        rows.append([
            {"text": "🔄 Toggle Auto-Upload", "callback_data": "act:gdrive_toggle"},
            {"text": "📁 Ubah Folder", "callback_data": "act:gdrive_folder"},
        ])
        rows.append([
            {"text": "🔌 Putuskan GDrive", "callback_data": "act:gdrive_disc"},
        ])
    rows.append([{"text": "🏠 Menu Utama", "callback_data": "act:menu"}])
    markup = {"inline_keyboard": rows}
    if edit_msg_id:
        edit_text(chat_id, edit_msg_id, text, reply_markup=markup, parse_mode="HTML")
    else:
        send_text(chat_id, text, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")


def _process_nar_audio_obj(chat_id: int, msg_id: int | None, audio_obj: dict, theme: str):
    fsize = int(audio_obj.get("file_size") or 0)
    if fsize > 20 * 1024 * 1024:
        send_text(
            chat_id,
            "⚠️ Ukuran audio melebihi batas download Bot Telegram (20 MB).\n"
            "Silakan kirim versi <code>.mp3/.m4a</code> (< 20 MB) atau kirimkan <b>path file lokal Linux</b>-nya di menu <b>Studio Narasi</b>.",
            reply_to=msg_id,
            parse_mode="HTML",
        )
        return
    try:
        fpath, raw_audio = _download_tg_file_bytes(audio_obj["file_id"])
        ext = os.path.splitext(audio_obj.get("file_name") or fpath)[1] or ".ogg"
        narration_studio.ensure_dirs()
        saved_audio = os.path.join(narration_studio.NAR_AUDIO_DIR, f"audio_{int(time.time())}{ext}")
        with open(saved_audio, "wb") as af:
            af.write(raw_audio)
        _start_nar_from_audio_path(chat_id, msg_id, saved_audio, theme)
    except Exception as exc:
        send_text(chat_id, f"❌ Gagal mengunduh audio dari Telegram: {exc}", reply_to=msg_id)


def _detect_chat_intent(text: str) -> tuple[str, str] | None:
    """Deteksi perintah bahasa alami di chat normal agar tidak salah dianggap obrolan biasa."""
    s = (text or "").strip()
    if not s or s.endswith("?"):
        return None
    low = s.lower().strip()
    if re.match(
        r"^(?:kenapa|mengapa|apa(?:kah)?|bagaimana|gimana|kapan|siapa|dimana|di\s+mana|"
        r"berapa|bisakah|bisa\s+tidak|mau\s+tanya|tolong\s+jelaskan|explain|why|what|how)\b",
        low,
    ):
        return None
    if len(s) <= 45:
        if re.match(r"^(?:buka\s+)?menu(?:\s+utama)?$", low):
            return ("menu", "")
        if re.match(r"^(?:cek\s+)?status(?:\s+server)?$", low):
            return ("status", "")
        if re.match(r"^(?:cek\s+)?ip(?:\s+server)?$", low):
            return ("ip", "")
        if re.match(r"^(?:lihat\s+|cek\s+|daftar\s+)?akun(?:\s+muse)?$", low):
            return ("accounts", "")
        if re.match(r"^(?:stop|hentikan)(?:\s+semua|\s+proses)?$", low):
            return ("stop", "")
        if re.match(r"^(?:buka\s+)?(?:studio\s+)?narasi$", low):
            return ("narasi", "")
        if re.match(r"^(?:buka\s+)?(?:menu\s+)?(?:storyboard|serial)$", low):
            return ("storyboard", "")

    m_vid = re.match(
        r"^(?:tolong\s+)?(?:buat(?:kan|in)?|bikin(?:kan|in)?|generate|render|jadikan)\s+"
        r"(?:sebuah\s+)?video\b(?:\s+(?:tentang|dari|dengan|berupa|ini))*\s*[:\-]?\s*(.+)$",
        s,
        re.I | re.S,
    )
    if m_vid and len(m_vid.group(1).strip()) >= 3:
        return ("video", m_vid.group(1).strip())

    m_img = re.match(
        r"^(?:tolong\s+)?(?:buat(?:kan|in)?|bikin(?:kan|in)?|generate|lukis(?:kan)?|gambar(?:kan)?|"
        r"edit(?:kan)?|ubah(?:kan)?)\s+(?:sebuah\s+)?(?:gambar|foto|ilustrasi|image|picture)\b"
        r"(?:\s+(?:tentang|dari|dengan|ini|menjadi|jadi))*\s*[:\-]?\s*(.+)$",
        s,
        re.I | re.S,
    )
    if m_img and len(m_img.group(1).strip()) >= 3:
        return ("img", m_img.group(1).strip())
    return None


def handle_chat(chat_id: int, msg_id: int, text: str, image_data_url: str | None = None):
    send_chat_action(chat_id, "typing")
    with _STATE_LOCK:
        sess = _session_state(chat_id)
        history = sess["chat_history"]
        if image_data_url:
            content: list | str = [
                {"type": "text", "text": text or "Jelaskan gambar ini."},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ]
        else:
            content = text
        history.append({"role": "user", "content": content})
        if len(history) > MAX_HISTORY:
            del history[:-MAX_HISTORY]
        payload_messages = list(history)
    try:
        r = requests.post(
            f"{API_BASE}/v1/chat/completions",
            headers=_auth_headers(),
            json={"model": "gpt-4o", "messages": payload_messages, "stream": False},
            timeout=CFG.chat_timeout + 30,
        )
        if r.status_code >= 400:
            send_text(chat_id, f"❌ Error chat ({r.status_code}): {r.text[:400]}", reply_to=msg_id)
            return
        reply = (((r.json().get("choices") or [{}])[0]).get("message") or {}).get("content") or "(Kosong)"
        with _STATE_LOCK:
            sess = _session_state(chat_id)
            sess["chat_history"].append({"role": "assistant", "content": reply})
            if len(sess["chat_history"]) > MAX_HISTORY:
                del sess["chat_history"][:-MAX_HISTORY]
            _save_session_state(chat_id)
        send_text(chat_id, reply, reply_to=msg_id)
    except Exception as exc:
        send_text(chat_id, f"❌ Gagal menghubungi muse2api: {exc}", reply_to=msg_id)


def process_callback(cb: dict):
    cb_id = cb.get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    from_user = cb.get("from") or {}
    user_id = from_user.get("id")
    msg_id = msg.get("message_id")
    if not chat_id:
        return
    _set_thread_user(user_id, chat_id)
    try:
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": cb_id}, timeout=10)
        except Exception:
            pass

        acc_res = bot_access.check_access(user_id, chat_id, from_user)
        if data == "bill_check":
            if acc_res["allowed"]:
                send_main_menu(chat_id, edit_msg_id=msg_id)
            else:
                _send_access_blocked_message(chat_id, acc_res, edit_msg_id=msg_id)
            return
        if data.startswith("bill_req:"):
            if acc_res["status"] == "blocked":
                _send_access_blocked_message(chat_id, acc_res, edit_msg_id=msg_id)
                return
            ok_req, wait_s = bot_access.can_manual_request(int(user_id or chat_id))
            if ok_req:
                _notify_admin_access_request(acc_res["record"], is_renewal=(acc_res["status"] in ("expired", "approved")))
                edit_text(
                    chat_id,
                    msg_id,
                    "📨 <b>Permintaan telah dikirim ke Admin!</b>\n\n"
                    f"• User ID: <code>{user_id}</code>\n"
                    "Silakan tunggu persetujuan / perpanjangan durasi dari Admin.",
                    reply_markup={"inline_keyboard": [[{"text": "🔄 Cek Status Akses", "callback_data": "bill_check"}]]},
                    parse_mode="HTML",
                )
            else:
                send_text(chat_id, f"⏳ Permintaan baru saja dikirim. Tunggu {wait_s} detik sebelum mengirim ulang.")
            return

        if not acc_res["allowed"]:
            if acc_res.get("notify_admin"):
                _notify_admin_access_request(acc_res["record"], is_renewal=(acc_res["status"] == "expired"))
            _send_access_blocked_message(chat_id, acc_res)
            return

        _dispatch_callback(chat_id, msg_id, data)
    finally:
        _set_thread_user(None, None)


def _dispatch_callback(chat_id: int, msg_id: int | None, data: str):
    if data == "act:menu":
        send_main_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:stop_menu":
        handle_stop_menu(chat_id, edit_msg_id=msg_id)
    elif data.startswith("stop_job:"):
        job_id = data.split(":", 1)[1]
        with _STATE_LOCK:
            job = ACTIVE_JOBS.get(job_id)
        if not job or (not _is_admin_ctx(chat_id) and job.get("owner_id") != _sid(chat_id)):
            send_text(chat_id, "ℹ️ Proses sudah selesai atau tidak ditemukan.")
            return
        _cancel_job(job, chat_id)
        edit_text(
            chat_id,
            msg_id,
            f"🛑 Menghentikan proses: <b>{_esc(job['title'])}</b>...",
            reply_markup=_back_menu_markup(),
            parse_mode="HTML",
        )
    elif data.startswith("stop_srv:"):
        tid = data.split(":", 1)[1]
        ok_stop = _cancel_server_task(tid, chat_id)
        send_text(
            chat_id,
            f"🛑 Tugas <code>{tid}</code> {'berhasil dihentikan.' if ok_stop else 'gagal dihentikan / sudah selesai.'}",
            parse_mode="HTML",
        )
        handle_stop_menu(chat_id, edit_msg_id=msg_id)
    elif data == "stop_all":
        jobs = _list_active_jobs_for(chat_id)
        cnt = 0
        for j in jobs:
            _cancel_job(j, chat_id)
            cnt += 1
        try:
            r = requests.get(f"{API_BASE}/admin/tasks?limit=30", headers=_auth_headers(chat_id), timeout=8)
            if r.ok:
                for t in r.json().get("tasks") or []:
                    if t.get("status") in ("queued", "processing", "pending", "running", "in_progress"):
                        if _cancel_server_task(t["id"], chat_id):
                            cnt += 1
        except Exception:
            pass
        edit_text(
            chat_id,
            msg_id,
            f"🛑 Perintah stop dikirim ke <b>{cnt}</b> proses aktif.",
            reply_markup=_back_menu_markup(),
            parse_mode="HTML",
        )
    elif data.startswith("chatphoto:"):
        act = data.split(":", 1)[1]
        with _STATE_LOCK:
            saved = PENDING_CHAT_PHOTO.get(chat_id)
        if act == "cancel":
            with _STATE_LOCK:
                PENDING_CHAT_PHOTO.pop(chat_id, None)
            if PENDING_ACTION.get(chat_id) in ("chatphoto_video", "chatphoto_img"):
                PENDING_ACTION.pop(chat_id, None)
            edit_text(chat_id, msg_id, "❌ Dibatalkan.", reply_markup=_back_menu_markup())
            return
        if not saved:
            edit_text(chat_id, msg_id, "⚠️ Gambar sesi sebelumnya sudah kedaluwarsa. Silakan kirim ulang gambarnya.", reply_markup=_back_menu_markup())
            return
        img_url = saved["image_url"]
        img_urls = saved.get("image_urls") or ([img_url] if img_url else [])
        caption = saved.get("caption") or ""
        orig_mid = saved.get("msg_id")
        if act == "video":
            if caption:
                with _STATE_LOCK:
                    PENDING_CHAT_PHOTO.pop(chat_id, None)
                try:
                    tg_call("deleteMessage", {"chat_id": chat_id, "message_id": msg_id})
                except Exception:
                    pass
                handle_video(chat_id, orig_mid, caption, image_data_urls=img_urls)
            else:
                PENDING_ACTION[chat_id] = "chatphoto_video"
                edit_text(
                    chat_id,
                    msg_id,
                    "🎬 <b>Jadikan Video (Image-to-Video)</b>\n\n"
                    "Kirimkan deskripsi/prompt gerakannya ke chat ini, atau klik tombol di bawah untuk langsung menganimasikan gambar:",
                    reply_markup={"inline_keyboard": [
                        [{"text": "⚡ Langsung Animasikan", "callback_data": "chatphoto:video_now"}],
                        [{"text": "❌ Batal", "callback_data": "chatphoto:cancel"}],
                    ]},
                    parse_mode="HTML",
                )
        elif act == "video_now":
            with _STATE_LOCK:
                PENDING_CHAT_PHOTO.pop(chat_id, None)
            PENDING_ACTION.pop(chat_id, None)
            try:
                tg_call("deleteMessage", {"chat_id": chat_id, "message_id": msg_id})
            except Exception:
                pass
            handle_video(chat_id, orig_mid, caption or "Animasikan gambar ini secara natural", image_data_urls=img_urls)
        elif act == "img":
            if caption:
                with _STATE_LOCK:
                    PENDING_CHAT_PHOTO.pop(chat_id, None)
                try:
                    tg_call("deleteMessage", {"chat_id": chat_id, "message_id": msg_id})
                except Exception:
                    pass
                handle_image(chat_id, orig_mid, caption, image_data_urls=img_urls)
            else:
                PENDING_ACTION[chat_id] = "chatphoto_img"
                edit_text(
                    chat_id,
                    msg_id,
                    "🎨 <b>Edit Gambar (Image-to-Image)</b>\n\n"
                    "Kirimkan instruksi perubahan gambarnya (contoh: <code>ubah menjadi gaya kartun 2D, ganti latar malam hari</code>):",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "chatphoto:cancel"}]]},
                    parse_mode="HTML",
                )
        elif act == "chat":
            with _STATE_LOCK:
                PENDING_CHAT_PHOTO.pop(chat_id, None)
            edit_text(chat_id, msg_id, "💬 Menganalisis gambar dengan AI...")
            handle_chat(chat_id, orig_mid, caption or "Jelaskan gambar ini.", image_data_url=img_url)
        elif act == "add_more":
            for u in img_urls:
                _add_ref_photo(chat_id, u)
            cnt = len(_get_ref_photos(chat_id))
            with _STATE_LOCK:
                PENDING_CHAT_PHOTO.pop(chat_id, None)
            PENDING_ACTION[chat_id] = "refbuf_video"
            edit_text(
                chat_id,
                msg_id,
                f"🖼 <b>Foto disimpan ke referensi ({cnt}/{MAX_REF_PHOTOS})!</b>\n\n"
                "Kirim <b>foto berikutnya</b> (maks 5 foto) atau langsung ketik <b>prompt teks</b> untuk membuatnya sekarang:",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": f"🎬 Jadikan Video ({cnt} foto)", "callback_data": "chatphoto:run_video_buf"},
                            {"text": f"🎨 Jadikan Gambar ({cnt} foto)", "callback_data": "chatphoto:run_img_buf"},
                        ],
                        [{"text": "🗑 Reset Foto", "callback_data": "act:refbuf_clr:video"}, {"text": "❌ Batal", "callback_data": "act:cancel"}],
                    ]
                },
                parse_mode="HTML",
            )
    elif data in ("chatphoto:run_video_buf", "chatphoto:run_img_buf"):
        is_vid = data.endswith("video_buf")
        PENDING_ACTION[chat_id] = "refbuf_video" if is_vid else "refbuf_img"
        cnt = len(_get_ref_photos(chat_id))
        edit_text(
            chat_id,
            msg_id,
            f"{'🎬' if is_vid else '🎨'} <b>{cnt} Foto Referensi Siap!</b>\n\nKirimkan prompt teksnya sekarang:",
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
    elif data.startswith("act:refbuf:"):
        target = data.split(":", 2)[2]
        PENDING_ACTION[chat_id] = f"refbuf_{target}"
        cnt = len(_get_ref_photos(chat_id))
        edit_text(
            chat_id,
            msg_id,
            f"🖼 <b>Mode Kumpul Multi-Foto Referensi ({cnt}/{MAX_REF_PHOTOS})</b>\n\n"
            "Kirimkan 1–5 foto (bisa satu per satu atau langsung album), lalu kirim <b>prompt teks</b> saat siap generate:",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🗑 Reset Foto", "callback_data": f"act:refbuf_clr:{target}"}],
                    [{"text": "⬅️ Kembali", "callback_data": "act:video_prompt" if target == "video" else "act:img_prompt"}],
                ]
            },
            parse_mode="HTML",
        )
    elif data.startswith("act:refbuf_clr:"):
        target = data.split(":", 2)[2]
        _pop_ref_photos(chat_id)
        if target == "img":
            PENDING_ACTION[chat_id] = "img"
            txt, markup = _image_panel_content(chat_id)
        else:
            PENDING_ACTION[chat_id] = "video"
            txt, markup = _video_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("mail_inbox_i:"):
        idx = int(data.split(":", 1)[1])
        addr = _get_recent_email(chat_id, idx)
        _handle_mail_inbox(chat_id, addr or "", edit_msg_id=msg_id, idx=idx)
    elif data.startswith("login_i:"):
        idx = int(data.split(":", 1)[1])
        addr = _get_recent_email(chat_id, idx)
        if addr:
            handle_login(chat_id, None, addr)
        else:
            edit_text(chat_id, msg_id, "❌ Email tidak ditemukan. Buat email baru di /newmail.", reply_markup=_back_menu_markup())
    elif data.startswith("chataudio:"):
        act = data.split(":", 1)[1]
        with _STATE_LOCK:
            saved_a = PENDING_CHAT_AUDIO.pop(chat_id, None)
        if act == "cancel" or not saved_a:
            edit_text(chat_id, msg_id, "❌ Dibatalkan." if act == "cancel" else "⚠️ File audio sudah kedaluwarsa. Kirim ulang audionya.", reply_markup=_back_menu_markup())
            return
        try:
            tg_call("deleteMessage", {"chat_id": chat_id, "message_id": msg_id})
        except Exception:
            pass
        _process_nar_audio_obj(chat_id, saved_a.get("msg_id"), saved_a["audio_obj"], saved_a.get("caption") or "")
    elif data == "act:my_billing":
        handle_my_billing(chat_id, edit_msg_id=msg_id)
    elif data == "act:bill_menu":
        if not _is_admin_ctx(chat_id):
            send_text(chat_id, "⛔ Menu Kelola Billing hanya untuk Admin.")
            return
        handle_billing_menu(chat_id, edit_msg_id=msg_id)
    elif data.startswith("bill_page:"):
        if not _is_admin_ctx(chat_id):
            return
        handle_billing_menu(chat_id, edit_msg_id=msg_id, page=int(data.split(":", 1)[1]))
    elif data.startswith("bill_user:"):
        if not _is_admin_ctx(chat_id):
            return
        handle_billing_user(chat_id, int(data.split(":", 1)[1]), edit_msg_id=msg_id)
    elif data == "bill_add_manual":
        if not _is_admin_ctx(chat_id):
            return
        PENDING_ACTION[chat_id] = "bill_add_manual"
        edit_text(
            chat_id,
            msg_id,
            "➕ <b>Tambah / Atur Akses User ID Manual</b>\n\n"
            "Kirimkan <b>User ID Telegram</b> (atau langsung sertakan durasi):\n"
            "• <code>123456789</code>\n"
            "• <code>123456789 7 hari</code>\n"
            "• <code>123456789 12j</code> atau <code>123456789 permanen</code>",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:bill_menu"}]]},
            parse_mode="HTML",
        )
    elif data.startswith("bill_set:") or data.startswith("bill_add:"):
        if not _is_admin_ctx(chat_id):
            return
        act_kind, uid_s, code = data.split(":", 2)
        target_uid = int(uid_s)
        preset = bot_access.resolve_preset(code)
        if not preset:
            return
        sec, label = preset
        extend = act_kind == "bill_add"
        rec = bot_access.approve_user(target_uid, sec, label, admin_id=_sid(chat_id), extend=extend)
        _notify_user_approved(rec, extended=extend)
        handle_billing_user(chat_id, target_uid, edit_msg_id=msg_id)
    elif data.startswith("bill_custom:") or data.startswith("bill_add_custom:"):
        if not _is_admin_ctx(chat_id):
            return
        act_kind, uid_s = data.split(":", 1)
        target_uid = int(uid_s)
        is_add = act_kind == "bill_add_custom"
        PENDING_ACTION[chat_id] = f"{'bill_add_custom' if is_add else 'bill_custom'}:{target_uid}"
        mode_lbl = "Tambah Durasi Custom (ditambah ke sisa waktu)" if is_add else "Set Durasi Custom (mulai dari sekarang)"
        edit_text(
            chat_id,
            msg_id,
            f"✏️ <b>{mode_lbl}</b> untuk ID <code>{target_uid}</code>\n\n"
            "Ketik durasi sesuai keinginan Anda:\n"
            "• <code>30m</code> (30 menit)\n"
            "• <code>12j</code> / <code>12 jam</code>\n"
            "• <code>5 hari</code> / <code>2 minggu</code> / <code>1 bulan</code>\n"
            "• <code>1 hari 12 jam</code>\n"
            "• <code>permanen</code> (tanpa batas waktu)",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"bill_user:{target_uid}"}]]},
            parse_mode="HTML",
        )
    elif data.startswith("bill_block:"):
        if not _is_admin_ctx(chat_id):
            return
        target_uid = int(data.split(":", 1)[1])
        rec = bot_access.block_user(target_uid)
        if rec and rec.get("chat_id"):
            try:
                send_text(int(rec["chat_id"]), "⛔ Akses bot Anda telah dicabut / diblokir oleh Admin.")
            except Exception:
                pass
        handle_billing_user(chat_id, target_uid, edit_msg_id=msg_id)
    elif data.startswith("bill_del:"):
        if not _is_admin_ctx(chat_id):
            return
        target_uid = int(data.split(":", 1)[1])
        bot_access.delete_user(target_uid)
        handle_billing_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:cancel":
        PENDING_ACTION.pop(chat_id, None)
        send_main_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:status":
        handle_status(chat_id, edit_msg_id=msg_id)
    elif data == "act:ip":
        handle_ip(chat_id, edit_msg_id=msg_id)
    elif data == "act:gdrive_menu":
        handle_gdrive_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:gdrive_client":
        PENDING_ACTION[chat_id] = "gdrive_client"
        edit_text(
            chat_id,
            msg_id,
            "🆔 <b>Set Google OAuth Client ID Pribadi</b>\n\n"
            "Untuk menghindari error <code>403 rate_limit_exceeded</code> bawaan rclone:\n"
            "1. Buka <code>console.cloud.google.com</code> → buat Project → aktifkan <b>Google Drive API</b>\n"
            "2. Buka <b>Google Auth Platform / OAuth consent screen</b> → pilih <b>External</b> → tambahkan email Gmail Anda ke <b>Test users</b>\n"
            "3. Buka <b>Clients / Credentials</b> → <b>Create OAuth client ID</b> → pilih <b>Desktop app</b>\n"
            "4. Kirimkan ke sini dengan format:\n<code>CLIENT_ID CLIENT_SECRET</code>",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:gdrive_menu"}]]},
            parse_mode="HTML",
        )
    elif data == "act:gdrive_auth":
        PENDING_ACTION[chat_id] = "gdrive_token"
        cid, csec = gdrive_sync.get_client_credentials(_sid(chat_id), _is_admin_ctx(chat_id))
        if cid and csec:
            cmd_line = f'~/.local/bin/rclone authorize "drive" "{cid}" "{csec}"'
        else:
            cmd_line = '~/.local/bin/rclone authorize "drive"'
        edit_text(
            chat_id,
            msg_id,
            "🔑 <b>Hubungkan Akun Google Drive (Gmail)</b>\n\n"
            "1. Jalankan perintah ini di terminal Linux Anda:\n"
            f"<code>{cmd_line}</code>\n"
            "2. Login memakai akun Gmail Anda di browser dan izinkan akses.\n"
            "3. Salin JSON token yang muncul (diawali <code>{\"access_token\":...}</code>) lalu <b>kirim ke chat ini</b>.",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:gdrive_menu"}]]},
            parse_mode="HTML",
        )
    elif data == "act:gdrive_toggle":
        uid = _sid(chat_id)
        is_adm = _is_admin_ctx(chat_id)
        cur = gdrive_sync.is_auto_upload_enabled(uid, is_adm)
        if is_adm:
            _save_env_var("MUSE2API_GDRIVE_AUTO", "0" if cur else "1")
        else:
            gdrive_sync.set_auto_upload_enabled(not cur, uid, is_adm)
        handle_gdrive_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:gdrive_folder":
        PENDING_ACTION[chat_id] = "gdrive_folder"
        edit_text(
            chat_id,
            msg_id,
            f"📁 Folder saat ini: <code>{gdrive_sync.get_folder(_sid(chat_id), _is_admin_ctx(chat_id))}</code>\n\nKirimkan nama folder baru di Google Drive (mis. <code>Muse2API/Serial</code>):",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:gdrive_menu"}]]},
            parse_mode="HTML",
        )
    elif data == "act:gdrive_disc":
        gdrive_sync.disconnect(_sid(chat_id), _is_admin_ctx(chat_id))
        handle_gdrive_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:gdrive_upload_last":
        mp4s = _list_local_mp4s(chat_id)
        if not mp4s:
            edit_text(chat_id, msg_id, "⚠️ Belum ada file video .mp4 di server.", reply_markup={"inline_keyboard": [[{"text": "⬅️ Kembali", "callback_data": "act:gdrive_menu"}]]})
            return
        latest = mp4s[0]
        sz = os.path.getsize(latest) // (1024 * 1024)
        edit_text(chat_id, msg_id, f"☁️ Mengunggah <code>{os.path.basename(latest)}</code> ({sz} MB) ke Google Drive...", parse_mode="HTML")
        try:
            res = gdrive_sync.upload_file(latest, owner_id=_sid(chat_id), is_admin=_is_admin_ctx(chat_id))
            edit_text(
                chat_id,
                msg_id,
                f"✅ <b>Upload Google Drive selesai!</b>\n\n"
                f"• File: <code>{res['remote_path']}</code> ({res['size_mb']} MB)\n"
                f"• Link: {res.get('url') or '(tersimpan di folder Drive Anda)'}",
                reply_markup={"inline_keyboard": [[{"text": "☁️ Menu GDrive", "callback_data": "act:gdrive_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
                parse_mode="HTML",
            )
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal upload ke Google Drive: {exc}", reply_markup={"inline_keyboard": [[{"text": "☁️ Menu GDrive", "callback_data": "act:gdrive_menu"}]]})
    elif data == "act:gdrive_pick":
        mp4s = _list_local_mp4s(chat_id)
        if not mp4s:
            edit_text(chat_id, msg_id, "⚠️ Belum ada file video .mp4 di server.", reply_markup={"inline_keyboard": [[{"text": "⬅️ Kembali", "callback_data": "act:gdrive_menu"}]]})
            return
        rows = []
        for idx, p in enumerate(mp4s[:10]):
            sz = os.path.getsize(p) // (1024 * 1024)
            rows.append([{"text": f"☁️ {os.path.basename(p)[:24]} ({sz} MB)", "callback_data": f"gd_up:{idx}"}])
        rows.append([{"text": "⬅️ Kembali", "callback_data": "act:gdrive_menu"}])
        edit_text(chat_id, msg_id, "📂 <b>Pilih Video untuk Diunggah ke Google Drive:</b>", reply_markup={"inline_keyboard": rows}, parse_mode="HTML")
    elif data.startswith("gd_up:"):
        idx = int(data.split(":", 1)[1])
        mp4s = _list_local_mp4s(chat_id)
        if idx < 0 or idx >= len(mp4s):
            handle_gdrive_menu(chat_id, edit_msg_id=msg_id)
            return
        target = mp4s[idx]
        sz = os.path.getsize(target) // (1024 * 1024)
        edit_text(chat_id, msg_id, f"☁️ Mengunggah <code>{os.path.basename(target)}</code> ({sz} MB) ke Google Drive...", parse_mode="HTML")
        try:
            res = gdrive_sync.upload_file(target, owner_id=_sid(chat_id), is_admin=_is_admin_ctx(chat_id))
            edit_text(
                chat_id,
                msg_id,
                f"✅ <b>Upload Google Drive selesai!</b>\n\n"
                f"• File: <code>{res['remote_path']}</code> ({res['size_mb']} MB)\n"
                f"• Link: {res.get('url') or '(tersimpan di folder Drive Anda)'}",
                reply_markup={"inline_keyboard": [[{"text": "☁️ Menu GDrive", "callback_data": "act:gdrive_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
                parse_mode="HTML",
            )
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal upload ke Google Drive: {exc}", reply_markup={"inline_keyboard": [[{"text": "☁️ Menu GDrive", "callback_data": "act:gdrive_menu"}]]})
    elif data == "act:ovpn_menu":
        handle_ovpn_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:mvpn_menu":
        handle_mvpn_menu(chat_id, edit_msg_id=msg_id)
    elif data.startswith("mvpn:"):
        if not _is_admin_ctx(chat_id):
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "up":
            cnt = int(parts[2]) if len(parts) > 2 else 3
            edit_text(chat_id, msg_id, f"⚡ Menyalakan {cnt} tunnel Multi-VPN Proxy (sekitar 5–18 detik)...")
            ok, res = vpn_proxy_pool.start_pool(count=cnt)
            if ok:
                txt, markup = _mvpn_panel_content(check_ip=True)
                edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
            else:
                edit_text(
                    chat_id,
                    msg_id,
                    f"❌ Gagal menyalakan Multi-VPN Proxy:\n<code>{html.escape(str(res))}</code>",
                    reply_markup={"inline_keyboard": [[{"text": "🔄 Kembali", "callback_data": "act:mvpn_menu"}]]},
                    parse_mode="HTML",
                )
        elif action == "down":
            edit_text(chat_id, msg_id, "⏹ Mematikan seluruh tunnel Multi-VPN Proxy...")
            vpn_proxy_pool.stop_pool()
            handle_mvpn_menu(chat_id, edit_msg_id=msg_id)
        elif action == "checkip":
            edit_text(chat_id, msg_id, "🧪 Mengecek IP keluar tiap slot Multi-VPN Proxy...")
            handle_mvpn_menu(chat_id, edit_msg_id=msg_id, check_ip=True)
        elif action in ("assign", "clear_acc"):
            clear = action == "clear_acc"
            edit_text(chat_id, msg_id, "🧹 Menghapus proxy semua akun..." if clear else "🔄 Membagikan proxy Multi-VPN merata ke seluruh akun...")
            try:
                stats = vpn_proxy_pool.assign_proxies_to_accounts(API_BASE, _auth_headers(), clear=clear)
                msg = (
                    f"{'🧹' if clear else '✅'} <b>Selesai</b>\n\n"
                    f"• Diubah: <b>{stats['updated']}</b> akun\n"
                    f"• Tetap/Sama: <b>{stats['unchanged']}</b> akun\n"
                    f"• Sedang sibuk (dilewati): <b>{stats['skipped_busy']}</b> akun\n"
                    f"• Gagal: <b>{stats['errors']}</b> akun"
                )
            except Exception as exc:
                msg = f"❌ Gagal memperbarui proxy akun: {html.escape(str(exc))}"
            edit_text(
                chat_id,
                msg_id,
                msg,
                reply_markup={"inline_keyboard": [[{"text": "🌐 Kembali ke Multi-VPN", "callback_data": "act:mvpn_menu"}]]},
                parse_mode="HTML",
            )
    elif data == "act:ovpn_upload":
        PENDING_ACTION[chat_id] = "ovpn_upload"
        edit_text(
            chat_id,
            msg_id,
            "📤 <b>Upload Profil OpenVPN</b>\n\n"
            "Kirim file <code>.ovpn</code> ke chat ini sekarang.\n"
            "Jika perlu username & password, tulis di caption: <code>username password</code>",
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
    elif data == "act:ovpn_auth":
        PENDING_ACTION[chat_id] = "ovpn_auth"
        edit_text(
            chat_id,
            msg_id,
            "🔑 <b>Set Username & Password OpenVPN (ProtonVPN / OVPN)</b>\n\n"
            "Kirimkan <code>username password</code> (dipisah spasi atau baris baru) untuk diterapkan ke semua profil <code>.ovpn</code>:",
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
    elif data.startswith("ovpn_conn:"):
        name = data.split(":", 1)[1]
        edit_text(chat_id, msg_id, f"⏳ Menghubungkan OpenVPN (<code>{name}</code>)...", parse_mode="HTML")
        ok, detail = vpn_ovpn.connect(name)
        ip_info = _get_ip_info()
        icon = "✅" if ok else "❌"
        edit_text(
            chat_id,
            msg_id,
            f"{icon} <b>{detail}</b>\n\n• IP Publik sekarang: <code>{ip_info['public_ip']}</code>"
            + (f" ({ip_info['location']})" if ip_info["location"] else ""),
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🛡 Menu VPN", "callback_data": "act:ovpn_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]
                ]
            },
            parse_mode="HTML",
        )
    elif data == "act:ovpn_auto_toggle":
        st = vpn_ovpn.get_state()
        new_val = not bool(st.get("auto_reconnect", True))
        vpn_ovpn.set_auto_reconnect(new_val)
        if new_val:
            up, _ = vpn_ovpn.is_connected()
            if not up:
                edit_text(chat_id, msg_id, "🔄 Auto-Reconnect diaktifkan. Menghubungkan VPN...")
                vpn_ovpn.ensure_connected()
        handle_ovpn_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:ovpn_disc":
        edit_text(chat_id, msg_id, "🔌 Memutuskan OpenVPN...")
        ok, detail = vpn_ovpn.disconnect(manual=True)
        ip_info = _get_ip_info()
        edit_text(
            chat_id,
            msg_id,
            f"{'✅' if ok else '❌'} {detail}\n• IP Publik: <code>{ip_info['public_ip']}</code>\n"
            "<i>Auto-Reconnect dijeda sementara sampai Anda hubungkan lagi atau aktifkan di menu VPN.</i>",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🛡 Menu VPN", "callback_data": "act:ovpn_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]
                ]
            },
            parse_mode="HTML",
        )
    elif data == "act:ovpn_del_menu":
        profiles = vpn_ovpn.list_profiles()
        rows = [[{"text": f"🗑 Hapus {p}", "callback_data": f"ovpn_del:{p}"}] for p in profiles[:10]]
        rows.append([{"text": "⬅️ Kembali", "callback_data": "act:ovpn_menu"}])
        edit_text(chat_id, msg_id, "Pilih profil .ovpn yang ingin dihapus:", reply_markup={"inline_keyboard": rows})
    elif data.startswith("ovpn_del:"):
        name = data.split(":", 1)[1]
        vpn_ovpn.delete_profile(name)
        handle_ovpn_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:proxy_menu":
        handle_proxy_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:proxy_set_all":
        PENDING_ACTION[chat_id] = "proxy_all"
        edit_text(
            chat_id,
            msg_id,
            "🌐 <b>Pasang Proxy Global (Semua Akun)</b>\n\n"
            "Kirimkan alamat proxy HTTP atau SOCKS5:\n"
            "• <code>socks5://user:pass@ip:port</code>\n"
            "• <code>http://user:pass@ip:port</code>\n"
            "• <code>ip:port:user:pass</code> atau <code>ip:port</code>",
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
    elif data == "act:proxy_pick_acc":
        try:
            ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=15)
            ar.raise_for_status()
            accs = ar.json().get("accounts") or []
            if not accs:
                edit_text(chat_id, msg_id, "Belum ada akun.", reply_markup=_back_menu_markup())
                return
            rows = [
                [{"text": f"🎯 {a.get('label') or a['id']}", "callback_data": f"proxy_acc:{a['id']}"}]
                for a in accs[:10]
            ]
            rows.append([{"text": "⬅️ Kembali", "callback_data": "act:proxy_menu"}])
            edit_text(chat_id, msg_id, "Pilih akun yang ingin dipasangi proxy:", reply_markup={"inline_keyboard": rows})
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal memuat akun: {exc}", reply_markup=_back_menu_markup())
    elif data.startswith("proxy_acc:"):
        aid = data.split(":", 1)[1].strip()
        PENDING_ACTION[chat_id] = f"proxy_one:{aid}"
        edit_text(
            chat_id,
            msg_id,
            f"🎯 <b>Pasang Proxy untuk Akun <code>{aid}</code></b>\n\n"
            "Kirimkan alamat proxy (<code>socks5://...</code> atau <code>http://...</code>):",
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
    elif data == "act:proxy_test":
        _handle_proxy_test(chat_id, msg_id)
    elif data == "act:proxy_clear_all":
        _save_env_var("MUSE2API_DEFAULT_PROXY", "")
        cleared = 0
        try:
            ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=15)
            if ar.ok:
                for a in ar.json().get("accounts") or []:
                    pr = requests.patch(f"{API_BASE}/admin/accounts/{a['id']}", headers=_auth_headers(), json={"proxy": None}, timeout=15)
                    if pr.ok:
                        cleared += 1
        except Exception:
            pass
        edit_text(
            chat_id,
            msg_id,
            f"🚫 Proxy global dihapus dan proxy dicabut dari <b>{cleared} akun</b>.",
            reply_markup={"inline_keyboard": [[{"text": "🌐 Menu Proxy", "callback_data": "act:proxy_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
            parse_mode="HTML",
        )
    elif data == "act:accounts":
        handle_accounts(chat_id, edit_msg_id=msg_id)
    elif data == "act:newmail":
        handle_newmail(chat_id, edit_msg_id=msg_id)
    elif data == "act:login_prompt":
        PENDING_ACTION[chat_id] = "login"
        edit_text(
            chat_id,
            msg_id,
            "🔐 <b>Login Otomatis muse.ai (Single / Multi)</b>\n\n"
            "Kirimkan <b>1 atau beberapa email</b> sekaligus (pisahkan dengan enter, spasi, atau koma):\n"
            "<code>akun1@xzm.web.id\nakun2@xzm.web.id</code>",
            reply_markup=_cancel_markup(),
            parse_mode="HTML",
        )
    elif data == "act:img_prompt":
        PENDING_ACTION[chat_id] = "img"
        txt, markup = _image_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data == "act:video_prompt":
        PENDING_ACTION[chat_id] = "video"
        txt, markup = _video_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data == "act:video_from_sb":
        PENDING_ACTION.pop(chat_id, None)
        sbs = storyboard.list_storyboards(owner_id=_sid(chat_id), include_unowned=_is_admin_ctx(chat_id))
        if not sbs:
            edit_text(
                chat_id,
                msg_id,
                "📖 Belum ada Storyboard yang dibuat.\n\nBuat Storyboard baru dulu dengan AI atau manual:",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "✨ Buat Storyboard (AI)", "callback_data": "act:sb_new_ai"},
                            {"text": "✍️ Tulis Manual", "callback_data": "act:sb_new_manual"},
                        ],
                        [{"text": "⬅️ Kembali ke Buat Video", "callback_data": "act:video_prompt"}],
                    ]
                },
            )
            return
        rows = []
        for sb in sbs[:10]:
            eps = sb.get("episodes") or []
            done_cnt = sum(1 for e in eps if e.get("status") == "done")
            next_ep = next((e for e in eps if e.get("status") != "done"), None)
            if next_ep:
                rows.append([
                    {"text": f"📖 {sb.get('title', 'Serial')[:18]} ({done_cnt}/{len(eps)})", "callback_data": f"sb_view:{sb['id']}"},
                    {"text": f"🎬 Render Ep {next_ep['num']}", "callback_data": f"sb_render:{sb['id']}:{next_ep['num']}"},
                ])
            else:
                rows.append([
                    {"text": f"📖 {sb.get('title', 'Serial')[:18]} (✅ {len(eps)} Ep)", "callback_data": f"sb_view:{sb['id']}"},
                    {"text": "➕ Lanjut Ep Baru (AI)", "callback_data": f"sb_add_ai:{sb['id']}"},
                ])
        rows.append([
            {"text": "✨ Storyboard AI Baru", "callback_data": "act:sb_new_ai"},
            {"text": "⬅️ Kembali", "callback_data": "act:video_prompt"},
        ])
        edit_text(
            chat_id,
            msg_id,
            "📖 <b>Pilih Storyboard untuk Buat / Lanjut Video</b>\n\n"
            "Klik <b>🎬 Render Ep X</b> untuk langsung melanjutkan episode berikutnya, atau klik judul storyboard untuk opsi lengkap:",
            reply_markup={"inline_keyboard": rows},
            parse_mode="HTML",
        )
    elif data.startswith("sb_add_ai:"):
        sb_id = data.split(":", 1)[1]
        if not _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            handle_sb_menu(chat_id, edit_msg_id=msg_id)
            return
        edit_text(chat_id, msg_id, "✨ Sedang menyusun episode lanjutan dari storyboard...")
        try:
            sb, new_ep = storyboard.append_episode_via_muse(API_BASE, _auth_headers(), sb_id, timeout=CFG.chat_timeout + 30)
            edit_text(
                chat_id,
                msg_id,
                f"✅ <b>Episode {new_ep['num']} ditambahkan ke {sb.get('title')}!</b>\n\n"
                f"• Judul: <b>{new_ep['title']}</b>\n"
                f"• Adegan: <i>{new_ep['prompt'][:350]}</i>",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": f"🎬 Langsung Render Ep {new_ep['num']}", "callback_data": f"sb_render:{sb_id}:{new_ep['num']}"}],
                        [{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}],
                    ]
                },
                parse_mode="HTML",
            )
        except Exception as exc:
            edit_text(
                chat_id,
                msg_id,
                f"❌ Gagal menambah episode lanjutan: {exc}",
                reply_markup={"inline_keyboard": [[{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}]]},
            )
    elif data.startswith("vopt:"):
        PENDING_ACTION[chat_id] = "video"
        _, key, val = data.split(":", 2)
        opts = _video_opts_for(chat_id)
        if key == "pick" and val == "voice":
            txt, markup = _voice_panel_content(opts, "vvoc")
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
            return
        if key == "dur":
            opts["duration"] = int(val)
        elif key == "ar":
            opts["aspect_ratio"] = val
        elif key == "mode":
            opts["video_mode"] = val
        elif key == "style":
            opts["visual_style"] = val
        _save_session_state(chat_id)
        txt, markup = _video_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("vvoc:") or data.startswith("sbvoc:"):
        prefix, sub, val = data.split(":", 2)
        is_sb = prefix == "sbvoc"
        PENDING_ACTION[chat_id] = "sb_new_ai" if is_sb else "video"
        target = _sb_opts_for(chat_id) if is_sb else _video_opts_for(chat_id)
        if sub == "pick":
            txt, markup = (
                _voice_accent_picker_content(target, prefix)
                if val == "acc"
                else _voice_panel_content(target, prefix)
            )
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
            return
        if sub == "back":
            txt, markup = _sb_ai_panel_content(chat_id) if is_sb else _video_panel_content(chat_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
            return
        _apply_voice_choice(target, sub, val)
        _save_session_state(chat_id)
        txt, markup = _voice_panel_content(target, prefix)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("iopt:"):
        PENDING_ACTION[chat_id] = "img"
        _, key, val = data.split(":", 2)
        if key == "ar":
            _image_opts_for(chat_id)["aspect_ratio"] = val
        _save_session_state(chat_id)
        txt, markup = _image_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data == "act:sb_menu":
        handle_sb_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:sb_new_ai":
        PENDING_ACTION[chat_id] = "sb_new_ai"
        txt, markup = _sb_ai_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sbopt:") or data.startswith("sbmopt:"):
        prefix, key, val = data.split(":", 2)
        is_manual = prefix == "sbmopt"
        PENDING_ACTION[chat_id] = "sb_new_manual" if is_manual else "sb_new_ai"
        o = _sb_opts_for(chat_id)
        if key == "pick":
            if val == "voice":
                txt, markup = _voice_panel_content(o, "sbvoc")
            else:
                cur_val = o.get("video_style") or "" if val == "style" else (o.get("story_visual") or "" if val == "svis" else o.get("genre") or "")
                txt, markup = _sb_picker_content(val, cur_val)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
            return
        if key == "num":
            o["num_episodes"] = int(val)
        elif key == "dur":
            o["duration"] = int(val)
        elif key == "ar":
            o["aspect_ratio"] = val
        elif key == "vstyle":
            o["visual_style"] = val
            if "story telling" in str(o.get("video_style") or "").lower():
                if o.get("story_visual") and storyboard.detect_visual_style_key(o["story_visual"]) != val:
                    o["story_visual"] = ""
            elif o.get("video_style") and storyboard.detect_visual_style_key(o["video_style"]) != val:
                o["video_style"] = ""
        elif key in ("style", "set_style"):
            if key == "set_style":
                idx = int(val)
                nxt_style = _SB_VIDEO_STYLES[idx] if 0 <= idx < len(_SB_VIDEO_STYLES) else ""
            else:
                cur = o.get("video_style") or ""
                nxt_style = _SB_VIDEO_STYLES[
                    (_SB_VIDEO_STYLES.index(cur) + 1) % len(_SB_VIDEO_STYLES)
                    if cur in _SB_VIDEO_STYLES else 1
                ]
            o["video_style"] = nxt_style
            if "story telling" in nxt_style.lower() and o.get("story_visual"):
                o["visual_style"] = storyboard.detect_visual_style_key(o["story_visual"])
            else:
                o["visual_style"] = storyboard.detect_visual_style_key(nxt_style) if nxt_style else ""
        elif key in ("svis", "set_svis"):
            if key == "set_svis":
                idx = int(val)
                nxt_sv = _SB_STORY_VISUALS[idx] if 0 <= idx < len(_SB_STORY_VISUALS) else ""
            else:
                cur_sv = o.get("story_visual") or ""
                nxt_sv = _SB_STORY_VISUALS[
                    (_SB_STORY_VISUALS.index(cur_sv) + 1) % len(_SB_STORY_VISUALS)
                    if cur_sv in _SB_STORY_VISUALS else 1
                ]
            o["story_visual"] = nxt_sv
            o["visual_style"] = storyboard.detect_visual_style_key(nxt_sv) if nxt_sv else ""
        elif key in ("genre", "set_genre"):
            if key == "set_genre":
                idx = int(val)
                o["genre"] = _SB_GENRES[idx] if 0 <= idx < len(_SB_GENRES) else ""
            else:
                cur = o.get("genre") or ""
                o["genre"] = _SB_GENRES[
                    (_SB_GENRES.index(cur) + 1) % len(_SB_GENRES)
                    if cur in _SB_GENRES else 1
                ]
        _save_session_state(chat_id)
        txt, markup = _sb_manual_panel_content(chat_id) if is_manual else _sb_ai_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data == "act:sb_txt_ai":
        PENDING_ACTION[chat_id] = "sb_txt_ai"
        o = _sb_opts_for(chat_id)
        txt = (
            "📄 <b>Analisa File TXT / MD / PDF Storyboard dengan AI</b>\n\n"
            f"• Format Default: <b>{o['duration']}d</b> | <b>{o['aspect_ratio']}</b>\n"
            "Kirimkan <b>file <code>.txt</code> / <code>.md</code> / <code>.pdf</code></b> (atau tempel teks naskah/cerita bebas), "
            "lalu AI akan memecahnya otomatis menjadi storyboard serial yang siap dirender (maks 30 episode)."
        )
        edit_text(chat_id, msg_id, txt, reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:sb_menu"}]]}, parse_mode="HTML")
    elif data == "act:sb_new_manual":
        PENDING_ACTION[chat_id] = "sb_new_manual"
        txt, markup = _sb_manual_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_view:"):
        sb_id = data.split(":", 1)[1]
        handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
    elif data.startswith("sb_trans:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            order = ["new", "lastframe", "extend"]
            cur = sb.get("transition") or "new"
            sb["transition"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "new"
            storyboard.save_storyboard(sb)
        handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
    elif data.startswith("sb_mtrans:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            order = ["auto", "crossfade", "dissolve", "slideleft", "wipeleft", "zoomin", "fadeblack", "fadewhite", "cut"]
            cur = sb.get("edit_transition") or "auto"
            sb["edit_transition"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
            storyboard.save_storyboard(sb)
        handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
    elif data.startswith("sb_speech_qc:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb["speech_qc"] = not bool(sb.get("speech_qc"))
            storyboard.save_storyboard(sb)
        handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
    elif data.startswith("sb_render:"):
        _, sb_id, ep_s = data.split(":", 2)
        _render_one_sb_episode(chat_id, sb_id, int(ep_s))
    elif data.startswith("sb_auto:"):
        sb_id = data.split(":", 1)[1]
        _handle_sb_auto_render(chat_id, sb_id)
    elif data.startswith("sb_autofrom:"):
        _, sb_id, ep_s = data.split(":", 2)
        _handle_sb_auto_render(chat_id, sb_id, start_ep=int(ep_s))
    elif data.startswith("sb_aifix:"):
        _, sb_id, ep_s = data.split(":", 2)
        ep_num = int(ep_s)
        if _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            edit_text(chat_id, msg_id, f"✨ AI sedang memperhalus prompt Episode {ep_num}...")
            if _soften_sb_episode_prompt(sb_id, ep_num):
                _render_one_sb_episode(chat_id, sb_id, ep_num)
            else:
                edit_text(chat_id, msg_id, f"❌ Gagal memperhalus prompt Episode {ep_num}.", reply_markup={"inline_keyboard": [[{"text": "📖 Buka Storyboard", "callback_data": f"sb_view:{sb_id}"}]]})
    elif data.startswith("sb_skipfail:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb["skip_on_fail"] = not bool(sb.get("skip_on_fail"))
            storyboard.save_storyboard(sb)
        handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
    elif data.startswith("sb_meta_menu:"):
        sb_id = data.split(":", 1)[1]
        if _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_mpick:"):
        _, kind, sb_id = data.split(":", 2)
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            if kind == "voice":
                txt, markup = _voice_panel_content(sb, "sbmvoc", sb_id=sb_id)
                edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
                return
            if kind == "style":
                cur_val = str(sb.get("video_style") or "").split(" — Visual ilustrasi:", 1)[0]
            elif kind == "svis":
                cur_val = str(sb.get("story_visual") or "")
            else:
                cur_val = str(sb.get("genre") or "")
            txt, markup = _sb_picker_content(kind, cur_val, sb_id=sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sbmvoc:"):
        _, sub, val, sb_id = data.split(":", 3)
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            if sub == "pick":
                txt, markup = (
                    _voice_accent_picker_content(sb, "sbmvoc", sb_id=sb_id)
                    if val == "acc"
                    else _voice_panel_content(sb, "sbmvoc", sb_id=sb_id)
                )
            elif sub == "back":
                txt, markup = _sb_meta_panel(chat_id, sb_id)
            else:
                _apply_voice_choice(sb, sub, val)
                storyboard.save_storyboard(sb)
                txt, markup = _voice_panel_content(sb, "sbmvoc", sb_id=sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_mset:"):
        _, code, idx_s, sb_id = data.split(":", 3)
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            idx = int(idx_s)
            if code == "s":
                nxt = _SB_VIDEO_STYLES[idx] if 0 <= idx < len(_SB_VIDEO_STYLES) else ""
                if "story telling" in nxt.lower() and sb.get("story_visual"):
                    sb["video_style"] = f"{nxt} — Visual ilustrasi: {sb['story_visual']}"
                    sb["visual_style"] = storyboard.detect_visual_style_key(sb["story_visual"])
                else:
                    sb["video_style"] = nxt
                    sb["visual_style"] = storyboard.detect_visual_style_key(nxt) if nxt else ""
            elif code == "v":
                nxt_sv = _SB_STORY_VISUALS[idx] if 0 <= idx < len(_SB_STORY_VISUALS) else ""
                sb["story_visual"] = nxt_sv
                base_vs = str(sb.get("video_style") or _SB_VIDEO_STYLES[3]).split(" — Visual ilustrasi:", 1)[0]
                sb["video_style"] = f"{base_vs} — Visual ilustrasi: {nxt_sv}" if nxt_sv else base_vs
                sb["visual_style"] = storyboard.detect_visual_style_key(nxt_sv) if nxt_sv else ""
            else:
                sb["genre"] = _SB_GENRES[idx] if 0 <= idx < len(_SB_GENRES) else ""
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_m_style:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            cur_val = str(sb.get("video_style") or "").split(" — Visual ilustrasi:", 1)[0]
            txt, markup = _sb_picker_content("style", cur_val, sb_id=sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_m_genre:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            txt, markup = _sb_picker_content("genre", str(sb.get("genre") or ""), sb_id=sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_m_vs:"):
        _, sb_id, vkey = data.split(":", 2)
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb["visual_style"] = vkey
            if "story telling" in str(sb.get("video_style") or "").lower():
                if sb.get("story_visual") and storyboard.detect_visual_style_key(sb["story_visual"]) != vkey:
                    sb["story_visual"] = ""
                    sb["video_style"] = str(sb["video_style"]).split(" — Visual ilustrasi:", 1)[0]
            elif sb.get("video_style") and storyboard.detect_visual_style_key(sb["video_style"]) != vkey:
                sb["video_style"] = ""
            if vkey and vkey in _VIDEO_STYLE_MAP:
                sb["style"] = _VIDEO_STYLE_MAP[vkey][1]
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_autoref:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb["auto_ref"] = not bool(sb.get("auto_ref", True))
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_unpin:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb.pop("pinned_account_id", None)
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_burnsub:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb["burn_sub"] = not bool(sb.get("burn_sub", True))
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_tone:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            order = ["auto", "vivid", "warm", "dramatic", "vintage", "off"]
            cur = sb.get("color_grade") or "auto"
            sb["color_grade"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_bgmclr:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            storyboard.clear_storyboard_bgm(sb_id)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_bgm:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            PENDING_ACTION[chat_id] = f"sb_bgm:{sb_id}"
            edit_text(
                chat_id,
                msg_id,
                "🎵 <b>Musik BGM Storyboard (Auto-Ducking)</b>\n\n"
                "Kirimkan file audio (<code>.mp3</code> / <code>.m4a</code> / <code>.wav</code> / Voice Note).\n"
                "Saat digabungkan nanti, volume musik otomatis mengecil halus tiap ada dialog karakter.",
                reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"sb_meta_menu:{sb_id}"}]]},
                parse_mode="HTML",
            )
    elif data.startswith("sb_wmclr:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb.pop("watermark", None)
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("sb_wm:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            PENDING_ACTION[chat_id] = f"sb_wm:{sb_id}"
            edit_text(
                chat_id,
                msg_id,
                "🏷 <b>Watermark Storyboard</b>\n\nKirim teks watermark singkat (mis. <code>@channelku</code>):",
                reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"sb_meta_menu:{sb_id}"}]]},
                parse_mode="HTML",
            )
    elif data.startswith("sb_audit:"):
        sb_id = data.split(":", 1)[1]
        _handle_pro_audit(chat_id, "sb", sb_id)
    elif data.startswith("sb_merge_force:"):
        sb_id = data.split(":", 1)[1]
        _handle_sb_merge(chat_id, sb_id, force=True)
    elif data.startswith("sb_merge:"):
        sb_id = data.split(":", 1)[1]
        _handle_sb_merge(chat_id, sb_id, force=False)
    elif data.startswith("sb_eps:"):
        parts = data.split(":")
        sb_id = parts[1]
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        sb = storyboard.get_storyboard(sb_id)
        if not sb or not _can_access_owned(sb, chat_id):
            handle_sb_menu(chat_id, edit_msg_id=msg_id)
            return
        eps = sb.get("episodes") or []
        per_page = 8
        chunk = eps[page * per_page : (page + 1) * per_page]
        rows = []
        for e in chunk:
            icon = "✅" if e.get("status") == "done" else "⏳"
            rows.append([
                {"text": f"🎬 {icon} Ep {e['num']}", "callback_data": f"sb_render:{sb_id}:{e['num']}"},
                {"text": f"✏️ Edit Ep {e['num']}", "callback_data": f"sb_editep:{sb_id}:{e['num']}"},
            ])
        nav = []
        if page > 0:
            nav.append({"text": "⬅️ Sebelumnya", "callback_data": f"sb_eps:{sb_id}:{page - 1}"})
        if (page + 1) * per_page < len(eps):
            nav.append({"text": "Berikutnya ➡️", "callback_data": f"sb_eps:{sb_id}:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": "⬅️ Kembali", "callback_data": f"sb_view:{sb_id}"}])
        edit_text(
            chat_id,
            msg_id,
            f"📋 <b>Pilih atau Edit Episode — {html.escape(str(sb.get('title') or ''))}</b> (Hal {page + 1}, total {len(eps)} Ep)",
            reply_markup={"inline_keyboard": rows},
            parse_mode="HTML",
        )
    elif data.startswith("sb_editep:"):
        _, sb_id, ep_s = data.split(":", 2)
        sb = storyboard.get_storyboard(sb_id)
        if not _can_access_owned(sb, chat_id):
            handle_sb_menu(chat_id, edit_msg_id=msg_id)
            return
        ep = next((e for e in (sb or {}).get("episodes", []) if e["num"] == int(ep_s)), None)
        if not ep:
            handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
            return
        PENDING_ACTION[chat_id] = f"sb_editep:{sb_id}:{ep_s}"
        edit_text(
            chat_id,
            msg_id,
            f"✏️ <b>Edit Episode {ep_s}</b>\n\nPrompt saat ini:\n<i>{ep['prompt']}</i>\n\nKirimkan prompt baru untuk Episode {ep_s}:",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"sb_view:{sb_id}"}]]},
            parse_mode="HTML",
        )
    elif data.startswith("sb_edit_meta:"):
        sb_id = data.split(":", 1)[1]
        if not _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            handle_sb_menu(chat_id, edit_msg_id=msg_id)
            return
        PENDING_ACTION[chat_id] = f"sb_edit_meta:{sb_id}"
        edit_text(
            chat_id,
            msg_id,
            "✏️ <b>Edit Gaya & Karakter Storyboard</b>\n\n"
            "Kirim 2 baris:\n"
            "<code>Gaya: deskripsi gaya visual\nKarakter: deskripsi karakter tetap</code>",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"sb_view:{sb_id}"}]]},
            parse_mode="HTML",
        )
    elif data.startswith("sb_ref:"):
        sb_id = data.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if not _can_access_owned(sb, chat_id):
            handle_sb_menu(chat_id, edit_msg_id=msg_id)
            return
        cnt = len((sb or {}).get("ref_images") or [])
        PENDING_ACTION[chat_id] = f"sb_ref:{sb_id}"
        rows = [[{"text": "🗑 Hapus Semua Foto Ref", "callback_data": f"sb_ref_clr:{sb_id}"}], [{"text": "⬅️ Kembali", "callback_data": f"sb_view:{sb_id}"}]] if cnt else [[{"text": "⬅️ Kembali", "callback_data": f"sb_view:{sb_id}"}]]
        edit_text(
            chat_id,
            msg_id,
            f"🖼 <b>Foto Referensi Karakter ({cnt}/5)</b>\n\nKirimkan foto karakter/latar ke chat ini sekarang untuk mengunci konsistensi visual di storyboard:",
            reply_markup={"inline_keyboard": rows},
            parse_mode="HTML",
        )
    elif data.startswith("sb_ref_clr:"):
        sb_id = data.split(":", 1)[1]
        if _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            storyboard.clear_ref_images(sb_id)
        handle_sb_view(chat_id, sb_id, edit_msg_id=msg_id)
    elif data.startswith("sb_del_ask:"):
        sb_id = data.split(":", 1)[1]
        if not _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            handle_sb_menu(chat_id, edit_msg_id=msg_id)
            return
        edit_text(
            chat_id,
            msg_id,
            "⚠️ Yakin ingin menghapus storyboard ini?",
            reply_markup={"inline_keyboard": [[{"text": "✅ Ya, Hapus", "callback_data": f"sb_del_ok:{sb_id}"}, {"text": "❌ Batal", "callback_data": f"sb_view:{sb_id}"}]]},
        )
    elif data.startswith("sb_del_ok:"):
        sb_id = data.split(":", 1)[1]
        if _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            storyboard.delete_storyboard(sb_id)
        handle_sb_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:vedit_menu":
        handle_vedit_menu(chat_id, edit_msg_id=msg_id)
    elif data.startswith("vedit:"):
        parts = data.split(":", 2)
        act = parts[1]
        val = parts[2] if len(parts) > 2 else ""
        o = _vedit_opts_for(chat_id)
        if act == "ar":
            o["aspect_ratio"] = val
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "spd":
            try:
                o["speed"] = float(val)
            except Exception:
                o["speed"] = 1.0
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "tone":
            order = ["auto", "vivid", "warm", "dramatic", "vintage", "off"]
            cur = o.get("color_grade") or "auto"
            o["color_grade"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "tr":
            order = ["auto", "crossfade", "dissolve", "slideleft", "wipeleft", "zoomin", "fadeblack", "fadewhite", "cut"]
            cur = o.get("transition") or "auto"
            o["transition"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "auto"
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "trim":
            PENDING_ACTION[chat_id] = "vedit_trim"
            edit_text(
                chat_id,
                msg_id,
                "✂️ <b>Potong Waktu Video (Trim)</b>\n\nKirim rentang waktu, misalnya:\n<code>0:02-0:15</code> atau <code>2.5-12</code>",
                reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:vedit_menu"}]]},
                parse_mode="HTML",
            )
        elif act == "trimclr":
            o["trim_raw"] = ""
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "wm":
            PENDING_ACTION[chat_id] = "vedit_wm"
            edit_text(
                chat_id,
                msg_id,
                "🏷 <b>Watermark Video</b>\n\nKirim teks watermark singkat (mis. <code>@namaku</code>):",
                reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:vedit_menu"}]]},
                parse_mode="HTML",
            )
        elif act == "wmclr":
            o["watermark"] = ""
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "bgm":
            PENDING_ACTION[chat_id] = "vedit_bgm"
            edit_text(
                chat_id,
                msg_id,
                "🎵 <b>Tambah Musik Latar (Auto-Ducking)</b>\n\nKirim file audio (<code>.mp3</code> / <code>.m4a</code> / <code>.wav</code> / Voice Note).\nVolume musik otomatis turun saat ada suara orang.",
                reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:vedit_menu"}]]},
                parse_mode="HTML",
            )
        elif act == "bgmclr":
            o["bgm_path"] = ""
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "pop":
            buf = _vedit_buffer_for(chat_id)
            if buf:
                buf.pop()
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "clr":
            VEDIT_BUFFERS[_sid(chat_id)] = []
            handle_vedit_menu(chat_id, edit_msg_id=msg_id)
        elif act == "run":
            PENDING_ACTION.pop(chat_id, None)
            _handle_vedit_process(chat_id)
    elif data == "act:nar_menu":
        handle_nar_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:nar_new":
        PENDING_ACTION[chat_id] = "nar_new"
        txt, markup = _nar_new_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("naropt:"):
        PENDING_ACTION[chat_id] = "nar_new"
        _, key, val = data.split(":", 2)
        o = _nar_opts_for(chat_id)
        if key == "ar":
            o["aspect_ratio"] = val
        elif key == "bg":
            o["ai_bg_volume"] = float(val)
        _save_session_state(chat_id)
        txt, markup = _nar_new_panel_content(chat_id)
        edit_text(chat_id, msg_id, txt, reply_markup=markup, parse_mode="HTML")
    elif data.startswith("nar_view:"):
        proj_id = data.split(":", 1)[1]
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_render:"):
        _, proj_id, seg_s = data.split(":", 2)
        _render_one_nar_segment(chat_id, proj_id, int(seg_s))
    elif data.startswith("nar_auto:"):
        proj_id = data.split(":", 1)[1]
        _handle_nar_auto_render(chat_id, proj_id)
    elif data.startswith("nar_autofrom:"):
        _, proj_id, seg_s = data.split(":", 2)
        _handle_nar_auto_render(chat_id, proj_id, start_seg=int(seg_s))
    elif data.startswith("nar_sub:"):
        proj_id = data.split(":", 1)[1]
        proj = narration_studio.get_project(proj_id)
        if proj and _can_access_owned(proj, chat_id):
            proj["burn_subtitles"] = not bool(proj.get("burn_subtitles"))
            narration_studio.save_project(proj)
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_skipfail:"):
        proj_id = data.split(":", 1)[1]
        proj = narration_studio.get_project(proj_id)
        if proj and _can_access_owned(proj, chat_id):
            proj["skip_on_fail"] = not bool(proj.get("skip_on_fail"))
            narration_studio.save_project(proj)
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_unpin:"):
        proj_id = data.split(":", 1)[1]
        proj = narration_studio.get_project(proj_id)
        if proj and _can_access_owned(proj, chat_id):
            proj.pop("pinned_account_id", None)
            narration_studio.save_project(proj)
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_mtrans:"):
        proj_id = data.split(":", 1)[1]
        proj = narration_studio.get_project(proj_id)
        if proj and _can_access_owned(proj, chat_id):
            order = ["cut", "auto", "crossfade", "dissolve", "slideleft", "fadeblack"]
            cur = proj.get("edit_transition") or "cut"
            proj["edit_transition"] = order[(order.index(cur) + 1) % len(order)] if cur in order else "cut"
            narration_studio.save_project(proj)
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_speech_qc:"):
        proj_id = data.split(":", 1)[1]
        proj = narration_studio.get_project(proj_id)
        if proj and _can_access_owned(proj, chat_id):
            proj["speech_qc"] = not bool(proj.get("speech_qc"))
            narration_studio.save_project(proj)
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_audit:"):
        proj_id = data.split(":", 1)[1]
        _handle_pro_audit(chat_id, "nar", proj_id)
    elif data.startswith("nar_merge_force:"):
        proj_id = data.split(":", 1)[1]
        _handle_nar_merge(chat_id, proj_id, force=True)
    elif data.startswith("nar_merge:"):
        proj_id = data.split(":", 1)[1]
        _handle_nar_merge(chat_id, proj_id, force=False)
    elif data.startswith("nar_segs:"):
        _, proj_id, page_s = data.split(":", 2)
        page = int(page_s)
        proj = narration_studio.get_project(proj_id)
        if not proj or not _can_access_owned(proj, chat_id):
            handle_nar_menu(chat_id, edit_msg_id=msg_id)
            return
        segs = proj.get("segments") or []
        per_page = 6
        chunk = segs[page * per_page : (page + 1) * per_page]
        rows = []
        for s in chunk:
            st_ic = "✅" if s.get("status") == "done" else "⏳"
            tp_ic = "🎙" if s.get("kind") == "narration" else "🎭"
            row = [
                {"text": f"🎬 {st_ic}{tp_ic} {s['num']}", "callback_data": f"nar_render:{proj_id}:{s['num']}"},
                {"text": f"✏️ Edit {s['num']}", "callback_data": f"nar_editseg:{proj_id}:{s['num']}"},
                {"text": f"➕🎭 Stlh {s['num']}", "callback_data": f"nar_addins:{proj_id}:{s['num']}"},
            ]
            if s.get("kind") == "insert":
                row.append({"text": "🗑", "callback_data": f"nar_delins:{proj_id}:{s['num']}"})
            rows.append(row)
        nav = []
        if page > 0:
            nav.append({"text": "⬅️ Prev", "callback_data": f"nar_segs:{proj_id}:{page - 1}"})
        if (page + 1) * per_page < len(segs):
            nav.append({"text": "Next ➡️", "callback_data": f"nar_segs:{proj_id}:{page + 1}"})
        if nav:
            rows.append(nav)
        rows.append([{"text": "⬅️ Kembali ke Proyek", "callback_data": f"nar_view:{proj_id}"}])
        edit_text(
            chat_id,
            msg_id,
            f"📋 <b>Kelola Segmen — {proj.get('title')}</b>\n"
            "• <code>➕🎭 Stlh N</code>: jeda narasi setelah segmen N untuk sisipkan kisah baru",
            reply_markup={"inline_keyboard": rows},
            parse_mode="HTML",
        )
    elif data.startswith("nar_editseg:"):
        _, proj_id, seg_s = data.split(":", 2)
        proj = narration_studio.get_project(proj_id)
        if not _can_access_owned(proj, chat_id):
            handle_nar_menu(chat_id, edit_msg_id=msg_id)
            return
        seg = next((s for s in (proj or {}).get("segments", []) if s["num"] == int(seg_s)), None)
        if not seg:
            handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
            return
        PENDING_ACTION[chat_id] = f"nar_editseg:{proj_id}:{seg_s}"
        edit_text(
            chat_id,
            msg_id,
            f"✏️ <b>Edit Visual Segmen {seg_s}</b>\n\n"
            + (f"Narasi: <i>{seg.get('transcript')}</i>\n\n" if seg.get("transcript") else "")
            + f"Prompt saat ini:\n<i>{seg['prompt']}</i>\n\nKirimkan prompt baru:",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"nar_view:{proj_id}"}]]},
            parse_mode="HTML",
        )
    elif data.startswith("nar_addins:"):
        _, proj_id, after_s = data.split(":", 2)
        if not _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            handle_nar_menu(chat_id, edit_msg_id=msg_id)
            return
        PENDING_ACTION[chat_id] = f"nar_addins:{proj_id}:{after_s}"
        edit_text(
            chat_id,
            msg_id,
            f"🎭 <b>Sisipkan Video Kisah setelah Segmen {after_s}</b>\n\n"
            "Kirimkan deskripsi adegan kisah (opsional awali dengan durasi, mis. <code>15d | Pertarungan dua pendekar di tengah kabut...</code>):",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"nar_view:{proj_id}"}]]},
            parse_mode="HTML",
        )
    elif data.startswith("nar_delins:"):
        _, proj_id, seg_s = data.split(":", 2)
        if _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            narration_studio.delete_insert_segment(proj_id, int(seg_s))
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_ref:"):
        proj_id = data.split(":", 1)[1]
        proj = narration_studio.get_project(proj_id)
        if not _can_access_owned(proj, chat_id):
            handle_nar_menu(chat_id, edit_msg_id=msg_id)
            return
        cnt = len((proj or {}).get("ref_images") or [])
        PENDING_ACTION[chat_id] = f"nar_ref:{proj_id}"
        rows = [[{"text": "🗑 Hapus Semua Foto Ref", "callback_data": f"nar_ref_clr:{proj_id}"}], [{"text": "⬅️ Kembali", "callback_data": f"nar_view:{proj_id}"}]] if cnt else [[{"text": "⬅️ Kembali", "callback_data": f"nar_view:{proj_id}"}]]
        edit_text(
            chat_id,
            msg_id,
            f"🖼 <b>Foto Referensi Karakter Proyek Narasi ({cnt}/5)</b>\n\nKirim foto karakter/latar sekarang:",
            reply_markup={"inline_keyboard": rows},
            parse_mode="HTML",
        )
    elif data.startswith("nar_ref_clr:"):
        proj_id = data.split(":", 1)[1]
        if _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            narration_studio.clear_ref_images(proj_id)
        handle_nar_view(chat_id, proj_id, edit_msg_id=msg_id)
    elif data.startswith("nar_del_ask:"):
        proj_id = data.split(":", 1)[1]
        if not _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            handle_nar_menu(chat_id, edit_msg_id=msg_id)
            return
        edit_text(
            chat_id,
            msg_id,
            "⚠️ Yakin ingin menghapus proyek narasi ini?",
            reply_markup={"inline_keyboard": [[{"text": "✅ Ya, Hapus", "callback_data": f"nar_del_ok:{proj_id}"}, {"text": "❌ Batal", "callback_data": f"nar_view:{proj_id}"}]]},
        )
    elif data.startswith("nar_del_ok:"):
        proj_id = data.split(":", 1)[1]
        if _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            narration_studio.delete_project(proj_id)
        handle_nar_menu(chat_id, edit_msg_id=msg_id)
    elif data == "act:reset":
        _clear_chat_history(chat_id)
        edit_text(
            chat_id,
            msg_id,
            "🔄 Riwayat chat sesi Anda berhasil direset.",
            reply_markup=_back_menu_markup(),
        )
    elif data == "act:help":
        edit_text(
            chat_id,
            msg_id,
            "❓ <b>Panduan Singkat</b>\n\n"
            "• <b>Buat Email + Login</b>: Klik <i>Buat Email Baru</i> lalu klik <i>Login Pakai Email</i> — OTP dari <code>mail.xzm.web.id</code> diambil otomatis.\n"
            "• <b>Chat</b>: Langsung ketik pesan atau kirim foto dengan caption.\n"
            "• <b>Gambar / Video</b>: Klik tombol atau ketik <code>/img ...</code> & <code>/video ...</code>.",
            reply_markup=_back_menu_markup(),
            parse_mode="HTML",
        )
    elif data.startswith("login:"):
        email = data.split(":", 1)[1]
        handle_login(chat_id, None, email)
    elif data.startswith("del_acc:"):
        aid = data.split(":", 1)[1].strip()
        try:
            r = requests.delete(f"{API_BASE}/admin/accounts/{aid}", headers=_auth_headers(), timeout=15)
            if r.status_code >= 400:
                edit_text(chat_id, msg_id, f"❌ Gagal menghapus akun <code>{aid}</code>: {r.text[:200]}", reply_markup=_back_menu_markup(), parse_mode="HTML")
            else:
                handle_accounts(chat_id, edit_msg_id=msg_id)
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Error menghapus akun: {exc}", reply_markup=_back_menu_markup())
    elif data == "del_acc_all_confirm":
        edit_text(
            chat_id,
            msg_id,
            "⚠️ <b>Konfirmasi Hapus Semua Akun</b>\n\nApakah Anda yakin ingin menghapus <b>SEMUA akun</b> dari muse2api?",
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "✅ Ya, Hapus Semua", "callback_data": "del_acc_all"},
                        {"text": "❌ Batal", "callback_data": "act:accounts"},
                    ]
                ]
            },
            parse_mode="HTML",
        )
    elif data == "del_acc_all":
        try:
            ar = requests.get(f"{API_BASE}/admin/accounts", headers=_auth_headers(), timeout=15)
            ar.raise_for_status()
            accs = ar.json().get("accounts") or []
            deleted = 0
            for a in accs:
                dr = requests.delete(f"{API_BASE}/admin/accounts/{a['id']}", headers=_auth_headers(), timeout=15)
                if dr.ok:
                    deleted += 1
            edit_text(
                chat_id,
                msg_id,
                f"🗑 <b>{deleted} akun</b> berhasil dihapus. Daftar akun sekarang kosong.",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "🔐 Login Akun Baru", "callback_data": "act:login_prompt"},
                            {"text": "🏠 Menu Utama", "callback_data": "act:menu"},
                        ]
                    ]
                },
                parse_mode="HTML",
            )
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal menghapus semua akun: {exc}", reply_markup=_back_menu_markup())
    elif data in ("del_acc_region", "del_acc_err", "del_acc_problem"):
        try:
            reg_accs, err_accs = _get_problem_accounts(chat_id, include_all_for_admin=True)
            if data == "del_acc_region":
                targets = reg_accs
                desc = "terkena pembatasan region"
            elif data == "del_acc_err":
                targets = err_accs
                desc = "error / perlu login ulang"
            else:
                seen: set[str] = set()
                targets = []
                for a in reg_accs + err_accs:
                    aid = a.get("id")
                    if aid and aid not in seen:
                        seen.add(aid)
                        targets.append(a)
                desc = "bermasalah (blokir region / perlu login ulang)"
            del_hdrs = _global_admin_headers() if _is_admin_ctx(chat_id) else _auth_headers()
            deleted = 0
            for a in targets:
                dr = requests.delete(f"{API_BASE}/admin/accounts/{a['id']}", headers=del_hdrs, timeout=15)
                if dr.ok:
                    deleted += 1
            edit_text(
                chat_id,
                msg_id,
                f"🗑 <b>{deleted} akun</b> yang {desc} berhasil dihapus.",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "👥 Daftar Akun", "callback_data": "act:accounts"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]
                    ]
                },
                parse_mode="HTML",
            )
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal menghapus akun bermasalah: {exc}", reply_markup=_back_menu_markup())
    elif data == "clr_acc_region":
        try:
            targets = _get_region_restricted_accounts(chat_id, include_all_for_admin=True)
            hdrs = _global_admin_headers() if _is_admin_ctx(chat_id) else _auth_headers()
            cleared = 0
            for a in targets:
                cr = requests.post(f"{API_BASE}/admin/accounts/{a['id']}/clear-region-blocked", headers=hdrs, timeout=15)
                if cr.ok:
                    cleared += 1
            edit_text(
                chat_id,
                msg_id,
                f"🛡 Flag blokir region dibersihkan pada <b>{cleared} akun</b>. Akun siap dipakai kembali di pool video.",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "👥 Daftar Akun", "callback_data": "act:accounts"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]
                    ]
                },
                parse_mode="HTML",
            )
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal membersihkan flag region: {exc}", reply_markup=_back_menu_markup())
    elif data.startswith("clr_reg:"):
        aid = data.split(":", 1)[1].strip()
        try:
            hdrs = _global_admin_headers() if _is_admin_ctx(chat_id) else _auth_headers()
            cr = requests.post(f"{API_BASE}/admin/accounts/{aid}/clear-region-blocked", headers=hdrs, timeout=15)
            cr.raise_for_status()
            handle_accounts(chat_id, edit_msg_id=msg_id)
        except Exception as exc:
            edit_text(chat_id, msg_id, f"❌ Gagal membersihkan flag akun <code>{aid}</code>: {exc}", reply_markup=_back_menu_markup(), parse_mode="HTML")
    elif data == "act:accounts_check_all":
        if not _is_admin_ctx(chat_id):
            return
        edit_text(chat_id, msg_id, "🩺 Sedang mengecek kesehatan seluruh akun muse.ai...")
        summary = _run_account_health_check(force_notify=False)
        edit_text(
            chat_id,
            msg_id,
            summary,
            reply_markup={"inline_keyboard": [[{"text": "👥 Daftar Akun", "callback_data": "act:accounts"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
            parse_mode="HTML",
        )
    elif data == "act:health_auto_toggle":
        if not _is_admin_ctx(chat_id):
            return
        _save_env_var("MUSE2API_AUTO_HEALTH_CHECK", "0" if _health_check_enabled() else "1")
        handle_accounts(chat_id, edit_msg_id=msg_id)


def process_update(upd: dict):
    if "callback_query" in upd:
        process_callback(upd["callback_query"])
        return

    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    from_user = msg.get("from") or {}
    user_id = from_user.get("id")
    msg_id = msg.get("message_id")
    if not chat_id:
        return
    _set_thread_user(user_id, chat_id)
    try:
        acc_res = bot_access.check_access(user_id, chat_id, from_user)
        if not acc_res["allowed"]:
            if acc_res.get("notify_admin"):
                _notify_admin_access_request(acc_res["record"], is_renewal=(acc_res["status"] == "expired"))
            _send_access_blocked_message(chat_id, acc_res, reply_to=msg_id)
            return
        _dispatch_message(msg, chat_id, user_id, msg_id)
    finally:
        _set_thread_user(None, None)


def _dispatch_message(msg: dict, chat_id: int, user_id: int | None, msg_id: int | None):

    text = (msg.get("text") or msg.get("caption") or "").strip()
    photos = msg.get("photo") or []
    doc = msg.get("document")
    audio_obj = msg.get("audio") or msg.get("voice")
    if not audio_obj and doc:
        fn_low = (doc.get("file_name") or "").lower()
        if fn_low.endswith((".mp3", ".m4a", ".ogg", ".wav", ".flac", ".aac", ".opus")):
            audio_obj = doc
    video_obj = msg.get("video") or msg.get("animation")
    if not video_obj and doc:
        fn_low_v = (doc.get("file_name") or "").lower()
        mime_low_v = (doc.get("mime_type") or "").lower()
        if fn_low_v.endswith((".mp4", ".mov", ".mkv", ".webm", ".m4v")) or mime_low_v.startswith("video/"):
            video_obj = doc

    if doc and (doc.get("file_name") or "").lower().endswith(".ovpn"):
        _handle_ovpn_document(chat_id, msg_id, doc, text)
        return

    from_txt_doc = False
    if doc and not audio_obj:
        fn_low = (doc.get("file_name") or "").lower()
        mime_low = (doc.get("mime_type") or "").lower()
        is_pdf = fn_low.endswith(".pdf") or mime_low == "application/pdf"
        is_txt = fn_low.endswith((".txt", ".md")) or mime_low.startswith("text/")
        if is_pdf or is_txt:
            max_bytes = (10 * 1024 * 1024) if is_pdf else (1024 * 1024)
            if int(doc.get("file_size") or 0) > max_bytes:
                limit_lbl = "10 MB" if is_pdf else "1 MB"
                send_text(chat_id, f"❌ Ukuran file terlalu besar (maksimal {limit_lbl}).", reply_to=msg_id)
                return
            try:
                _, raw_doc_bytes = _download_tg_file_bytes(doc["file_id"])
                if is_pdf:
                    doc_text = storyboard.extract_pdf_text(raw_doc_bytes)
                else:
                    try:
                        doc_text = raw_doc_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        doc_text = raw_doc_bytes.decode("latin-1", errors="replace")
                    doc_text = doc_text.strip()
                if doc_text:
                    text = f"{text}\n{doc_text}".strip() if text else doc_text
                    from_txt_doc = True
            except Exception as exc:
                send_text(chat_id, f"❌ Gagal membaca file dari Telegram: {exc}", reply_to=msg_id)
                return

    # Shortcut dari tombol Reply Keyboard bawah
    if text in ("🏠 Menu", "Menu"):
        send_main_menu(chat_id, msg_id=msg_id)
        return
    if text in ("🛑 Stop", "🛑 Stop Proses", "Stop"):
        handle_stop_menu(chat_id, msg_id=msg_id, quick_stop=True)
        return
    if text == "🛡 VPN":
        handle_ovpn_menu(chat_id, msg_id=msg_id)
        return
    if text == "📧 Buat Email":
        handle_newmail(chat_id, msg_id=msg_id)
        return
    if text == "👥 Akun":
        handle_accounts(chat_id, msg_id=msg_id)
        return
    if text == "📊 Status":
        handle_status(chat_id, msg_id=msg_id)
        return
    if text == "🌐 Cek IP":
        handle_ip(chat_id, msg_id=msg_id)
        return
    if text == "🎨 Gambar":
        handle_image(chat_id, msg_id, "")
        return
    if text == "🎬 Video":
        handle_video(chat_id, msg_id, "")
        return
    if text == "📖 Serial":
        handle_sb_menu(chat_id, msg_id=msg_id)
        return

    image_url = None
    image_urls: list[str] = []
    if photos:
        try:
            image_url = _download_tg_photo_data_url(photos[-1]["file_id"])
            image_urls = [image_url]
        except Exception as exc:
            send_text(chat_id, f"❌ Gagal mengunduh foto dari Telegram: {exc}", reply_to=msg_id)
            return
        mg_id = msg.get("media_group_id")
        if mg_id:
            key = f"{chat_id}:{mg_id}"
            with _STATE_LOCK:
                grp = _MEDIA_GROUPS.setdefault(key, {"urls": [], "caption": "", "seq": 0, "msg_id": msg_id})
                if image_url not in grp["urls"] and len(grp["urls"]) < MAX_REF_PHOTOS:
                    grp["urls"].append(image_url)
                if text and not grp["caption"]:
                    grp["caption"] = text
                grp["seq"] += 1
                my_seq = grp["seq"]
            time.sleep(1.2)
            with _STATE_LOCK:
                grp = _MEDIA_GROUPS.get(key)
                if not grp or grp["seq"] != my_seq:
                    return
                _MEDIA_GROUPS.pop(key, None)
                image_urls = list(grp["urls"])[:MAX_REF_PHOTOS]
                image_url = image_urls[0] if image_urls else image_url
                if not text and grp["caption"]:
                    text = grp["caption"]
                msg_id = grp.get("msg_id") or msg_id

    if text.startswith("/"):
        PENDING_ACTION.pop(chat_id, None)
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        if cmd in ("/start", "/menu"):
            send_text(chat_id, "⌨️ Keyboard cepat diaktifkan.", reply_markup=_reply_keyboard_markup())
            send_main_menu(chat_id, msg_id=msg_id)
        elif cmd == "/help":
            send_main_menu(chat_id, msg_id=msg_id)
        elif cmd == "/status":
            handle_status(chat_id, msg_id=msg_id)
        elif cmd == "/ip":
            handle_ip(chat_id, msg_id=msg_id)
        elif cmd == "/vpn":
            handle_ovpn_menu(chat_id, msg_id=msg_id)
        elif cmd == "/proxy":
            if arg.strip():
                _apply_proxy_all(chat_id, msg_id, arg.strip())
            else:
                handle_proxy_menu(chat_id, msg_id=msg_id)
        elif cmd == "/accounts":
            handle_accounts(chat_id, msg_id=msg_id)
        elif cmd == "/newmail":
            handle_newmail(chat_id, msg_id=msg_id, arg=arg)
        elif cmd == "/inbox":
            addr = arg.strip() or _get_recent_email(chat_id, 0) or ""
            _handle_mail_inbox(chat_id, addr, msg_id=msg_id, idx=0)
        elif cmd == "/login":
            handle_login(chat_id, msg_id, arg)
        elif cmd == "/img":
            handle_image(chat_id, msg_id, arg, image_data_url=image_url, image_data_urls=image_urls)
        elif cmd == "/video":
            handle_video(chat_id, msg_id, arg, image_data_url=image_url, image_data_urls=image_urls)
        elif cmd in ("/storyboard", "/serial"):
            handle_sb_menu(chat_id, msg_id=msg_id)
        elif cmd in ("/narasi", "/narration"):
            handle_nar_menu(chat_id, msg_id=msg_id)
        elif cmd in ("/editvideo", "/edit", "/vedit"):
            handle_vedit_menu(chat_id, msg_id=msg_id)
        elif cmd in ("/gdrive", "/drive"):
            handle_gdrive_menu(chat_id, msg_id=msg_id)
        elif cmd == "/stop":
            handle_stop_menu(chat_id, msg_id=msg_id, quick_stop=True)
        elif cmd in ("/billing", "/akses"):
            if _is_admin_ctx(chat_id):
                handle_billing_menu(chat_id, msg_id=msg_id)
            else:
                handle_my_billing(chat_id, msg_id=msg_id)
        elif cmd == "/myid":
            role = "Admin Permanen" if _is_admin_ctx(chat_id) else "User Billing"
            send_text(chat_id, f"🆔 User ID Telegram Anda: <code>{user_id}</code>\n• Peran: <b>{role}</b>", reply_to=msg_id, parse_mode="HTML")
        elif cmd == "/reset":
            _clear_chat_history(chat_id)
            send_text(chat_id, "🔄 Riwayat chat sesi Anda direset.", reply_to=msg_id, reply_markup=_back_menu_markup())
        else:
            send_text(chat_id, "Perintah tidak dikenal. Klik /menu untuk membuka tombol.", reply_to=msg_id)
        return

    # Cek apakah user sedang dalam mode input tombol (login / img / video)
    pending = PENDING_ACTION.pop(chat_id, None)
    if not pending and from_txt_doc and text and not image_url:
        if any(storyboard._EP_HEADER_RE.match(ln.strip()) for ln in text.splitlines()) or len(re.findall(r"(?m)^(?:ep(?:isode)?\s*\d+|\d+[.)\-:])", text, re.I)) >= 2:
            pending = "sb_new_manual"
    if pending == "bill_add_manual" and text:
        if not _is_admin_ctx(chat_id):
            return
        parts = text.strip().split(maxsplit=1)
        if not parts[0].lstrip("-").isdigit():
            PENDING_ACTION[chat_id] = "bill_add_manual"
            send_text(chat_id, "❌ User ID harus berupa angka, mis. <code>123456789 7 hari</code>", reply_to=msg_id, parse_mode="HTML", reply_markup=_cancel_markup())
            return
        target_uid = int(parts[0])
        bot_access.ensure_user_stub(target_uid)
        if len(parts) == 1:
            handle_billing_user(chat_id, target_uid, msg_id=msg_id)
            return
        try:
            sec, label = bot_access.parse_duration_text(parts[1])
        except ValueError as exc:
            PENDING_ACTION[chat_id] = "bill_add_manual"
            send_text(chat_id, f"❌ {exc}", reply_to=msg_id, parse_mode="HTML", reply_markup=_cancel_markup())
            return
        rec = bot_access.approve_user(target_uid, sec, label, admin_id=_sid(chat_id), extend=False)
        _notify_user_approved(rec, extended=False)
        handle_billing_user(chat_id, target_uid, msg_id=msg_id)
        return
    if pending and (pending.startswith("bill_custom:") or pending.startswith("bill_add_custom:")) and text:
        if not _is_admin_ctx(chat_id):
            return
        act_kind, uid_s = pending.split(":", 1)
        target_uid = int(uid_s)
        extend = act_kind == "bill_add_custom"
        try:
            sec, label = bot_access.parse_duration_text(text)
        except ValueError as exc:
            PENDING_ACTION[chat_id] = pending
            send_text(chat_id, f"❌ {exc}", reply_to=msg_id, parse_mode="HTML", reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": f"bill_user:{target_uid}"}]]})
            return
        rec = bot_access.approve_user(target_uid, sec, label, admin_id=_sid(chat_id), extend=extend)
        _notify_user_approved(rec, extended=extend)
        handle_billing_user(chat_id, target_uid, msg_id=msg_id)
        return
    if pending == "login" and text:
        handle_login(chat_id, msg_id, text)
        return
    if pending == "img" and (text or image_urls):
        handle_image(chat_id, msg_id, text, image_data_url=image_url, image_data_urls=image_urls)
        return
    if pending == "video" and (text or image_urls):
        handle_video(chat_id, msg_id, text, image_data_url=image_url, image_data_urls=image_urls)
        return
    if pending in ("refbuf_video", "refbuf_img"):
        is_vid = pending == "refbuf_video"
        if image_urls and not text:
            for u in image_urls:
                cnt = _add_ref_photo(chat_id, u)
            PENDING_ACTION[chat_id] = pending
            cnt = len(_get_ref_photos(chat_id))
            send_text(
                chat_id,
                f"🖼 Foto referensi disimpan (<b>{cnt}/{MAX_REF_PHOTOS}</b>).\n"
                "Kirim foto lagi (maks 5) atau langsung ketik <b>prompt teks</b> untuk mulai membuat:",
                reply_to=msg_id,
                reply_markup={"inline_keyboard": [[{"text": "🗑 Reset Foto", "callback_data": f"act:refbuf_clr:{'video' if is_vid else 'img'}"}, {"text": "❌ Batal", "callback_data": "act:cancel"}]]},
                parse_mode="HTML",
            )
            return
        if text or image_urls:
            if is_vid:
                handle_video(chat_id, msg_id, text, image_data_url=image_url, image_data_urls=image_urls)
            else:
                handle_image(chat_id, msg_id, text, image_data_url=image_url, image_data_urls=image_urls)
            return
    if pending in ("sb_new_ai", "sb_txt_ai") and (text or image_url):
        if not text:
            send_text(chat_id, "❌ Tuliskan premis/ide cerita serialnya atau kirim file .txt/.md/.pdf (boleh sambil kirim foto karakter).", reply_to=msg_id)
            return
        o = _sb_opts_for(chat_id)
        use_txt_ai = (pending == "sb_txt_ai") or from_txt_doc
        st_id = send_text(
            chat_id,
            "📄 Sedang menganalisa naskah & menyusun storyboard dengan Muse AI..."
            if use_txt_ai
            else f"✨ Sedang menyusun storyboard {o['num_episodes']} episode dengan Muse AI...",
            reply_to=msg_id,
        )
        try:
            v_style_arg = o.get("video_style") or ""
            if "story telling" in v_style_arg.lower() and o.get("story_visual"):
                v_style_arg = f"{v_style_arg} — Visual ilustrasi: {o['story_visual']}"
            if use_txt_ai:
                sb = storyboard.analyze_txt_storyboard(
                    API_BASE,
                    _auth_headers(),
                    text=text,
                    duration=o["duration"],
                    aspect_ratio=o["aspect_ratio"],
                    timeout=CFG.chat_timeout + 60,
                    owner_id=_sid(chat_id),
                    visual_style=o.get("visual_style", ""),
                    video_style=v_style_arg,
                    genre=o.get("genre") or "",
                    voice_gender=o.get("voice_gender") or "",
                    voice_age=o.get("voice_age") or "",
                    voice_accent=o.get("voice_accent") or "",
                )
            else:
                sb = storyboard.generate_storyboard_via_muse(
                    API_BASE,
                    _auth_headers(),
                    premise=text,
                    num_episodes=o["num_episodes"],
                    duration=o["duration"],
                    aspect_ratio=o["aspect_ratio"],
                    timeout=CFG.chat_timeout + 30,
                    owner_id=_sid(chat_id),
                    visual_style=o.get("visual_style", ""),
                    video_style=v_style_arg,
                    genre=o.get("genre") or "",
                    voice_gender=o.get("voice_gender") or "",
                    voice_age=o.get("voice_age") or "",
                    voice_accent=o.get("voice_accent") or "",
                )
            if image_url and "," in image_url:
                raw_b64 = image_url.split(",", 1)[1]
                storyboard.add_ref_image(sb["id"], base64.b64decode(raw_b64), ".jpg")
            handle_sb_view(chat_id, sb["id"], edit_msg_id=st_id)
        except Exception as exc:
            edit_text(chat_id, st_id, f"❌ Gagal membuat storyboard: {exc}", reply_markup=_back_menu_markup())
        return
    if pending == "sb_new_manual" and text:
        o = _sb_opts_for(chat_id)
        vstyle = o.get("visual_style", "")
        chosen_style = _VIDEO_STYLE_MAP.get(vstyle, ("", "", ""))[1]
        try:
            sb = storyboard.create_manual_storyboard(
                title="",
                episodes_text=text,
                duration=o["duration"],
                aspect_ratio=o["aspect_ratio"],
                style=chosen_style,
                owner_id=_sid(chat_id),
                visual_style=vstyle,
            )
            handle_sb_view(chat_id, sb["id"], msg_id=msg_id)
        except Exception as exc:
            send_text(chat_id, f"❌ Gagal membuat storyboard: {exc}", reply_to=msg_id)
        return
    if pending and pending.startswith("sb_editep:") and text:
        _, sb_id, ep_s = pending.split(":", 2)
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            for e in sb.get("episodes") or []:
                if e.get("num") == int(ep_s):
                    e["prompt"] = text.strip()
                    e["summary"] = text.strip()[:160]
                    break
            storyboard.save_storyboard(sb)
        handle_sb_view(chat_id, sb_id, msg_id=msg_id)
        return
    if pending and pending.startswith("sb_edit_meta:") and text:
        sb_id = pending.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            for ln in text.splitlines():
                if ln.lower().startswith("gaya:"):
                    sb["style"] = ln.split(":", 1)[1].strip()
                    sb["visual_style"] = storyboard.detect_visual_style_key(sb["style"])
                elif ln.lower().startswith("karakter:"):
                    sb["characters"] = ln.split(":", 1)[1].strip()
            storyboard.save_storyboard(sb)
        handle_sb_view(chat_id, sb_id, msg_id=msg_id)
        return
    if pending and pending.startswith("sb_ref:") and image_urls:
        sb_id = pending.split(":", 1)[1]
        if _can_access_owned(storyboard.get_storyboard(sb_id), chat_id):
            for u in image_urls:
                raw_b64 = u.split(",", 1)[1] if "," in u else u
                storyboard.add_ref_image(sb_id, base64.b64decode(raw_b64), ".jpg")
        handle_sb_view(chat_id, sb_id, msg_id=msg_id)
        return
    if pending and pending.startswith("sb_bgm:"):
        sb_id = pending.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            raw_aud = b""
            ext_aud = ".mp3"
            if audio_obj:
                try:
                    tg_p, raw_aud = _download_tg_file_bytes(audio_obj["file_id"])
                    ext_aud = os.path.splitext(audio_obj.get("file_name") or tg_p or ".mp3")[1].lower() or ".mp3"
                except Exception as exc:
                    PENDING_ACTION[chat_id] = pending
                    send_text(chat_id, f"❌ Gagal mengunduh audio BGM: {exc}", reply_to=msg_id)
                    return
            elif text and os.path.isfile(text.strip()):
                with open(text.strip(), "rb") as af:
                    raw_aud = af.read()
                ext_aud = os.path.splitext(text.strip())[1].lower() or ".mp3"
            if raw_aud:
                storyboard.set_storyboard_bgm(sb_id, raw_aud, ext=ext_aud)
                txt, markup = _sb_meta_panel(chat_id, sb_id)
                send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
                return
        PENDING_ACTION[chat_id] = pending
        send_text(chat_id, "❌ Kirimkan file audio BGM (.mp3 / .m4a / .wav / Voice Note).", reply_to=msg_id)
        return
    if pending and pending.startswith("sb_wm:") and text:
        sb_id = pending.split(":", 1)[1]
        sb = storyboard.get_storyboard(sb_id)
        if sb and _can_access_owned(sb, chat_id):
            sb["watermark"] = text.strip()[:48]
            storyboard.save_storyboard(sb)
            txt, markup = _sb_meta_panel(chat_id, sb_id)
            send_text(chat_id, txt, reply_to=msg_id, reply_markup=markup, parse_mode="HTML")
        return
    if pending == "vedit_wm" and text:
        _vedit_opts_for(chat_id)["watermark"] = text.strip()[:48]
        _save_session_state(chat_id)
        handle_vedit_menu(chat_id, msg_id=msg_id)
        return
    if pending == "vedit_trim" and text:
        rng = video_merge.parse_time_range(text)
        if not rng:
            PENDING_ACTION[chat_id] = "vedit_trim"
            send_text(chat_id, "❌ Format waktu tidak valid. Contoh: <code>0:02-0:15</code>", reply_to=msg_id, parse_mode="HTML", reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:vedit_menu"}]]})
            return
        _vedit_opts_for(chat_id)["trim_raw"] = text.strip()[:24]
        _save_session_state(chat_id)
        handle_vedit_menu(chat_id, msg_id=msg_id)
        return
    if pending == "vedit_bgm":
        bgm_saved = ""
        if audio_obj:
            try:
                bgm_saved = _vedit_save_tg_audio(chat_id, audio_obj)
            except Exception as exc:
                PENDING_ACTION[chat_id] = "vedit_bgm"
                send_text(chat_id, f"❌ Gagal mengunduh audio: {exc}", reply_to=msg_id)
                return
        elif text and os.path.isfile(text.strip()):
            bgm_saved = text.strip()
        if bgm_saved:
            _vedit_opts_for(chat_id)["bgm_path"] = bgm_saved
            _save_session_state(chat_id)
            handle_vedit_menu(chat_id, msg_id=msg_id)
            return
        PENDING_ACTION[chat_id] = "vedit_bgm"
        send_text(chat_id, "❌ Kirimkan file audio BGM (.mp3 / .m4a / .wav).", reply_to=msg_id)
        return
    if pending == "vedit" or (video_obj and not pending):
        if video_obj:
            try:
                saved_v, lbl_v = _vedit_save_tg_video(chat_id, video_obj)
                _vedit_add_file(chat_id, saved_v, lbl_v)
                if text and video_merge.parse_time_range(text):
                    _vedit_opts_for(chat_id)["trim_raw"] = text.strip()[:24]
                    _save_session_state(chat_id)
                handle_vedit_menu(chat_id, msg_id=msg_id)
            except Exception as exc:
                PENDING_ACTION[chat_id] = "vedit"
                send_text(chat_id, f"❌ Gagal memuat video: {exc}", reply_to=msg_id)
            return
        if pending == "vedit":
            if audio_obj:
                try:
                    _vedit_opts_for(chat_id)["bgm_path"] = _vedit_save_tg_audio(chat_id, audio_obj)
                    _save_session_state(chat_id)
                    handle_vedit_menu(chat_id, msg_id=msg_id)
                except Exception as exc:
                    PENDING_ACTION[chat_id] = "vedit"
                    send_text(chat_id, f"❌ Gagal mengunduh BGM: {exc}", reply_to=msg_id)
                return
            if text:
                cand = text.strip()
                if os.path.isfile(cand):
                    low = cand.lower()
                    if low.endswith((".mp3", ".m4a", ".ogg", ".wav", ".flac", ".aac", ".opus")):
                        _vedit_opts_for(chat_id)["bgm_path"] = cand
                    else:
                        _vedit_add_file(chat_id, cand, os.path.basename(cand))
                    _save_session_state(chat_id)
                    handle_vedit_menu(chat_id, msg_id=msg_id)
                    return
                if video_merge.parse_time_range(cand):
                    _vedit_opts_for(chat_id)["trim_raw"] = cand[:24]
                    _save_session_state(chat_id)
                    handle_vedit_menu(chat_id, msg_id=msg_id)
                    return
            PENDING_ACTION[chat_id] = "vedit"
            send_text(chat_id, "📹 Kirimkan file video (<code>.mp4</code>), audio BGM, atau rentang trim (mis. <code>0:02-0:15</code>).", reply_to=msg_id, parse_mode="HTML")
            return
    if pending == "nar_new":
        if audio_obj:
            _process_nar_audio_obj(chat_id, msg_id, audio_obj, text)
            return
        if text:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            cand_path = lines[0]
            if os.path.isfile(cand_path):
                theme = "\n".join(lines[1:]) if len(lines) > 1 else ""
                _start_nar_from_audio_path(chat_id, msg_id, cand_path, theme)
                return
            PENDING_ACTION[chat_id] = "nar_new"
            send_text(
                chat_id,
                "❌ Kirimkan file audio / voice note, atau path file lokal yang valid (file tidak ditemukan).",
                reply_to=msg_id,
                reply_markup=_cancel_markup(),
            )
            return
    if pending and pending.startswith("nar_editseg:") and text:
        _, proj_id, seg_s = pending.split(":", 2)
        proj = narration_studio.get_project(proj_id)
        if proj and _can_access_owned(proj, chat_id):
            for s in proj.get("segments") or []:
                if s.get("num") == int(seg_s):
                    s["prompt"] = text.strip()
                    s["status"] = "pending"
                    break
            narration_studio.save_project(proj)
        handle_nar_view(chat_id, proj_id, msg_id=msg_id)
        return
    if pending and pending.startswith("nar_addins:") and text:
        _, proj_id, after_s = pending.split(":", 2)
        if _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            dur = 15
            prompt_txt = text.strip()
            m_dur = re.match(r"^(\d{1,2})\s*[dDsS]\s*\|\s*(.+)$", prompt_txt, re.S)
            if m_dur:
                dur = int(m_dur.group(1))
                prompt_txt = m_dur.group(2).strip()
            narration_studio.insert_story_after(proj_id, int(after_s), title="Sisipan Kisah", prompt=prompt_txt, duration=dur)
        handle_nar_view(chat_id, proj_id, msg_id=msg_id)
        return
    if pending and pending.startswith("nar_ref:") and image_urls:
        proj_id = pending.split(":", 1)[1]
        if _can_access_owned(narration_studio.get_project(proj_id), chat_id):
            for u in image_urls:
                raw_b64 = u.split(",", 1)[1] if "," in u else u
                narration_studio.add_ref_image(proj_id, base64.b64decode(raw_b64), ".jpg")
        handle_nar_view(chat_id, proj_id, msg_id=msg_id)
        return
    if pending == "gdrive_client" and text:
        parts = text.strip().split(maxsplit=1)
        if len(parts) < 2:
            PENDING_ACTION[chat_id] = "gdrive_client"
            send_text(chat_id, "❌ Format harus 2 nilai dipisah spasi/enter:\n<code>CLIENT_ID CLIENT_SECRET</code>", reply_to=msg_id, parse_mode="HTML", reply_markup=_cancel_markup())
            return
        cid, csec = parts[0].strip(), parts[1].strip()
        uid = _sid(chat_id)
        is_adm = _is_admin_ctx(chat_id)
        if is_adm:
            _save_env_var("MUSE2API_GDRIVE_CLIENT_ID", cid)
            _save_env_var("MUSE2API_GDRIVE_CLIENT_SECRET", csec)
        else:
            gdrive_sync.set_client_credentials(cid, csec, uid, is_adm)
        PENDING_ACTION[chat_id] = "gdrive_token"
        send_text(
            chat_id,
            "✅ <b>Client ID & Secret tersimpan!</b>\n\n"
            "Sekarang jalankan perintah ini di terminal Linux Anda:\n"
            f'<code>~/.local/bin/rclone authorize "drive" "{cid}" "{csec}"</code>\n\n'
            "Setelah login Gmail di browser, tempel & kirim JSON tokennya (<code>{\"access_token\":...}</code>) langsung ke chat ini:",
            reply_to=msg_id,
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[{"text": "❌ Batal", "callback_data": "act:gdrive_menu"}]]},
        )
        return
    if pending == "gdrive_token" and text:
        uid = _sid(chat_id)
        is_adm = _is_admin_ctx(chat_id)
        ok, msg_res = gdrive_sync.configure_from_token(text, owner_id=uid, is_admin=is_adm)
        if ok:
            send_text(
                chat_id,
                f"✅ <b>{msg_res}</b>\n\nVideo >47 MB akan otomatis diunggah ke folder <code>{gdrive_sync.get_folder(uid, is_adm)}</code>.",
                reply_to=msg_id,
                reply_markup={"inline_keyboard": [[{"text": "☁️ Buka Menu GDrive", "callback_data": "act:gdrive_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
                parse_mode="HTML",
            )
        else:
            PENDING_ACTION[chat_id] = "gdrive_token"
            send_text(chat_id, f"❌ {msg_res}\n\nCoba kirim ulang JSON token yang valid:", reply_to=msg_id, reply_markup=_cancel_markup())
        return
    if pending == "gdrive_folder" and text:
        clean_folder = text.strip().strip("/")
        uid = _sid(chat_id)
        is_adm = _is_admin_ctx(chat_id)
        if is_adm:
            _save_env_var("MUSE2API_GDRIVE_FOLDER", clean_folder or "Muse2API")
        else:
            gdrive_sync.set_folder(clean_folder or "Muse2API", uid, is_adm)
        handle_gdrive_menu(chat_id, msg_id=msg_id)
        return
    if pending == "proxy_all" and text:
        _apply_proxy_all(chat_id, msg_id, text)
        return
    if pending and pending.startswith("proxy_one:") and text:
        aid = pending.split(":", 1)[1]
        _apply_proxy_one(chat_id, msg_id, aid, text)
        return
    if pending == "ovpn_auth" and text:
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            send_text(chat_id, "❌ Format: <code>username password</code> (dipisah spasi atau enter).", reply_to=msg_id, parse_mode="HTML")
            return
        cnt = vpn_ovpn.set_global_auth(parts[0].strip(), parts[1].strip())
        send_text(
            chat_id,
            f"✅ Kredensial OpenVPN disimpan dan diterapkan ke <b>{cnt} profil .ovpn</b>.",
            reply_to=msg_id,
            reply_markup={"inline_keyboard": [[{"text": "🛡 Menu VPN", "callback_data": "act:ovpn_menu"}, {"text": "🏠 Menu Utama", "callback_data": "act:menu"}]]},
            parse_mode="HTML",
        )
        return

    if pending in ("chatphoto_video", "chatphoto_img") and text:
        with _STATE_LOCK:
            saved = PENDING_CHAT_PHOTO.pop(chat_id, None)
        if not saved:
            send_text(chat_id, "⚠️ Gambar sebelumnya sudah kedaluwarsa. Kirim ulang gambarnya.", reply_to=msg_id)
            return
        saved_urls = saved.get("image_urls") or ([saved["image_url"]] if saved.get("image_url") else [])
        if pending == "chatphoto_video":
            handle_video(chat_id, msg_id, text, image_data_urls=saved_urls)
        else:
            handle_image(chat_id, msg_id, text, image_data_urls=saved_urls)
        return

    if image_urls:
        with _STATE_LOCK:
            PENDING_CHAT_PHOTO[chat_id] = {
                "image_url": image_url,
                "image_urls": image_urls,
                "caption": text,
                "msg_id": msg_id,
                "ts": time.time(),
            }
        cap_line = f"\n• Keterangan: <i>{html.escape(text[:120])}</i>" if text else ""
        cnt_lbl = f" ({len(image_urls)} foto)" if len(image_urls) > 1 else ""
        send_text(
            chat_id,
            f"🖼 <b>Gambar{cnt_lbl} diterima!</b>{cap_line}\n\nMau diapakan gambar ini?",
            reply_to=msg_id,
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🎬 Jadikan Video", "callback_data": "chatphoto:video"},
                        {"text": "🎨 Edit Gambar", "callback_data": "chatphoto:img"},
                    ],
                    [
                        {"text": "➕ Tambah Foto Lagi", "callback_data": "chatphoto:add_more"},
                        {"text": "💬 Tanya AI", "callback_data": "chatphoto:chat"},
                    ],
                    [{"text": "❌ Batal", "callback_data": "chatphoto:cancel"}],
                ]
            },
            parse_mode="HTML",
        )
        return

    if audio_obj:
        with _STATE_LOCK:
            PENDING_CHAT_AUDIO[chat_id] = {"audio_obj": audio_obj, "caption": text, "msg_id": msg_id, "ts": time.time()}
        send_text(
            chat_id,
            "🎙 <b>File audio diterima!</b>\n\nIngin menjadikannya video narasi dengan visual otomatis (Studio Narasi)?",
            reply_to=msg_id,
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🎙 Buat Video Narasi", "callback_data": "chataudio:nar"}],
                    [{"text": "❌ Batal", "callback_data": "chataudio:cancel"}],
                ]
            },
            parse_mode="HTML",
        )
        return

    if text:
        intent = _detect_chat_intent(text)
        if intent:
            kind, arg_txt = intent
            if kind == "video":
                handle_video(chat_id, msg_id, arg_txt)
                return
            if kind == "img":
                handle_image(chat_id, msg_id, arg_txt)
                return
            if kind == "menu":
                send_main_menu(chat_id, msg_id=msg_id)
                return
            if kind == "status":
                handle_status(chat_id, msg_id=msg_id)
                return
            if kind == "ip":
                handle_ip(chat_id, msg_id=msg_id)
                return
            if kind == "accounts":
                handle_accounts(chat_id, msg_id=msg_id)
                return
            if kind == "stop":
                handle_stop_menu(chat_id, msg_id=msg_id, quick_stop=True)
                return
            if kind == "narasi":
                handle_nar_menu(chat_id, msg_id=msg_id)
                return
            if kind == "storyboard":
                handle_sb_menu(chat_id, msg_id=msg_id)
                return
        handle_chat(chat_id, msg_id, text, image_data_url=None)


def _register_bot_commands():
    try:
        tg_call(
            "setMyCommands",
            {
                "commands": [
                    {"command": "menu", "description": "Buka panel tombol utama"},
                    {"command": "newmail", "description": "Buat email @xzm.web.id baru"},
                    {"command": "inbox", "description": "Cek inbox email OTP terakhir"},
                    {"command": "login", "description": "Login otomatis muse.ai (OTP otomatis)"},
                    {"command": "accounts", "description": "Lihat daftar akun muse2api"},
                    {"command": "img", "description": "Buat gambar (Muse Image 2)"},
                    {"command": "video", "description": "Buat video (Muse Video 2)"},
                    {"command": "storyboard", "description": "Buat & jalankan serial storyboard"},
                    {"command": "narasi", "description": "Studio Narasi: Audio cerita -> Video"},
                    {"command": "gdrive", "description": "Hubungkan & upload ke Google Drive"},
                    {"command": "stop", "description": "Hentikan proses yang sedang berjalan"},
                    {"command": "billing", "description": "Cek sisa billing / kelola akses"},
                    {"command": "myid", "description": "Lihat User ID Telegram Anda"},
                    {"command": "status", "description": "Cek status server muse2api"},
                    {"command": "vpn", "description": "Kelola VPN OpenVPN (.ovpn)"},
                    {"command": "proxy", "description": "Atur HTTP / SOCKS5 proxy"},
                    {"command": "ip", "description": "Cek IP publik & lokal server"},
                    {"command": "reset", "description": "Reset riwayat chat"},
                ]
            },
            timeout=15,
        )
    except Exception:
        pass


def _on_vpn_auto_reconnected(profile_name: str, detail: str):
    admin_id = bot_access.get_admin_id()
    if not admin_id:
        return
    ip_info = _get_ip_info()
    loc = f" ({ip_info['location']})" if ip_info.get("location") else ""
    try:
        send_text(
            admin_id,
            f"🛡 <b>VPN Auto-Reconnect Aktif</b>\n\n"
            f"• {html.escape(detail)}\n"
            f"• IP Publik sekarang: <code>{ip_info.get('public_ip')}</code>{html.escape(loc)}",
            parse_mode="HTML",
        )
    except Exception:
        pass


def main():
    if not BOT_TOKEN:
        print("[!] TELEGRAM_BOT_TOKEN belum diisi di .env", file=sys.stderr)
        sys.exit(1)

    me = tg_call("getMe")
    username = (me.get("result") or {}).get("username", "unknown")
    _register_bot_commands()
    vpn_ovpn.start_watchdog(notify_cb=_on_vpn_auto_reconnected, check_interval=20)
    _start_health_scheduler()
    threading.Thread(target=_recover_interrupted_jobs, daemon=True, name="muse-job-recover").start()
    print(f"[*] Telegram bot @{username} berjalan dengan menu tombol (API: {API_BASE})", flush=True)

    offset = 0
    pool = ThreadPoolExecutor(max_workers=16)
    while True:
        try:
            res = tg_call("getUpdates", {"offset": offset, "timeout": 30}, timeout=40)
            for upd in res.get("result") or []:
                offset = upd["update_id"] + 1
                pool.submit(process_update, upd)
        except KeyboardInterrupt:
            print("\n[*] Bot dihentikan.")
            break
        except requests.exceptions.Timeout:
            continue
        except Exception:
            traceback.print_exc()
            time.sleep(3)


if __name__ == "__main__":
    main()
