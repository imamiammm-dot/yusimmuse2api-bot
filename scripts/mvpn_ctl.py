#!/usr/bin/env python3
"""Root helper (dipasang di /usr/local/bin) untuk mengelola tunnel Multi-VPN terisolasi per netns."""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

PROJECT_DIR = "/home/imam/.gemini/antigravity/scratch/muse2api"
OVPN_DIR = os.path.join(PROJECT_DIR, "data", "ovpn")
RUN_DIR = "/run/muse-mvpn"
PYTHON_BIN = os.path.join(PROJECT_DIR, "venv", "bin", "python")
POOL_SCRIPT = os.path.join(PROJECT_DIR, "vpn_proxy_pool.py")
OVPN_BIN = "/usr/sbin/openvpn"
PROXY_PORT = 18700
MAX_SLOTS = 6
PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]+\.ovpn$")


def _run(cmd: list[str], timeout: int = 15, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)


def _sanitize_ovpn(src_path: str, dst_path: str, prof_name: str):
    prof_auth = os.path.join(OVPN_DIR, f"{prof_name}.auth")
    global_auth = os.path.join(OVPN_DIR, "auth.txt")
    auth_path = prof_auth if os.path.isfile(prof_auth) else (global_auth if os.path.isfile(global_auth) else "")
    with open(src_path, encoding="utf-8", errors="replace") as f:
        raw = f.read()
    lines = []
    has_auth = False
    for line in raw.splitlines():
        low = line.strip().lower()
        if low.startswith("up ") or low.startswith("down ") or low.startswith("script-security "):
            continue
        if low.startswith("auth-user-pass"):
            has_auth = True
            lines.append(f"auth-user-pass {auth_path}" if auth_path else line)
            continue
        lines.append(line)
    if auth_path and not has_auth:
        lines.append(f"auth-user-pass {auth_path}")
    with open(dst_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(dst_path, 0o600)


def _kill_pidfile(pidfile: str):
    if not os.path.isfile(pidfile):
        return
    try:
        pid = int(open(pidfile, encoding="utf-8").read().strip())
        os.kill(pid, 15)
        for _ in range(10):
            try:
                os.kill(pid, 0)
                time.sleep(0.15)
            except ProcessLookupError:
                break
        else:
            os.kill(pid, 9)
    except Exception:
        pass
    try:
        os.remove(pidfile)
    except OSError:
        pass


def _stop_slot(slot: int):
    _kill_pidfile(os.path.join(RUN_DIR, f"proxy{slot}.pid"))
    _kill_pidfile(os.path.join(RUN_DIR, f"ovpn{slot}.pid"))
    _run(["/usr/sbin/ip", "link", "del", f"mvpn-h{slot}"])
    _run(["/usr/sbin/ip", "netns", "delete", f"mvpn{slot}"])
    shutil.rmtree(f"/etc/netns/mvpn{slot}", ignore_errors=True)
    for ext in ("ovpn", "meta.json", "ovpn.log", "proxy.log"):
        p = os.path.join(RUN_DIR, f"slot{slot}.{ext}")
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _slot_tun_ip(slot: int) -> str | None:
    r = _run(["/usr/sbin/ip", "netns", "exec", f"mvpn{slot}", "/usr/sbin/ip", "-4", "-br", "addr", "show", "tun0"])
    if r.returncode != 0:
        return None
    for tok in (r.stdout or "").split():
        if re.match(r"^\d+\.\d+\.\d+\.\d+/\d+$", tok):
            return tok.split("/", 1)[0]
    return None


def _tcp_alive(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except OSError:
        return False


def _host_wan_route() -> tuple[str, str] | None:
    """Ambil gateway & interface fisik host (bukan tun/tap/mvpn) untuk keluar langsung ke internet."""
    r = _run(["/usr/sbin/ip", "-4", "route", "show", "default"])
    if r.returncode != 0:
        return None
    best = None
    for line in (r.stdout or "").splitlines():
        m_gw = re.search(r"\bvia\s+(\d+\.\d+\.\d+\.\d+)\b", line)
        m_dev = re.search(r"\bdev\s+(\S+)\b", line)
        if not m_gw or not m_dev:
            continue
        dev = m_dev.group(1)
        if dev.startswith(("tun", "tap", "mvpn")):
            continue
        m_met = re.search(r"\bmetric\s+(\d+)\b", line)
        metric = int(m_met.group(1)) if m_met else 0
        cand = (metric, m_gw.group(1), dev)
        if best is None or cand < best:
            best = cand
    return (best[1], best[2]) if best else None


def _ensure_host_nat(wan_dev: str):
    _run(["/usr/sbin/sysctl", "-w", "net.ipv4.ip_forward=1"], check=True)
    for out_if in (wan_dev, "tun0"):
        chk = _run(["/usr/sbin/iptables", "-t", "nat", "-C", "POSTROUTING", "-s", "10.201.0.0/16", "-o", out_if, "-j", "MASQUERADE"])
        if chk.returncode != 0:
            _run(["/usr/sbin/iptables", "-t", "nat", "-A", "POSTROUTING", "-s", "10.201.0.0/16", "-o", out_if, "-j", "MASQUERADE"])
    for args in (
        ["-s", "10.201.0.0/16", "-j", "ACCEPT"],
        ["-d", "10.201.0.0/16", "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT"],
    ):
        chk = _run(["/usr/sbin/iptables", "-C", "FORWARD", *args])
        if chk.returncode != 0:
            _run(["/usr/sbin/iptables", "-A", "FORWARD", *args])


def _ovpn_remote_ips(ovpn_path: str) -> list[str]:
    ips: list[str] = []
    try:
        with open(ovpn_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"^\s*remote\s+(\d+\.\d+\.\d+\.\d+)\b", line)
                if m and m.group(1) not in ips:
                    ips.append(m.group(1))
    except Exception:
        pass
    return ips


def cmd_down() -> dict:
    for slot in range(1, MAX_SLOTS + 1):
        _stop_slot(slot)
    return {"ok": True, "slots": []}


def _start_slot(slot: int, prof: str) -> dict:
    if not PROFILE_RE.match(prof):
        raise ValueError(f"Nama profil tidak valid: {prof}")
    src_ovpn = os.path.join(OVPN_DIR, prof)
    if not os.path.isfile(src_ovpn):
        raise ValueError(f"Profil tidak ditemukan: {prof}")

    wan = _host_wan_route()
    if not wan:
        raise RuntimeError("Gateway internet fisik host tidak ditemukan.")
    wan_gw, wan_dev = wan
    _ensure_host_nat(wan_dev)
    for rip in _ovpn_remote_ips(src_ovpn):
        _run(["/usr/sbin/ip", "route", "replace", f"{rip}/32", "via", wan_gw, "dev", wan_dev])

    _stop_slot(slot)
    os.makedirs(RUN_DIR, exist_ok=True)
    ns = f"mvpn{slot}"
    h_if = f"mvpn-h{slot}"
    n_if = f"mvpn-n{slot}"
    h_ip = f"10.201.{slot}.1"
    n_ip = f"10.201.{slot}.2"

    netns_etc = f"/etc/netns/{ns}"
    os.makedirs(netns_etc, exist_ok=True)
    with open(os.path.join(netns_etc, "resolv.conf"), "w", encoding="utf-8") as rf:
        rf.write("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")

    _run(["/usr/sbin/ip", "netns", "add", ns], check=True)
    _run(["/usr/sbin/ip", "netns", "exec", ns, "/usr/sbin/ip", "link", "set", "lo", "up"], check=True)
    _run(["/usr/sbin/ip", "link", "add", h_if, "type", "veth", "peer", "name", n_if], check=True)
    _run(["/usr/sbin/ip", "link", "set", n_if, "netns", ns], check=True)
    _run(["/usr/sbin/ip", "addr", "add", f"{h_ip}/30", "dev", h_if], check=True)
    _run(["/usr/sbin/ip", "link", "set", h_if, "up"], check=True)
    _run(["/usr/sbin/ip", "netns", "exec", ns, "/usr/sbin/ip", "addr", "add", f"{n_ip}/30", "dev", n_if], check=True)
    _run(["/usr/sbin/ip", "netns", "exec", ns, "/usr/sbin/ip", "link", "set", n_if, "up"], check=True)
    _run(["/usr/sbin/ip", "netns", "exec", ns, "/usr/sbin/ip", "route", "replace", "default", "via", h_ip, "dev", n_if], check=True)

    clean_ovpn = os.path.join(RUN_DIR, f"slot{slot}.ovpn")
    _sanitize_ovpn(src_ovpn, clean_ovpn, prof)
    ovpn_pid = os.path.join(RUN_DIR, f"ovpn{slot}.pid")
    ovpn_log = os.path.join(RUN_DIR, f"slot{slot}.ovpn.log")
    _run(
        [
            "/usr/sbin/ip", "netns", "exec", ns,
            OVPN_BIN, "--config", clean_ovpn,
            "--server-poll-timeout", "5",
            "--daemon", "--writepid", ovpn_pid, "--log", ovpn_log,
        ],
        timeout=15,
        check=True,
    )

    tun_ip = None
    deadline = time.time() + 22
    while time.time() < deadline:
        tun_ip = _slot_tun_ip(slot)
        if tun_ip:
            break
        time.sleep(0.5)
    if not tun_ip:
        tail = ""
        if os.path.isfile(ovpn_log):
            try:
                tail = " | " + " / ".join(open(ovpn_log, encoding="utf-8", errors="replace").read().splitlines()[-4:])
            except Exception:
                pass
        _stop_slot(slot)
        raise RuntimeError(f"Slot {slot} ({prof}) gagal connect OpenVPN dalam 22 detik.{tail}")

    proxy_pid = os.path.join(RUN_DIR, f"proxy{slot}.pid")
    proxy_log_path = os.path.join(RUN_DIR, f"slot{slot}.proxy.log")
    proxy_log = open(proxy_log_path, "w", encoding="utf-8")
    os.chmod(proxy_log_path, 0o644)
    proc = subprocess.Popen(
        [
            "/usr/sbin/ip", "netns", "exec", ns,
            PYTHON_BIN, POOL_SCRIPT, "--serve", f"{n_ip}:{PROXY_PORT}", "--drop-user", "imam",
        ],
        stdout=proxy_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    proxy_log.close()
    with open(proxy_pid, "w", encoding="utf-8") as pf:
        pf.write(str(proc.pid))

    proxy_ok = False
    for _ in range(20):
        if _tcp_alive(n_ip, PROXY_PORT):
            proxy_ok = True
            break
        time.sleep(0.2)

    meta = {
        "slot": slot,
        "profile": prof,
        "proxy_url": f"http://{n_ip}:{PROXY_PORT}",
        "tun_ip": tun_ip,
    }
    with open(os.path.join(RUN_DIR, f"slot{slot}.meta.json"), "w", encoding="utf-8") as mf:
        json.dump(meta, mf)
    return {**meta, "vpn_up": True, "proxy_up": proxy_ok}


def cmd_up(args: list[str]) -> dict:
    target = 0
    profiles: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--target" and i + 1 < len(args):
            target = max(1, min(MAX_SLOTS, int(args[i + 1])))
            i += 2
            continue
        profiles.append(args[i])
        i += 1
    if not profiles:
        raise ValueError(f"Daftar profil kosong; butuh 1..{MAX_SLOTS}")
    if target <= 0:
        target = min(MAX_SLOTS, len(profiles))
    cmd_down()
    slots: list[dict] = []
    errors: list[str] = []
    slot_num = 1
    for prof in profiles:
        if len(slots) >= target:
            break
        try:
            slots.append(_start_slot(slot_num, os.path.basename(prof)))
            slot_num += 1
        except Exception as exc:
            errors.append(str(exc)[:180])
    if len(slots) < target:
        if not slots:
            raise RuntimeError(errors[-1] if errors else "Semua kandidat OpenVPN gagal tersambung.")
        # Tetap laporkan slot yang berhasil menyala beserta catatan fallback.
        return {"ok": True, "slots": slots, "warnings": errors}
    return {"ok": True, "slots": slots, **({"warnings": errors} if errors else {})}


def cmd_status() -> dict:
    slots = []
    for slot in range(1, MAX_SLOTS + 1):
        meta_path = os.path.join(RUN_DIR, f"slot{slot}.meta.json")
        if not os.path.isfile(meta_path):
            continue
        try:
            meta = json.load(open(meta_path, encoding="utf-8"))
        except Exception:
            continue
        tun_ip = _slot_tun_ip(slot)
        n_ip = f"10.201.{slot}.2"
        slots.append({
            "slot": slot,
            "profile": meta.get("profile"),
            "proxy_url": meta.get("proxy_url") or f"http://{n_ip}:{PROXY_PORT}",
            "tun_ip": tun_ip,
            "vpn_up": bool(tun_ip),
            "proxy_up": bool(tun_ip) and _tcp_alive(n_ip, PROXY_PORT),
        })
    return {"ok": True, "slots": slots}


def main():
    if os.geteuid() != 0:
        print("Harus dijalankan sebagai root.", file=sys.stderr)
        sys.exit(1)
    if len(sys.argv) < 2:
        print("Usage: muse-mvpn-ctl {status|down|up <prof1> ...}", file=sys.stderr)
        sys.exit(2)
    action = sys.argv[1]
    try:
        if action == "status":
            res = cmd_status()
        elif action == "down":
            res = cmd_down()
        elif action == "up":
            res = cmd_up(sys.argv[2:])
        else:
            raise ValueError(f"Aksi tidak dikenal: {action}")
        print(json.dumps(res))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
