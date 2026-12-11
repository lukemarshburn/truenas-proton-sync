"""Web UI password + signed session cookies."""
import base64
import hashlib
import hmac
import os
import secrets
import time

from . import db

COOKIE = "protonsync_session"
MAX_AGE = 30 * 86400


def _secret() -> bytes:
    s = db.get_setting("session_secret")
    if not s:
        s = secrets.token_hex(32)
        db.set_setting("session_secret", s)
    return bytes.fromhex(s)


def setup_needed() -> bool:
    return not db.get_setting("admin_hash") and not os.environ.get("WEB_PASSWORD")


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 300_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def verify_password(pw: str) -> bool:
    env_pw = os.environ.get("WEB_PASSWORD")
    if env_pw:
        return hmac.compare_digest(pw.encode(), env_pw.encode())
    stored = db.get_setting("admin_hash")
    if not stored:
        return False
    _, salt, dk = stored.split("$")
    test = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 300_000)
    return hmac.compare_digest(test.hex(), dk)


def set_password(pw: str) -> None:
    db.set_setting("admin_hash", hash_password(pw))
    # Rotating the secret logs out every other session.
    db.set_setting("session_secret", secrets.token_hex(32))


def make_token() -> str:
    exp = str(int(time.time()) + MAX_AGE)
    sig = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(f"{exp}.{sig}".encode()).decode()


def check_token(token: str | None) -> bool:
    if not token:
        return False
    try:
        exp, sig = base64.urlsafe_b64decode(token.encode()).decode().split(".")
    except Exception:  # noqa: BLE001
        return False
    good = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, good) and int(exp) > time.time()
