from __future__ import annotations

import base64
import hashlib
import hmac
import os


_PBKDF2_ALG = "pbkdf2_sha256"
_PBKDF2_DEFAULT_ITERS = 210_000


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode((value + pad).encode("ascii"))


def hash_password(password: str, *, iterations: int = _PBKDF2_DEFAULT_ITERS) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("password required")
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_PBKDF2_ALG}${iterations}${_b64u_encode(salt)}${_b64u_encode(dk)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        alg, iter_s, salt_b64, dk_b64 = encoded.split("$", 3)
    except ValueError:
        return False
    if alg != _PBKDF2_ALG:
        return False
    try:
        iterations = int(iter_s)
        salt = _b64u_decode(salt_b64)
        expected = _b64u_decode(dk_b64)
    except Exception:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def new_token(*, nbytes: int = 32) -> str:
    return _b64u_encode(os.urandom(nbytes))


def hmac_hex(secret: str, value: str) -> str:
    """HMAC a token so DB rows are non-replayable if leaked."""
    return hmac.new(secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()

