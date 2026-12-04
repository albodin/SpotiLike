import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spotilike import auth
from spotilike.auth import Pairing, Sessions, describe_user_agent
from spotilike.config import Settings, Store, valid_redirect_uri


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def test_files_are_private(self):
        store = Store(self.dir)
        store.save_token({"refresh_token": "secret"})
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        for name in ("settings.json", "token.json"):
            self.assertEqual(stat.S_IMODE(os.stat(self.dir / name).st_mode), 0o600, name)
        self.assertEqual(store.load_token(), {"refresh_token": "secret"})
        store.save_token(None)
        self.assertIsNone(store.load_token())

    def test_generates_hotspot_password_once(self):
        first = Store(self.dir).settings.hotspot_password
        self.assertRegex(first, r"^[a-z2-9]{4}-[a-z2-9]{4}-[a-z2-9]{4}$")
        self.assertEqual(Store(self.dir).settings.hotspot_password, first)

    def test_bad_settings_fall_back_to_defaults(self):
        self.dir.mkdir(mode=0o700)
        (self.dir / "settings.json").write_text(
            '{"client_id": "nope", "brightness": 9999, "redirect_uri": "http://evil.example/cb", "extra": 1}'
        )
        s = Store(self.dir).settings
        self.assertEqual(s.client_id, "")
        self.assertEqual(s.brightness, 255)
        self.assertEqual(s.redirect_uri, Settings().redirect_uri)

    def test_button_settings_defaults_and_cleaning(self):
        s = Store(self.dir).settings
        self.assertEqual(s.gestures, {"press": "like", "double": "next", "triple": "previous", "hold": "playpause"})
        self.assertEqual((s.tap_window_ms, s.hold_ms), (350, 1000))
        (self.dir / "settings.json").write_text(
            '{"gestures": {"press": "next", "double": "explode", "extra": "like"}, "tap_window_ms": 5, "hold_ms": "x"}'
        )
        s = Store(self.dir).settings
        self.assertEqual(s.gestures, {"press": "next", "double": "next", "triple": "previous", "hold": "playpause"})
        self.assertEqual((s.tap_window_ms, s.hold_ms), (150, 1000))

    def test_last_device_is_remembered(self):
        store = Store(self.dir)
        self.assertIsNone(store.load_last_device())
        store.save_last_device("fedora")
        self.assertEqual(Store(self.dir).load_last_device(), "fedora")
        self.assertEqual(stat.S_IMODE(os.stat(self.dir / "playback.json").st_mode), 0o600)

    def test_corrupt_json_is_ignored(self):
        self.dir.mkdir(mode=0o700)
        (self.dir / "token.json").write_text("{not json")
        self.assertIsNone(Store(self.dir).load_token())

    def test_redirect_uri_rules(self):
        self.assertTrue(valid_redirect_uri("http://127.0.0.1:9000"))
        self.assertTrue(valid_redirect_uri("http://127.0.0.1:9000/callback"))
        self.assertTrue(valid_redirect_uri("https://example.com/cb"))
        self.assertFalse(valid_redirect_uri("http://localhost:9000"))
        self.assertFalse(valid_redirect_uri("http://192.168.1.5/cb"))


class PairingTests(unittest.TestCase):
    def test_flow(self):
        p = Pairing()
        token = p.start()
        self.assertTrue(p.pending())
        self.assertIsNone(p.start(), "second request must be refused while one waits")
        self.assertEqual(p.check(token), "waiting")
        self.assertEqual(p.check("wrong"), "expired")
        self.assertTrue(p.approve())
        self.assertFalse(p.pending())
        self.assertEqual(p.check(token), "approved")
        self.assertEqual(p.check(token), "expired", "approval is collected only once")

    def test_approve_without_request(self):
        self.assertFalse(Pairing().approve())

    def test_expiry(self):
        p = Pairing()
        with mock.patch.object(auth, "PAIRING_TTL", -1):
            token = p.start()
        self.assertFalse(p.pending())
        self.assertFalse(p.approve())
        self.assertEqual(p.check(token), "expired")

    def test_cancel(self):
        p = Pairing()
        token = p.start()
        p.cancel("not it")
        self.assertTrue(p.pending())
        p.cancel(token)
        self.assertFalse(p.pending())


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_verify_revoke(self):
        sessions = Sessions(self.store)
        cookie = sessions.create("Safari on iPhone")
        sid = sessions.verify(cookie)
        self.assertIsNotNone(sid)
        self.assertIsNone(sessions.verify(cookie + "x"))
        self.assertIsNone(sessions.verify("garbage"))
        self.assertIsNone(sessions.verify(None))
        self.assertEqual(Sessions(self.store).verify(cookie), sid)
        self.assertNotIn(cookie.split(".")[1], (Path(self.tmp.name) / "sessions.json").read_text())
        self.assertTrue(sessions.revoke(sid))
        self.assertIsNone(sessions.verify(cookie))

    def test_temporary_sessions(self):
        sessions = Sessions(self.store)
        keep = sessions.create("Safari on iPhone")
        temp = sessions.create("iPhone (Wi-Fi setup)", temporary=True)
        self.assertIsNotNone(sessions.verify(temp))
        sessions.drop_temporary()
        self.assertIsNone(sessions.verify(temp))
        self.assertIsNotNone(sessions.verify(keep))
        temp = sessions.create("iPhone (Wi-Fi setup)", temporary=True)
        self.assertIsNone(Sessions(self.store).verify(temp))
        temp = sessions.create("iPhone (Wi-Fi setup)", temporary=True)
        with mock.patch.object(auth, "TEMPORARY_SESSION_LIMIT", -1):
            self.assertIsNone(sessions.verify(temp))

    def test_limit(self):
        sessions = Sessions(self.store)
        for i in range(auth.MAX_SESSIONS + 5):
            sessions.create(f"device {i}")
        self.assertEqual(len(sessions.list()), auth.MAX_SESSIONS)

    def test_user_agent_labels(self):
        iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1"
        android = "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
        self.assertEqual(describe_user_agent(iphone), "Safari on iPhone")
        self.assertEqual(describe_user_agent(android), "Chrome on Android")
        self.assertEqual(describe_user_agent(""), "Unknown device")


if __name__ == "__main__":
    unittest.main()
