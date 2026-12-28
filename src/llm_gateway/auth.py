"""API-key authentication for gateway clients."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping


def extract_key(authorization: str | None, x_api_key: str | None) -> str | None:
    """Pull the presented key out of ``Authorization: Bearer`` or ``X-API-Key``."""
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    return None


class KeyAuthenticator:
    """Checks presented keys against the configured set in constant time.

    Secrets are hashed once at start-up. A presented key is hashed and compared
    against every stored digest with :func:`hmac.compare_digest`, without
    stopping at the first match, so response time does not reveal which key (or
    how much of one) matched.
    """

    def __init__(self, keys: Mapping[str, str]) -> None:
        self._digests = {
            name: hashlib.sha256(secret.encode()).digest() for name, secret in keys.items()
        }

    def __len__(self) -> int:
        return len(self._digests)

    def authenticate(self, presented: str | None) -> str | None:
        """Return the client name for ``presented``, or ``None`` if it is not valid."""
        candidates = [hashlib.sha256((presented or "").encode()).digest()]
        if presented and not presented.isascii():
            # Header bytes reach us decoded as Latin-1, but most clients send
            # UTF-8, so a non-ASCII key also has to be compared as raw bytes.
            raw = presented.encode("latin-1", errors="replace")
            candidates.append(hashlib.sha256(raw).digest())
        matched: str | None = None
        for name, digest in self._digests.items():
            for candidate in candidates:
                if hmac.compare_digest(candidate, digest):
                    matched = name
        return matched if presented else None
