"""SQLite persistence, multi-currency milli-unit arithmetic, budgeting, and financial analytics."""

from __future__ import annotations

import calendar
import csv
import datetime as dt
import io
import math
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCHEMA_VERSION = 2
UNITS_PER_MAJOR = 1000
MAX_MAJOR_AMOUNT = Decimal("9000000000000")
MAX_AMOUNT_UNITS = 9_000_000_000_000_000
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_GROUPED_NUMBER_RE = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
VALID_ACCOUNT_TYPES = ("bank", "cash", "savings", "credit_card", "wallet")
MAX_IMPORT_ROWS = 50_000

_MIGRATED_PATHS_LOCK = threading.Lock()
_MIGRATED_PATHS: set[str] = set()

CURRENCIES: Dict[str, Dict[str, Any]] = {
    "USD": {"code": "USD", "symbol": "$", "decimals": 2, "name": "US Dollar"},
    "EUR": {"code": "EUR", "symbol": "€", "decimals": 2, "name": "Euro"},
    "GBP": {"code": "GBP", "symbol": "£", "decimals": 2, "name": "British Pound"},
    "CAD": {"code": "CAD", "symbol": "C$", "decimals": 2, "name": "Canadian Dollar"},
    "AUD": {"code": "AUD", "symbol": "A$", "decimals": 2, "name": "Australian Dollar"},
    "CHF": {"code": "CHF", "symbol": "CHF", "decimals": 2, "name": "Swiss Franc"},
    "JPY": {"code": "JPY", "symbol": "¥", "decimals": 0, "name": "Japanese Yen"},
    "CNY": {"code": "CNY", "symbol": "¥", "decimals": 2, "name": "Chinese Yuan"},
    "INR": {"code": "INR", "symbol": "₹", "decimals": 2, "name": "Indian Rupee"},
    "BRL": {"code": "BRL", "symbol": "R$", "decimals": 2, "name": "Brazilian Real"},
    "MXN": {"code": "MXN", "symbol": "MX$", "decimals": 2, "name": "Mexican Peso"},
    "SGD": {"code": "SGD", "symbol": "S$", "decimals": 2, "name": "Singapore Dollar"},
    "AED": {"code": "AED", "symbol": "AED", "decimals": 2, "name": "UAE Dirham"},
    "SAR": {"code": "SAR", "symbol": "SAR", "decimals": 2, "name": "Saudi Riyal"},
    "JOD": {"code": "JOD", "symbol": "JOD", "decimals": 3, "name": "Jordanian Dinar"},
    "KWD": {"code": "KWD", "symbol": "KWD", "decimals": 3, "name": "Kuwaiti Dinar"},
    "BHD": {"code": "BHD", "symbol": "BHD", "decimals": 3, "name": "Bahraini Dinar"},
    "OMR": {"code": "OMR", "symbol": "OMR", "decimals": 3, "name": "Omani Rial"},
    "QAR": {"code": "QAR", "symbol": "QAR", "decimals": 2, "name": "Qatari Riyal"},
    "EGP": {"code": "EGP", "symbol": "EGP", "decimals": 2, "name": "Egyptian Pound"},
    "TRY": {"code": "TRY", "symbol": "₺", "decimals": 2, "name": "Turkish Lira"},
    "SEK": {"code": "SEK", "symbol": "kr", "decimals": 2, "name": "Swedish Krona"},
    "NOK": {"code": "NOK", "symbol": "kr", "decimals": 2, "name": "Norwegian Krone"},
    "PLN": {"code": "PLN", "symbol": "zł", "decimals": 2, "name": "Polish Zloty"},
    "KRW": {"code": "KRW", "symbol": "₩", "decimals": 0, "name": "South Korean Won"},
}

_TX_SELECT_SQL = """
    SELECT
        t.*,
        c.name AS category_name, c.color AS category_color, c.icon AS category_icon,
        a.name AS account_name,
        ta.name AS to_account_name
    FROM transactions t
    LEFT JOIN categories c ON c.id = t.category_id
    JOIN accounts a ON a.id = t.account_id
    LEFT JOIN accounts ta ON ta.id = t.to_account_id
"""

_RECURRING_SELECT_SQL = """
    SELECT r.*, c.name AS category_name, c.icon AS category_icon, a.name AS account_name
    FROM recurring_items r
    LEFT JOIN categories c ON c.id = r.category_id
    JOIN accounts a ON a.id = r.account_id
"""


class NotFoundError(Exception):
    """Raised when a requested database record does not exist."""


class ConflictError(Exception):
    """Raised when an operation conflicts with existing references or constraints."""


def get_db_path() -> str:
    """Return configured SQLite database file path."""
    return os.environ.get("DB_PATH", str(Path(__file__).resolve().parent / "data" / "finance.db"))


def list_currencies() -> List[Dict[str, Any]]:
    """Return metadata for all supported currencies."""
    return list(CURRENCIES.values())


def get_default_currency() -> str:
    """Return validated DEFAULT_CURRENCY env var or 'USD'."""
    raw = os.environ.get("DEFAULT_CURRENCY", "USD").strip().upper()
    return raw if raw in CURRENCIES else "USD"


def validate_currency(code: Optional[str]) -> str:
    """Validate an ISO currency code against supported CURRENCIES."""
    if not code:
        return get_default_currency()
    cleaned = str(code).strip().upper()
    if cleaned not in CURRENCIES:
        raise ValueError(f"Unsupported currency '{code}'")
    return cleaned


def get_currency_info(code: Optional[str]) -> Dict[str, Any]:
    """Return currency metadata dict for `code` (falling back to default)."""
    if code and str(code).strip().upper() in CURRENCIES:
        return CURRENCIES[str(code).strip().upper()]
    return CURRENCIES[get_default_currency()]


def current_month_str() -> str:
    """Return current local month formatted as YYYY-MM."""
    return dt.date.today().strftime("%Y-%m")


def current_date_str() -> str:
    """Return current local date formatted as YYYY-MM-DD."""
    return dt.date.today().strftime("%Y-%m-%d")


def validate_month(month: Optional[str], allow_default: bool = False) -> str:
    """Validate YYYY-MM month string (or 'default' when allowed) or return current month."""
    if not month:
        return current_month_str()
    if not isinstance(month, str):
        raise ValueError(f"Invalid month format '{month}'; expected YYYY-MM")
    if allow_default and month == "default":
        return "default"
    if not MONTH_RE.match(month):
        raise ValueError(f"Invalid month format '{month}'; expected YYYY-MM")
    return month


def validate_date(date_str: Optional[str]) -> str:
    """Validate YYYY-MM-DD date string or return today."""
    if not date_str:
        return current_date_str()
    if not isinstance(date_str, str) or not DATE_RE.match(date_str):
        raise ValueError(f"Invalid date format '{date_str}'; expected YYYY-MM-DD")
    dt.date.fromisoformat(date_str)
    return date_str


def _parse_int_id(raw: Any, field_name: str) -> int:
    """Parse a positive integer ID, rejecting booleans, floats, and non-numeric values."""
    if raw is None or isinstance(raw, bool) or isinstance(raw, float):
        raise ValueError(f"Invalid {field_name}")
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            raise ValueError(f"Invalid {field_name}")
        raw = s
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field_name}") from exc
    if val <= 0:
        raise ValueError(f"Invalid {field_name}")
    return val


def _validate_goal_deadline(raw: Any) -> str:
    """Validate optional goal deadline as YYYY-MM-DD or YYYY-MM."""
    deadline = _clean_text(raw, 20, "Deadline")
    if not deadline:
        return ""
    if MONTH_RE.match(deadline):
        return deadline
    if DATE_RE.match(deadline):
        dt.date.fromisoformat(deadline)
        return deadline
    raise ValueError("Deadline must be formatted as YYYY-MM-DD or YYYY-MM")


def _clean_text(value: Any, max_len: int, field_name: str, required: bool = False) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{field_name} is required")
    if len(text) > max_len:
        raise ValueError(f"{field_name} must be at most {max_len} characters")
    return text


def _require_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    return value.strip()


def _parse_bool(val: Any, field_name: str = "flag") -> bool:
    """Strictly parse a boolean from bool, 0/1 int, or 'true'/'false'/'1'/'0' string."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        if val == 1:
            return True
        if val == 0:
            return False
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1"):
            return True
        if s in ("false", "0"):
            return False
    raise ValueError(f"Invalid boolean value for '{field_name}'")


def _parse_day_of_month(raw_dom: Any, default: int = 1) -> int:
    if raw_dom in (None, ""):
        return max(1, min(31, int(default)))
    if isinstance(raw_dom, (bool, float)):
        raise ValueError("Invalid day_of_month")
    try:
        val = int(raw_dom)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid day_of_month") from exc
    return max(1, min(31, val))


def _validate_hex_color(color: Any, default: str = "#10b981") -> str:
    c = str(color or default).strip()
    if not HEX_COLOR_RE.match(c):
        raise ValueError("Color must be a valid 6-digit hex code (e.g. #10b981)")
    return c.lower()


def shift_month(month: str, delta: int) -> str:
    """Shift a YYYY-MM month by `delta` months."""
    year_s, mon_s = month.split("-")
    total_months = int(year_s) * 12 + (int(mon_s) - 1) + delta
    new_year, new_mon_idx = divmod(total_months, 12)
    return f"{new_year:04d}-{new_mon_idx + 1:02d}"


def _month_bounds(month: str) -> Tuple[str, str]:
    """Return inclusive start date and exclusive end date (YYYY-MM-DD) for `month`."""
    return f"{month}-01", f"{shift_month(month, 1)}-01"


def _scheduled_date_for_month(month: str, day_of_month: int) -> str:
    """Return YYYY-MM-DD for `month` clamping `day_of_month` to the month's last day."""
    year_s, mon_s = month.split("-")
    year, mon = int(year_s), int(mon_s)
    last_day = calendar.monthrange(year, mon)[1]
    clamped = max(1, min(last_day, int(day_of_month)))
    return f"{year:04d}-{mon:02d}-{clamped:02d}"


def _compute_next_charge_date(day_of_month: int, start_date: str, is_active: bool) -> str:
    """Compute next upcoming charge date (YYYY-MM-DD) respecting start_date and billing day."""
    if not is_active:
        return ""
    today = dt.date.today()
    anchor = today
    if start_date:
        try:
            start_d = dt.date.fromisoformat(start_date)
            if start_d > anchor:
                anchor = start_d
        except ValueError:
            pass
    anchor_month = anchor.strftime("%Y-%m")
    candidate = dt.date.fromisoformat(_scheduled_date_for_month(anchor_month, day_of_month))
    if candidate < anchor:
        next_month = shift_month(anchor_month, 1)
        candidate = dt.date.fromisoformat(_scheduled_date_for_month(next_month, day_of_month))
    return candidate.isoformat()


def month_label(month: str) -> str:
    """Format YYYY-MM into human-readable label like 'Dec 2026'."""
    year_s, mon_s = month.split("-")
    d = dt.date(int(year_s), int(mon_s), 1)
    return d.strftime("%b %Y")


