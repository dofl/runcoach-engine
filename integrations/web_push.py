"""Zero-dependency Web Push (VAPID RFC 8292 + RFC 8030) using OpenSSL CLI.

Uses payloadless (tickle) push with VAPID ES256 JWT so Android (Chrome/FCM, Firefox, Samsung Internet),
desktop browsers and iOS 16.4+ home-screen PWAs receive push notifications without C-extension pip packages.
On receipt, the Service Worker fetches `/api/notifications/latest` to display the full title & body.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from db import Database
from integrations import status


logger = logging.getLogger(__name__)


def is_valid_push_endpoint(url: str) -> bool:
    """Validate Web Push endpoint URL against SSRF (HTTPS only, public IPs only)."""
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or 443
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    if not addr_infos:
        return False
    for info in addr_infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            return False
    return True


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _parse_der_ecdsa_sig(der: bytes) -> bytes:
    """Convert ASN.1 DER ECDSA signature (SEQUENCE { INTEGER r, INTEGER s }) to raw 64-byte R||S."""
    if len(der) < 8 or der[0] != 0x30:
        raise ValueError("Invalid DER ECDSA signature")
    idx = 2
    if der[1] & 0x80:
        idx += der[1] & 0x7F
    if der[idx] != 0x02:
        raise ValueError("Missing R integer in DER signature")
    r_len = der[idx + 1]
    r_bytes = der[idx + 2 : idx + 2 + r_len]
    idx = idx + 2 + r_len
    if der[idx] != 0x02:
        raise ValueError("Missing S integer in DER signature")
    s_len = der[idx + 1]
    s_bytes = der[idx + 2 : idx + 2 + s_len]
    r = int.from_bytes(r_bytes, "big").to_bytes(32, "big")
    s = int.from_bytes(s_bytes, "big").to_bytes(32, "big")
    return r + s


class WebPushManager:
    def __init__(self, db: Database, data_dir: Path, subject: str = "mailto:runcoach@example.com"):
        self.db = db
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.priv_pem = self.data_dir / "vapid_private.pem"
        self.pub_txt = self.data_dir / "vapid_public.txt"
        self.subject = subject
        self._ensure_vapid_keys()

    def _ensure_vapid_keys(self) -> None:
        if self.priv_pem.is_file() and self.pub_txt.is_file():
            return
        # Generate P-256 EC private key via openssl and write atomically with 0600 permissions (no TOCTOU race)
        gen = subprocess.run(
            ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout"],
            check=True,
            capture_output=True,
        )
        fd = os.open(str(self.priv_pem), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, gen.stdout)
        finally:
            os.close(fd)
        # Extract uncompressed 65-byte public key (0x04 || X || Y) from SPKI DER (last 65 bytes of 91-byte P-256 SPKI)
        res = subprocess.run(
            ["openssl", "ec", "-in", str(self.priv_pem), "-pubout", "-outform", "DER"],
            check=True,
            capture_output=True,
        )
        raw_pub = res.stdout[-65:]
        if len(raw_pub) != 65 or raw_pub[0] != 0x04:
            raise RuntimeError("Failed to extract uncompressed P-256 VAPID public key")
        self.pub_txt.write_text(_b64url(raw_pub), encoding="utf-8")

    @property
    def public_key_b64url(self) -> str:
        return self.pub_txt.read_text(encoding="utf-8").strip()

    def _build_vapid_jwt(self, endpoint: str) -> str:
        parsed = urlparse(endpoint)
        aud = f"{parsed.scheme}://{parsed.netloc}"
        header = _b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        payload = _b64url(
            json.dumps(
                {"aud": aud, "exp": int(time.time()) + 12 * 3600, "sub": self.subject},
                separators=(",", ":"),
            ).encode()
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", str(self.priv_pem)],
            input=signing_input,
            capture_output=True,
            check=True,
        )
        sig_raw = _parse_der_ecdsa_sig(proc.stdout)
        return f"{header}.{payload}.{_b64url(sig_raw)}"

    def send_to_athlete(
        self,
        athlete_id: str,
        title: str,
        body: str,
        kind: str = "info",
        url: str = "/?tab=notifications",
        urgency: str | None = None,
        store: bool = True,
    ) -> dict[str, int]:
        """Store notification in inbox and push to all registered subscriptions (Android, desktop, iOS).

        Time-sensitive kinds use RFC 8030 ``Urgency: high`` so Android (FCM) delivers them while the phone
        is in Doze instead of batching them until the next maintenance window.
        """
        urgency = urgency or ("high" if kind in ("test", "morning", "run", "joint") else "normal")
        if store:
            self.db.add_notification(athlete_id, title=title, body=body, kind=kind, url=url)
        subs = self.db.list_push_subscriptions(athlete_id)
        sent = 0
        failed = 0
        problem = ""
        started = time.monotonic()
        pub_k = self.public_key_b64url
        for sub in subs:
            endpoint = sub["endpoint"]
            if not is_valid_push_endpoint(endpoint):
                logger.warning("Skipping invalid/unsafe Web Push endpoint for %s: %s", athlete_id, endpoint)
                failed += 1
                continue
            try:
                jwt = self._build_vapid_jwt(endpoint)
                resp = requests.post(
                    endpoint,
                    headers={
                        "TTL": "86400",
                        "Urgency": urgency,
                        "Authorization": f"vapid t={jwt}, k={pub_k}",
                        "Content-Length": "0",
                    },
                    timeout=12,
                )
                if resp.status_code in (200, 201, 202):
                    sent += 1
                elif resp.status_code in (404, 410):
                    # Subscription expired/revoked -> clean up
                    self.db.delete_push_subscription(endpoint)
                    failed += 1
                    problem = problem or "aanmelding van het apparaat verlopen"
                else:
                    problem = f"HTTP {resp.status_code}"
                    logger.warning(
                        "Web Push delivery failed for %s (HTTP %s): %s",
                        athlete_id,
                        resp.status_code,
                        (resp.text or "")[:200],
                    )
                    failed += 1
            except Exception as exc:
                logger.warning("Web Push delivery exception for %s: %s", athlete_id, exc)
                problem = f"{type(exc).__name__}: {exc}"
                failed += 1
        if subs:
            self._record(athlete_id, sent, len(subs), problem, int((time.monotonic() - started) * 1000))
        return {"subscriptions": len(subs), "sent": sent, "failed": failed}

    def _record(self, athlete_id: str, sent: int, total: int, problem: str, duration_ms: int) -> None:
        if sent:
            status.ok("webpush", athlete_id, db=self.db)
        else:
            status.fail("webpush", athlete_id, problem, db=self.db)
        message = f"Melding naar {sent} van {total} apparaten gestuurd." if sent else f"Melding niet verstuurd: {problem}"
        try:
            self.db.log_sync("push_notify", "ok" if sent else "error", message, athlete_id, duration_ms)
        except Exception as exc:
            logger.warning("Web Push not logged: %s", type(exc).__name__)
