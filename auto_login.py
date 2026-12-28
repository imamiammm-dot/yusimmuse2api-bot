#!/usr/bin/env python3
"""Auto-login ke muse.ai menggunakan email & OTP otomatis dari mail.xzm.web.id.

Menggunakan Chromium headless via CDP (cdp.py) untuk:
1. Membuka https://muse.ai/ di profile sementara yang terisolasi.
2. Memasukkan alamat email dan menekan tombol Lanjut/Continue.
3. Melakukan polling inbox di mail.xzm.web.id untuk mengambil kode OTP terbaru.
4. Mengisi kode OTP (mendukung input tunggal maupun multi-kotak).
5. Menunggu cookie sesi (hatch_sess, hatch_vml, __Host-hatch_one_tap) terbentuk.
6. Mengimpor cookie tersebut ke server muse2api (/admin/accounts).
"""
from __future__ import annotations

import argparse
import html as html_lib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Callable
from urllib.parse import quote

import requests

from cdp import CDP
from config import CFG
from proxy import HTTPProxyRelay, normalize_server, split_proxy_url

DEFAULT_TEMPMAIL_BASE = os.environ.get("TEMPMAIL_BASE_URL", "https://mail.xzm.web.id").rstrip("/")

OTP_PATTERNS = [
    re.compile(
        r"(?:use code|otp|one[\s-]?time password|verification code|confirmation code|"
        r"security code|login code|kode otp|kode verifikasi|kode konfirmasi)"
        r"[^\d]{0,50}(\d{4,8})",
        re.IGNORECASE,
    ),
    re.compile(r"(?:is|:)\s*(\d{4,8})(?:\s|\.|$)", re.IGNORECASE),
    re.compile(r"(?<!\d)(\d{6})(?!\d)"),
]


class AutoLoginError(RuntimeError):
    """Error terstruktur untuk proses auto-login."""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _strip_html(raw: str) -> str:
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw or "", flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract_otp(subject: str, body: str) -> str | None:
    """Ekstrak kode OTP 4-8 digit dari subjek atau isi email."""
    combined = f"{subject or ''} {_strip_html(body)}"
    for pat in OTP_PATTERNS:
        m = pat.search(combined)
        if m:
            return m.group(1)
    return None


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    try:
        s = str(val).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


_INBOX_ADDRESS_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]{1,64}@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+)$")


def validate_inbox_address(address: str) -> str:
    """Validasi alamat inbox: format email + domain xzm.web.id saja.

    Agar fitur inbox tidak jadi proxy inbox sembarang, domain di luar
    xzm.web.id (dan subdomainnya) ditolak dengan ValueError.
    """
    addr = (address or "").strip()
    m = _INBOX_ADDRESS_RE.match(addr)
    if not m:
        raise ValueError("Alamat email tidak valid. Contoh: nama@xzm.web.id")
    domain = m.group(1).lower()
    if domain != "xzm.web.id" and not domain.endswith(".xzm.web.id"):
        raise ValueError("Inbox hanya bisa dicek untuk alamat @xzm.web.id.")
    local = addr.rsplit("@", 1)[0]
    return f"{local}@{domain}"