def amount_to_units(
    value: Any,
    allow_negative: bool = False,
    allow_zero: bool = True,
    decimals: int = 3,
) -> int:
    """Convert a major currency amount to exact integer milli-units (1 major = 1000 units)."""
    if value is None or value == "":
        raise ValueError("Amount is required")
    if isinstance(value, bool):
        raise ValueError("Invalid numeric amount")
    raw_str = str(value).strip()
    if "," in raw_str:
        if not _GROUPED_NUMBER_RE.match(raw_str):
            raise ValueError("Invalid number format")
        cleaned = raw_str.replace(",", "")
    else:
        cleaned = raw_str
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid amount: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError("Amount must be finite")
    if abs(dec) > MAX_MAJOR_AMOUNT:
        raise ValueError("Amount exceeds maximum supported value")
    dec_places = max(0, min(3, int(decimals)))
    quantum = Decimal("1") if dec_places == 0 else Decimal(f"1e-{dec_places}")
    try:
        rounded = dec.quantize(quantum, rounding=ROUND_HALF_UP)
        units = int((rounded * Decimal(UNITS_PER_MAJOR)).to_integral_value(rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid amount: {value!r}") from exc
    if not allow_negative and units < 0:
        raise ValueError("Amount cannot be negative")
    if not allow_zero and units == 0:
        raise ValueError("Amount must be greater than zero")
    return units


def units_to_float(units: int, decimals: int = 2) -> float:
    """Convert integer milli-units to a float quantized to `decimals` decimal places."""
    dec_places = max(0, min(3, int(decimals)))
    quantum = Decimal("1") if dec_places == 0 else Decimal(f"1e-{dec_places}")
    val = (Decimal(int(units)) / Decimal(UNITS_PER_MAJOR)).quantize(quantum, rounding=ROUND_HALF_UP)
    return float(val)


def format_amount(
    units: int,
    decimals: int = 2,
    currency_code: Optional[str] = None,
) -> str:
    """Format integer milli-units with thousands separators and exact `decimals` places."""
    dec_places = max(0, min(3, int(decimals)))
    val = Decimal(int(units)) / Decimal(UNITS_PER_MAJOR)
    quantum = Decimal("1") if dec_places == 0 else Decimal(f"1e-{dec_places}")
    q = val.quantize(quantum, rounding=ROUND_HALF_UP)
    formatted = f"{q:,.{dec_places}f}"
    return f"{formatted} {currency_code}" if currency_code else formatted


def _connect(db_path: Optional[str] = None, immediate: bool = False) -> sqlite3.Connection:
    path = db_path or get_db_path()
    parent = Path(path).parent
    if str(parent) and str(parent) != ".":
        parent.mkdir(parents=True, exist_ok=True)
    kwargs: Dict[str, Any] = {"timeout": 15.0}
    if immediate:
        kwargs["isolation_level"] = None
    conn = sqlite3.connect(path, **kwargs)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    return conn


@contextmanager
def get_conn(db_path: Optional[str] = None, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Context manager yielding an autocommitting/rolling-back SQLite connection."""
    conn = _connect(db_path, immediate=immediate)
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
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        else:
            conn.rollback()
        raise
    finally:
        conn.close()


def _conn_currency(conn: sqlite3.Connection) -> Dict[str, Any]:
    row = conn.execute("SELECT value FROM settings WHERE key = 'currency'").fetchone()
    return get_currency_info(row["value"] if row else None)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL DEFAULT 'bank' CHECK (type IN ('bank', 'cash', 'savings', 'credit_card', 'wallet')),
    initial_balance_units INTEGER NOT NULL DEFAULT 0,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('expense', 'income')),
    color TEXT NOT NULL DEFAULT '#10b981',
    icon TEXT NOT NULL DEFAULT '•',
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_type TEXT NOT NULL CHECK (tx_type IN ('expense', 'income', 'transfer')),
    amount_units INTEGER NOT NULL CHECK (amount_units > 0),
    tx_date TEXT NOT NULL,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    to_account_id INTEGER REFERENCES accounts(id) ON DELETE RESTRICT,
    description TEXT NOT NULL DEFAULT '',
    recurring_id INTEGER REFERENCES recurring_items(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    CHECK (
        (tx_type = 'transfer' AND to_account_id IS NOT NULL AND to_account_id != account_id AND category_id IS NULL AND recurring_id IS NULL)
        OR (tx_type != 'transfer' AND to_account_id IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(tx_date);
CREATE INDEX IF NOT EXISTS idx_tx_type ON transactions(tx_type);
CREATE INDEX IF NOT EXISTS idx_tx_date_type ON transactions(tx_date, tx_type);
CREATE INDEX IF NOT EXISTS idx_tx_account ON transactions(account_id);
CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category_id);
CREATE INDEX IF NOT EXISTS idx_tx_to_account ON transactions(to_account_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tx_recurring_month
    ON transactions(recurring_id, substr(tx_date, 1, 7))
    WHERE recurring_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS budgets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    month TEXT NOT NULL,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    limit_units INTEGER NOT NULL CHECK (limit_units >= 0),
    UNIQUE(month, category_id)
);

CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'Savings',
    target_units INTEGER NOT NULL CHECK (target_units > 0),
    current_units INTEGER NOT NULL DEFAULT 0 CHECK (current_units >= 0),
    monthly_contribution_units INTEGER NOT NULL DEFAULT 0 CHECK (monthly_contribution_units >= 0),
    deadline TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS debts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    total_units INTEGER NOT NULL CHECK (total_units >= 0),
    remaining_units INTEGER NOT NULL CHECK (remaining_units >= 0),
    monthly_payment_units INTEGER NOT NULL DEFAULT 0 CHECK (monthly_payment_units >= 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deferred', 'paid')),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    CHECK ((status = 'paid' AND remaining_units = 0) OR (status != 'paid' AND remaining_units > 0))
);

CREATE TABLE IF NOT EXISTS recurring_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    tx_type TEXT NOT NULL CHECK (tx_type IN ('expense', 'income')),
    amount_units INTEGER NOT NULL CHECK (amount_units > 0),
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
    day_of_month INTEGER NOT NULL DEFAULT 1 CHECK (day_of_month BETWEEN 1 AND 31),
    start_date TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    last_applied_month TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_recurring_account_active ON recurring_items(account_id, is_active);

CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT NOT NULL UNIQUE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE
);
"""

EXPENSE_CATEGORIES = [
    ("Food and groceries", "#10b981", "🛒", 1),
    ("Transportation and fuel", "#3b82f6", "⛽", 2),
    ("Bills and subscriptions", "#8b5cf6", "📱", 3),
    ("Shopping and personal expenses", "#ec4899", "🛍️", 4),
    ("Entertainment", "#f59e0b", "🎬", 5),
    ("Family and social obligations", "#06b6d4", "🤝", 6),
    ("Education and development", "#6366f1", "📚", 7),
    ("Health and emergency", "#ef4444", "🏥", 8),
    ("Other expenses", "#64748b", "📦", 9),
]

INCOME_CATEGORIES = [
    ("Salary", "#10b981", "💼", 101),
    ("Freelance / Side Income", "#14b8a6", "💻", 102),
    ("Bonus / Gift", "#22c55e", "🎁", 103),
    ("Other Income", "#0ea5e9", "💵", 104),
]

SEED_RULES = {
    "Bills and subscriptions": [
        "phone", "internet", "electric", "water", "rent", "netflix",
        "spotify", "cloud", "bill", "subscription", "insurance",
    ],
    "Shopping and personal expenses": [
        "haircut", "barber", "salon", "clothes", "shoes", "amazon", "shopping", "personal",
    ],
    "Transportation and fuel": [
        "uber", "lyft", "taxi", "fuel", "gas", "petrol", "bus", "train", "metro", "parking", "flight",
    ],
    "Food and groceries": [
        "grocery", "groceries", "supermarket", "coffee", "cafe", "restaurant",
        "lunch", "dinner", "breakfast", "food", "pizza", "burger",
    ],
    "Health and emergency": [
        "pharmacy", "doctor", "hospital", "clinic", "dentist", "medicine", "repair", "emergency",
    ],
    "Education and development": [
        "course", "udemy", "book", "books", "certification", "training", "tuition",
    ],
    "Family and social obligations": [
        "gift", "family", "wedding", "charity", "donation",
    ],
    "Entertainment": [
        "cinema", "movie", "game", "games", "concert", "bowling", "outing",
    ],
}


_V1_COLUMN_RENAMES: Tuple[Tuple[str, str, str], ...] = (
    ("accounts", "initial_balance_fils", "initial_balance_units"),
    ("transactions", "amount_fils", "amount_units"),
    ("budgets", "limit_fils", "limit_units"),
    ("goals", "target_fils", "target_units"),
    ("goals", "current_fils", "current_units"),
    ("goals", "monthly_contribution_fils", "monthly_contribution_units"),
    ("debts", "total_fils", "total_units"),
    ("debts", "remaining_fils", "remaining_units"),
    ("debts", "monthly_payment_fils", "monthly_payment_units"),
    ("recurring_items", "amount_fils", "amount_units"),
)


def _migrate_v1_columns(conn: sqlite3.Connection) -> None:
    """Rename legacy v1 `*_fils` SQL columns/settings to v2 `*_units` if present."""
    cols_cache: Dict[str, set[str]] = {}
    for table, old_col, new_col in _V1_COLUMN_RENAMES:
        if table not in cols_cache:
            cols_cache[table] = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        cols = cols_cache[table]
        if old_col in cols and new_col not in cols:
            conn.execute(f"ALTER TABLE {table} RENAME COLUMN {old_col} TO {new_col}")
            cols.remove(old_col)
            cols.add(new_col)
    if conn.execute("SELECT 1 FROM settings WHERE key = 'planned_monthly_income_fils'").fetchone():
        conn.execute(
            "UPDATE OR IGNORE settings SET key = 'planned_monthly_income_units' "
            "WHERE key = 'planned_monthly_income_fils'"
        )
        conn.execute("DELETE FROM settings WHERE key = 'planned_monthly_income_fils'")


def _run_schema_migrations(conn: sqlite3.Connection) -> None:
    """Apply idempotent schema migrations up to SCHEMA_VERSION."""
    ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if ver >= SCHEMA_VERSION:
        return
    _migrate_v1_columns(conn)
    rec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(recurring_items)").fetchall()}
    if "start_date" not in rec_cols:
        conn.execute("ALTER TABLE recurring_items ADD COLUMN start_date TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tx_date_type ON transactions(tx_date, tx_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recurring_account_active ON recurring_items(account_id, is_active)")
    debt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(debts)").fetchall()}
    if "interest_rate" in debt_cols:
        conn.execute("ALTER TABLE debts DROP COLUMN interest_rate")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def ensure_schema_migrated(db_path: Optional[str] = None) -> None:
    """Ensure DB at `db_path` has run migrations up to SCHEMA_VERSION (cached per path)."""
    target = db_path or get_db_path()
    resolved = str(Path(target).resolve())
    with _MIGRATED_PATHS_LOCK:
        if resolved in _MIGRATED_PATHS:
            return
    if not Path(resolved).exists():
        return

    ro_uri = f"{Path(resolved).as_uri()}?mode=ro"
    ro_conn = sqlite3.connect(ro_uri, uri=True, timeout=15.0)
    try:
        ro_conn.execute("PRAGMA busy_timeout = 15000;")
        has_accounts = ro_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'accounts'"
        ).fetchone()
        if not has_accounts:
            return
        ver = int(ro_conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        ro_conn.close()

    if ver >= SCHEMA_VERSION:
        with _MIGRATED_PATHS_LOCK:
            _MIGRATED_PATHS.add(resolved)
        return

    with get_conn(resolved, immediate=True) as conn:
        _run_schema_migrations(conn)
    with _MIGRATED_PATHS_LOCK:
        _MIGRATED_PATHS.add(resolved)


def init_db(db_path: Optional[str] = None, currency: Optional[str] = None) -> None:
    """Create tables and seed clean starter accounts, categories, and rules if empty."""
    curr_code = validate_currency(currency)
    with get_conn(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(SCHEMA_SQL)

    with get_conn(db_path, immediate=True) as conn:
        has_accounts = conn.execute("SELECT COUNT(*) AS c FROM accounts").fetchone()["c"] > 0
        has_categories = conn.execute("SELECT COUNT(*) AS c FROM categories").fetchone()["c"] > 0

        if not has_accounts and not has_categories:
            now = dt.datetime.now().isoformat(timespec="seconds")

            default_settings = {
                "currency": curr_code,
                "planned_monthly_income_units": "0",
                "session_secret": secrets.token_hex(32),
                "auto_post_recurring": "0",
            }
            for k, v in default_settings.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v)
                )

            conn.execute(
                "INSERT INTO accounts (name, type, initial_balance_units, is_active, created_at) VALUES (?, ?, 0, 1, ?)",
                ("Bank Account", "bank", now),
            )
            conn.execute(
                "INSERT INTO accounts (name, type, initial_balance_units, is_active, created_at) VALUES (?, ?, 0, 1, ?)",
                ("Cash", "cash", now),
            )

            cat_ids: Dict[str, int] = {}
            for name, color, icon, order in EXPENSE_CATEGORIES:
                cur = conn.execute(
                    "INSERT INTO categories (name, kind, color, icon, sort_order) VALUES (?, 'expense', ?, ?, ?)",
                    (name, color, icon, order),
                )
                cat_id = cur.lastrowid
                cat_ids[name] = cat_id
                conn.execute(
                    "INSERT INTO budgets (month, category_id, limit_units) VALUES ('default', ?, 0)",
                    (cat_id,),
                )

            for name, color, icon, order in INCOME_CATEGORIES:
                cur = conn.execute(
                    "INSERT INTO categories (name, kind, color, icon, sort_order) VALUES (?, 'income', ?, ?, ?)",
                    (name, color, icon, order),
                )
                cat_ids[name] = cur.lastrowid

            for cat_name, keywords in SEED_RULES.items():
                cid = cat_ids[cat_name]
                for kw in keywords:
                    conn.execute(
                        "INSERT OR IGNORE INTO category_rules (keyword, category_id) VALUES (?, ?)",
                        (kw.lower(), cid),
                    )
        else:
            existing_secret = conn.execute(
                "SELECT value FROM settings WHERE key = 'session_secret'"
            ).fetchone()
            if not existing_secret:
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES ('session_secret', ?)",
                    (secrets.token_hex(32),),
                )

        _run_schema_migrations(conn)


def _find_account_id(conn: sqlite3.Connection, preferred_name: str, acc_type: str, fallback_any: bool = False) -> Optional[int]:
    row = (
        conn.execute("SELECT id FROM accounts WHERE name = ?", (preferred_name,)).fetchone()
        or conn.execute("SELECT id FROM accounts WHERE type = ? ORDER BY id ASC LIMIT 1", (acc_type,)).fetchone()
    )
    if not row and fallback_any:
        row = conn.execute("SELECT id FROM accounts ORDER BY id ASC LIMIT 1").fetchone()
    return int(row["id"]) if row else None


def validate_onboarding_payload(data: Any) -> None:
    """Validate onboarding payload fields without touching SQLite."""
    if data is None or data == {}:
        return
    if not isinstance(data, dict):
        raise ValueError("Onboarding payload must be a JSON object")
    curr_code = validate_currency(data.get("currency"))
    dec = get_currency_info(curr_code)["decimals"]

    for field in ("bank_balance", "cash_balance", "monthly_income", "planned_monthly_income"):
        raw_val = data.get(field)
        if raw_val is not None and str(raw_val).strip() != "":
            amount_to_units(raw_val, allow_zero=True, decimals=dec)

    for bills_key in ("fixed_bills", "bills"):
        if bills_key in data and data[bills_key] is not None:
            bills = data[bills_key]
            if not isinstance(bills, list):
                raise ValueError(f"{bills_key} must be a list")
            for bill in bills:
                if not isinstance(bill, dict):
                    continue
                b_name = _clean_text(bill.get("name"), 100, "Bill name", required=False)
                b_amt_raw = bill.get("amount")
                if not b_name or b_amt_raw is None or str(b_amt_raw).strip() == "":
                    continue
                amount_to_units(b_amt_raw, allow_zero=True, decimals=dec)


def apply_user_onboarding(data: Dict[str, Any], db_path: Optional[str] = None) -> None:
    """Apply optional currency, starting balances, monthly income, and fixed bills for a new user."""
    if not data:
        return
    validate_onboarding_payload(data)
    bank_raw = data.get("bank_balance")
    cash_raw = data.get("cash_balance")
    income_raw = data.get("monthly_income") if "monthly_income" in data else data.get("planned_monthly_income")
    if "fixed_bills" in data:
        fixed_bills = data.get("fixed_bills") or []
    else:
        fixed_bills = data.get("bills") or []

    bills_added = False
    with get_conn(db_path, immediate=True) as conn:
        if data.get("currency"):
            curr_code = validate_currency(data.get("currency"))
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('currency', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (curr_code,),
            )
        curr = _conn_currency(conn)
        dec = curr["decimals"]

        bank_id = _find_account_id(conn, "Bank Account", "bank", fallback_any=True)
        cash_id = _find_account_id(conn, "Cash", "cash", fallback_any=False)

        if bank_raw is not None and str(bank_raw).strip() != "" and bank_id is not None:
            bank_units = amount_to_units(bank_raw, allow_zero=True, decimals=dec)
            conn.execute(
                "UPDATE accounts SET initial_balance_units = ? WHERE id = ?",
                (bank_units, bank_id),
            )
        if cash_raw is not None and str(cash_raw).strip() != "" and cash_id is not None:
            cash_units = amount_to_units(cash_raw, allow_zero=True, decimals=dec)
            conn.execute(
                "UPDATE accounts SET initial_balance_units = ? WHERE id = ?",
                (cash_units, cash_id),
            )

        salary_row = (
            conn.execute("SELECT id FROM categories WHERE name = 'Salary'").fetchone()
            or conn.execute("SELECT id FROM categories WHERE kind = 'income' ORDER BY sort_order ASC, id ASC LIMIT 1").fetchone()
        )
        salary_cat_id = salary_row["id"] if salary_row else None
        bills_row = (
            conn.execute("SELECT id FROM categories WHERE name = 'Bills and subscriptions'").fetchone()
            or conn.execute("SELECT id FROM categories WHERE kind = 'expense' ORDER BY sort_order ASC, id ASC LIMIT 1").fetchone()
        )
        bills_cat_id = bills_row["id"] if bills_row else None
        default_start = f"{current_month_str()}-01"

        if income_raw is not None and str(income_raw).strip() != "":
            income_units = amount_to_units(income_raw, allow_zero=True, decimals=dec)
            if income_units > 0:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('planned_monthly_income_units', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(income_units),),
                )
                if bank_id is not None:
                    conn.execute(
                        """
                        INSERT INTO recurring_items
                            (name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, is_active, last_applied_month, notes)
                        VALUES (?, 'income', ?, ?, ?, 1, ?, 1, '', 'Monthly income')
                        """,
                        ("Monthly Salary", income_units, salary_cat_id, bank_id, default_start),
                    )

        for bill in fixed_bills:
            if not isinstance(bill, dict):
                continue
            b_name = _clean_text(bill.get("name"), 100, "Bill name", required=False)
            b_amt_raw = bill.get("amount")
            if not b_name or b_amt_raw is None or str(b_amt_raw).strip() == "":
                continue
            b_units = amount_to_units(b_amt_raw, allow_zero=True, decimals=dec)
            if b_units <= 0:
                continue
            try:
                dom = max(1, min(31, int(bill.get("day_of_month") or 1)))
            except (ValueError, TypeError):
                dom = 1
            if bank_id is not None:
                conn.execute(
                    """
                    INSERT INTO recurring_items
                        (name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, is_active, last_applied_month, notes)
                    VALUES (?, 'expense', ?, ?, ?, ?, ?, 1, '', 'Fixed monthly bill')
                    """,
                    (b_name, b_units, bills_cat_id, bank_id, dom, default_start),
                )
                bills_added = True

        if bills_added:
            _sync_budgets_from_recurring_conn(conn)


def get_setting(key: str, default: Optional[str] = None, db_path: Optional[str] = None) -> Optional[str]:
    with get_conn(db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def _get_all_settings_conn(conn: sqlite3.Connection) -> Dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    raw = {r["key"]: r["value"] for r in rows}
    curr = get_currency_info(raw.get("currency"))
    dec = curr["decimals"]
    planned_units = int(raw.get("planned_monthly_income_units", "0"))
    return {
        "currency": curr["code"],
        "currency_symbol": curr["symbol"],
        "currency_decimals": dec,
        "currency_name": curr["name"],
        "planned_monthly_income_units": planned_units,
        "planned_monthly_income": units_to_float(planned_units, decimals=dec),
        "planned_monthly_income_formatted": format_amount(planned_units, decimals=dec),
        "auto_post_recurring": raw.get("auto_post_recurring", "0") == "1",
        "currencies": list_currencies(),
    }


def get_all_settings(db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path) as conn:
        return _get_all_settings_conn(conn)


def _requantize_units(units: int, quantum: int, min_positive: int = 0) -> int:
    if quantum <= 1:
        return units
    q = Decimal(quantum)
    scaled = int((Decimal(units) / q).to_integral_value(rounding=ROUND_HALF_UP) * q)
    if min_positive > 0 and units > 0 and scaled == 0:
        return min_positive
    return scaled


def _requantize_ledger_conn(
    conn: sqlite3.Connection,
    new_decimals: int,
    skip_planned_income: bool = False,
) -> None:
    """Atomically re-quantize all `*_units` columns to the new currency quantum using ROUND_HALF_UP."""
    quantum = 10 ** (3 - max(0, min(3, int(new_decimals))))
    if quantum <= 1:
        return

    for r in conn.execute("SELECT id, initial_balance_units FROM accounts").fetchall():
        new_u = _requantize_units(int(r["initial_balance_units"]), quantum)
        if new_u != int(r["initial_balance_units"]):
            conn.execute("UPDATE accounts SET initial_balance_units = ? WHERE id = ?", (new_u, r["id"]))

    for r in conn.execute("SELECT id, amount_units FROM transactions").fetchall():
        new_u = _requantize_units(int(r["amount_units"]), quantum, min_positive=quantum)
        if new_u != int(r["amount_units"]):
            conn.execute("UPDATE transactions SET amount_units = ? WHERE id = ?", (new_u, r["id"]))

    for r in conn.execute("SELECT id, limit_units FROM budgets").fetchall():
        new_u = _requantize_units(int(r["limit_units"]), quantum)
        if new_u != int(r["limit_units"]):
            conn.execute("UPDATE budgets SET limit_units = ? WHERE id = ?", (new_u, r["id"]))

    for r in conn.execute(
        "SELECT id, target_units, current_units, monthly_contribution_units FROM goals"
    ).fetchall():
        nt = _requantize_units(int(r["target_units"]), quantum, min_positive=quantum)
        nc = _requantize_units(int(r["current_units"]), quantum)
        nm = _requantize_units(int(r["monthly_contribution_units"]), quantum)
        if (nt, nc, nm) != (int(r["target_units"]), int(r["current_units"]), int(r["monthly_contribution_units"])):
            conn.execute(
                "UPDATE goals SET target_units = ?, current_units = ?, monthly_contribution_units = ? WHERE id = ?",
                (nt, nc, nm, r["id"]),
            )

    for r in conn.execute(
        "SELECT id, total_units, remaining_units, monthly_payment_units, status FROM debts"
    ).fetchall():
        ntot = _requantize_units(int(r["total_units"]), quantum)
        nrem = _requantize_units(int(r["remaining_units"]), quantum)
        nmon = _requantize_units(int(r["monthly_payment_units"]), quantum)
        nst = "paid" if nrem == 0 else r["status"]
        if (ntot, nrem, nmon, nst) != (
            int(r["total_units"]),
            int(r["remaining_units"]),
            int(r["monthly_payment_units"]),
            r["status"],
        ):
            conn.execute(
                "UPDATE debts SET total_units = ?, remaining_units = ?, monthly_payment_units = ?, status = ? WHERE id = ?",
                (ntot, nrem, nmon, nst, r["id"]),
            )

    for r in conn.execute("SELECT id, amount_units FROM recurring_items").fetchall():
        new_u = _requantize_units(int(r["amount_units"]), quantum, min_positive=quantum)
        if new_u != int(r["amount_units"]):
            conn.execute("UPDATE recurring_items SET amount_units = ? WHERE id = ?", (new_u, r["id"]))

    if not skip_planned_income:
        row = conn.execute("SELECT value FROM settings WHERE key = 'planned_monthly_income_units'").fetchone()
        if row:
            old_inc = int(row["value"])
            new_inc = _requantize_units(old_inc, quantum)
            if new_inc != old_inc:
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'planned_monthly_income_units'",
                    (str(new_inc),),
                )


