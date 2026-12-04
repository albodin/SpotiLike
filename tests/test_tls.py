import os
import shutil
import ssl
import stat
import tempfile
import unittest
from pathlib import Path

import aiohttp

from spotilike import tls
from spotilike.tls import callback_uri, ensure_certificate


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class TlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_creates_reuses_and_renews(self):
        ctx = ensure_certificate(self.dir, "spotilike")
        self.assertIsInstance(ctx, ssl.SSLContext)
        cert, key = self.dir / "tls-cert.pem", self.dir / "tls-key.pem"
        self.assertEqual(stat.S_IMODE(os.stat(key).st_mode), 0o600)
        info = ssl._ssl._test_decode_cert(str(cert))
        self.assertIn(("DNS", "spotilike.local"), info["subjectAltName"])
        before = cert.read_bytes()
        ensure_certificate(self.dir, "spotilike")
        self.assertEqual(cert.read_bytes(), before, "a valid certificate is reused")
        ensure_certificate(self.dir, "kitchen")
        self.assertNotEqual(cert.read_bytes(), before, "renamed Pi gets a new certificate")
        self.assertIn(("DNS", "kitchen.local"), ssl._ssl._test_decode_cert(str(cert))["subjectAltName"])

    def test_callback_uri(self):
        self.assertEqual(callback_uri("SpotiLike"), "https://spotilike.local/callback")

    def test_no_openssl(self):
        old = os.environ["PATH"]
        os.environ["PATH"] = str(self.dir)  # nothing to run
        try:
            self.assertIsNone(tls.ensure_certificate(self.dir, "spotilike"))
        finally:
            os.environ["PATH"] = old


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class HttpsCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_https_callback(self):
        from test_web import FakeController, FakeSpotifyForWeb, FakeWifi

        from spotilike.auth import Pairing, Sessions
        from spotilike.config import Store
        from spotilike.web import WebUI

        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d))
            ctx = ensure_certificate(store.dir, "spotilike")
            ui = WebUI(store, FakeController(), FakeSpotifyForWeb(), FakeWifi(), Pairing(), Sessions(store), ctx)
            ui.hostname = "spotilike"
            runner = await ui.start("127.0.0.1", 0, 0)  # http on any port, no https yet
            try:
                site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx)
                await site.start()
                port = site._server.sockets[0].getsockname()[1]
                async with aiohttp.ClientSession() as s:
                    url = f"https://127.0.0.1:{port}/callback?code=x&state=good"
                    async with s.get(url, ssl=False, headers={"Host": "spotilike.local"}) as r:
                        self.assertEqual(r.status, 200)
                        self.assertIn("Spotify connected", await r.text())
                    with self.assertRaises(aiohttp.ClientConnectorCertificateError):
                        await s.get(url)
            finally:
                await runner.cleanup()

    async def test_paired_device_can_use_the_https_page(self):
        from test_web import FakeController, FakeSpotifyForWeb, FakeWifi

        from spotilike.auth import Pairing, Sessions
        from spotilike.config import Store
        from spotilike.web import WebUI

        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d))
            ctx = ensure_certificate(store.dir, "spotilike")
            pairing = Pairing()
            ui = WebUI(store, FakeController(), FakeSpotifyForWeb(), FakeWifi(), pairing, Sessions(store), ctx)
            runner = await ui.start("127.0.0.1", 0, 0)
            try:
                http_port = runner.addresses[0][1]
                site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0, ssl_context=ctx)
                await site.start()
                https_port = site._server.sockets[0].getsockname()[1]
                jar = aiohttp.CookieJar(unsafe=True)  # cookies for an IP host, like a device on 192.168.x.x
                async with aiohttp.ClientSession(cookie_jar=jar) as s:
                    h = {"X-SpotiLike": "1"}
                    await s.post(f"http://127.0.0.1:{http_port}/api/pair", headers=h)
                    pairing.approve()
                    await s.get(f"http://127.0.0.1:{http_port}/api/pair")
                    origin = f"https://127.0.0.1:{https_port}"
                    async with s.post(f"{origin}/api/settings", json={"brightness": 50}, ssl=False,
                                      headers={**h, "Origin": origin}) as r:
                        self.assertEqual(r.status, 200, await r.text())
                    async with s.post(f"{origin}/api/settings", json={"brightness": 60}, ssl=False,
                                      headers={**h, "Origin": f"http://127.0.0.1:{https_port}"}) as r:
                        self.assertEqual(r.status, 403, "scheme must match too")
                self.assertEqual(store.settings.brightness, 50)
            finally:
                await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
