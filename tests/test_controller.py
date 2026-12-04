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
        self.can_control = True
        self.playing = None
        self.device_list = []
        self.device_args = []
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

    async def devices(self):
        self.calls.append(("devices",))
        return self.device_list

    async def skip_next(self, device_id=None):
        self.calls.append(("next",))
        self.device_args.append(device_id)
        if self.error:
            raise self.error

    async def skip_previous(self, device_id=None):
        self.calls.append(("previous",))
        self.device_args.append(device_id)
        if self.error:
            raise self.error

    async def pause(self):
        self.calls.append(("pause",))

    async def resume(self, device_id=None):
        self.calls.append(("resume",))
        self.device_args.append(device_id)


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
        self.store.settings.tap_window_ms = 50
        self.store.settings.hold_ms = 50
        patcher = mock.patch.object(controller_module, "CONTROL_REFRESH_DELAY", 0.01)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def steady_led(self):
        self.c._flash = None
        return self.c.led_command()

    async def press(self, hold=0.0, times=1):
        for _ in range(times):
            self.c.on_button("press")
            if hold:
                await asyncio.sleep(hold)
            self.c.on_button("release")
        await asyncio.sleep(self.store.settings.tap_window_ms / 1000 + 0.03)
        while not self.c._actions.empty():
            await self.c._run_action(self.c._actions.get_nowait())

    def api_calls(self, *names):
        return [c for c in self.spotify.calls if isinstance(c, tuple) and c[0] in names]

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

    async def test_single_press_waits_for_a_possible_second_press(self):
        self.spotify.playing = SONG_A
        self.c.on_button("press")
        self.c.on_button("release")
        self.assertEqual(self.c.led_command(), "hsv 0 0 80")  # white flash right away
        self.assertTrue(self.c._actions.empty())
        await asyncio.sleep(self.store.settings.tap_window_ms / 1000 + 0.03)
        self.assertEqual(self.c._actions.get_nowait(), "like")

    async def test_double_press_skips_forward(self):
        self.spotify.playing = SONG_A
        await self.press(times=2)
        self.assertEqual(self.c.led_command(), "hsv 128 255 80")  # cyan flash
        await asyncio.sleep(0.02)
        self.assertEqual(self.api_calls("next", "previous", "save", "remove"), [("next",)])
        self.assertTrue(self.c._wake.is_set(), "polls right after skipping")

    async def test_triple_press_goes_back(self):
        self.spotify.playing = SONG_A
        self.c.on_button("press")
        self.c.on_button("release")
        self.c.on_button("press")
        self.c.on_button("release")
        self.c.on_button("press")
        self.c.on_button("release")
        self.assertEqual(self.c._actions.get_nowait(), "previous", "nothing is mapped above triple, so no wait")

    async def test_extra_taps_start_a_new_sequence(self):
        self.spotify.playing = SONG_A
        await self.press(times=4)
        self.assertEqual(self.api_calls("next", "previous", "save", "remove"), [("previous",), ("save", SONG_A.uri)])

    async def test_hold_pauses_and_resumes(self):
        self.spotify.playing = SONG_A
        self.c.on_button("press")
        await asyncio.sleep(0.08)
        self.assertEqual(self.c.led_command(), "hsv 128 255 80")  # solid cyan: release to pause
        self.c.on_button("release")
        await self.press(times=0)
        self.spotify.playing = Playback(False, SONG_A.uri, "A", "Artist", 0, 200_000)
        await self.press(hold=0.08)
        self.assertEqual(self.api_calls("pause", "resume", "save", "remove"), [("pause",), ("resume",)])

    async def test_gestures_can_be_remapped(self):
        self.spotify.playing = SONG_A
        self.store.settings.gestures = {"press": "next", "double": "like", "triple": "none", "hold": "previous"}
        await self.press()
        await self.press(times=2)
        await self.press(hold=0.08)
        self.assertEqual(self.api_calls("next", "previous", "save", "remove"),
                         [("next",), ("save", SONG_A.uri), ("previous",)])

    async def test_press_is_instant_when_nothing_else_is_mapped(self):
        self.spotify.playing = SONG_A
        self.store.settings.gestures = {"press": "like", "double": "none", "triple": "none", "hold": "none"}
        self.c.on_button("press")
        self.c.on_button("release")
        self.assertEqual(self.c._actions.get_nowait(), "like")

    async def test_unmapped_hold_counts_as_a_press(self):
        self.spotify.playing = SONG_A
        self.store.settings.gestures["hold"] = "none"
        self.c.on_button("press")
        await asyncio.sleep(0.08)
        self.assertNotEqual(self.c.led_command(), "hsv 128 255 80")
        self.c.on_button("release")
        await self.press(times=0)
        self.assertEqual(self.api_calls("save", "pause"), [("save", SONG_A.uri)])

    async def test_hold_after_a_tap_pauses_instead_of_liking(self):
        self.spotify.playing = SONG_A
        self.c.on_button("press")
        self.c.on_button("release")
        await self.press(hold=0.08)
        self.assertEqual(self.api_calls("next", "previous", "save", "remove", "pause"), [("pause",)])

    async def test_slow_second_press_is_a_second_like(self):
        self.spotify.playing = SONG_A
        await self.press()
        await self.press()
        self.assertEqual(self.api_calls("next", "save", "remove"), [("save", SONG_A.uri), ("remove", SONG_A.uri)])

    async def test_skip_needs_the_new_permission(self):
        self.spotify.playing = SONG_A
        self.spotify.can_control = False
        await self.press(times=2)
        await self.press(hold=0.08)
        self.assertEqual(self.api_calls("next", "pause", "resume"), [])
        self.assertEqual(self.c.led_command(), "hsv 20 255 80")  # amber flash

    async def test_skip_error_flashes_amber(self):
        self.spotify.error = SpotifyError("Nothing is playing on any device.", 404)
        await self.press(times=2)
        self.assertEqual(self.c.led_command(), "hsv 20 255 80")
        self.assertEqual(self.c.error, "Nothing is playing on any device.")

    async def test_press_approves_pairing_instead_of_liking(self):
        self.spotify.playing = SONG_A
        token = self.pairing.start()
        self.assertEqual(self.c.led_command(), "breathe 170 255 80")
        await self.press()
        self.assertEqual(self.pairing.check(token), "approved")
        self.assertEqual(self.spotify.saved, set())

    async def test_long_hold_starts_wifi_setup(self):
        with mock.patch.object(controller_module, "SETUP_HOLD", 0.1):
            self.c.on_button("press")
            await asyncio.sleep(0.15)
            self.assertEqual(self.c.led_command(), "hsv 0 0 80")  # solid white: release now
            self.c.on_button("release")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.assertEqual(self.wifi.started, 1)
        self.assertTrue(self.c._actions.empty())
        self.assertEqual(self.c.led_command(), "breathe 0 0 80")

    async def test_paused_song_is_kept_while_its_device_is_connected(self):
        self.spotify.playing = Playback(False, SONG_A.uri, "A", "Artist", 0, 200_000, "phone")
        self.spotify.saved.add(SONG_A.uri)
        await self.c._poll()
        self.spotify.playing = None
        self.spotify.device_list = ["phone"]
        await self.c._poll()
        self.assertEqual((self.c.playback.uri, self.c.playback.is_playing), (SONG_A.uri, False))
        self.assertEqual(self.steady_led(), "hsv 85 255 20")  # dim green, not off

        await self.press(hold=0.08)
        self.assertEqual(self.api_calls("resume", "pause"), [("resume",)])
        self.assertEqual(self.spotify.device_args, ["phone"])
        await self.press(times=2)
        self.assertEqual(self.spotify.device_args, ["phone", "phone"])
        await self.press()
        self.assertEqual(self.spotify.saved, set(), "liking still works on the kept song")

        self.spotify.device_list = []
        await self.c._poll()
        self.assertIsNone(self.c.playback)
        self.assertEqual(self.steady_led(), "off")

    async def test_remembered_device_survives_a_restart(self):
        self.store.save_last_device("fedora")
        self.c = Controller(self.store, self.device, self.spotify, self.wifi, self.pairing)
        self.spotify.device_list = ["phone", "fedora"]
        await self.press(hold=0.08)
        self.assertEqual(self.spotify.device_args, ["fedora"])

    async def test_only_connected_device_is_used_when_none_is_remembered(self):
        self.spotify.device_list = ["fedora"]
        await self.press(hold=0.08)
        await self.press(times=2)
        self.assertEqual(self.spotify.device_args, ["fedora", "fedora"])

    async def test_no_guessing_between_several_devices(self):
        self.spotify.device_list = ["fedora", "kitchen"]
        await self.press(hold=0.08)
        self.assertEqual(self.spotify.device_args, [None])

    async def test_remembered_device_that_went_away_is_reported(self):
        self.store.save_last_device("phone")
        self.c = Controller(self.store, self.device, self.spotify, self.wifi, self.pairing)
        self.spotify.device_list = ["fedora"]
        await self.press(hold=0.08)
        self.assertEqual(self.api_calls("resume"), [])
        self.assertIn("isn't connected to Spotify anymore", self.c.error)
        self.assertEqual(self.c.led_command(), "hsv 20 255 80")

    async def test_active_device_needs_no_device_id(self):
        self.spotify.playing = Playback(False, SONG_A.uri, "A", "Artist", 0, 200_000, "phone")
        await self.c._poll()
        await self.press(hold=0.08)
        self.assertEqual(self.spotify.device_args, [None])
        self.assertEqual(self.api_calls("devices"), [])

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


if __name__ == "__main__":
    unittest.main()