def _has_subunit_remainders(conn: sqlite3.Connection, decimals: int) -> bool:
    """Return True if any persisted *_units column has non-zero sub-unit remainder for `decimals`."""
    quantum = 10 ** (3 - max(0, min(3, int(decimals))))
    if quantum <= 1:
        return False
    checks = (
        "SELECT 1 FROM accounts WHERE (initial_balance_units % ?) != 0 LIMIT 1",
        "SELECT 1 FROM transactions WHERE (amount_units % ?) != 0 LIMIT 1",
        "SELECT 1 FROM budgets WHERE (limit_units % ?) != 0 LIMIT 1",
        "SELECT 1 FROM goals WHERE (target_units % ?) != 0 OR (current_units % ?) != 0 OR (monthly_contribution_units % ?) != 0 LIMIT 1",
        "SELECT 1 FROM debts WHERE (total_units % ?) != 0 OR (remaining_units % ?) != 0 OR (monthly_payment_units % ?) != 0 LIMIT 1",
        "SELECT 1 FROM recurring_items WHERE (amount_units % ?) != 0 LIMIT 1",
    )
    for sql in checks:
        n_params = sql.count("?")
        if conn.execute(sql, (quantum,) * n_params).fetchone():
            return True
    row = conn.execute("SELECT value FROM settings WHERE key = 'planned_monthly_income_units'").fetchone()
    if row:
        try:
            if int(row["value"]) % quantum != 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def update_settings(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    """Atomically validate and update user ledger settings."""
    if not isinstance(data, dict):
        raise ValueError("Settings payload must be a JSON object")
    requantize = _parse_bool(data["requantize"], "requantize") if "requantize" in data else False

    with get_conn(db_path, immediate=True) as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        raw = {r["key"]: r["value"] for r in rows}
        old_curr = get_currency_info(raw.get("currency"))
        old_code = old_curr["code"]
        old_dec = old_curr["decimals"]
        dec = old_dec
        new_code = old_code
        updates: List[Tuple[str, str]] = []

        if "currency" in data and data["currency"]:
            new_code = validate_currency(data["currency"])
            dec = get_currency_info(new_code)["decimals"]
            updates.append(("currency", new_code))

        if "planned_monthly_income" in data:
            units = amount_to_units(
                data["planned_monthly_income"],
                allow_zero=True,
                decimals=dec,
            )
            updates.append(("planned_monthly_income_units", str(units)))

        if "auto_post_recurring" in data:
            auto_val = "1" if _parse_bool(data["auto_post_recurring"], "auto_post_recurring") else "0"
            updates.append(("auto_post_recurring", auto_val))

        currency_changed = new_code != old_code
        if currency_changed and requantize:
            _requantize_ledger_conn(
                conn,
                dec,
                skip_planned_income=("planned_monthly_income" in data),
            )

        for key, val in updates:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, val),
            )

        drift_warning = (
            currency_changed
            and dec < old_dec
            and not requantize
            and _has_subunit_remainders(conn, dec)
        )
        result = _get_all_settings_conn(conn)
        result["sub_unit_drift_warning"] = drift_warning
        return result


