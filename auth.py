"""Authentication and stateless session helpers using Python standard library."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookies
import secrets
import time
from typing import Optional

SESSION_COOKIE_NAME = "pf_session"
PBKDF2_ITERATIONS = 200_000
DEFAULT_SESSION_TTL = 604_800  # 7 days


def hash_password(password: str) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random 16-byte salt."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_b64}${dk_b64}"


DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(24))


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    if not password or not stored_hash:
        return False
    try:
        algo, iter_str, salt_b64, dk_b64 = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(dk_b64.encode("ascii"))
    except (ValueError, TypeError):
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(candidate, expected)


def dummy_verify_password(password: str) -> None:
    """Run a constant-work PBKDF2 verification against a dummy hash for unknown users."""
    verify_password(password or "dummy-password", DUMMY_PASSWORD_HASH)


def create_session_token(
    secret: str,
    username: str,
    ttl_seconds: int = DEFAULT_SESSION_TTL,
    token_version: int = 0,
) -> str:
    """Create a stateless HMAC-SHA256 signed session token with username, expiration, and token_version."""
    if not secret:
        raise ValueError("Session secret must not be empty")
    uname = (username or "").strip().lower()
    if not uname:
        raise ValueError("Username must not be empty")
    expires_at = int(time.time()) + int(ttl_seconds)
    nonce = secrets.token_urlsafe(12)
    payload = f"{uname}|{expires_at}|{int(token_version)}|{nonce}".encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{payload_b64}.{sig_b64}"


def verify_session_token_details(token: Optional[str], secret: str) -> Optional[tuple[str, int]]:
    """Validate an HMAC-SHA256 signed session token and return (username, token_version), or None."""
    if not token or not secret or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig_b64, expected_b64):
            return None
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        if "|" not in payload:
            return None
        parts = payload.split("|")
        if len(parts) >= 4:
            uname, exp_str, ver_str, _nonce = parts[0], parts[1], parts[2], parts[3]
            if not uname:
                return None
            expires_at = int(exp_str)
            token_version = int(ver_str)
            return (uname, token_version) if time.time() < expires_at else None
        if len(parts) == 3:
            uname, exp_str, _nonce = parts
            if not uname:
                return None
            expires_at = int(exp_str)
            return (uname, 0) if time.time() < expires_at else None
        return None
    except (ValueError, TypeError):
        return None


def verify_session_token_user(token: Optional[str], secret: str) -> Optional[str]:
    """Validate an HMAC-SHA256 signed session token and return the username, or None."""
    details = verify_session_token_details(token, secret)
    return details[0] if details else None


def verify_session_token(token: Optional[str], secret: str) -> bool:
    """Validate an HMAC-SHA256 signed session token and check expiration."""
    return verify_session_token_user(token, secret) is not None


def extract_session_cookie(cookie_header: Optional[str]) -> Optional[str]:
    """Extract the session token from a Cookie request header."""
    if not cookie_header:
        return None
    cookie = http.cookies.SimpleCookie()
    try:
        cookie.load(cookie_header)
    except http.cookies.CookieError:
        return None
    morsel = cookie.get(SESSION_COOKIE_NAME)
    return morsel.value if morsel else None


def build_session_cookie(token: str, max_age: int = DEFAULT_SESSION_TTL, secure: bool = False) -> str:
    """Build Set-Cookie header value for an authenticated session."""
    parts = [
        f"{SESSION_COOKIE_NAME}={token}",
        f"Max-Age={int(max_age)}",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def build_clear_cookie(secure: bool = False) -> str:
    """Build Set-Cookie header value that clears the session cookie."""
    parts = [
        f"{SESSION_COOKIE_NAME}=",
        "Max-Age=0",
        "Path=/",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)
