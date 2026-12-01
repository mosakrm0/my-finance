"""Unit and live-HTTP integration tests for myfinance."""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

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
            for k in ("APP_PASSWORD", "ADMIN_USERNAME", "ALLOW_REGISTRATION", "MAX_USERS", "DEFAULT_CURRENCY", "QUIET_LOGS")
        }
        os.environ.pop("APP_PASSWORD", None)
        os.environ.pop("ADMIN_USERNAME", None)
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
            {"name": "Student Loan", "total": "500.00", "remaining": "200.00", "monthly_payment": "100.00", "interest_rate": 4.5},
        )
        self.assertEqual(st_d, 201)
        # Empty name / negative interest rejected
        self.assertEqual(self.request_json("PUT", f"/api/debts/{debt['id']}", {"name": "   "})[0], 400)
        self.assertEqual(self.request_json("PUT", f"/api/debts/{debt['id']}", {"interest_rate": -1})[0], 400)

        # Pay 100 -> 100 remaining; Pay 100 -> 0 remaining & status = paid
        st_p1, d1 = self.request_json("POST", f"/api/debts/{debt['id']}/pay", {"amount": "100.00"})
        self.assertEqual(st_p1, 200)
        self.assertEqual(d1["remaining_units"], 100_000)
        self.assertEqual(d1["status"], "active")

        st_p2, d2 = self.request_json("POST", f"/api/debts/{debt['id']}/pay", {"amount": "150.00"})
        self.assertEqual(st_p2, 200)
        self.assertEqual(d2["remaining_units"], 0)
        self.assertEqual(d2["status"], "paid")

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


if __name__ == "__main__":
    unittest.main()
