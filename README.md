Find it here: https://myfinance.share.zrok.io/
# myfinance  Personal Finance & Wealth Planner

A zero-dependency, multi-user, multi-currency self-hosted Personal Finance web application built with **Python 3.13 + SQLite + vanilla HTML/CSS/SVG** in a Classic Windows 95 desktop UI.

## Features
- **Exact Fixed-Point Precision**: Stores all monetary amounts internally as exact integer milli-units (`1 major unit = 1000 units`), supporting 0-decimal (`JPY`, `KRW`), 2-decimal (`USD`, `EUR`, `GBP`, ...), and 3-decimal (`JOD`, `KWD`, `BHD`, `OMR`) currencies with zero floating-point drift.
- **Multi-User Isolation**: The initial admin ledger uses `DB_PATH` (`data/finance.db` by default), while additional registered users receive isolated per-user SQLite databases (`users/<username>.db` under `DB_PATH`'s directory) managed through a central `users.db` registry, with first-run web setup or optional `APP_PASSWORD` bootstrap.
- **Overview & Interactive SVG Charts**: Income vs. expenses bar chart, category spending donut, budget utilization bars, net savings trend line, and featured goal progress.
- **Transaction Ledger**: Track expenses, income, and account-to-account transfers with live keyword auto-categorization, filtering, account reconciliation, and CSV/JSON export.
- **Flexible Monthly Budgets**: Set default templates or month-specific category overrides with 80% warning and 100% exceeded alerts, plus one-click syncing from recurring bills.
- **Goals & Debts**: Track goal targets, monthly contributions, completion ETAs, and Islamic interest-free (zero-riba) active/deferred/paid debts with payment logging.
- **Monthly Financial Analyst**: Month-over-month spending comparisons, savings rate tracking, actionable recommendations, and downloadable Markdown reports.
- **Automation & Sample Data**: Idempotent recurring monthly posting, custom auto-categorization rules, full JSON backup/restore, and an optional sample demo dataset for new users.

---

## 1. Quick Start (Local Python)

Requires **Python 3.11+** (tested on Python 3.13) with **zero external packages**:

```bash
python3 app.py
```

Note: `.env` is loaded automatically by Docker Compose, whereas local `python3` invocations do not read `.env` automatically—export variables first if you use one:

```bash
set -a; source .env; set +a
python3 app.py
```

Open `http://127.0.0.1:8085` in your browser. On first launch, create your administrator account in the setup dialog (you can optionally pre-load sample demo data to explore charts right away).

---

## 2. Run with Docker Compose

Copy `.env.example` to `.env`, ensure `./data` is writable by the container's `appuser` (UID `1000`), and start the container:

```bash
cp .env.example .env
mkdir -p data && chown -R 1000:1000 data
docker compose up -d --build
```

The service binds to `127.0.0.1:8085` on the host by default (`HOST=0.0.0.0` inside the container) and persists SQLite databases under `./data/`.

---

## 3. Environment Variables

| Variable | Default | Description |
|---|---|---|
| `HOST` | `127.0.0.1` (local) / `0.0.0.0` (Docker) | Bind address for the HTTP server process |
| `PORT` | `8085` | HTTP listening port |
| `DB_PATH` | `./data/finance.db` | Primary admin SQLite database path (`/data/finance.db` in Docker) |
| `ADMIN_USERNAME` | `admin` | Username used when bootstrapping with `APP_PASSWORD` |
| `APP_PASSWORD` | *(empty)* | Optional initial admin password (min 8 chars). Leave empty for first-run web setup |
| `ALLOW_REGISTRATION` | `0` | `0`/`false`/`no`/`off` restricts user creation to admins (default); set to `1`/`true`/`yes`/`on` to opt in to public self-registration |
| `MAX_USERS` | `100` | Maximum number of registered users (`0` = unlimited) |
| `DEFAULT_CURRENCY` | `USD` | Default ISO currency code for newly created ledgers |
| `TRUST_PROXY` | `0` | Set to `1` only behind a trusted reverse proxy setting `X-Forwarded-For`, `X-Forwarded-Host`, and `X-Forwarded-Proto` |
| `TRUSTED_PROXIES` | *(empty)* | Optional comma-separated CIDRs/IPs trusted as proxies; when set, overrides (narrows) the default loopback (`127.0.0.0/8`, `::1`) and RFC1918 proxy list |
| `ALLOWED_HOSTS` | *(empty)* | Optional comma-separated list of allowed `Host` header hostnames (e.g. `finance.example.com`) when behind a reverse proxy |
| `QUIET_LOGS` | `0` | Set to `1` to suppress per-request HTTP access logs |
| `TZ` | `UTC` | Container timezone for dates and monthly rollups |
| `ZROK_TOKEN` | *(empty)* | Reserved `zrok` share token when using `docker compose --profile zrok` |

---

## 4. Exposing Online Safely

When sharing an instance online:
1. Run behind an HTTPS-terminating reverse proxy (Caddy, Nginx, Cloudflare Tunnel, or `zrok`), set `TRUST_PROXY=1`, and optionally restrict `ALLOWED_HOSTS` (and `TRUSTED_PROXIES` if needed) so `Secure` session cookies, HSTS headers, and client IP rate limiting work accurately.
2. Decide whether user creation should remain invite-only (the default `ALLOW_REGISTRATION=0`) or opt in to public signups (`ALLOW_REGISTRATION=1`, bounded by `MAX_USERS`).
3. If using Docker `openziti/zrok`, create the external `zrok_data` volume, enable your `zrok` environment once, and reserve your public share:
   ```bash
   docker volume create zrok_data
   docker run --rm -it -v zrok_data:/home/ziggy/.zrok openziti/zrok enable <ACCOUNT_TOKEN>
   docker run --rm -v zrok_data:/home/ziggy/.zrok openziti/zrok \
     reserve public http://127.0.0.1:8085
   ```
   Put the generated token into `.env` as `ZROK_TOKEN=...`, set `TRUST_PROXY=1`, and run:
   ```bash
   docker compose --profile zrok up -d --build
   ```

---

## 5. Security Architecture

- **Password Hashing**: PBKDF2-HMAC-SHA256 (`200,000` iterations, 16-byte random salt) with constant-time comparison, dummy verification on unknown usernames, and bounded auth concurrency.
- **Session Management**: `HttpOnly`, `SameSite=Lax` (and `Secure` + `Strict-Transport-Security` over HTTPS) HMAC-SHA256 signed tokens with per-user `token_version` revocation on logout and password change, plus `users.rotate_session_secret()` (`python3 -c "import users; users.rotate_session_secret()"`) to rotate the signing secret and invalidate all active sessions.
- **Rate Limiting & CSRF**: Atomic IP-window rate limiting with LRU tracking on login, setup, registration, and password updates, plus `Host`, `Sec-Fetch-Site`, and `Origin`/`Referer` verification on mutating requests.
- **Security Headers & Export Safety**: Strict `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Permissions-Policy`, and CSV formula-injection neutralization.

---

## 6. Run Tests

```bash
python3 -m unittest discover -s tests -v
```
