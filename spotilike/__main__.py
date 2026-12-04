"""Run SpotiLike: python3 -m spotilike [--port 80] [--wifi-setup]"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import socket
import sys
from pathlib import Path

import aiohttp

from . import __version__
from .auth import Pairing, Sessions
from .config import Store, default_state_dir
from .controller import Controller
from .device import Device
from .spotify import Spotify
from .tls import ensure_certificate
from .web import WebUI
from .wifi import WifiManager

log = logging.getLogger("spotilike")


async def supervise(name: str, run) -> None:
    while True:
        try:
            await run()
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s loop crashed; restarting in 5 s", name)
            await asyncio.sleep(5)


async def serve(args: argparse.Namespace, store: Store) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15),
        headers={"User-Agent": f"SpotiLike/{__version__}"},
    ) as session:
        spotify = Spotify(session, store)
        pairing = Pairing()
        sessions = Sessions(store)
        device = Device(store.settings.serial_port)
        wifi = WifiManager(store, args.iface, enabled=args.wifi_setup)
        controller = Controller(store, device, spotify, wifi, pairing)
        device.on_event = controller.on_button
        device.on_connection_change = controller.update_led
        pairing.on_change = controller.update_led

        def network_changed() -> None:
            controller.on_network_change()
            if not wifi.state.hotspot:
                sessions.drop_temporary()

        wifi.on_change = network_changed

        tls_context = None
        if args.https_port:
            tls_context = await asyncio.to_thread(ensure_certificate, store.dir, socket.gethostname())
        web = WebUI(store, controller, spotify, wifi, pairing, sessions, tls_context)
        try:
            runner = await web.start(args.host, args.port, args.https_port)
        except OSError as e:
            log.error("Can't listen on port %d: %s", args.port, e)
            sys.exit(1)

        tasks = [
            asyncio.create_task(supervise("button", device.run)),
            asyncio.create_task(supervise("spotify", controller.run)),
            asyncio.create_task(supervise("wifi", wifi.run)),
        ]
        controller.update_led()
        try:
            await stop.wait()
        finally:
            log.info("Shutting down")
            device.close()  # LED off while the port is still open
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await runner.cleanup()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="spotilike", description="Physical like button for Spotify.")
    parser.add_argument("--port", type=int, default=8080, help="web UI port (default 8080; 80 on the Pi)")
    parser.add_argument("--host", default=None, help="address to listen on (default: all)")
    parser.add_argument(
        "--https-port",
        type=int,
        default=0,
        help="serve the Spotify login callback over self-signed HTTPS (443 on the Pi; 0 = off)",
    )
    parser.add_argument(
        "--wifi-setup",
        action="store_true",
        help="manage Wi-Fi via NetworkManager and start a setup hotspot when offline",
    )
    parser.add_argument("--iface", default="wlan0", help="Wi-Fi interface (default wlan0)")
    parser.add_argument("--state-dir", type=Path, default=None, help="where settings and tokens live")
    parser.add_argument("--print-setup-info", action="store_true", help="print hotspot name/password and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    store = Store(args.state_dir or default_state_dir())

    if args.print_setup_info:
        wifi = WifiManager(store, args.iface)
        print(f"Setup hotspot:  {wifi.hotspot_ssid}")
        print(f"Password:       {store.settings.hotspot_password}")
        return

    asyncio.run(serve(args, store))


if __name__ == "__main__":
    main()
