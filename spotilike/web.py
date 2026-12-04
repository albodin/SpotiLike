"""Web UI and JSON API. The security model is described in the README."""

from __future__ import annotations

import asyncio
import contextlib
import html
import ipaddress
import json
import logging
import socket
import ssl
import time
from pathlib import Path

from aiohttp import web

from . import __version__
from .auth import PAIRING_TTL, Pairing, Sessions, describe_user_agent
from .config import ACTIONS, CLIENT_ID_RE, DEFAULT_GESTURES, HOLD_MS, TAP_WINDOW_MS, Store
from .controller import Controller
from .spotify import Spotify, SpotifyError
from .tls import callback_uri
from .wifi import HOTSPOT_ADDRESS, NetError, WifiManager

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
SESSION_COOKIE = "spotilike_session"
PAIR_COOKIE = "spotilike_pair"
SESSION_MAX_AGE = 365 * 24 * 3600
CGNAT = ipaddress.ip_network("100.64.0.0/10")  # e.g. Tailscale

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; connect-src 'self'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def host_allowed(host_header: str, hostname: str) -> bool:
    host = host_header.strip().lower()
    if host.startswith("["):  # [IPv6]:port
        name = host[1 : host.find("]")] if "]" in host else ""
    elif host.count(":") == 1:
        name = host.rsplit(":", 1)[0]
    else:
        name = host
    try:
        ipaddress.ip_address(name)
        return True  # DNS rebinding needs a name, so IP literals are safe
    except ValueError:
        pass
    name = name.rstrip(".")
    hostname = hostname.lower()
    return name in {hostname, f"{hostname}.local", "localhost"}


def client_allowed(remote: str | None, local_networks: list) -> bool:
    if not remote:
        return False
    try:
        ip = ipaddress.ip_address(remote.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip in CGNAT:
        return True
    return any(ip in net for net in local_networks if net.version == ip.version)


class LocalNetworks:

    def __init__(self) -> None:
        self._networks: list = []
        self._at = 0.0

    async def get(self) -> list:
        if time.monotonic() - self._at > 60:
            self._at = time.monotonic()
            with contextlib.suppress(OSError, ValueError, asyncio.TimeoutError):
                proc = await asyncio.create_subprocess_exec(
                    "ip", "-j", "addr", "show",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), 5)
                networks = []
                for iface in json.loads(out or b"[]"):
                    for addr in iface.get("addr_info", []):
                        with contextlib.suppress(KeyError, ValueError):
                            networks.append(
                                ipaddress.ip_network(f"{addr['local']}/{addr['prefixlen']}", strict=False)
                            )
                self._networks = networks
        return self._networks


