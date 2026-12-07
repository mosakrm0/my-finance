"""Multi-user registry and isolated per-user SQLite database management."""

from __future__ import annotations

import datetime as dt
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import auth
import db

USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,31}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024
MAX_DISPLAY_NAME_LENGTH = 64
DEFAULT_MAX_USERS = 100

_INIT_LOCK = threading.Lock()
_INITIALIZED_USERS_DBS: Dict[str, Tuple[str, str]] = {}
_USER_LOCKS_GUARD = threading.Lock()
_USER_DB_LOCKS: Dict[str, threading.RLock] = {}
_INTERNAL_USER_FIELDS = frozenset({"db_filename", "token_version", "password_hash"})


class SetupCompletedError(Exception):
    """Raised when initial admin setup is attempted after users already exist."""


class MaxUsersError(Exception):
    """Raised when creating a user would exceed the configured MAX_USERS cap."""

USERS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL DEFAULT '',
    is_admin INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    db_filename TEXT NOT NULL UNIQUE,
    token_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def get_users_db_path(base_db_path: Optional[str] = None) -> str:
    """Return path to users.db in the same directory as base_db_path."""
    base = Path(base_db_path or db.get_db_path())
    return str(base.parent / "users.db")


@contextmanager
def _get_conn(base_db_path: Optional[str] = None, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    path = get_users_db_path(base_db_path)
    parent = Path(path).parent
    if str(parent) and str(parent) != ".":
        parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, isolation_level=None if immediate else "")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if immediate:
            conn.execute("COMMIT")
        else:
            conn.commit()
    except Exception:
        if immediate:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        else:
            conn.rollback()
        raise
    finally:
        conn.close()


def normalize_username(username: Any) -> str:
    """Normalize and validate a username (3-32 chars, lowercase a-z0-9_-)."""
    if not isinstance(username, str):
        raise ValueError(
            "Username must be 3-32 characters, start with a letter or digit, and use only a-z, 0-9, _ or -"
        )
    cleaned = username.strip().lower()
    if not USERNAME_RE.match(cleaned):
        raise ValueError(
            "Username must be 3-32 characters, start with a letter or digit, and use only a-z, 0-9, _ or -"
        )
    return cleaned


def get_default_admin_username() -> str:
    """Return configured ADMIN_USERNAME env var if valid, else 'admin'."""
    raw = os.environ.get("ADMIN_USERNAME", "admin").strip().lower()
    if not raw:
        return "admin"
    try:
        return normalize_username(raw)
    except ValueError:
        return "admin"


def get_max_users() -> int:
    """Return configured MAX_USERS cap (0 = unlimited, default 100)."""
    raw = os.environ.get("MAX_USERS", str(DEFAULT_MAX_USERS)).strip()
    if not raw:
        return DEFAULT_MAX_USERS
    try:
        val = int(raw)
        return max(0, val)
    except ValueError:
        return DEFAULT_MAX_USERS


def _clean_display_name(display_name: Any, fallback: str) -> str:
    if not isinstance(display_name, str):
        raise ValueError("Display name must be a string")
    dname = display_name.strip()
    if len(dname) > MAX_DISPLAY_NAME_LENGTH:
        raise ValueError(f"Display name must be at most {MAX_DISPLAY_NAME_LENGTH} characters")
    return dname or fallback


def _validate_password(password: Any) -> str:
    if not isinstance(password, str):
        raise ValueError("Password must be a string")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters")
    if not password.strip():
        raise ValueError("Password cannot be only whitespace")
    return password


