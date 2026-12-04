"""Self-signed HTTPS for the Spotify login callback, https://<hostname>.local/callback."""

from __future__ import annotations

import contextlib
import logging
import os
import ssl
import subprocess
import time
from pathlib import Path

log = logging.getLogger(__name__)

CERT_DAYS = 397  # longest validity Apple accepts
RENEW_BEFORE_DAYS = 30


def callback_uri(hostname: str) -> str:
    return f"https://{hostname.lower()}.local/callback"


def _usable(cert: Path, key: Path, names: set[str]) -> bool:
    if not (cert.exists() and key.exists()):
        return False
    try:
        info = ssl._ssl._test_decode_cert(str(cert))  # type: ignore[attr-defined]
        sans = {value.lower() for kind, value in info.get("subjectAltName", ()) if kind == "DNS"}
        expires = ssl.cert_time_to_seconds(info["notAfter"])
    except (OSError, ValueError, KeyError, ssl.SSLError):
        return False
    return names <= sans and expires - time.time() > RENEW_BEFORE_DAYS * 86400


def _generate(cert: Path, key: Path, hostname: str) -> bool:
    name = f"{hostname.lower()}.local"
    tmp_cert, tmp_key = cert.with_suffix(".tmp"), key.with_suffix(".tmp")
    cmd = [
        "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
        "-nodes", "-sha256", "-days", str(CERT_DAYS), "-subj", f"/CN={name}",
        "-addext", f"subjectAltName=DNS:{name},DNS:{hostname.lower()}",
        "-addext", "extendedKeyUsage=serverAuth",
        "-addext", "keyUsage=critical,digitalSignature",
        "-addext", "basicConstraints=critical,CA:FALSE",
        "-keyout", str(tmp_key), "-out", str(tmp_cert),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("Can't create HTTPS certificate: %s", e)
        return False
    if result.returncode != 0:
        log.warning("Can't create HTTPS certificate: %s", result.stderr.strip()[-300:])
        return False
    os.chmod(tmp_key, 0o600)
    os.replace(tmp_key, key)
    os.replace(tmp_cert, cert)
    log.info("Created HTTPS certificate for %s", name)
    return True


def ensure_certificate(directory: Path, hostname: str) -> ssl.SSLContext | None:
    """None if no certificate can be made."""
    cert, key = directory / "tls-cert.pem", directory / "tls-key.pem"
    names = {f"{hostname.lower()}.local"}
    if not _usable(cert, key, names) and not _generate(cert, key, hostname):
        return None
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    try:
        context.load_cert_chain(cert, key)
    except (OSError, ssl.SSLError) as e:
        log.warning("Can't load HTTPS certificate: %s", e)
        with contextlib.suppress(OSError):
            cert.unlink()  # regenerate next start
        return None
    return context
