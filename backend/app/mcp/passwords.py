# The connector's password, as a salted scrypt hash ("scrypt:N:r:p:salt:digest"),
# never stored in clear. Separated by ":" and not "$", which Docker Compose reads
# as the start of a variable in .env and removes. Hashes made before that, with
# "$" (the training app's format), still work. Standard library only.

import base64
import hashlib
import hmac
import secrets

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_password(password: str) -> str:
    """A new salted hash. The cost parameters are stored with it, so they can be
    raised later without breaking existing passwords."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32)
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}:{_b64(salt)}:{_b64(digest)}"


def _read(stored: str) -> tuple[int, int, int, bytes, bytes]:
    """(n, r, p, salt, digest) of a hash in either format. ValueError when it's
    damaged: a part missing, cut short or not what it should be."""
    scheme, n, r, p, salt, digest = stored.split("$" if "$" in stored else ":")
    salt, digest = base64.b64decode(salt, validate=True), base64.b64decode(digest, validate=True)
    if scheme != "scrypt" or len(salt) != 16 or len(digest) != 32:
        raise ValueError
    return int(n), int(r), int(p), salt, digest


def is_complete_hash(stored: str) -> bool:
    """Whether this is a whole hash from hashpw, one that a password can match."""
    try:
        n, r, p, _, _ = _read(stored)
    except ValueError:
        return False
    return n > 1 and n & (n - 1) == 0 and r > 0 and p > 0  # what scrypt accepts


# Checked against when no hash is set, so the answer takes the same time either way.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def verify_password(password: str, stored: str | None) -> bool:
    """True when `password` matches `stored`. With no stored hash it still does
    the work and returns False."""
    if not stored:
        stored, ok = _DUMMY_HASH, False
    else:
        ok = True
    try:
        n, r, p, salt, expected = _read(stored)
        candidate = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    except (ValueError, TypeError):  # a damaged hash is a "no", not a crash
        return False
    return hmac.compare_digest(candidate, expected) and ok
