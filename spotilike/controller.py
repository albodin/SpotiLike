"""Button presses -> Spotify; Spotify and Wi-Fi state -> LED."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time

from .auth import Pairing
from .config import Store
from .device import Device
from .spotify import AuthRequired, Playback, RateLimited, Spotify, SpotifyError
from .wifi import NetError, WifiManager

log = logging.getLogger(__name__)

# KMK hue scale (0-255)
RED, AMBER, GREEN, CYAN, BLUE, PURPLE = 0, 20, 85, 128, 170, 200

POLL_PLAYING = 4.0
POLL_PAUSED = 10.0
POLL_IDLE = 15.0
POLL_LOGGED_OUT = 30.0
LIKED_RECHECK = 30.0
MAX_RATE_LIMIT_WAIT = 3600.0
SETUP_HOLD = 5.0
TAP_GESTURES = ("press", "double", "triple")
CONTROL_REFRESH_DELAY = 0.8


class Controller:
    def __init__(self, store: Store, device: Device, spotify: Spotify, wifi: WifiManager, pairing: Pairing):
        self.store = store
        self.device = device
        self.spotify = spotify
        self.wifi = wifi
        self.pairing = pairing

        self.playback: Playback | None = None
        self.liked: bool | None = None
        self._liked_uri: str | None = None
        self._liked_at = 0.0
        self._last_device = store.load_last_device()
        self.error = ""
        self.rate_limited_until = 0.0
        self._error_backoff = 5.0

        self._wake = asyncio.Event()
        self._actions: asyncio.Queue[str] = asyncio.Queue(maxsize=2)
        self._pressed = False
        self._hold_timers: list[asyncio.TimerHandle] = []
        self._holding: str | None = None
        self._taps = 0
        self._tap_timer: asyncio.TimerHandle | None = None
        self._flash: tuple[str, float] | None = None
        self._tasks: set[asyncio.Task] = set()

    def on_button(self, event: str) -> None:
        loop = asyncio.get_running_loop()
        for timer in self._hold_timers:
            timer.cancel()
        self._hold_timers = []
        if event == "press":
            self._pressed = True
            self._holding = None
            if self._tap_timer:
                self._tap_timer.cancel()
                self._tap_timer = None
            if self._action_for("hold") != "none":
                hold = self.store.settings.hold_ms / 1000
                self._hold_timers.append(loop.call_later(hold, self._hold_reached, "hold"))
            if self.wifi.state.enabled:
                self._hold_timers.append(loop.call_later(SETUP_HOLD, self._hold_reached, "setup"))
            return
        if not self._pressed:
            return
        self._pressed = False
        holding, self._holding = self._holding, None
        if holding == "setup":
            self._taps = 0
            self._spawn(self._enter_setup())
        elif holding == "hold":
            self._taps = 0
            self._run_gesture("hold")
        else:
            self._tap()
        self.update_led()

    def _hold_reached(self, kind: str) -> None:
        self._holding = kind
        self.update_led()

    def _tap(self) -> None:
        self.flash("ack")
        if self._taps == 0 and self.pairing.approve():
            log.info("Pairing approved with the button")
            return
        self._taps += 1
        if any(self._action_for(g) != "none" for g in TAP_GESTURES[self._taps :]):
            window = self.store.settings.tap_window_ms / 1000
            self._tap_timer = asyncio.get_running_loop().call_later(window, self._taps_done)
        else:
            self._taps_done()

    def _taps_done(self) -> None:
        taps, self._taps, self._tap_timer = self._taps, 0, None
        self._run_gesture(TAP_GESTURES[min(taps, len(TAP_GESTURES)) - 1])

    def _action_for(self, gesture: str) -> str:
        return self.store.settings.gestures.get(gesture, "none")

    def _run_gesture(self, gesture: str) -> None:
        action = self._action_for(gesture)
        if action == "none":
            return
        if action in ("next", "previous"):
            self.flash("skip")
        with contextlib.suppress(asyncio.QueueFull):
            self._actions.put_nowait(action)

    async def _enter_setup(self) -> None:
        try:
            await self.wifi.start_hotspot()
        except NetError as e:
            log.warning("Couldn't start setup hotspot: %s", e)
            self.flash("nope")
        self.update_led()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def wake(self) -> None:
        self._wake.set()

    def on_network_change(self) -> None:
        self.update_led()
        if self.wifi.state.online:
            self._error_backoff = 5.0
            self.wake()

    async def run(self) -> None:
        await asyncio.gather(self._poll_loop(), self._action_loop())

    async def _action_loop(self) -> None:
        while True:
            await self._run_action(await self._actions.get())

    async def _run_action(self, action: str) -> None:
        if action == "like":
            await self._toggle_like()
        else:
            await self._control_playback(action)

    async def _poll_loop(self) -> None:
        while True:
            delay = await self._poll()
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), delay)

    def _set_playback(self, playback: Playback | None) -> None:
        self.playback = playback
        if playback is None or playback.uri != self._liked_uri:
            self.liked = None

    async def _liked_status(self, uri: str) -> bool:
        fresh = time.monotonic() - self._liked_at < LIKED_RECHECK
        if uri == self._liked_uri and self.liked is not None and fresh:
            return self.liked
        liked = await self.spotify.is_saved(uri)
        self._liked_uri, self.liked, self._liked_at = uri, liked, time.monotonic()
        return liked

    def _handle_error(self, e: SpotifyError) -> float:
        """Returns the delay before the next poll."""
        self.error = str(e)
        if isinstance(e, RateLimited):
            wait = min(e.retry_after, MAX_RATE_LIMIT_WAIT)
            self.rate_limited_until = time.monotonic() + wait
            log.warning("Rate limited by Spotify for %.0fs", wait)
            return wait
        if isinstance(e, AuthRequired):
            log.warning("%s", e)
            return POLL_LOGGED_OUT
        log.warning("%s", e)
        delay = self._error_backoff
        self._error_backoff = min(self._error_backoff * 2, 120.0)
        return delay

    def _clear_error(self) -> None:
        self.error = ""
        self._error_backoff = 5.0

    async def _fetch_playback(self) -> Playback | None:
        """Spotify stops reporting a paused song after a while; keep it while its device is still connected."""
        playback = await self.spotify.currently_playing()
        if playback is not None:
            if playback.device_id and playback.device_id != self._last_device:
                self._last_device = playback.device_id
                self.store.save_last_device(playback.device_id)
            return playback
        held = self.playback
        if held is None or held.uri is None or not self._last_device or not self.spotify.can_control:
            return None
        if self._last_device not in await self.spotify.devices():
            return None
        return dataclasses.replace(held, is_playing=False, device_id=None)

    async def _idle_device(self) -> str | None:
        """Where to send a command when Spotify has no active device."""
        available = await self.spotify.devices()
        if self._last_device:
            if self._last_device in available:
                return self._last_device
            raise SpotifyError(
                "The device that was playing isn't connected to Spotify anymore. Open Spotify on it to resume."
            )
        return available[0] if len(available) == 1 else None

    async def _poll(self) -> float:
        now = time.monotonic()
        if now < self.rate_limited_until:
            return self.rate_limited_until - now
        if not self.spotify.logged_in:
            self._set_playback(None)
            self.update_led()
            return POLL_LOGGED_OUT
        try:
            playback = await self._fetch_playback()
            self._set_playback(playback)
            if playback and playback.uri:
                await self._liked_status(playback.uri)
            self._clear_error()
        except SpotifyError as e:
            return self._handle_error(e)
        finally:
            self.update_led()
        if playback is None:
            return POLL_IDLE
        if not playback.is_playing:
            return POLL_PAUSED
        # poll again right after the song should end
        return max(1.0, min(POLL_PLAYING, playback.remaining + 0.5))

    async def _toggle_like(self) -> None:
        if not self.spotify.logged_in or time.monotonic() < self.rate_limited_until:
            self.flash("nope")
            return
        try:
            # re-check what's playing so a song that just ended isn't the one liked
            playback = await self._fetch_playback()
            self._set_playback(playback)
            if playback is None or playback.uri is None:
                log.info("Button pressed, but nothing likeable is playing")
                self.flash("nope")
                return
            liked = await self._liked_status(playback.uri)
            if liked:
                await self.spotify.remove(playback.uri)
            else:
                await self.spotify.save(playback.uri)
            self.liked, self._liked_at = not liked, time.monotonic()
            self._clear_error()
            log.info("%s: %s - %s", "Unliked" if liked else "Liked", playback.artists, playback.name)
        except SpotifyError as e:
            self._handle_error(e)
            self.flash("nope")
        finally:
            self.update_led()

    async def _control_playback(self, action: str) -> None:
        if not self.spotify.can_control or time.monotonic() < self.rate_limited_until:
            self.flash("nope")
            return
        try:
            if action in ("next", "previous"):
                active = self.playback is not None and self.playback.device_id is not None
                device = None if active else await self._idle_device()
                await (self.spotify.skip_next(device) if action == "next" else self.spotify.skip_previous(device))
            else:
                playback = await self._fetch_playback()
                self._set_playback(playback)
                if playback is not None and playback.is_playing:
                    action = "pause"
                    await self.spotify.pause()
                else:
                    action = "resume"
                    active = playback is not None and playback.device_id is not None
                    await self.spotify.resume(None if active else await self._idle_device())
            self._clear_error()
            log.info("Playback: %s", action)
        except SpotifyError as e:
            self._handle_error(e)
            self.flash("nope")
        finally:
            self.update_led()
        asyncio.get_running_loop().call_later(CONTROL_REFRESH_DELAY, self.wake)

    def flash(self, kind: str) -> None:
        b = self.store.settings.brightness
        command, seconds = {
            "ack": (f"hsv 0 0 {b}", 0.15),
            "skip": (f"hsv {CYAN} 255 {b}", 0.4),
            "nope": (f"hsv {AMBER} 255 {b}", 0.8),
        }[kind]
        self._flash = (command, time.monotonic() + seconds)
        self.update_led()
        asyncio.get_running_loop().call_later(seconds + 0.02, self.update_led)

    def led_command(self) -> str:
        b = self.store.settings.brightness
        if self._flash and time.monotonic() < self._flash[1]:
            return self._flash[0]
        if self._holding == "setup":
            return f"hsv 0 0 {b}"
        if self._holding == "hold":
            return f"hsv {CYAN} 255 {b}"
        if self.pairing.pending():
            return f"breathe {BLUE} 255 {b}"
        if self.wifi.state.hotspot or self.wifi.state.busy:
            return f"breathe 0 0 {b}"
        if not self.spotify.logged_in:
            return f"breathe {PURPLE} 255 {b}"
        if self.error:
            return f"hsv {AMBER} 255 {b}"
        playback = self.playback
        if playback is None or playback.uri is None or self.liked is None:
            return "off"
        val = b if playback.is_playing else max(8, b // 4)
        return f"hsv {GREEN if self.liked else RED} 255 {val}"

    def update_led(self) -> None:
        self.device.set_led(self.led_command())

    def status(self) -> dict:
        playback = self.playback
        return {
            "button": {"connected": self.device.connected, "port": self.device.port},
            "spotify": {"connected": self.spotify.logged_in, "can_control": self.spotify.can_control},
            "playback": None
            if playback is None
            else {
                "name": playback.name,
                "artists": playback.artists,
                "playing": playback.is_playing,
                "likeable": playback.uri is not None,
                "liked": self.liked,
            },
            "error": self.error,
            "rate_limited_for": max(0, round(self.rate_limited_until - time.monotonic())),
        }
