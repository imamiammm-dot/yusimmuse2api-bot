#!/usr/bin/env python3
"""Manajer OpenVPN (.ovpn) sederhana untuk muse2api & bot Telegram."""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

from config import CFG

OVPN_DIR = os.path.join(CFG.data_dir, "ovpn")
OVPN_PID_FILE = os.path.join(OVPN_DIR, "openvpn.pid")
OVPN_STATE_FILE = os.path.join(OVPN_DIR, "state.json")
OVPN_LOG_FILE = os.path.join(CFG.data_dir, "logs", "openvpn.log")
OVPN_GLOBAL_AUTH = os.path.join(OVPN_DIR, "auth.txt")
OVPN_BIN = "/usr/sbin/openvpn"

_OVPN_LOCK = threading.RLock()
_WATCHDOG_STARTED = False


def get_state() -> dict:
    """Baca state auto-reconnect OpenVPN dari data/ovpn/state.json."""
    default = {
        "auto_reconnect": True,
        "last_profile": "",
        "manual_disconnect": False,
    }
    with _OVPN_LOCK:
        if os.path.isfile(OVPN_STATE_FILE):
            try:
                with open(OVPN_STATE_FILE, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    default["auto_reconnect"] = bool(raw.get("auto_reconnect", True))
                    default["last_profile"] = str(raw.get("last_profile") or "")
                    default["manual_disconnect"] = bool(raw.get("manual_disconnect", False))
            except Exception:
                pass
    return default


def _save_state(updates: dict) -> dict:
    ensure_ovpn_dirs()
    with _OVPN_LOCK:
        st = get_state()
        st.update(updates)
        tmp = OVPN_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
        os.replace(tmp, OVPN_STATE_FILE)
        return st


def set_auto_reconnect(enabled: bool) -> dict:
    """Aktifkan atau matikan auto-reconnect VPN (menyalakan ulang otomatis mereset jeda putus manual)."""
    updates = {"auto_reconnect": bool(enabled)}
    if enabled:
        updates["manual_disconnect"] = False
    return _save_state(updates)


def ensure_ovpn_dirs():
    os.makedirs(OVPN_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(OVPN_LOG_FILE), exist_ok=True)


def list_profiles() -> list[str]:
    ensure_ovpn_dirs()
    return sorted(f for f in os.listdir(OVPN_DIR) if f.lower().endswith(".ovpn"))


def save_profile(filename: str, content: bytes, username: str = "", password: str = "") -> str:
    ensure_ovpn_dirs()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(filename))
    if not safe.lower().endswith(".ovpn"):
        safe += ".ovpn"
    path = os.path.join(OVPN_DIR, safe)
    text = content.decode("utf-8", errors="replace")

    if username and password:
        auth_file = os.path.join(OVPN_DIR, f"{safe}.auth")
        with open(auth_file, "w", encoding="utf-8") as af:
            af.write(f"{username}\n{password}\n")
        os.chmod(auth_file, 0o600)
        if re.search(r"^\s*auth-user-pass\b", text, re.M):
            text = re.sub(r"^\s*auth-user-pass.*$", f"auth-user-pass {auth_file}", text, flags=re.M)
        else:
            text += f"\nauth-user-pass {auth_file}\n"
    elif os.path.isfile(OVPN_GLOBAL_AUTH):
        if re.search(r"^\s*auth-user-pass\b", text, re.M):
            text = re.sub(r"^\s*auth-user-pass.*$", f"auth-user-pass {OVPN_GLOBAL_AUTH}", text, flags=re.M)

    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return safe


def set_global_auth(username: str, password: str) -> int:
    """Simpan username/password OpenVPN global dan terapkan ke semua file .ovpn."""
    ensure_ovpn_dirs()
    with open(OVPN_GLOBAL_AUTH, "w", encoding="utf-8") as af:
        af.write(f"{username}\n{password}\n")
    os.chmod(OVPN_GLOBAL_AUTH, 0o600)
    updated = 0
    for name in list_profiles():
        path = os.path.join(OVPN_DIR, name)
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
        if re.search(r"^\s*auth-user-pass\b", text, re.M):
            text = re.sub(r"^\s*auth-user-pass.*$", f"auth-user-pass {OVPN_GLOBAL_AUTH}", text, flags=re.M)
        else:
            text += f"\nauth-user-pass {OVPN_GLOBAL_AUTH}\n"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        updated += 1
    return updated


def delete_profile(name: str) -> bool:
    safe = os.path.basename(name)
    path = os.path.join(OVPN_DIR, safe)
    auth = os.path.join(OVPN_DIR, f"{safe}.auth")
    removed = False
    for p in (path, auth):
        if os.path.isfile(p):
            os.remove(p)
            removed = True
    return removed


def _can_run_privileged() -> tuple[bool, list[str]]:
    if os.geteuid() == 0:
        return True, []
    try:
        r = subprocess.run(["sudo", "-n", OVPN_BIN, "--version"], capture_output=True, timeout=3)
        if r.returncode == 0:
            return True, ["sudo", "-n"]
    except Exception:
        pass
    return False, []


def is_connected() -> tuple[bool, str | None]:
    """Cek apakah interface tun/tap aktif dan proses openvpn berjalan."""
    try:
        r = subprocess.run(["ip", "-br", "link"], capture_output=True, text=True, timeout=3)
        iface = None
        for line in r.stdout.splitlines():
            if line.startswith("tun") or line.startswith("tap"):
                iface = line.split()[0]
                break
        if not iface:
            return False, None
        pr = subprocess.run(["pgrep", "-x", "openvpn"], capture_output=True, text=True, timeout=3)
        if pr.returncode == 0 and pr.stdout.strip():
            return True, iface
    except Exception:
        pass
    return False, None


