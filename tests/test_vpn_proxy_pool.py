"""Unit test untuk vpn_proxy_pool & scripts/mvpn_ctl.py (tanpa butuh root/network luar)."""
import http.server
import os
import socketserver
import sys
import threading
from unittest.mock import patch

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import mvpn_ctl  # noqa: E402
from proxy import HTTPProxyRelay  # noqa: E402
import vpn_ovpn  # noqa: E402
import vpn_proxy_pool  # noqa: E402


class _OriginHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"hello-via-mvpn-proxy"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_http_and_connect_proxy_and_relay():
    origin = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _OriginHandler)
    origin_port = origin.server_address[1]
    t_orig = threading.Thread(target=origin.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t_orig.start()

    px = vpn_proxy_pool._MultiVPNProxyServer(("127.0.0.1", 0), vpn_proxy_pool._MultiVPNProxyHandler)
    px_port = px.server_address[1]
    t_px = threading.Thread(target=px.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    t_px.start()

    relay = HTTPProxyRelay({"server": f"http://127.0.0.1:{px_port}"})
    try:
        r1 = requests.get(
            f"http://127.0.0.1:{origin_port}/test",
            proxies={"http": f"http://127.0.0.1:{px_port}"},
            timeout=5,
        )
        assert r1.status_code == 200 and r1.text == "hello-via-mvpn-proxy", r1.text

        # Uji juga lewat HTTPProxyRelay (jalur yang dipakai Chromium)
        r2 = requests.get(
            f"http://127.0.0.1:{origin_port}/relay",
            proxies={"http": relay.url},
            timeout=5,
        )
        assert r2.status_code == 200 and r2.text == "hello-via-mvpn-proxy", r2.text
    finally:
        relay.close()
        px.shutdown()
        px.server_close()
        origin.shutdown()
        origin.server_close()
    print("PASS: HTTP & HTTPProxyRelay tunnel via vpn_proxy_pool")


def test_sanitize_and_profile_selection():
    sample = (
        "client\ndev tun\nscript-security 2\n"
        "up /etc/openvpn/update-resolv-conf\ndown /etc/openvpn/update-resolv-conf\n"
        "auth-user-pass /old/auth.txt\n"
    )
    clean = vpn_proxy_pool.sanitize_ovpn_text(sample, "/data/auth.txt")
    assert "update-resolv-conf" not in clean
    assert "script-security" not in clean
    assert "auth-user-pass /data/auth.txt" in clean

    orig_list = vpn_ovpn.list_profiles
    vpn_ovpn.list_profiles = lambda: [
        "ca-943.protonvpn.udp.ovpn",
        "us-az-163.protonvpn.udp.ovpn",
        "us-ca-503.protonvpn.udp.ovpn",
        "us-ca-607.protonvpn.udp.ovpn",
        "us-fl-220.protonvpn.udp.ovpn",
    ]
    try:
        picked = vpn_proxy_pool.choose_diverse_profiles(3, exclude={"us-az-163.protonvpn.udp.ovpn"})
        assert picked == [
            "us-ca-503.protonvpn.udp.ovpn",
            "us-fl-220.protonvpn.udp.ovpn",
            "ca-943.protonvpn.udp.ovpn",
        ], picked
    finally:
        vpn_ovpn.list_profiles = orig_list
    print("PASS: sanitize_ovpn_text & diverse region selection")


def test_assign_proxies_round_robin():
    patches = []

    def fake_get(url, headers=None, timeout=15):
        return type("R", (), {
            "status_code": 200,
            "raise_for_status": lambda s: None,
            "json": lambda s: {
                "accounts": [
                    {"id": "a1", "enabled": True, "proxy": {}},
                    {"id": "a2", "enabled": True, "proxy": {}},
                    {"id": "a3", "enabled": False, "proxy": {}},
                    {"id": "a4", "enabled": True, "proxy": {"server": "http://10.201.1.2:18700"}},
                ]
            },
        })()

    def fake_patch(url, headers=None, json=None, timeout=15):
        patches.append((url.rsplit("/", 1)[-1], json))
        return type("R", (), {"status_code": 200})()

    with patch("requests.get", side_effect=fake_get), patch("requests.patch", side_effect=fake_patch):
        res = vpn_proxy_pool.assign_proxies_to_accounts(
            "http://127.0.0.1:18610", {},
            proxy_urls=["http://10.201.1.2:18700", "http://10.201.2.2:18700"],
        )
    assert res["updated"] == 3 and res["errors"] == 0, res
    assert patches[0] == ("a1", {"proxy": {"server": "http://10.201.1.2:18700", "username": ""}})
    assert patches[1] == ("a2", {"proxy": {"server": "http://10.201.2.2:18700", "username": ""}})
    assert patches[2] == ("a4", {"proxy": {"server": "http://10.201.2.2:18700", "username": ""}})
    print("PASS: assign_proxies_to_accounts round-robin")


def test_mvpn_profile_validation():
    assert mvpn_ctl.PROFILE_RE.match("us-ca-503.protonvpn.udp.ovpn")
    assert not mvpn_ctl.PROFILE_RE.match("../etc/passwd")
    assert not mvpn_ctl.PROFILE_RE.match("evil;rm.ovpn")
    sample_route = (
        "0.0.0.0/1 via 10.96.0.1 dev tun0\n"
        "default via 192.168.100.1 dev wlx6070723343cc proto dhcp src 192.168.100.238 metric 600\n"
        "default via 192.168.100.1 dev wlp2s0 proto dhcp src 192.168.100.28 metric 601\n"
    )
    orig_run = mvpn_ctl._run
    mvpn_ctl._run = lambda cmd, **kw: type("P", (), {"returncode": 0, "stdout": sample_route})()
    try:
        assert mvpn_ctl._host_wan_route() == ("192.168.100.1", "wlx6070723343cc")
    finally:
        mvpn_ctl._run = orig_run

    # Uji fallback kandidat saat profil pertama gagal
    orig_down, orig_start = mvpn_ctl.cmd_down, mvpn_ctl._start_slot
    mvpn_ctl.cmd_down = lambda: {"ok": True, "slots": []}
    def fake_start(slot, prof):
        if prof == "bad.ovpn":
            raise RuntimeError("timeout")
        return {"slot": slot, "profile": prof, "vpn_up": True, "proxy_up": True}
    mvpn_ctl._start_slot = fake_start
    try:
        up_res = mvpn_ctl.cmd_up(["--target", "2", "a.ovpn", "bad.ovpn", "c.ovpn", "d.ovpn"])
        assert [s["profile"] for s in up_res["slots"]] == ["a.ovpn", "c.ovpn"], up_res
        assert [s["slot"] for s in up_res["slots"]] == [1, 2], up_res
    finally:
        mvpn_ctl.cmd_down, mvpn_ctl._start_slot = orig_down, orig_start
    print("PASS: mvpn_ctl profile, host wan route & fallback target")


if __name__ == "__main__":
    test_http_and_connect_proxy_and_relay()
    test_sanitize_and_profile_selection()
    test_assign_proxies_round_robin()
    test_mvpn_profile_validation()
    print("ALL PASS")
