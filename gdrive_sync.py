#!/usr/bin/env python3
"""Integrasi Google Drive via rclone untuk upload file video besar (>47 MB / 300 MB+)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import bot_access
from config import CFG

REMOTE_NAME = "gdrive"
DEFAULT_FOLDER = os.environ.get("MUSE2API_GDRIVE_FOLDER", "Muse2API").strip() or "Muse2API"


def remote_name_for(owner_id: int | None = None, is_admin: bool = True) -> str:
    if owner_id is None or is_admin or bot_access.is_admin(owner_id):
        return REMOTE_NAME
    return f"gdrive_u_{int(owner_id)}"


def _user_gdrive_cfg(owner_id: int | None, is_admin: bool) -> tuple[bool, dict]:
    if owner_id is None or is_admin or bot_access.is_admin(owner_id):
        return True, {}
    sess = bot_access.load_user_session(int(owner_id))
    gd = sess.get("gdrive")
    return False, dict(gd) if isinstance(gd, dict) else {}


def _save_user_gdrive_cfg(owner_id: int, gd: dict):
    sess = bot_access.load_user_session(int(owner_id))
    sess["gdrive"] = gd
    bot_access.save_user_session(int(owner_id), sess)


def find_rclone() -> str | None:
    p = shutil.which("rclone")
    if p:
        return p
    local_bin = os.path.expanduser("~/.local/bin/rclone")
    return local_bin if os.path.isfile(local_bin) and os.access(local_bin, os.X_OK) else None


def is_auto_upload_enabled(owner_id: int | None = None, is_admin: bool = True) -> bool:
    use_global, gd = _user_gdrive_cfg(owner_id, is_admin)
    if not use_global:
        return bool(gd.get("auto_upload", True))
    return os.environ.get("MUSE2API_GDRIVE_AUTO", "1").strip() != "0"


def set_auto_upload_enabled(enabled: bool, owner_id: int | None = None, is_admin: bool = True):
    use_global, gd = _user_gdrive_cfg(owner_id, is_admin)
    if not use_global and owner_id is not None:
        gd["auto_upload"] = bool(enabled)
        _save_user_gdrive_cfg(int(owner_id), gd)


def get_folder(owner_id: int | None = None, is_admin: bool = True) -> str:
    use_global, gd = _user_gdrive_cfg(owner_id, is_admin)
    if not use_global:
        return (gd.get("folder") or DEFAULT_FOLDER).strip() or DEFAULT_FOLDER
    return os.environ.get("MUSE2API_GDRIVE_FOLDER", DEFAULT_FOLDER).strip() or DEFAULT_FOLDER


def set_folder(folder: str, owner_id: int | None = None, is_admin: bool = True):
    clean = (folder or "").strip().strip("/") or "Muse2API"
    use_global, gd = _user_gdrive_cfg(owner_id, is_admin)
    if not use_global and owner_id is not None:
        gd["folder"] = clean
        _save_user_gdrive_cfg(int(owner_id), gd)


def is_connected(owner_id: int | None = None, is_admin: bool = True) -> bool:
    rc = find_rclone()
    if not rc:
        return False
    rname = remote_name_for(owner_id, is_admin)
    try:
        r = subprocess.run([rc, "listremotes"], capture_output=True, text=True, timeout=5, check=False)
        return any(line.strip() == f"{rname}:" for line in (r.stdout or "").splitlines())
    except Exception:
        return False


def get_client_credentials(owner_id: int | None = None, is_admin: bool = True) -> tuple[str, str]:
    use_global, gd = _user_gdrive_cfg(owner_id, is_admin)
    if not use_global:
        return (gd.get("client_id") or "").strip(), (gd.get("client_secret") or "").strip()
    cid = os.environ.get("MUSE2API_GDRIVE_CLIENT_ID", "").strip()
    csec = os.environ.get("MUSE2API_GDRIVE_CLIENT_SECRET", "").strip()
    return cid, csec


def set_client_credentials(cid: str, csec: str, owner_id: int | None = None, is_admin: bool = True):
    use_global, gd = _user_gdrive_cfg(owner_id, is_admin)
    if not use_global and owner_id is not None:
        gd["client_id"] = cid.strip()
        gd["client_secret"] = csec.strip()
        _save_user_gdrive_cfg(int(owner_id), gd)


def get_status(owner_id: int | None = None, is_admin: bool = True) -> dict:
    rc = find_rclone()
    rname = remote_name_for(owner_id, is_admin)
    connected = is_connected(owner_id, is_admin)
    cid, _ = get_client_credentials(owner_id, is_admin)
    info: dict = {
        "installed": bool(rc),
        "rclone_path": rc or "",
        "connected": connected,
        "has_custom_client": bool(cid),
        "folder": get_folder(owner_id, is_admin),
        "auto_upload": is_auto_upload_enabled(owner_id, is_admin),
        "quota": "",
    }
    if connected and rc:
        try:
            r = subprocess.run([rc, "about", f"{rname}:", "--json"], capture_output=True, text=True, timeout=12, check=False)
            if r.returncode == 0 and r.stdout.strip():
                d = json.loads(r.stdout)
                used = d.get("used")
                total = d.get("total")
                if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
                    info["quota"] = f"{used / (1024**3):.2f} GB / {total / (1024**3):.1f} GB"
        except Exception:
            pass
    return info


def configure_from_token(raw_text: str, owner_id: int | None = None, is_admin: bool = True) -> tuple[bool, str]:
    """Konfigurasi remote Google Drive dari token JSON hasil `rclone authorize \"drive\"`."""
    rc = find_rclone()
    if not rc:
        return False, "rclone tidak ditemukan."
    s = (raw_text or "").strip()
    m = re.search(r"(\{.*\"access_token\".*\})", s, re.S)
    if m:
        s = m.group(1)
    try:
        obj = json.loads(s)
        if not isinstance(obj, dict) or not obj.get("access_token"):
            return False, "JSON token tidak berisi access_token."
        token_str = json.dumps(obj, separators=(",", ":"))
    except Exception as exc:
        return False, f"Format token JSON tidak valid: {exc}"

    rname = remote_name_for(owner_id, is_admin)
    cmd = [rc, "config", "create", rname, "drive", "scope=drive", f"token={token_str}"]
    cid, csec = get_client_credentials(owner_id, is_admin)
    if cid and csec:
        cmd.extend([f"client_id={cid}", f"client_secret={csec}"])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    if r.returncode != 0:
        return False, f"Gagal menyimpan remote {rname}: {(r.stderr or r.stdout).strip()[:250]}"

    chk = subprocess.run([rc, "about", f"{rname}:", "--json"], capture_output=True, text=True, timeout=15, check=False)
    if chk.returncode != 0:
        return False, f"Token tersimpan tapi gagal terhubung ke Drive: {(chk.stderr or chk.stdout).strip()[:250]}"
    return True, "Google Drive berhasil terhubung!"


def disconnect(owner_id: int | None = None, is_admin: bool = True) -> bool:
    rc = find_rclone()
    if not rc:
        return False
    rname = remote_name_for(owner_id, is_admin)
    r = subprocess.run([rc, "config", "delete", rname], capture_output=True, text=True, timeout=10, check=False)
    return r.returncode == 0


def upload_file(
    local_path: str,
    remote_name: str | None = None,
    folder: str | None = None,
    timeout: int = 900,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict:
    """Upload file (termasuk >300 MB) ke Google Drive dengan resumable chunked upload."""
    rc = find_rclone()
    if not rc:
        raise RuntimeError("rclone tidak ditemukan.")
    if not is_connected(owner_id, is_admin):
        raise RuntimeError("Google Drive belum terhubung. Hubungkan dulu lewat menu ☁️ Google Drive.")
    if not os.path.isfile(local_path):
        raise FileNotFoundError(f"File tidak ditemukan: {local_path}")

    rname = remote_name_for(owner_id, is_admin)
    fname = os.path.basename(remote_name or local_path)
    target_folder = (folder or get_folder(owner_id, is_admin)).strip("/")
    remote_target = f"{rname}:{target_folder}/{fname}" if target_folder else f"{rname}:{fname}"

    r = subprocess.run(
        [
            rc, "copyto", local_path, remote_target,
            "--drive-chunk-size", "32M",
            "--retries", "3",
            "--low-level-retries", "5",
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"Upload Google Drive gagal: {(r.stderr or r.stdout).strip()[:300]}")

    link = ""
    lk = subprocess.run([rc, "link", remote_target], capture_output=True, text=True, timeout=30, check=False)
    if lk.returncode == 0:
        link = (lk.stdout or "").strip()

    return {
        "ok": True,
        "url": link,
        "remote_path": f"{target_folder}/{fname}" if target_folder else fname,
        "size_mb": round(os.path.getsize(local_path) / (1024 * 1024), 2),
    }
