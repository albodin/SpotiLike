"""Wi-Fi onboarding through NetworkManager: a setup hotspot when there's no network.

The Pi has one radio, so it's either a hotspot or a client; networks are scanned
before the hotspot starts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from .config import Store

log = logging.getLogger(__name__)

HOTSPOT_PROFILE = "spotilike-setup"
HOTSPOT_ADDRESS = "10.42.0.1"  # NetworkManager's default for shared connections
BOOT_GRACE = 90
RETRY_GRACE = 75
HOTSPOT_IDLE = 10 * 60
CHECK_EVERY = 5


class NetError(Exception):
    pass


def split_terse(line: str) -> list[str]:
    """Split one line of `nmcli -t` output (':' separated, '\\' escapes)."""
    fields, current, escaped = [], [], False
    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)
    fields.append("".join(current))
    return fields


def friendly_error(message: str) -> str:
    lowered = message.lower()
    if "secrets were required" in lowered or "802-1x supplicant" in lowered:
        return "wrong password?"
    if "no network with ssid" in lowered or "not found" in lowered:
        return "network not found. Is it 2.4 GHz and in range?"
    if "timeout" in lowered or "timed out" in lowered:
        return "timed out. Check the password and that the network is 2.4 GHz."
    return message


async def nmcli(*args: str, timeout: float = 30) -> str:
    proc = await asyncio.create_subprocess_exec(
        "nmcli",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "LC_ALL": "C"},
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise NetError("NetworkManager didn't answer in time") from None
    if proc.returncode != 0:
        message = err.decode(errors="replace").strip() or f"nmcli exited with {proc.returncode}"
        raise NetError(message.removeprefix("Error: "))
    return out.decode(errors="replace")


@dataclass
class Network:
    ssid: str
    signal: int
    secure: bool


@dataclass
class WifiState:
    enabled: bool
    online: bool = False
    hotspot: bool = False
    ssid: str = ""
    address: str = ""
    networks: list[Network] = field(default_factory=list)
    error: str = ""
    busy: bool = False


class WifiManager:
    def __init__(
        self,
        store: Store,
        iface: str = "wlan0",
        enabled: bool = False,
        on_change: Callable[[], None] | None = None,
    ):
        self.store = store
        self.iface = iface
        self.state = WifiState(enabled=enabled)
        self.on_change = on_change or (lambda: None)
        self.hotspot_ssid = f"SpotiLike-{self._suffix()}"
        self._last_online = time.monotonic()
        self._grace = BOOT_GRACE
        self._hotspot_since = 0.0
        self._last_activity = 0.0
        self._lock = asyncio.Lock()

    def _suffix(self) -> str:
        with contextlib.suppress(OSError):
            mac = Path(f"/sys/class/net/{self.iface}/address").read_text().strip()
            return mac.replace(":", "")[-4:].upper()
        return socket.gethostname()[-4:].upper()

    def note_setup_activity(self) -> None:
        self._last_activity = time.monotonic()

    async def refresh(self) -> None:
        st = self.state
        out = await nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device", "status")
        online = hotspot = False
        ssid = ""
        for line in out.splitlines():
            dev, typ, state, connection = (split_terse(line) + ["", "", "", ""])[:4]
            if state != "connected":
                continue
            if dev == self.iface and connection == HOTSPOT_PROFILE:
                hotspot = True
            elif typ in ("wifi", "ethernet"):
                online = True
                if dev == self.iface:
                    ssid = connection
        if online and ssid:
            # the profile name isn't always the SSID
            with contextlib.suppress(NetError):
                out = await nmcli("-g", "802-11-wireless.ssid", "connection", "show", "id", ssid)
                ssid = split_terse(out.strip())[0] or ssid
        address = ""
        if online or hotspot:
            with contextlib.suppress(NetError):
                out = await nmcli("-g", "IP4.ADDRESS", "device", "show", self.iface)
                address = out.split("|")[0].split("/")[0].strip()
        changed = (online, hotspot, ssid, address) != (st.online, st.hotspot, st.ssid, st.address)
        st.online, st.hotspot, st.ssid, st.address = online, hotspot, ssid, address
        if changed:
            self.on_change()

    async def scan(self) -> list[Network]:
        out = await nmcli(
            "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
            "ifname", self.iface, "--rescan", "auto",
        )
        best: dict[str, Network] = {}
        for line in out.splitlines():
            ssid, signal, security = (split_terse(line) + ["", "", ""])[:3]
            if not ssid or ssid == self.hotspot_ssid:
                continue
            net = Network(ssid, int(signal) if signal.isdigit() else 0, security not in ("", "--"))
            if ssid not in best or net.signal > best[ssid].signal:
                best[ssid] = net
        return sorted(best.values(), key=lambda n: -n.signal)

    async def _known_networks(self) -> int:
        out = await nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
        return sum(
            1
            for line in out.splitlines()
            if (split_terse(line) + [""])[1] == "802-11-wireless"
            and split_terse(line)[0] != HOTSPOT_PROFILE
        )

    async def start_hotspot(self) -> None:
        if not self.state.enabled:
            raise NetError("Wi-Fi setup isn't enabled on this device")
        async with self._lock:
            if self.state.hotspot:
                return
            try:
                self.state.networks = await self.scan()
            except NetError as e:
                log.warning("Wi-Fi scan failed: %s", e)
            log.info("Starting setup hotspot %s", self.hotspot_ssid)
            with contextlib.suppress(NetError):
                await nmcli("connection", "delete", "id", HOTSPOT_PROFILE)
            # Not `nmcli device wifi hotspot`: it leaves PMF optional, which the Pi's
            # Wi-Fi chip mishandles in AP mode, and iPhones then fail to join.
            await nmcli(
                "connection", "add", "type", "wifi", "ifname", self.iface,
                "con-name", HOTSPOT_PROFILE, "ssid", self.hotspot_ssid,
                "connection.autoconnect", "no",
                "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
                "ipv4.method", "shared", "ipv6.method", "disabled",
                "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn",
                "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
                "wifi-sec.pmf", "disable",
                "wifi-sec.psk", self.store.settings.hotspot_password,
            )
            await nmcli("--wait", "30", "connection", "up", "id", HOTSPOT_PROFILE, timeout=45)
            self._hotspot_since = self._last_activity = time.monotonic()
            await self.refresh()

    async def stop_hotspot(self) -> None:
        async with self._lock:
            await self._stop_hotspot_locked()

    async def _stop_hotspot_locked(self) -> None:
        with contextlib.suppress(NetError):
            await nmcli("connection", "down", "id", HOTSPOT_PROFILE)
        self._last_online = time.monotonic()
        self._grace = RETRY_GRACE
        await self.refresh()

    async def connect(self, ssid: str, password: str) -> None:
        """On failure the hotspot comes back."""
        if not self.state.enabled:
            raise NetError("Wi-Fi setup isn't enabled on this device")
        if not 1 <= len(ssid.encode()) <= 32:
            raise NetError("Network name must be 1-32 bytes")
        if password and not 8 <= len(password) <= 63:
            raise NetError("Wi-Fi passwords are 8-63 characters")
        async with self._lock:
            self.state.busy = True
            self.state.error = ""
            self.on_change()
            name = f"wifi-{ssid}"
            try:
                await self._stop_hotspot_locked()
                with contextlib.suppress(NetError):
                    await nmcli("connection", "delete", "id", name)
                args = [
                    "connection", "add", "type", "wifi", "ifname", self.iface,
                    "con-name", name, "ssid", ssid, "connection.autoconnect", "yes",
                ]
                if password:
                    args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
                await nmcli(*args)
                try:
                    await nmcli("--wait", "45", "connection", "up", "id", name, timeout=60)
                except NetError:
                    with contextlib.suppress(NetError):
                        await nmcli("connection", "delete", "id", name)
                    raise
                log.info("Joined Wi-Fi %r", ssid)
            except NetError as e:
                self.state.error = f"Couldn't join {ssid}: {friendly_error(str(e))}"
                log.warning("Couldn't join %r: %s", ssid, e)
            finally:
                self.state.busy = False
            await self.refresh()
        if not self.state.online:
            await self.start_hotspot()
        self.on_change()

    async def run(self) -> None:
        if not self.state.enabled:
            return
        try:
            await nmcli("-t", "-f", "RUNNING", "general")
        except (NetError, FileNotFoundError) as e:
            log.error("NetworkManager isn't available (%s); Wi-Fi setup disabled", e)
            self.state.enabled = False
            self.on_change()
            return
        last_warning = ""
        while True:
            try:
                await self._tick()
                last_warning = ""
            except NetError as e:
                if str(e) != last_warning:
                    log.warning("Wi-Fi check failed: %s", e)
                    last_warning = str(e)
            await asyncio.sleep(CHECK_EVERY)

    async def _tick(self) -> None:
        if self.state.busy:
            return
        await self.refresh()
        now = time.monotonic()
        if self.state.online:
            self._last_online = now
            return
        if not self.state.hotspot:
            if now - self._last_online > self._grace:
                await self.start_hotspot()
            return
        # step away from an unused hotspot now and then, e.g. to rejoin after a router reboot
        idle = now - max(self._hotspot_since, self._last_activity)
        if idle > HOTSPOT_IDLE and await self._known_networks():
            log.info("Setup hotspot unused; trying known networks again")
            await self.stop_hotspot()
