import base64
import hashlib
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from spotilike.config import Store
from spotilike.spotify import SCOPES, AuthRequired, RateLimited, Spotify, SpotifyError


class FakeSpotifyServer:
    def __init__(self):
        self.challenge = None
        self.refresh_count = 0
        self.saved = set()
        self.calls = []
        self.queries = []
        self.bodies = []
        self.fail_next = None  # (status, headers)
        self.expire_access = False
        self.revoked = False
        app = web.Application()
        app.router.add_post("/api/token", self.token)
        app.router.add_get("/v1/me/player/currently-playing", self.now_playing)
        app.router.add_get("/v1/me/player", self.now_playing)
        app.router.add_get("/v1/me/player/devices", self.devices)
        app.router.add_put("/v1/me/player", self.transfer)
        app.router.add_get("/v1/me/library/contains", self.contains)
        app.router.add_put("/v1/me/library", self.save)
        app.router.add_delete("/v1/me/library", self.remove)
        app.router.add_post("/v1/me/player/next", self.player)
        app.router.add_post("/v1/me/player/previous", self.player)
        app.router.add_put("/v1/me/player/pause", self.player)
        app.router.add_put("/v1/me/player/play", self.player)
        self.server = TestServer(app)

    async def token(self, request):
        form = await request.post()
        if form["client_id"] != "c" * 32:
            return web.json_response({"error": "invalid_client"}, status=400)
        if form["grant_type"] == "authorization_code":
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != self.challenge or form["code"] != "the-code":
                return web.json_response({"error": "invalid_grant"}, status=400)
            return web.json_response(
                {"access_token": "access-0", "refresh_token": "refresh-0", "expires_in": 3600, "scope": SCOPES}
            )
        if self.revoked:
            return web.json_response({"error": "invalid_grant", "error_description": "Refresh token revoked"}, status=400)
        self.refresh_count += 1
        n = self.refresh_count
        return web.json_response(
            {"access_token": f"access-{n}", "refresh_token": f"refresh-{n}", "expires_in": 3600, "scope": SCOPES}
        )

    def _check(self, request):
        self.calls.append((request.method, request.path, request.query.get("uris")))
        self.queries.append((request.path, dict(request.query)))
        if self.fail_next:
            status, headers, *body = self.fail_next
            self.fail_next = None
            return web.Response(status=status, headers=headers, text=body[0] if body else "{}")
        if self.expire_access and request.headers["Authorization"] == "Bearer access-0":
            return web.Response(status=401, text='{"error": {"status": 401}}')
        return None

    async def now_playing(self, request):
        if (r := self._check(request)) is not None:
            return r
        data = {
            "is_playing": True,
            "progress_ms": 1000,
            "currently_playing_type": "track",
            "item": {
                "type": "track",
                "uri": "spotify:track:abc",
                "name": "Song",
                "is_local": False,
                "duration_ms": 200000,
                "artists": [{"name": "A"}, {"name": "B"}],
            },
        }
        if request.path == "/v1/me/player":
            data["device"] = {"id": "phone", "name": "Phone", "is_active": True}
        return web.json_response(data)

    async def devices(self, request):
        if (r := self._check(request)) is not None:
            return r
        return web.json_response({"devices": [{"id": "phone", "is_active": False}, {"id": None, "name": "restricted"}]})

    async def transfer(self, request):
        if (r := self._check(request)) is not None:
            return r
        self.bodies.append(await request.json())
        return web.Response(status=204)

    async def contains(self, request):
        if (r := self._check(request)) is not None:
            return r
        return web.json_response([request.query["uris"] in self.saved])

    async def save(self, request):
        if (r := self._check(request)) is not None:
            return r
        self.saved.add(request.query["uris"])
        return web.Response(status=200)

    async def player(self, request):
        if (r := self._check(request)) is not None:
            return r
        return web.Response(status=204)

    async def remove(self, request):
        if (r := self._check(request)) is not None:
            return r
        self.saved.discard(request.query["uris"])
        return web.Response(status=200)


class SpotifyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.store.settings.client_id = "c" * 32
        self.fake = FakeSpotifyServer()
        await self.fake.server.start_server()
        self.session = aiohttp.ClientSession()
        self.spotify = self._client()

    def _client(self):
        sp = Spotify(self.session, self.store)
        base = str(self.fake.server.make_url("")).rstrip("/")
        sp.accounts_url = base
        sp.api_url = base + "/v1"
        return sp

    async def asyncTearDown(self):
        await self.session.close()
        await self.fake.server.close()
        self.tmp.cleanup()

    async def login(self):
        url = self.spotify.start_login()
        q = parse_qs(urlsplit(url).query)
        self.assertEqual(q["code_challenge_method"], ["S256"])
        self.assertEqual(q["redirect_uri"], ["http://127.0.0.1:9000"])
        self.fake.challenge = q["code_challenge"][0]
        await self.spotify.finish_login(f"http://127.0.0.1:9000/?code=the-code&state={q['state'][0]}")

    async def test_login_and_api(self):
        await self.login()
        self.assertTrue(self.spotify.logged_in)
        self.assertEqual(self.store.load_token()["refresh_token"], "refresh-0")
        pb = await self.spotify.currently_playing()
        self.assertEqual((pb.uri, pb.name, pb.artists, pb.is_playing), ("spotify:track:abc", "Song", "A, B", True))
        self.assertFalse(await self.spotify.is_saved(pb.uri))
        await self.spotify.save(pb.uri)
        self.assertTrue(await self.spotify.is_saved(pb.uri))
        await self.spotify.remove(pb.uri)
        self.assertFalse(await self.spotify.is_saved(pb.uri))
        self.assertIn(("PUT", "/v1/me/library", "spotify:track:abc"), self.fake.calls)
        self.assertIn(("DELETE", "/v1/me/library", "spotify:track:abc"), self.fake.calls)

    async def test_reloading_a_finished_callback_is_harmless(self):
        url = self.spotify.start_login()
        q = parse_qs(urlsplit(url).query)
        self.fake.challenge = q["code_challenge"][0]
        callback = f"https://spotilike.local/callback?code=the-code&state={q['state'][0]}"
        await self.spotify.finish_login(callback)
        await self.spotify.finish_login(callback)  # no error, no second token exchange
        self.assertTrue(self.spotify.logged_in)
        self.spotify.logout()
        with self.assertRaisesRegex(SpotifyError, "expired"):
            await self.spotify.finish_login(callback)

    async def test_playback_controls(self):
        await self.login()
        self.assertTrue(self.spotify.can_control)
        await self.spotify.skip_next()
        await self.spotify.skip_previous()
        await self.spotify.pause()
        await self.spotify.resume()
        self.assertEqual(
            [c for c in self.fake.calls if "/player/" in c[1] and "currently" not in c[1]],
            [("POST", "/v1/me/player/next", None), ("POST", "/v1/me/player/previous", None),
             ("PUT", "/v1/me/player/pause", None), ("PUT", "/v1/me/player/play", None)],
        )

    async def test_playback_state_includes_the_device(self):
        await self.login()
        pb = await self.spotify.currently_playing()
        self.assertEqual(pb.device_id, "phone")
        self.assertIn(("GET", "/v1/me/player", None), self.fake.calls)
        self.assertEqual(await self.spotify.devices(), ["phone"])

    async def test_resume_and_skip_on_an_idle_device(self):
        await self.login()
        await self.spotify.resume("phone")
        self.assertEqual(self.fake.bodies, [{"device_ids": ["phone"], "play": True}])
        await self.spotify.skip_next("phone")
        self.assertIn(("/v1/me/player/next", {"device_id": "phone"}), self.fake.queries)

    async def test_command_replies_are_not_parsed(self):
        await self.login()
        self.fake.fail_next = (200, {}, "not json")
        await self.spotify.pause()

    async def test_older_login_still_reads_whats_playing(self):
        await self.login()
        self.spotify.token["scope"] = "user-read-currently-playing user-library-read user-library-modify"
        pb = await self.spotify.currently_playing()
        self.assertEqual((pb.uri, pb.device_id), ("spotify:track:abc", None))
        self.assertIn(("GET", "/v1/me/player/currently-playing", None), self.fake.calls)

    async def test_older_login_cannot_control_playback(self):
        await self.login()
        self.spotify.token["scope"] = "user-read-currently-playing user-library-read user-library-modify"
        self.assertFalse(self.spotify.can_control)
        self.spotify.logout()
        self.assertFalse(self.spotify.can_control)

    async def test_skip_errors_are_readable(self):
        await self.login()
        self.fake.fail_next = (403, {}, '{"error": {"status": 403, "reason": "PREMIUM_REQUIRED"}}')
        with self.assertRaisesRegex(SpotifyError, "needs Spotify Premium"):
            await self.spotify.skip_next()
        self.fake.fail_next = (404, {}, '{"error": {"status": 404, "reason": "NO_ACTIVE_DEVICE"}}')
        with self.assertRaisesRegex(SpotifyError, "No Spotify device is active"):
            await self.spotify.skip_next()

    async def test_state_mismatch_rejected(self):
        self.spotify.start_login()
        with self.assertRaisesRegex(SpotifyError, "different login"):
            await self.spotify.finish_login("http://127.0.0.1:9000/?code=the-code&state=forged")
        self.assertFalse(self.spotify.logged_in)

    async def test_bad_paste(self):
        self.spotify.start_login()
        with self.assertRaisesRegex(SpotifyError, "right address"):
            await self.spotify.finish_login("hello")
        with self.assertRaisesRegex(SpotifyError, "access_denied"):
            await self.spotify.finish_login("http://127.0.0.1:9000/?error=access_denied&state=x")

    async def test_finish_without_start(self):
        with self.assertRaisesRegex(SpotifyError, "expired"):
            await self.spotify.finish_login("http://127.0.0.1:9000/?code=a&state=b")

    async def test_refresh_rotates_and_persists(self):
        await self.login()
        self.spotify.token["expires_at"] = 0
        await self.spotify.currently_playing()
        self.assertEqual(self.fake.refresh_count, 1)
        self.assertEqual(self.store.load_token()["refresh_token"], "refresh-1")
        self.assertEqual(self._client().token["refresh_token"], "refresh-1")

    async def test_401_refreshes_and_retries_once(self):
        await self.login()
        self.fake.expire_access = True
        pb = await self.spotify.currently_playing()
        self.assertIsNotNone(pb)
        self.assertEqual(self.fake.refresh_count, 1)

    async def test_revoked_refresh_logs_out(self):
        await self.login()
        self.fake.revoked = True
        self.spotify.token["expires_at"] = 0
        with self.assertRaises(AuthRequired):
            await self.spotify.currently_playing()
        self.assertFalse(self.spotify.logged_in)
        self.assertIsNone(self.store.load_token())

    async def test_rate_limit(self):
        await self.login()
        self.fake.fail_next = (429, {"Retry-After": "42"})
        with self.assertRaises(RateLimited) as cm:
            await self.spotify.currently_playing()
        self.assertEqual(cm.exception.retry_after, 42)

    async def test_403_explains_dev_mode(self):
        await self.login()
        self.fake.fail_next = (403, {})
        with self.assertRaisesRegex(SpotifyError, "User Management"):
            await self.spotify.save("spotify:track:abc")

    async def test_not_logged_in(self):
        with self.assertRaises(AuthRequired):
            await self.spotify.currently_playing()

    async def test_network_error(self):
        await self.login()
        self.spotify.api_url = "http://127.0.0.1:9/v1"  # nothing listens on the discard port
        with self.assertRaisesRegex(SpotifyError, "Can't reach Spotify"):
            await self.spotify.currently_playing()


if __name__ == "__main__":
    unittest.main()
