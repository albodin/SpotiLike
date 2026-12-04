import asyncio
import os
import select
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from spotilike import wifi as wifi_module
from spotilike.config import Store
from spotilike.device import Device
from spotilike.wifi import HOTSPOT_PROFILE, NetError, WifiManager, split_terse


class FakeFirmware:
    """hostlink.py on the other end of a pseudo-terminal."""

    def __init__(self):
        self.master, self.slave = os.openpty()
        self.path = os.ttyname(self.slave)
        self.lines = []
        self.stopped = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        buf = b""
        while not self.stopped:
            if not select.select([self.master], [], [], 0.05)[0]:
                continue
            try:
                data = os.read(self.master, 1024)
            except OSError:
                return
            if not data:
                return
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                self.lines.append(line.decode())
                if line == b"ping":
                    os.write(self.master, b"pong spotilike 1\n")

    def send(self, text):
        os.write(self.master, text.encode())

    def unplug(self):
        # a thread blocked in read() keeps the fd open, so stop it first
        self.stopped = True
        self._thread.join()
        os.close(self.master)


async def wait_for(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_handshake_events_led_and_disconnect(self):
        fw = FakeFirmware()
        events, changes = [], []
        device = Device(fw.path, on_event=events.append, on_connection_change=lambda: changes.append(device.connected))
        device.set_led("hsv 85 255 80")  # before connecting: remembered
        task = asyncio.create_task(device.run())
        try:
            await wait_for(lambda: device.connected)
            await wait_for(lambda: "hsv 85 255 80" in fw.lines)
            fw.send("press\nrelease\ngarbage\n")
            await wait_for(lambda: events == ["press", "release"])
            device.set_led("off")
            device.set_led("off")  # unchanged: not re-sent
            await wait_for(lambda: "off" in fw.lines)
            await asyncio.sleep(0.1)
            self.assertEqual(fw.lines.count("off"), 1)
            fw.unplug()
            await wait_for(lambda: not device.connected)
            self.assertEqual(changes[:2], [True, False])
        finally:
            device.close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            os.close(fw.slave)

    async def test_wrong_device_is_not_used(self):
        master, slave = os.openpty()  # answers nothing
        device = Device(os.ttyname(slave))
        self.assertIsNone(await asyncio.to_thread(device._connect))
        os.close(master)
        os.close(slave)


class FakeNM:
    def __init__(self):
        self.calls = []
        self.wlan_connection = "preconfigured"
        self.connect_fails = False

    async def __call__(self, *args, timeout=30):
        self.calls.append(args)
        cmd = " ".join(args)
        if cmd.startswith("-t -f DEVICE,TYPE,STATE,CONNECTION device status"):
            state = "connected" if self.wlan_connection else "disconnected"
            return f"wlan0:wifi:{state}:{self.wlan_connection or ''}\nlo:loopback:connected (externally):lo\n"
        if cmd.startswith("-g 802-11-wireless.ssid"):
            return "Home\\:Net\n"
        if cmd.startswith("-g IP4.ADDRESS"):
            return "192.168.1.20/24\n"
        if "wifi list" in cmd:
            return "Home\\:Net:70:WPA2\nCafe:40:\nHome\\:Net:30:WPA2\n:10:WPA2\n"
        if cmd.startswith("-t -f NAME,TYPE connection show"):
            return f"preconfigured:802-11-wireless\n{HOTSPOT_PROFILE}:802-11-wireless\nlo:loopback\n"
        if cmd.startswith("connection down"):
            self.wlan_connection = None
            return ""
        if "connection up" in cmd:
            if self.connect_fails and args[-1] != HOTSPOT_PROFILE:
                raise NetError("Secrets were required, but not provided")
            self.wlan_connection = args[-1]
            return ""
        return ""


class WifiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name))
        self.nm = FakeNM()
        patcher = mock.patch.object(wifi_module, "nmcli", self.nm)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.wifi = WifiManager(self.store, enabled=True)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def test_split_terse(self):
        self.assertEqual(split_terse(r"My\:Net:70:WPA2"), ["My:Net", "70", "WPA2"])
        self.assertEqual(split_terse(r"back\\slash::"), ["back\\slash", "", ""])

    async def test_refresh_online(self):
        await self.wifi.refresh()
        st = self.wifi.state
        self.assertEqual((st.online, st.hotspot, st.address), (True, False, "192.168.1.20"))

    async def test_scan_dedupes_and_sorts(self):
        nets = await self.wifi.scan()
        self.assertEqual([(n.ssid, n.signal, n.secure) for n in nets], [("Home:Net", 70, True), ("Cafe", 40, False)])

    async def test_hotspot_after_grace_and_password_used(self):
        self.nm.wlan_connection = None
        self.wifi._last_online -= wifi_module.BOOT_GRACE + 1
        await self.wifi._tick()
        self.assertTrue(self.wifi.state.hotspot)
        hotspot_cmd = next(c for c in self.nm.calls if c[:2] == ("connection", "add") and "ap" in c)
        settings = dict(zip(hotspot_cmd[::2], hotspot_cmd[1::2], strict=False))
        self.assertEqual(settings["wifi-sec.psk"], self.store.settings.hotspot_password)
        self.assertEqual(settings["ssid"], self.wifi.hotspot_ssid)
        # iPhones can't join otherwise
        self.assertEqual(settings["wifi-sec.pmf"], "disable")
        self.assertEqual(settings["wifi-sec.key-mgmt"], "wpa-psk")
        self.assertEqual(settings["wifi-sec.pairwise"], "ccmp")
        self.assertIn(("--wait", "30", "connection", "up", "id", HOTSPOT_PROFILE), self.nm.calls)
        self.assertTrue(self.wifi.state.networks, "scanned before going into AP mode")

    async def test_no_hotspot_during_grace(self):
        self.nm.wlan_connection = None
        await self.wifi._tick()
        self.assertFalse(self.wifi.state.hotspot)

    async def test_connect_success_leaves_hotspot(self):
        await self.wifi.start_hotspot()
        await self.wifi.connect("Home:Net", "hunter2hunter2")
        self.assertFalse(self.wifi.state.hotspot)
        self.assertTrue(self.wifi.state.online)
        self.assertEqual(self.wifi.state.error, "")

    async def test_connect_failure_restores_hotspot(self):
        await self.wifi.start_hotspot()
        self.nm.connect_fails = True
        await self.wifi.connect("Home:Net", "wrongpassword")
        self.assertTrue(self.wifi.state.hotspot)
        self.assertIn("Couldn't join Home:Net", self.wifi.state.error)
        self.assertIn(("connection", "delete", "id", "wifi-Home:Net"), self.nm.calls)

    async def test_idle_hotspot_retries_known_networks(self):
        await self.wifi.start_hotspot()
        self.wifi._hotspot_since = self.wifi._last_activity = time.monotonic() - wifi_module.HOTSPOT_IDLE - 1
        await self.wifi._tick()
        self.assertFalse(self.wifi.state.hotspot)

    async def test_disabled(self):
        w = WifiManager(self.store, enabled=False)
        with self.assertRaises(NetError):
            await w.start_hotspot()


if __name__ == "__main__":
    unittest.main()
