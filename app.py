"""Zero-dependency HTTP server and REST API for myfinance."""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import mimetypes
import os
import re
import signal
import sqlite3
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import auth
import db
import users

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MB limit for JSON imports
AUTH_MAX_BODY_BYTES = 16 * 1024  # 16 KB limit for auth payloads
MAX_DRAIN_BYTES = 65536
MAX_CONCURRENT_REQUESTS = 64
MAX_INT64 = (1 << 63) - 1
RATE_LIMIT_MAX_TRACKED_IPS = 1024
RATE_LIMIT_BUCKETS: Dict[str, Tuple[int, int]] = {
    "login": (10, 300),
    "login_user": (10, 300),
    "register": (5, 900),
    "setup": (10, 300),
    "password": (10, 300),
}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_VALID_TX_TYPES = frozenset({"expense", "income", "transfer"})
_DEFAULT_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")


class PayloadTooLargeError(Exception):
    """Raised when a request body exceeds the route's maximum allowed byte size."""


class _ClientReadError(Exception):
    """Raised when reading the client request body fails due to timeout or socket error."""

    def __init__(self, message: str = "Failed to read request body", status: int = HTTPStatus.BAD_REQUEST) -> None:
        super().__init__(message)
        self.status = status


def _allow_registration() -> bool:
    """Parse ALLOW_REGISTRATION strictly (truthy: 1/true/yes/on; default 0)."""
    raw = os.environ.get("ALLOW_REGISTRATION", "0").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _trusted_proxy_networks() -> Tuple[ipaddress._BaseNetwork, ...]:
    """Return configured TRUSTED_PROXIES CIDRs, or default private/loopback networks when unset."""
    raw = os.environ.get("TRUSTED_PROXIES", "").strip()
    if raw:
        nets: List[ipaddress._BaseNetwork] = []
        for item in raw.split(","):
            entry = item.strip()
            if not entry:
                continue
            try:
                nets.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                logging.warning("Ignoring invalid TRUSTED_PROXIES entry: %r", entry)
        return tuple(nets)
    return _DEFAULT_TRUSTED_PROXY_NETS


def _normalize_ip(raw_ip: str) -> Optional[ipaddress._BaseAddress]:
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


def _ip_in_networks(addr: ipaddress._BaseAddress, nets: Tuple[ipaddress._BaseNetwork, ...]) -> bool:
    return any(addr.version == net.version and addr in net for net in nets)


def _parse_positive_int64(raw: Any, field_name: str = "id") -> int:
    """Parse a positive 64-bit signed integer ID (1 .. 2^63-1), rejecting bool, float, and invalid strings."""
    if raw is None or isinstance(raw, (bool, float)):
        raise ValueError(f"Invalid {field_name}")
    if isinstance(raw, str):
        s = raw.strip()
        if not s or not s.isascii() or not s.isdigit():
            raise ValueError(f"Invalid {field_name}")
        val = int(s)
    elif isinstance(raw, int):
        val = raw
    else:
        raise ValueError(f"Invalid {field_name}")
    if val < 1 or val > MAX_INT64:
        raise ValueError(f"Invalid {field_name}")
    return val


def _split_host_port(raw_host: str) -> Tuple[str, str]:
    """Return (hostname_lower, full_netloc_lower) from a Host header value."""
    netloc = raw_host.strip().lower()
    if not netloc:
        return "", ""
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1:
            return netloc, netloc
        return netloc[1:end], netloc
    if netloc.count(":") == 1:
        hostname, _port = netloc.split(":", 1)
        return hostname, netloc
    return netloc, netloc


def _entry_has_port(entry: str) -> bool:
    if entry.startswith("["):
        return "]:" in entry
    return entry.count(":") == 1