def init_users(base_db_path: Optional[str] = None) -> None:
    """Initialize users.db, shared session_secret, and optional APP_PASSWORD admin."""
    base = Path(base_db_path or db.get_db_path())
    users_db_path = str(Path(get_users_db_path(base_db_path)).resolve())
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    initial_pw = os.environ.get("APP_PASSWORD", "")
    if initial_pw:
        if not initial_pw.strip():
            raise ValueError("APP_PASSWORD cannot be only whitespace")
        if len(initial_pw) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"APP_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters")
        if len(initial_pw) > MAX_PASSWORD_LENGTH:
            raise ValueError(f"APP_PASSWORD must be at most {MAX_PASSWORD_LENGTH} characters")
    admin_uname = get_default_admin_username() if initial_pw else ""
    cache_key = (initial_pw, admin_uname)

    with _INIT_LOCK:
        if _INITIALIZED_USERS_DBS.get(users_db_path) == cache_key and Path(users_db_path).exists():
            return

        need_admin_db_init = False
        with _get_conn(base_db_path) as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(USERS_SCHEMA_SQL)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "token_version" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")

            existing_secret = conn.execute(
                "SELECT value FROM meta WHERE key = 'session_secret'"
            ).fetchone()
            if not existing_secret:
                try:
                    legacy_secret = db.get_setting("session_secret", db_path=str(base)) if base.exists() else None
                except sqlite3.Error:
                    legacy_secret = None
                secret = legacy_secret or secrets.token_hex(32)
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('session_secret', ?)",
                    (secret,),
                )

            if initial_pw:
                admin_row = conn.execute(
                    "SELECT * FROM users WHERE username = ?",
                    (admin_uname,),
                ).fetchone()
                if not admin_row:
                    conn.execute(
                        """
                        INSERT INTO users (username, display_name, password_hash, is_admin, db_filename, created_at)
                        VALUES (?, ?, ?, 1, ?, ?)
                        """,
                        (admin_uname, admin_uname, auth.hash_password(initial_pw), base.name, now),
                    )
                    need_admin_db_init = True
                elif not (admin_row["password_hash"] or "").strip():
                    conn.execute(
                        "UPDATE users SET password_hash = ?, is_admin = 1 WHERE username = ?",
                        (auth.hash_password(initial_pw), admin_uname),
                    )
                    need_admin_db_init = True

        if need_admin_db_init:
            db.init_db(db_path=str(base))
        _INITIALIZED_USERS_DBS[users_db_path] = cache_key


def get_session_secret(base_db_path: Optional[str] = None) -> str:
    """Return the shared HMAC session secret from users.db."""
    init_users(base_db_path)
    with _get_conn(base_db_path) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = 'session_secret'").fetchone()
        if row:
            return row["value"]
        secret = secrets.token_hex(32)
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('session_secret', ?)",
            (secret,),
        )
        row = conn.execute("SELECT value FROM meta WHERE key = 'session_secret'").fetchone()
        return row["value"] if row else secret


def rotate_session_secret(base_db_path: Optional[str] = None) -> str:
    """Generate and persist a new HMAC session secret, invalidating prior session tokens."""
    init_users(base_db_path)
    new_secret = secrets.token_hex(32)
    with _get_conn(base_db_path, immediate=True) as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('session_secret', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (new_secret,),
        )
    return new_secret


def _format_user(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "is_admin": bool(row["is_admin"]),
        "has_password": bool(row["password_hash"]),
        "db_filename": row["db_filename"],
        "token_version": int(row["token_version"]) if "token_version" in row.keys() else 0,
        "created_at": row["created_at"],
    }


def public_user(user: Dict[str, Any]) -> Dict[str, Any]:
    """Return a user dict safe for API responses by stripping internal fields."""
    return {k: v for k, v in user.items() if k not in _INTERNAL_USER_FIELDS}


def user_db_lock(username: str) -> threading.RLock:
    """Return a per-username reentrant lock guarding DB lifecycle operations."""
    uname = str(username or "").strip().lower()
    with _USER_LOCKS_GUARD:
        lock = _USER_DB_LOCKS.get(uname)
        if lock is None:
            lock = threading.RLock()
            _USER_DB_LOCKS[uname] = lock
        return lock


