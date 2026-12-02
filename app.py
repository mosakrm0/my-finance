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
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import auth
import db
import users

STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MB limit for JSON imports
MAX_DRAIN_BYTES = 65536
RATE_LIMIT_MAX_TRACKED_IPS = 1024
RATE_LIMIT_BUCKETS: Dict[str, Tuple[int, int]] = {
    "login": (10, 300),
    "register": (5, 900),
    "setup": (10, 300),
    "password": (10, 300),
}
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


def _allow_registration() -> bool:
    """Parse ALLOW_REGISTRATION strictly (truthy: 1/true/yes/on; default 1)."""
    raw = os.environ.get("ALLOW_REGISTRATION", "1").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _trusted_proxy_networks() -> Tuple[ipaddress._BaseNetwork, ...]:
    """Return built-in private/loopback proxy networks plus TRUSTED_PROXIES entries."""
    nets: List[ipaddress._BaseNetwork] = list(_DEFAULT_TRUSTED_PROXY_NETS)
    raw = os.environ.get("TRUSTED_PROXIES", "").strip()
    if raw:
        for item in raw.split(","):
            entry = item.strip()
            if not entry:
                continue
            try:
                nets.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                logging.warning("Ignoring invalid TRUSTED_PROXIES entry: %r", entry)
    return tuple(nets)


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
        try:
            addr = ipaddress.ip_address(peer.split("%", 1)[0])
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return any(addr.version == net.version and addr in net for net in _trusted_proxy_networks())

    def _is_https_request(self) -> bool:
        if not self._is_trusted_proxy_peer():
            return False
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[-1].strip().lower()
        return proto == "https"

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else "unknown"
        if self._is_trusted_proxy_peer():
            xff = self.headers.get("X-Forwarded-For") or ""
            for part in reversed(xff.split(",")):
                candidate = part.strip()
                if not candidate:
                    continue
                try:
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    continue
        return peer

    def _expected_host(self) -> Optional[str]:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return None
        if self._is_trusted_proxy_peer():
            xfh = (self.headers.get("X-Forwarded-Host") or "").strip()
            if xfh:
                last = xfh.split(",")[-1].strip().lower()
                if last:
                    return last
        return host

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

    def _consume_rate_slot(self, bucket: str) -> bool:
        """Atomically prune, check limit, and consume one rate-limit slot (true LRU)."""
        server = self.server
        if not hasattr(server, "rate_lock"):
            return True
        max_attempts, window = RATE_LIMIT_BUCKETS.get(bucket, (10, 300))
        ip = self._client_ip()
        now = time.monotonic()
        with server.rate_lock:
            store = server.rate_buckets.setdefault(bucket, {})
            existing = store.pop(ip, None)
            recent = [ts for ts in existing if now - ts < window] if existing else []
            if len(recent) >= max_attempts:
                store[ip] = recent
                return False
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
            store[ip] = recent
            return True

    def _clear_rate_hits(self, bucket: str) -> None:
        server = self.server
        if not hasattr(server, "rate_lock"):
            return
        ip = self._client_ip()
        with server.rate_lock:
            store = server.rate_buckets.get(bucket)
            if store:
                store.pop(ip, None)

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
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if is_api:
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "public, max-age=300")

    def _drain_or_close_body(self) -> None:
        """Drain small unconsumed request bodies or mark connection closed to prevent keep-alive desync."""
        if getattr(self, "_body_consumed", False):
            return
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "":
            self._body_consumed = True
            return
        try:
            length = int(raw_len)
        except ValueError:
            self.close_connection = True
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

    def _read_json_body(self) -> Dict[str, Any]:
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ValueError("Transfer-Encoding is not supported")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len == "":
            self._body_consumed = True
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            self.close_connection = True
            raise ValueError("Invalid Content-Length header") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            raise ValueError("Request body too large")
        if length == 0:
            self._body_consumed = True
            return {}
        ctype = self.headers.get("Content-Type")
        if ctype is not None:
            media_type = ctype.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                raise ValueError("Content-Type must be application/json")
        raw = self.rfile.read(length)
        if len(raw) != length:
            self.close_connection = True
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
        return users.resolve_user_db_path(user["username"], base_db_path=self.db_path)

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
        if isinstance(exc, (users.SetupCompletedError, users.MaxUsersError)):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        elif isinstance(exc, db.NotFoundError):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        elif isinstance(exc, db.ConflictError):
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})
        elif isinstance(exc, ValueError):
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

    def do_GET(self) -> None:
        self._reset_request_state()
        if self._reject_transfer_encoding():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if not path.startswith("/api/"):
                self._serve_static(path)
                return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"status": "ok"})
                return

            if path == "/api/auth/status":
                authenticated, user, user_count = self._resolve_auth_context()
                payload: Dict[str, Any] = {
                    "authenticated": authenticated,
                    "needs_setup": user_count == 0,
                    "allow_registration": _allow_registration(),
                    "username": user["username"] if user else None,
                    "display_name": user["display_name"] if user else None,
                    "is_admin": bool(user["is_admin"]) if user else False,
                    "default_currency": db.get_default_currency(),
                    "currencies": db.list_currencies(),
                }
                if authenticated and user and user.get("is_admin"):
                    payload["user_count"] = user_count
                self._send_json(HTTPStatus.OK, payload)
                return

            current_user = self._require_auth()
            if not current_user:
                return

            if path == "/api/users":
                if not self._require_admin():
                    return
                self._send_json(HTTPStatus.OK, {"users": users.list_users(self.db_path)})
                return

            udb = self._user_db_path(current_user)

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
                txs = db.list_transactions(
                    month=month,
                    category_id=int(cat_raw) if cat_raw else None,
                    account_id=int(acc_raw) if acc_raw else None,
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
                month = qs.get("month", [None])[0] or None
                suffix = db.validate_month(month) if month else "all"
                csv_text = db.export_csv(month=month, db_path=udb)
                self._send_text(
                    HTTPStatus.OK,
                    csv_text,
                    content_type="text/csv; charset=utf-8",
                    filename=f"transactions-{suffix}.csv",
                )
            elif path == "/api/export/report":
                month = qs.get("month", [None])[0]
                md = db.export_monthly_report_md(month, db_path=udb)
                m_str = db.validate_month(month)
                if m_str == "default":
                    m_str = db.current_month_str()
                self._send_text(
                    HTTPStatus.OK,
                    md,
                    content_type="text/markdown; charset=utf-8",
                    filename=f"financial-report-{m_str}.md",
                )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
        except Exception as exc:
            self._handle_exception(exc)

    def do_POST(self) -> None:
        self._reset_request_state()
        if self._reject_transfer_encoding():
            return
        if not self._verify_csrf_origin():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected"})
            return
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/auth/setup":
                if not self._consume_rate_slot("setup"):
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {"error": "Too many setup attempts. Please wait a few minutes."},
                    )
                    return
                users.init_users(self.db_path)
                if users.count_users(self.db_path) > 0:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Initial setup has already been completed"})
                    return
                body = self._read_json_body()
                username = body.get("username") or users.get_default_admin_username()
                raw_pw = body.get("password")
                if not isinstance(raw_pw, str):
                    raise ValueError("Password must be a string")
                display_name = body.get("display_name") or ""
                currency = db.validate_currency(body.get("currency")) if body.get("currency") else None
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
                cookie_val = self._issue_session_cookie(created["username"], created.get("token_version", 0))
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "authenticated": True,
                        "username": created["username"],
                        "display_name": created["display_name"],
                        "is_admin": True,
                    },
                    extra_headers={"Set-Cookie": cookie_val},
                )
                return

            if path == "/api/auth/login":
                if not self._consume_rate_slot("login"):
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {"error": "Too many login attempts. Please wait a few minutes."},
                    )
                    return
                body = self._read_json_body()
                username = str(body.get("username") or "").strip().lower()
                raw_pw = body.get("password")
                password = raw_pw if isinstance(raw_pw, str) else ""
                users.init_users(self.db_path)
                with self._auth_sem():
                    user = _verify_user_credentials(username, password, base_db_path=self.db_path)
                if not user:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid username or password"})
                    return
                self._auth_context_cache = None
                self._clear_rate_hits("login")
                cookie_val = self._issue_session_cookie(user["username"], user.get("token_version", 0))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "authenticated": True,
                        "username": user["username"],
                        "display_name": user["display_name"],
                        "is_admin": bool(user["is_admin"]),
                    },
                    extra_headers={"Set-Cookie": cookie_val},
                )
                return

            if path == "/api/auth/register":
                users.init_users(self.db_path)
                if users.count_users(self.db_path) == 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Initial admin setup must be completed first"})
                    return
                if not _allow_registration():
                    authenticated, auth_user, _cnt = self._resolve_auth_context()
                    if not (authenticated and auth_user and auth_user.get("is_admin")):
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Public registration is disabled"})
                        return
                max_users = users.get_max_users()
                if max_users > 0 and users.count_users(self.db_path) >= max_users:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Maximum number of registered users reached"})
                    return
                if not self._consume_rate_slot("register"):
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {"error": "Too many registration attempts. Please try again later."},
                    )
                    return
                body = self._read_json_body()
                username = body.get("username") or ""
                raw_pw = body.get("password")
                if not isinstance(raw_pw, str):
                    raise ValueError("Password must be a string")
                display_name = body.get("display_name") or ""
                currency = db.validate_currency(body.get("currency")) if body.get("currency") else None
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
                self._auth_context_cache = None
                cookie_val = self._issue_session_cookie(created["username"], created.get("token_version", 0))
                self._send_json(
                    HTTPStatus.CREATED,
                    {
                        "authenticated": True,
                        "username": created["username"],
                        "display_name": created["display_name"],
                        "is_admin": False,
                    },
                    extra_headers={"Set-Cookie": cookie_val},
                )
                return

            if path == "/api/auth/logout":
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
                return

            current_user = self._require_auth()
            if not current_user:
                return

            if path == "/api/auth/password":
                if not self._consume_rate_slot("password"):
                    self._send_json(
                        HTTPStatus.TOO_MANY_REQUESTS,
                        {"error": "Too many password attempts. Please wait a few minutes."},
                    )
                    return
                body = self._read_json_body()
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
                return

            body = self._read_json_body()

            if path == "/api/users":
                if not self._require_admin():
                    return
                max_users = users.get_max_users()
                if max_users > 0 and users.count_users(self.db_path) >= max_users:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Maximum number of registered users reached"})
                    return
                raw_pw = body.get("password")
                if not isinstance(raw_pw, str):
                    raise ValueError("Password must be a string")
                with self._auth_sem():
                    created = users.create_user(
                        username=body.get("username") or "",
                        password=raw_pw,
                        display_name=body.get("display_name") or "",
                        is_admin=False,
                        base_db_path=self.db_path,
                        currency=db.validate_currency(body.get("currency")) if body.get("currency") else None,
                        max_users=max_users,
                    )
                self._send_json(HTTPStatus.CREATED, created)
                return

            udb = self._user_db_path(current_user)

            if path == "/api/accounts":
                self._send_json(HTTPStatus.CREATED, db.create_account(body, db_path=udb))
            elif m := re.fullmatch(r"/api/accounts/(\d+)/reconcile", path):
                acc_id = int(m.group(1))
                updated = db.reconcile_account_balance(acc_id, body.get("balance"), db_path=udb)
                self._send_json(HTTPStatus.OK, updated)
            elif path == "/api/categories":
                self._send_json(HTTPStatus.CREATED, db.create_category(body, db_path=udb))
            elif path == "/api/transactions":
                self._send_json(HTTPStatus.CREATED, db.create_transaction(body, db_path=udb))
            elif path == "/api/goals":
                self._send_json(HTTPStatus.CREATED, db.create_goal(body, db_path=udb))
            elif m := re.fullmatch(r"/api/goals/(\d+)/contribute", path):
                goal_id = int(m.group(1))
                self._send_json(HTTPStatus.OK, db.contribute_goal(goal_id, body.get("amount"), db_path=udb))
            elif path == "/api/debts":
                self._send_json(HTTPStatus.CREATED, db.create_debt(body, db_path=udb))
            elif m := re.fullmatch(r"/api/debts/(\d+)/pay", path):
                debt_id = int(m.group(1))
                self._send_json(HTTPStatus.OK, db.pay_debt(debt_id, body.get("amount"), db_path=udb))
            elif path == "/api/recurring":
                self._send_json(HTTPStatus.CREATED, db.create_recurring(body, db_path=udb))
            elif path == "/api/recurring/apply":
                month = body.get("month")
                self._send_json(HTTPStatus.OK, db.apply_due_recurring(month, db_path=udb))
            elif path == "/api/budgets/sync-recurring":
                self._send_json(HTTPStatus.OK, db.sync_budgets_from_recurring(db_path=udb))
            elif path == "/api/rules":
                raw_cat_id = body.get("category_id") or 0
                if isinstance(raw_cat_id, bool):
                    raise ValueError("Invalid category_id")
                try:
                    cat_id = int(raw_cat_id)
                except (TypeError, ValueError) as exc:
                    raise ValueError("Invalid category_id") from exc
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
        except Exception as exc:
            self._handle_exception(exc)

    def do_PUT(self) -> None:
        self._reset_request_state()
        if self._reject_transfer_encoding():
            return
        if not self._verify_csrf_origin():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected"})
            return
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            current_user = self._require_auth()
            if not current_user:
                return
            body = self._read_json_body()
            if path == "/api/auth/profile":
                updated = users.update_user_profile(
                    current_user["username"],
                    body.get("display_name", ""),
                    base_db_path=self.db_path,
                )
                self._send_json(HTTPStatus.OK, updated)
                return

            udb = self._user_db_path(current_user)
            if m := re.fullmatch(r"/api/accounts/(\d+)", path):
                self._send_json(HTTPStatus.OK, db.update_account(int(m.group(1)), body, db_path=udb))
            elif m := re.fullmatch(r"/api/categories/(\d+)", path):
                self._send_json(HTTPStatus.OK, db.update_category(int(m.group(1)), body, db_path=udb))
            elif m := re.fullmatch(r"/api/transactions/(\d+)", path):
                self._send_json(HTTPStatus.OK, db.update_transaction(int(m.group(1)), body, db_path=udb))
            elif path == "/api/budgets":
                month = body.get("month") or "default"
                entries = body.get("entries") or []
                if not isinstance(entries, list):
                    raise ValueError("Budget entries must be a list")
                self._send_json(HTTPStatus.OK, db.update_budgets(month, entries, db_path=udb))
            elif m := re.fullmatch(r"/api/goals/(\d+)", path):
                self._send_json(HTTPStatus.OK, db.update_goal(int(m.group(1)), body, db_path=udb))
            elif m := re.fullmatch(r"/api/debts/(\d+)", path):
                self._send_json(HTTPStatus.OK, db.update_debt(int(m.group(1)), body, db_path=udb))
            elif m := re.fullmatch(r"/api/recurring/(\d+)", path):
                self._send_json(HTTPStatus.OK, db.update_recurring(int(m.group(1)), body, db_path=udb))
            elif path == "/api/settings":
                self._send_json(HTTPStatus.OK, db.update_settings(body, db_path=udb))
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
        except Exception as exc:
            self._handle_exception(exc)

    def do_DELETE(self) -> None:
        self._reset_request_state()
        if self._reject_transfer_encoding():
            return
        if not self._verify_csrf_origin():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request rejected"})
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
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

            udb = self._user_db_path(current_user)
            if path == "/api/budgets":
                month = qs.get("month", [None])[0]
                self._send_json(HTTPStatus.OK, db.reset_month_budgets(month, db_path=udb))
            elif m := re.fullmatch(r"/api/accounts/(\d+)", path):
                db.delete_account(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/transactions/(\d+)", path):
                db.delete_transaction(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/goals/(\d+)", path):
                db.delete_goal(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/debts/(\d+)", path):
                db.delete_debt(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/recurring/(\d+)", path):
                db.delete_recurring(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/rules/(\d+)", path):
                db.delete_rule(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            elif m := re.fullmatch(r"/api/categories/(\d+)", path):
                db.delete_category(int(m.group(1)), db_path=udb)
                self._send_json(HTTPStatus.OK, {"deleted": True})
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown API endpoint"})
        except Exception as exc:
            self._handle_exception(exc)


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
