"""USB serial link to the button. The protocol is in Uno_IR_KMK/board/hostlink.py."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable

import serial
from serial.tools import list_ports

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
RETRY_SECONDS = 2.0


def candidate_ports() -> list[str]:
    preferred, maybe = [], []
    for p in sorted(list_ports.comports(), key=lambda p: p.device):
        text = " ".join(
            filter(None, (p.interface, p.description, p.manufacturer, p.product))
        ).lower()
        # The data port's USB interface is named "CircuitPython CDC2 ..."
        if "cdc2" in text:
            preferred.append(p.device)
        elif any(word in text for word in ("circuitpython", "odd inputs", "picnic")):
            maybe.append(p.device)
    return preferred + maybe


class Device:
    """Callbacks run on the asyncio loop."""

    def __init__(
        self,
        port: str = "",
        on_event: Callable[[str], None] | None = None,
        on_connection_change: Callable[[], None] | None = None,
    ):
        self.configured_port = port
        self.on_event = on_event or (lambda event: None)
        self.on_connection_change = on_connection_change or (lambda: None)
        self.port: str | None = None
        self._serial: serial.Serial | None = None
        self._led = b"off\n"
        self._lock = threading.Lock()
        self._stopping = False
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def connected(self) -> bool:
        return self._serial is not None

    def set_led(self, command: str) -> None:
        line = (command + "\n").encode()
        if line != self._led:
            self._led = line
            self._write(line)

    def _write(self, line: bytes) -> None:
        with self._lock:
            ser = self._serial
            if ser is None:
                return
            try:
                ser.write(line)
            except (serial.SerialException, OSError) as e:
                log.debug("Write failed: %s", e)

    def _probe(self, port: str) -> serial.Serial | None:
        try:
            ser = serial.Serial(port, 115200, timeout=0.25, write_timeout=1)
        except (serial.SerialException, OSError) as e:
            log.debug("Can't open %s: %s", port, e)
            return None
        try:
            ser.reset_input_buffer()
            ser.write(b"ping\n")
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                line = ser.readline().strip()
                if line.startswith(b"pong spotilike"):
                    version = line.split()[-1].decode(errors="replace")
                    if version != str(PROTOCOL_VERSION):
                        log.warning(
                            "Button firmware speaks protocol %s, expected %s",
                            version,
                            PROTOCOL_VERSION,
                        )
                    return ser
        except (serial.SerialException, OSError) as e:
            log.debug("Probe of %s failed: %s", port, e)
        ser.close()
        return None

    def _connect(self) -> serial.Serial | None:
        ports = [self.configured_port] if self.configured_port else candidate_ports()
        for port in ports:
            ser = self._probe(port)
            if ser is not None:
                ser.timeout = 1.0
                return ser
        return None

    def _read_until_disconnected(self, ser: serial.Serial) -> None:
        assert self._loop is not None
        while not self._stopping:
            try:
                line = ser.readline()
            except (serial.SerialException, OSError, TypeError) as e:
                # pyserial raises TypeError when the port is closed mid-read
                if not self._stopping:
                    log.info("Button disconnected: %s", e)
                return
            event = line.strip().decode(errors="replace")
            if event in ("press", "release"):
                self._loop.call_soon_threadsafe(self.on_event, event)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        warned = False
        try:
            while True:
                ser = await asyncio.to_thread(self._connect)
                if ser is None:
                    if not warned:
                        log.warning("Button not found; will keep looking")
                        warned = True
                    await asyncio.sleep(RETRY_SECONDS)
                    continue
                warned = False
                with self._lock:
                    self._serial = ser
                    self.port = ser.port
                log.info("Button connected on %s", ser.port)
                self._write(self._led)
                self.on_connection_change()
                try:
                    await asyncio.to_thread(self._read_until_disconnected, ser)
                finally:
                    with self._lock:
                        self._serial = None
                        self.port = None
                    ser.close()
                    self.on_connection_change()
                await asyncio.sleep(RETRY_SECONDS)
        finally:
            self._stopping = True

    def close(self) -> None:
        self._stopping = True
        self._write(b"off\n")
        with self._lock:
            ser, self._serial = self._serial, None
        if ser is not None:
            ser.close()