def _compute_account_rows(
    conn: sqlite3.Connection,
    include_inactive: bool = False,
    decimals: Optional[int] = None,
    account_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    dec = decimals if decimals is not None else _conn_currency(conn)["decimals"]
    clauses: List[str] = []
    params: List[Any] = []
    if not include_inactive:
        clauses.append("a.is_active = 1")
    if account_id is not None:
        clauses.append("a.id = ?")
        params.append(account_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"""
        SELECT
            a.id, a.name, a.type, a.initial_balance_units, a.is_active, a.created_at,
            COALESCE(src.total_in, 0) AS total_in,
            COALESCE(src.total_out, 0) AS total_out,
            COALESCE(dst.transfer_in, 0) AS transfer_in,
            COALESCE(src.transfer_out, 0) AS transfer_out
        FROM accounts a
        LEFT JOIN (
            SELECT
                account_id,
                COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount_units ELSE 0 END), 0) AS total_in,
                COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount_units ELSE 0 END), 0) AS total_out,
                COALESCE(SUM(CASE WHEN tx_type = 'transfer' THEN amount_units ELSE 0 END), 0) AS transfer_out
            FROM transactions
            GROUP BY account_id
        ) src ON src.account_id = a.id
        LEFT JOIN (
            SELECT
                to_account_id,
                COALESCE(SUM(amount_units), 0) AS transfer_in
            FROM transactions
            WHERE tx_type = 'transfer' AND to_account_id IS NOT NULL
            GROUP BY to_account_id
        ) dst ON dst.to_account_id = a.id
        {where}
        ORDER BY a.id ASC
        """,
        params,
    ).fetchall()
    result = []
    for r in rows:
        bal = (
            int(r["initial_balance_units"])
            + int(r["total_in"])
            - int(r["total_out"])
            + int(r["transfer_in"])
            - int(r["transfer_out"])
        )
        result.append(
            {
                "id": r["id"],
                "name": r["name"],
                "type": r["type"],
                "initial_balance_units": int(r["initial_balance_units"]),
                "balance_units": bal,
                "balance": units_to_float(bal, decimals=dec),
                "balance_formatted": format_amount(bal, decimals=dec),
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
            }
        )
    return result


def list_accounts(include_inactive: bool = False, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        return _compute_account_rows(conn, include_inactive=include_inactive)


def create_account(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    name = _clean_text(data.get("name"), 100, "Account name", required=True)
    raw_type = data.get("type")
    acc_type = _require_str(raw_type, "Account type").lower() if raw_type not in (None, "") else "bank"
    if acc_type not in VALID_ACCOUNT_TYPES:
        raise ValueError(f"Invalid account type '{acc_type}'")
    now = dt.datetime.now().isoformat(timespec="seconds")
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        initial_units = amount_to_units(
            data.get("initial_balance", 0),
            allow_negative=True,
            allow_zero=True,
            decimals=dec,
        )
        try:
            cur = conn.execute(
                "INSERT INTO accounts (name, type, initial_balance_units, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
                (name, acc_type, initial_units, now),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("An account with this name already exists") from exc
        acc_id = cur.lastrowid
        return _compute_account_rows(conn, include_inactive=True, decimals=dec, account_id=acc_id)[0]


def update_account(account_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        existing = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Account {account_id} not found")
        name = _clean_text(data["name"] if "name" in data else existing["name"], 100, "Account name", required=True)
        raw_type = data["type"] if "type" in data else existing["type"]
        acc_type = _require_str(raw_type, "Account type").lower()
        if acc_type not in VALID_ACCOUNT_TYPES:
            raise ValueError(f"Invalid account type '{acc_type}'")
        is_active = int(_parse_bool(data["is_active"], "is_active")) if "is_active" in data else existing["is_active"]
        if existing["is_active"] and not is_active:
            active_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM accounts WHERE is_active = 1").fetchone()["cnt"]
            if active_cnt <= 1:
                raise ValueError("Cannot deactivate the last active account")
        try:
            conn.execute(
                "UPDATE accounts SET name = ?, type = ?, is_active = ? WHERE id = ?",
                (name, acc_type, is_active, account_id),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("An account with this name already exists") from exc
        return _compute_account_rows(conn, include_inactive=True, decimals=dec, account_id=account_id)[0]


def delete_account(account_id: int, db_path: Optional[str] = None) -> None:
    """Delete an unused account; raise ConflictError if referenced by transactions or recurring items."""
    with get_conn(db_path, immediate=True) as conn:
        existing = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Account {account_id} not found")
        if existing["is_active"]:
            active_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM accounts WHERE is_active = 1").fetchone()["cnt"]
            if active_cnt <= 1:
                raise ValueError("Cannot delete the last active account")
        tx_ref = conn.execute(
            "SELECT 1 FROM transactions WHERE account_id = ? OR to_account_id = ? LIMIT 1",
            (account_id, account_id),
        ).fetchone()
        rec_ref = conn.execute(
            "SELECT 1 FROM recurring_items WHERE account_id = ? LIMIT 1",
            (account_id,),
        ).fetchone()
        if tx_ref or rec_ref:
            raise ConflictError("Account has transactions or recurring items; archive it instead of deleting")
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))


def reconcile_account_balance(account_id: int, target_balance: Any, db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        target_units = amount_to_units(target_balance, allow_negative=True, allow_zero=True, decimals=dec)
        matches = _compute_account_rows(conn, include_inactive=True, decimals=dec, account_id=account_id)
        if not matches:
            raise NotFoundError(f"Account {account_id} not found")
        acc = matches[0]
        delta = target_units - acc["balance_units"]
        new_initial = acc["initial_balance_units"] + delta
        if abs(new_initial) > MAX_AMOUNT_UNITS:
            raise ValueError("Reconciled balance exceeds maximum supported value")
        conn.execute(
            "UPDATE accounts SET initial_balance_units = ? WHERE id = ?",
            (new_initial, account_id),
        )
        return _compute_account_rows(conn, include_inactive=True, decimals=dec, account_id=account_id)[0]


def list_categories(kind: Optional[str] = None, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        if kind in ("expense", "income"):
            rows = conn.execute(
                "SELECT * FROM categories WHERE kind = ? ORDER BY sort_order ASC, id ASC", (kind,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM categories ORDER BY sort_order ASC, id ASC").fetchall()
        return [dict(r) for r in rows]


def create_category(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    name = _clean_text(data.get("name"), 100, "Category name", required=True)
    raw_kind = data.get("kind")
    kind = _require_str(raw_kind, "Category kind").lower() if raw_kind not in (None, "") else "expense"
    if kind not in ("expense", "income"):
        raise ValueError("Category kind must be 'expense' or 'income'")
    color = _validate_hex_color(data.get("color"), "#10b981")
    icon = _clean_text(data.get("icon") or "•", 12, "Icon") or "•"
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        max_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) AS m FROM categories").fetchone()["m"]
        try:
            cur = conn.execute(
                "INSERT INTO categories (name, kind, color, icon, sort_order) VALUES (?, ?, ?, ?, ?)",
                (name, kind, color, icon, max_order + 1),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("A category with this name already exists") from exc
        cid = cur.lastrowid
        if kind == "expense":
            limit_units = amount_to_units(data.get("default_limit", 0), allow_zero=True, decimals=dec)
            conn.execute(
                "INSERT OR IGNORE INTO budgets (month, category_id, limit_units) VALUES ('default', ?, ?)",
                (cid, limit_units),
            )
        return dict(conn.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone())


def update_category(cat_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        existing = conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Category {cat_id} not found")
        name = _clean_text(data["name"] if "name" in data else existing["name"], 100, "Category name", required=True)
        raw_kind = data["kind"] if "kind" in data and data["kind"] is not None else existing["kind"]
        kind = str(raw_kind).strip().lower()
        if kind not in ("expense", "income"):
            raise ValueError("Category kind must be 'expense' or 'income'")
        if kind != existing["kind"]:
            tx_ref = conn.execute("SELECT 1 FROM transactions WHERE category_id = ? LIMIT 1", (cat_id,)).fetchone()
            rec_ref = conn.execute("SELECT 1 FROM recurring_items WHERE category_id = ? LIMIT 1", (cat_id,)).fetchone()
            if tx_ref or rec_ref:
                raise ValueError("Cannot change category kind while transactions or recurring items use it")
        color = _validate_hex_color(data["color"] if "color" in data else existing["color"], existing["color"])
        icon_raw = data["icon"] if "icon" in data else existing["icon"]
        icon = _clean_text(icon_raw or "•", 12, "Icon") or "•"
        if "sort_order" in data and data["sort_order"] is not None:
            if isinstance(data["sort_order"], bool) or isinstance(data["sort_order"], float):
                raise ValueError("Invalid sort_order")
            try:
                sort_order = int(data["sort_order"])
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid sort_order") from exc
        else:
            sort_order = int(existing["sort_order"])
        try:
            conn.execute(
                "UPDATE categories SET name = ?, kind = ?, color = ?, icon = ?, sort_order = ? WHERE id = ?",
                (name, kind, color, icon, sort_order, cat_id),
            )
        except sqlite3.IntegrityError as exc:
            raise ConflictError("A category with this name already exists") from exc
        if kind == "expense":
            conn.execute(
                "INSERT OR IGNORE INTO budgets (month, category_id, limit_units) VALUES ('default', ?, 0)",
                (cat_id,),
            )
        else:
            conn.execute("DELETE FROM budgets WHERE category_id = ?", (cat_id,))
        return dict(conn.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone())


def delete_category(cat_id: int, db_path: Optional[str] = None) -> None:
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
        if cur.rowcount == 0:
            raise NotFoundError(f"Category {cat_id} not found")


def suggest_category(description: str, tx_type: str = "expense", db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Suggest a matching category by keyword match against `category_rules`."""
    if not (description or "").strip():
        return None
    with get_conn(db_path) as conn:
        return suggest_category_conn(conn, description, tx_type)


def list_rules(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT r.id, r.keyword, r.category_id, c.name AS category_name, c.kind, c.icon
            FROM category_rules r
            JOIN categories c ON c.id = r.category_id
            ORDER BY c.sort_order ASC, r.keyword ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def create_rule(keyword: str, category_id: int, db_path: Optional[str] = None) -> Dict[str, Any]:
    kw = _clean_text(keyword, 80, "Keyword", required=True).lower()
    cid = _parse_int_id(category_id, "category_id")
    with get_conn(db_path, immediate=True) as conn:
        cat = conn.execute("SELECT id, name, kind, icon FROM categories WHERE id = ?", (cid,)).fetchone()
        if not cat:
            raise ValueError("Selected category does not exist")
        conn.execute(
            "INSERT INTO category_rules (keyword, category_id) VALUES (?, ?) ON CONFLICT(keyword) DO UPDATE SET category_id = excluded.category_id",
            (kw, cid),
        )
        row = conn.execute(
            """
            SELECT r.id, r.keyword, r.category_id, c.name AS category_name, c.kind, c.icon
            FROM category_rules r
            JOIN categories c ON c.id = r.category_id
            WHERE r.keyword = ?
            """,
            (kw,),
        ).fetchone()
        return dict(row)


def delete_rule(rule_id: int, db_path: Optional[str] = None) -> None:
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM category_rules WHERE id = ?", (rule_id,))
        if cur.rowcount == 0:
            raise NotFoundError(f"Rule {rule_id} not found")


def _format_tx_row(r: sqlite3.Row, decimals: int = 2) -> Dict[str, Any]:
    amt = int(r["amount_units"])
    return {
        "id": r["id"],
        "tx_type": r["tx_type"],
        "amount_units": amt,
        "amount": units_to_float(amt, decimals=decimals),
        "amount_formatted": format_amount(amt, decimals=decimals),
        "tx_date": r["tx_date"],
        "category_id": r["category_id"],
        "category_name": r["category_name"] or ("Transfer" if r["tx_type"] == "transfer" else "Uncategorized"),
        "category_color": r["category_color"] or "#64748b",
        "category_icon": r["category_icon"] or ("⇄" if r["tx_type"] == "transfer" else "•"),
        "account_id": r["account_id"],
        "account_name": r["account_name"],
        "to_account_id": r["to_account_id"],
        "to_account_name": r["to_account_name"],
        "description": r["description"],
        "recurring_id": r["recurring_id"],
        "created_at": r["created_at"],
    }


def _list_transactions_conn(
    conn: sqlite3.Connection,
    *,
    month: Optional[str] = None,
    category_id: Optional[int] = None,
    account_id: Optional[int] = None,
    tx_type: Optional[str] = None,
    query: Optional[str] = None,
    limit: Optional[int] = 500,
    decimals: Optional[int] = None,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if month:
        validate_month(month)
        m_start, m_end = _month_bounds(month)
        clauses.append("t.tx_date >= ? AND t.tx_date < ?")
        params.extend([m_start, m_end])
    if category_id is not None:
        clauses.append("t.category_id = ?")
        params.append(_parse_int_id(category_id, "category_id"))
    if account_id is not None:
        aid = _parse_int_id(account_id, "account_id")
        clauses.append("(t.account_id = ? OR t.to_account_id = ?)")
        params.extend([aid, aid])
    if tx_type in ("expense", "income", "transfer"):
        clauses.append("t.tx_type = ?")
        params.append(tx_type)
    if query and query.strip():
        escaped = (
            query.strip()
            .lower()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        q = f"%{escaped}%"
        clauses.append(
            "(LOWER(t.description) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(c.name, '')) LIKE ? ESCAPE '\\' "
            "OR LOWER(a.name) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(ta.name, '')) LIKE ? ESCAPE '\\')"
        )
        params.extend([q, q, q, q])

    limit_sql = ""
    if limit is not None:
        if isinstance(limit, bool):
            raise ValueError("Invalid limit")
        try:
            safe_limit = max(1, min(10_000, int(limit)))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid limit") from exc
        limit_sql = "LIMIT ?"
        params.append(safe_limit)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    dec = decimals if decimals is not None else _conn_currency(conn)["decimals"]
    rows = conn.execute(
        f"""
        {_TX_SELECT_SQL}
        {where_sql}
        ORDER BY t.tx_date DESC, t.id DESC
        {limit_sql}
        """,
        params,
    ).fetchall()
    return [_format_tx_row(r, decimals=dec) for r in rows]


def list_transactions(
    month: Optional[str] = None,
    category_id: Optional[int] = None,
    account_id: Optional[int] = None,
    tx_type: Optional[str] = None,
    query: Optional[str] = None,
    limit: Optional[int] = 500,
    db_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        return _list_transactions_conn(
            conn,
            month=month,
            category_id=category_id,
            account_id=account_id,
            tx_type=tx_type,
            query=query,
            limit=limit,
        )


def _validate_tx_payload(
    conn: sqlite3.Connection,
    data: Dict[str, Any],
    decimals: int,
    *,
    preserved_amount_units: Optional[int] = None,
    preserve_existing_category: bool = False,
    existing_category_id: Optional[int] = None,
    existing_account_id: Optional[int] = None,
    existing_to_account_id: Optional[int] = None,
    auto_categorize: bool = True,
) -> Tuple[str, int, str, Optional[int], int, Optional[int], str]:
    raw_tx_type = data.get("tx_type")
    tx_type = _require_str(raw_tx_type, "tx_type").lower() if raw_tx_type not in (None, "") else "expense"
    if tx_type not in ("expense", "income", "transfer"):
        raise ValueError("tx_type must be 'expense', 'income', or 'transfer'")
    if preserved_amount_units is not None:
        amount_units = preserved_amount_units
    else:
        amount_units = amount_to_units(data.get("amount"), allow_negative=False, allow_zero=False, decimals=decimals)
    tx_date = validate_date(data.get("tx_date"))
    account_id = _parse_int_id(data.get("account_id"), "account_id")
    acc_row = conn.execute("SELECT id, is_active FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if not acc_row:
        raise ValueError("Invalid account_id")
    if not acc_row["is_active"] and account_id != existing_account_id:
        raise ValueError("Selected account is archived and cannot be used for transactions")

    description = _clean_text(data.get("description"), 500, "Description")
    to_account_id: Optional[int] = None
    category_id: Optional[int] = None

    if tx_type == "transfer":
        raw_to = data.get("to_account_id")
        if raw_to is None or raw_to == 0 or (isinstance(raw_to, str) and not raw_to.strip()):
            raise ValueError("Destination account is required for transfers")
        to_account_id = _parse_int_id(raw_to, "to_account_id")
        if to_account_id == account_id:
            raise ValueError("Source and destination accounts must be different")
        to_row = conn.execute("SELECT id, is_active FROM accounts WHERE id = ?", (to_account_id,)).fetchone()
        if not to_row:
            raise ValueError("Invalid destination account")
        if not to_row["is_active"] and to_account_id != existing_to_account_id:
            raise ValueError("Destination account is archived and cannot be used for transactions")
    else:
        if preserve_existing_category:
            category_id = existing_category_id
        else:
            raw_cid = data.get("category_id")
            if raw_cid is not None and str(raw_cid).strip() != "":
                cid = _parse_int_id(raw_cid, "category_id")
                cat = conn.execute("SELECT id, kind FROM categories WHERE id = ?", (cid,)).fetchone()
                if not cat:
                    raise ValueError("Invalid category_id")
                if cat["kind"] != tx_type:
                    raise ValueError(f"Category kind does not match transaction type '{tx_type}'")
                category_id = cid
            elif auto_categorize:
                matched = suggest_category_conn(conn, description, tx_type)
                if matched:
                    category_id = matched["category_id"]
                else:
                    fallback_name = "Other expenses" if tx_type == "expense" else "Other Income"
                    fb = conn.execute("SELECT id FROM categories WHERE name = ?", (fallback_name,)).fetchone()
                    if fb:
                        category_id = fb["id"]
    return tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description


def suggest_category_conn(conn: sqlite3.Connection, description: str, tx_type: str = "expense") -> Optional[Dict[str, Any]]:
    text = (description or "").strip().lower()
    if not text:
        return None
    rows = conn.execute(
        """
        SELECT r.keyword, c.id AS category_id, c.name AS category_name, c.color, c.icon
        FROM category_rules r
        JOIN categories c ON c.id = r.category_id
        WHERE c.kind = ?
        ORDER BY LENGTH(r.keyword) DESC
        """,
        (tx_type if tx_type in ("expense", "income") else "expense",),
    ).fetchall()
    for r in rows:
        if r["keyword"].lower() in text:
            return {
                "category_id": r["category_id"],
                "category_name": r["category_name"],
                "matched_keyword": r["keyword"],
                "color": r["color"],
                "icon": r["icon"],
            }
    return None


def _recalc_recurring_last_applied(conn: sqlite3.Connection, recurring_id: Optional[int]) -> None:
    """Recompute `last_applied_month` for a recurring item from its remaining transactions."""
    if recurring_id is None:
        return
    conn.execute(
        """
        UPDATE recurring_items
        SET last_applied_month = COALESCE(
            (SELECT MAX(substr(tx_date, 1, 7)) FROM transactions WHERE recurring_id = ?),
            ''
        )
        WHERE id = ?
        """,
        (recurring_id, recurring_id),
    )


def create_transaction(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    now = dt.datetime.now().isoformat(timespec="seconds")
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description = _validate_tx_payload(
            conn, data, dec
        )
        cur = conn.execute(
            """
            INSERT INTO transactions
                (tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description, now),
        )
        tx_id = cur.lastrowid
        row = conn.execute(f"{_TX_SELECT_SQL} WHERE t.id = ?", (tx_id,)).fetchone()
        return _format_tx_row(row, decimals=dec)


def update_transaction(tx_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        existing = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Transaction {tx_id} not found")
        if "tx_date" in data and (
            data["tx_date"] in (None, "")
            or (isinstance(data["tx_date"], str) and not data["tx_date"].strip())
        ):
            raise ValueError("Transaction date cannot be empty")
        new_tx_type = data["tx_type"] if "tx_type" in data else existing["tx_type"]
        tx_type_norm = _require_str(new_tx_type, "tx_type").lower() if new_tx_type not in (None, "") else "expense"
        if "tx_type" in data and data["tx_type"] in (None, ""):
            raise ValueError("tx_type must be 'expense', 'income', or 'transfer'")
        preserved_amount = int(existing["amount_units"]) if "amount" not in data else None
        preserve_cat = ("category_id" not in data) and (tx_type_norm == existing["tx_type"])
        auto_cat = ("category_id" not in data) and (tx_type_norm != existing["tx_type"])
        merged: Dict[str, Any] = {
            "tx_type": new_tx_type,
            "tx_date": data.get("tx_date", existing["tx_date"]),
            "account_id": data.get("account_id", existing["account_id"]),
            "to_account_id": data.get("to_account_id", existing["to_account_id"]),
            "description": data.get("description", existing["description"]),
        }
        if "amount" in data:
            merged["amount"] = data["amount"]
        if "category_id" in data:
            merged["category_id"] = data["category_id"]
        tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description = _validate_tx_payload(
            conn,
            merged,
            dec,
            preserved_amount_units=preserved_amount,
            preserve_existing_category=preserve_cat,
            existing_category_id=existing["category_id"],
            existing_account_id=existing["account_id"],
            existing_to_account_id=existing["to_account_id"],
            auto_categorize=auto_cat,
        )
        old_recurring_id = existing["recurring_id"]
        detached_recurring = old_recurring_id is not None and tx_type != existing["tx_type"]
        new_recurring_id = None if detached_recurring else old_recurring_id
        try:
            conn.execute(
                """
                UPDATE transactions
                SET tx_type = ?, amount_units = ?, tx_date = ?, category_id = ?, account_id = ?, to_account_id = ?, description = ?, recurring_id = ?
                WHERE id = ?
                """,
                (tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description, new_recurring_id, tx_id),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("A recurring transaction already exists for this item in the target month") from exc
        if old_recurring_id is not None and (detached_recurring or tx_date[:7] != existing["tx_date"][:7]):
            _recalc_recurring_last_applied(conn, old_recurring_id)
        row = conn.execute(f"{_TX_SELECT_SQL} WHERE t.id = ?", (tx_id,)).fetchone()
        return _format_tx_row(row, decimals=dec)


def delete_transaction(tx_id: int, db_path: Optional[str] = None) -> None:
    with get_conn(db_path, immediate=True) as conn:
        existing = conn.execute("SELECT recurring_id FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Transaction {tx_id} not found")
        recurring_id = existing["recurring_id"]
        conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
        _recalc_recurring_last_applied(conn, recurring_id)


def _compute_budgets_conn(conn: sqlite3.Connection, month: str) -> Dict[str, Any]:
    curr = _conn_currency(conn)
    dec = curr["decimals"]
    is_default_view = month == "default"
    planned_row = conn.execute(
        "SELECT value FROM settings WHERE key = 'planned_monthly_income_units'"
    ).fetchone()
    planned_income_units = int(planned_row["value"]) if planned_row else 0

    cats = conn.execute(
        "SELECT id, name, color, icon, sort_order FROM categories WHERE kind = 'expense' ORDER BY sort_order ASC, id ASC"
    ).fetchall()

    default_rows = conn.execute("SELECT category_id, limit_units FROM budgets WHERE month = 'default'").fetchall()
    default_map = {r["category_id"]: int(r["limit_units"]) for r in default_rows}

    if is_default_view:
        override_map: Dict[int, int] = {}
        spent_map: Dict[int, int] = {}
        uncategorized_spent = 0
    else:
        override_rows = conn.execute("SELECT category_id, limit_units FROM budgets WHERE month = ?", (month,)).fetchall()
        override_map = {r["category_id"]: int(r["limit_units"]) for r in override_rows}

        m_start, m_end = _month_bounds(month)
        spent_rows = conn.execute(
            """
            SELECT category_id, COALESCE(SUM(amount_units), 0) AS spent_units
            FROM transactions
            WHERE tx_type = 'expense' AND tx_date >= ? AND tx_date < ?
            GROUP BY category_id
            """,
            (m_start, m_end),
        ).fetchall()
        expense_cat_ids = {c["id"] for c in cats}
        spent_map = {}
        uncategorized_spent = 0
        for r in spent_rows:
            cid = r["category_id"]
            amt = int(r["spent_units"])
            if cid is not None and cid in expense_cat_ids:
                spent_map[cid] = spent_map.get(cid, 0) + amt
            else:
                uncategorized_spent += amt

    items: List[Dict[str, Any]] = []
    total_planned_units = 0
    total_spent_units = 0
    warnings: List[Dict[str, Any]] = []

    for c in cats:
        cid = c["id"]
        is_override = cid in override_map
        limit_units = override_map[cid] if is_override else default_map.get(cid, 0)
        spent_units = spent_map.get(cid, 0)
        remaining_units = limit_units - spent_units
        if limit_units > 0:
            utilization_pct = round((spent_units / limit_units) * 100.0, 1)
            if spent_units > limit_units:
                status = "exceeded"
            elif utilization_pct >= 80.0:
                status = "warning"
            else:
                status = "ok"
        else:
            utilization_pct = 0.0
            status = "unbudgeted" if spent_units > 0 else "none"

        item = {
            "category_id": cid,
            "category_name": c["name"],
            "color": c["color"],
            "icon": c["icon"],
            "limit_units": limit_units,
            "limit": units_to_float(limit_units, decimals=dec),
            "limit_formatted": format_amount(limit_units, decimals=dec),
            "spent_units": spent_units,
            "spent": units_to_float(spent_units, decimals=dec),
            "spent_formatted": format_amount(spent_units, decimals=dec),
            "remaining_units": remaining_units,
            "remaining": units_to_float(remaining_units, decimals=dec),
            "remaining_formatted": format_amount(remaining_units, decimals=dec),
            "utilization_pct": utilization_pct,
            "status": status,
            "is_month_override": is_override,
        }
        items.append(item)
        total_planned_units += limit_units
        total_spent_units += spent_units
        if status in ("warning", "exceeded"):
            warnings.append(item)

    if uncategorized_spent > 0:
        items.append(
            {
                "category_id": None,
                "category_name": "Uncategorized",
                "color": "#6b7280",
                "icon": "•",
                "limit_units": 0,
                "limit": 0.0,
                "limit_formatted": format_amount(0, decimals=dec),
                "spent_units": uncategorized_spent,
                "spent": units_to_float(uncategorized_spent, decimals=dec),
                "spent_formatted": format_amount(uncategorized_spent, decimals=dec),
                "remaining_units": -uncategorized_spent,
                "remaining": units_to_float(-uncategorized_spent, decimals=dec),
                "remaining_formatted": format_amount(-uncategorized_spent, decimals=dec),
                "utilization_pct": 0.0,
                "status": "unbudgeted",
                "is_month_override": False,
            }
        )
        total_spent_units += uncategorized_spent

    realistic_savings_units = planned_income_units - total_planned_units
    savings_capacity_pct = (
        round((realistic_savings_units / planned_income_units) * 100.0, 1)
        if planned_income_units > 0
        else 0.0
    )

    recurring_exp_units = int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_units), 0) AS s FROM recurring_items WHERE is_active = 1 AND tx_type = 'expense'"
        ).fetchone()["s"]
    )

    return {
        "month": month,
        "month_label": "Default Template" if is_default_view else month_label(month),
        "currency": curr["code"],
        "currency_symbol": curr["symbol"],
        "currency_decimals": dec,
        "planned_monthly_income_units": planned_income_units,
        "planned_monthly_income": units_to_float(planned_income_units, decimals=dec),
        "planned_monthly_income_formatted": format_amount(planned_income_units, decimals=dec),
        "confirmed_recurring_expenses_units": recurring_exp_units,
        "confirmed_recurring_expenses_formatted": format_amount(recurring_exp_units, decimals=dec),
        "total_planned_units": total_planned_units,
        "total_planned": units_to_float(total_planned_units, decimals=dec),
        "total_planned_formatted": format_amount(total_planned_units, decimals=dec),
        "total_spent_units": total_spent_units,
        "total_spent": units_to_float(total_spent_units, decimals=dec),
        "total_spent_formatted": format_amount(total_spent_units, decimals=dec),
        "total_remaining_units": total_planned_units - total_spent_units,
        "total_remaining_formatted": format_amount(total_planned_units - total_spent_units, decimals=dec),
        "overall_utilization_pct": round((total_spent_units / total_planned_units) * 100.0, 1) if total_planned_units > 0 else 0.0,
        "realistic_savings_units": realistic_savings_units,
        "realistic_savings": units_to_float(realistic_savings_units, decimals=dec),
        "realistic_savings_formatted": format_amount(realistic_savings_units, decimals=dec),
        "savings_capacity_pct": savings_capacity_pct,
        "items": items,
        "warnings": warnings,
    }


def get_budgets(month: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    m = validate_month(month, allow_default=True)
    with get_conn(db_path) as conn:
        return _compute_budgets_conn(conn, m)


def update_budgets(month: str, entries: List[Dict[str, Any]], db_path: Optional[str] = None) -> Dict[str, Any]:
    target_month = validate_month(month, allow_default=True)
    if not isinstance(entries, list) or not entries:
        raise ValueError("Budget entries list is required")
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        for entry in entries:
            if not isinstance(entry, dict) or "category_id" not in entry or "limit" not in entry:
                raise ValueError("Each budget entry must include 'category_id' and 'limit'")
            cid = _parse_int_id(entry["category_id"], "category_id")
            limit_units = amount_to_units(entry["limit"], allow_negative=False, allow_zero=True, decimals=dec)
            if not conn.execute("SELECT id FROM categories WHERE id = ? AND kind = 'expense'", (cid,)).fetchone():
                raise ValueError(f"Invalid expense category_id: {cid}")
            conn.execute(
                """
                INSERT INTO budgets (month, category_id, limit_units)
                VALUES (?, ?, ?)
                ON CONFLICT(month, category_id) DO UPDATE SET limit_units = excluded.limit_units
                """,
                (target_month, cid, limit_units),
            )
        return _compute_budgets_conn(conn, target_month)


def reset_month_budgets(month: Optional[str], db_path: Optional[str] = None) -> Dict[str, Any]:
    """Delete month-specific budget overrides so the month falls back to default limits."""
    target_month = validate_month(month, allow_default=True)
    if target_month == "default":
        raise ValueError("Cannot reset 'default' budget template")
    with get_conn(db_path, immediate=True) as conn:
        conn.execute("DELETE FROM budgets WHERE month = ?", (target_month,))
        return _compute_budgets_conn(conn, target_month)


def _sync_budgets_from_recurring_conn(conn: sqlite3.Connection) -> Dict[str, Any]:
    cats = conn.execute("SELECT id FROM categories WHERE kind = 'expense'").fetchall()
    sums = conn.execute(
        """
        SELECT category_id, COALESCE(SUM(amount_units), 0) AS total_units
        FROM recurring_items
        WHERE is_active = 1 AND tx_type = 'expense' AND category_id IS NOT NULL
        GROUP BY category_id
        """
    ).fetchall()
    sum_map = {int(r["category_id"]): int(r["total_units"]) for r in sums}
    for c in cats:
        cid = int(c["id"])
        conn.execute(
            """
            INSERT INTO budgets (month, category_id, limit_units)
            VALUES ('default', ?, ?)
            ON CONFLICT(month, category_id) DO UPDATE SET limit_units = excluded.limit_units
            """,
            (cid, sum_map.get(cid, 0)),
        )
    return _compute_budgets_conn(conn, current_month_str())


def sync_budgets_from_recurring(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Set default monthly budget limits to match the sum of active fixed recurring expenses."""
    with get_conn(db_path, immediate=True) as conn:
        return _sync_budgets_from_recurring_conn(conn)


def _format_goal_row(r: sqlite3.Row, ref_month: str, decimals: int = 2) -> Dict[str, Any]:
    target = int(r["target_units"])
    current = int(r["current_units"])
    monthly = int(r["monthly_contribution_units"])
    remaining = max(0, target - current)
    pct = min(100.0, round((current / target) * 100.0, 1)) if target > 0 else 100.0
    if remaining == 0:
        months_left: Optional[int] = 0
        est_month = ref_month
        est_label = "Completed"
    elif monthly > 0:
        months_left = math.ceil(remaining / monthly)
        year_s, mon_s = ref_month.split("-")
        projected_year = (int(year_s) * 12 + (int(mon_s) - 1) + months_left) // 12
        if months_left > 12000 or projected_year > 9999:
            est_month = ""
            est_label = f"> 1000 yr ({months_left:,} mo)"
        else:
            est_month = shift_month(ref_month, months_left)
            est_label = f"{month_label(est_month)} ({months_left} mo)"
    else:
        months_left = None
        est_month = ""
        est_label = "Set monthly contribution"
    return {
        "id": r["id"],
        "name": r["name"],
        "category": r["category"],
        "target_units": target,
        "target": units_to_float(target, decimals=decimals),
        "target_formatted": format_amount(target, decimals=decimals),
        "current_units": current,
        "current": units_to_float(current, decimals=decimals),
        "current_formatted": format_amount(current, decimals=decimals),
        "remaining_units": remaining,
        "remaining": units_to_float(remaining, decimals=decimals),
        "remaining_formatted": format_amount(remaining, decimals=decimals),
        "monthly_contribution_units": monthly,
        "monthly_contribution": units_to_float(monthly, decimals=decimals),
        "monthly_contribution_formatted": format_amount(monthly, decimals=decimals),
        "progress_pct": pct,
        "months_remaining": months_left,
        "estimated_completion_month": est_month,
        "estimated_completion_label": est_label,
        "deadline": r["deadline"],
        "notes": r["notes"],
        "created_at": r["created_at"],
    }


def list_goals(ref_month: Optional[str] = None, db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    m = validate_month(ref_month)
    with get_conn(db_path) as conn:
        dec = _conn_currency(conn)["decimals"]
        rows = conn.execute("SELECT * FROM goals ORDER BY id ASC").fetchall()
        return [_format_goal_row(r, m, decimals=dec) for r in rows]


def create_goal(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    name = _clean_text(data.get("name"), 100, "Goal name", required=True)
    category = _clean_text(data.get("category") or "Savings", 60, "Category") or "Savings"
    deadline = _validate_goal_deadline(data.get("deadline"))
    notes = _clean_text(data.get("notes"), 500, "Notes")
    now = dt.datetime.now().isoformat(timespec="seconds")
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        target_units = amount_to_units(data.get("target"), allow_negative=False, allow_zero=False, decimals=dec)
        current_units = amount_to_units(data.get("current", 0), allow_negative=False, allow_zero=True, decimals=dec)
        monthly_units = amount_to_units(data.get("monthly_contribution", 0), allow_negative=False, allow_zero=True, decimals=dec)
        cur = conn.execute(
            """
            INSERT INTO goals (name, category, target_units, current_units, monthly_contribution_units, deadline, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, category, target_units, current_units, monthly_units, deadline, notes, now),
        )
        row = conn.execute("SELECT * FROM goals WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _format_goal_row(row, current_month_str(), decimals=dec)


def update_goal(goal_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        existing = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Goal {goal_id} not found")
        name = _clean_text(data["name"] if "name" in data else existing["name"], 100, "Goal name", required=True)
        category = _clean_text(data["category"] if "category" in data else existing["category"], 60, "Category") or "Savings"
        target_units = amount_to_units(data["target"], allow_zero=False, decimals=dec) if "target" in data else existing["target_units"]
        current_units = amount_to_units(data["current"], allow_zero=True, decimals=dec) if "current" in data else existing["current_units"]
        monthly_units = (
            amount_to_units(data["monthly_contribution"], allow_zero=True, decimals=dec)
            if "monthly_contribution" in data
            else existing["monthly_contribution_units"]
        )
        deadline = _validate_goal_deadline(data["deadline"] if "deadline" in data else existing["deadline"])
        notes = _clean_text(data["notes"] if "notes" in data else existing["notes"], 500, "Notes")
        conn.execute(
            """
            UPDATE goals
            SET name = ?, category = ?, target_units = ?, current_units = ?, monthly_contribution_units = ?, deadline = ?, notes = ?
            WHERE id = ?
            """,
            (name, category, target_units, current_units, monthly_units, deadline, notes, goal_id),
        )
        row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        return _format_goal_row(row, current_month_str(), decimals=dec)


def contribute_goal(goal_id: int, amount: Any, db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        delta_units = amount_to_units(amount, allow_negative=True, allow_zero=False, decimals=dec)
        existing = conn.execute("SELECT current_units FROM goals WHERE id = ?", (goal_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Goal {goal_id} not found")
        new_current = max(0, int(existing["current_units"]) + delta_units)
        if new_current > MAX_AMOUNT_UNITS:
            raise ValueError("Goal amount exceeds maximum supported value")
        conn.execute(
            "UPDATE goals SET current_units = ? WHERE id = ?",
            (new_current, goal_id),
        )
        row = conn.execute("SELECT * FROM goals WHERE id = ?", (goal_id,)).fetchone()
        return _format_goal_row(row, current_month_str(), decimals=dec)


def delete_goal(goal_id: int, db_path: Optional[str] = None) -> None:
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM goals WHERE id = ?", (goal_id,))
        if cur.rowcount == 0:
            raise NotFoundError(f"Goal {goal_id} not found")


def _format_debt_row(r: sqlite3.Row, decimals: int = 2) -> Dict[str, Any]:
    total = int(r["total_units"])
    remaining = int(r["remaining_units"])
    monthly = int(r["monthly_payment_units"])
    paid = max(0, total - remaining)
    if total > 0:
        pct = round((paid / total) * 100.0, 1)
    else:
        pct = 0.0 if remaining > 0 else 100.0
    return {
        "id": r["id"],
        "name": r["name"],
        "total_units": total,
        "total": units_to_float(total, decimals=decimals),
        "total_formatted": format_amount(total, decimals=decimals),
        "remaining_units": remaining,
        "remaining": units_to_float(remaining, decimals=decimals),
        "remaining_formatted": format_amount(remaining, decimals=decimals),
        "monthly_payment_units": monthly,
        "monthly_payment": units_to_float(monthly, decimals=decimals),
        "monthly_payment_formatted": format_amount(monthly, decimals=decimals),
        "status": r["status"],
        "paid_pct": pct,
        "notes": r["notes"],
        "created_at": r["created_at"],
    }


def list_debts(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        dec = _conn_currency(conn)["decimals"]
        rows = conn.execute("SELECT * FROM debts ORDER BY id ASC").fetchall()
        return [_format_debt_row(r, decimals=dec) for r in rows]


def create_debt(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    name = _clean_text(data.get("name"), 100, "Debt name", required=True)
    raw_status = data.get("status")
    status = _require_str(raw_status, "Debt status").lower() if raw_status not in (None, "") else "active"
    if status not in ("active", "deferred", "paid"):
        raise ValueError(f"Invalid debt status '{status}'; expected 'active', 'deferred', or 'paid'")
    notes = _clean_text(data.get("notes"), 500, "Notes")
    now = dt.datetime.now().isoformat(timespec="seconds")
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        total_units = amount_to_units(data.get("total"), allow_zero=True, decimals=dec)
        raw_remaining = data.get("remaining")
        if raw_remaining is None or raw_remaining == "":
            raw_remaining = data.get("total")
        remaining_units = amount_to_units(raw_remaining, allow_zero=True, decimals=dec)
        monthly_units = amount_to_units(data.get("monthly_payment", 0), allow_zero=True, decimals=dec)
        if remaining_units == 0:
            status = "paid"
        elif status == "paid":
            raise ValueError("Paid debt cannot have remaining balance > 0")
        cur = conn.execute(
            """
            INSERT INTO debts (name, total_units, remaining_units, monthly_payment_units, status, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (name, total_units, remaining_units, monthly_units, status, notes, now),
        )
        row = conn.execute("SELECT * FROM debts WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _format_debt_row(row, decimals=dec)


def update_debt(debt_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        existing = conn.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Debt {debt_id} not found")
        name = _clean_text(data["name"] if "name" in data else existing["name"], 100, "Debt name", required=True)
        total_units = amount_to_units(data["total"], allow_zero=True, decimals=dec) if "total" in data else existing["total_units"]
        remaining_units = amount_to_units(data["remaining"], allow_zero=True, decimals=dec) if "remaining" in data else existing["remaining_units"]
        monthly_units = amount_to_units(data["monthly_payment"], allow_zero=True, decimals=dec) if "monthly_payment" in data else existing["monthly_payment_units"]
        raw_status = data["status"] if "status" in data else existing["status"]
        status = _require_str(raw_status, "Debt status").lower()
        if status not in ("active", "deferred", "paid"):
            raise ValueError(f"Invalid debt status '{status}'; expected 'active', 'deferred', or 'paid'")
        if remaining_units == 0:
            status = "paid"
        elif status == "paid":
            raise ValueError("Paid debt cannot have remaining balance > 0")
        notes = _clean_text(data["notes"] if "notes" in data else existing["notes"], 500, "Notes")
        conn.execute(
            """
            UPDATE debts
            SET name = ?, total_units = ?, remaining_units = ?, monthly_payment_units = ?, status = ?, notes = ?
            WHERE id = ?
            """,
            (name, total_units, remaining_units, monthly_units, status, notes, debt_id),
        )
        row = conn.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
        return _format_debt_row(row, decimals=dec)


def pay_debt(debt_id: int, amount: Any, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Record a positive payment against a debt, auto-marking it 'paid' at 0 remaining."""
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        pay_units = amount_to_units(amount, allow_negative=False, allow_zero=False, decimals=dec)
        existing = conn.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Debt {debt_id} not found")
        new_remaining = max(0, int(existing["remaining_units"]) - pay_units)
        new_status = "paid" if new_remaining == 0 else existing["status"]
        conn.execute(
            "UPDATE debts SET remaining_units = ?, status = ? WHERE id = ?",
            (new_remaining, new_status, debt_id),
        )
        row = conn.execute("SELECT * FROM debts WHERE id = ?", (debt_id,)).fetchone()
        return _format_debt_row(row, decimals=dec)


def delete_debt(debt_id: int, db_path: Optional[str] = None) -> None:
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM debts WHERE id = ?", (debt_id,))
        if cur.rowcount == 0:
            raise NotFoundError(f"Debt {debt_id} not found")


def _format_recurring_row(r: sqlite3.Row, decimals: int = 2) -> Dict[str, Any]:
    amt = int(r["amount_units"])
    day = int(r["day_of_month"])
    start_date = r["start_date"] if "start_date" in r.keys() else ""
    is_active = bool(r["is_active"])
    return {
        "id": r["id"],
        "name": r["name"],
        "tx_type": r["tx_type"],
        "amount_units": amt,
        "amount": units_to_float(amt, decimals=decimals),
        "amount_formatted": format_amount(amt, decimals=decimals),
        "category_id": r["category_id"],
        "category_name": r["category_name"] or "Uncategorized",
        "category_icon": r["category_icon"] or "•",
        "account_id": r["account_id"],
        "account_name": r["account_name"],
        "day_of_month": day,
        "start_date": start_date,
        "next_charge_date": _compute_next_charge_date(day, start_date, is_active),
        "is_active": is_active,
        "last_applied_month": r["last_applied_month"],
        "notes": r["notes"],
    }


def list_recurring(db_path: Optional[str] = None) -> List[Dict[str, Any]]:
    with get_conn(db_path) as conn:
        dec = _conn_currency(conn)["decimals"]
        rows = conn.execute(
            f"""
            {_RECURRING_SELECT_SQL}
            ORDER BY r.tx_type DESC, r.day_of_month ASC, r.id ASC
            """
        ).fetchall()
        return [_format_recurring_row(r, decimals=dec) for r in rows]


def _validate_recurring_category(conn: sqlite3.Connection, raw_cid: Any, tx_type: str) -> Optional[int]:
    if raw_cid is None or str(raw_cid).strip() == "":
        return None
    cid = _parse_int_id(raw_cid, "category_id")
    cat = conn.execute("SELECT id, kind FROM categories WHERE id = ?", (cid,)).fetchone()
    if not cat:
        raise ValueError("Invalid category_id")
    if cat["kind"] != tx_type:
        raise ValueError(f"Category kind does not match recurring type '{tx_type}'")
    return cid


def create_recurring(data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    name = _clean_text(data.get("name"), 100, "Recurring item name", required=True)
    raw_tx_type = data.get("tx_type")
    tx_type = _require_str(raw_tx_type, "tx_type").lower() if raw_tx_type not in (None, "") else "expense"
    if tx_type not in ("expense", "income"):
        raise ValueError("tx_type must be 'expense' or 'income'")
    account_id = _parse_int_id(data.get("account_id"), "account_id")
    day_of_month = _parse_day_of_month(data.get("day_of_month", 1), default=1)
    raw_start_val = data.get("start_date")
    raw_start = _require_str(raw_start_val, "start_date") if raw_start_val not in (None, "") else ""
    start_date = validate_date(raw_start) if raw_start else ""
    notes = _clean_text(data.get("notes"), 500, "Notes")
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        amount_units = amount_to_units(data.get("amount"), allow_zero=False, decimals=dec)
        acc_row = conn.execute("SELECT id, is_active FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc_row:
            raise ValueError("Invalid account_id")
        if not acc_row["is_active"]:
            raise ValueError("Cannot create recurring item on an archived account")
        category_id = _validate_recurring_category(conn, data.get("category_id"), tx_type)
        cur = conn.execute(
            """
            INSERT INTO recurring_items (name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, is_active, last_applied_month, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?)
            """,
            (name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, notes),
        )
        row = conn.execute(f"{_RECURRING_SELECT_SQL} WHERE r.id = ?", (cur.lastrowid,)).fetchone()
        return _format_recurring_row(row, decimals=dec)


def update_recurring(item_id: int, data: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, Any]:
    with get_conn(db_path, immediate=True) as conn:
        dec = _conn_currency(conn)["decimals"]
        existing = conn.execute("SELECT * FROM recurring_items WHERE id = ?", (item_id,)).fetchone()
        if not existing:
            raise NotFoundError(f"Recurring item {item_id} not found")
        name = _clean_text(data["name"] if "name" in data else existing["name"], 100, "Recurring item name", required=True)
        raw_tx_type = data["tx_type"] if "tx_type" in data else existing["tx_type"]
        tx_type = _require_str(raw_tx_type, "tx_type").lower()
        if tx_type not in ("expense", "income"):
            raise ValueError("tx_type must be 'expense' or 'income'")
        amount_units = amount_to_units(data["amount"], allow_zero=False, decimals=dec) if "amount" in data else existing["amount_units"]
        raw_cid = data["category_id"] if "category_id" in data else existing["category_id"]
        category_id = _validate_recurring_category(conn, raw_cid, tx_type)
        account_id = _parse_int_id(data["account_id"], "account_id") if "account_id" in data and data["account_id"] is not None else existing["account_id"]
        if "day_of_month" in data:
            day_of_month = _parse_day_of_month(data["day_of_month"], default=int(existing["day_of_month"]))
        else:
            day_of_month = int(existing["day_of_month"])
        if "start_date" in data:
            raw_start_val = data["start_date"]
            raw_start = _require_str(raw_start_val, "start_date") if raw_start_val not in (None, "") else ""
            start_date = validate_date(raw_start) if raw_start else ""
        else:
            start_date = existing["start_date"] if "start_date" in existing.keys() else ""
        is_active = int(_parse_bool(data["is_active"], "is_active")) if "is_active" in data else existing["is_active"]
        notes = _clean_text(data["notes"] if "notes" in data else existing["notes"], 500, "Notes")
        acc_row = conn.execute("SELECT id, is_active FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not acc_row:
            raise ValueError("Invalid account_id")
        if not acc_row["is_active"]:
            raise ValueError("Selected account is archived and cannot be used for recurring items")
        conn.execute(
            """
            UPDATE recurring_items
            SET name = ?, tx_type = ?, amount_units = ?, category_id = ?, account_id = ?, day_of_month = ?, start_date = ?, is_active = ?, notes = ?
            WHERE id = ?
            """,
            (name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, is_active, notes, item_id),
        )
        row = conn.execute(f"{_RECURRING_SELECT_SQL} WHERE r.id = ?", (item_id,)).fetchone()
        return _format_recurring_row(row, decimals=dec)


def delete_recurring(item_id: int, db_path: Optional[str] = None) -> None:
    with get_conn(db_path) as conn:
        cur = conn.execute("DELETE FROM recurring_items WHERE id = ?", (item_id,))
        if cur.rowcount == 0:
            raise NotFoundError(f"Recurring item {item_id} not found")


def _apply_due_recurring_conn(
    conn: sqlite3.Connection,
    target_month: str,
    decimals: Optional[int] = None,
) -> Dict[str, Any]:
    now = dt.datetime.now().isoformat(timespec="seconds")
    applied: List[Dict[str, Any]] = []
    skipped = 0
    m_start, m_end = _month_bounds(target_month)
    dec = decimals if decimals is not None else _conn_currency(conn)["decimals"]
    items = conn.execute(
        """
        SELECT r.*
        FROM recurring_items r
        JOIN accounts a ON a.id = r.account_id
        WHERE r.is_active = 1 AND a.is_active = 1
        ORDER BY r.day_of_month ASC, r.id ASC
        """
    ).fetchall()
    for item in items:
        tx_date = _scheduled_date_for_month(target_month, int(item["day_of_month"]))
        start_date = item["start_date"] if "start_date" in item.keys() else ""
        if start_date and tx_date < start_date:
            skipped += 1
            continue
        already_tx = conn.execute(
            "SELECT id FROM transactions WHERE recurring_id = ? AND tx_date >= ? AND tx_date < ?",
            (item["id"], m_start, m_end),
        ).fetchone()
        if already_tx is not None:
            skipped += 1
            continue
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO transactions
                (tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description, recurring_id, created_at)
            VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                item["tx_type"],
                int(item["amount_units"]),
                tx_date,
                item["category_id"],
                int(item["account_id"]),
                f"{item['name']} (Recurring)",
                item["id"],
                now,
            ),
        )
        if cur.rowcount == 0:
            skipped += 1
            continue
        conn.execute(
            """
            UPDATE recurring_items
            SET last_applied_month = CASE
                WHEN last_applied_month < ? THEN ?
                ELSE last_applied_month
            END
            WHERE id = ?
            """,
            (target_month, target_month, item["id"]),
        )
        applied.append(
            {
                "id": cur.lastrowid,
                "recurring_id": item["id"],
                "name": item["name"],
                "tx_type": item["tx_type"],
                "amount_units": int(item["amount_units"]),
                "amount_formatted": format_amount(int(item["amount_units"]), decimals=dec),
                "tx_date": tx_date,
            }
        )
    return {
        "month": target_month,
        "applied_count": len(applied),
        "skipped_count": skipped,
        "applied": applied,
    }


def apply_due_recurring(month: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Idempotently post all active recurring items due for `month` (YYYY-MM)."""
    target_month = validate_month(month)
    with get_conn(db_path, immediate=True) as conn:
        return _apply_due_recurring_conn(conn, target_month)


def _month_totals(conn: sqlite3.Connection, month: str) -> Tuple[int, int, int, int]:
    """Return (salary_income, additional_income, total_income, total_expenses) in milli-units."""
    m_start, m_end = _month_bounds(month)
    rows = conn.execute(
        """
        SELECT t.tx_type, t.amount_units, COALESCE(c.name, '') AS cat_name
        FROM transactions t
        LEFT JOIN categories c ON c.id = t.category_id
        WHERE t.tx_date >= ? AND t.tx_date < ?
        """,
        (m_start, m_end),
    ).fetchall()
    salary_inc = 0
    extra_inc = 0
    expenses = 0
    for r in rows:
        amt = int(r["amount_units"])
        if r["tx_type"] == "income":
            if r["cat_name"].lower() == "salary":
                salary_inc += amt
            else:
                extra_inc += amt
        elif r["tx_type"] == "expense":
            expenses += amt
    return salary_inc, extra_inc, salary_inc + extra_inc, expenses


def _due_recurring_rows_conn(conn: sqlite3.Connection, target_month: str) -> List[sqlite3.Row]:
    t_start, t_end = _month_bounds(target_month)
    raw_due_rows = conn.execute(
        """
        SELECT r.id, r.name, r.tx_type, r.amount_units, r.day_of_month, r.start_date
        FROM recurring_items r
        JOIN accounts a ON a.id = r.account_id
        WHERE r.is_active = 1
          AND a.is_active = 1
          AND NOT EXISTS (
            SELECT 1 FROM transactions t
            WHERE t.recurring_id = r.id AND t.tx_date >= ? AND t.tx_date < ?
          )
        """,
        (t_start, t_end),
    ).fetchall()
    return [
        r
        for r in raw_due_rows
        if not r["start_date"] or _scheduled_date_for_month(target_month, int(r["day_of_month"])) >= r["start_date"]
    ]


def _get_dashboard_conn(conn: sqlite3.Connection, target_month: str) -> Dict[str, Any]:
    curr = _conn_currency(conn)
    dec = curr["decimals"]

    accounts = _compute_account_rows(conn, include_inactive=False, decimals=dec)
    total_liquid_units = sum(a["balance_units"] for a in accounts)
    cash_units = sum(a["balance_units"] for a in accounts if a["type"] == "cash")
    bank_units = sum(a["balance_units"] for a in accounts if a["type"] != "cash")

    debts = [_format_debt_row(r, decimals=dec) for r in conn.execute("SELECT * FROM debts ORDER BY id ASC").fetchall()]
    active_debt_units = sum(d["remaining_units"] for d in debts if d["status"] == "active")
    deferred_debt_units = sum(d["remaining_units"] for d in debts if d["status"] == "deferred")
    total_debt_units = active_debt_units + deferred_debt_units
    active_monthly_debt_units = sum(d["monthly_payment_units"] for d in debts if d["status"] == "active")

    goals = [_format_goal_row(r, target_month, decimals=dec) for r in conn.execute("SELECT * FROM goals ORDER BY id ASC").fetchall()]
    total_goals_saved_units = sum(g["current_units"] for g in goals)
    total_goals_target_units = sum(g["target_units"] for g in goals)

    budgets = _compute_budgets_conn(conn, target_month)
    planned_income_units = budgets["planned_monthly_income_units"]

    salary_inc, extra_inc, logged_income_units, expenses_units = _month_totals(conn, target_month)
    effective_income_units = logged_income_units if logged_income_units > 0 else planned_income_units
    remaining_balance_units = effective_income_units - expenses_units
    savings_rate_pct = (
        round((remaining_balance_units / effective_income_units) * 100.0, 1)
        if effective_income_units > 0
        else 0.0
    )

    due_recurring_rows = _due_recurring_rows_conn(conn, target_month)

    months_window = [shift_month(target_month, i) for i in range(-5, 1)]
    win_start = f"{months_window[0]}-01"
    _, win_end = _month_bounds(target_month)
    trend_rows = conn.execute(
        """
        SELECT
            substr(tx_date, 1, 7) AS m,
            COALESCE(SUM(CASE WHEN tx_type = 'income' THEN amount_units ELSE 0 END), 0) AS inc,
            COALESCE(SUM(CASE WHEN tx_type = 'expense' THEN amount_units ELSE 0 END), 0) AS exp
        FROM transactions
        WHERE tx_date >= ? AND tx_date < ? AND tx_type IN ('income', 'expense')
        GROUP BY substr(tx_date, 1, 7)
        """,
        (win_start, win_end),
    ).fetchall()
    trend_map = {r["m"]: (int(r["inc"]), int(r["exp"])) for r in trend_rows}
    monthly_trends: List[Dict[str, Any]] = []
    running_net = 0
    for m in months_window:
        inc, exp = trend_map.get(m, (0, 0))
        net = inc - exp
        running_net += net
        monthly_trends.append(
            {
                "month": m,
                "label": month_label(m),
                "income_units": inc,
                "income": units_to_float(inc, decimals=dec),
                "expense_units": exp,
                "expense": units_to_float(exp, decimals=dec),
                "net_units": net,
                "net": units_to_float(net, decimals=dec),
                "cumulative_net": units_to_float(running_net, decimals=dec),
            }
        )

    spending_breakdown = [
        {
            "category_id": item["category_id"],
            "name": item["category_name"],
            "icon": item["icon"],
            "color": item["color"],
            "spent_units": item["spent_units"],
            "spent": item["spent"],
            "spent_formatted": item["spent_formatted"],
            "limit": item["limit"],
            "utilization_pct": item["utilization_pct"],
        }
        for item in budgets["items"]
        if item["spent_units"] > 0
    ]

    recent_rows = conn.execute(
        f"""
        {_TX_SELECT_SQL}
        ORDER BY t.tx_date DESC, t.id DESC
        LIMIT 8
        """
    ).fetchall()

    tx_count = conn.execute("SELECT COUNT(*) AS cnt FROM transactions").fetchone()["cnt"]
    rec_count = conn.execute("SELECT COUNT(*) AS cnt FROM recurring_items").fetchone()["cnt"]

    return {
        "month": target_month,
        "month_label": month_label(target_month),
        "currency": curr["code"],
        "currency_symbol": curr["symbol"],
        "currency_decimals": dec,
        "has_activity": (tx_count > 0 or rec_count > 0),
        "overview": {
            "planned_monthly_income_units": planned_income_units,
            "planned_monthly_income_formatted": format_amount(planned_income_units, decimals=dec),
            "logged_income_units": logged_income_units,
            "logged_income_formatted": format_amount(logged_income_units, decimals=dec),
            "salary_income_units": salary_inc,
            "salary_income_formatted": format_amount(salary_inc, decimals=dec),
            "additional_income_units": extra_inc,
            "additional_income_formatted": format_amount(extra_inc, decimals=dec),
            "effective_income_units": effective_income_units,
            "effective_income_formatted": format_amount(effective_income_units, decimals=dec),
            "income_is_baseline_estimate": logged_income_units == 0,
            "monthly_expenses_units": expenses_units,
            "monthly_expenses_formatted": format_amount(expenses_units, decimals=dec),
            "remaining_balance_units": remaining_balance_units,
            "remaining_balance_formatted": format_amount(remaining_balance_units, decimals=dec),
            "savings_rate_pct": savings_rate_pct,
            "total_liquid_units": total_liquid_units,
            "total_liquid_formatted": format_amount(total_liquid_units, decimals=dec),
            "bank_balance_units": bank_units,
            "bank_balance_formatted": format_amount(bank_units, decimals=dec),
            "cash_balance_units": cash_units,
            "cash_balance_formatted": format_amount(cash_units, decimals=dec),
            "active_debt_units": active_debt_units,
            "active_debt_formatted": format_amount(active_debt_units, decimals=dec),
            "deferred_debt_units": deferred_debt_units,
            "deferred_debt_formatted": format_amount(deferred_debt_units, decimals=dec),
            "total_debt_units": total_debt_units,
            "total_debt_formatted": format_amount(total_debt_units, decimals=dec),
            "active_monthly_debt_units": active_monthly_debt_units,
            "active_monthly_debt_formatted": format_amount(active_monthly_debt_units, decimals=dec),
            "net_worth_liquid_units": total_liquid_units - active_debt_units,
            "net_worth_liquid_formatted": format_amount(total_liquid_units - active_debt_units, decimals=dec),
            "net_worth_total_units": total_liquid_units - total_debt_units,
            "net_worth_total_formatted": format_amount(total_liquid_units - total_debt_units, decimals=dec),
            "total_goals_saved_units": total_goals_saved_units,
            "total_goals_saved_formatted": format_amount(total_goals_saved_units, decimals=dec),
            "total_goals_target_units": total_goals_target_units,
            "total_goals_target_formatted": format_amount(total_goals_target_units, decimals=dec),
        },
        "accounts": accounts,
        "goals": goals,
        "debts": debts,
        "budgets": budgets,
        "due_recurring_count": len(due_recurring_rows),
        "due_recurring_items": [dict(r) for r in due_recurring_rows],
        "monthly_trends": monthly_trends,
        "spending_breakdown": spending_breakdown,
        "recent_transactions": [_format_tx_row(r, decimals=dec) for r in recent_rows],
    }


def _load_dashboard_bundle(
    target_month: str,
    db_path: Optional[str] = None,
    include_analysis: bool = False,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    needs_auto_post = False
    with get_conn(db_path) as conn:
        if target_month == current_month_str():
            auto_row = conn.execute("SELECT value FROM settings WHERE key = 'auto_post_recurring'").fetchone()
            if auto_row and auto_row["value"] == "1" and _due_recurring_rows_conn(conn, target_month):
                needs_auto_post = True
        if not needs_auto_post:
            dash = _get_dashboard_conn(conn, target_month)
            analysis = _get_analysis_conn(conn, target_month, budgets=dash["budgets"]) if include_analysis else None
            return dash, analysis

    with get_conn(db_path, immediate=True) as wconn:
        _apply_due_recurring_conn(wconn, target_month)
        dash = _get_dashboard_conn(wconn, target_month)
        analysis = _get_analysis_conn(wconn, target_month, budgets=dash["budgets"]) if include_analysis else None
        return dash, analysis


def get_dashboard(month: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    target_month = validate_month(month)
    dash, _ = _load_dashboard_bundle(target_month, db_path=db_path, include_analysis=False)
    return dash


def _get_analysis_conn(
    conn: sqlite3.Connection,
    target_month: str,
    budgets: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    prev_month = shift_month(target_month, -1)
    curr = _conn_currency(conn)
    code = curr["code"]
    dec = curr["decimals"]

    budgets = budgets if budgets is not None else _compute_budgets_conn(conn, target_month)
    planned_inc = budgets["planned_monthly_income_units"]
    _, _, cur_logged_inc, cur_exp = _month_totals(conn, target_month)
    _, _, prev_logged_inc, prev_exp = _month_totals(conn, prev_month)

    cur_inc = cur_logged_inc if cur_logged_inc > 0 else planned_inc
    prev_inc = prev_logged_inc
    cur_net = cur_inc - cur_exp
    cur_savings_rate = round((cur_net / cur_inc) * 100.0, 1) if cur_inc > 0 else 0.0
    prev_savings_rate = round(((prev_inc - prev_exp) / prev_inc) * 100.0, 1) if prev_inc > 0 else 0.0

    exp_delta_units = cur_exp - prev_exp
    exp_delta_pct = round((exp_delta_units / prev_exp) * 100.0, 1) if prev_exp > 0 else None

    prev_start, prev_end = _month_bounds(prev_month)
    prev_cat_rows = conn.execute(
        """
        SELECT category_id, COALESCE(SUM(amount_units), 0) AS s
        FROM transactions
        WHERE tx_type = 'expense' AND tx_date >= ? AND tx_date < ?
        GROUP BY category_id
        """,
        (prev_start, prev_end),
    ).fetchall()
    prev_cat_map = {r["category_id"]: int(r["s"]) for r in prev_cat_rows}

    top_categories = sorted(
        [
            {
                **item,
                "share_of_spending_pct": round((item["spent_units"] / cur_exp) * 100.0, 1) if cur_exp > 0 else 0.0,
                "prev_spent_units": prev_cat_map.get(item["category_id"], 0),
                "prev_spent_formatted": format_amount(prev_cat_map.get(item["category_id"], 0), decimals=dec),
                "mom_delta_units": item["spent_units"] - prev_cat_map.get(item["category_id"], 0),
                "mom_delta_formatted": format_amount(item["spent_units"] - prev_cat_map.get(item["category_id"], 0), decimals=dec),
            }
            for item in budgets["items"]
            if item["spent_units"] > 0
        ],
        key=lambda x: x["spent_units"],
        reverse=True,
    )

    cur_start, cur_end = _month_bounds(target_month)
    largest_rows = conn.execute(
        f"""
        {_TX_SELECT_SQL}
        WHERE t.tx_type = 'expense' AND t.tx_date >= ? AND t.tx_date < ?
        ORDER BY t.amount_units DESC, t.tx_date DESC
        LIMIT 5
        """,
        (cur_start, cur_end),
    ).fetchall()
    largest_expenses = [_format_tx_row(r, decimals=dec) for r in largest_rows]

    primary_goal = conn.execute(
        "SELECT * FROM goals WHERE current_units < target_units ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if not primary_goal:
        primary_goal = conn.execute("SELECT * FROM goals ORDER BY id ASC LIMIT 1").fetchone()
    goal_data = _format_goal_row(primary_goal, target_month, decimals=dec) if primary_goal else None
    goal_label = goal_data["name"] if goal_data else "your savings goal"

    recommendations: List[Dict[str, str]] = []
    overspent = [i for i in budgets["items"] if i["status"] == "exceeded"]
    near_limit = [i for i in budgets["items"] if i["status"] == "warning"]

    if cur_exp == 0:
        recommendations.append(
            {
                "severity": "info",
                "title": "Start logging daily expenses to unlock spending insights",
                "detail": (
                    f"No expenses are logged for {month_label(target_month)} yet. "
                    f"Your fixed monthly commitments are {budgets['confirmed_recurring_expenses_formatted']} {code} "
                    f"out of {budgets['planned_monthly_income_formatted']} {code} income — leaving up to "
                    f"{budgets['realistic_savings_formatted']} {code}/month in planned savings capacity."
                ),
            }
        )
    else:
        for item in overspent:
            over_units = item["spent_units"] - item["limit_units"]
            recommendations.append(
                {
                    "severity": "danger",
                    "title": f"Over budget in {item['category_name']} by {format_amount(over_units, decimals=dec, currency_code=code)}",
                    "detail": (
                        f"You spent {item['spent_formatted']} {code} against a {item['limit_formatted']} {code} limit "
                        f"({item['utilization_pct']}%). Trimming {format_amount(over_units, decimals=dec, currency_code=code)} here next month goes straight to {goal_label}."
                    ),
                }
            )
        for item in near_limit:
            recommendations.append(
                {
                    "severity": "warning",
                    "title": f"{item['category_name']} is at {item['utilization_pct']}% of budget",
                    "detail": (
                        f"Only {item['remaining_formatted']} {code} remains in this category for {month_label(target_month)}. "
                        "Pause non-essential purchases in this category until next month."
                    ),
                }
            )

        if prev_exp > 0 and exp_delta_units > 0:
            recommendations.append(
                {
                    "severity": "warning",
                    "title": f"Spending rose {format_amount(exp_delta_units, decimals=dec, currency_code=code)} vs {month_label(prev_month)}",
                    "detail": (
                        f"Total expenses increased by {exp_delta_pct}% compared to last month "
                        f"({format_amount(prev_exp, decimals=dec)} -> {format_amount(cur_exp, decimals=dec, currency_code=code)})."
                    ),
                }
            )
        elif prev_exp > 0 and exp_delta_units < 0:
            recommendations.append(
                {
                    "severity": "success",
                    "title": f"Spending dropped {format_amount(abs(exp_delta_units), decimals=dec, currency_code=code)} vs {month_label(prev_month)}",
                    "detail": "Great cost discipline — consider transferring the saved difference directly toward your savings goals.",
                }
            )

        if cur_savings_rate >= 50.0:
            recommendations.append(
                {
                    "severity": "success",
                    "title": f"Strong {cur_savings_rate}% savings rate",
                    "detail": f"You are retaining {format_amount(cur_net, decimals=dec, currency_code=code)} this month, keeping you ahead of pace for your financial goals.",
                }
            )
        elif cur_inc > 0 and cur_savings_rate < 20.0:
            goal_hint = (
                f"your {goal_data['monthly_contribution_formatted']} {code}/month {goal_data['name']} target"
                if goal_data and goal_data["monthly_contribution_units"] > 0
                else "your savings goals"
            )
            recommendations.append(
                {
                    "severity": "warning",
                    "title": f"Savings rate dipped to {cur_savings_rate}%",
                    "detail": f"Review your discretionary spending to protect {goal_hint}.",
                }
            )

    if goal_data and goal_data["remaining_units"] > 0:
        contrib = goal_data["monthly_contribution_units"]
        if contrib > 0:
            boost_units = (5_000 if dec == 0 else 50) * UNITS_PER_MAJOR
            boosted = contrib + boost_units
            cur_months = math.ceil(goal_data["remaining_units"] / contrib)
            boosted_months = math.ceil(goal_data["remaining_units"] / boosted)
            saved_months = cur_months - boosted_months
            boost_str = format_amount(boost_units, decimals=dec, currency_code=code)
            extra_msg = f" Adding just {boost_str}/month shortens the timeline by {saved_months} month(s)." if saved_months > 0 else ""
            recommendations.append(
                {
                    "severity": "info",
                    "title": f"{goal_data['name']} ETA: {goal_data['estimated_completion_label']}",
                    "detail": (
                        f"Remaining needed: {goal_data['remaining_formatted']} {code} at "
                        f"{goal_data['monthly_contribution_formatted']} {code}/month.{extra_msg}"
                    ),
                }
            )

    return {
        "month": target_month,
        "month_label": month_label(target_month),
        "prev_month": prev_month,
        "prev_month_label": month_label(prev_month),
        "currency": code,
        "currency_symbol": curr["symbol"],
        "currency_decimals": dec,
        "income_units": cur_inc,
        "income_formatted": format_amount(cur_inc, decimals=dec),
        "income_is_baseline_estimate": cur_logged_inc == 0,
        "expenses_units": cur_exp,
        "expenses_formatted": format_amount(cur_exp, decimals=dec),
        "net_saved_units": cur_net,
        "net_saved_formatted": format_amount(cur_net, decimals=dec),
        "savings_rate_pct": cur_savings_rate,
        "prev_expenses_units": prev_exp,
        "prev_expenses_formatted": format_amount(prev_exp, decimals=dec),
        "prev_savings_rate_pct": prev_savings_rate,
        "expense_delta_units": exp_delta_units,
        "expense_delta_formatted": format_amount(exp_delta_units, decimals=dec),
        "expense_delta_pct": exp_delta_pct,
        "top_categories": top_categories,
        "largest_expenses": largest_expenses,
        "overspent_categories": overspent,
        "warning_categories": near_limit,
        "recommendations": recommendations,
    }


def get_analysis(month: Optional[str] = None, db_path: Optional[str] = None) -> Dict[str, Any]:
    target_month = validate_month(month)
    with get_conn(db_path) as conn:
        return _get_analysis_conn(conn, target_month)


def seed_demo_data(db_path: Optional[str] = None, force: bool = False) -> Dict[str, int]:
    """Populate realistic generic sample data so new users can explore charts and reports."""
    with get_conn(db_path, immediate=True) as conn:
        tx_count = conn.execute("SELECT COUNT(*) AS cnt FROM transactions").fetchone()["cnt"]
        if tx_count > 0 and not force:
            raise ValueError("Cannot load sample data when transactions already exist")

        curr = _conn_currency(conn)
        scale = 100 if curr["decimals"] == 0 else 1
        u = lambda major: int(round(major * scale * UNITS_PER_MAJOR))

        now = dt.datetime.now().isoformat(timespec="seconds")
        cur_m = current_month_str()
        prev1_m = shift_month(cur_m, -1)
        prev2_m = shift_month(cur_m, -2)

        bank_id = _find_account_id(conn, "Bank Account", "bank", fallback_any=False)
        if bank_id is None:
            cur = conn.execute(
                "INSERT INTO accounts (name, type, initial_balance_units, is_active, created_at) VALUES (?, 'bank', ?, 1, ?)",
                ("Bank Account", u(3200), now),
            )
            bank_id = int(cur.lastrowid)
        else:
            conn.execute("UPDATE accounts SET initial_balance_units = ? WHERE id = ?", (u(3200), bank_id))

        cash_id = _find_account_id(conn, "Cash", "cash", fallback_any=False)
        if cash_id is None:
            cur = conn.execute(
                "INSERT INTO accounts (name, type, initial_balance_units, is_active, created_at) VALUES (?, 'cash', ?, 1, ?)",
                ("Cash", u(250), now),
            )
            cash_id = int(cur.lastrowid)
        else:
            conn.execute("UPDATE accounts SET initial_balance_units = ? WHERE id = ?", (u(250), cash_id))

        sav_row = conn.execute("SELECT id FROM accounts WHERE name = 'High-Yield Savings'").fetchone()
        if not sav_row:
            cur = conn.execute(
                "INSERT INTO accounts (name, type, initial_balance_units, is_active, created_at) VALUES (?, 'savings', ?, 1, ?)",
                ("High-Yield Savings", u(4500), now),
            )
            sav_id = int(cur.lastrowid)
        else:
            sav_id = sav_row["id"]

        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('planned_monthly_income_units', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(u(3200)),),
        )

        cats = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM categories").fetchall()}
        salary_cid = cats.get("Salary")
        bills_cid = cats.get("Bills and subscriptions")
        food_cid = cats.get("Food and groceries")
        trans_cid = cats.get("Transportation and fuel")
        ent_cid = cats.get("Entertainment")
        shop_cid = cats.get("Shopping and personal expenses")

        existing_rec = conn.execute("SELECT COUNT(*) AS cnt FROM recurring_items").fetchone()["cnt"]
        if existing_rec == 0:
            start_d = f"{prev2_m}-01"
            rec_rows = [
                ("Monthly Salary", "income", u(3200), salary_cid, bank_id, 1, start_d, "Primary monthly paycheck"),
                ("Fiber Internet", "expense", u(45), bills_cid, bank_id, 5, start_d, "Home internet service"),
                ("Streaming Bundle", "expense", u(18.5), bills_cid, bank_id, 12, start_d, "Music & video subscriptions"),
            ]
            for name, tt, amt, cid, aid, dom, sd, notes in rec_rows:
                conn.execute(
                    """
                    INSERT INTO recurring_items
                        (name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, is_active, last_applied_month, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, '', ?)
                    """,
                    (name, tt, amt, cid, aid, dom, sd, notes),
                )

        # Budget caps
        for cid, lim in (
            (bills_cid, u(120)),
            (food_cid, u(450)),
            (trans_cid, u(160)),
            (ent_cid, u(120)),
        ):
            if cid:
                conn.execute(
                    "INSERT INTO budgets (month, category_id, limit_units) VALUES ('default', ?, ?) "
                    "ON CONFLICT(month, category_id) DO UPDATE SET limit_units = excluded.limit_units",
                    (cid, lim),
                )

        sample_txs = [
            # Two months ago
            ("income", u(3200), f"{prev2_m}-01", salary_cid, bank_id, None, "Monthly salary deposit"),
            ("expense", u(45), f"{prev2_m}-05", bills_cid, bank_id, None, "Fiber internet bill"),
            ("expense", u(18.5), f"{prev2_m}-12", bills_cid, bank_id, None, "Streaming bundle"),
            ("expense", u(210.4), f"{prev2_m}-08", food_cid, bank_id, None, "Supermarket groceries"),
            ("expense", u(54.0), f"{prev2_m}-14", trans_cid, bank_id, None, "Fuel station refill"),
            ("expense", u(38.75), f"{prev2_m}-20", ent_cid, cash_id, None, "Weekend cinema & dinner"),
            # Last month
            ("income", u(3200), f"{prev1_m}-01", salary_cid, bank_id, None, "Monthly salary deposit"),
            ("expense", u(45), f"{prev1_m}-05", bills_cid, bank_id, None, "Fiber internet bill"),
            ("expense", u(18.5), f"{prev1_m}-12", bills_cid, bank_id, None, "Streaming bundle"),
            ("expense", u(265.8), f"{prev1_m}-09", food_cid, bank_id, None, "Weekly grocery run"),
            ("expense", u(78.25), f"{prev1_m}-15", shop_cid, bank_id, None, "Running shoes"),
            ("expense", u(42.0), f"{prev1_m}-19", trans_cid, cash_id, None, "Transit pass & rides"),
            ("transfer", u(500), f"{prev1_m}-25", None, bank_id, sav_id, "Monthly savings transfer"),
            # Current month
            ("income", u(3200), f"{cur_m}-01", salary_cid, bank_id, None, "Monthly salary deposit"),
            ("expense", u(142.3), f"{cur_m}-03", food_cid, bank_id, None, "Fresh market & groceries"),
            ("expense", u(12.5), f"{cur_m}-04", food_cid, cash_id, None, "Morning coffee & pastry"),
            ("expense", u(48.0), f"{cur_m}-06", trans_cid, bank_id, None, "Fuel refill"),
            ("expense", u(64.0), f"{cur_m}-07", ent_cid, bank_id, None, "Concert tickets"),
        ]
        for tt, amt, td, cid, aid, taid, desc in sample_txs:
            conn.execute(
                """
                INSERT INTO transactions
                    (tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tt, amt, td, cid, aid, taid, desc, now),
            )

        existing_goals = conn.execute("SELECT COUNT(*) AS cnt FROM goals").fetchone()["cnt"]
        if existing_goals == 0:
            conn.execute(
                """
                INSERT INTO goals (name, category, target_units, current_units, monthly_contribution_units, deadline, notes, created_at)
                VALUES (?, 'Safety Net', ?, ?, ?, ?, ?, ?)
                """,
                ("Emergency Fund", u(10_000), u(4_500), u(500), shift_month(cur_m, 11), "6-month living expense reserve", now),
            )
            conn.execute(
                """
                INSERT INTO goals (name, category, target_units, current_units, monthly_contribution_units, deadline, notes, created_at)
                VALUES (?, 'Travel', ?, ?, ?, ?, ?, ?)
                """,
                ("Summer Vacation", u(2_400), u(800), u(250), shift_month(cur_m, 7), "Flights and accommodation fund", now),
            )

        existing_debts = conn.execute("SELECT COUNT(*) AS cnt FROM debts").fetchone()["cnt"]
        if existing_debts == 0:
            conn.execute(
                """
                INSERT INTO debts (name, total_units, remaining_units, monthly_payment_units, status, notes, created_at)
                VALUES (?, ?, ?, ?, 'active', ?, ?)
                """,
                ("Auto Loan", u(8_000), u(3_200), u(280), "Sample vehicle installment", now),
            )

    return {"transactions": len(sample_txs), "goals": 2 if existing_goals == 0 else 0, "debts": 1 if existing_debts == 0 else 0}


def export_json(db_path: Optional[str] = None) -> Dict[str, Any]:
    """Export the full database state (excluding auth secrets) as portable JSON."""
    with get_conn(db_path) as conn:
        settings_rows = conn.execute(
            "SELECT key, value FROM settings WHERE key NOT IN ('password_hash', 'session_secret')"
        ).fetchall()
        return {
            "version": 2,
            "exported_at": dt.datetime.now().isoformat(timespec="seconds"),
            "settings": {r["key"]: r["value"] for r in settings_rows},
            "accounts": [dict(r) for r in conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()],
            "categories": [dict(r) for r in conn.execute("SELECT * FROM categories ORDER BY id").fetchall()],
            "transactions": [dict(r) for r in conn.execute("SELECT * FROM transactions ORDER BY id").fetchall()],
            "budgets": [dict(r) for r in conn.execute("SELECT * FROM budgets ORDER BY id").fetchall()],
            "goals": [dict(r) for r in conn.execute("SELECT * FROM goals ORDER BY id").fetchall()],
            "debts": [
                dict(r)
                for r in conn.execute(
                    "SELECT id, name, total_units, remaining_units, monthly_payment_units, status, notes, created_at "
                    "FROM debts ORDER BY id"
                ).fetchall()
            ],
            "recurring_items": [dict(r) for r in conn.execute("SELECT * FROM recurring_items ORDER BY id").fetchall()],
            "category_rules": [dict(r) for r in conn.execute("SELECT * FROM category_rules ORDER BY id").fetchall()],
        }


def _pick_units(row: Dict[str, Any], unit_key: str, legacy_key: str, default: Optional[int] = None) -> int:
    for key in (unit_key, legacy_key):
        if key in row and row[key] is not None:
            raw = row[key]
            if isinstance(raw, bool) or isinstance(raw, float):
                raise ValueError(f"Invalid numeric value for '{key}'")
            return int(raw)
    if default is not None:
        return default
    raise KeyError(unit_key)


def _parse_strict_int(raw: Any, field_name: str, default: Optional[int] = None) -> int:
    if raw is None and default is not None:
        return default
    if isinstance(raw, (bool, float)):
        raise ValueError(f"Invalid {field_name}")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field_name}") from exc


def _validate_import_payload(payload: Any) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    if not isinstance(payload, dict):
        raise ValueError("Invalid backup file: expected JSON object")
    required_keys = ("accounts", "categories", "transactions", "budgets", "goals", "debts", "recurring_items")
    for key in required_keys:
        if key not in payload or not isinstance(payload[key], list):
            raise ValueError(f"Invalid backup file: missing list '{key}'")
        if any(not isinstance(r, dict) for r in payload[key]):
            raise ValueError(f"Invalid backup file: entries in '{key}' must be JSON objects")

    raw_rules = payload.get("category_rules") or []
    if not isinstance(raw_rules, list):
        raise ValueError("Invalid backup file: 'category_rules' must be a list")
    if any(not isinstance(r, dict) for r in raw_rules):
        raise ValueError("Invalid backup file: entries in 'category_rules' must be JSON objects")

    raw_settings = payload.get("settings")
    if raw_settings is not None and not isinstance(raw_settings, dict):
        raise ValueError("Invalid backup file: 'settings' must be an object")

    total_rows = sum(len(payload[k]) for k in required_keys) + len(raw_rules)
    if total_rows > MAX_IMPORT_ROWS:
        raise ValueError(f"Backup exceeds maximum supported row count ({MAX_IMPORT_ROWS})")
    return raw_rules, raw_settings


def _import_settings(
    conn: sqlite3.Connection,
    raw_settings: Optional[Dict[str, Any]],
    preserved_map: Dict[str, str],
) -> None:
    for k, v in (raw_settings or {}).items():
        if k in ("password_hash", "session_secret"):
            continue
        key = _clean_text(k, 100, "Setting key", required=True)
        if key == "planned_monthly_income_fils":
            key = "planned_monthly_income_units"
        if key == "planned_monthly_income_units":
            inc_u = _parse_strict_int(str(v).strip() if isinstance(v, str) else v, "planned_monthly_income_units")
            if inc_u < 0 or inc_u > MAX_AMOUNT_UNITS:
                raise ValueError("planned_monthly_income_units out of range")
            val = str(inc_u)
        elif key == "auto_post_recurring":
            val = "1" if _parse_bool(v, "auto_post_recurring") else "0"
        elif key == "currency":
            if v is None or not str(v).strip():
                raise ValueError("Invalid currency")
            val = validate_currency(str(v))
        else:
            val = _clean_text(v, 500, f"Setting '{key}'")
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (key, val))

    for k, v in preserved_map.items():
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
    if "session_secret" not in preserved_map:
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('session_secret', ?)",
            (secrets.token_hex(32),),
        )


def _import_accounts(conn: sqlite3.Connection, rows: List[Dict[str, Any]]) -> None:
    active_count = 0
    for r in rows:
        acc_type = str(r.get("type", "bank")).strip().lower()
        if acc_type not in VALID_ACCOUNT_TYPES:
            raise ValueError(f"Invalid account type '{acc_type}'")
        init_u = _pick_units(r, "initial_balance_units", "initial_balance_fils")
        if abs(init_u) > MAX_AMOUNT_UNITS:
            raise ValueError("Account initial balance out of range")
        is_active = int(_parse_bool(r.get("is_active", 1), "is_active"))
        active_count += is_active
        conn.execute(
            "INSERT INTO accounts (id, name, type, initial_balance_units, is_active, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                _parse_int_id(r["id"], "account id"),
                _clean_text(r["name"], 100, "Account name", required=True),
                acc_type,
                init_u,
                is_active,
                _clean_text(r.get("created_at"), 64, "created_at"),
            ),
        )
    if active_count < 1:
        raise ValueError("Backup must include at least one active account")


def _import_categories(conn: sqlite3.Connection, rows: List[Dict[str, Any]]) -> Dict[int, str]:
    cat_kind_map: Dict[int, str] = {}
    for r in rows:
        cid = _parse_int_id(r["id"], "category id")
        kind = str(r["kind"]).strip().lower()
        if kind not in ("expense", "income"):
            raise ValueError(f"Invalid category kind '{kind}'")
        color = _validate_hex_color(r.get("color", "#10b981"))
        icon = _clean_text(r.get("icon", "•"), 12, "Icon") or "•"
        sort_order = _parse_strict_int(r.get("sort_order", 0), "sort_order", default=0)
        cat_kind_map[cid] = kind
        conn.execute(
            "INSERT INTO categories (id, name, kind, color, icon, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, _clean_text(r["name"], 100, "Category name", required=True), kind, color, icon, sort_order),
        )
    return cat_kind_map


def _import_recurring_items(
    conn: sqlite3.Connection,
    rows: List[Dict[str, Any]],
    cat_kind_map: Dict[int, str],
) -> None:
    for r in rows:
        tt = str(r["tx_type"]).strip().lower()
        if tt not in ("expense", "income"):
            raise ValueError(f"Invalid recurring tx_type '{tt}'")
        amt_u = _pick_units(r, "amount_units", "amount_fils")
        if amt_u <= 0 or amt_u > MAX_AMOUNT_UNITS:
            raise ValueError("Recurring item amount out of range")
        dom = _parse_strict_int(r.get("day_of_month", 1), "day_of_month", default=1)
        if dom < 1 or dom > 31:
            raise ValueError("day_of_month must be 1-31")
        sd = str(r.get("start_date", "") or "").strip()
        if sd:
            validate_date(sd)
        lam = str(r.get("last_applied_month", "") or "").strip()
        if lam:
            validate_month(lam)
        rec_cid = _parse_int_id(r["category_id"], "category_id") if r.get("category_id") is not None else None
        if rec_cid is not None and rec_cid in cat_kind_map and cat_kind_map[rec_cid] != tt:
            raise ValueError(f"Recurring category kind does not match tx_type '{tt}'")
        is_active = int(_parse_bool(r.get("is_active", 1), "is_active"))
        conn.execute(
            """
            INSERT INTO recurring_items (id, name, tx_type, amount_units, category_id, account_id, day_of_month, start_date, is_active, last_applied_month, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _parse_int_id(r["id"], "recurring id"),
                _clean_text(r["name"], 100, "Recurring item name", required=True),
                tt,
                amt_u,
                rec_cid,
                _parse_int_id(r["account_id"], "account_id"),
                dom,
                sd,
                is_active,
                lam,
                _clean_text(r.get("notes"), 500, "Notes"),
            ),
        )


def _import_transactions(
    conn: sqlite3.Connection,
    rows: List[Dict[str, Any]],
    cat_kind_map: Dict[int, str],
) -> None:
    for r in rows:
        tt = str(r["tx_type"]).strip().lower()
        if tt not in ("expense", "income", "transfer"):
            raise ValueError(f"Invalid transaction tx_type '{tt}'")
        amt_u = _pick_units(r, "amount_units", "amount_fils")
        if amt_u <= 0 or amt_u > MAX_AMOUNT_UNITS:
            raise ValueError("Transaction amount out of range")
        raw_td = r["tx_date"]
        if not isinstance(raw_td, str) or not raw_td.strip():
            raise ValueError("Invalid transaction tx_date")
        td = validate_date(raw_td.strip())
        tx_cid = _parse_int_id(r["category_id"], "category_id") if r.get("category_id") is not None else None
        tx_acc_id = _parse_int_id(r["account_id"], "account_id")
        tx_to_acc_id = _parse_int_id(r["to_account_id"], "to_account_id") if r.get("to_account_id") is not None else None
        tx_rec_id = _parse_int_id(r["recurring_id"], "recurring_id") if r.get("recurring_id") is not None else None
        if tt == "transfer":
            if tx_to_acc_id is None or tx_to_acc_id == tx_acc_id or tx_cid is not None or tx_rec_id is not None:
                raise ValueError("Invalid transfer transaction fields")
        else:
            if tx_to_acc_id is not None:
                raise ValueError(f"{tt} transaction cannot have to_account_id")
            if tx_cid is not None and tx_cid in cat_kind_map and cat_kind_map[tx_cid] != tt:
                raise ValueError(f"Transaction category kind does not match tx_type '{tt}'")
        conn.execute(
            """
            INSERT INTO transactions (id, tx_type, amount_units, tx_date, category_id, account_id, to_account_id, description, recurring_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _parse_int_id(r["id"], "transaction id"),
                tt,
                amt_u,
                td,
                tx_cid,
                tx_acc_id,
                tx_to_acc_id,
                _clean_text(r.get("description"), 500, "Description"),
                tx_rec_id,
                _clean_text(r.get("created_at"), 64, "created_at"),
            ),
        )


def _import_budgets(
    conn: sqlite3.Connection,
    rows: List[Dict[str, Any]],
    cat_kind_map: Dict[int, str],
) -> None:
    for r in rows:
        lim_u = _pick_units(r, "limit_units", "limit_fils")
        if lim_u < 0 or lim_u > MAX_AMOUNT_UNITS:
            raise ValueError("Budget limit out of range")
        raw_m = r["month"]
        if not isinstance(raw_m, str) or not raw_m.strip():
            raise ValueError("Invalid budget month")
        m = validate_month(raw_m.strip(), allow_default=True)
        b_cid = _parse_int_id(r["category_id"], "category_id")
        if b_cid in cat_kind_map and cat_kind_map[b_cid] != "expense":
            raise ValueError("Budget category must be an expense category")
        conn.execute(
            "INSERT INTO budgets (id, month, category_id, limit_units) VALUES (?, ?, ?, ?)",
            (_parse_int_id(r["id"], "budget id"), m, b_cid, lim_u),
        )


def _import_goals(conn: sqlite3.Connection, rows: List[Dict[str, Any]]) -> None:
    for r in rows:
        t_u = _pick_units(r, "target_units", "target_fils")
        if t_u <= 0 or t_u > MAX_AMOUNT_UNITS:
            raise ValueError("Goal target out of range")
        c_u = _pick_units(r, "current_units", "current_fils", default=0)
        m_u = _pick_units(r, "monthly_contribution_units", "monthly_contribution_fils", default=0)
        if c_u < 0 or c_u > MAX_AMOUNT_UNITS or m_u < 0 or m_u > MAX_AMOUNT_UNITS:
            raise ValueError("Goal amounts cannot be negative or out of range")
        deadline = _validate_goal_deadline(r.get("deadline"))
        conn.execute(
            """
            INSERT INTO goals (id, name, category, target_units, current_units, monthly_contribution_units, deadline, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _parse_int_id(r["id"], "goal id"),
                _clean_text(r["name"], 100, "Goal name", required=True),
                _clean_text(r.get("category") or "Savings", 60, "Category") or "Savings",
                t_u,
                c_u,
                m_u,
                deadline,
                _clean_text(r.get("notes"), 500, "Notes"),
                _clean_text(r.get("created_at"), 64, "created_at"),
            ),
        )


def _import_debts(conn: sqlite3.Connection, rows: List[Dict[str, Any]]) -> None:
    for r in rows:
        tot_u = _pick_units(r, "total_units", "total_fils")
        rem_u = _pick_units(r, "remaining_units", "remaining_fils")
        mon_u = _pick_units(r, "monthly_payment_units", "monthly_payment_fils", default=0)
        if tot_u < 0 or rem_u < 0 or mon_u < 0:
            raise ValueError("Debt amounts cannot be negative")
        if tot_u > MAX_AMOUNT_UNITS or rem_u > MAX_AMOUNT_UNITS or mon_u > MAX_AMOUNT_UNITS:
            raise ValueError("Debt amounts out of range")
        st = str(r.get("status", "active")).strip().lower()
        if st not in ("active", "deferred", "paid"):
            raise ValueError(f"Invalid debt status '{st}'")
        if st == "paid" and rem_u > 0:
            raise ValueError("Paid debt cannot have remaining balance > 0")
        if st != "paid" and rem_u == 0:
            raise ValueError(f"Debt with status '{st}' cannot have remaining balance 0")
        conn.execute(
            """
            INSERT INTO debts (id, name, total_units, remaining_units, monthly_payment_units, status, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _parse_int_id(r["id"], "debt id"),
                _clean_text(r["name"], 100, "Debt name", required=True),
                tot_u,
                rem_u,
                mon_u,
                st,
                _clean_text(r.get("notes"), 500, "Notes"),
                _clean_text(r.get("created_at"), 64, "created_at"),
            ),
        )


def _import_category_rules(conn: sqlite3.Connection, rows: List[Dict[str, Any]]) -> None:
    for r in rows:
        conn.execute(
            "INSERT INTO category_rules (id, keyword, category_id) VALUES (?, ?, ?)",
            (
                _parse_int_id(r["id"], "rule id"),
                _clean_text(r["keyword"], 80, "Keyword", required=True).lower(),
                _parse_int_id(r["category_id"], "category_id"),
            ),
        )


def import_json(payload: Dict[str, Any], db_path: Optional[str] = None) -> Dict[str, int]:
    """Atomically validate and restore a previously exported JSON backup (v1 or v2)."""
    raw_rules, raw_settings = _validate_import_payload(payload)

    conn = _connect(db_path, immediate=True)
    try:
        conn.executescript(SCHEMA_SQL)
        # Must run outside any transaction before BEGIN IMMEDIATE
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _migrate_v1_columns(conn)
            _run_schema_migrations(conn)

            preserved = conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('password_hash', 'session_secret')"
            ).fetchall()
            preserved_map = {r["key"]: r["value"] for r in preserved}

            for table in ("transactions", "budgets", "category_rules", "recurring_items", "goals", "debts", "categories", "accounts", "settings"):
                conn.execute(f"DELETE FROM {table}")

            _import_settings(conn, raw_settings, preserved_map)
            _import_accounts(conn, payload["accounts"])
            cat_kind_map = _import_categories(conn, payload["categories"])
            _import_recurring_items(conn, payload["recurring_items"], cat_kind_map)
            _import_transactions(conn, payload["transactions"], cat_kind_map)
            conn.execute(
                """
                UPDATE recurring_items
                SET last_applied_month = COALESCE(
                    (SELECT MAX(substr(tx_date, 1, 7)) FROM transactions WHERE recurring_id = recurring_items.id),
                    ''
                )
                """
            )
            _import_budgets(conn, payload["budgets"], cat_kind_map)
            _import_goals(conn, payload["goals"])
            _import_debts(conn, payload["debts"])
            _import_category_rules(conn, raw_rules)

            fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise ValueError("Backup failed foreign key integrity check")
            conn.execute("COMMIT")
        except (KeyError, TypeError, ValueError, sqlite3.IntegrityError) as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            if isinstance(exc, ValueError):
                raise ValueError(f"Invalid backup entry: {exc}" if "foreign key" not in str(exc).lower() else str(exc)) from exc
            raise ValueError(f"Invalid backup entry: {exc}") from exc
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
        except sqlite3.Error:
            pass
        conn.close()

    return {
        "accounts": len(payload["accounts"]),
        "transactions": len(payload["transactions"]),
        "goals": len(payload["goals"]),
        "debts": len(payload["debts"]),
    }


_CSV_FORMULA_CHARS = ("=", "+", "-", "@", "\t", "\r", "\n")


def _csv_safe(val: Any) -> str:
    s = str(val if val is not None else "")
    if not s:
        return s
    stripped = s.lstrip(" \t\r\n")
    has_formula_line = any(
        line.lstrip(" \t").startswith(("=", "+", "-", "@"))
        for line in s.splitlines()
    )
    if s[0] in _CSV_FORMULA_CHARS or (stripped and stripped[0] in ("=", "+", "-", "@")) or has_formula_line:
        return "'" + s
    return s


def export_csv(
    month: Optional[str] = None,
    tx_type: Optional[str] = None,
    category_id: Optional[int] = None,
    account_id: Optional[int] = None,
    search: Optional[str] = None,
    db_path: Optional[str] = None,
) -> str:
    """Export transactions as CSV with formula-injection protection and exact currency decimals."""
    with get_conn(db_path) as conn:
        curr = _conn_currency(conn)
        code = curr["code"]
        dec = curr["decimals"]
        txs = _list_transactions_conn(
            conn,
            month=month,
            category_id=category_id,
            account_id=account_id,
            tx_type=tx_type,
            query=search,
            limit=None,
            decimals=dec,
        )
    quantum = Decimal("1") if dec == 0 else Decimal(f"1e-{dec}")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Date", "Type", f"Amount ({code})", "Category", "Account", "To Account", "Description"])
    for t in txs:
        amt_dec = (Decimal(t["amount_units"]) / Decimal(UNITS_PER_MAJOR)).quantize(quantum, rounding=ROUND_HALF_UP)
        writer.writerow([
            t["id"],
            t["tx_date"],
            t["tx_type"],
            f"{amt_dec:.{dec}f}",
            _csv_safe(t["category_name"]),
            _csv_safe(t["account_name"]),
            _csv_safe(t["to_account_name"] or ""),
            _csv_safe(t["description"]),
        ])
    return buf.getvalue()


def _md_safe(val: Any) -> str:
    s = str(val if val is not None else "")
    return s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def export_monthly_report_md(month: Optional[str] = None, db_path: Optional[str] = None) -> str:
    """Generate a clean Markdown monthly financial analyst report."""
    m = validate_month(month)
    dash, analysis = _load_dashboard_bundle(m, db_path=db_path, include_analysis=True)
    assert analysis is not None
    ov = dash["overview"]
    code = dash["currency"]

    lines = [
        f"# myfinance — Personal Finance Monthly Report ({dash['month_label']})",
        "",
        "## 1. Financial Summary",
        f"- **Income**: {ov['effective_income_formatted']} {code}"
        + (" *(planned baseline; no income transaction logged yet)*" if ov["income_is_baseline_estimate"] else ""),
        f"- **Total Expenses**: {ov['monthly_expenses_formatted']} {code}",
        f"- **Net Saved / Remaining**: {ov['remaining_balance_formatted']} {code} ({analysis['savings_rate_pct']}% savings rate)",
        f"- **Liquid Balances**: {ov['total_liquid_formatted']} {code} (Bank: {ov['bank_balance_formatted']} {code} | Cash: {ov['cash_balance_formatted']} {code})",
        f"- **Outstanding Debts**: Active {ov['active_debt_formatted']} {code} | Deferred {ov['deferred_debt_formatted']} {code}",
        "",
        "## 2. Budget Utilization",
        f"| Category | Planned ({code}) | Spent ({code}) | Remaining ({code}) | Used | Status |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for b in dash["budgets"]["items"]:
        lines.append(
            f"| {_md_safe(b['category_name'])} | {b['limit_formatted']} | {b['spent_formatted']} | {b['remaining_formatted']} | {b['utilization_pct']}% | {b['status'].upper()} |"
        )

    lines.extend(["", "## 3. Savings Goals Progress"])
    if dash["goals"]:
        for g in dash["goals"]:
            lines.append(
                f"- **{_md_safe(g['name'])}**: {g['current_formatted']} / {g['target_formatted']} {code} ({g['progress_pct']}%) — Monthly: {g['monthly_contribution_formatted']} {code} — ETA: {g['estimated_completion_label']}"
            )
    else:
        lines.append("- No savings goals recorded yet.")

    lines.extend(["", "## 4. Analyst Insights & Recommendations"])
    for rec in analysis["recommendations"]:
        lines.append(f"- **[{rec['severity'].upper()}] {_md_safe(rec['title'])}**: {_md_safe(rec['detail'])}")

    lines.append("")
    return "\n".join(lines)