def _verify_user_credentials(
    username: str,
    password: str,
    base_db_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Verify credentials for `username` and return user dict if valid, else None."""
    uname = str(username or "").strip().lower()
    if not uname or not isinstance(password, str) or not password:
        auth.dummy_verify_password("dummy-password")
        return None
    user = users.get_user(uname, base_db_path=base_db_path)
    if not user:
        auth.dummy_verify_password(password)
        return None
    pw_hash = user.get("password_hash") or ""
    if not pw_hash:
        auth.dummy_verify_password(password)
        return None
    return user if auth.verify_password(password, pw_hash) else None


class FinanceHTTPServer(ThreadingHTTPServer):
    """Configured ThreadingHTTPServer carrying DB path, rate-limiter, and auth semaphore."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: Tuple[str, int], RequestHandlerClass: Any, db_path: Optional[str] = None) -> None:
        self.db_path = db_path
        self.rate_lock = threading.Lock()
        self.rate_buckets: Dict[str, Dict[str, List[float]]] = {}
        self.auth_semaphore = threading.BoundedSemaphore(8)
        self.request_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(server_address, RequestHandlerClass)


class FinanceHandler(BaseHTTPRequestHandler):
    """REST API and static SPA request handler."""

    server_version = "myfinance"
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(30)

    def version_string(self) -> str:
        return self.server_version

    @property
    def db_path(self) -> Optional[str]:
        return getattr(self.server, "db_path", None)

    def _reset_request_state(self) -> None:
        self._body_consumed = False
        self._auth_context_cache: Optional[Tuple[bool, Optional[Dict[str, Any]], int]] = None

    def _auth_sem(self) -> Any:
        return getattr(self.server, "auth_semaphore", None) or contextlib.nullcontext()

    def _trust_proxy(self) -> bool:
        return os.environ.get("TRUST_PROXY", "").strip() == "1"

    def _is_trusted_proxy_peer(self) -> bool:
        if not self._trust_proxy():
            return False
        peer = self.client_address[0] if self.client_address else ""
        if not peer:
            return False
        addr = _normalize_ip(peer)
        if addr is None:
            return False
        return _ip_in_networks(addr, _trusted_proxy_networks())

    def _is_https_request(self) -> bool:
        if not self._is_trusted_proxy_peer():
            return False
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[-1].strip().lower()
        return proto == "https"

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else "unknown"
        if self._is_trusted_proxy_peer():
            trusted_nets = _trusted_proxy_networks()
            xff = self.headers.get("X-Forwarded-For") or ""
            rightmost_valid: Optional[str] = None
            for part in reversed(xff.split(",")):
                candidate = part.strip()
                if not candidate:
                    continue
                addr = _normalize_ip(candidate)
                if addr is None:
                    continue
                ip_str = str(addr)
                if rightmost_valid is None:
                    rightmost_valid = ip_str
                if not _ip_in_networks(addr, trusted_nets):
                    return ip_str
            if rightmost_valid is not None:
                return rightmost_valid
        return peer

    def _expected_host(self) -> Optional[str]:
        host_headers = self.headers.get_all("Host") or []
        if len(host_headers) != 1:
            return None
        host = host_headers[0].strip().lower()
        if not host:
            return None
        if self._is_trusted_proxy_peer():
            xfh = (self.headers.get("X-Forwarded-Host") or "").strip()
            if xfh:
                last = xfh.split(",")[-1].strip().lower()
                if last:
                    host = last
        if any(ch.isspace() or ch in "/\\@" for ch in host):
            return None
        return host

    def _verify_allowed_host(self) -> bool:
        """Enforce ALLOWED_HOSTS or loopback Host restriction when bound to loopback."""
        expected_host = self._expected_host()
        if not expected_host:
            return False
        hostname, netloc = _split_host_port(expected_host)
        if not hostname:
            return False

        raw_allowed = os.environ.get("ALLOWED_HOSTS", "").strip()
        if raw_allowed:
            entries = [e.strip().lower() for e in raw_allowed.split(",") if e.strip()]
            for entry in entries:
                if _entry_has_port(entry):
                    if netloc == entry:
                        return True
                else:
                    if hostname == entry.strip("[]"):
                        return True
            return False

        if not self._trust_proxy():
            bind_addr = getattr(self.server, "server_address", ("", 0))[0]
            bind_host = str(bind_addr).strip().lower().strip("[]")
            if bind_host in _LOOPBACK_HOSTS and hostname not in _LOOPBACK_HOSTS:
                return False
        return True

    def _verify_csrf_origin(self) -> bool:
        """Validate Host, Sec-Fetch-Site, and Origin/Referer for mutating requests."""
        expected_host = self._expected_host()
        if not expected_host:
            return False
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False
        expected_scheme = "https" if self._is_https_request() else "http"
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed_origin = urlparse(origin)
            return (
                parsed_origin.scheme.lower() == expected_scheme
                and parsed_origin.netloc.lower() == expected_host
            )
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            parsed_ref = urlparse(referer)
            return (
                parsed_ref.scheme.lower() == expected_scheme
                and parsed_ref.netloc.lower() == expected_host
            )
        return True

    def _consume_rate_slot(self, bucket: str, key: Optional[str] = None) -> Optional[float]:
        """Atomically prune, check limit, and consume one rate-limit slot (true LRU).

        Returns the recorded timestamp on success, or None when rate-limited.
        """
        server = self.server
        if not hasattr(server, "rate_lock"):
            return 0.0
        max_attempts, window = RATE_LIMIT_BUCKETS.get(bucket, (10, 300))
        bucket_key = key if key is not None else self._client_ip()
        now = time.monotonic()
        with server.rate_lock:
            store = server.rate_buckets.setdefault(bucket, {})
            existing = store.pop(bucket_key, None)
            recent = [ts for ts in existing if now - ts < window] if existing else []
            if len(recent) >= max_attempts:
                store[bucket_key] = recent
                return None
            if len(store) >= RATE_LIMIT_MAX_TRACKED_IPS:
                expired = [
                    k for k, ts_list in store.items()
                    if not any(now - ts < window for ts in ts_list)
                ]
                for k in expired:
                    store.pop(k, None)
                while len(store) >= RATE_LIMIT_MAX_TRACKED_IPS:
                    oldest_key = next(iter(store))
                    store.pop(oldest_key, None)
            recent.append(now)
            store[bucket_key] = recent
            return now

    def _refund_rate_slot(self, bucket: str, ts: Optional[float], key: Optional[str] = None) -> None:
        """Remove a single request timestamp from a rate-limit bucket without clearing prior failures."""
        if ts is None:
            return
        server = self.server
        if not hasattr(server, "rate_lock"):
            return
        bucket_key = key if key is not None else self._client_ip()
        with server.rate_lock:
            store = server.rate_buckets.get(bucket)
            if not store or bucket_key not in store:
                return
            entries = store[bucket_key]
            try:
                entries.remove(ts)
            except ValueError:
                return
            if not entries:
                store.pop(bucket_key, None)

    def _clear_rate_hits(self, bucket: str, key: Optional[str] = None) -> None:
        server = self.server
        if not hasattr(server, "rate_lock"):
            return
        bucket_key = key if key is not None else self._client_ip()
        with server.rate_lock:
            store = server.rate_buckets.get(bucket)
            if store:
                store.pop(bucket_key, None)

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("QUIET_LOGS") == "1":
            return
        super().log_message(fmt, *args)

    def _send_security_headers(self, is_api: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if is_api:
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "public, max-age=300")

    def _parse_content_length(self) -> Optional[int]:
        """Strictly parse a single ASCII-digit Content-Length header, or return None if absent."""
        cl_headers = self.headers.get_all("Content-Length") or []
        if len(cl_headers) > 1:
            self.close_connection = True
            self._body_consumed = True
            raise ValueError("Multiple Content-Length headers are not allowed")
        if not cl_headers:
            return None
        raw_len = cl_headers[0].strip()
        if not raw_len or not raw_len.isascii() or not raw_len.isdigit():
            self.close_connection = True
            self._body_consumed = True
            raise ValueError("Invalid Content-Length header")
        return int(raw_len)

    def _drain_or_close_body(self) -> None:
        """Drain small unconsumed request bodies or mark connection closed to prevent keep-alive desync."""
        if getattr(self, "_body_consumed", False) or self.close_connection:
            return
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return
        try:
            length = self._parse_content_length()
        except ValueError:
            self.close_connection = True
            return
        if length is None:
            self._body_consumed = True
            return
        if length < 0 or length > MAX_DRAIN_BYTES:
            self.close_connection = True
            return
        if length > 0:
            try:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(remaining)
                    if not chunk:
                        self.close_connection = True
                        return
                    remaining -= len(chunk)
            except OSError:
                self.close_connection = True
                return
        self._body_consumed = True

    def _reject_transfer_encoding(self) -> bool:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._body_consumed = True
            self._send_json(
                HTTPStatus.NOT_IMPLEMENTED,
                {"error": "Transfer-Encoding is not supported"},
            )
            return True
        return False

    def _send_json(
        self,
        status: int,
        payload: Any,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        if getattr(self, "command", None) in ("POST", "PUT", "DELETE"):
            self._drain_or_close_body()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers(is_api=True)
        if self.close_connection:
            self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_text(
        self,
        status: int,
        text: str,
        content_type: str = "text/plain; charset=utf-8",
        filename: Optional[str] = None,
    ) -> None:
        if getattr(self, "command", None) in ("POST", "PUT", "DELETE"):
            self._drain_or_close_body()
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers(is_api=True)
        if self.close_connection:
            self.send_header("Connection", "close")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = MAX_BODY_BYTES) -> Dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._body_consumed = True
            raise ValueError("Transfer-Encoding is not supported")
        length = self._parse_content_length()
        if length is None or length == 0:
            self._body_consumed = True
            return {}
        if length > max_bytes:
            self.close_connection = True
            self._body_consumed = True
            raise PayloadTooLargeError("Request body too large")
        ctype = self.headers.get("Content-Type")
        if not ctype:
            raise ValueError("Content-Type must be application/json")
        media_type = ctype.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise ValueError("Content-Type must be application/json")
        try:
            raw = self.rfile.read(length)
        except TimeoutError as exc:
            self.close_connection = True
            self._body_consumed = True
            raise _ClientReadError("Request body read timed out", HTTPStatus.REQUEST_TIMEOUT) from exc
        except OSError as exc:
            self.close_connection = True
            self._body_consumed = True
            raise _ClientReadError("Failed to read request body", HTTPStatus.BAD_REQUEST) from exc
        if len(raw) != length:
            self.close_connection = True
            self._body_consumed = True
            raise ValueError("Incomplete request body")
        self._body_consumed = True
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Malformed JSON payload") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _resolve_auth_context(self) -> Tuple[bool, Optional[Dict[str, Any]], int]:
        """Return (authenticated, user, user_count), cached per request."""
        cached = getattr(self, "_auth_context_cache", None)
        if cached is not None:
            return cached
        users.init_users(self.db_path)
        user_count = users.count_users(self.db_path)
        token = auth.extract_session_cookie(self.headers.get("Cookie"))
        result: Tuple[bool, Optional[Dict[str, Any]], int] = (False, None, user_count)
        if token:
            secret = users.get_session_secret(self.db_path)
            details = auth.verify_session_token_details(token, secret)
            if details:
                uname, token_ver = details
                user = users.get_user(uname, base_db_path=self.db_path)
                if user and token_ver == user.get("token_version", 0):
                    result = (True, user, user_count)
        self._auth_context_cache = result
        return result

    def _current_user(self) -> Dict[str, Any]:
        authenticated, user, _cnt = self._resolve_auth_context()
        if not authenticated or not user:
            raise ValueError("Authentication required")
        return user

    def _user_db_path(self, user: Optional[Dict[str, Any]] = None) -> str:
        if user is None:
            user = self._current_user()
        udb = users.resolve_user_db_path(user["username"], base_db_path=self.db_path)
        db.ensure_schema_migrated(udb)
        return udb

    def _require_auth(self) -> Optional[Dict[str, Any]]:
        authenticated, user, _cnt = self._resolve_auth_context()
        if authenticated and user:
            return user
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Authentication required"})
        return None

    def _require_admin(self) -> Optional[Dict[str, Any]]:
        user = self._require_auth()
        if not user:
            return None
        if not user.get("is_admin"):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Admin privileges required"})
            return None
        return user

    def _serve_static(self, req_path: str) -> None:
        rel = "index.html" if req_path in ("/", "") else req_path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        try:
            target = (STATIC_DIR / rel).resolve()
            is_valid = target.is_relative_to(STATIC_DIR.resolve()) and target.is_file()
        except (ValueError, OSError):
            is_valid = False
        if not is_valid:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        ctype, _ = mimetypes.guess_type(str(target))
        content_type = ctype or "application/octet-stream"
        if content_type.startswith("text/") or content_type == "application/javascript":
            content_type = f"{content_type}; charset=utf-8"
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._send_security_headers(is_api=False)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _handle_exception(self, exc: Exception) -> None:
        if isinstance(exc, _ClientReadError):
            try:
                self._send_json(exc.status, {"error": str(exc) or "Failed to read request body"})
            except OSError:
                self.close_connection = True
        elif isinstance(exc, PayloadTooLargeError):
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": str(exc) or "Request body too large"})
        elif isinstance(exc, (users.SetupCompletedError, users.MaxUsersError)):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        elif isinstance(exc, db.NotFoundError):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        elif isinstance(exc, db.ConflictError):
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        elif isinstance(exc, (ValueError, OverflowError)):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc) or "Invalid request"})
        elif isinstance(exc, sqlite3.IntegrityError):
            logging.exception("Database constraint error")
            self._send_json(HTTPStatus.CONFLICT, {"error": "Database constraint error"})
        else:
            logging.exception("Unhandled server error")
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})

    def _issue_session_cookie(self, username: str, token_version: int) -> str:
        secret = users.get_session_secret(self.db_path)
        token = auth.create_session_token(
            secret,
            username=username,
            token_version=token_version,
        )
        return auth.build_session_cookie(token, secure=self._is_https_request())

    def _run_request(self, method: str, handler_fn: Callable[[], None]) -> None:
        self._reset_request_state()
        sem = getattr(self.server, "request_semaphore", None)
        if sem is not None:
            if not sem.acquire(timeout=10.0):
                self.close_connection = True
                self._body_consumed = True
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "Server busy, please try again"},
                )
                return
        try:
            if self._reject_transfer_encoding():
                return
            if method == "GET":
                try:
                    get_len = self._parse_content_length()
                    if get_len is not None and get_len > 0:
                        self.close_connection = True
                except ValueError:
                    self.close_connection = True
            if not self._verify_allowed_host():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Invalid Host header"})
                return
            if method in ("POST", "PUT", "DELETE") and not self._verify_csrf_origin():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected"})
                return
            try:
                handler_fn()
            except Exception as exc:
                self._handle_exception(exc)
        finally:
            if sem is not None:
                sem.release()

    def do_GET(self) -> None:
        self._run_request("GET", self._dispatch_get)

    def _dispatch_get(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok"})
            return

        if path == "/api/auth/status":
            authenticated, user, user_count = self._resolve_auth_context()
            pub = users.public_user(user) if user else None
            payload: Dict[str, Any] = {
                "authenticated": authenticated,
                "needs_setup": user_count == 0,
                "allow_registration": _allow_registration(),
                "username": pub["username"] if pub else None,
                "display_name": pub["display_name"] if pub else None,
                "is_admin": bool(pub["is_admin"]) if pub else False,
                "default_currency": db.get_default_currency(),
                "currencies": db.list_currencies(),
            }
            if authenticated and pub and pub.get("is_admin"):
                payload["user_count"] = user_count
            self._send_json(HTTPStatus.OK, payload)
            return

        current_user = self._require_auth()
        if not current_user:
            return

        if path == "/api/users":
            if not self._require_admin():
                return
            self._send_json(
                HTTPStatus.OK,
                {"users": [users.public_user(u) for u in users.list_users(self.db_path)]},
            )
            return

        with users.user_db_lock(current_user["username"]):
            udb = self._user_db_path(current_user)
            self._handle_get_user_data(path, qs, udb)

    def _handle_get_user_data(self, path: str, qs: Dict[str, List[str]], udb: str) -> None:
        if path == "/api/dashboard":
            month = qs.get("month", [None])[0]
            self._send_json(HTTPStatus.OK, db.get_dashboard(month, db_path=udb))
        elif path == "/api/accounts":
            self._send_json(HTTPStatus.OK, {"accounts": db.list_accounts(include_inactive=True, db_path=udb)})
        elif path == "/api/categories":
            kind = qs.get("kind", [None])[0]
            self._send_json(HTTPStatus.OK, {"categories": db.list_categories(kind=kind, db_path=udb)})
        elif path == "/api/categorize":
            q = qs.get("q", [""])[0]
            tx_type = qs.get("tx_type", ["expense"])[0]
            match = db.suggest_category(q, tx_type=tx_type, db_path=udb)
            self._send_json(HTTPStatus.OK, {"match": match})
        elif path == "/api/transactions":
            month = qs.get("month", [None])[0] or None
            cat_raw = qs.get("category_id", [None])[0]
            acc_raw = qs.get("account_id", [None])[0]
            tx_type = qs.get("tx_type", [None])[0] or None
            q = qs.get("q", [None])[0] or None
            category_id = _parse_positive_int64(cat_raw, "category_id") if cat_raw else None
            account_id = _parse_positive_int64(acc_raw, "account_id") if acc_raw else None
            txs = db.list_transactions(
                month=month,
                category_id=category_id,
                account_id=account_id,
                tx_type=tx_type,
                query=q,
                db_path=udb,
            )
            self._send_json(HTTPStatus.OK, {"transactions": txs})
        elif path == "/api/budgets":
            month = qs.get("month", [None])[0]
            self._send_json(HTTPStatus.OK, db.get_budgets(month, db_path=udb))
        elif path == "/api/goals":
            month = qs.get("month", [None])[0]
            self._send_json(HTTPStatus.OK, {"goals": db.list_goals(ref_month=month, db_path=udb)})
        elif path == "/api/debts":
            self._send_json(HTTPStatus.OK, {"debts": db.list_debts(db_path=udb)})
        elif path == "/api/recurring":
            self._send_json(HTTPStatus.OK, {"recurring": db.list_recurring(db_path=udb)})
        elif path == "/api/rules":
            self._send_json(HTTPStatus.OK, {"rules": db.list_rules(db_path=udb)})
        elif path == "/api/analysis":
            month = qs.get("month", [None])[0]
            self._send_json(HTTPStatus.OK, db.get_analysis(month, db_path=udb))
        elif path == "/api/settings":
            self._send_json(HTTPStatus.OK, db.get_all_settings(db_path=udb))
        elif path == "/api/export/json":
            payload = db.export_json(db_path=udb)
            body = json.dumps(payload, indent=2, ensure_ascii=False)
            self._send_text(
                HTTPStatus.OK,
                body,
                content_type="application/json; charset=utf-8",
                filename=f"myfinance-backup-{db.current_date_str()}.json",
            )
        elif path == "/api/export/csv":
            self._handle_get_export_csv(qs, udb)
        elif path == "/api/export/report":
            month = qs.get("month", [None])[0]
            md = db.export_monthly_report_md(month, db_path=udb)
            m_str = db.validate_month(month)
            self._send_text(
                HTTPStatus.OK,
                md,
                content_type="text/markdown; charset=utf-8",
                filename=f"financial-report-{m_str}.md",
            )
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})

    def _handle_get_export_csv(self, qs: Dict[str, List[str]], udb: str) -> None:
        month = qs.get("month", [None])[0] or None
        cat_raw = qs.get("category_id", [None])[0]
        acc_raw = qs.get("account_id", [None])[0]
        tx_type = qs.get("tx_type", [None])[0] or None
        q = qs.get("q", [None])[0] or None
        if tx_type is not None and tx_type not in _VALID_TX_TYPES:
            raise ValueError("Invalid tx_type")
        category_id = _parse_positive_int64(cat_raw, "category_id") if cat_raw else None
        account_id = _parse_positive_int64(acc_raw, "account_id") if acc_raw else None
        suffix = db.validate_month(month) if month else "all"
        csv_text = db.export_csv(
            month=month,
            tx_type=tx_type,
            category_id=category_id,
            account_id=account_id,
            search=q,
            db_path=udb,
        )
        self._send_text(
            HTTPStatus.OK,
            csv_text,
            content_type="text/csv; charset=utf-8",
            filename=f"transactions-{suffix}.csv",
        )

    def do_POST(self) -> None:
        self._run_request("POST", self._dispatch_post)

    def _dispatch_post(self) -> None:
        path = urlparse(self.path).path
        if self._handle_post_auth(path):
            return

        current_user = self._require_auth()
        if not current_user:
            return
        if path == "/api/auth/password":
            self._handle_post_password(current_user)
            return

        body = self._read_json_body()
        if path == "/api/users":
            self._handle_post_users(body)
            return

        with users.user_db_lock(current_user["username"]):
            udb = self._user_db_path(current_user)
            self._handle_post_entities(path, body, udb)

    def _handle_post_auth(self, path: str) -> bool:
        if path == "/api/auth/setup":
            self._handle_post_setup()
            return True
        if path == "/api/auth/login":
            self._handle_post_login()
            return True
        if path == "/api/auth/register":
            self._handle_post_register()
            return True
        if path == "/api/auth/logout":
            self._handle_post_logout()
            return True
        return False

    def _handle_post_setup(self) -> None:
        if self._consume_rate_slot("setup") is None:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many setup attempts. Please wait a few minutes."},
            )
            return
        users.init_users(self.db_path)
        if users.count_users(self.db_path) > 0:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Initial setup has already been completed"})
            return
        body = self._read_json_body(max_bytes=AUTH_MAX_BODY_BYTES)
        raw_uname = body.get("username")
        username = users.get_default_admin_username() if (raw_uname is None or raw_uname == "") else raw_uname
        raw_pw = body.get("password")
        if not isinstance(raw_pw, str):
            raise ValueError("Password must be a string")
        raw_dname = body.get("display_name")
        display_name = "" if raw_dname is None else raw_dname
        currency = db.validate_currency(body.get("currency")) if body.get("currency") else None
        db.validate_onboarding_payload(body)

        base_db_file = Path(self.db_path or db.get_db_path())
        db_existed_before = base_db_file.exists()
        base_name = base_db_file.name
        with self._auth_sem():
            created = users.create_user(
                username=username,
                password=raw_pw,
                display_name=display_name,
                is_admin=True,
                base_db_path=self.db_path,
                db_filename=base_name,
                currency=currency,
                require_empty=True,
            )
        try:
            user_db = users.resolve_user_db_path(created["username"], base_db_path=self.db_path)
            db.apply_user_onboarding(body, db_path=user_db)
            if body.get("load_demo"):
                db.seed_demo_data(db_path=user_db, force=True)
        except Exception:
            with users._get_conn(self.db_path, immediate=True) as conn:
                conn.execute("DELETE FROM users WHERE username = ?", (created["username"],))
            if not db_existed_before:
                for suffix in ("", "-wal", "-shm"):
                    p = Path(str(base_db_file) + suffix)
                    if p.exists():
                        p.unlink()
            raise
        self._auth_context_cache = None
        self._clear_rate_hits("setup")
        pub = users.public_user(created)
        cookie_val = self._issue_session_cookie(created["username"], created.get("token_version", 0))
        self._send_json(
            HTTPStatus.CREATED,
            {
                "authenticated": True,
                "username": pub["username"],
                "display_name": pub["display_name"],
                "is_admin": True,
            },
            extra_headers={"Set-Cookie": cookie_val},
        )

    def _handle_post_login(self) -> None:
        ip_slot = self._consume_rate_slot("login")
        if ip_slot is None:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many login attempts. Please wait a few minutes."},
            )
            return
        body = self._read_json_body(max_bytes=AUTH_MAX_BODY_BYTES)
        raw_un = body.get("username")
        username = raw_un.strip().lower() if isinstance(raw_un, str) else ""
        if username and self._consume_rate_slot("login_user", key=username) is None:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many login attempts. Please wait a few minutes."},
            )
            return
        raw_pw = body.get("password")
        password = raw_pw if isinstance(raw_pw, str) else ""
        users.init_users(self.db_path)
        with self._auth_sem():
            user = _verify_user_credentials(username, password, base_db_path=self.db_path)
        if not user:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid username or password"})
            return
        self._auth_context_cache = None
        self._refund_rate_slot("login", ip_slot)
        if username:
            self._clear_rate_hits("login_user", key=username)
        pub = users.public_user(user)
        cookie_val = self._issue_session_cookie(user["username"], user.get("token_version", 0))
        self._send_json(
            HTTPStatus.OK,
            {
                "authenticated": True,
                "username": pub["username"],
                "display_name": pub["display_name"],
                "is_admin": bool(pub["is_admin"]),
            },
            extra_headers={"Set-Cookie": cookie_val},
        )

    def _handle_post_register(self) -> None:
        users.init_users(self.db_path)
        if users.count_users(self.db_path) == 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Initial admin setup must be completed first"})
            return
        admin_initiated = False
        if not _allow_registration():
            authenticated, auth_user, _cnt = self._resolve_auth_context()
            if not (authenticated and auth_user and auth_user.get("is_admin")):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Public registration is disabled"})
                return
            admin_initiated = True
        max_users = users.get_max_users()
        if max_users > 0 and users.count_users(self.db_path) >= max_users:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Maximum number of registered users reached"})
            return
        if self._consume_rate_slot("register") is None:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many registration attempts. Please try again later."},
            )
            return
        body = self._read_json_body(max_bytes=AUTH_MAX_BODY_BYTES)
        raw_uname = body.get("username")
        username = "" if raw_uname is None else raw_uname
        raw_pw = body.get("password")
        if not isinstance(raw_pw, str):
            raise ValueError("Password must be a string")
        raw_dname = body.get("display_name")
        display_name = "" if raw_dname is None else raw_dname
        currency = db.validate_currency(body.get("currency")) if body.get("currency") else None
        db.validate_onboarding_payload(body)

        with self._auth_sem():
            created = users.create_user(
                username=username,
                password=raw_pw,
                display_name=display_name,
                is_admin=False,
                base_db_path=self.db_path,
                currency=currency,
                max_users=max_users,
            )
        try:
            user_db = users.resolve_user_db_path(created["username"], base_db_path=self.db_path)
            db.apply_user_onboarding(body, db_path=user_db)
            if body.get("load_demo"):
                db.seed_demo_data(db_path=user_db, force=True)
        except Exception:
            users.delete_user(created["username"], base_db_path=self.db_path)
            raise
        pub = users.public_user(created)
        extra_headers = None
        if not admin_initiated:
            self._auth_context_cache = None
            cookie_val = self._issue_session_cookie(created["username"], created.get("token_version", 0))
            extra_headers = {"Set-Cookie": cookie_val}
        self._send_json(
            HTTPStatus.CREATED,
            {
                "authenticated": not admin_initiated,
                "username": pub["username"],
                "display_name": pub["display_name"],
                "is_admin": False,
            },
            extra_headers=extra_headers,
        )

    def _handle_post_logout(self) -> None:
        authenticated, user, _cnt = self._resolve_auth_context()
        if authenticated and user:
            users.bump_token_version(user["username"], base_db_path=self.db_path)
        self._auth_context_cache = None
        is_https = self._is_https_request()
        self._send_json(
            HTTPStatus.OK,
            {"authenticated": False},
            extra_headers={"Set-Cookie": auth.build_clear_cookie(secure=is_https)},
        )

    def _handle_post_password(self, current_user: Dict[str, Any]) -> None:
        if self._consume_rate_slot("password") is None:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": "Too many password attempts. Please wait a few minutes."},
            )
            return
        body = self._read_json_body(max_bytes=AUTH_MAX_BODY_BYTES)
        current_pw = body.get("current_password")
        new_pw = body.get("new_password")
        if not isinstance(current_pw, str) or not isinstance(new_pw, str):
            raise ValueError("Password must be a string")
        pw_hash = current_user.get("password_hash") or ""
        with self._auth_sem():
            pw_ok = bool(current_pw and pw_hash and auth.verify_password(current_pw, pw_hash))
        if not pw_ok:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Current password is incorrect"})
            return
        self._clear_rate_hits("password")
        with self._auth_sem():
            users.set_user_password(current_user["username"], new_pw, base_db_path=self.db_path)
        self._auth_context_cache = None
        updated_user = users.get_user(current_user["username"], base_db_path=self.db_path)
        cookie_val = self._issue_session_cookie(
            current_user["username"],
            updated_user.get("token_version", 0) if updated_user else 0,
        )
        self._send_json(
            HTTPStatus.OK,
            {
                "auth_enabled": True,
                "message": "Password updated successfully",
            },
            extra_headers={"Set-Cookie": cookie_val},
        )

    def _handle_post_users(self, body: Dict[str, Any]) -> None:
        if not self._require_admin():
            return
        max_users = users.get_max_users()
        if max_users > 0 and users.count_users(self.db_path) >= max_users:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Maximum number of registered users reached"})
            return
        raw_pw = body.get("password")
        if not isinstance(raw_pw, str):
            raise ValueError("Password must be a string")
        raw_uname = body.get("username")
        username = "" if raw_uname is None else raw_uname
        raw_dname = body.get("display_name")
        display_name = "" if raw_dname is None else raw_dname
        with self._auth_sem():
            created = users.create_user(
                username=username,
                password=raw_pw,
                display_name=display_name,
                is_admin=False,
                base_db_path=self.db_path,
                currency=db.validate_currency(body.get("currency")) if body.get("currency") else None,
                max_users=max_users,
            )
        self._send_json(HTTPStatus.CREATED, users.public_user(created))

    def _handle_post_entities(self, path: str, body: Dict[str, Any], udb: str) -> None:
        if path == "/api/accounts":
            self._send_json(HTTPStatus.CREATED, db.create_account(body, db_path=udb))
        elif m := re.fullmatch(r"/api/accounts/(\d+)/reconcile", path):
            acc_id = _parse_positive_int64(m.group(1), "account_id")
            updated = db.reconcile_account_balance(acc_id, body.get("balance"), db_path=udb)
            self._send_json(HTTPStatus.OK, updated)
        elif path == "/api/categories":
            self._send_json(HTTPStatus.CREATED, db.create_category(body, db_path=udb))
        elif path == "/api/transactions":
            self._send_json(HTTPStatus.CREATED, db.create_transaction(body, db_path=udb))
        elif path == "/api/goals":
            self._send_json(HTTPStatus.CREATED, db.create_goal(body, db_path=udb))
        elif m := re.fullmatch(r"/api/goals/(\d+)/contribute", path):
            goal_id = _parse_positive_int64(m.group(1), "goal_id")
            self._send_json(HTTPStatus.OK, db.contribute_goal(goal_id, body.get("amount"), db_path=udb))
        elif path == "/api/debts":
            self._send_json(HTTPStatus.CREATED, db.create_debt(body, db_path=udb))
        elif m := re.fullmatch(r"/api/debts/(\d+)/pay", path):
            debt_id = _parse_positive_int64(m.group(1), "debt_id")
            self._send_json(HTTPStatus.OK, db.pay_debt(debt_id, body.get("amount"), db_path=udb))
        elif path == "/api/recurring":
            self._send_json(HTTPStatus.CREATED, db.create_recurring(body, db_path=udb))
        elif path == "/api/recurring/apply":
            month = body.get("month")
            self._send_json(HTTPStatus.OK, db.apply_due_recurring(month, db_path=udb))
        elif path == "/api/budgets/sync-recurring":
            self._send_json(HTTPStatus.OK, db.sync_budgets_from_recurring(db_path=udb))
        elif path == "/api/rules":
            cat_id = _parse_positive_int64(body.get("category_id"), "category_id")
            created = db.create_rule(body.get("keyword", ""), cat_id, db_path=udb)
            self._send_json(HTTPStatus.CREATED, created)
        elif path == "/api/demo/seed":
            summary = db.seed_demo_data(db_path=udb, force=bool(body.get("force")))
            self._send_json(HTTPStatus.OK, {"seeded": summary})
        elif path == "/api/import/json":
            summary = db.import_json(body, db_path=udb)
            self._send_json(HTTPStatus.OK, {"imported": summary})
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})

    def do_PUT(self) -> None:
        self._run_request("PUT", self._dispatch_put)

    def _dispatch_put(self) -> None:
        path = urlparse(self.path).path
        current_user = self._require_auth()
        if not current_user:
            return
        if path == "/api/auth/profile":
            body = self._read_json_body(max_bytes=AUTH_MAX_BODY_BYTES)
            updated = users.update_user_profile(
                current_user["username"],
                body.get("display_name", ""),
                base_db_path=self.db_path,
            )
            self._send_json(HTTPStatus.OK, users.public_user(updated))
            return

        body = self._read_json_body()
        with users.user_db_lock(current_user["username"]):
            udb = self._user_db_path(current_user)
            if m := re.fullmatch(r"/api/accounts/(\d+)", path):
                acc_id = _parse_positive_int64(m.group(1), "account_id")
                self._send_json(HTTPStatus.OK, db.update_account(acc_id, body, db_path=udb))
            elif m := re.fullmatch(r"/api/categories/(\d+)", path):
                cat_id = _parse_positive_int64(m.group(1), "category_id")
                self._send_json(HTTPStatus.OK, db.update_category(cat_id, body, db_path=udb))
            elif m := re.fullmatch(r"/api/transactions/(\d+)", path):
                tx_id = _parse_positive_int64(m.group(1), "transaction_id")
                self._send_json(HTTPStatus.OK, db.update_transaction(tx_id, body, db_path=udb))
            elif path == "/api/budgets":
                month = body.get("month") or "default"
                entries = body.get("entries") or []
                if not isinstance(entries, list):
                    raise ValueError("Budget entries must be a list")
                self._send_json(HTTPStatus.OK, db.update_budgets(month, entries, db_path=udb))
            elif m := re.fullmatch(r"/api/goals/(\d+)", path):
                goal_id = _parse_positive_int64(m.group(1), "goal_id")
                self._send_json(HTTPStatus.OK, db.update_goal(goal_id, body, db_path=udb))
            elif m := re.fullmatch(r"/api/debts/(\d+)", path):
                debt_id = _parse_positive_int64(m.group(1), "debt_id")
                self._send_json(HTTPStatus.OK, db.update_debt(debt_id, body, db_path=udb))
            elif m := re.fullmatch(r"/api/recurring/(\d+)", path):
                rec_id = _parse_positive_int64(m.group(1), "recurring_id")
                self._send_json(HTTPStatus.OK, db.update_recurring(rec_id, body, db_path=udb))
            elif path == "/api/settings":
                self._send_json(HTTPStatus.OK, db.update_settings(body, db_path=udb))
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})

    def do_DELETE(self) -> None:
        self._run_request("DELETE", self._dispatch_delete)

    def _dispatch_delete(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        current_user = self._require_auth()
        if not current_user:
            return
        if m := re.fullmatch(r"/api/users/([a-zA-Z0-9_-]+)", path):
            if not self._require_admin():
                return
            users.delete_user(
                m.group(1),
                acting_username=current_user["username"],
                base_db_path=self.db_path,
            )
            self._send_json(HTTPStatus.OK, {"deleted": True})
            return

        with users.user_db_lock(current_user["username"]):
            udb = self._user_db_path(current_user)
            if path == "/api/budgets":
                month = qs.get("month", [None])[0]
                self._send_json(HTTPStatus.OK, db.reset_month_budgets(month, db_path=udb))
            elif m := re.fullmatch(r"/api/accounts/(\d+)", path):
                db.delete_account(_parse_positive_int64(m.group(1), "account_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/transactions/(\d+)", path):
                db.delete_transaction(_parse_positive_int64(m.group(1), "transaction_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/goals/(\d+)", path):
                db.delete_goal(_parse_positive_int64(m.group(1), "goal_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/debts/(\d+)", path):
                db.delete_debt(_parse_positive_int64(m.group(1), "debt_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/recurring/(\d+)", path):
                db.delete_recurring(_parse_positive_int64(m.group(1), "recurring_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/rules/(\d+)", path):
                db.delete_rule(_parse_positive_int64(m.group(1), "rule_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/categories/(\d+)", path):
                db.delete_category(_parse_positive_int64(m.group(1), "category_id"), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})


def create_server(host: str = "127.0.0.1", port: int = 8085, db_path: Optional[str] = None) -> FinanceHTTPServer:
    """Initialize user registry (and optional env-bootstrapped admin DB) and return FinanceHTTPServer."""
    users.init_users(base_db_path=db_path)
    return FinanceHTTPServer((host, port), FinanceHandler, db_path=db_path)


def main() -> None:
    host = os.environ.get("HOST") or "127.0.0.1"
    port = int(os.environ.get("PORT") or "8085")
    server = create_server(host=host, port=port)

    def _shutdown_handler(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    print(f"myfinance listening on http://{host}:{port} (DB: {db.get_db_path()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