class WebUI:
    def __init__(
        self,
        store: Store,
        controller: Controller,
        spotify: Spotify,
        wifi: WifiManager,
        pairing: Pairing,
        sessions: Sessions,
        tls_context: ssl.SSLContext | None = None,
    ):
        self.store = store
        self.controller = controller
        self.spotify = spotify
        self.wifi = wifi
        self.pairing = pairing
        self.sessions = sessions
        self.hostname = socket.gethostname()
        self.tls_context = tls_context
        self.https_enabled = False
        self.http_port = 80
        self.local_networks = LocalNetworks()
        self._tasks: set[asyncio.Task] = set()

    @property
    def callback_uri(self) -> str:
        return callback_uri(self.hostname)

    def app(self) -> web.Application:
        app = web.Application(
            middlewares=[self._headers_mw, self._client_mw, self._host_mw],
            client_max_size=16 * 1024,
        )
        r = app.router
        r.add_get("/", self._static("index.html"))
        r.add_get("/app.js", self._static("app.js"))
        r.add_get("/style.css", self._static("style.css"))
        r.add_get("/callback", self.spotify_callback)
        r.add_get("/api/state", self.get_state)
        r.add_post("/api/pair", self.pair_start)
        r.add_get("/api/pair", self.pair_check)
        r.add_delete("/api/pair", self.pair_cancel)
        r.add_get("/api/status", self.get_status)
        r.add_post("/api/spotify/login", self.spotify_login)
        r.add_post("/api/spotify/finish", self.spotify_finish)
        r.add_post("/api/spotify/logout", self.spotify_logout)
        r.add_post("/api/settings", self.post_settings)
        r.add_post("/api/wifi/connect", self.wifi_connect)
        r.add_post("/api/wifi/setup", self.wifi_setup)
        r.add_get("/api/devices", self.get_devices)
        r.add_post("/api/devices/revoke", self.revoke_device)
        r.add_post("/api/unpair", self.unpair)
        return app

    async def start(self, host: str | None, port: int, https_port: int = 0) -> web.AppRunner:
        runner = web.AppRunner(self.app(), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        self.http_port = port
        log.info("Web UI on http://%s.local%s", self.hostname, "" if port == 80 else f":{port}")
        if https_port and self.tls_context is not None:
            try:
                await web.TCPSite(runner, host, https_port, ssl_context=self.tls_context).start()
                self.https_enabled = https_port == 443  # Spotify's redirect URI has no port
                log.info("Spotify login callback on %s", self.callback_uri)
            except OSError as e:
                log.warning("Can't listen for HTTPS on port %d (%s); login will use copy and paste", https_port, e)
        return runner

    def _static(self, name: str):
        path = STATIC / name

        async def handler(request: web.Request) -> web.StreamResponse:
            return web.FileResponse(path)

        return handler

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @web.middleware
    async def _headers_mw(self, request: web.Request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as e:
            for k, v in SECURITY_HEADERS.items():
                e.headers.setdefault(k, v)
            raise
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    @web.middleware
    async def _client_mw(self, request: web.Request, handler):
        if not client_allowed(request.remote, await self.local_networks.get()):
            log.warning("Refused request from non-local address %s", request.remote)
            raise web.HTTPForbidden(text="Only available on the local network.\n")
        return await handler(request)

    @web.middleware
    async def _host_mw(self, request: web.Request, handler):
        if self.wifi.state.hotspot:
            self.wifi.note_setup_activity()
        if not host_allowed(request.host, self.hostname):
            if self.wifi.state.hotspot:
                # captive portal
                raise web.HTTPFound(f"http://{HOTSPOT_ADDRESS}/")
            raise web.HTTPMisdirectedRequest(text=f"Use http://{self.hostname}.local/\n")
        return await handler(request)

    def _session(self, request: web.Request) -> str | None:
        return self.sessions.verify(request.cookies.get(SESSION_COOKIE))

    def _require_session(self, request: web.Request) -> str:
        sid = self._session(request)
        if sid is None:
            raise web.HTTPUnauthorized(text="Not paired\n")
        return sid

    def _require_same_origin(self, request: web.Request) -> None:
        if request.headers.get("X-SpotiLike") != "1":
            raise web.HTTPForbidden(text="Missing X-SpotiLike header\n")
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden(text="Cross-origin request refused\n")

    def _authorize_change(self, request: web.Request) -> str:
        self._require_same_origin(request)
        return self._require_session(request)

    @staticmethod
    async def _json(request: web.Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="Expected JSON\n") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Expected a JSON object\n")
        return body

    @staticmethod
    def _error(message: str, status: int = 400) -> web.Response:
        return web.json_response({"error": message}, status=status)

    def _set_cookie(self, response: web.StreamResponse, name: str, value: str, max_age: int) -> None:
        response.set_cookie(name, value, max_age=max_age, path="/", httponly=True, samesite="Strict")

    async def get_state(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "paired": self._session(request) is not None,
                "hotspot": self.wifi.state.hotspot,
                "pairing_busy": self.pairing.pending(),
                "version": __version__,
            }
        )

    async def pair_start(self, request: web.Request) -> web.Response:
        self._require_same_origin(request)
        token = self.pairing.start()
        if token is None:
            return self._error("Another pairing request is already waiting for the button. Try again in a minute.", 409)
        response = web.json_response({"seconds": PAIRING_TTL})
        self._set_cookie(response, PAIR_COOKIE, token, PAIRING_TTL + 30)
        return response

    async def pair_check(self, request: web.Request) -> web.Response:
        token = request.cookies.get(PAIR_COOKIE, "")
        result = self.pairing.check(token)
        response = web.json_response({"status": result, "seconds": self.pairing.seconds_left()})
        if result == "approved":
            label = describe_user_agent(request.headers.get("User-Agent", ""))
            temporary = self.wifi.state.hotspot
            if temporary:
                label += " (Wi-Fi setup)"
            cookie = self.sessions.create(label, temporary=temporary)
            self._set_cookie(response, SESSION_COOKIE, cookie, SESSION_MAX_AGE)
            response.del_cookie(PAIR_COOKIE, path="/")
            log.info("Paired a new device: %s", label)
        return response

    async def pair_cancel(self, request: web.Request) -> web.Response:
        self._require_same_origin(request)
        self.pairing.cancel(request.cookies.get(PAIR_COOKIE, ""))
        response = web.json_response({"ok": True})
        response.del_cookie(PAIR_COOKIE, path="/")
        return response

    async def get_status(self, request: web.Request) -> web.Response:
        self._require_session(request)
        s = self.store.settings
        w = self.wifi.state
        status = self.controller.status()
        status["settings"] = {
            "client_id": s.client_id,
            "redirect_uri": s.redirect_uri,
            "brightness": s.brightness,
            "gestures": s.gestures,
            "tap_window_ms": s.tap_window_ms,
            "hold_ms": s.hold_ms,
        }
        status["wifi"] = {
            "enabled": w.enabled,
            "online": w.online,
            "hotspot": w.hotspot,
            "ssid": w.ssid,
            "address": w.address,
            "busy": w.busy,
            "error": w.error,
            "networks": [{"ssid": n.ssid, "signal": n.signal, "secure": n.secure} for n in w.networks],
            "hotspot_ssid": self.wifi.hotspot_ssid,
            "hotspot_password": s.hotspot_password,
        }
        status["hostname"] = self.hostname
        status["login"] = {
            "auto": self.https_enabled,
            "callback_uri": self.callback_uri,
            "paste_uri": s.redirect_uri,
        }
        return web.json_response(status)

    async def post_settings(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        body = await self._json(request)
        changes: dict = {}
        if "client_id" in body:
            client_id = str(body["client_id"]).strip()
            if not CLIENT_ID_RE.match(client_id):
                return self._error("A client ID is 32 hex characters (from the Spotify developer dashboard).")
            changes["client_id"] = client_id
        if "brightness" in body:
            try:
                changes["brightness"] = max(8, min(255, int(body["brightness"])))
            except (TypeError, ValueError):
                return self._error("Brightness must be a number")
        if "gestures" in body:
            gestures = body["gestures"]
            if not isinstance(gestures, dict) or not all(
                g in DEFAULT_GESTURES and a in ACTIONS for g, a in gestures.items()
            ):
                return self._error("Unknown gesture or action")
            changes["gestures"] = {**self.store.settings.gestures, **gestures}
        for key, (low, high) in (("tap_window_ms", TAP_WINDOW_MS), ("hold_ms", HOLD_MS)):
            if key in body:
                value = body[key]
                if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                    return self._error(f"{key} must be a whole number from {low} to {high}")
                changes[key] = value
        for key, value in changes.items():
            setattr(self.store.settings, key, value)
        self.store.save_settings()
        self.controller.update_led()
        return web.json_response({"ok": True})

    async def spotify_login(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        body = await self._json(request) if request.body_exists else {}
        auto = body.get("method") == "auto"
        if auto and not self.https_enabled:
            return self._error("Automatic login isn't available; use copy and paste.", 409)
        try:
            url = self.spotify.start_login(self.callback_uri if auto else None)
        except SpotifyError as e:
            return self._error(str(e), 409)
        return web.json_response({"url": url})

    async def spotify_callback(self, request: web.Request) -> web.Response:
        """No session check: the cross-site redirect carries no cookie, so the one-time state authorizes it."""
        log.info("Spotify login callback from %s", request.remote)
        try:
            await self.spotify.finish_login(str(request.url))
        except SpotifyError as e:
            log.warning("Spotify login callback failed: %s", e)
            return self._callback_page(False, str(e))
        self.controller.wake()
        return self._callback_page(True, "")

    def _callback_page(self, ok: bool, message: str) -> web.Response:
        home = f"http://{self.hostname}.local{'' if self.http_port == 80 else f':{self.http_port}'}/"
        title = "Spotify connected" if ok else "Spotify login didn't work"
        body = (
            "Your SpotiLike button is ready. Press it while a song plays."
            if ok
            else html.escape(message) + " Go back to SpotiLike and try again."
        )
        refresh = f'<meta http-equiv="refresh" content="2;url={home}">' if ok else ""
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>{title}</title><link rel="stylesheet" href="/style.css">{refresh}</head>
<body><main><section class="card"><h2>{"&#10003; " if ok else ""}{title}</h2>
<p>{body}</p><p><a class="button primary" href="{home}">Back to SpotiLike</a></p>
</section></main></body></html>"""
        return web.Response(text=page, content_type="text/html", status=200 if ok else 400)

    async def spotify_finish(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        body = await self._json(request)
        try:
            await self.spotify.finish_login(str(body.get("url", ""))[:4096])
        except SpotifyError as e:
            return self._error(str(e))
        self.controller.wake()
        return web.json_response({"ok": True})

    async def spotify_logout(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        self.spotify.logout()
        self.controller.wake()
        return web.json_response({"ok": True})

    async def wifi_connect(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        body = await self._json(request)
        ssid, password = str(body.get("ssid", "")), str(body.get("password", ""))
        if not self.wifi.state.enabled:
            return self._error("Wi-Fi setup isn't enabled on this device", 409)
        if not 1 <= len(ssid.encode()) <= 32:
            return self._error("Pick a network")
        if password and not 8 <= len(password) <= 63:
            return self._error("Wi-Fi passwords are 8-63 characters")
        # answer before the browser loses the hotspot
        self._spawn(self.wifi.connect(ssid, password))
        return web.json_response({"ok": True}, status=202)

    async def wifi_setup(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        if not self.wifi.state.enabled:
            return self._error("Wi-Fi setup isn't enabled on this device", 409)

        async def start() -> None:
            await asyncio.sleep(1)  # let the response reach the browser first
            try:
                await self.wifi.start_hotspot()
            except NetError as e:
                log.warning("Couldn't start setup hotspot: %s", e)
            self.controller.update_led()

        self._spawn(start())
        return web.json_response({"ok": True}, status=202)

    async def get_devices(self, request: web.Request) -> web.Response:
        sid = self._require_session(request)
        devices = self.sessions.list()
        for d in devices:
            d["current"] = d["id"] == sid
        return web.json_response({"devices": devices})

    async def revoke_device(self, request: web.Request) -> web.Response:
        self._authorize_change(request)
        body = await self._json(request)
        if not self.sessions.revoke(str(body.get("id", ""))):
            return self._error("No such device", 404)
        return web.json_response({"ok": True})

    async def unpair(self, request: web.Request) -> web.Response:
        sid = self._authorize_change(request)
        self.sessions.revoke(sid)
        response = web.json_response({"ok": True})
        response.del_cookie(SESSION_COOKIE, path="/")
        return response
