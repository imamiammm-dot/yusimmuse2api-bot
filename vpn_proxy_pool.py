#!/usr/bin/env python3
"""Multi-VPN Proxy Pool (ProtonVPN Pro): jalankan beberapa .ovpn terisolasi sebagai proxy HTTP lokal."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import pwd
import re
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import urllib.parse

import requests

from config import CFG
import vpn_ovpn

MVPN_CTL = "/usr/local/bin/muse-mvpn-ctl"
PROXY_PORT = 18700
MAX_SLOTS = 6


# ------------------------- Lightweight HTTP/CONNECT Proxy -------------------------
class _MultiVPNProxyServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    block_on_close = False


class _MultiVPNProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        upstream = None
        try:
            client.settimeout(20)
            head = bytearray()
            while not head.endswith(b"\r\n\r\n"):
                chunk = client.recv(1)
                if not chunk:
                    return
                head.extend(chunk)
                if len(head) > 65536:
                    return
            raw_head = bytes(head[:-4])
            lines = raw_head.split(b"\r\n")
            if not lines or lines[0].count(b" ") < 2:
                return
            method, target, version = lines[0].split(b" ", 2)
            headers = [
                ln for ln in lines[1:]
                if ln.split(b":", 1)[0].lower() not in (b"proxy-connection", b"proxy-authorization")
            ]

            if method.upper() == b"CONNECT":
                host_port = target.decode("ascii", errors="strict")
                if host_port.startswith("["):
                    m = re.match(r"^\[([^\]]+)\]:(\d+)$", host_port)
                    if not m:
                        return
                    host, port = m.group(1), int(m.group(2))
                else:
                    if ":" in host_port:
                        host, p_s = host_port.rsplit(":", 1)
                        port = int(p_s)
                    else:
                        host, port = host_port, 443
                upstream = socket.create_connection((host, port), timeout=20)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                parsed = urllib.parse.urlsplit(target.decode("ascii", errors="strict"))
                if parsed.scheme not in ("http", "") or not parsed.hostname:
                    return
                host = parsed.hostname
                port = parsed.port or 80
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                upstream = socket.create_connection((host, port), timeout=20)
                req_line = b" ".join((method, path.encode("ascii"), version))
                headers = [ln for ln in headers if not ln.lower().startswith(b"connection:")]
                headers.append(b"Connection: close")
                upstream.sendall(b"\r\n".join([req_line, *headers]) + b"\r\n\r\n")

            client.settimeout(60)
            upstream.settimeout(60)
            while True:
                readable, _, _ = select.select([client, upstream], [], [], 60)
                if not readable:
                    continue
                for src in readable:
                    data = src.recv(65536)
                    if not data:
                        return
                    dst = upstream if src is client else client
                    dst.sendall(data)
        except Exception:
            if upstream is None:
                try:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                except Exception:
                    pass
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass


def serve_proxy(bind_addr: str, pidfile: str = ""):
    host, p_s = bind_addr.rsplit(":", 1)
    port = int(p_s)
    srv = _MultiVPNProxyServer((host, port), _MultiVPNProxyHandler)
    if pidfile:
        os.makedirs(os.path.dirname(pidfile), exist_ok=True)
        with open(pidfile, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))

    def _stop(_sig, _frame):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        srv.serve_forever(poll_interval=0.25)
    finally:
        srv.server_close()


# ------------------------- Manager Helpers (Bot / API) -------------------------
def sanitize_ovpn_text(text: str, auth_path: str = "") -> str:
    """Siapkan config .ovpn untuk netns: buang script hook host & set auth file."""
    out_lines: list[str] = []
    has_auth = False
    for line in (text or "").splitlines():
        low = line.strip().lower()
        if low.startswith("up ") or low.startswith("down ") or low.startswith("script-security "):
            continue
        if low.startswith("auth-user-pass"):
            has_auth = True
            if auth_path:
                out_lines.append(f"auth-user-pass {auth_path}")
            else:
                out_lines.append(line)
            continue
        out_lines.append(line)
    if auth_path and not has_auth:
        out_lines.append(f"auth-user-pass {auth_path}")
    return "\n".join(out_lines) + "\n"


def is_installed() -> bool:
    return os.path.isfile(MVPN_CTL) and os.access(MVPN_CTL, os.X_OK)


def install_command_hint() -> str:
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "install_mvpn.sh")
    return f"sudo bash {script}"


def _run_ctl(*args: str, timeout: int = 45) -> tuple[bool, dict | str]:
    if not is_installed():
        return False, f"Helper Multi-VPN belum terpasang. Jalankan sekali di terminal:\n{install_command_hint()}"
    try:
        r = subprocess.run(
            ["sudo", "-n", MVPN_CTL, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, "Timeout menjalankan helper Multi-VPN."
    except Exception as exc:
        return False, str(exc)

    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    if r.returncode != 0:
        if "a password is required" in err.lower() or "sudo:" in err.lower():
            return False, f"Izin sudo belum terpasang. Jalankan sekali di terminal:\n{install_command_hint()}"
        return False, (err or out or f"Error exit code {r.returncode}")[:500]
    try:
        return True, json.loads(out)
    except Exception:
        return True, out


def get_status(check_ip: bool = False) -> dict:
    ok, res = _run_ctl("status", timeout=15)
    if not ok:
        return {"installed": is_installed(), "ok": False, "error": str(res), "slots": []}
    data = res if isinstance(res, dict) else {"slots": []}
    slots = list(data.get("slots") or [])
    if check_ip and slots:
        def _probe(slot: dict):
            if not slot.get("proxy_up"):
                return
            purl = slot.get("proxy_url")
            last_exc = None
            for ip_url in ("https://checkip.amazonaws.com", "https://api.ipify.org?format=json"):
                try:
                    r = requests.get(
                        ip_url,
                        proxies={"http": purl, "https": purl},
                        timeout=8,
                    )
                    if r.status_code == 200:
                        txt = r.text.strip()
                        slot["exit_ip"] = r.json().get("ip") if txt.startswith("{") else txt
                        return
                except Exception as exc:
                    last_exc = exc
            if last_exc is not None:
                slot["ip_err"] = str(last_exc)[:60]

        with ThreadPoolExecutor(max_workers=min(len(slots), 6)) as pool:
            list(pool.map(_probe, slots))
    return {"installed": True, "ok": True, "slots": slots}


def _profile_region_key(name: str) -> str:
    low = name.lower()
    m = re.match(r"^([a-z]{2}(?:-[a-z]{2})?)-", low)
    return m.group(1) if m else low.split(".", 1)[0]


def choose_diverse_profiles(count: int, exclude: set[str] | None = None, limit_max: bool = True) -> list[str]:
    """Pilih N profil .ovpn beragam wilayah/kota agar tidak menumpuk di server yang sama."""
    count = max(1, min(MAX_SLOTS, int(count)) if limit_max else int(count))
    profiles = vpn_ovpn.list_profiles()
    if not profiles:
        return []
    excl = set(exclude or ())
    pool = [p for p in profiles if p not in excl] or list(profiles)
    # Prioritaskan US/CA terlebih dahulu lalu wilayah lain, dengan 1 profil per region dulu.
    def _sort_key(p: str):
        low = p.lower()
        tier = 0 if low.startswith("us-") else (1 if low.startswith("ca-") else 2)
        return (tier, low)

    ordered = sorted(pool, key=_sort_key)
    chosen: list[str] = []
    seen_regions: set[str] = set()
    for p in ordered:
        reg = _profile_region_key(p)
        if reg not in seen_regions:
            chosen.append(p)
            seen_regions.add(reg)
            if len(chosen) >= count:
                return chosen
    for p in ordered:
        if p not in chosen:
            chosen.append(p)
            if len(chosen) >= count:
                break
    return chosen


def start_pool(count: int = 3, profiles: list[str] | None = None) -> tuple[bool, dict | str]:
    target = max(1, min(MAX_SLOTS, int(count)))
    main_state = vpn_ovpn.get_state()
    main_up, _ = vpn_ovpn.is_connected()
    excl = {main_state.get("last_profile")} if (main_up and main_state.get("last_profile")) else set()
    if profiles:
        chosen = list(profiles)[:MAX_SLOTS]
        return _run_ctl("up", *chosen, timeout=120)
    candidates = choose_diverse_profiles(max(target * 3, 12), exclude=excl, limit_max=False)
    if not candidates:
        return False, "Tidak ada file .ovpn di data/ovpn/."
    return _run_ctl("up", "--target", str(target), *candidates, timeout=180)


def stop_pool() -> tuple[bool, dict | str]:
    return _run_ctl("down", timeout=25)


def assign_proxies_to_accounts(
    api_base: str,
    headers: dict,
    proxy_urls: list[str] | None = None,
    clear: bool = False,
) -> dict:
    """Bagikan daftar proxy aktif secara merata (round-robin) ke akun via PATCH /admin/accounts/{id}."""
    r = requests.get(f"{api_base.rstrip('/')}/admin/accounts", headers=headers, timeout=15)
    r.raise_for_status()
    accounts = r.json() if isinstance(r.json(), list) else (r.json().get("accounts") or [])
    if not clear:
        urls = list(proxy_urls or [])
        if not urls:
            st = get_status()
            urls = [s["proxy_url"] for s in st.get("slots") or [] if s.get("proxy_up") and s.get("proxy_url")]
        if not urls:
            raise RuntimeError("Belum ada slot Multi-VPN Proxy yang aktif.")
    else:
        urls = []

    updated = 0
    skipped_busy = 0
    unchanged = 0
    errors = 0
    for idx, acc in enumerate(accounts):
        aid = acc.get("id")
        if not aid or not acc.get("enabled", True):
            continue
        target_server = "" if clear else urls[idx % len(urls)]
        cur_server = ((acc.get("proxy") or {}).get("server") or "").strip()
        if cur_server == target_server:
            unchanged += 1
            continue
        payload = {"proxy": None} if clear else {"proxy": {"server": target_server, "username": ""}}
        try:
            pr = requests.patch(
                f"{api_base.rstrip('/')}/admin/accounts/{aid}",
                headers=headers,
                json=payload,
                timeout=15,
            )
            if pr.status_code == 409:
                skipped_busy += 1
            elif pr.status_code >= 400:
                errors += 1
            else:
                updated += 1
        except Exception:
            errors += 1
    return {
        "total": len(accounts),
        "updated": updated,
        "unchanged": unchanged,
        "skipped_busy": skipped_busy,
        "errors": errors,
        "proxies_used": len(urls),
    }


def main():
    ap = argparse.ArgumentParser(description="Multi-VPN Proxy worker")
    ap.add_argument("--serve", help="Bind host:port for HTTP CONNECT proxy")
    ap.add_argument("--pidfile", default="")
    ap.add_argument("--drop-user", default="")
    args = ap.parse_args()
    if args.drop_user and os.geteuid() == 0:
        pw = pwd.getpwnam(args.drop_user)
        os.initgroups(pw.pw_name, pw.pw_gid)
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
    if args.serve:
        serve_proxy(args.serve, pidfile=args.pidfile)


if __name__ == "__main__":
    main()