def get_user(username: str, base_db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Fetch a user record (including password_hash for internal auth checks)."""
    cleaned = str(username or "").strip().lower()
    if not cleaned:
        return None
    with _get_conn(base_db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (cleaned,)).fetchone()
        if not row:
            return None
        d = _format_user(row)
        d["password_hash"] = row["password_hash"]
        return d


def list_users(base_db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """List all registered users without exposing password hashes."""
    with _get_conn(base_db_path) as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY is_admin DESC, id ASC").fetchall()
        return [_format_user(r) for r in rows]


def count_users(base_db_path: Optional[str] = None) -> int:
    """Return total number of registered users."""
    with _get_conn(base_db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return int(row["cnt"]) if row else 0


def resolve_user_db_path(username: str, base_db_path: Optional[str] = None) -> str:
    """Resolve the isolated SQLite database path for `username` safely within data dir."""
    base = Path(base_db_path or db.get_db_path())
    user = get_user(username, base_db_path=base_db_path)
    if not user:
        raise db.NotFoundError(f"User '{username}' not found")
    base_dir = base.parent.resolve()
    target = (base_dir / user["db_filename"]).resolve()
    if not target.is_relative_to(base_dir):
        raise ValueError("Invalid user database path")
    return str(target)


def create_user(
    username: str,
    password: str,
    display_name: str = "",
    is_admin: bool = False,
    base_db_path: Optional[str] = None,
    db_filename: Optional[str] = None,
    currency: Optional[str] = None,
    require_empty: bool = False,
    max_users: int = 0,
) -> Dict[str, Any]:
    """Create a new user with an isolated SQLite database and required password."""
    init_users(base_db_path)
    uname = normalize_username(username)
    dname = _clean_display_name(display_name, uname)
    pw = _validate_password(password)
    pw_hash = auth.hash_password(pw)

    base = Path(base_db_path or db.get_db_path())
    resolved_filename = db_filename or f"users/{uname}.db"
    base_dir = base.parent.resolve()
    target_db = (base_dir / resolved_filename).resolve()
    if not target_db.is_relative_to(base_dir):
        raise ValueError("Invalid database path")

    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    db_existed_before = target_db.exists()

    with _get_conn(base_db_path, immediate=True) as conn:
        if require_empty or max_users > 0:
            cnt = int(conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"])
            if require_empty and cnt > 0:
                raise SetupCompletedError("Initial setup has already been completed")
            if max_users > 0 and cnt >= max_users:
                raise MaxUsersError("Maximum number of registered users reached")
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (uname,)).fetchone()
        if existing:
            raise ValueError(f"Username '{uname}' already exists")
        cur = conn.execute(
            """
            INSERT INTO users (username, display_name, password_hash, is_admin, db_filename, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (uname, dname, pw_hash, 1 if is_admin else 0, resolved_filename, now),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()

    try:
        db.init_db(db_path=str(target_db), currency=currency)
    except Exception:
        with _get_conn(base_db_path, immediate=True) as conn:
            conn.execute("DELETE FROM users WHERE username = ?", (uname,))
        if not db_existed_before:
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(target_db) + suffix)
                if p.exists():
                    p.unlink()
        raise
    return _format_user(row)


def set_user_password(username: str, new_password: str, base_db_path: Optional[str] = None) -> bool:
    """Update a user's password (min 8 chars) and bump token_version to revoke old sessions."""
    uname = str(username or "").strip().lower()
    pw = _validate_password(new_password)
    pw_hash = auth.hash_password(pw)

    with _get_conn(base_db_path) as conn:
        cur = conn.execute(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE username = ?",
            (pw_hash, uname),
        )
        if cur.rowcount == 0:
            raise db.NotFoundError(f"User '{uname}' not found")
    return True


def update_user_profile(username: str, display_name: Any, base_db_path: Optional[str] = None) -> Dict[str, Any]:
    """Update a user's display_name."""
    uname = str(username or "").strip().lower()
    dname = _clean_display_name(display_name, uname)
    with _get_conn(base_db_path) as conn:
        cur = conn.execute(
            "UPDATE users SET display_name = ? WHERE username = ?",
            (dname, uname),
        )
        if cur.rowcount == 0:
            raise db.NotFoundError(f"User '{uname}' not found")
        row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
        return _format_user(row)


def bump_token_version(username: str, base_db_path: Optional[str] = None) -> int:
    """Increment a user's token_version to invalidate existing session tokens."""
    uname = str(username or "").strip().lower()
    if not uname:
        return 0
    with _get_conn(base_db_path) as conn:
        conn.execute(
            "UPDATE users SET token_version = token_version + 1 WHERE username = ?",
            (uname,),
        )
        row = conn.execute("SELECT token_version FROM users WHERE username = ?", (uname,)).fetchone()
        return int(row["token_version"]) if row else 0


def delete_user(
    username: str,
    acting_username: Optional[str] = None,
    base_db_path: Optional[str] = None,
) -> None:
    """Delete a user (not yourself, not the last admin) and their isolated database file."""
    uname = str(username or "").strip().lower()
    if acting_username and uname == acting_username.strip().lower():
        raise ValueError("Cannot delete your own active account")

    base = Path(base_db_path or db.get_db_path())
    with user_db_lock(uname):
        with _get_conn(base_db_path, immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
            if not row:
                raise db.NotFoundError(f"User '{uname}' not found")
            if row["is_admin"]:
                admin_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users WHERE is_admin = 1").fetchone()["cnt"]
                if admin_cnt <= 1:
                    raise ValueError("Cannot delete the last admin user")
            db_filename = row["db_filename"]
            conn.execute("DELETE FROM users WHERE username = ?", (uname,))

        if db_filename.startswith("users/"):
            target = (base.parent / db_filename).resolve()
            users_dir = (base.parent / "users").resolve()
            if target.is_relative_to(users_dir):
                for suffix in ("", "-wal", "-shm"):
                    p = Path(str(target) + suffix)
                    if p.exists():
                        p.unlink()
