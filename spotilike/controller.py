"""Button presses -> Spotify; Spotify and Wi-Fi state -> LED."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from .auth import Pairing
from .config import Store
from .device import Device
from .spotify import AuthRequired, Playback, RateLimited, Spotify, SpotifyError
from .wifi import NetError, WifiManager

log = logging.getLogger(__name__)

# KMK hue scale (0-255)
RED, AMBER, GREEN, BLUE, PURPLE = 0, 20, 85, 170, 200

POLL_PLAYING = 4.0
POLL_PAUSED = 10.0
POLL_IDLE = 15.0
POLL_LOGGED_OUT = 30.0
LIKED_RECHECK = 30.0
MAX_RATE_LIMIT_WAIT = 3600.0
SHORT_PRESS_MAX = 1.5
SETUP_HOLD = 5.0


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
        self.error = ""
        self.rate_limited_until = 0.0
        self._error_backoff = 5.0

        self._wake = asyncio.Event()
        self._presses: asyncio.Queue[None] = asyncio.Queue(maxsize=2)
        self._press_started: float | None = None
        self._hold_timer: asyncio.TimerHandle | None = None
        self._holding = False
        self._flash: tuple[str, float] | None = None
        self._tasks: set[asyncio.Task] = set()

    def on_button(self, event: str) -> None:
        loop = asyncio.get_running_loop()
        now = time.monotonic()
        if self._hold_timer:
            self._hold_timer.cancel()
            self._hold_timer = None
        if event == "press":
            self._press_started = now
            self._holding = False
            if self.wifi.state.enabled:
                self._hold_timer = loop.call_later(SETUP_HOLD, self._hold_reached)
            return
        started, self._press_started = self._press_started, None
        if started is None:
            return
        if self._holding:
            self._holding = False
            self._spawn(self._enter_setup())
        elif now - started <= SHORT_PRESS_MAX:
            self._short_press()
        self.update_led()

    def _hold_reached(self) -> None:
        self._hold_timer = None
        self._holding = True
        self.update_led()

    def _short_press(self) -> None:
        if self.pairing.approve():
            log.info("Pairing approved with the button")
            self.flash("ack")
            return
        try:
            self._presses.put_nowait(None)
            self.flash("ack")
        except asyncio.QueueFull:
            pass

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
        await asyncio.gather(self._poll_loop(), self._press_loop())

    async def _press_loop(self) -> None:
        while True:
            await self._presses.get()
            await self._toggle_like()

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

    async def _poll(self) -> float:
        now = time.monotonic()
        if now < self.rate_limited_until:
            return self.rate_limited_until - now
        if not self.spotify.logged_in:
            self._set_playback(None)
            self.update_led()
            return POLL_LOGGED_OUT
        try:
            playback = await self.spotify.currently_playing()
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
            playback = await self.spotify.currently_playing()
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

    def flash(self, kind: str) -> None:
        b = self.store.settings.brightness
        command, seconds = {"ack": (f"hsv 0 0 {b}", 0.15), "nope": (f"hsv {AMBER} 255 {b}", 0.8)}[kind]
        self._flash = (command, time.monotonic() + seconds)
        self.update_led()
        asyncio.get_running_loop().call_later(seconds + 0.02, self.update_led)

    def led_command(self) -> str:
        b = self.store.settings.brightness
        if self._flash and time.monotonic() < self._flash[1]:
            return self._flash[0]
        if self._holding:
            return f"hsv 0 0 {b}"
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
            "spotify": {"connected": self.spotify.logged_in},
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
