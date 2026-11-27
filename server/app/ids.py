"""ULID helpers.

ULIDs are lexicographically sortable, collision-resistant identifiers used for
all primary keys. Display identifiers (`paper_no`) are deliberately kept
separate from database identity.
"""

from __future__ import annotations

import os
import time

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def ulid() -> str:
    timestamp_ms = int(time.time() * 1000)
    randomness = int.from_bytes(os.urandom(10), "big")
    return _encode((timestamp_ms << 80) | randomness, 26)


def new_id(prefix: str) -> str:
    return f"{prefix}_{ulid()}"


def short(value: str, length: int = 8) -> str:
    """Short stable fragment used inside Evidence IDs (uppercase)."""
    cleaned = "".join(ch for ch in value if ch.isalnum())
    return cleaned[-length:].upper()