def _strip_html_tags(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def normalize_inbox_message(raw) -> dict:
    """Normalisasi satu pesan mail.xzm.web.id ke bentuk tetap."""
    if not isinstance(raw, dict):
        raw = {"body": str(raw)}
    sender = (raw.get("from") or raw.get("sender")
              or raw.get("from_address") or raw.get("fromAddress") or "")
    if isinstance(sender, dict):
        name = str(sender.get("name") or "").strip()
        addr = str(sender.get("address") or sender.get("email") or "").strip()
        sender = f"{name} <{addr}>" if name and addr else (addr or name)
    body = (raw.get("body") or raw.get("text") or raw.get("plain")
            or raw.get("textBody") or raw.get("text_body") or "")
    if not body:
        html_body = raw.get("html") or raw.get("htmlBody") or raw.get("html_body") or ""
        body = _strip_html_tags(str(html_body)) if html_body else ""
    elif re.search(r"<[a-zA-Z][^>]*>", str(body)):
        body = _strip_html_tags(str(body))
    received = (raw.get("received_at") or raw.get("receivedAt")
                or raw.get("date") or raw.get("timestamp")
                or raw.get("created_at") or raw.get("createdAt") or "")
    return {
        "id": str(raw.get("id") or raw.get("message_id")
                  or raw.get("messageId") or ""),
        "from": str(sender),
        "subject": str(raw.get("subject") or raw.get("title") or ""),
        "body": str(body)[:20000],
        "received_at": received,
    }


def inbox_sort_key(msg: dict) -> float:
    """Kunci urut terbaru-dulu dari received_at (epoch atau ISO)."""
    val = msg.get("received_at")
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    text = str(val or "").strip()
    if not text:
        return 0.0
    try:
        num = float(text)
        return num / 1000.0 if num > 1e12 else num
    except ValueError:
        pass
    ts = _parse_iso_ts(text)
    return ts if ts is not None else 0.0


class TempMailClient:
    """Klien API untuk mail.xzm.web.id."""

    def __init__(self, base_url: str = DEFAULT_TEMPMAIL_BASE):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session_id: str | None = None

    def ensure_session(self) -> str:
        if self.session_id:
            return self.session_id
        r = self.session.get(f"{self.base_url}/api/session", timeout=15)
        r.raise_for_status()
        data = r.json()
        sid = data.get("sessionId")
        if not sid:
            raise AutoLoginError("Gagal mendapatkan sessionId dari mail.xzm.web.id")
        self.session_id = sid
        self.session.headers["x-session-id"] = sid
        return sid

    def create_inbox(self, local_part: str = "", domain: str = "") -> dict:
        self.ensure_session()
        if not domain:
            cfg = self.session.get(f"{self.base_url}/api/config", timeout=15).json()
            domain = cfg.get("mailDomain") or "xzm.web.id"
        payload = {"domain": domain}
        if local_part:
            payload["localPart"] = local_part.strip()
        r = self.session.post(f"{self.base_url}/api/inboxes", json=payload, timeout=15)
        r.raise_for_status()
        return r.json()

    def get_messages(self, address: str) -> list[dict]:
        self.ensure_session()
        url = f"{self.base_url}/api/inboxes/{quote(address, safe='')}/messages"
        r = self.session.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else []

    def get_inbox(self, address: str, limit: int = 100) -> list[dict]:
        """Ambil inbox ternormalisasi, urut terbaru dulu.

        Alamat divalidasi dulu (hanya @xzm.web.id / subdomainnya).
        """
        addr = validate_inbox_address(address)
        messages = [normalize_inbox_message(m)
                    for m in (self.get_messages(addr) or [])]
        messages.sort(key=inbox_sort_key, reverse=True)
        return messages[:limit]

    def snapshot_seen(self, address: str) -> set[str]:
        """Ambil semua ID pesan yang sudah ada sebelum login dimulai."""
        seen: set[str] = set()
        try:
            for m in self.get_messages(address):
                mid = str(m.get("id") or f"{m.get('received_at')}|{m.get('subject')}")
                seen.add(mid)
        except Exception:
            pass
        return seen

    def poll_otp(
        self,
        address: str,
        timeout: int = 180,
        seen: set[str] | None = None,
        progress_cb: Callable[[str], None] | None = None,
    ) -> str:
        """Polling inbox hingga menemukan kode OTP dari email baru."""
        seen = set(seen) if seen is not None else self.snapshot_seen(address)

        deadline = time.time() + timeout
        last_notify = 0.0
        while time.time() < deadline:
            try:
                msgs = self.get_messages(address)
            except Exception as exc:
                self.session_id = None
                if progress_cb and time.time() - last_notify > 15:
                    progress_cb(f"Menunggu mail.xzm.web.id ({exc})...")
                    last_notify = time.time()
                time.sleep(3)
                continue

            for m in msgs:
                mid = str(m.get("id") or f"{m.get('received_at')}|{m.get('subject')}")
                if mid in seen:
                    continue
                seen.add(mid)
                subj = m.get("subject") or ""
                body = m.get("body") or ""
                otp = extract_otp(subj, body)
                if otp:
                    return otp
            if progress_cb and time.time() - last_notify > 15:
                sisa = max(0, int(deadline - time.time()))
                progress_cb(f"Menunggu email OTP di {address} (sisa {sisa}s)...")
                last_notify = time.time()
            time.sleep(3)
        raise AutoLoginError(f"Timeout ({timeout}s) menunggu kode OTP di {address}")


def _set_input_value_js(cdp: CDP, selector_js: str, value: str) -> bool:
    """Isi input React-controlled dengan nativeInputValueSetter."""
    val_json = json.dumps(value)
    return bool(cdp.js(f"""(() => {{
        const el = {selector_js};
        if (!el) return false;
        el.focus();
        const proto = el instanceof HTMLInputElement ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        if (setter) setter.call(el, {val_json});
        else el.value = {val_json};
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        return true;
    }})()"""))


def _check_captcha(cdp: CDP) -> str | None:
    """Deteksi apakah ada CAPTCHA / anti-bot challenge di halaman."""
    hit = cdp.js("""(() => {
        const text = (document.body?.innerText || '').toLowerCase();
        if (/verify you are human|i am not a robot|captcha|cloudflare turnstile|security check/.test(text)) {
            return 'Halaman menampilkan tantangan CAPTCHA / verifikasi manusia.';
        }
        const iframes = [...document.querySelectorAll('iframe')].map(f => f.src || '');
        if (iframes.some(s => /recaptcha|hcaptcha|turnstile|arkoselabs/i.test(s))) {
            return 'Halaman memuat widget CAPTCHA eksternal.';
        }
        return '';
    })()""")
    return hit or None


def _get_muse_cookies(cdp: CDP) -> tuple[dict[str, str], dict[str, int]]:
    res = cdp.send("Network.getAllCookies")
    cookies_list = (res.get("result") or {}).get("cookies") or []
    cookies: dict[str, str] = {}
    expires: dict[str, int] = {}
    for c in cookies_list:
        dom = (c.get("domain") or "").lstrip(".").lower()
        if "muse.ai" not in dom:
            continue
        name = c.get("name") or ""
        val = c.get("value") or ""
        if name and val:
            cookies[name] = val
            exp = c.get("expires")
            if isinstance(exp, (int, float)) and exp > time.time():
                expires[name] = int(exp)
    return cookies, expires


def parse_proxy_string(raw: str) -> dict | None:
    """Parse string proxy (http/socks5 URL atau host:port[:user:pass]) ke dict proxy muse2api."""
    s = (raw or "").strip()
    if not s:
        return None
    if "://" not in s:
        parts = s.split(":")
        if len(parts) == 4:
            host, port, user, pwd = parts
            return split_proxy_url({"server": f"http://{host}:{port}", "username": user, "password": pwd})
        if len(parts) == 2 and parts[1].isdigit():
            return split_proxy_url({"server": f"http://{s}"})
        s = "http://" + s
    return split_proxy_url({"server": s})


def get_default_proxy() -> dict | None:
    raw = os.environ.get("MUSE2API_DEFAULT_PROXY", "").strip()
    if not raw:
        return None
    try:
        return parse_proxy_string(raw)
    except Exception:
        return None


def import_cookies_to_muse2api(
    cookies: dict[str, str],
    expires: dict[str, int],
    label: str,
    api_base: str | None = None,
    api_key: str | None = None,
    proxy: dict | None = None,
    owner_id: int | None = None,
) -> dict:
    base = (api_base or f"http://127.0.0.1:{CFG.port}").rstrip("/")
    key = api_key if api_key is not None else CFG.api_key
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload: dict = {
        "label": label,
        "cookies": cookies,
        "expires": expires,
    }
    if proxy:
        payload["proxy"] = proxy
    if owner_id is not None:
        payload["owner_id"] = int(owner_id)
    r = requests.post(f"{base}/admin/accounts", json=payload, headers=headers, timeout=20)
    if r.status_code >= 400:
        raise AutoLoginError(f"Gagal import akun ke muse2api ({r.status_code}): {r.text[:300]}")
    return r.json()


def auto_login_muse(
    email: str,
    label: str | None = None,
    otp_timeout: int = 180,
    tempmail_base: str = DEFAULT_TEMPMAIL_BASE,
    api_base: str | None = None,
    api_key: str | None = None,
    import_to_server: bool = True,
    proxy: dict | None = None,
    progress_cb: Callable[[str], None] | None = None,
    owner_id: int | None = None,
) -> dict:
    """Jalankan login otomatis ke muse.ai dengan email & OTP dari mail.xzm.web.id."""
    email = (email or "").strip()
    if "@" not in email:
        raise AutoLoginError("Alamat email tidak valid.")
    label = (label or email.split("@")[0]).strip()
    proxy_cfg = proxy if proxy is not None else get_default_proxy()

    def notify(msg: str):
        if progress_cb:
            progress_cb(msg)

    notify(f"Memulai browser headless untuk login {email}...")
    mail = TempMailClient(tempmail_base)
    mail.ensure_session()

    tmp_profile = tempfile.mkdtemp(prefix="muse_autologin_")
    cdp_port = _find_free_port()
    relay: HTTPProxyRelay | None = None
    chrome_args = [
        CFG.chromium,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--mute-audio",
        "--window-size=1280,900",
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={tmp_profile}",
    ]
    if proxy_cfg:
        relay = HTTPProxyRelay(proxy_cfg)
        relay.start()
        chrome_args.append(f"--proxy-server={relay.browser_proxy_server}")
    chrome_args.append("about:blank")
    proc = subprocess.Popen(
        chrome_args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cdp: CDP | None = None
    try:
        ws_url = None
        for _ in range(40):
            try:
                tabs = requests.get(f"http://127.0.0.1:{cdp_port}/json", timeout=1).json()
                if tabs and tabs[0].get("webSocketDebuggerUrl"):
                    ws_url = tabs[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.3)
        if not ws_url:
            raise AutoLoginError("Chromium CDP gagal dimulai.")

        cdp = CDP(ws_url, timeout=30.0)
        cdp.send("Page.enable")
        cdp.send("Network.enable")

        notify("Membuka halaman https://muse.ai/ ...")
        cdp.send("Page.navigate", {"url": "https://muse.ai/"})
        # Tunggu hingga document.readyState === 'complete' & input email siap (maks 20 detik untuk VPN)
        for _ in range(20):
            time.sleep(1)
            ready_in = cdp.js("""(() => {
                if (document.readyState !== 'complete') return false;
                return !![...document.querySelectorAll('input')].find(el =>
                    el.offsetParent !== null &&
                    (/email|ponsel|phone|nomor|number/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')) || el.type === 'email' || el.type === 'text')
                );
            })()""")
            if ready_in:
                break
            # Jika hanya ada tombol Login/Sign in di halaman awal, klik dulu
            cdp.js("""(() => {
                if (document.readyState !== 'complete') return;
                const btn = [...document.querySelectorAll('button, a')].find(el =>
                    el.offsetParent !== null && /^(log ?in|sign ?in|masuk|get started|mulai)$/i.test((el.innerText || '').trim())
                );
                if (btn) btn.click();
            })()""")
        # Beri jeda agar React hydration selesai dan tidak mereset isi input
        time.sleep(2.0)

        cap = _check_captcha(cdp)
        if cap:
            raise AutoLoginError(cap)

        seen_before = mail.snapshot_seen(email)
        for _try in range(2):
            rect = cdp.js("""(() => {
                const el = [...document.querySelectorAll('input')].find(el =>
                    el.offsetParent !== null &&
                    (/email|ponsel|phone|nomor|number/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')) || el.type === 'email' || el.type === 'text')
                );
                if (!el) return null;
                el.scrollIntoView({ block: 'center' });
                const r = el.getBoundingClientRect();
                return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
            })()""")
            if not rect:
                raise AutoLoginError("Kolom input email tidak ditemukan di halaman muse.ai.")
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": rect["x"], "y": rect["y"], "button": "left", "clickCount": 1})
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": rect["x"], "y": rect["y"], "button": "left", "clickCount": 1})
            time.sleep(0.3)
            for ch in email:
                cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "text": ch})
                cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "text": ch})
                time.sleep(0.02)
            time.sleep(0.5)
            typed_val = cdp.js("""(() => {
                const el = [...document.querySelectorAll('input')].find(el =>
                    el.offsetParent !== null &&
                    (/email|ponsel|phone|nomor|number/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')) || el.type === 'email' || el.type === 'text')
                );
                return el ? (el.value || '') : '';
            })()""")
            if (typed_val or "").strip().lower() == email.lower():
                break
            time.sleep(1.5)

        # Tunggu sebentar hingga tombol Lanjut aktif (disabled=false)
        for _ in range(10):
            ready = cdp.js("""(() => {
                const inp = [...document.querySelectorAll('input')].find(el =>
                    el.offsetParent !== null &&
                    (/email|ponsel|phone|nomor/i.test(el.placeholder || '') || el.type === 'email' || el.type === 'text')
                );
                const form = inp ? inp.closest('form') : null;
                const scope = form || document;
                const b = [...scope.querySelectorAll('button')].find(el =>
                    el.offsetParent !== null && /lanjut|continue|next|kirim|send|submit/i.test((el.innerText || '').trim())
                );
                return !!(b && !b.disabled);
            })()""")
            if ready:
                break
            time.sleep(0.3)

        time.sleep(0.5)
        btn_info = cdp.js("""(() => {
            const inp = [...document.querySelectorAll('input')].find(el =>
                el.offsetParent !== null &&
                (/email|ponsel|phone|nomor|number/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')) || el.type === 'email' || el.type === 'text')
            );
            const form = inp ? inp.closest('form') : null;
            const scope = form || document;
            const btns = [...scope.querySelectorAll('button')].filter(el => el.offsetParent !== null && !el.disabled);
            const btn =
                btns.find(el => /^(lanjut|continue|next|kirim|send|submit)$/i.test((el.innerText || '').trim())) ||
                btns.find(el => /lanjut|continue|next|kirim|send|submit/i.test((el.innerText || '').trim())) ||
                (form ? btns[0] : null);
            if (!btn) return '';
            btn.scrollIntoView({ block: 'center' });
            const r = btn.getBoundingClientRect();
            return JSON.stringify({ t: (btn.innerText || '').trim(), x: r.left + r.width / 2, y: r.top + r.height / 2 });
        })()""")
        clicked = ""
        if btn_info:
            bi = json.loads(btn_info)
            clicked = bi.get("t") or "Lanjut"
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": bi["x"], "y": bi["y"], "button": "left", "clickCount": 1})
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": bi["x"], "y": bi["y"], "button": "left", "clickCount": 1})
        else:
            # Fallback tekan Enter
            cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
            cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})

        notify(f"Email dikirim ({clicked or 'Enter'}). Memverifikasi halaman OTP...")
        moved = False
        for _ in range(15):
            time.sleep(1)
            cap = _check_captcha(cdp)
            if cap:
                raise AutoLoginError(cap)
            state = cdp.js("""(() => {
                const txt = (document.body?.innerText || '').toLowerCase();
                const hasOtpWord = /masukkan kode|enter.*code|we sent|sent.*code|kami mengirim|kode verifikasi|kode konfirmasi|kode login|verification code|confirmation code|check your email|periksa email|cek email|tanggal lahir|birthday|your name|nama anda/.test(txt);
                const hasEmailInput = [...document.querySelectorAll('input')].some(el =>
                    el.offsetParent !== null && /email|ponsel|phone|nomor|number/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || ''))
                );
                const otherInput = [...document.querySelectorAll('input')].some(el =>
                    el.offsetParent !== null &&
                    el.type !== 'hidden' &&
                    !/email|ponsel|phone|nomor|number/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || ''))
                );
                return (hasOtpWord || !hasEmailInput || otherInput) ? 'moved' : '';
            })()""")
            if state == "moved":
                moved = True
                break
        if not moved:
            snippet = cdp.js("(document.body?.innerText || '').slice(0, 300)") or ""
            raise AutoLoginError(
                "muse.ai tidak berpindah ke halaman OTP setelah klik Lanjut (kemungkinan IP VPN dibatasi/rate-limit oleh Meta). "
                f"Teks halaman: {snippet.strip()[:200]}"
            )

        notify("Halaman OTP terbuka. Menunggu email di mail.xzm.web.id...")

        # Polling OTP dari mail.xzm.web.id
        otp = mail.poll_otp(email, timeout=otp_timeout, seen=seen_before, progress_cb=notify)
        notify(f"OTP ditemukan: {otp}. Menunggu kolom OTP & mengisi kode...")

        # Tunggu kolom OTP muncul (maks 15 detik)
        otp_ready = False
        for _ in range(15):
            otp_ready = bool(cdp.js(f"""(() => {{
                const emailVal = {json.dumps(email.lower())};
                const inputs = [...document.querySelectorAll('input')].filter(el =>
                    el.offsetParent !== null &&
                    el.type !== 'hidden' &&
                    !/email|ponsel|phone|nomor/i.test(el.placeholder || '') &&
                    (el.value || '').trim().toLowerCase() !== emailVal
                );
                return inputs.length > 0;
            }})()"""))
            if otp_ready:
                break
            time.sleep(1)

        if not otp_ready:
            snippet = cdp.js("(document.body?.innerText || '').slice(0, 300)") or ""
            raise AutoLoginError(f"Kolom OTP tidak muncul di halaman muse.ai. Teks: {snippet.strip()}")

        # Fokus ke input OTP pertama dengan klik mouse CDP asli
        otp_rect = cdp.js(f"""(() => {{
            const emailVal = {json.dumps(email.lower())};
            const inputs = [...document.querySelectorAll('input')].filter(el =>
                el.offsetParent !== null &&
                el.type !== 'hidden' &&
                !/email|ponsel|phone|nomor/i.test(el.placeholder || '') &&
                (el.value || '').trim().toLowerCase() !== emailVal
            );
            if (!inputs.length) return null;
            const target =
                inputs.find(i => i.autocomplete === 'one-time-code') ||
                inputs.find(i => i.inputMode === 'numeric') ||
                inputs.find(i => i.maxLength === 1) ||
                inputs.find(i => !i.value) ||
                inputs[0];
            target.scrollIntoView({{ block: 'center' }});
            const r = target.getBoundingClientRect();
            return {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }};
        }})()""")
        if not otp_rect:
            raise AutoLoginError("Gagal memfokuskan kolom OTP di halaman muse.ai.")

        cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": otp_rect["x"], "y": otp_rect["y"], "button": "left", "clickCount": 1})
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": otp_rect["x"], "y": otp_rect["y"], "button": "left", "clickCount": 1})
        time.sleep(0.25)
        # Ketik OTP digit demi digit lewat CDP keyDown/keyUp agar kompatibel dengan React & multi-box OTP
        for ch in otp:
            cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "text": ch})
            cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "text": ch})
            time.sleep(0.06)

        # Fallback: jika masih kosong (bukan multi-box), isi via nativeInputValueSetter
        cdp.js(f"""(() => {{
            const otp = {json.dumps(otp)};
            const emailVal = {json.dumps(email.lower())};
            const inputs = [...document.querySelectorAll('input')].filter(el =>
                el.offsetParent !== null &&
                el.type !== 'hidden' &&
                !/email|ponsel|phone|nomor/i.test(el.placeholder || '') &&
                (el.value || '').trim().toLowerCase() !== emailVal
            );
            if (!inputs.length) return;
            const joined = inputs.map(i => i.value || '').join('');
            if (joined.includes(otp)) return;
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
            const setVal = (el, v) => {{
                el.focus();
                if (setter) setter.call(el, v);
                else el.value = v;
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};
            const singleBoxes = inputs.filter(i => i.maxLength === 1);
            if (singleBoxes.length >= otp.length) {{
                for (let k = 0; k < otp.length; k++) setVal(singleBoxes[k], otp[k]);
            }} else {{
                setVal(inputs[0], otp);
            }}
        }})()""")

        time.sleep(1)
        verify_info = cdp.js("""(() => {
            const btns = [...document.querySelectorAll('button, [role="button"]')].filter(el =>
                el.offsetParent !== null && !el.disabled && el.getAttribute('aria-disabled') !== 'true'
            );
            const btn =
                btns.find(el => /^(berikutnya|next|verify|verifikasi|lanjut|continue|confirm|konfirmasi|submit|masuk|log ?in)$/i.test((el.innerText || '').trim())) ||
                btns.find(el => /berikutnya|next|verify|verifikasi|lanjut|continue|confirm|konfirmasi|submit|masuk|log ?in/i.test((el.innerText || '').trim()));
            if (!btn) return '';
            btn.scrollIntoView({ block: 'center' });
            const r = btn.getBoundingClientRect();
            return JSON.stringify({ t: (btn.innerText || '').trim(), x: r.left + r.width / 2, y: r.top + r.height / 2 });
        })()""")
        if verify_info:
            vi = json.loads(verify_info)
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": vi["x"], "y": vi["y"], "button": "left", "clickCount": 1})
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": vi["x"], "y": vi["y"], "button": "left", "clickCount": 1})
        else:
            cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})
            cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13})

        notify("Menunggu cookie sesi muse.ai terbentuk...")
        cookies: dict[str, str] = {}
        expires: dict[str, int] = {}
        cookie_deadline = time.time() + 60
        did_birthday = False
        did_name = False
        while time.time() < cookie_deadline:
            cookies, expires = _get_muse_cookies(cdp)
            if "hatch_sess" in cookies:
                break
            # Tangani layar onboarding akun baru (Tanggal lahir / Nama)
            if not did_birthday:
                bday_res = cdp.js("""(() => {
                    const txt = (document.body?.innerText || '').toLowerCase();
                    if (!/tanggal lahir|birthday|date of birth|ulang tahun/.test(txt)) return '';
                    const selects = [...document.querySelectorAll('select')].filter(s => s.offsetParent !== null);
                    if (selects.length >= 3) {
                        const pick = (sel, target) => {
                            const opt = [...sel.options].find(o => o.value === target || (o.textContent||'').trim() === target);
                            if (opt) sel.value = opt.value;
                            else if (sel.options.length > 2) sel.selectedIndex = Math.min(15, sel.options.length - 1);
                            sel.dispatchEvent(new Event('change', { bubbles: true }));
                        };
                        pick(selects[0], '15');
                        pick(selects[1], '5');
                        pick(selects[2], '1996');
                        return 'selects';
                    }
                    // Custom dropdowns / buttons (Hari / Bulan / Tahun)
                    const opts = [...document.querySelectorAll('[role="option"], li, button')];
                    const clickText = (pat) => {
                        const el = opts.find(e => pat.test((e.innerText || '').trim()));
                        if (el) { el.click(); return true; }
                        return false;
                    };
                    const c1 = clickText(/^15$/);
                    const c2 = clickText(/^(mei|may)$/i);
                    const c3 = clickText(/^1996$/);
                    return (c1 || c2 || c3) ? 'custom' : 'detected';
                })()""")
                if bday_res:
                    did_birthday = True
                    notify("Mengisi tanggal lahir akun baru...")
                    time.sleep(0.8)
                    cdp.js("""(() => {
                        const btn = [...document.querySelectorAll('button')].find(el =>
                            el.offsetParent !== null && !el.disabled &&
                            /lanjut|continue|next|selesai|done|submit/i.test((el.innerText || '').trim())
                        );
                        if (btn) btn.click();
                    })()""")
                    time.sleep(2)
                    continue
            if not did_name:
                name_res = cdp.js(f"""(() => {{
                    const txt = (document.body?.innerText || '').toLowerCase();
                    if (!/nama|your name|what should we call you/.test(txt)) return '';
                    const inp = [...document.querySelectorAll('input')].find(el =>
                        el.offsetParent !== null && el.type !== 'hidden'
                    );
                    if (!inp) return '';
                    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
                    const val = {json.dumps(label[:20] or 'User')};
                    inp.focus();
                    if (setter) setter.call(inp, val);
                    else inp.value = val;
                    inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    return 'filled';
                }})()""")
                if name_res:
                    did_name = True
                    notify("Mengisi nama profil akun baru...")
                    time.sleep(0.8)
                    cdp.js("""(() => {
                        const btn = [...document.querySelectorAll('button')].find(el =>
                            el.offsetParent !== null && !el.disabled &&
                            /lanjut|continue|next|selesai|done|submit/i.test((el.innerText || '').trim())
                        );
                        if (btn) btn.click();
                    })()""")
                    time.sleep(2)
                    continue
            time.sleep(1.5)

        if "hatch_sess" not in cookies:
            snippet = cdp.js("(document.body?.innerText || '').slice(0, 400)") or ""
            raise AutoLoginError(f"Login belum menghasilkan cookie hatch_sess. Teks halaman: {snippet.strip()}")

        result = {
            "ok": True,
            "email": email,
            "label": label,
            "cookie_count": len(cookies),
            "has_one_tap": "__Host-hatch_one_tap" in cookies,
        }
        if import_to_server:
            notify("Mengimpor cookie ke server muse2api...")
            imported = import_cookies_to_muse2api(
                cookies, expires, label=label, api_base=api_base, api_key=api_key,
                proxy=proxy_cfg, owner_id=owner_id,
            )
            result["account"] = imported
        else:
            result["cookies"] = cookies
            result["expires"] = expires
        return result
    finally:
        if cdp:
            cdp.close()
        if relay:
            try:
                relay.close()
            except Exception:
                pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp_profile, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="Auto-login muse.ai dengan OTP dari mail.xzm.web.id")
    ap.add_argument("--email", required=True, help="Alamat email (mis. user@xzm.web.id)")
    ap.add_argument("--label", default="", help="Label akun di muse2api")
    ap.add_argument("--timeout", type=int, default=180, help="Timeout polling OTP (detik)")
    ap.add_argument("--no-import", action="store_true", help="Jangan kirim cookie ke server muse2api")
    args = ap.parse_args()

    res = auto_login_muse(
        email=args.email,
        label=args.label or None,
        otp_timeout=args.timeout,
        import_to_server=not args.no_import,
        progress_cb=lambda m: print(f"[*] {m}", flush=True),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