def _connect_locked(profile_name: str, wait_seconds: int = 15) -> tuple[bool, str]:
    ensure_ovpn_dirs()
    safe = os.path.basename(profile_name)
    ovpn_path = os.path.join(OVPN_DIR, safe)
    if not os.path.isfile(ovpn_path):
        return False, f"Profil {safe} tidak ditemukan."

    ok_priv, prefix = _can_run_privileged()
    if not ok_priv:
        return False, (
            "Izin root/sudo tanpa password diperlukan untuk menjalankan OpenVPN.\n"
            "Jalankan sekali di terminal:\n"
            "echo \"$USER ALL=(ALL) NOPASSWD: /usr/sbin/openvpn, /usr/bin/pkill\" | sudo tee /etc/sudoers.d/muse2api-ovpn"
        )

    _disconnect_locked(manual=False)
    cmd = prefix + [
        OVPN_BIN,
        "--config", ovpn_path,
        "--daemon",
        "--writepid", OVPN_PID_FILE,
        "--log", OVPN_LOG_FILE,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        return False, f"Gagal memulai OpenVPN: {(r.stderr or r.stdout).strip()[:300]}"

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        up, iface = is_connected()
        if up:
            _save_state({"last_profile": safe, "manual_disconnect": False})
            return True, f"Terhubung via {safe} ({iface})."
        time.sleep(1)

    tail = ""
    if os.path.isfile(OVPN_LOG_FILE):
        with open(OVPN_LOG_FILE, encoding="utf-8", errors="replace") as f:
            tail = "\n".join(f.read().splitlines()[-8:])
    return False, f"OpenVPN belum tersambung setelah {wait_seconds}s.\nLog:\n{tail}"


def _disconnect_locked(manual: bool = True) -> tuple[bool, str]:
    ok_priv, prefix = _can_run_privileged()
    if not ok_priv:
        return False, "Butuh akses sudo/root untuk menghentikan OpenVPN."
    if manual:
        _save_state({"manual_disconnect": True})
    subprocess.run(prefix + ["pkill", "-f", f"{OVPN_BIN} --config"], capture_output=True, timeout=5)
    time.sleep(1)
    up, _ = is_connected()
    if up:
        return False, "Interface VPN masih aktif."
    return True, "OpenVPN diputuskan."


def connect(profile_name: str, wait_seconds: int = 15) -> tuple[bool, str]:
    with _OVPN_LOCK:
        return _connect_locked(profile_name, wait_seconds=wait_seconds)


def disconnect(manual: bool = True) -> tuple[bool, str]:
    with _OVPN_LOCK:
        return _disconnect_locked(manual=manual)


def pick_reconnect_candidates() -> list[str]:
    """Urutkan kandidat profil untuk auto-reconnect: profil terakhir, lalu us-*, lalu sisanya."""
    profiles = list_profiles()
    if not profiles:
        return []
    st = get_state()
    last = st.get("last_profile") or ""
    ordered: list[str] = []
    if last and last in profiles:
        ordered.append(last)
    for p in profiles:
        if p not in ordered and p.lower().startswith("us-"):
            ordered.append(p)
    for p in profiles:
        if p not in ordered:
            ordered.append(p)
    return ordered


def ensure_connected(notify_cb=None, max_attempts: int = 3) -> tuple[bool, str]:
    """Pastikan VPN aktif bila auto_reconnect menyala dan tidak sedang diputus manual."""
    with _OVPN_LOCK:
        st = get_state()
        if not st.get("auto_reconnect", True) or st.get("manual_disconnect", False):
            return False, "Auto-reconnect nonaktif atau diputus manual."
        up, iface = is_connected()
        if up:
            return True, f"Sudah terhubung ({iface})."
        cands = pick_reconnect_candidates()
        if not cands:
            return False, "Tidak ada profil .ovpn tersimpan."
        last_err = ""
        for idx, prof in enumerate(cands[:max_attempts], 1):
            print(f"[VPN-Watchdog] VPN mati — mencoba auto-reconnect ({idx}/{min(len(cands), max_attempts)}): {prof}", flush=True)
            ok, msg = _connect_locked(prof, wait_seconds=18)
            if ok:
                print(f"[VPN-Watchdog] Berhasil tersambung kembali: {msg}", flush=True)
                if notify_cb:
                    try:
                        notify_cb(prof, msg)
                    except Exception:
                        pass
                return True, msg
            last_err = msg
        return False, last_err


def start_watchdog(notify_cb=None, check_interval: int = 20):
    """Jalankan pemantau background untuk menyalakan ulang OpenVPN otomatis saat terputus."""
    global _WATCHDOG_STARTED
    with _OVPN_LOCK:
        if _WATCHDOG_STARTED:
            return
        _WATCHDOG_STARTED = True

    def _loop():
        time.sleep(3)
        backoff = check_interval
        while True:
            try:
                st = get_state()
                if st.get("auto_reconnect", True) and not st.get("manual_disconnect", False):
                    up, _ = is_connected()
                    if not up:
                        ok, _ = ensure_connected(notify_cb=notify_cb)
                        backoff = check_interval if ok else min(120, max(check_interval, backoff * 2))
                    else:
                        backoff = check_interval
                else:
                    backoff = check_interval
            except Exception:
                backoff = check_interval
            time.sleep(backoff)

    t = threading.Thread(target=_loop, daemon=True, name="ovpn-watchdog")
    t.start()
