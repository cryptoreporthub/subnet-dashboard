"""Zero-dependency SS58 address validation for Bittensor (prefix 42)."""

from __future__ import annotations

import hashlib

SS58_PREFIX = 42
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_MAX_LEN = 64


def _base58_decode(s: str) -> bytes:
    n = 0
    for ch in s:
        idx = _ALPHABET.find(ch)
        if idx < 0:
            raise ValueError("invalid base58 character")
        n = n * 58 + idx
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + body


def validate_ss58(address: object) -> str:
    """Return the stripped address if it is a valid prefix-42 SS58 string, else raise ValueError."""
    if not isinstance(address, str):
        raise ValueError("wallet must be a string")
    addr = address.strip()
    if not addr or len(addr) > _MAX_LEN:
        raise ValueError("invalid wallet address")
    raw = _base58_decode(addr)
    if len(raw) != 35 or raw[0] != SS58_PREFIX:
        raise ValueError("invalid wallet address")
    expected = hashlib.blake2b(b"SS58PRE" + raw[:33]).digest()[:2]
    if raw[33:] != expected:
        raise ValueError("invalid wallet address")
    return addr


def is_valid_ss58(address: object) -> bool:
    try:
        validate_ss58(address)
    except ValueError:
        return False
    return True
