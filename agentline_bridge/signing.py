"""Standard Webhooks signing (https://www.standardwebhooks.com), as MCP Events uses it.

signed content = f"{webhook-id}.{webhook-timestamp}.{body}"
signature      = "v1," + base64(HMAC-SHA256(key, signed content))
key            = base64-decode(secret without the "whsec_" prefix), 24-64 bytes
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time

PREFIX = "whsec_"


class InvalidSecret(ValueError):
    pass


def decode_secret(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith(PREFIX):
        raise InvalidSecret("secret must start with whsec_")
    try:
        key = base64.b64decode(secret[len(PREFIX):], validate=True)
    except (binascii.Error, ValueError) as e:
        raise InvalidSecret("secret is not valid base64") from e
    if not 24 <= len(key) <= 64:
        raise InvalidSecret("secret must decode to 24-64 bytes")
    return key


def sign(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    key = decode_secret(secret)
    content = msg_id.encode() + b"." + str(timestamp).encode() + b"." + body
    return "v1," + base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()


def signature_header(secrets: list[str], msg_id: str, timestamp: int, body: bytes) -> str:
    """Space-separated signatures, one per active secret (rotation window)."""
    return " ".join(sign(s, msg_id, timestamp, body) for s in secrets)


def verify(secret: str, headers: dict[str, str], body: bytes, tolerance_s: int = 300, now: int | None = None) -> bool:
    """Receiver-side verification (used by tests and the local dev receiver)."""
    h = {k.lower(): v for k, v in headers.items()}
    msg_id, ts, sigs = h.get("webhook-id"), h.get("webhook-timestamp"), h.get("webhook-signature")
    if not (msg_id and ts and sigs):
        return False
    try:
        ts_i = int(ts)
    except ValueError:
        return False
    now = int(time.time()) if now is None else now
    if abs(now - ts_i) > tolerance_s:
        return False
    expected = sign(secret, msg_id, ts_i, body).encode()
    return any(hmac.compare_digest(expected, s.encode()) for s in sigs.split(" ") if s)
