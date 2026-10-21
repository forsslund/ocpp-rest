"""Credential hashing (OCPP 1.6 security profile 1: HTTP Basic Auth) and the
REST bearer check. Standard library only: scrypt from hashlib.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import secrets
import string

_N, _R, _P, _DKLEN = 2 ** 14, 8, 1, 32
_KEY_ALPHABET = string.ascii_letters + string.digits
REDACTED = "<redacted>"


def hash_key(key: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(key.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN)
    return "scrypt${}${}${}${}${}".format(
        _N, _R, _P,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"))


def verify_key(key: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(key.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, binascii.Error):
        return False
    return hmac.compare_digest(actual, expected)


def new_auth_key() -> str:
    """A key for a box: 20 ASCII letters and digits (~119 bits). The box
    gets it hex-encoded (40 characters, what Aura accepts) and sends the
    decoded bytes back as its Basic Auth password, so they must be text."""
    return "".join(secrets.choice(_KEY_ALPHABET) for _ in range(20))


def redact_config(action: str, args: dict) -> dict:
    """ChangeConfiguration args with an AuthorizationKey value hidden, for
    events and logs."""
    if action == "ChangeConfiguration" and isinstance(args, dict) and is_authorization_key(args.get("key")):
        return {**args, "value": REDACTED}
    return args


def is_authorization_key(key) -> bool:
    return isinstance(key, str) and key.lower() == "authorizationkey"


_KEY_VALUE = re.compile(r'("key"\s*:\s*"AuthorizationKey"\s*,\s*"value"\s*:\s*")[^"]*(")', re.IGNORECASE)


class RedactAuthorizationKey(logging.Filter):
    """For the `ocpp` library's logger, which logs every message it sends
    and receives at INFO (off in `main`, but not in every setup)."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "authorizationkey" in msg.lower():
            record.msg, record.args = _KEY_VALUE.sub(rf"\1{REDACTED}\2", msg), None
        return True


def parse_basic_auth(header: str | None) -> tuple[str, str] | None:
    """'Basic base64(user:password)' -> (user, password), or None."""
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    user, sep, password = decoded.partition(":")
    if not sep:
        return None
    return user, password


def bearer_ok(header: str | None, api_key: str) -> bool:
    if not header:
        return False
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), api_key)
