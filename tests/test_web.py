import ipaddress
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from spotilike.auth import Pairing, Sessions
from spotilike.config import Store
from spotilike.spotify import Spotify, SpotifyError
from spotilike.web import WebUI, client_allowed, host_allowed

from test_controller import FakeSpotify, FakeWifi  # noqa: E402

H = {"X-SpotiLike": "1"}


class FakeSpotifyForWeb(FakeSpotify):
    pending = None
    redirect_uri = None

    def start_login(self, redirect_uri=None):
        self.pending = object()
        self.redirect_uri = redirect_uri
        return "https://accounts.spotify.com/authorize?x=1"

    async def finish_login(self, url):
        if "state=good" not in url:
            raise SpotifyError("That address is from a <b>different</b> login attempt.")
        self.logged_in = True


class FakeController:
    def __init__(self):
        self.woken = 0

    def status(self):
        return {"button": {"connected": True, "port": "/dev/x"}, "spotify": {"connected": True, "can_control": True},
                "playback": None, "error": "", "rate_limited_for": 0}

    def update_led(self):
        pass

    def wake(self):
        self.woken += 1


class HostAndClientChecks(unittest.TestCase):
    def test_host_allowed(self):
        ok = ["spotilike.local", "spotilike.local:8080", "SPOTILIKE", "192.168.1.20", "192.168.1.20:80",
              "[fe80::1]:80", "10.42.0.1", "localhost:8080", "spotilike.local."]
        bad = ["evil.com", "spotilike.local.evil.com", "evil.com:80", "", "[bad"]
        for h in ok:
            self.assertTrue(host_allowed(h, "spotilike"), h)
        for h in bad:
            self.assertFalse(host_allowed(h, "spotilike"), h)

    def test_client_allowed(self):
        lan6 = [ipaddress.ip_network("2600:1700:1::/64")]
        for ip in ["127.0.0.1", "192.168.1.5", "10.42.0.12", "172.16.0.1", "fe80::1%wlan0", "fd00::5",
                   "::ffff:192.168.1.5", "100.100.1.1"]:
            self.assertTrue(client_allowed(ip, []), ip)
        self.assertTrue(client_allowed("2600:1700:1::42", lan6), "same-subnet global IPv6")
        for ip in ["8.8.8.8", "2600:1700:2::1", None, "nonsense"]:
            self.assertFalse(client_allowed(ip, lan6), ip)


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.store.settings.client_id = "ab" * 16
        self.pairing = Pairing()
        self.wifi = FakeWifi()
        self.spotify = FakeSpotifyForWeb()
        self.ui = WebUI(self.store, FakeController(), self.spotify, self.wifi, self.pairing, Sessions(self.store))
        self.ui.hostname = "spotilike"
        self.client = TestClient(TestServer(self.ui.app()))
        await self.client.start_server()
        self.other = TestClient(TestServer(self.ui.app()))
        await self.other.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.other.close()
        self.tmp.cleanup()

    async def pair(self, client):
        r = await client.post("/api/pair", headers=H)
        self.assertEqual(r.status, 200, await r.text())
        self.assertTrue(self.pairing.approve())
        r = await client.get("/api/pair")
        self.assertEqual((await r.json())["status"], "approved")

    async def test_index_has_security_headers(self):
        r = await self.client.get("/")
        self.assertEqual(r.status, 200)
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        r = await self.client.get("/api/status")
        self.assertEqual(r.status, 401)
        self.assertIn("Content-Security-Policy", r.headers)

    async def test_everything_needs_pairing(self):
        for method, path in [("GET", "/api/status"), ("POST", "/api/spotify/login"), ("POST", "/api/settings"),
                             ("POST", "/api/wifi/connect"), ("POST", "/api/wifi/setup"), ("GET", "/api/devices"),
                             ("POST", "/api/unpair")]:
            r = await self.client.request(method, path, headers=H, json={})
            self.assertEqual(r.status, 401, path)

    async def test_pairing_flow(self):
        r = await self.client.get("/api/state")
        self.assertFalse((await r.json())["paired"])
        r = await self.client.post("/api/pair", headers=H)
        self.assertEqual(r.status, 200)
        r = await self.other.post("/api/pair", headers=H)
        self.assertEqual(r.status, 409)
        r = await self.client.get("/api/pair")
        self.assertEqual((await r.json())["status"], "waiting")
        r = await self.other.get("/api/pair")
        self.assertEqual((await r.json())["status"], "expired")
        self.pairing.approve()
        r = await self.client.get("/api/pair")
        self.assertEqual((await r.json())["status"], "approved")
        cookie = r.cookies["spotilike_session"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        r = await self.client.get("/api/status")
        self.assertEqual(r.status, 200)
        body = await r.text()
        self.assertNotIn("token", body.lower().replace("tokens", ""))
        r = await self.other.get("/api/status")
        self.assertEqual(r.status, 401, "the other browser must not be paired")

    async def test_csrf_protection(self):
        await self.pair(self.client)
        r = await self.client.post("/api/settings", json={"brightness": 10})
        self.assertEqual(r.status, 403, "custom header required")
        r = await self.client.post("/api/settings", json={"brightness": 10},
                                   headers={**H, "Origin": "http://evil.com"})
        self.assertEqual(r.status, 403, "cross-origin refused")
        origin = f"http://{self.client.host}:{self.client.port}"
        r = await self.client.post("/api/settings", json={"brightness": 10}, headers={**H, "Origin": origin})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(self.store.settings.brightness, 10)

    async def test_dns_rebinding_blocked(self):
        r = await self.client.get("/api/state", headers={"Host": "evil.com"})
        self.assertEqual(r.status, 421)
        r = await self.client.get("/api/state", headers={"Host": "spotilike.local"})
        self.assertEqual(r.status, 200)

    async def test_captive_portal_redirect_in_hotspot_mode(self):
        self.wifi.state.hotspot = True
        r = await self.client.get("/generate_204", headers={"Host": "connectivitycheck.gstatic.com"},
                                  allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["Location"], "http://10.42.0.1/")

    async def test_settings_validation(self):
        await self.pair(self.client)
        r = await self.client.post("/api/settings", json={"client_id": "x"}, headers=H)
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/settings", json={"client_id": "ab" * 16, "brightness": 999}, headers=H)
        self.assertEqual(r.status, 200)
        self.assertEqual((self.store.settings.client_id, self.store.settings.brightness), ("ab" * 16, 255))

    async def test_button_settings(self):
        await self.pair(self.client)
        r = await self.client.post("/api/settings", json={"gestures": {"hold": "none"}, "tap_window_ms": 500}, headers=H)
        self.assertEqual(r.status, 200)
        s = self.store.settings
        self.assertEqual((s.gestures["hold"], s.gestures["press"], s.tap_window_ms), ("none", "like", 500))
        for bad in ({"gestures": {"hold": "explode"}}, {"gestures": {"quadruple": "like"}}, {"gestures": "like"},
                    {"hold_ms": 5000}, {"tap_window_ms": 0.5}, {"brightness": 40, "hold_ms": True}):
            r = await self.client.post("/api/settings", json=bad, headers=H)
            self.assertEqual(r.status, 400, bad)
        self.assertEqual(s.brightness, 80, "a rejected request changes nothing")
        status = await (await self.client.get("/api/status")).json()
        self.assertEqual(status["settings"]["tap_window_ms"], 500)

    async def test_wifi_validation(self):
        await self.pair(self.client)
        r = await self.client.post("/api/wifi/connect", json={"ssid": "home", "password": "short"}, headers=H)
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/wifi/connect", json={"ssid": "x" * 33, "password": ""}, headers=H)
        self.assertEqual(r.status, 400)

    async def test_status_shape(self):
        await self.pair(self.client)
        r = await self.client.get("/api/status")
        s = await r.json()
        self.assertEqual(s["wifi"]["hotspot_password"], self.store.settings.hotspot_password)
        self.assertIn("redirect_uri", s["settings"])

    async def test_unpair_and_revoke(self):
        await self.pair(self.client)
        await self.pair(self.other)
        r = await self.client.get("/api/devices")
        devices = (await r.json())["devices"]
        self.assertEqual(len(devices), 2)
        other_id = next(d["id"] for d in devices if not d["current"])
        r = await self.client.post("/api/devices/revoke", json={"id": other_id}, headers=H)
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.other.get("/api/status")).status, 401)
        r = await self.client.post("/api/unpair", headers=H)
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.client.get("/api/status")).status, 401)

    async def test_spotify_login_start(self):
        await self.pair(self.client)
        r = await self.client.post("/api/spotify/login", headers=H)
        self.assertTrue((await r.json())["url"].startswith("https://accounts.spotify.com/"))
        self.assertIsNone(self.spotify.redirect_uri, "paste login uses the loopback default")

    async def test_login_needs_a_client_id(self):
        await self.pair(self.client)
        self.store.settings.client_id = ""
        self.spotify.start_login = Spotify.start_login.__get__(self.spotify)
        self.spotify.store = self.store
        r = await self.client.post("/api/spotify/login", headers=H)
        self.assertEqual(r.status, 409)
        self.assertIn("Client ID", (await r.json())["error"])

    async def test_auto_login_uses_https_callback(self):
        await self.pair(self.client)
        r = await self.client.post("/api/spotify/login", headers=H, json={"method": "auto"})
        self.assertEqual(r.status, 409, "not offered without the HTTPS listener")
        self.ui.https_enabled = True
        r = await self.client.post("/api/spotify/login", headers=H, json={"method": "auto"})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.spotify.redirect_uri, "https://spotilike.local/callback")
        status = await (await self.client.get("/api/status")).json()
        self.assertEqual(status["login"]["callback_uri"], "https://spotilike.local/callback")
        self.assertTrue(status["login"]["auto"])

    async def test_callback(self):
        r = await self.other.get("/callback?code=abc&state=good", headers={"Host": "spotilike.local"})
        self.assertEqual(r.status, 200)
        text = await r.text()
        self.assertIn("Spotify connected", text)
        self.assertIn('http-equiv="refresh"', text)
        self.assertEqual(self.ui.controller.woken, 1)
        r = await self.other.get("/callback?code=abc&state=evil", headers={"Host": "spotilike.local"})
        self.assertEqual(r.status, 400)
        text = await r.text()
        self.assertIn("&lt;b&gt;different&lt;/b&gt;", text, "error text is HTML-escaped")
        self.assertNotIn("<b>different</b>", text)

    async def test_wifi_setup_pairing_is_temporary(self):
        self.wifi.state.hotspot = True
        await self.pair(self.client)
        devices = (await (await self.client.get("/api/devices")).json())["devices"]
        self.assertEqual(len(devices), 1)
        self.assertTrue(devices[0]["temporary"])
        self.assertTrue(devices[0]["label"].endswith("(Wi-Fi setup)"))
        self.ui.sessions.drop_temporary()  # what happens when the hotspot closes
        self.assertEqual((await self.client.get("/api/status")).status, 401)


if __name__ == "__main__":
    unittest.main()
