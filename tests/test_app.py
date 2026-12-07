"""Unit and live-HTTP integration tests for myfinance."""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app as pf_app
import auth
import db
import users


class BaseFinanceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmpdir.name) / "finance.db")
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "APP_PASSWORD",
                "ADMIN_USERNAME",
                "ALLOW_REGISTRATION",
                "MAX_USERS",
                "DEFAULT_CURRENCY",
                "QUIET_LOGS",
                "TRUST_PROXY",
                "TRUSTED_PROXIES",
                "ALLOWED_HOSTS",
            )
        }
        os.environ.pop("APP_PASSWORD", None)
        os.environ.pop("ADMIN_USERNAME", None)
        os.environ.pop("TRUST_PROXY", None)
        os.environ.pop("TRUSTED_PROXIES", None)
        os.environ.pop("ALLOWED_HOSTS", None)
        os.environ["ALLOW_REGISTRATION"] = "1"
        os.environ["MAX_USERS"] = "100"
        os.environ["DEFAULT_CURRENCY"] = "USD"
        os.environ["QUIET_LOGS"] = "1"

        self.server = pf_app.create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmpdir.cleanup()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def request_json(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {"Content-Type": "application/json"} if body is not None else {}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=req_headers, method=method)
        try:
            with self.opener.open(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            return err.code, json.loads(raw) if raw else {}

    def request_text(self, path: str) -> tuple[int, str]:
        req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        with self.opener.open(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def setup_admin(self, username: str = "admin", password: str = "StrongPass123!", currency: str = "USD") -> dict:
        st, data = self.request_json(
            "POST",
            "/api/auth/setup",
            {"username": username, "password": password, "display_name": "Admin User", "currency": currency},
        )
        self.assertEqual(st, 201, data)
        return data

    def user_db(self, username: str = "admin") -> str:
        return users.resolve_user_db_path(username, base_db_path=self.db_path)


class CoreFinanceTests(BaseFinanceTestCase):
    def test_01_first_run_setup_and_clean_starter_state(self) -> None:
        st_status, status = self.request_json("GET", "/api/auth/status")
        self.assertEqual(st_status, 200)
        self.assertTrue(status["needs_setup"])
        self.assertFalse(status["authenticated"])
        self.assertNotIn("user_count", status)
        self.assertGreater(len(status["currencies"]), 10)

        # Unauthenticated API access is rejected
        st_unauth, _ = self.request_json("GET", "/api/dashboard")
        self.assertEqual(st_unauth, 401)

        # Register blocked before setup completes
        st_pre_reg, _ = self.request_json(
            "POST", "/api/auth/register", {"username": "alice", "password": "password123"}
        )
        self.assertEqual(st_pre_reg, 400)

        self.setup_admin("admin", "AdminPass123", currency="USD")

        # Second setup attempt must be forbidden
        st_setup2, _ = self.request_json(
            "POST", "/api/auth/setup", {"username": "hacker", "password": "password123"}
        )
        self.assertEqual(st_setup2, 403)

        st_status2, status2 = self.request_json("GET", "/api/auth/status")
        self.assertEqual(st_status2, 200)
        self.assertFalse(status2["needs_setup"])
        self.assertTrue(status2["authenticated"])
        self.assertEqual(status2["user_count"], 1)

        st_dash, dash = self.request_json("GET", "/api/dashboard?month=2026-12")
        self.assertEqual(st_dash, 200)
        self.assertEqual(dash["currency"], "USD")
        self.assertFalse(dash["has_activity"])
        self.assertEqual(dash["overview"]["total_liquid_units"], 0)
        self.assertEqual(dash["overview"]["total_liquid_formatted"], "0.00")
        self.assertEqual(len(dash["goals"]), 0)
        self.assertEqual(len(dash["debts"]), 0)
        self.assertEqual(len(dash["budgets"]["items"]), 9)
        self.assertTrue(all(i["limit_units"] == 0 for i in dash["budgets"]["items"]))

    def test_02_multi_currency_precision_and_switching(self) -> None:
        # 2-decimal USD
        self.assertEqual(db.amount_to_units("19.99", decimals=2), 19_990)
        self.assertEqual(db.format_amount(19_990, decimals=2, currency_code="USD"), "19.99 USD")
        # 3-decimal JOD
        self.assertEqual(db.amount_to_units("10.550", decimals=3) + db.amount_to_units("3.550", decimals=3), 14_100)
        self.assertEqual(db.format_amount(1_234_567, decimals=3), "1,234.567")
        # 0-decimal JPY
        self.assertEqual(db.amount_to_units("1500.6", decimals=0), 1_501_000)
        self.assertEqual(db.format_amount(1_501_000, decimals=0, currency_code="JPY"), "1,501 JPY")

        self.setup_admin("admin", "AdminPass123", currency="USD")
        st_set, res = self.request_json("PUT", "/api/settings", {"currency": "JPY", "planned_monthly_income": "350000"})
        self.assertEqual(st_set, 200)
        self.assertEqual(res["currency"], "JPY")
        self.assertEqual(res["currency_decimals"], 0)
        self.assertEqual(res["planned_monthly_income_formatted"], "350,000")

        st_bad, _ = self.request_json("PUT", "/api/settings", {"currency": "INVALID"})
        self.assertEqual(st_bad, 400)

    def test_03_transactions_accounts_delete_and_rollback(self) -> None:
        self.setup_admin("admin", "AdminPass123", currency="USD")
        udb = self.user_db("admin")
        accounts = db.list_accounts(db_path=udb)
        bank = next(a for a in accounts if a["name"] == "Bank Account")
        cash = next(a for a in accounts if a["name"] == "Cash")

        # Reconcile initial balances
        st_rec, _ = self.request_json("POST", f"/api/accounts/{bank['id']}/reconcile", {"balance": "1000.00"})
        self.assertEqual(st_rec, 200)
        st_rec2, _ = self.request_json("POST", f"/api/accounts/{cash['id']}/reconcile", {"balance": "100.00"})
        self.assertEqual(st_rec2, 200)

        st1, tx1 = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "12.50", "tx_date": "2026-12-02", "account_id": cash["id"], "description": "Morning coffee"},
        )
        self.assertEqual(st1, 201)
        self.assertEqual(tx1["category_name"], "Food and groceries")

        st2, tx2 = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "income", "amount": "250.00", "tx_date": "2026-12-03", "account_id": bank["id"], "description": "Freelance task"},
        )
        self.assertEqual(st2, 201)

        st3, tx3 = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "transfer", "amount": "50.00", "tx_date": "2026-12-04", "account_id": bank["id"], "to_account_id": cash["id"], "description": "ATM withdrawal"},
        )
        self.assertEqual(st3, 201)

        # Cannot delete account that has transactions -> 409
        st_del_used, _ = self.request_json("DELETE", f"/api/accounts/{bank['id']}")
        self.assertEqual(st_del_used, 409)

        # Unused account can be created and deleted cleanly
        st_new_acc, new_acc = self.request_json("POST", "/api/accounts", {"name": "Temp Wallet", "type": "wallet", "initial_balance": "0"})
        self.assertEqual(st_new_acc, 201)
        st_del_unused, _ = self.request_json("DELETE", f"/api/accounts/{new_acc['id']}")
        self.assertEqual(st_del_unused, 200)

        _, dash = self.request_json("GET", "/api/dashboard?month=2026-12")
        self.assertEqual(dash["overview"]["bank_balance_units"], 1_200_000)
        self.assertEqual(dash["overview"]["cash_balance_units"], 137_500)

        # Roll back all 3 transactions
        for tx_id in (tx3["id"], tx1["id"], tx2["id"]):
            self.assertEqual(self.request_json("DELETE", f"/api/transactions/{tx_id}")[0], 200)

        _, dash_after = self.request_json("GET", "/api/dashboard?month=2026-12")
        self.assertEqual(dash_after["overview"]["bank_balance_units"], 1_000_000)
        self.assertEqual(dash_after["overview"]["cash_balance_units"], 100_000)

    def test_04_budget_thresholds_overrides_and_reset(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        cats = db.list_categories("expense", db_path=udb)
        ent = next(c for c in cats if c["name"] == "Entertainment")
        food = next(c for c in cats if c["name"] == "Food and groceries")
        cash = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Cash")

        self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "8.00", "tx_date": "2026-12-04", "category_id": food["id"], "account_id": cash["id"], "description": "Snack"},
        )
        _, b_init = self.request_json("GET", "/api/budgets?month=2026-12")
        init_map = {i["category_name"]: i for i in b_init["items"]}
        self.assertEqual(init_map["Food and groceries"]["status"], "unbudgeted")

        # Set month override -> 80% warning -> 100%+ exceeded -> reset
        self.assertEqual(
            self.request_json("PUT", "/api/budgets", {"month": "2026-12", "entries": [{"category_id": ent["id"], "limit": "20.00"}]})[0],
            200,
        )
        self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "16.50", "tx_date": "2026-12-05", "category_id": ent["id"], "account_id": cash["id"], "description": "Cinema"},
        )
        _, b_warn = self.request_json("GET", "/api/budgets?month=2026-12")
        self.assertEqual(next(i for i in b_warn["items"] if i["category_id"] == ent["id"])["status"], "warning")

        self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "5.00", "tx_date": "2026-12-06", "category_id": ent["id"], "account_id": cash["id"], "description": "Arcade"},
        )
        _, b_exc = self.request_json("GET", "/api/budgets?month=2026-12")
        ent_exc = next(i for i in b_exc["items"] if i["category_id"] == ent["id"])
        self.assertEqual(ent_exc["status"], "exceeded")
        self.assertTrue(ent_exc["is_month_override"])

        st_rst, b_rst = self.request_json("DELETE", "/api/budgets?month=2026-12")
        self.assertEqual(st_rst, 200)
        ent_rst = next(i for i in b_rst["items"] if i["category_id"] == ent["id"])
        self.assertFalse(ent_rst["is_month_override"])
        self.assertEqual(ent_rst["limit_units"], 0)

    def test_05_recurring_idempotent_clamping_older_month_and_auto_post(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        bills = next(c for c in db.list_categories("expense", db_path=udb) if c["name"] == "Bills and subscriptions")
        inc_cat = next(c for c in db.list_categories("income", db_path=udb) if c["name"] == "Salary")
        bank = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Bank Account")

        # Mismatched category kind on recurring item must fail with 400
        st_bad_rec, _ = self.request_json(
            "POST",
            "/api/recurring",
            {"name": "Bad", "tx_type": "expense", "amount": "10.00", "category_id": inc_cat["id"], "account_id": bank["id"]},
        )
        self.assertEqual(st_bad_rec, 400)

        cur_month = db.current_month_str()
        prev_month = db.shift_month(cur_month, -1)

        st_c1, _ = self.request_json(
            "POST",
            "/api/recurring",
            {"name": "Fiber Internet", "tx_type": "expense", "amount": "45.00", "category_id": bills["id"], "account_id": bank["id"], "start_date": f"{prev_month}-01", "day_of_month": 5},
        )
        self.assertEqual(st_c1, 201)

        # Clamping day 31 in Feb 2027
        st_c2, _ = self.request_json(
            "POST",
            "/api/recurring",
            {"name": "Cloud Backup", "tx_type": "expense", "amount": "9.99", "category_id": bills["id"], "account_id": bank["id"], "start_date": "2027-01-15", "day_of_month": 31},
        )
        self.assertEqual(st_c2, 201)

        st_feb, feb_res = self.request_json("POST", "/api/recurring/apply", {"month": "2027-02"})
        self.assertEqual(st_feb, 200)
        cloud_feb = next(a for a in feb_res["applied"] if a["name"] == "Cloud Backup")
        self.assertEqual(cloud_feb["tx_date"], "2027-02-28")

        # Apply 2027-02, cur_month, then prev_month -> last_applied_month stays 2027-02 without regressing
        self.assertEqual(self.request_json("POST", "/api/recurring/apply", {"month": cur_month})[0], 200)
        self.assertEqual(self.request_json("POST", "/api/recurring/apply", {"month": prev_month})[0], 200)
        # Idempotent re-apply skips
        _, dup_res = self.request_json("POST", "/api/recurring/apply", {"month": cur_month})
        self.assertEqual(dup_res["applied_count"], 0)

        _, rec_list = self.request_json("GET", "/api/recurring")
        fiber = next(r for r in rec_list["recurring"] if r["name"] == "Fiber Internet")
        self.assertEqual(fiber["last_applied_month"], "2027-02")

        # Delete cur_month Fiber tx, enable auto_post_recurring -> dashboard posts it idempotently
        _, txs = self.request_json("GET", f"/api/transactions?month={cur_month}")
        fiber_tx = next(t for t in txs["transactions"] if "Fiber Internet" in t["description"])
        self.assertEqual(self.request_json("DELETE", f"/api/transactions/{fiber_tx['id']}")[0], 200)

        _, dash_before = self.request_json("GET", f"/api/dashboard?month={cur_month}")
        self.assertEqual(dash_before["due_recurring_count"], 1)

        self.assertEqual(self.request_json("PUT", "/api/settings", {"auto_post_recurring": True})[0], 200)
        _, dash_after = self.request_json("GET", f"/api/dashboard?month={cur_month}")
        self.assertEqual(dash_after["due_recurring_count"], 0)

        # Sync default budget from recurring active expenses (45.00 + 9.99 = 54.99)
        st_sync, synced = self.request_json("POST", "/api/budgets/sync-recurring", {})
        self.assertEqual(st_sync, 200)
        self.assertEqual(synced["total_planned_units"], 54_990)

    def test_06_goals_debts_payment_and_validation(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        st_g, goal = self.request_json(
            "POST",
            "/api/goals",
            {"name": "Laptop Fund", "target": "1200.00", "current": "300.00", "monthly_contribution": "150.00"},
        )
        self.assertEqual(st_g, 201)
        self.assertEqual(goal["months_remaining"], 6)

        st_c, contrib = self.request_json("POST", f"/api/goals/{goal['id']}/contribute", {"amount": "150.00"})
        self.assertEqual(st_c, 200)
        self.assertEqual(contrib["current_units"], 450_000)
        self.assertEqual(contrib["months_remaining"], 5)

        st_d, debt = self.request_json(
            "POST",
            "/api/debts",
            {"name": "Student Loan", "total": "500.00", "remaining": "200.00", "monthly_payment": "100.00"},
        )
        self.assertEqual(st_d, 201)
        self.assertNotIn("interest_rate", debt)
        # Empty name rejected
        self.assertEqual(self.request_json("PUT", f"/api/debts/{debt['id']}", {"name": "   "})[0], 400)

        # Pay 100 -> 100 remaining; Pay 100 -> 0 remaining & status = paid
        st_p1, d1 = self.request_json("POST", f"/api/debts/{debt['id']}/pay", {"amount": "100.00"})
        self.assertEqual(st_p1, 200)
        self.assertEqual(d1["remaining_units"], 100_000)
        self.assertEqual(d1["status"], "active")
        self.assertNotIn("interest_rate", d1)

        st_p2, d2 = self.request_json("POST", f"/api/debts/{debt['id']}/pay", {"amount": "150.00"})
        self.assertEqual(st_p2, 200)
        self.assertEqual(d2["remaining_units"], 0)
        self.assertEqual(d2["status"], "paid")
        self.assertNotIn("interest_rate", d2)

        st_exp, exported = self.request_json("GET", "/api/export/json")
        self.assertEqual(st_exp, 200)
        self.assertEqual(len(exported["debts"]), 1)
        self.assertNotIn("interest_rate", exported["debts"][0])

    def test_07_demo_seed_analysis_report_csv_formula_and_json_import(self) -> None:
        self.setup_admin("admin", "AdminPass123", currency="EUR")

        st_seed, seed_res = self.request_json("POST", "/api/demo/seed", {})
        self.assertEqual(st_seed, 200)
        self.assertGreater(seed_res["seeded"]["transactions"], 0)

        # Duplicate seed without force rejected
        st_dup, _ = self.request_json("POST", "/api/demo/seed", {})
        self.assertEqual(st_dup, 400)

        # Analysis & Markdown report use dynamic currency (EUR) and Emergency Fund goal
        cur_m = db.current_month_str()
        st_an, an = self.request_json("GET", f"/api/analysis?month={cur_m}")
        self.assertEqual(st_an, 200)
        self.assertEqual(an["currency"], "EUR")
        titles = " ".join(r["title"] for r in an["recommendations"])
        self.assertIn("Emergency Fund ETA", titles)

        st_md, md_text = self.request_text(f"/api/export/report?month={cur_m}")
        self.assertEqual(st_md, 200)
        self.assertIn("EUR", md_text)

        # CSV formula injection escaping
        udb = self.user_db("admin")
        bank = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Bank Account")
        self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "1.00", "tx_date": f"{cur_m}-08", "account_id": bank["id"], "description": "=cmd|'/C calc'!A0"},
        )
        st_csv, csv_text = self.request_text(f"/api/export/csv?month={cur_m}")
        self.assertEqual(st_csv, 200)
        self.assertIn("'=cmd|'/C calc'!A0", csv_text)

        # JSON backup + FK rollback check + legacy *_fils import compatibility
        st_exp, backup = self.request_json("GET", "/api/export/json")
        self.assertEqual(st_exp, 200)
        bad_backup = json.loads(json.dumps(backup))
        bad_backup["budgets"].append({"id": 99999, "month": "default", "category_id": 999999, "limit_units": 1000})
        st_fk, fk_err = self.request_json("POST", "/api/import/json", bad_backup)
        self.assertEqual(st_fk, 400)
        self.assertIn("foreign key", fk_err["error"].lower())

        # Legacy v1 *_fils backup format restores cleanly
        legacy_backup = {
            "version": 1,
            "settings": {"currency": "JOD", "planned_monthly_income_fils": "500000"},
            "accounts": [{"id": 1, "name": "Bank Account", "type": "bank", "initial_balance_fils": 100_000, "is_active": 1, "created_at": ""}],
            "categories": [{"id": 1, "name": "Food", "kind": "expense", "color": "#10b981", "icon": "🛒", "sort_order": 1}],
            "transactions": [{"id": 1, "tx_type": "expense", "amount_fils": 2_500, "tx_date": "2026-12-01", "category_id": 1, "account_id": 1, "description": "Legacy tx"}],
            "budgets": [{"id": 1, "month": "default", "category_id": 1, "limit_fils": 50_000}],
            "goals": [],
            "debts": [],
            "recurring_items": [],
            "category_rules": [],
        }
        st_leg, leg_res = self.request_json("POST", "/api/import/json", legacy_backup)
        self.assertEqual(st_leg, 200)
        self.assertEqual(leg_res["imported"]["transactions"], 1)

    def test_08_validation_headers_csrf_and_categorize(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        cats = db.list_categories("expense", db_path=udb)
        self.assertTrue(any(c["name"] == "Food and groceries" for c in cats))

        st_cat, r1 = self.request_json("GET", "/api/categorize?q=Coffee%20shop&tx_type=expense")
        self.assertEqual(st_cat, 200)
        self.assertEqual(r1["match"]["category_name"], "Food and groceries")

        # Invalid hex color rejected
        st_bad_col, _ = self.request_json(
            "POST", "/api/categories", {"name": "Test", "kind": "expense", "color": "not-a-color"}
        )
        self.assertEqual(st_bad_col, 400)

        # Cross-origin POST rejected with 403
        st_csrf, _ = self.request_json(
            "POST", "/api/goals", {"name": "X", "target": "10"}, headers={"Origin": "https://evil.example"}
        )
        self.assertEqual(st_csrf, 403)

        # Security headers present on index & API
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        resp.read()
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertIn("frame-ancestors 'none'", resp.getheader("Content-Security-Policy") or "")
        self.assertIsNotNone(resp.getheader("Permissions-Policy"))
        conn.close()


class MultiUserAndAuthHardeningTests(BaseFinanceTestCase):
    def _req(self, method: str, path: str, body: dict | None = None, cookie: str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        return resp.status, json.loads(raw) if raw else {}, set_cookie

    def test_09_multiuser_isolation_profile_password_and_admin_controls(self) -> None:
        st, _, admin_cookie_hdr = self._req(
            "POST",
            "/api/auth/setup",
            {"username": "owner", "password": "OwnerPassword1", "display_name": "Owner", "currency": "USD"},
        )
        self.assertEqual(st, 201)
        admin_cookie = admin_cookie_hdr.split(";", 1)[0]

        # Register second user with onboarding data
        st, reg, user_cookie_hdr = self._req(
            "POST",
            "/api/auth/register",
            {
                "username": "sara",
                "password": "SaraPassword1",
                "display_name": "Sara",
                "currency": "GBP",
                "bank_balance": "1500.00",
                "cash_balance": "100.00",
                "monthly_income": "800.00",
                "fixed_bills": [
                    {"name": "Rent", "amount": "250.00", "day_of_month": 1},
                    {"name": "Internet", "amount": "25.00", "day_of_month": 5},
                ],
            },
        )
        self.assertEqual(st, 201)
        user_cookie = user_cookie_hdr.split(";", 1)[0]

        # Sara's ledger is GBP & isolated from owner
        st, sara_dash, _ = self._req("GET", "/api/dashboard", cookie=user_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(sara_dash["currency"], "GBP")
        self.assertEqual(sara_dash["overview"]["total_liquid_units"], 1_600_000)

        st, owner_dash, _ = self._req("GET", "/api/dashboard", cookie=admin_cookie)
        self.assertEqual(st, 200)
        self.assertEqual(owner_dash["currency"], "USD")
        self.assertEqual(owner_dash["overview"]["total_liquid_units"], 0)

        # Non-admin cannot list or delete users
        self.assertEqual(self._req("GET", "/api/users", cookie=user_cookie)[0], 403)
        self.assertEqual(self._req("DELETE", "/api/users/owner", cookie=user_cookie)[0], 403)

        # Profile update
        st_prof, prof, _ = self._req("PUT", "/api/auth/profile", {"display_name": "Sara M."}, cookie=user_cookie)
        self.assertEqual(st_prof, 200)
        self.assertEqual(prof["display_name"], "Sara M.")

        # Password change requires current_password and revokes old token
        st_pw_bad, _, _ = self._req(
            "POST",
            "/api/auth/password",
            {"current_password": "wrong", "new_password": "NewSaraPassword1"},
            cookie=user_cookie,
        )
        self.assertEqual(st_pw_bad, 403)

        st_pw_ok, _, new_cookie_hdr = self._req(
            "POST",
            "/api/auth/password",
            {"current_password": "SaraPassword1", "new_password": "NewSaraPassword1"},
            cookie=user_cookie,
        )
        self.assertEqual(st_pw_ok, 200)
        new_user_cookie = new_cookie_hdr.split(";", 1)[0]

        # Old token invalidated, new token works
        self.assertEqual(self._req("GET", "/api/dashboard", cookie=user_cookie)[0], 401)
        self.assertEqual(self._req("GET", "/api/dashboard", cookie=new_user_cookie)[0], 200)

        # Admin cannot delete self, can delete sara
        self.assertEqual(self._req("DELETE", "/api/users/owner", cookie=admin_cookie)[0], 400)
        self.assertEqual(self._req("DELETE", "/api/users/sara", cookie=admin_cookie)[0], 200)

    def test_10_registration_disabled_max_users_and_rate_limits(self) -> None:
        self.setup_admin("admin", "AdminPass123")

        os.environ["ALLOW_REGISTRATION"] = "0"
        st_closed, _, _ = self._req("POST", "/api/auth/register", {"username": "bob", "password": "Password123"})
        self.assertEqual(st_closed, 403)

        os.environ["ALLOW_REGISTRATION"] = "1"
        os.environ["MAX_USERS"] = "1"
        st_cap, _, _ = self._req("POST", "/api/auth/register", {"username": "bob", "password": "Password123"})
        self.assertEqual(st_cap, 403)

        # Login rate limit -> 10 failures -> 429 on 11th
        os.environ["MAX_USERS"] = "100"
        for _ in range(10):
            st_fail, _, _ = self._req("POST", "/api/auth/login", {"username": "admin", "password": "wrong"})
            self.assertEqual(st_fail, 401)
        st_lim, lim_err, _ = self._req("POST", "/api/auth/login", {"username": "admin", "password": "AdminPass123"})
        self.assertEqual(st_lim, 429)
        self.assertIn("too many", lim_err["error"].lower())

        # Registration rate limit -> 5 attempts -> 429 on 6th
        for i in range(5):
            st_r, _, _ = self._req("POST", "/api/auth/register", {"username": f"user_{i}", "password": "Password123"})
            self.assertEqual(st_r, 201)
        st_r_lim, _, _ = self._req("POST", "/api/auth/register", {"username": "user_extra", "password": "Password123"})
        self.assertEqual(st_r_lim, 429)

    def test_11_env_bootstrap_admin_and_weak_password_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_p = str(Path(tmp) / "boot.db")
            os.environ["ADMIN_USERNAME"] = "boss"
            os.environ["APP_PASSWORD"] = "short"
            with self.assertRaises(ValueError):
                users.init_users(base_db_path=db_p)

            os.environ["APP_PASSWORD"] = "StrongBootPass99"
            users.init_users(base_db_path=db_p)
            u = users.get_user("boss", base_db_path=db_p)
            self.assertIsNotNone(u)
            self.assertTrue(u["is_admin"])
            self.assertTrue(auth.verify_password("StrongBootPass99", u["password_hash"]))


class QARegressionTests(BaseFinanceTestCase):
    def _req(
        self,
        method: str,
        path: str,
        body: dict | str | None = None,
        cookie: str | None = None,
        headers: dict | None = None,
        raw_content_type: str | None = None,
    ):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        req_headers = {}
        payload = None
        if isinstance(body, str):
            payload = body.encode("utf-8")
            req_headers["Content-Type"] = raw_content_type or "text/plain"
        elif body is not None:
            payload = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = raw_content_type or "application/json"
        if cookie:
            req_headers["Cookie"] = cookie
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        resp_headers = dict(resp.getheaders())
        set_cookie = resp.getheader("Set-Cookie")
        conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = raw
        return resp.status, parsed if parsed is not None else {}, set_cookie, resp_headers

    def test_12_qa002_trust_proxy_rightmost_xff_and_lru_eviction(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        # With TRUST_PROXY=0, X-Forwarded-For is ignored -> different XFF shares 127.0.0.1 bucket
        os.environ["TRUST_PROXY"] = "0"
        for i in range(10):
            st, _, _, _ = self._req(
                "POST",
                "/api/auth/login",
                {"username": "admin", "password": "wrong"},
                headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
            )
            self.assertEqual(st, 401)
        st_blk, _, _, _ = self._req(
            "POST",
            "/api/auth/login",
            {"username": "admin", "password": "wrong"},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        self.assertEqual(st_blk, 429)

        # Clear bucket and enable TRUST_PROXY=1
        self.server.rate_buckets.clear()
        os.environ["TRUST_PROXY"] = "1"
        # Spoofed leftmost IP changes, but rightmost valid IP is identical -> hits 429 after 10
        for i in range(10):
            xff = f"10.99.99.{i + 1}, 203.0.113.50" if i < 9 else "203.0.113.50, not-an-ip"
            st, _, _, _ = self._req(
                "POST",
                "/api/auth/login",
                {"username": "admin", "password": "wrong"},
                headers={"X-Forwarded-For": xff},
            )
            self.assertEqual(st, 401)
        st_429, _, _, _ = self._req(
            "POST",
            "/api/auth/login",
            {"username": "admin", "password": "wrong"},
            headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.50"},
        )
        self.assertEqual(st_429, 429)
        # Different rightmost IP still allowed (distinct username avoids per-user throttling)
        st_other, _, _, _ = self._req(
            "POST",
            "/api/auth/login",
            {"username": "other_user", "password": "wrong"},
            headers={"X-Forwarded-For": "203.0.113.50, 203.0.113.51"},
        )
        self.assertEqual(st_other, 401)

        # LRU eviction: cap=3, access IP1, IP2, IP3, refresh IP1, then IP4 -> IP2 evicted
        self.server.rate_buckets.clear()
        with mock.patch.object(pf_app, "RATE_LIMIT_MAX_TRACKED_IPS", 3):
            for ip in ("198.51.100.1", "198.51.100.2", "198.51.100.3", "198.51.100.1", "198.51.100.4"):
                st, _, _, _ = self._req(
                    "POST",
                    "/api/auth/login",
                    {"username": "admin", "password": "wrong"},
                    headers={"X-Forwarded-For": ip},
                )
                self.assertEqual(st, 401)
            keys = list(self.server.rate_buckets["login"].keys())
            self.assertEqual(keys, ["198.51.100.3", "198.51.100.1", "198.51.100.4"])

    def test_13_qa003_concurrent_setup_and_failed_setup_db_cleanup(self) -> None:
        # Failed onboarding during setup must remove created user AND newly created finance.db
        self.assertFalse(Path(self.db_path).exists())
        st_fail, _, _, _ = self._req(
            "POST",
            "/api/auth/setup",
            {"username": "admin", "password": "StrongPass123!", "bank_balance": "not-a-number"},
        )
        self.assertEqual(st_fail, 400)
        self.assertEqual(users.count_users(self.db_path), 0)
        for suffix in ("", "-wal", "-shm"):
            self.assertFalse(Path(self.db_path + suffix).exists())

        # Concurrent /api/auth/setup: exactly 1 succeeds (201), others get 403
        n_threads = 5
        barrier = threading.Barrier(n_threads)
        statuses: list[int] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            barrier.wait()
            st, _, _, _ = self._req(
                "POST",
                "/api/auth/setup",
                {"username": f"admin{idx}", "password": "StrongPass123!"},
            )
            with lock:
                statuses.append(st)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(statuses.count(201), 1, statuses)
        self.assertEqual(statuses.count(403), n_threads - 1, statuses)
        self.assertEqual(users.count_users(self.db_path), 1)

    def test_14_qa004_concurrent_register_max_users_and_last_admin_protection(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        os.environ["MAX_USERS"] = "2"
        n_threads = 5
        barrier = threading.Barrier(n_threads)
        statuses: list[int] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            barrier.wait()
            st, _, _, _ = self._req(
                "POST",
                "/api/auth/register",
                {"username": f"member_{idx}", "password": "MemberPass123"},
            )
            with lock:
                statuses.append(st)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(statuses.count(201), 1, statuses)
        self.assertEqual(statuses.count(403), n_threads - 1, statuses)
        self.assertEqual(users.count_users(self.db_path), 2)

        # Last-admin delete protection
        non_admin = next(u["username"] for u in users.list_users(self.db_path) if not u["is_admin"])
        with self.assertRaises(ValueError):
            users.delete_user("admin", acting_username=non_admin, base_db_path=self.db_path)
        self.assertIsNotNone(users.get_user("admin", base_db_path=self.db_path))

    def test_15_qa005_concurrent_pay_debt_no_lost_updates(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        st_d, debt = self.request_json(
            "POST",
            "/api/debts",
            {"name": "Qard Hasan", "total": "1000.00", "remaining": "1000.00", "monthly_payment": "100.00"},
        )
        self.assertEqual(st_d, 201)
        udb = self.user_db("admin")

        n_threads = 10
        barrier = threading.Barrier(n_threads)
        errors: list[Exception] = []

        def pay_worker() -> None:
            try:
                barrier.wait()
                db.pay_debt(debt["id"], "10.00", db_path=udb)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=pay_worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        debts = db.list_debts(db_path=udb)
        self.assertEqual(debts[0]["remaining_units"], 900_000)

    def test_16_qa006_qa009_partial_updates_and_category_kind_flip(self) -> None:
        self.setup_admin("admin", "AdminPass123", currency="JOD")
        udb = self.user_db("admin")
        cash = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Cash")
        food = next(c for c in db.list_categories("expense", db_path=udb) if c["name"] == "Food and groceries")

        # QA-006: create 3-decimal JOD transaction, switch to 0-decimal JPY, partial update preserves amount_units & category
        st_tx, tx = self.request_json(
            "POST",
            "/api/transactions",
            {
                "tx_type": "expense",
                "amount": "10.555",
                "tx_date": "2026-12-03",
                "category_id": food["id"],
                "account_id": cash["id"],
                "description": "Groceries",
            },
        )
        self.assertEqual(st_tx, 201)
        self.assertEqual(tx["amount_units"], 10_555)

        self.assertEqual(self.request_json("PUT", "/api/settings", {"currency": "JPY"})[0], 200)
        st_upd, upd_tx = self.request_json(
            "PUT",
            f"/api/transactions/{tx['id']}",
            {"description": "Salary bonus wording should not recategorize"},
        )
        self.assertEqual(st_upd, 200)
        self.assertEqual(upd_tx["amount_units"], 10_555)
        self.assertEqual(upd_tx["category_id"], food["id"])

        # QA-009: partial update_category succeeds; kind flip rejected while in use
        st_cat_ok, cat_ok = self.request_json("PUT", f"/api/categories/{food['id']}", {"name": "Groceries & Dining"})
        self.assertEqual(st_cat_ok, 200)
        self.assertEqual(cat_ok["name"], "Groceries & Dining")
        self.assertEqual(cat_ok["kind"], "expense")

        st_flip_bad, _ = self.request_json("PUT", f"/api/categories/{food['id']}", {"kind": "income"})
        self.assertEqual(st_flip_bad, 400)

        # Unused category can flip kind cleanly
        st_new_cat, new_cat = self.request_json("POST", "/api/categories", {"name": "Temp Cat", "kind": "expense"})
        self.assertEqual(st_new_cat, 201)
        st_flip_ok, flipped = self.request_json("PUT", f"/api/categories/{new_cat['id']}", {"kind": "income"})
        self.assertEqual(st_flip_ok, 200)
        self.assertEqual(flipped["kind"], "income")

    def test_17_qa007_qa008_qa010_qa020_budgets_and_month_validation(self) -> None:
        self.setup_admin("admin", "AdminPass123", currency="USD")
        udb = self.user_db("admin")
        cash = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Cash")
        food = next(c for c in db.list_categories("expense", db_path=udb) if c["name"] == "Food and groceries")

        # QA-010: default template vs month override
        self.assertEqual(
            self.request_json("PUT", "/api/budgets", {"month": "default", "entries": [{"category_id": food["id"], "limit": "500.00"}]})[0],
            200,
        )
        self.assertEqual(
            self.request_json("PUT", "/api/budgets", {"month": "2026-12", "entries": [{"category_id": food["id"], "limit": "1000.00"}]})[0],
            200,
        )

        # QA-007: 999.60 / 1000.00 rounds utilization_pct to 100.0% but spent_units <= limit_units -> warning (not exceeded)
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "999.60", "tx_date": "2026-12-05", "category_id": food["id"], "account_id": cash["id"], "description": "Bulk food"},
            )[0],
            201,
        )
        st_b1, b1 = self.request_json("GET", "/api/budgets?month=2026-12")
        self.assertEqual(st_b1, 200)
        food_b1 = next(i for i in b1["items"] if i["category_id"] == food["id"])
        self.assertEqual(food_b1["utilization_pct"], 100.0)
        self.assertEqual(food_b1["status"], "warning")

        # +0.41 -> 1000.01 / 1000.00 -> exceeded
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "0.41", "tx_date": "2026-12-06", "category_id": food["id"], "account_id": cash["id"], "description": "Extra item"},
            )[0],
            201,
        )
        # QA-008: uncategorized expense (e.g. after clearing/deleting category) appears in synthetic Uncategorized row & total_spent_units
        st_uncat_tx, uncat_tx = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "25.00", "tx_date": "2026-12-07", "category_id": food["id"], "account_id": cash["id"], "description": "zzz_no_rule_match"},
        )
        self.assertEqual(st_uncat_tx, 201)
        self.assertEqual(
            self.request_json("PUT", f"/api/transactions/{uncat_tx['id']}", {"category_id": None})[0],
            200,
        )
        _, b2 = self.request_json("GET", "/api/budgets?month=2026-12")
        food_b2 = next(i for i in b2["items"] if i["category_id"] == food["id"])
        self.assertEqual(food_b2["status"], "exceeded")
        uncat = next(i for i in b2["items"] if i["category_id"] is None)
        self.assertEqual(uncat["category_name"], "Uncategorized")
        self.assertEqual(uncat["spent_units"], 25_000)
        self.assertEqual(b2["total_spent_units"], 1_025_010)

        # QA-010: GET /api/budgets?month=default returns default template with 0 spent
        st_def, b_def = self.request_json("GET", "/api/budgets?month=default")
        self.assertEqual(st_def, 200)
        self.assertEqual(b_def["month"], "default")
        self.assertEqual(b_def["month_label"], "Default Template")
        food_def = next(i for i in b_def["items"] if i["category_id"] == food["id"])
        self.assertEqual(food_def["limit_units"], 500_000)
        self.assertEqual(food_def["spent_units"], 0)
        self.assertFalse(food_def["is_month_override"])

        # QA-020: month=default rejected on non-budget endpoints with clean 400
        self.assertEqual(self.request_json("GET", "/api/transactions?month=default")[0], 400)
        self.assertEqual(self.request_json("GET", "/api/dashboard?month=default")[0], 400)
        self.assertEqual(self.request_json("GET", "/api/analysis?month=default")[0], 400)

    def test_18_qa011_import_json_semantic_invariants(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        st_exp, backup = self.request_json("GET", "/api/export/json")
        self.assertEqual(st_exp, 200)

        # Invalid settings rejected
        bad_set = json.loads(json.dumps(backup))
        bad_set["settings"]["auto_post_recurring"] = "yes"
        self.assertEqual(self.request_json("POST", "/api/import/json", bad_set)[0], 400)

        bad_cur = json.loads(json.dumps(backup))
        bad_cur["settings"]["currency"] = "INVALID"
        self.assertEqual(self.request_json("POST", "/api/import/json", bad_cur)[0], 400)

        bad_inc = json.loads(json.dumps(backup))
        bad_inc["settings"]["planned_monthly_income_units"] = -100
        self.assertEqual(self.request_json("POST", "/api/import/json", bad_inc)[0], 400)

        # Invalid transfer (same account or missing to_account_id)
        acc_id = backup["accounts"][0]["id"]
        exp_cat_id = next(c["id"] for c in backup["categories"] if c["kind"] == "expense")
        inc_cat_id = next(c["id"] for c in backup["categories"] if c["kind"] == "income")

        bad_xfer = json.loads(json.dumps(backup))
        bad_xfer["transactions"].append(
            {"id": 1, "tx_type": "transfer", "amount_units": 1000, "tx_date": "2026-12-01", "category_id": None, "account_id": acc_id, "to_account_id": acc_id}
        )
        self.assertEqual(self.request_json("POST", "/api/import/json", bad_xfer)[0], 400)

        # Invalid category kind mismatch on transaction and recurring
        bad_tx_cat = json.loads(json.dumps(backup))
        bad_tx_cat["transactions"].append(
            {"id": 1, "tx_type": "expense", "amount_units": 1000, "tx_date": "2026-12-01", "category_id": inc_cat_id, "account_id": acc_id, "to_account_id": None}
        )
        self.assertEqual(self.request_json("POST", "/api/import/json", bad_tx_cat)[0], 400)

        bad_rec_cat = json.loads(json.dumps(backup))
        bad_rec_cat["recurring_items"].append(
            {"id": 1, "name": "Bad", "tx_type": "income", "amount_units": 1000, "category_id": exp_cat_id, "account_id": acc_id, "day_of_month": 1}
        )
        self.assertEqual(self.request_json("POST", "/api/import/json", bad_rec_cat)[0], 400)

        # Legacy debt with removed field imports cleanly and exports without it
        legacy_debt_ok = json.loads(json.dumps(backup))
        legacy_debt_ok["debts"].append(
            {"id": 1, "name": "Legacy", "total_units": 50_000, "remaining_units": 25_000, "monthly_payment_units": 5_000, "status": "active", "interest_rate": 3.5}
        )
        self.assertEqual(self.request_json("POST", "/api/import/json", legacy_debt_ok)[0], 200)
        _, reexported = self.request_json("GET", "/api/export/json")
        self.assertNotIn("interest_rate", reexported["debts"][0])

    def test_19_qa012_qa013_qa034_qa035_qa039_concurrency_keepalive_cookies_and_hsts(self) -> None:
        st, _, cookie_hdr, _ = self._req(
            "POST",
            "/api/auth/setup",
            {"username": "admin", "password": "AdminPass123"},
        )
        self.assertEqual(st, 201)
        cookie = cookie_hdr.split(";", 1)[0]

        # QA-035: malformed sibling cookie does not break pf_session
        st_sib, _, _, _ = self._req(
            "GET",
            "/api/dashboard",
            cookie=f"bad[cookie]=oops; {cookie}; broken==val",
        )
        self.assertEqual(st_sib, 200)

        # QA-039: rotate_session_secret invalidates prior tokens
        users.rotate_session_secret(self.db_path)
        st_rot, _, _, _ = self._req("GET", "/api/dashboard", cookie=cookie)
        self.assertEqual(st_rot, 401)

        # Re-login under TRUST_PROXY=1 + X-Forwarded-Proto: https -> QA-034 HSTS + Secure cookie
        os.environ["TRUST_PROXY"] = "1"
        st_in, _, https_cookie_hdr, https_headers = self._req(
            "POST",
            "/api/auth/login",
            {"username": "admin", "password": "AdminPass123"},
            headers={"X-Forwarded-Proto": "http, https"},
        )
        self.assertEqual(st_in, 200)
        self.assertIn("Secure", https_cookie_hdr)
        lower_hdrs = {k.lower(): v for k, v in https_headers.items()}
        self.assertEqual(lower_hdrs.get("strict-transport-security"), "max-age=31536000; includeSubDomains")

        # Without TRUST_PROXY=1, HSTS is NOT sent
        os.environ["TRUST_PROXY"] = "0"
        st_h, _, _, plain_headers = self._req(
            "GET",
            "/api/health",
            headers={"X-Forwarded-Proto": "https"},
        )
        self.assertEqual(st_h, 200)
        self.assertNotIn("strict-transport-security", {k.lower() for k in plain_headers})

        # QA-013: HTTP/1.1 keep-alive POST /api/auth/logout with {} then GET /api/health on same socket
        fresh_cookie = https_cookie_hdr.split(";", 1)[0]
        ka_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        ka_conn.request(
            "POST",
            "/api/auth/logout",
            body=b"{}",
            headers={"Content-Type": "application/json", "Cookie": fresh_cookie},
        )
        r1 = ka_conn.getresponse()
        r1.read()
        self.assertEqual(r1.status, 200)

        ka_conn.request("GET", "/api/health")
        r2 = ka_conn.getresponse()
        health_body = json.loads(r2.read().decode("utf-8"))
        self.assertEqual(r2.status, 200)
        self.assertEqual(health_body["status"], "ok")
        ka_conn.close()

        # QA-012: 15 concurrent bad logins -> exactly 10 x 401 and 5 x 429
        self.server.rate_buckets.clear()
        n_threads = 15
        barrier = threading.Barrier(n_threads)
        statuses: list[int] = []
        lock = threading.Lock()

        def login_worker() -> None:
            barrier.wait()
            st_l, _, _, _ = self._req("POST", "/api/auth/login", {"username": "admin", "password": "wrong"})
            with lock:
                statuses.append(st_l)

        threads = [threading.Thread(target=login_worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(statuses.count(401), 10, statuses)
        self.assertEqual(statuses.count(429), 5, statuses)

    def test_20_qa014_qa016_qa017_registration_csrf_and_password_whitespace(self) -> None:
        # QA-017: setup with leading/trailing spaces preserves exact password
        st_s, _, _, _ = self._req(
            "POST",
            "/api/auth/setup",
            {"username": "admin", "password": "  spaced pass  "},
        )
        self.assertEqual(st_s, 201)

        # Stripped password fails; exact spaced password succeeds
        self.assertEqual(
            self._req("POST", "/api/auth/login", {"username": "admin", "password": "spaced pass"})[0],
            401,
        )
        st_ok, _, cookie_hdr, _ = self._req(
            "POST",
            "/api/auth/login",
            {"username": "admin", "password": "  spaced pass  "},
        )
        self.assertEqual(st_ok, 200)
        cookie = cookie_hdr.split(";", 1)[0]

        # Whitespace-only password rejected
        self.assertEqual(
            self._req("POST", "/api/auth/register", {"username": "wsuser", "password": "        "})[0],
            400,
        )

        # QA-014: ALLOW_REGISTRATION=false/no/off blocks public registration
        for val in ("false", "no", "off", "0"):
            os.environ["ALLOW_REGISTRATION"] = val
            st_stat, stat_body, _, _ = self._req("GET", "/api/auth/status")
            self.assertEqual(st_stat, 200)
            self.assertFalse(stat_body["allow_registration"])
            st_reg, _, _, _ = self._req(
                "POST",
                "/api/auth/register",
                {"username": "blocked_user", "password": "Password123"},
            )
            self.assertEqual(st_reg, 403)

        os.environ["ALLOW_REGISTRATION"] = "true"
        self.assertEqual(
            self._req("POST", "/api/auth/register", {"username": "spaced_reg", "password": "  reg pass  "})[0],
            201,
        )
        self.assertEqual(
            self._req("POST", "/api/auth/login", {"username": "spaced_reg", "password": "  reg pass  "})[0],
            200,
        )

        # QA-016: Sec-Fetch-Site: cross-site and scheme mismatch CSRF rejected, missing Host rejected, non-JSON Content-Type rejected
        self.assertEqual(
            self._req(
                "POST",
                "/api/goals",
                {"name": "X", "target": "10"},
                cookie=cookie,
                headers={"Sec-Fetch-Site": "cross-site"},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                "POST",
                "/api/goals",
                {"name": "X", "target": "10"},
                cookie=cookie,
                headers={"Origin": f"https://127.0.0.1:{self.port}"},
            )[0],
            403,
        )
        self.assertEqual(
            self._req(
                "POST",
                "/api/goals",
                json.dumps({"name": "X", "target": "10"}),
                cookie=cookie,
                raw_content_type="text/plain",
            )[0],
            400,
        )

        # Missing Host header over HTTP/1.1 raw socket -> 403
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"POST /api/auth/logout HTTP/1.1\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
            raw_resp = sock.recv(4096).decode("utf-8", errors="replace")
        self.assertIn("403", raw_resp.splitlines()[0])

    def test_21_qa018_qa019_qa021_qa022_qa023_qa024_qa025_edge_cases(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        accounts = db.list_accounts(db_path=udb)
        bank = next(a for a in accounts if a["name"] == "Bank Account")
        cash = next(a for a in accounts if a["name"] == "Cash")

        # QA-018: "1e50" amount -> 400 (not 500), bool ID rejected
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "1e50", "tx_date": "2026-12-01", "account_id": bank["id"]},
            )[0],
            400,
        )
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "10.00", "tx_date": "2026-12-01", "account_id": True},
            )[0],
            400,
        )
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "10.00", "tx_date": "2026-12-01", "account_id": bank["id"], "category_id": True},
            )[0],
            400,
        )
        self.assertEqual(
            self.request_json("PUT", "/api/budgets", {"month": "default", "entries": [{"category_id": True, "limit": "10"}]})[0],
            400,
        )

        # QA-019: very long-horizon goal ETA formats cleanly without ValueError
        st_g, long_goal = self.request_json(
            "POST",
            "/api/goals",
            {"name": "Centuries Goal", "target": "1000000000.00", "current": "0", "monthly_contribution": "0.01"},
        )
        self.assertEqual(st_g, 201)
        self.assertEqual(long_goal["estimated_completion_month"], "")
        self.assertTrue(long_goal["estimated_completion_label"].startswith("> 1000 yr"))

        # QA-025: debt total=0, status=paid with remaining > 0, and remaining=None default
        st_z, z_debt = self.request_json(
            "POST",
            "/api/debts",
            {"name": "Zero Total", "total": "0", "remaining": "50.00"},
        )
        self.assertEqual(st_z, 201)
        self.assertEqual(z_debt["paid_pct"], 0.0)

        self.assertEqual(
            self.request_json(
                "POST",
                "/api/debts",
                {"name": "Bad Paid", "total": "100.00", "remaining": "50.00", "status": "paid"},
            )[0],
            400,
        )
        st_def_rem, def_rem_debt = self.request_json(
            "POST",
            "/api/debts",
            {"name": "Default Rem", "total": "250.00", "remaining": None},
        )
        self.assertEqual(st_def_rem, 201)
        self.assertEqual(def_rem_debt["remaining_units"], 250_000)

        # QA-023 & QA-024: LIKE escaping, CSV leading-space formula neutralization, Markdown | escaping
        st_pipe_cat, pipe_cat = self.request_json(
            "POST",
            "/api/categories",
            {"name": "Food | Dining", "kind": "expense"},
        )
        self.assertEqual(st_pipe_cat, 201)
        cur_m = db.current_month_str()
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "10.00", "tx_date": f"{cur_m}-02", "account_id": bank["id"], "category_id": pipe_cat["id"], "description": "100% legit"},
            )[0],
            201,
        )
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "12.00", "tx_date": f"{cur_m}-03", "account_id": bank["id"], "category_id": pipe_cat["id"], "description": "foo_bar"},
            )[0],
            201,
        )
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "5.00", "tx_date": f"{cur_m}-04", "account_id": bank["id"], "category_id": pipe_cat["id"], "description": "  =SUM(A1)"},
            )[0],
            201,
        )

        _, pct_res = self.request_json("GET", "/api/transactions?q=%25")
        self.assertEqual([t["description"] for t in pct_res["transactions"]], ["100% legit"])

        _, under_res = self.request_json("GET", "/api/transactions?q=foo_bar")
        self.assertEqual([t["description"] for t in under_res["transactions"]], ["foo_bar"])

        _, csv_txt = self.request_text(f"/api/export/csv?month={cur_m}")
        self.assertIn("'=SUM(A1)", csv_txt)
        self.assertEqual(db._csv_safe("  =SUM(A1)"), "'  =SUM(A1)")
        self.assertEqual(db._csv_safe("ok\n+1"), "'ok\n+1")
        self.assertEqual(db._csv_safe("  -1+1"), "'  -1+1")

        _, md_txt = self.request_text(f"/api/export/report?month={cur_m}")
        self.assertIn("Food \\| Dining", md_txt)

        # QA-022: seed_demo_data works after renaming default Bank Account and Cash
        self.assertEqual(self.request_json("PUT", f"/api/accounts/{bank['id']}", {"name": "Primary Checking"})[0], 200)
        self.assertEqual(self.request_json("PUT", f"/api/accounts/{cash['id']}", {"name": "Pocket Wallet"})[0], 200)
        st_seed, seed_res = self.request_json("POST", "/api/demo/seed", {"force": True})
        self.assertEqual(st_seed, 200)
        self.assertGreater(seed_res["seeded"]["transactions"], 0)

        # QA-021: cannot deactivate last active account (400)
        all_active = [a for a in db.list_accounts(db_path=udb) if a["is_active"]]
        for acc in all_active[:-1]:
            self.assertEqual(self.request_json("PUT", f"/api/accounts/{acc['id']}", {"is_active": False})[0], 200)
        self.assertEqual(self.request_json("PUT", f"/api/accounts/{all_active[-1]['id']}", {"is_active": False})[0], 400)

    def test_audit_regression_fixes(self):
        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        acc_id = db.list_accounts(db_path=udb)[0]["id"]

        # 1. Malformed JSON field types return 400 instead of 500
        self.assertEqual(self.request_json("POST", "/api/accounts", {"name": "BadType", "type": 123})[0], 400)
        self.assertEqual(self.request_json("PUT", f"/api/accounts/{acc_id}", {"type": None})[0], 400)
        self.assertEqual(self.request_json("POST", "/api/categories", {"name": "BadKind", "kind": 123})[0], 400)
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": 123, "amount": "10", "tx_date": "2026-01-01", "account_id": acc_id},
            )[0],
            400,
        )
        st_tx, created_tx = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "10", "tx_date": "2026-01-01", "account_id": acc_id},
        )
        self.assertEqual(st_tx, 201)
        self.assertEqual(self.request_json("PUT", f"/api/transactions/{created_tx['id']}", {"tx_type": None})[0], 400)

        self.assertEqual(self.request_json("POST", "/api/debts", {"name": "D1", "total": "100", "status": 123})[0], 400)
        st_d, created_d = self.request_json("POST", "/api/debts", {"name": "D1", "total": "100"})
        self.assertEqual(st_d, 201)
        self.assertEqual(self.request_json("PUT", f"/api/debts/{created_d['id']}", {"status": None})[0], 400)

        self.assertEqual(
            self.request_json(
                "POST",
                "/api/recurring",
                {"name": "R1", "tx_type": 123, "amount": "10", "account_id": acc_id, "day_of_month": 1},
            )[0],
            400,
        )
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/recurring",
                {"name": "R1", "tx_type": "expense", "amount": "10", "account_id": acc_id, "day_of_month": []},
            )[0],
            400,
        )
        st_r, created_r = self.request_json(
            "POST",
            "/api/recurring",
            {"name": "R1", "tx_type": "expense", "amount": "10", "account_id": acc_id, "day_of_month": 5},
        )
        self.assertEqual(st_r, 201)
        self.assertEqual(self.request_json("PUT", f"/api/recurring/{created_r['id']}", {"tx_type": None})[0], 400)
        self.assertEqual(self.request_json("PUT", f"/api/recurring/{created_r['id']}", {"day_of_month": {}})[0], 400)
        self.assertEqual(self.request_json("PUT", f"/api/recurring/{created_r['id']}", {"start_date": 123})[0], 400)

        # 2. Malformed import_json list elements return 400 instead of 500
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/import/json",
                {
                    "accounts": [123],
                    "categories": [],
                    "transactions": [],
                    "budgets": [],
                    "goals": [],
                    "debts": [],
                    "recurring_items": [],
                },
            )[0],
            400,
        )

        # 3. Overflow protection in contribute_goal and reconcile_account_balance
        st_g, max_goal = self.request_json(
            "POST",
            "/api/goals",
            {"name": "Max Goal", "target": "9000000000000.00", "current": "9000000000000.00"},
        )
        self.assertEqual(st_g, 201)
        self.assertEqual(self.request_json("POST", f"/api/goals/{max_goal['id']}/contribute", {"amount": "1.00"})[0], 400)

        # Create negative transaction so reconciling to MAX_MAJOR_AMOUNT would exceed MAX_AMOUNT_UNITS
        self.assertEqual(
            self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "100.00", "tx_date": "2026-01-02", "account_id": acc_id},
            )[0],
            201,
        )
        st_rec_ovf, rec_ovf = self.request_json(
            "POST", f"/api/accounts/{acc_id}/reconcile", {"balance": "9000000000000.00"}
        )
        self.assertEqual(st_rec_ovf, 400)
        self.assertIn("maximum supported value", rec_ovf["error"].lower())

        # 4. Atomic PUT /api/settings does not partially commit on error
        _, before_settings = self.request_json("GET", "/api/settings")
        self.assertEqual(before_settings["currency"], "USD")
        self.assertEqual(
            self.request_json("PUT", "/api/settings", {"currency": "EUR", "planned_monthly_income": "not-a-number"})[0],
            400,
        )
        _, after_settings = self.request_json("GET", "/api/settings")
        self.assertEqual(after_settings["currency"], "USD")

        # 5. users.init_users succeeds when base_db_path is an empty 0-byte file
        with tempfile.TemporaryDirectory() as td:
            empty_db = Path(td) / "empty_finance.db"
            empty_db.touch()
            users.init_users(str(empty_db))
            self.assertTrue(users.get_session_secret(str(empty_db)))

    def test_22_qa001_login_ip_refund_and_per_username_throttling(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        st_reg, _, _, _ = self._req(
            "POST",
            "/api/auth/register",
            {"username": "usera", "password": "UserAPass123"},
        )
        self.assertEqual(st_reg, 201)
        self.server.rate_buckets.clear()

        # 9 failed logins on admin from same IP
        for _ in range(9):
            st, _, _, _ = self._req("POST", "/api/auth/login", {"username": "admin", "password": "wrong"})
            self.assertEqual(st, 401)

        # 1 valid login on userA from same IP -> succeeds and refunds its IP slot
        st_ok, _, _, _ = self._req("POST", "/api/auth/login", {"username": "usera", "password": "UserAPass123"})
        self.assertEqual(st_ok, 200)

        # 1st more failed login on admin (10th IP slot) -> 401; 2nd more -> hits 429
        self.assertEqual(
            self._req("POST", "/api/auth/login", {"username": "admin", "password": "wrong"})[0],
            401,
        )
        self.assertEqual(
            self._req("POST", "/api/auth/login", {"username": "admin", "password": "wrong"})[0],
            429,
        )

        # Per-username throttling across distinct IPs
        self.server.rate_buckets.clear()
        os.environ["TRUST_PROXY"] = "1"
        for i in range(10):
            st, _, _, _ = self._req(
                "POST",
                "/api/auth/login",
                {"username": "admin", "password": "wrong"},
                headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
            )
            self.assertEqual(st, 401)

        # 11th attempt on admin from a fresh IP -> 429 even with valid password
        st_user_lim, _, _, _ = self._req(
            "POST",
            "/api/auth/login",
            {"username": "admin", "password": "AdminPass123"},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        self.assertEqual(st_user_lim, 429)

        # Different user from another IP is unaffected
        st_usera, _, _, _ = self._req(
            "POST",
            "/api/auth/login",
            {"username": "usera", "password": "UserAPass123"},
            headers={"X-Forwarded-For": "198.51.100.100"},
        )
        self.assertEqual(st_usera, 200)

    def test_23_qa002_qa003_number_parsing_and_int64_id_validation(self) -> None:
        # QA-002 unit checks
        with self.assertRaises(ValueError):
            db.amount_to_units("10,50", decimals=2)
        with self.assertRaises(ValueError):
            db.amount_to_units("1,2,3", decimals=2)
        self.assertEqual(db.amount_to_units("1,250.50", decimals=2), 1_250_500)

        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        bank = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Bank Account")

        # QA-002 HTTP checks
        for bad_amt in ("10,50", "1,2,3"):
            st_bad, _ = self.request_json(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": bad_amt, "tx_date": "2026-12-01", "account_id": bank["id"]},
            )
            self.assertEqual(st_bad, 400)
        st_good, good_tx = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "1,250.50", "tx_date": "2026-12-01", "account_id": bank["id"]},
        )
        self.assertEqual(st_good, 201)
        self.assertEqual(good_tx["amount_units"], 1_250_500)

        # QA-003 >= 2^63 IDs in path/query/rule return 400 (not 500)
        overflow_id = str(1 << 63)
        for method, path, body in (
            ("POST", f"/api/accounts/{overflow_id}/reconcile", {"balance": "10.00"}),
            ("POST", f"/api/goals/{overflow_id}/contribute", {"amount": "10.00"}),
            ("POST", f"/api/debts/{overflow_id}/pay", {"amount": "10.00"}),
            ("PUT", f"/api/transactions/{overflow_id}", {"description": "x"}),
            ("DELETE", f"/api/transactions/{overflow_id}", None),
            ("DELETE", f"/api/rules/{overflow_id}", None),
            ("GET", f"/api/transactions?category_id={overflow_id}", None),
            ("GET", f"/api/export/csv?account_id={overflow_id}", None),
            ("POST", "/api/rules", {"keyword": "ovfkw", "category_id": 1 << 63}),
        ):
            st, _ = self.request_json(method, path, body)
            self.assertEqual(st, 400, f"{method} {path} returned {st}")

        # Float category_id in /api/rules rejected with 400
        self.assertEqual(
            self.request_json("POST", "/api/rules", {"keyword": "floatkw", "category_id": 1.5})[0],
            400,
        )

        # Non-numeric query ID returns clean 400 without raw int() traceback text
        st_q, err_q = self.request_json("GET", "/api/transactions?category_id=abc")
        self.assertEqual(st_q, 400)
        self.assertIn("invalid category_id", err_q["error"].lower())
        self.assertNotIn("invalid literal", err_q["error"].lower())

    def test_24_qa005_qa006_qa007_qa008_proxy_host_content_type_reg_bootstrap(self) -> None:
        # QA-008: APP_PASSWORD whitespace-only rejected; leading/trailing spaces preserved on bootstrap
        with tempfile.TemporaryDirectory() as tmp:
            ws_db = str(Path(tmp) / "ws_boot.db")
            os.environ["ADMIN_USERNAME"] = "bootadmin"
            os.environ["APP_PASSWORD"] = "        "
            with self.assertRaises(ValueError):
                users.init_users(base_db_path=ws_db)

            os.environ["APP_PASSWORD"] = "  boot pass  "
            users.init_users(base_db_path=ws_db)
            u = users.get_user("bootadmin", base_db_path=ws_db)
            self.assertIsNotNone(u)
            self.assertFalse(auth.verify_password("boot pass", u["password_hash"]))
            self.assertTrue(auth.verify_password("  boot pass  ", u["password_hash"]))

        os.environ.pop("APP_PASSWORD", None)
        os.environ.pop("ADMIN_USERNAME", None)

        # QA-007: Default ALLOW_REGISTRATION when unset is 0
        os.environ.pop("ALLOW_REGISTRATION", None)
        st_stat, stat_body, _, _ = self._req("GET", "/api/auth/status")
        self.assertEqual(st_stat, 200)
        self.assertFalse(stat_body["allow_registration"])

        st_s, _, admin_cookie_hdr, _ = self._req(
            "POST",
            "/api/auth/setup",
            {"username": "admin", "password": "AdminPass123"},
        )
        self.assertEqual(st_s, 201)
        admin_cookie = admin_cookie_hdr.split(";", 1)[0]

        # Unauthenticated registration blocked under default ALLOW_REGISTRATION=0
        self.assertEqual(
            self._req("POST", "/api/auth/register", {"username": "anon_reg", "password": "Password123"})[0],
            403,
        )

        # Authenticated admin calling /api/auth/register under ALLOW_REGISTRATION=0 does NOT get Set-Cookie
        st_adm_reg, adm_reg_body, adm_reg_cookie, _ = self._req(
            "POST",
            "/api/auth/register",
            {"username": "managed_u", "password": "Password123"},
            cookie=admin_cookie,
        )
        self.assertEqual(st_adm_reg, 201)
        self.assertFalse(adm_reg_body["authenticated"])
        self.assertIsNone(adm_reg_cookie)

        # QA-005: TRUSTED_PROXIES narrows trusted proxy CIDRs + multi-hop XFF walking
        self.server.rate_buckets.clear()
        os.environ["TRUST_PROXY"] = "1"
        os.environ["TRUSTED_PROXIES"] = "127.0.0.1/32, 10.10.0.0/16"
        for i in range(10):
            # Walk right-to-left skipping trusted 10.10.x.x -> client IP is 198.51.100.77
            st_p, _, _, _ = self._req(
                "POST",
                "/api/auth/login",
                {"username": f"probe_{i}", "password": "wrong"},
                headers={"X-Forwarded-For": f"198.51.100.77, 10.10.0.{i + 1}"},
            )
            self.assertEqual(st_p, 401)
        self.assertEqual(
            self._req(
                "POST",
                "/api/auth/login",
                {"username": "probe_extra", "password": "wrong"},
                headers={"X-Forwarded-For": "198.51.100.77, 10.10.9.9"},
            )[0],
            429,
        )

        # Narrowing TRUSTED_PROXIES to exclude 127.0.0.1 ignores XFF from local peer
        self.server.rate_buckets.clear()
        os.environ["TRUSTED_PROXIES"] = "10.10.0.0/16"
        for i in range(10):
            self.assertEqual(
                self._req(
                    "POST",
                    "/api/auth/login",
                    {"username": f"local_{i}", "password": "wrong"},
                    headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
                )[0],
                401,
            )
        self.assertEqual(
            self._req(
                "POST",
                "/api/auth/login",
                {"username": "local_extra", "password": "wrong"},
                headers={"X-Forwarded-For": "198.51.100.250"},
            )[0],
            429,
        )
        os.environ["TRUST_PROXY"] = "0"
        os.environ.pop("TRUSTED_PROXIES", None)

        # QA-006: ALLOWED_HOSTS rejects mismatched Host with 403 and allows configured Host
        self.assertEqual(
            self._req("GET", "/api/health", headers={"Host": "evil.example"})[0],
            403,
        )
        os.environ["ALLOWED_HOSTS"] = "finance.example.com"
        self.assertEqual(
            self._req("GET", "/api/health", headers={"Host": "evil.example"})[0],
            403,
        )
        self.assertEqual(
            self._req("GET", "/api/health", headers={"Host": "finance.example.com:8085"})[0],
            200,
        )
        os.environ.pop("ALLOWED_HOSTS", None)

        # QA-006: non-empty body without Content-Type returns 400
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            "/api/goals",
            body=b'{"name":"NoCT","target":"10"}',
            headers={"Cookie": admin_cookie},
        )
        resp_no_ct = conn.getresponse()
        raw_no_ct = json.loads(resp_no_ct.read().decode("utf-8"))
        conn.close()
        self.assertEqual(resp_no_ct.status, 400)
        self.assertIn("content-type", raw_no_ct["error"].lower())

    def test_25_qa009_qa010_qa011_tx_date_recurring_detach_and_currency_requantize(self) -> None:
        self.setup_admin("admin", "AdminPass123", currency="JOD")
        udb = self.user_db("admin")
        bank = next(a for a in db.list_accounts(db_path=udb) if a["name"] == "Bank Account")
        bills = next(c for c in db.list_categories("expense", db_path=udb) if c["name"] == "Bills and subscriptions")

        # QA-009: update_transaction rejects null/empty/whitespace tx_date
        st_tx, tx = self.request_json(
            "POST",
            "/api/transactions",
            {"tx_type": "expense", "amount": "10.555", "tx_date": "2026-11-05", "category_id": bills["id"], "account_id": bank["id"], "description": "Sub-unit test"},
        )
        self.assertEqual(st_tx, 201)
        for bad_date in (None, "", "   "):
            st_d, err_d = self.request_json("PUT", f"/api/transactions/{tx['id']}", {"tx_date": bad_date})
            self.assertEqual(st_d, 400)
            self.assertIn("date", err_d["error"].lower())

        # QA-010: changing tx_type on a recurring-linked tx detaches recurring_id and recalculates last_applied_month
        st_rec, rec = self.request_json(
            "POST",
            "/api/recurring",
            {"name": "Fiber", "tx_type": "expense", "amount": "5.555", "category_id": bills["id"], "account_id": bank["id"], "start_date": "2026-10-01", "day_of_month": 5},
        )
        self.assertEqual(st_rec, 201)
        self.assertEqual(self.request_json("POST", "/api/recurring/apply", {"month": "2026-11"})[0], 200)
        _, dec_app = self.request_json("POST", "/api/recurring/apply", {"month": "2026-12"})
        dec_tx_id = dec_app["applied"][0]["id"]

        _, rec_before = self.request_json("GET", "/api/recurring")
        self.assertEqual(next(r for r in rec_before["recurring"] if r["id"] == rec["id"])["last_applied_month"], "2026-12")

        st_flip, flipped_tx = self.request_json(
            "PUT",
            f"/api/transactions/{dec_tx_id}",
            {"tx_type": "income"},
        )
        self.assertEqual(st_flip, 200)
        self.assertIsNone(flipped_tx["recurring_id"])

        _, rec_after = self.request_json("GET", "/api/recurring")
        self.assertEqual(next(r for r in rec_after["recurring"] if r["id"] == rec["id"])["last_applied_month"], "2026-11")

        # QA-011: Currency switch sub_unit_drift_warning and requantize=True scaling across tables
        self.assertEqual(self.request_json("PUT", "/api/settings", {"planned_monthly_income": "200.555"})[0], 200)
        self.assertEqual(self.request_json("PUT", "/api/budgets", {"month": "default", "entries": [{"category_id": bills["id"], "limit": "25.555"}]})[0], 200)
        st_g, g = self.request_json("POST", "/api/goals", {"name": "G", "target": "100.555", "current": "10.555", "monthly_contribution": "5.555"})
        self.assertEqual(st_g, 201)
        st_d, d = self.request_json("POST", "/api/debts", {"name": "D", "total": "50.555", "remaining": "20.555", "monthly_payment": "5.555"})
        self.assertEqual(st_d, 201)

        # Switch JOD -> USD without requantize -> drift warning True & units preserved
        st_sw1, sw1 = self.request_json("PUT", "/api/settings", {"currency": "USD"})
        self.assertEqual(st_sw1, 200)
        self.assertTrue(sw1["sub_unit_drift_warning"])
        tx_after_sw1 = next(t for t in self.request_json("GET", "/api/transactions")[1]["transactions"] if t["id"] == tx["id"])
        self.assertEqual(tx_after_sw1["amount_units"], 10_555)

        # Switch back to JOD then to USD with requantize=True -> rounds to 2-decimal (10-unit) boundaries
        self.assertEqual(self.request_json("PUT", "/api/settings", {"currency": "JOD"})[0], 200)
        st_sw2, sw2 = self.request_json("PUT", "/api/settings", {"currency": "USD", "requantize": True})
        self.assertEqual(st_sw2, 200)
        self.assertFalse(sw2["sub_unit_drift_warning"])
        self.assertEqual(sw2["planned_monthly_income_units"], 200_560)

        tx_after_req = next(t for t in self.request_json("GET", "/api/transactions")[1]["transactions"] if t["id"] == tx["id"])
        self.assertEqual(tx_after_req["amount_units"], 10_560)
        g_after_req = next(item for item in self.request_json("GET", "/api/goals")[1]["goals"] if item["id"] == g["id"])
        self.assertEqual(g_after_req["target_units"], 100_560)
        d_after_req = next(item for item in self.request_json("GET", "/api/debts")[1]["debts"] if item["id"] == d["id"])
        self.assertEqual(d_after_req["total_units"], 50_560)
        r_after_req = next(item for item in self.request_json("GET", "/api/recurring")[1]["recurring"] if item["id"] == rec["id"])
        self.assertEqual(r_after_req["amount_units"], 5_560)

        # Switching JOD -> USD when no sub-unit remainders exist gives sub_unit_drift_warning=False
        self.assertEqual(self.request_json("PUT", "/api/settings", {"currency": "JOD"})[0], 200)
        st_sw3, sw3 = self.request_json("PUT", "/api/settings", {"currency": "USD"})
        self.assertEqual(st_sw3, 200)
        self.assertFalse(sw3["sub_unit_drift_warning"])

    def test_26_qa012_qa014_qa015_import_migrations_and_archived_accounts(self) -> None:
        self.setup_admin("admin", "AdminPass123")
        udb = self.user_db("admin")
        _, backup = self.request_json("GET", "/api/export/json")

        # QA-012: 0 active accounts rejected
        no_active = json.loads(json.dumps(backup))
        for a in no_active["accounts"]:
            a["is_active"] = 0
        self.assertEqual(self.request_json("POST", "/api/import/json", no_active)[0], 400)

        # QA-012: 0-remaining active debt rejected
        zero_rem_active = json.loads(json.dumps(backup))
        zero_rem_active["debts"] = [
            {"id": 1, "name": "BadDebt", "total_units": 10_000, "remaining_units": 0, "monthly_payment_units": 1_000, "status": "active"}
        ]
        self.assertEqual(self.request_json("POST", "/api/import/json", zero_rem_active)[0], 400)

        # QA-012: transfer with recurring_id rejected
        acc1, acc2 = backup["accounts"][0]["id"], backup["accounts"][1]["id"]
        exp_cat = next(c["id"] for c in backup["categories"] if c["kind"] == "expense")
        xfer_rec = json.loads(json.dumps(backup))
        xfer_rec["recurring_items"] = [
            {"id": 1, "name": "R", "tx_type": "expense", "amount_units": 1_000, "category_id": exp_cat, "account_id": acc1, "day_of_month": 1}
        ]
        xfer_rec["transactions"] = [
            {"id": 1, "tx_type": "transfer", "amount_units": 1_000, "tx_date": "2026-12-01", "category_id": None, "account_id": acc1, "to_account_id": acc2, "recurring_id": 1}
        ]
        self.assertEqual(self.request_json("POST", "/api/import/json", xfer_rec)[0], 400)

        # QA-012: import_json recomputes recurring_items.last_applied_month
        recomp = json.loads(json.dumps(backup))
        recomp["recurring_items"] = [
            {"id": 1, "name": "R", "tx_type": "expense", "amount_units": 1_000, "category_id": exp_cat, "account_id": acc1, "day_of_month": 1, "last_applied_month": "2020-01"}
        ]
        recomp["transactions"] = [
            {"id": 1, "tx_type": "expense", "amount_units": 1_000, "tx_date": "2026-11-01", "category_id": exp_cat, "account_id": acc1, "to_account_id": None, "recurring_id": 1}
        ]
        self.assertEqual(self.request_json("POST", "/api/import/json", recomp)[0], 200)
        _, rec_after_imp = self.request_json("GET", "/api/recurring")
        self.assertEqual(rec_after_imp["recurring"][0]["last_applied_month"], "2026-11")

        # QA-014: legacy v1 DB migration (PRAGMA user_version=2, indexes created, debts.interest_rate dropped)
        with tempfile.TemporaryDirectory() as tmp:
            v1_db = str(Path(tmp) / "legacy_v1.db")
            conn = sqlite3.connect(v1_db)
            conn.executescript(
                """
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO settings VALUES ('currency', 'USD'), ('planned_monthly_income_fils', '100000');
                CREATE TABLE accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, type TEXT NOT NULL, initial_balance_fils INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT '');
                INSERT INTO accounts (name, type, initial_balance_fils, is_active) VALUES ('Bank', 'bank', 50000, 1);
                CREATE TABLE categories (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, color TEXT NOT NULL DEFAULT '#10b981', icon TEXT NOT NULL DEFAULT '•', sort_order INTEGER NOT NULL DEFAULT 0);
                INSERT INTO categories (name, kind) VALUES ('Food', 'expense');
                CREATE TABLE recurring_items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, tx_type TEXT NOT NULL, amount_fils INTEGER NOT NULL, category_id INTEGER, account_id INTEGER NOT NULL, day_of_month INTEGER NOT NULL DEFAULT 1, is_active INTEGER NOT NULL DEFAULT 1, last_applied_month TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '');
                CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_type TEXT NOT NULL, amount_fils INTEGER NOT NULL, tx_date TEXT NOT NULL, category_id INTEGER, account_id INTEGER NOT NULL, to_account_id INTEGER, description TEXT NOT NULL DEFAULT '', recurring_id INTEGER, created_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE budgets (id INTEGER PRIMARY KEY AUTOINCREMENT, month TEXT NOT NULL, category_id INTEGER NOT NULL, limit_fils INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE goals (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'Savings', target_fils INTEGER NOT NULL, current_fils INTEGER NOT NULL DEFAULT 0, monthly_contribution_fils INTEGER NOT NULL DEFAULT 0, deadline TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE debts (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, total_fils INTEGER NOT NULL, remaining_fils INTEGER NOT NULL, monthly_payment_fils INTEGER NOT NULL DEFAULT 0, interest_rate REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active', notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '');
                CREATE TABLE category_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, keyword TEXT NOT NULL UNIQUE, category_id INTEGER NOT NULL);
                """
            )
            conn.commit()
            conn.close()

            db.ensure_schema_migrated(v1_db)
            db.ensure_schema_migrated(v1_db)  # Cached fast path

            check = sqlite3.connect(v1_db)
            self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
            idxs = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            self.assertIn("idx_tx_date_type", idxs)
            self.assertIn("idx_recurring_account_active", idxs)
            debt_cols = {r[1] for r in check.execute("PRAGMA table_info(debts)").fetchall()}
            self.assertNotIn("interest_rate", debt_cols)
            self.assertIn("total_units", debt_cols)
            rec_cols = {r[1] for r in check.execute("PRAGMA table_info(recurring_items)").fetchall()}
            self.assertIn("start_date", rec_cols)
            inc_val = check.execute("SELECT value FROM settings WHERE key = 'planned_monthly_income_units'").fetchone()
            self.assertEqual(inc_val[0], "100000")
            check.close()

        # QA-015: archived accounts rejected for new tx/recurring and skipped in apply_due_recurring
        cash = next(a for a in db.list_accounts(db_path=udb) if a["name"] != "Bank Account")
        st_rec, arch_rec = self.request_json(
            "POST",
            "/api/recurring",
            {"name": "ArchRec", "tx_type": "expense", "amount": "15.00", "category_id": exp_cat, "account_id": cash["id"], "day_of_month": 1},
        )
        self.assertEqual(st_rec, 201)
        self.assertEqual(self.request_json("PUT", f"/api/accounts/{cash['id']}", {"is_active": False})[0], 200)

        self.assertEqual(
            self.request_json("POST", "/api/transactions", {"tx_type": "expense", "amount": "5.00", "tx_date": "2026-12-05", "account_id": cash["id"]})[0],
            400,
        )
        self.assertEqual(
            self.request_json("POST", "/api/recurring", {"name": "BlockedRec", "tx_type": "expense", "amount": "5.00", "account_id": cash["id"], "day_of_month": 1})[0],
            400,
        )
        self.assertEqual(
            self.request_json("PUT", f"/api/recurring/{arch_rec['id']}", {"amount": "20.00"})[0],
            400,
        )

        st_app, app_res = self.request_json("POST", "/api/recurring/apply", {"month": "2027-03"})
        self.assertEqual(st_app, 200)
        self.assertFalse(any(a["recurring_id"] == arch_rec["id"] for a in app_res["applied"]))
        _, dash_mar = self.request_json("GET", "/api/dashboard?month=2027-03")
        self.assertEqual(dash_mar["due_recurring_count"], 0)

    def test_27_qa021_qa025_qa026_qa027_qa029_qa039_qa042_and_secondary_crud(self) -> None:
        # QA-025: empty pf_session= does not shadow subsequent valid token
        self.assertEqual(auth.extract_session_cookie("pf_session=; pf_session=valid_tok_123"), "valid_tok_123")

        # QA-042 / QA-030: load_demo=True on setup
        st_s, _, admin_cookie_hdr, setup_hdrs = self._req(
            "POST",
            "/api/auth/setup",
            {"username": "admin", "password": "AdminPass123", "load_demo": True},
        )
        self.assertEqual(st_s, 201)
        admin_cookie = admin_cookie_hdr.split(";", 1)[0]
        # QA-039: CSP includes object-src 'none'
        self.assertIn("object-src 'none'", setup_hdrs.get("Content-Security-Policy", ""))

        # Live request with empty pf_session= shadowing test
        st_shadow, _, _, _ = self._req("GET", "/api/dashboard", cookie=f"pf_session=; {admin_cookie}")
        self.assertEqual(st_shadow, 200)

        # QA-039: public_user omits internal fields across API responses
        sample_pub = users.public_user(users.get_user("admin", base_db_path=self.db_path))
        for hidden in ("db_filename", "token_version", "password_hash"):
            self.assertNotIn(hidden, sample_pub)
        st_users, users_body, _, _ = self._req("GET", "/api/users", cookie=admin_cookie)
        self.assertEqual(st_users, 200)
        for u in users_body["users"]:
            for hidden in ("db_filename", "token_version", "password_hash"):
                self.assertNotIn(hidden, u)

        # QA-021: filtered /api/export/csv
        udb = self.user_db("admin")
        accounts = db.list_accounts(db_path=udb)
        bank = next(a for a in accounts if a["name"] == "Bank Account")
        cash = next(a for a in accounts if a["name"] == "Cash")
        food = next(c for c in db.list_categories("expense", db_path=udb) if c["name"] == "Food and groceries")
        cur_m = db.current_month_str()
        self.assertEqual(
            self._req(
                "POST",
                "/api/transactions",
                {"tx_type": "expense", "amount": "19.25", "tx_date": f"{cur_m}-09", "category_id": food["id"], "account_id": cash["id"], "description": "UniqueFilterMatchToken"},
                cookie=admin_cookie,
            )[0],
            201,
        )
        st_csv, csv_filtered, _, _ = self._req(
            "GET",
            f"/api/export/csv?month={cur_m}&tx_type=expense&category_id={food['id']}&account_id={cash['id']}&q=UniqueFilterMatchToken",
            cookie=admin_cookie,
        )
        self.assertEqual(st_csv, 200)
        csv_lines = [ln for ln in csv_filtered.strip().splitlines() if ln]
        self.assertEqual(len(csv_lines), 2)
        self.assertIn("UniqueFilterMatchToken", csv_lines[1])

        # QA-026: create_user rollback on db.init_db failure + validate_onboarding_payload
        with self.assertRaises(ValueError):
            db.validate_onboarding_payload({"bank_balance": "not-a-number"})
        with mock.patch.object(db, "init_db", side_effect=RuntimeError("simulated init failure")):
            with self.assertRaises(RuntimeError):
                users.create_user("rollback_u", "Password123", base_db_path=self.db_path)
        self.assertIsNone(users.get_user("rollback_u", base_db_path=self.db_path))
        self.assertFalse((Path(self.db_path).parent / "users" / "rollback_u.db").exists())

        # QA-027: 16 KB auth body cap returns 413; Transfer-Encoding: chunked returns 501; duplicate Content-Length returns 400
        big_pw = "a" * 17_000
        self.assertEqual(
            self._req("POST", "/api/auth/login", {"username": "admin", "password": big_pw})[0],
            413,
        )
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                f"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n0\r\n\r\n".encode("ascii")
            )
            te_resp = sock.recv(4096).decode("utf-8", errors="replace")
        self.assertIn("501", te_resp.splitlines()[0])

        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(
                f"POST /api/auth/login HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: application/json\r\nContent-Length: 2\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}".encode("ascii")
            )
            dup_cl_resp = sock.recv(4096).decode("utf-8", errors="replace")
        self.assertIn("400", dup_cl_resp.splitlines()[0])

        # QA-029: strict boolean parsing
        self.assertEqual(self._req("PUT", "/api/settings", {"auto_post_recurring": "yes"}, cookie=admin_cookie)[0], 400)
        self.assertEqual(self._req("PUT", f"/api/accounts/{bank['id']}", {"is_active": "maybe"}, cookie=admin_cookie)[0], 400)
        self.assertEqual(self._req("PUT", "/api/settings", {"auto_post_recurring": "true"}, cookie=admin_cookie)[0], 200)

        # Static path traversal returns 404
        for trav in ("/../app.py", "/static/../db.py", "/%2e%2e/app.py"):
            self.assertEqual(self._req("GET", trav)[0], 404)

        # Secondary CRUD routes: rules, DELETE routes, POST /api/users, MAX_USERS=0, register load_demo=True
        st_rules, rules_before, _, _ = self._req("GET", "/api/rules", cookie=admin_cookie)
        self.assertEqual(st_rules, 200)
        self.assertGreater(len(rules_before["rules"]), 0)

        st_rule_c, rule_c, _, _ = self._req("POST", "/api/rules", {"keyword": "boba_tea", "category_id": food["id"]}, cookie=admin_cookie)
        self.assertEqual(st_rule_c, 201)
        self.assertEqual(self._req("DELETE", f"/api/rules/{rule_c['id']}", cookie=admin_cookie)[0], 200)

        st_g, g_del, _, _ = self._req("POST", "/api/goals", {"name": "DelGoal", "target": "50.00"}, cookie=admin_cookie)
        self.assertEqual(st_g, 201)
        self.assertEqual(self._req("DELETE", f"/api/goals/{g_del['id']}", cookie=admin_cookie)[0], 200)

        st_d, d_del, _, _ = self._req("POST", "/api/debts", {"name": "DelDebt", "total": "50.00"}, cookie=admin_cookie)
        self.assertEqual(st_d, 201)
        self.assertEqual(self._req("DELETE", f"/api/debts/{d_del['id']}", cookie=admin_cookie)[0], 200)

        st_r, r_del, _, _ = self._req("POST", "/api/recurring", {"name": "DelRec", "tx_type": "expense", "amount": "5.00", "category_id": food["id"], "account_id": bank["id"]}, cookie=admin_cookie)
        self.assertEqual(st_r, 201)
        self.assertEqual(self._req("DELETE", f"/api/recurring/{r_del['id']}", cookie=admin_cookie)[0], 200)

        st_c, c_del, _, _ = self._req("POST", "/api/categories", {"name": "DelCat", "kind": "expense"}, cookie=admin_cookie)
        self.assertEqual(st_c, 201)
        self.assertEqual(self._req("DELETE", f"/api/categories/{c_del['id']}", cookie=admin_cookie)[0], 200)

        # POST /api/users + MAX_USERS=0 + register load_demo=True
        os.environ["MAX_USERS"] = "0"
        st_u_c, u_c, _, _ = self._req(
            "POST",
            "/api/users",
            {"username": "created_by_admin", "password": "Password123", "display_name": "Created"},
            cookie=admin_cookie,
        )
        self.assertEqual(st_u_c, 201)
        self.assertNotIn("db_filename", u_c)
        self.assertNotIn("token_version", u_c)

        os.environ["ALLOW_REGISTRATION"] = "1"
        st_reg_demo, _, demo_cookie_hdr, _ = self._req(
            "POST",
            "/api/auth/register",
            {"username": "demo_user", "password": "Password123", "load_demo": True},
        )
        self.assertEqual(st_reg_demo, 201)
        demo_cookie = demo_cookie_hdr.split(";", 1)[0]
        self.assertEqual(self._req("POST", "/api/users", {"username": "nope", "password": "Password123"}, cookie=demo_cookie)[0], 403)
        st_dd, demo_dash, _, _ = self._req("GET", "/api/dashboard", cookie=demo_cookie)
        self.assertEqual(st_dd, 200)
        self.assertTrue(demo_dash["has_activity"])


if __name__ == "__main__":
    unittest.main()
