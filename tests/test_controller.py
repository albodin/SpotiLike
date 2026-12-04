import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spotilike import controller as controller_module
from spotilike.auth import Pairing
from spotilike.config import Store
from spotilike.controller import Controller
from spotilike.spotify import Playback, RateLimited, SpotifyError
from spotilike.wifi import WifiState

SONG_A = Playback(True, "spotify:track:a", "A", "Artist", 0, 200_000)
SONG_B = Playback(True, "spotify:track:b", "B", "Artist", 0, 200_000)


class FakeSpotify:
    def __init__(self):
        self.logged_in = True
        self.playing = None
        self.saved = set()
        self.calls = []
        self.error = None

    async def currently_playing(self):
        self.calls.append("now")
        if self.error:
            raise self.error
        return self.playing

    async def is_saved(self, uri):
        self.calls.append(("contains", uri))
        return uri in self.saved

    async def save(self, uri):
        self.calls.append(("save", uri))
        self.saved.add(uri)

    async def remove(self, uri):
        self.calls.append(("remove", uri))
        self.saved.discard(uri)


class FakeDevice:
    connected = True
    port = "/dev/fake"

    def __init__(self):
        self.leds = []

    def set_led(self, command):
        if not self.leds or self.leds[-1] != command:
            self.leds.append(command)


class FakeWifi:
    def __init__(self):
        self.state = WifiState(enabled=True)
        self.started = 0

    hotspot_ssid = "SpotiLike-TEST"

    async def start_hotspot(self):
        self.started += 1
        self.state.hotspot = True

    def note_setup_activity(self):
        pass


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.spotify = FakeSpotify()
        self.device = FakeDevice()
        self.wifi = FakeWifi()
        self.pairing = Pairing()
        self.c = Controller(self.store, self.device, self.spotify, self.wifi, self.pairing)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def steady_led(self):
        self.c._flash = None
        return self.c.led_command()

    async def press(self, hold=0.0):
        self.c.on_button("press")
        if hold:
            await asyncio.sleep(hold)
        self.c.on_button("release")
        while not self.c._presses.empty():
            await self.c._toggle_like_once()

    async def test_press_with_nothing_playing_does_nothing_later(self):
        await self.press()
        self.assertNotIn("save", [c[0] for c in self.spotify.calls if isinstance(c, tuple)])
        self.spotify.playing = SONG_A
        await self.c._poll()
        self.assertEqual(self.spotify.saved, set())
        self.assertEqual(self.steady_led(), "hsv 0 255 80")  # red: not liked

    async def test_press_likes_the_song_playing_now(self):
        self.spotify.playing = SONG_A
        await self.c._poll()
        self.spotify.playing = SONG_B  # song changed since the last poll
        await self.press()
        self.assertEqual(self.spotify.saved, {"spotify:track:b"})
        self.assertEqual(self.steady_led(), "hsv 85 255 80")  # green

    async def test_press_toggles(self):
        self.spotify.playing = SONG_A
        self.spotify.saved.add(SONG_A.uri)
        await self.c._poll()
        await self.press()
        self.assertEqual(self.spotify.saved, set())
        await self.press()
        self.assertEqual(self.spotify.saved, {SONG_A.uri})

    async def test_two_quick_presses_both_count(self):
        self.spotify.playing = SONG_A
        self.c.on_button("press")
        self.c.on_button("release")
        self.c.on_button("press")
        self.c.on_button("release")
        while not self.c._presses.empty():
            await self.c._toggle_like_once()
        self.assertEqual([c for c in self.spotify.calls if isinstance(c, tuple) and c[0] in ("save", "remove")],
                         [("save", SONG_A.uri), ("remove", SONG_A.uri)])

    async def test_press_approves_pairing_instead_of_liking(self):
        self.spotify.playing = SONG_A
        token = self.pairing.start()
        self.assertEqual(self.c.led_command(), "breathe 170 255 80")
        await self.press()
        self.assertEqual(self.pairing.check(token), "approved")
        self.assertEqual(self.spotify.saved, set())

    async def test_long_hold_starts_wifi_setup(self):
        with mock.patch.object(controller_module, "SETUP_HOLD", 0.05):
            self.c.on_button("press")
            await asyncio.sleep(0.1)
            self.assertEqual(self.c.led_command(), "hsv 0 0 80")  # solid white: release now
            self.c.on_button("release")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.assertEqual(self.wifi.started, 1)
        self.assertTrue(self.c._presses.empty())
        self.assertEqual(self.c.led_command(), "breathe 0 0 80")

    async def test_medium_hold_is_ignored(self):
        with mock.patch.object(controller_module, "SHORT_PRESS_MAX", 0.02):
            await self.press(hold=0.05)
        self.assertTrue(self.c._presses.empty())
        self.assertEqual(self.wifi.started, 0)

    async def test_led_states(self):
        self.spotify.logged_in = False
        self.assertEqual(self.c.led_command(), "breathe 200 255 80")  # purple: log in
        self.spotify.logged_in = True
        self.assertEqual(await self.c._poll(), controller_module.POLL_IDLE)
        self.assertEqual(self.c.led_command(), "off")
        self.spotify.playing = Playback(False, SONG_A.uri, "A", "X", 0, 1000)
        self.spotify.saved.add(SONG_A.uri)
        self.assertEqual(await self.c._poll(), controller_module.POLL_PAUSED)
        self.assertEqual(self.c.led_command(), "hsv 85 255 20")  # dim green while paused

    async def test_polls_right_after_song_ends(self):
        self.spotify.playing = Playback(True, SONG_A.uri, "A", "X", 198_000, 200_000)
        self.assertAlmostEqual(await self.c._poll(), 2.5)

    async def test_liked_status_is_cached(self):
        self.spotify.playing = SONG_A
        await self.c._poll()
        await self.c._poll()
        self.assertEqual(self.spotify.calls.count(("contains", SONG_A.uri)), 1)

    async def test_rate_limit_backs_off_and_blocks_presses(self):
        self.spotify.playing = SONG_A
        self.spotify.error = RateLimited(120)
        self.assertEqual(await self.c._poll(), 120)
        self.spotify.error = None
        calls = len(self.spotify.calls)
        await self.press()
        self.assertEqual(len(self.spotify.calls), calls, "no API calls while rate limited")
        self.assertGreater(await self.c._poll(), 100)

    async def test_errors_back_off_and_show_amber(self):
        self.spotify.error = SpotifyError("boom")
        self.assertEqual(await self.c._poll(), 5)
        self.assertEqual(await self.c._poll(), 10)
        self.assertEqual(self.steady_led(), "hsv 20 255 80")
        self.spotify.error = None
        await self.c._poll()
        self.assertEqual(self.c.error, "")


# processes one queued press; the real loop never returns
async def _toggle_like_once(self):
    self._presses.get_nowait()
    await self._toggle_like()


Controller._toggle_like_once = _toggle_like_once

if __name__ == "__main__":
    unittest.main()
