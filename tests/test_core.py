from __future__ import annotations

import asyncio
import os
import tempfile
import unittest

import pyotp

from db import Database, PurchaseError, TwoFARequestError
from utils import (
    generate_totp_code,
    normalize_digits,
    normalize_totp_secret,
    parse_account_line,
    parse_positive_int,
    parse_signed_int,
)


class UtilsTests(unittest.TestCase):
    def test_persian_and_arabic_digits(self) -> None:
        self.assertEqual(normalize_digits("۱۲۳۴۵٦٧٨٩٠"), "1234567890")
        self.assertEqual(parse_positive_int("۱۵۰,۰۰۰"), 150000)
        self.assertEqual(parse_positive_int("۰", allow_zero=True), 0)
        self.assertIsNone(parse_positive_int("۰", allow_zero=False))
        self.assertEqual(parse_signed_int("-۵۰,۰۰۰"), -50000)
        self.assertEqual(parse_signed_int("+۱۲۰۰"), 1200)

    def test_totp_normalization_and_generation(self) -> None:
        raw = "jbsw y3dp-ehpk 3pxp"
        normalized = normalize_totp_secret(raw)
        self.assertEqual(normalized, "JBSWY3DPEHPK3PXP")

        uri = "otpauth://totp/Windscribe:user@example.com?secret=JBSWY3DPEHPK3PXP&issuer=Windscribe"
        self.assertEqual(normalize_totp_secret(uri), "JBSWY3DPEHPK3PXP")
        self.assertIsNone(normalize_totp_secret("not-a-valid-secret!!!"))

        code, remaining = generate_totp_code(normalized)
        self.assertEqual(code, pyotp.TOTP(normalized).now())
        self.assertTrue(1 <= remaining <= 30)

    def test_parse_account_line(self) -> None:
        self.assertEqual(
            parse_account_line("user1|pa:ss|JBSWY3DPEHPK3PXP"),
            ("user1", "pa:ss", "JBSWY3DPEHPK3PXP", None),
        )
        self.assertEqual(
            parse_account_line("user2|pass2||2027-01-25 18:30"),
            ("user2", "pass2", None, "2027-01-25 18:30"),
        )
        self.assertEqual(
            parse_account_line("user4|pass4|JBSWY3DPEHPK3PXP|1405/11/05"),
            ("user4", "pass4", "JBSWY3DPEHPK3PXP", "1405/11/05"),
        )
        self.assertEqual(
            parse_account_line("user3:pass3"),
            ("user3", "pass3", None, None),
        )
        self.assertIsNone(parse_account_line("   # comment"))
        self.assertIsNone(parse_account_line("invalid_no_sep"))

    def test_expiry_parsing_and_prorated_pricing(self) -> None:
        from datetime import datetime, timedelta, timezone

        from utils import (
            TEHRAN_TZ,
            compute_prorated_price,
            gregorian_to_jalali,
            jalali_to_gregorian,
            parse_expiry_input,
        )

        # Known date conversion: 1405/10/06 == 2026-12-27
        self.assertEqual(jalali_to_gregorian(1405, 10, 6), (2026, 12, 27))
        self.assertEqual(gregorian_to_jalali(2026, 12, 27), (1405, 10, 6))

        fixed_now = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)

        # Relative days (including Persian digits)
        rel_iso = parse_expiry_input("۲۰ روز", now_dt=fixed_now)
        self.assertEqual(
            rel_iso, (fixed_now + timedelta(days=20)).isoformat(timespec="seconds")
        )
        self.assertIsNone(parse_expiry_input("0", now_dt=fixed_now))

        # Jalali & Gregorian dates
        j_iso = parse_expiry_input("۱۴۰۵/۱۱/۰۵", now_dt=fixed_now)
        self.assertIsNotNone(j_iso)
        j_local = datetime.fromisoformat(j_iso).astimezone(TEHRAN_TZ)
        self.assertEqual(
            gregorian_to_jalali(j_local.year, j_local.month, j_local.day), (1405, 11, 5)
        )
        self.assertEqual((j_local.hour, j_local.minute), (23, 59))
        self.assertIsNone(parse_expiry_input("1405/07/31", now_dt=fixed_now))
        self.assertIsNone(parse_expiry_input("2027-02-30", now_dt=fixed_now))

        g_iso = parse_expiry_input("2027-01-25 18:30", now_dt=fixed_now)
        g_local = datetime.fromisoformat(g_iso).astimezone(TEHRAN_TZ)
        self.assertEqual(
            (g_local.year, g_local.month, g_local.day, g_local.hour, g_local.minute),
            (2027, 1, 25, 18, 30),
        )

        # Prorated pricing rounded DOWN to nearest 1,000 Toman
        exp_17 = (fixed_now + timedelta(days=17) - timedelta(seconds=5)).isoformat(
            timespec="seconds"
        )
        # 190,000 * 17 / 30 = 107,666.6 -> 107,000
        self.assertEqual(
            compute_prorated_price(190000, 30, exp_17, now_dt=fixed_now),
            (107000, 17),
        )
        exp_20 = (fixed_now + timedelta(days=20) - timedelta(seconds=3)).isoformat(
            timespec="seconds"
        )
        self.assertEqual(
            compute_prorated_price(150000, 30, exp_20, now_dt=fixed_now),
            (100000, 20),
        )
        # Account with MORE remaining days than plan duration charges full plan price
        exp_45 = (fixed_now + timedelta(days=45)).isoformat(timespec="seconds")
        self.assertEqual(
            compute_prorated_price(150500, 30, exp_45, now_dt=fixed_now),
            (150500, 45),
        )
        # Unset expiry -> full price, None remaining days
        self.assertEqual(
            compute_prorated_price(150000, 30, None, now_dt=fixed_now),
            (150000, None),
        )
        # Expired -> (0, 0)
        exp_past = (fixed_now - timedelta(hours=1)).isoformat(timespec="seconds")
        self.assertEqual(
            compute_prorated_price(150000, 30, exp_past, now_dt=fixed_now),
            (0, 0),
        )


class DatabaseWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db = Database(self.db_path)
        await self.db.connect({"min_topup": "50000"})

    async def asyncTearDown(self) -> None:
        await self.db.close()
        for suffix in ("", "-wal", "-shm"):
            path = self.db_path + suffix
            if os.path.exists(path):
                os.remove(path)

    async def test_topup_approval_prevents_double_credit(self) -> None:
        await self.db.upsert_user(101, "ali", "Ali")
        topup_id = await self.db.create_topup(101, 200000, "file_abc", "photo", "1234")

        approved = await self.db.approve_topup(topup_id, admin_id=1)
        self.assertIsNotNone(approved)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["user_balance"], 200000)

        # Second approval attempt must return None and NOT double-credit
        second = await self.db.approve_topup(topup_id, admin_id=2)
        self.assertIsNone(second)
        user = await self.db.get_user(101)
        self.assertEqual(user["balance"], 200000)

    async def test_purchase_global_pool_and_hybrid_2fa(self) -> None:
        await self.db.upsert_user(201, "reza", "Reza")
        await self.db.upsert_user(202, "sara", "Sara")
        await self.db.adjust_balance(201, 500000, "initial", actor_id=1)
        await self.db.adjust_balance(202, 500000, "initial", actor_id=1)

        plan1 = await self.db.create_plan(
            name="Windscribe 1M", price=100000, duration_days=30, max_2fa_requests=2
        )
        plan2 = await self.db.create_plan(
            name="Windscribe 3M", price=200000, duration_days=90, max_2fa_requests=0
        )
        # Global pool: one account with TOTP and one manual account (no plan_id / no capacity)
        totp_acc = await self.db.add_account(
            "totp_user", "secret1", totp_secret="JBSWY3DPEHPK3PXP"
        )
        manual_acc = await self.db.add_account(
            "manual_user", "secret2", totp_secret=None
        )
        self.assertNotEqual(totp_acc, manual_acc)

        # Concurrent purchases across DIFFERENT plans distribute evenly from the global pool
        t1 = await self.db.create_purchase_token(201, plan1)
        t2 = await self.db.create_purchase_token(202, plan2)
        res1, res2 = await asyncio.gather(
            self.db.purchase_plan(201, t1),
            self.db.purchase_plan(202, t2),
        )
        self.assertNotEqual(res1.username, res2.username)

        # Third purchase MUST succeed (no capacity limit!) with a fresh token
        t3 = await self.db.create_purchase_token(201, plan1)
        res3 = await self.db.purchase_plan(201, t3)
        self.assertIn(res3.username, ("totp_user", "manual_user"))

        # Check sold_count per plan is tracked properly
        p1 = await self.db.get_plan(plan1)
        p2 = await self.db.get_plan(plan2)
        self.assertEqual(p1["sold_count"], 2)
        self.assertEqual(p2["sold_count"], 1)

        # Identify TOTP order vs manual order from plan1/plan2
        totp_order = res1 if res1.has_totp else res2
        manual_order = res2 if res1.has_totp else res1
        totp_uid = 201 if totp_order is res1 else 202
        manual_uid = 202 if totp_order is res1 else 201

        # If totp_order belongs to plan1 (max_2fa_requests=2), enforce limit
        if totp_order.max_2fa_requests == 2:
            await self.db.record_totp_delivery(
                totp_order.order_id, totp_uid, "111111", cooldown_seconds=0
            )
            await self.db.record_totp_delivery(
                totp_order.order_id, totp_uid, "222222", cooldown_seconds=0
            )
            with self.assertRaises(TwoFARequestError) as ctx2:
                await self.db.record_totp_delivery(
                    totp_order.order_id, totp_uid, "333333", cooldown_seconds=0
                )
            self.assertEqual(ctx2.exception.code, "limit_reached")
        else:
            # plan2 has unlimited 2FA requests
            await self.db.record_totp_delivery(
                totp_order.order_id, totp_uid, "111111", cooldown_seconds=0
            )
            await self.db.record_totp_delivery(
                totp_order.order_id, totp_uid, "222222", cooldown_seconds=0
            )
            await self.db.record_totp_delivery(
                totp_order.order_id, totp_uid, "333333", cooldown_seconds=0
            )

        # Manual 2FA prevents duplicate pending requests and can only be answered once
        req_id = await self.db.create_manual_2fa_request(manual_order.order_id, manual_uid)
        with self.assertRaises(TwoFARequestError) as ctx3:
            await self.db.create_manual_2fa_request(manual_order.order_id, manual_uid)
        self.assertEqual(ctx3.exception.code, "already_pending")

        answered = await self.db.answer_2fa_request(req_id, "654321", admin_id=1)
        self.assertIsNotNone(answered)
        self.assertEqual(answered["code"], "654321")
        self.assertIsNone(await self.db.answer_2fa_request(req_id, "999999", admin_id=2))

        order_after = await self.db.get_order_details(manual_order.order_id)
        self.assertEqual(order_after["used_2fa_requests"], 1)

    async def test_unlimited_single_account_and_disable(self) -> None:
        await self.db.upsert_user(301, "u1", "User 1")
        await self.db.adjust_balance(301, 500000, "initial", actor_id=1)
        plan1 = await self.db.create_plan(name="Plan A", price=50000, duration_days=30)
        plan2 = await self.db.create_plan(name="Plan B", price=80000, duration_days=60)
        acc_id = await self.db.add_account("single_full_acc", "pw")

        # Same single account can be sold repeatedly across different plans (distinct tokens)
        r1 = await self.db.purchase_plan(
            301, await self.db.create_purchase_token(301, plan1)
        )
        r2 = await self.db.purchase_plan(
            301, await self.db.create_purchase_token(301, plan2)
        )
        r3 = await self.db.purchase_plan(
            301, await self.db.create_purchase_token(301, plan1)
        )
        self.assertEqual((r1.username, r2.username, r3.username), ("single_full_acc",) * 3)

        acc = await self.db.get_account(acc_id)
        self.assertEqual(acc["used_count"], 3)

        # Disabling the only active account makes purchases return out_of_stock
        await self.db.toggle_account(acc_id)
        self.assertEqual(await self.db.count_active_accounts(), 0)
        with self.assertRaises(PurchaseError) as ctx:
            await self.db.purchase_plan(
                301, await self.db.create_purchase_token(301, plan1)
            )
        self.assertEqual(ctx.exception.code, "out_of_stock")

    async def test_legacy_accounts_migration_preserves_orders(self) -> None:
        import sqlite3

        fd, legacy_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            conn = sqlite3.connect(legacy_path)
            conn.executescript(
                """
                CREATE TABLE users (
                    user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT NOT NULL,
                    balance INTEGER NOT NULL DEFAULT 0, is_blocked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '', price INTEGER NOT NULL,
                    duration_days INTEGER NOT NULL DEFAULT 30,
                    max_2fa_requests INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
                );
                CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL REFERENCES plans(id) ON DELETE RESTRICT,
                    username TEXT NOT NULL, password TEXT NOT NULL, totp_secret TEXT,
                    max_uses INTEGER NOT NULL DEFAULT 1 CHECK (max_uses >= 1),
                    used_count INTEGER NOT NULL DEFAULT 0 CHECK (used_count >= 0),
                    notes TEXT NOT NULL DEFAULT '', is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(user_id),
                    plan_id INTEGER NOT NULL REFERENCES plans(id),
                    account_id INTEGER NOT NULL REFERENCES accounts(id),
                    plan_name TEXT NOT NULL, price_paid INTEGER NOT NULL,
                    max_2fa_requests INTEGER NOT NULL DEFAULT 0,
                    used_2fa_requests INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'delivered', created_at TEXT NOT NULL
                );
                INSERT INTO users VALUES (1, 'u', 'U', 500000, 0, '2026-01-01', '2026-01-01');
                INSERT INTO plans VALUES (1, 'Old Plan', '', 100000, 30, 0, 1, '2026-01-01');
                INSERT INTO accounts VALUES (5, 1, 'legacy_acc', 'legacy_pw', NULL, 1, 1, '', 1, '2026-01-01');
                INSERT INTO orders VALUES (9, 1, 1, 5, 'Old Plan', 100000, 0, 0, 'delivered', '2026-01-01');
                """
            )
            conn.commit()
            conn.close()

            migrated_db = Database(legacy_path)
            await migrated_db.connect()
            try:
                async with migrated_db.conn.execute("PRAGMA table_info(accounts)") as cur:
                    cols = {row["name"] for row in await cur.fetchall()}
                self.assertNotIn("plan_id", cols)
                self.assertNotIn("max_uses", cols)

                order = await migrated_db.get_order_details(9)
                self.assertIsNotNone(order)
                self.assertEqual(order["username"], "legacy_acc")

                # Previously maxed-out account (used_count=1, old max_uses=1) can now be sold again!
                res = await migrated_db.purchase_plan(
                    1, await migrated_db.create_purchase_token(1, 1)
                )
                self.assertEqual(res.username, "legacy_acc")

                async with migrated_db.conn.execute("PRAGMA table_info(orders)") as cur:
                    order_cols = {row["name"] for row in await cur.fetchall()}
                self.assertIn("purchase_token", order_cols)

                async with migrated_db.conn.execute("PRAGMA foreign_key_check") as cur:
                    fk_errors = await cur.fetchall()
                self.assertEqual(fk_errors, [])
            finally:
                await migrated_db.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                p = legacy_path + suffix
                if os.path.exists(p):
                    os.remove(p)

    async def test_insufficient_balance(self) -> None:
        await self.db.upsert_user(401, "low", "Low Balance")
        plan_id = await self.db.create_plan(name="Expensive", price=100000)
        await self.db.add_account("acc", "pw")

        token = await self.db.create_purchase_token(401, plan_id)
        with self.assertRaises(PurchaseError) as ctx:
            await self.db.purchase_plan(401, token)
        self.assertEqual(ctx.exception.code, "insufficient_balance")

    async def test_one_time_purchase_token_prevents_double_purchase(self) -> None:
        import sqlite3
        from unittest.mock import AsyncMock, MagicMock

        from handlers.user import cb_plan_buy, cb_plan_view
        from keyboards.user_kb import plan_detail_kb

        await self.db.upsert_user(601, "buyer1", "Buyer 1")
        await self.db.upsert_user(602, "buyer2", "Buyer 2")
        await self.db.adjust_balance(601, 500000, "topup", actor_id=1)
        await self.db.adjust_balance(602, 500000, "topup", actor_id=1)
        acc_id = await self.db.add_account("ws_sec", "pw_sec")
        plan1 = await self.db.create_plan(name="Plan 1", price=100000)
        plan2 = await self.db.create_plan(name="Plan 2", price=150000)
        unused_plan = await self.db.create_plan(name="Unused Plan", price=50000)

        # 1. Keyboard fails closed without token and stays <= 64 bytes with token
        with self.assertRaises(ValueError):
            plan_detail_kb(plan1, category_id=None, in_stock=True, can_afford=True)

        token_kb = await self.db.create_purchase_token(601, plan1)
        kb = plan_detail_kb(
            plan1,
            category_id=None,
            in_stock=True,
            can_afford=True,
            purchase_token=token_kb,
        )
        cb_data = kb.inline_keyboard[0][0].callback_data
        self.assertEqual(cb_data, f"plan:buy:{token_kb}")
        self.assertLessEqual(len(cb_data.encode("utf-8")), 64)

        # 2. Five concurrent purchase attempts with the SAME token -> exactly 1 succeeds
        results = await asyncio.gather(
            *[self.db.purchase_plan(601, token_kb) for _ in range(5)],
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, BaseException)]
        failures = [r for r in results if isinstance(r, PurchaseError)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 4)
        self.assertTrue(all(f.code == "duplicate_purchase" for f in failures))

        # Balance deducted once, 1 order, 1 wallet debit, 1 account use
        self.assertEqual((await self.db.get_user(601))["balance"], 400000)
        self.assertEqual(len(await self.db.get_user_orders(601)), 1)
        self.assertEqual((await self.db.get_account(acc_id))["used_count"], 1)
        async with self.db.conn.execute(
            "SELECT COUNT(*) AS cnt FROM wallet_logs WHERE user_id = 601 AND delta < 0"
        ) as cur:
            self.assertEqual(int((await cur.fetchone())["cnt"]), 1)

        # 3. Sequential replay of already-used token is rejected
        with self.assertRaises(PurchaseError) as ctx_dup:
            await self.db.purchase_plan(601, token_kb)
        self.assertEqual(ctx_dup.exception.code, "duplicate_purchase")

        # 4. Concurrent double-click at handler layer (cb_plan_buy) charges only once
        view_cb = MagicMock()
        view_cb.data = f"plan:view:{plan1}"
        view_cb.from_user.id = 601
        view_cb.from_user.username = "buyer1"
        view_cb.from_user.full_name = "Buyer 1"
        view_cb.answer = AsyncMock()
        view_cb.message.edit_text = AsyncMock()
        await cb_plan_view(view_cb, self.db)
        issued_markup = view_cb.message.edit_text.call_args.kwargs["reply_markup"]
        issued_cb_data = issued_markup.inline_keyboard[0][0].callback_data

        def make_buy_cb() -> MagicMock:
            m = MagicMock()
            m.data = issued_cb_data
            m.from_user.id = 601
            m.from_user.username = "buyer1"
            m.from_user.full_name = "Buyer 1"
            m.answer = AsyncMock()
            m.message.edit_text = AsyncMock()
            m.message.answer = AsyncMock()
            return m

        buy_cb1, buy_cb2 = make_buy_cb(), make_buy_cb()
        await asyncio.gather(
            cb_plan_buy(buy_cb1, self.db),
            cb_plan_buy(buy_cb2, self.db),
        )
        self.assertEqual((await self.db.get_user(601))["balance"], 300000)
        self.assertEqual(len(await self.db.get_user_orders(601)), 2)
        alerts = [
            cb.answer.call_args
            for cb in (buy_cb1, buy_cb2)
            if cb.answer.call_args.kwargs.get("show_alert")
        ]
        self.assertEqual(len(alerts), 1)
        self.assertIn("قبلاً ثبت شده", alerts[0].args[0])

        # 5. Cross-user reuse, wrong plan_id, legacy numeric id, empty & expired tokens rejected
        token_601_p1 = await self.db.create_purchase_token(601, plan1)
        with self.assertRaises(PurchaseError) as ctx_user:
            await self.db.purchase_plan(602, token_601_p1)
        self.assertEqual(ctx_user.exception.code, "invalid_token")

        with self.assertRaises(PurchaseError) as ctx_plan:
            await self.db.purchase_plan(601, token_601_p1, plan_id=plan2)
        self.assertEqual(ctx_plan.exception.code, "invalid_token")

        for bad_token in ("", "   ", str(plan1)):
            with self.assertRaises(PurchaseError) as ctx_bad:
                await self.db.purchase_plan(601, bad_token)
            self.assertEqual(ctx_bad.exception.code, "invalid_token")

        expired_token = await self.db.create_purchase_token(601, plan1, ttl_seconds=-1)
        with self.assertRaises(PurchaseError) as ctx_exp:
            await self.db.purchase_plan(601, expired_token)
        self.assertEqual(ctx_exp.exception.code, "token_expired")

        # Legacy button callback (plan:buy:1) through handler returns alert safely
        legacy_cb = make_buy_cb()
        legacy_cb.data = f"plan:buy:{plan1}"
        await cb_plan_buy(legacy_cb, self.db)
        self.assertTrue(legacy_cb.answer.call_args.kwargs.get("show_alert"))

        # 6. DB-level UNIQUE index rejects duplicate orders.purchase_token directly
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.conn.execute(
                """
                INSERT INTO orders(
                    user_id, plan_id, account_id, plan_name, price_paid,
                    max_2fa_requests, used_2fa_requests, purchase_token, status, created_at
                )
                VALUES (601, ?, ?, 'Dup', 100000, 0, 0, ?, 'delivered', '2026-01-01T00:00:00+00:00')
                """,
                (plan1, acc_id, token_kb),
            )

        # 7. Failed purchase (insufficient balance) rolls back token claim so retry after top-up works
        await self.db.upsert_user(603, "buyer3", "Buyer 3")
        t_retry = await self.db.create_purchase_token(603, plan1)
        with self.assertRaises(PurchaseError) as ctx_bal:
            await self.db.purchase_plan(603, t_retry)
        self.assertEqual(ctx_bal.exception.code, "insufficient_balance")
        await self.db.adjust_balance(603, 100000, "topup", actor_id=1)
        ok_retry = await self.db.purchase_plan(603, t_retry)
        self.assertEqual(ok_retry.new_balance, 0)
        with self.assertRaises(PurchaseError) as ctx_retry_dup:
            await self.db.purchase_plan(603, t_retry)
        self.assertEqual(ctx_retry_dup.exception.code, "duplicate_purchase")

        # 8. Unused purchase token does not prevent deleting an unused plan
        await self.db.create_purchase_token(601, unused_plan)
        deleted_ok, _ = await self.db.delete_plan(unused_plan)
        self.assertTrue(deleted_ok)

    async def test_concurrent_writes_survive_purchase_rollback(self) -> None:
        """Regression test: writes running concurrently with rolling-back purchases must never be lost."""
        await self.db.upsert_user(701, "broke", "Broke Buyer")
        await self.db.add_account("pool_acc", "pw")
        plan_id = await self.db.create_plan(name="Expensive", price=200000)

        # Issue failing purchase tokens (user 701 has 0 balance -> guaranteed ROLLBACK)
        fail_tokens = [
            await self.db.create_purchase_token(701, plan_id) for _ in range(15)
        ]

        async def failing_purchase(tok: str) -> str:
            with self.assertRaises(PurchaseError) as ctx:
                await self.db.purchase_plan(701, tok)
            return ctx.exception.code

        async def do_topup(i: int) -> int:
            return await self.db.create_topup(701, 100000 + i, f"file_{i}", "photo", f"note_{i}")

        async def do_upsert_user(i: int) -> dict:
            return await self.db.upsert_user(800 + i, f"user_{i}", f"User {i}")

        # Run rolling-back purchases concurrently with top-ups, user upserts, settings, accounts, and stats
        tasks = [
            *[failing_purchase(tok) for tok in fail_tokens],
            *[do_topup(i) for i in range(15)],
            *[do_upsert_user(i) for i in range(15)],
            self.db.set_setting("support_username", "@concurrent_ok"),
            self.db.add_account("conc_acc", "pw"),
            self.db.create_plan(name="AutoCatPlan", price=50000, category_id=None),
            self.db.get_stats(),
        ]
        results = await asyncio.gather(*tasks)

        topup_ids = results[15:30]
        # Every single returned topup_id MUST exist in the database
        for tid in topup_ids:
            row = await self.db.get_topup(tid)
            self.assertIsNotNone(row, f"Top-up #{tid} vanished after concurrent rollback!")

        # Every single upserted user MUST exist in the database
        for i in range(15):
            u = await self.db.get_user(800 + i)
            self.assertIsNotNone(u, f"User {800 + i} vanished after concurrent rollback!")

        self.assertEqual(await self.db.get_setting("support_username"), "@concurrent_ok")
        self.assertEqual(await self.db.count_active_accounts(), 2)
        self.assertEqual((await self.db.get_stats())["orders_count"], 0)

    async def test_all_database_public_methods_use_tx_lock(self) -> None:
        """Ensure every public async Database method acquires _tx_lock or delegates cleanly."""
        import ast
        from pathlib import Path

        source = Path("db/database.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        db_cls = next(
            n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Database"
        )
        exempt = {"connect", "close", "find_user"}
        missing: list[str] = []
        for node in db_cls.body:
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if node.name.startswith("_") or node.name in exempt:
                continue
            uses_lock = any(
                isinstance(sub, ast.AsyncWith)
                and any(
                    isinstance(item.context_expr, ast.Attribute)
                    and item.context_expr.attr == "_tx_lock"
                    for item in sub.items
                )
                for sub in ast.walk(node)
            )
            if not uses_lock:
                missing.append(node.name)
        self.assertEqual(missing, [], f"Database methods missing _tx_lock: {missing}")

        # Verify find_user works for both numeric ID and username without deadlock
        await self.db.upsert_user(901, "NoDeadlock", "Test User")
        self.assertIsNotNone(await self.db.find_user("901"))
        self.assertIsNotNone(await self.db.find_user("@nodeadlock"))

    async def test_all_admin_state_message_handlers_guard_commands_and_menus(self) -> None:
        """AST invariant: every admin state message handler must apply NOT_CMD_OR_MENU."""
        import ast
        from pathlib import Path

        source = Path("handlers/admin.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        allowed_unguarded = {
            "cmd_admin",
            "cmd_cancel",
            "msg_admin_ignore_command_or_nav",
        }
        missing: list[str] = []
        for node in tree.body:
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if node.name in allowed_unguarded:
                continue
            msg_decorators = [
                d
                for d in node.decorator_list
                if isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and d.func.attr == "message"
            ]
            if not msg_decorators:
                continue
            for dec in msg_decorators:
                has_guard = any(
                    isinstance(arg, ast.Name) and arg.id == "NOT_CMD_OR_MENU"
                    for arg in dec.args
                )
                if not has_guard:
                    missing.append(node.name)
        self.assertEqual(missing, [], f"Admin handlers missing NOT_CMD_OR_MENU: {missing}")

    async def test_broadcast_confirmation_and_admin_command_menu_isolation(self) -> None:
        """Ensure broadcast requires confirmation and commands/menu buttons never leak into admin FSM steps."""
        from unittest.mock import AsyncMock, MagicMock

        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage

        from handlers.admin import (
            IsNotCommandOrMenuFilter,
            IsOtherCommandOrNavFilter,
            cb_admin_broadcast_cancel,
            cb_admin_broadcast_confirm,
            is_command_or_menu_text,
            msg_admin_broadcast_preview,
        )
        from keyboards.user_kb import ALL_MENU_BUTTONS, BTN_BUY, BTN_WALLET
        from states.forms import AdminBroadcastStates, AdminTwoFAReplyStates

        # 1. Helper & filters block all commands and menu buttons, allow normal content & media
        for text in ["/start", " /start@MyBot", "/admin", "/cancel", "/help", *ALL_MENU_BUTTONS]:
            self.assertTrue(is_command_or_menu_text(text), f"Expected blocked: {text!r}")

        for text in ["سلام به همه", "123456", "ab12-cd34", None]:
            self.assertFalse(is_command_or_menu_text(text), f"Expected allowed: {text!r}")

        not_cmd = IsNotCommandOrMenuFilter()
        other_cmd = IsOtherCommandOrNavFilter()
        m_start = MagicMock(text="/start")
        m_buy = MagicMock(text=BTN_BUY)
        m_unknown = MagicMock(text="/unknown")
        m_media = MagicMock(text=None)
        self.assertFalse(await not_cmd(m_start))
        self.assertFalse(await not_cmd(m_buy))
        self.assertFalse(await not_cmd(m_unknown))
        self.assertTrue(await not_cmd(m_media))
        # /start must pass through IsOtherCommandOrNavFilter so user_router handles it
        self.assertFalse(await other_cmd(m_start))
        self.assertTrue(await other_cmd(m_unknown))
        self.assertFalse(await other_cmd(m_buy))

        # 2. Prepare 2 active users and FSM context for admin 999
        await self.db.upsert_user(1001, "u1", "User 1")
        await self.db.upsert_user(1002, "u2", "User 2")
        storage = MemoryStorage()
        key = StorageKey(bot_id=1, chat_id=999, user_id=999)
        state = FSMContext(storage=storage, key=key)

        bot = MagicMock()
        bot.copy_message = AsyncMock()
        bot.send_message = AsyncMock()

        # Enter broadcast waiting_message and send a message -> preview only, NO send to users!
        await state.set_state(AdminBroadcastStates.waiting_message)
        msg = MagicMock()
        msg.text = "تخفیف ویژه!"
        msg.chat.id = 999
        msg.message_id = 55
        msg.answer = AsyncMock()
        await msg_admin_broadcast_preview(msg, state, bot, self.db)

        self.assertEqual(await state.get_state(), AdminBroadcastStates.confirming_send.state)
        # Only 1 copy_message call: the preview back to admin 999
        self.assertEqual(bot.copy_message.await_count, 1)
        self.assertEqual(bot.copy_message.call_args.kwargs["chat_id"], 999)

        # Cancel sends 0 messages to users
        cancel_cb = MagicMock()
        cancel_cb.answer = AsyncMock()
        cancel_cb.message.edit_text = AsyncMock()
        await cb_admin_broadcast_cancel(cancel_cb, state)
        self.assertIsNone(await state.get_state())
        self.assertEqual(bot.copy_message.await_count, 1)

        # Now confirm with concurrent double-click -> each user receives it EXACTLY ONCE
        bot.copy_message.reset_mock()
        await state.set_state(AdminBroadcastStates.waiting_message)
        await msg_admin_broadcast_preview(msg, state, bot, self.db)
        bot.copy_message.reset_mock()

        def make_confirm_cb() -> MagicMock:
            cb = MagicMock()
            cb.from_user.id = 999
            cb.answer = AsyncMock()
            status_msg = MagicMock()
            status_msg.edit_text = AsyncMock()
            cb.message.edit_text = AsyncMock(return_value=status_msg)
            return cb

        from handlers.admin import _background_tasks

        cb1, cb2 = make_confirm_cb(), make_confirm_cb()
        await asyncio.gather(
            cb_admin_broadcast_confirm(cb1, state, bot, self.db),
            cb_admin_broadcast_confirm(cb2, state, bot, self.db),
        )
        if _background_tasks:
            await asyncio.gather(*list(_background_tasks))
        sent_to = sorted(c.kwargs["chat_id"] for c in bot.copy_message.call_args_list)
        self.assertEqual(sent_to, [1001, 1002])
        self.assertIsNone(await state.get_state())

        # 3. Verify aiogram Dispatcher routing prevents /start & menu buttons from leaking into 2FA or broadcast
        from datetime import datetime, timezone

        from aiogram import Dispatcher
        from aiogram.types import Chat, Message, Update, User

        from config import Settings
        from handlers import admin_router, user_router

        admin_id = 999
        settings = Settings(
            bot_token="1:test",
            admin_ids=frozenset({admin_id}),
            database_path=self.db_path,
            default_card_number="6037",
            default_card_holder="Test",
            default_support_username="@test",
            default_min_topup=50000,
        )
        await self.db.add_account("ws_u", "ws_p")
        plan_id = await self.db.create_plan("P", 10000)
        await self.db.adjust_balance(1001, 100000, "init", actor_id=admin_id)
        order = await self.db.purchase_plan(
            1001, await self.db.create_purchase_token(1001, plan_id)
        )
        req_id = await self.db.create_manual_2fa_request(order.order_id, 1001)

        dp = Dispatcher(storage=storage)
        dp["db"] = self.db
        dp["settings"] = settings
        dp.include_router(admin_router)
        dp.include_router(user_router)

        async def feed_admin_text(text: str, update_id: int) -> None:
            upd = Update(
                update_id=update_id,
                message=Message(
                    message_id=update_id,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=admin_id, type="private"),
                    from_user=User(id=admin_id, is_bot=False, first_name="Admin"),
                    text=text,
                ),
            )
            await dp.feed_update(bot, upd)

        bot_mock = AsyncMock()
        bot_mock.id = 1
        bot_mock.copy_message = AsyncMock()
        bot_mock.send_message = AsyncMock()
        bot = bot_mock

        try:
            # Admin in waiting_code presses BTN_WALLET -> state clears, 2FA request stays pending!
            await state.set_state(AdminTwoFAReplyStates.waiting_code)
            await state.update_data(req_id=req_id)
            await feed_admin_text(BTN_WALLET, 101)
            self.assertIsNone(await state.get_state())
            self.assertEqual((await self.db.get_twofa_request(req_id))["status"], "pending")

            # Admin in waiting_code sends /start -> state clears, 2FA request stays pending!
            await state.set_state(AdminTwoFAReplyStates.waiting_code)
            await state.update_data(req_id=req_id)
            await feed_admin_text("/start", 102)
            self.assertIsNone(await state.get_state())
            self.assertEqual((await self.db.get_twofa_request(req_id))["status"], "pending")

            # Admin in waiting_code sends /unknown -> ignored safely, stays in waiting_code, 2FA stays pending!
            await state.set_state(AdminTwoFAReplyStates.waiting_code)
            await state.update_data(req_id=req_id)
            await feed_admin_text("/unknown", 103)
            self.assertEqual(await state.get_state(), AdminTwoFAReplyStates.waiting_code.state)
            self.assertEqual((await self.db.get_twofa_request(req_id))["status"], "pending")

            # Admin in waiting_code sends /cancel -> clears state cleanly, 2FA stays pending!
            await feed_admin_text("/cancel", 104)
            self.assertIsNone(await state.get_state())
            self.assertEqual((await self.db.get_twofa_request(req_id))["status"], "pending")

            # Admin in broadcast waiting_message sends /start and BTN_BUY -> NO broadcast!
            bot_mock.copy_message.reset_mock()
            await state.set_state(AdminBroadcastStates.waiting_message)
            await feed_admin_text("/start", 105)
            self.assertIsNone(await state.get_state())
            self.assertEqual(bot_mock.copy_message.await_count, 0)

            await state.set_state(AdminBroadcastStates.waiting_message)
            await feed_admin_text(BTN_BUY, 106)
            self.assertIsNone(await state.get_state())
            self.assertEqual(bot_mock.copy_message.await_count, 0)

            # Admin sends real 2FA code -> answered and delivered!
            await state.set_state(AdminTwoFAReplyStates.waiting_code)
            await state.update_data(req_id=req_id)
            await feed_admin_text("654321", 107)
            req_after = await self.db.get_twofa_request(req_id)
            self.assertEqual(req_after["status"], "answered")
            self.assertEqual(req_after["code"], "654321")
        finally:
            dp.sub_routers.clear()
            admin_router._parent_router = None
            user_router._parent_router = None

    async def test_categories_variants_and_order_name(self) -> None:
        from keyboards.user_kb import (
            BTN_HOME,
            categories_list_kb,
            category_plans_kb,
            topup_confirm_amount_kb,
        )

        await self.db.upsert_user(501, "buyer", "Buyer")
        await self.db.adjust_balance(501, 1_000_000, "topup", actor_id=1)
        await self.db.add_account("ws_full", "pw123")

        cat1 = await self.db.create_category("ویندسکرایب یکماهه قانونی", button_style="danger", sort_order=1)
        cat2 = await self.db.create_category("ویندسکرایب یکساله قانونی", button_style="primary", sort_order=2)

        p1 = await self.db.create_plan(
            "تک کاربر", 190000, category_id=cat1, button_style="danger", sort_order=1
        )
        await self.db.create_plan(
            "دو کاربر", 360000, category_id=cat1, button_style="danger", sort_order=2
        )
        await self.db.create_plan(
            "15 کاربر روی ایمیل شخصی", 2150000, category_id=cat1, button_style="success", sort_order=3
        )

        # Cannot delete category that still has plans
        ok, _ = await self.db.delete_category(cat1)
        self.assertFalse(ok)
        # Can delete empty category
        ok_empty, _ = await self.db.delete_category(cat2)
        self.assertTrue(ok_empty)

        # Purchase includes category name in order display name
        res = await self.db.purchase_plan(
            501, await self.db.create_purchase_token(501, p1)
        )
        self.assertEqual(res.plan_name, "ویندسکرایب یکماهه قانونی — تک کاربر")

        # Verify keyboard layouts & RTL order
        cats_kb = categories_list_kb(await self.db.list_categories(active_only=True))
        self.assertEqual(cats_kb.inline_keyboard[0][0].style, "danger")
        self.assertEqual(cats_kb.inline_keyboard[-1][0].text, BTN_HOME)

        plans_kb = category_plans_kb(await self.db.list_plans(active_only=True, category_id=cat1))
        self.assertEqual(plans_kb.inline_keyboard[0][0].text, "💲 مبلغ")
        self.assertEqual(plans_kb.inline_keyboard[0][1].text, "🛍 محصول")
        self.assertEqual(plans_kb.inline_keyboard[1][0].text, "190,000 تومان")
        self.assertEqual(plans_kb.inline_keyboard[1][1].text, "تک کاربر")
        self.assertEqual(plans_kb.inline_keyboard[3][0].style, "success")

        oos_plans_kb = category_plans_kb(
            await self.db.list_plans(active_only=True, category_id=cat1), in_stock=False
        )
        self.assertEqual(oos_plans_kb.inline_keyboard[1][1].text, "تک کاربر (ناموجود)")
        self.assertIsNone(oos_plans_kb.inline_keyboard[1][1].style)
        self.assertEqual(oos_plans_kb.inline_keyboard[3][1].text, "15 کاربر روی ایمیل شخصی (ناموجود)")
        self.assertIsNone(oos_plans_kb.inline_keyboard[3][0].style)

        topup_kb = topup_confirm_amount_kb(back_cb="plan:view:1")
        self.assertEqual(topup_kb.inline_keyboard[0][0].text, "1,000,000 تومان")
        self.assertEqual(topup_kb.inline_keyboard[0][1].text, "750,000 تومان")
        self.assertEqual(topup_kb.inline_keyboard[-2][0].callback_data, "topup:custom")
        self.assertEqual(topup_kb.inline_keyboard[-2][0].text, "✍️ رقم دلخواه")
        self.assertEqual(topup_kb.inline_keyboard[-1][0].callback_data, "plan:view:1")

        # Verify single contextual back button on every purchase screen
        from keyboards.user_kb import (
            BTN_BACK_PREV,
            BTN_CANCEL_RECEIPT,
            back_prev_reply_kb,
            cancel_receipt_reply_kb,
            payment_info_kb,
            plan_detail_kb,
        )

        # category_plans_kb: only 1 back button -> cat:list
        plan_list_backs = [
            b for row in plans_kb.inline_keyboard for b in row if "بازگشت" in b.text
        ]
        self.assertEqual(len(plan_list_backs), 1)
        self.assertEqual(plan_list_backs[0].callback_data, "cat:list")

        # plan_detail_kb: only 1 back button -> cat:view:{cat1}
        detail_kb = plan_detail_kb(
            p1,
            category_id=cat1,
            in_stock=True,
            can_afford=False,
        )
        detail_backs = [
            b for row in detail_kb.inline_keyboard for b in row if "بازگشت" in b.text
        ]
        self.assertEqual(len(detail_backs), 1)
        self.assertEqual(detail_backs[0].callback_data, f"cat:view:{cat1}")
        self.assertEqual(detail_kb.inline_keyboard[0][0].callback_data, f"wallet:topup:{p1}")

        # payment_info_kb: copy buttons + send receipt + single blue back button
        pay_kb = payment_info_kb("6219-8614-6630-0661", 50700)
        self.assertEqual(pay_kb.inline_keyboard[0][0].text, "کپی مبلغ")
        self.assertEqual(pay_kb.inline_keyboard[0][0].copy_text.text, "507000")
        self.assertEqual(pay_kb.inline_keyboard[0][1].text, "کپی شماره کارت")
        self.assertEqual(pay_kb.inline_keyboard[0][1].copy_text.text, "6219861466300661")
        self.assertEqual(pay_kb.inline_keyboard[1][0].callback_data, "topup:send_receipt")
        self.assertEqual(pay_kb.inline_keyboard[2][0].callback_data, "topup:back_to_amounts")
        self.assertEqual(pay_kb.inline_keyboard[2][0].style, "primary")

        # Receipt & custom-amount reply keyboards have only 1 button
        receipt_kb = cancel_receipt_reply_kb()
        self.assertEqual(len(receipt_kb.keyboard), 1)
        self.assertEqual(receipt_kb.keyboard[0][0].text, BTN_CANCEL_RECEIPT)
        self.assertEqual(receipt_kb.keyboard[0][0].style, "primary")

        prev_kb = back_prev_reply_kb()
        self.assertEqual(len(prev_kb.keyboard), 1)
        self.assertEqual(prev_kb.keyboard[0][0].text, BTN_BACK_PREV)

        # Payment viewing reply keyboard and cancel confirmation inline keyboard
        from keyboards.user_kb import (
            BTN_CANCEL_PAYMENT,
            cancel_payment_reply_kb,
            confirm_cancel_payment_kb,
        )
        from utils import render_template

        pay_reply_kb = cancel_payment_reply_kb()
        self.assertEqual(len(pay_reply_kb.keyboard), 1)
        self.assertEqual(pay_reply_kb.keyboard[0][0].text, BTN_CANCEL_PAYMENT)
        self.assertEqual(pay_reply_kb.keyboard[0][0].style, "primary")

        confirm_kb = confirm_cancel_payment_kb()
        self.assertEqual(confirm_kb.inline_keyboard[0][0].text, "❌ خیر")
        self.assertEqual(confirm_kb.inline_keyboard[0][0].callback_data, "topup:cancel_no")
        self.assertEqual(confirm_kb.inline_keyboard[0][0].style, "success")
        self.assertEqual(confirm_kb.inline_keyboard[0][1].text, "✅ بله")
        self.assertEqual(confirm_kb.inline_keyboard[0][1].callback_data, "topup:cancel_yes")
        self.assertEqual(confirm_kb.inline_keyboard[0][1].style, "danger")

        # Safe template rendering escapes HTML and tolerates unknown placeholders
        rendered = render_template(
            "مبلغ {amount_toman} <test> {unknown_var}",
            {"amount_toman": "<b>50,000</b>"},
        )
        self.assertEqual(rendered, "مبلغ <b>50,000</b> &lt;test&gt; {unknown_var}")

        # Both editable templates are seeded in DB settings
        pay_tpl = await self.db.get_setting("payment_info_template")
        plan_tpl = await self.db.get_setting("plan_detail_template")
        self.assertIn("{card_number}", pay_tpl)
        self.assertIn("{amount_rial}", pay_tpl)
        self.assertIn("{afford_note}", plan_tpl)
        self.assertIn("{twofa_limit}", plan_tpl)

        # Deactivating all active accounts blocks cb_plan_view with an alert and no navigation
        from unittest.mock import AsyncMock, MagicMock
        from handlers.user import cb_plan_view

        await self.db.toggle_account(
            (await self.db.list_accounts(limit=1))[0]["id"]
        )
        cb = MagicMock()
        cb.data = f"plan:view:{p1}"
        cb.from_user.id = 501
        cb.from_user.username = "buyer"
        cb.from_user.full_name = "Buyer"
        cb.answer = AsyncMock()
        cb.message.edit_text = AsyncMock()
        await cb_plan_view(cb, self.db)
        cb.answer.assert_awaited_once()
        self.assertTrue(cb.answer.call_args.kwargs.get("show_alert"))
        self.assertIn("ناموجود", cb.answer.call_args.args[0])
        cb.message.edit_text.assert_not_awaited()

        # Deactivating parent category blocks purchase of its variants
        await self.db.update_category_field(cat1, "is_active", 0)
        with self.assertRaises(PurchaseError) as ctx:
            await self.db.purchase_plan(
                501, await self.db.create_purchase_token(501, p1)
            )
        self.assertEqual(ctx.exception.code, "plan_unavailable")

    async def test_totp_concurrent_double_click_consumes_only_one_unit(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from config import Settings
        from handlers import user as user_handlers

        await self.db.upsert_user(1201, "totp_buyer", "TOTP Buyer")
        await self.db.adjust_balance(1201, 500000, "topup", actor_id=1)
        plan_id = await self.db.create_plan("Pro TOTP", 100000, max_2fa_requests=3)
        await self.db.add_account(
            "totp_acc", "pw", totp_secret="JBSWY3DPEHPK3PXP"
        )
        order = await self.db.purchase_plan(
            1201, await self.db.create_purchase_token(1201, plan_id)
        )

        # 1. DB layer: 5 concurrent calls within default cooldown -> only 1 succeeds
        db_results = await asyncio.gather(
            *[
                self.db.record_totp_delivery(order.order_id, 1201, "111111")
                for _ in range(5)
            ],
            return_exceptions=True,
        )
        db_ok = [r for r in db_results if not isinstance(r, BaseException)]
        db_err = [r for r in db_results if isinstance(r, TwoFARequestError)]
        self.assertEqual(len(db_ok), 1)
        self.assertEqual(len(db_err), 4)
        self.assertTrue(all(e.code == "cooldown" for e in db_err))
        self.assertEqual(
            (await self.db.get_order_details(order.order_id))["used_2fa_requests"], 1
        )

        # 2. Handler layer: 2 concurrent cb_order_2fa calls -> only 1 unit deducted
        order2 = await self.db.purchase_plan(
            1201, await self.db.create_purchase_token(1201, plan_id)
        )
        user_handlers._last_totp_request.pop((1201, order2.order_id), None)
        settings = Settings(
            bot_token="1:test",
            admin_ids=frozenset({1}),
            database_path=self.db_path,
            default_card_number="6037",
            default_card_holder="Test",
            default_support_username="@test",
            default_min_topup=50000,
        )

        def make_2fa_cb() -> MagicMock:
            cb = MagicMock()
            cb.data = f"order:2fa:{order2.order_id}"
            cb.from_user.id = 1201
            cb.from_user.username = "totp_buyer"
            cb.from_user.full_name = "TOTP Buyer"
            cb.answer = AsyncMock()
            cb.message.answer = AsyncMock()
            return cb

        from unittest.mock import patch

        cb1, cb2 = make_2fa_cb(), make_2fa_cb()
        with patch("handlers.user.generate_totp_code", return_value=("123456", 20)):
            await asyncio.gather(
                user_handlers.cb_order_2fa(cb1, MagicMock(), self.db, settings),
                user_handlers.cb_order_2fa(cb2, MagicMock(), self.db, settings),
            )
        self.assertEqual(
            (await self.db.get_order_details(order2.order_id))["used_2fa_requests"], 1
        )
        alerts = [
            c.answer.call_args
            for c in (cb1, cb2)
            if c.answer.call_args.kwargs.get("show_alert")
        ]
        self.assertEqual(len(alerts), 1)
        self.assertIn("صبر کنید", alerts[0].args[0])

    async def test_totp_same_code_no_extra_quota_and_expiring_code_guard(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock, MagicMock, patch

        from config import Settings
        from handlers import user as user_handlers

        await self.db.upsert_user(1202, "quota_one", "Quota One")
        await self.db.adjust_balance(1202, 500000, "topup", actor_id=1)
        plan_id = await self.db.create_plan("One Shot", 100000, max_2fa_requests=1)
        await self.db.add_account("totp_one", "pw", totp_secret="JBSWY3DPEHPK3PXP")
        order = await self.db.purchase_plan(
            1202, await self.db.create_purchase_token(1202, plan_id)
        )
        user_handlers._last_totp_request.pop((1202, order.order_id), None)

        settings = Settings(
            bot_token="1:test",
            admin_ids=frozenset({1}),
            database_path=self.db_path,
            default_card_number="6037",
            default_card_holder="Test",
            default_support_username="@test",
            default_min_topup=50000,
        )

        def make_cb() -> MagicMock:
            cb = MagicMock()
            cb.data = f"order:2fa:{order.order_id}"
            cb.from_user.id = 1202
            cb.from_user.username = "quota_one"
            cb.from_user.full_name = "Quota One"
            cb.answer = AsyncMock()
            cb.message.answer = AsyncMock()
            return cb

        # 1. Threshold is 15s: code with 15s left MUST be refused with live countdown & no quota burn
        self.assertEqual(user_handlers._MIN_TOTP_REMAINING_SECONDS, 15)
        cb_exp = make_cb()
        countdown_msg = MagicMock()
        countdown_msg.edit_text = AsyncMock()
        cb_exp.message.answer = AsyncMock(return_value=countdown_msg)
        with patch("handlers.user.generate_totp_code", return_value=("111111", 15)):
            await user_handlers.cb_order_2fa(cb_exp, MagicMock(), self.db, settings)
        self.assertTrue(cb_exp.answer.call_args.kwargs.get("show_alert"))
        self.assertIn("کسر نشد", cb_exp.answer.call_args.args[0])
        self.assertEqual(
            (await self.db.get_order_details(order.order_id))["used_2fa_requests"], 0
        )
        self.assertNotIn((1202, order.order_id), user_handlers._last_totp_request)
        # Initial countdown message sent with 15s
        self.assertIn("15 ثانیه", cb_exp.message.answer.call_args.args[0])
        self.assertIn((1202, order.order_id), user_handlers._active_countdowns)

        # Tapping again while countdown is active does NOT spawn a duplicate countdown message
        cb_exp2 = make_cb()
        with patch("handlers.user.generate_totp_code", return_value=("111111", 14)):
            await user_handlers.cb_order_2fa(cb_exp2, MagicMock(), self.db, settings)
        cb_exp2.message.answer.assert_not_awaited()
        self.assertIn("شمارش معکوس فعال است", cb_exp2.answer.call_args.args[0])

        # Clean up active countdown task before testing next phase
        await user_handlers.cancel_user_background_tasks()
        self.assertNotIn((1202, order.order_id), user_handlers._active_countdowns)

        # Verify countdown runner updates seconds down to ready message
        clock = [100.0]

        async def fake_sleep(dt: float) -> None:
            clock[0] += dt

        cd_msg = MagicMock()
        cd_msg.edit_text = AsyncMock()
        key = (1202, order.order_id)
        user_handlers._active_countdowns[key] = 103.05
        with patch("handlers.user.time.monotonic", side_effect=lambda: clock[0]), patch(
            "handlers.user.asyncio.sleep", side_effect=fake_sleep
        ):
            await user_handlers._run_totp_countdown(key, order.order_id, cd_msg, 103.05, 3)
        edited_texts = [c.args[0] for c in cd_msg.edit_text.call_args_list]
        self.assertTrue(any("2 ثانیه" in t for t in edited_texts))
        self.assertTrue(any("1 ثانیه" in t for t in edited_texts))
        self.assertIn("آماده است", edited_texts[-1])
        self.assertIsNotNone(cd_msg.edit_text.call_args_list[-1].kwargs.get("reply_markup"))
        self.assertNotIn(key, user_handlers._active_countdowns)

        # 2. Fresh code with 16s left (above 15s threshold) succeeds and uses the 1 allowed unit
        cb_ok = make_cb()
        with patch("handlers.user.generate_totp_code", return_value=("222222", 16)):
            await user_handlers.cb_order_2fa(cb_ok, MagicMock(), self.db, settings)
        cb_ok.message.answer.assert_awaited_once()
        self.assertEqual(
            (await self.db.get_order_details(order.order_id))["used_2fa_requests"], 1
        )

        # 3. Tapping again after cooldown while SAME code is still valid (<30s) and quota is exhausted (1/1)
        # MUST NOT re-deliver the old code or show the old reused note, and MUST show limit alert
        ten_sec_ago = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(
            timespec="seconds"
        )
        await self.db.conn.execute(
            "UPDATE twofa_requests SET created_at = ? WHERE order_id = ?",
            (ten_sec_ago, order.order_id),
        )
        user_handlers._last_totp_request.pop((1202, order.order_id), None)

        cb_same_exhausted = make_cb()
        with patch("handlers.user.generate_totp_code", return_value=("222222", 19)):
            await user_handlers.cb_order_2fa(
                cb_same_exhausted, MagicMock(), self.db, settings
            )
        cb_same_exhausted.message.answer.assert_not_awaited()
        self.assertTrue(cb_same_exhausted.answer.call_args.kwargs.get("show_alert"))
        self.assertIn("سقف مجاز", cb_same_exhausted.answer.call_args.args[0])
        self.assertEqual(
            (await self.db.get_order_details(order.order_id))["used_2fa_requests"], 1
        )

        # 3b. With remaining quota (max=2), tapping again during the active code's window
        # MUST NOT re-deliver the old code — instead it starts the countdown timer until the next code!
        plan_two = await self.db.create_plan("Two Shots", 100000, max_2fa_requests=2)
        order_two = await self.db.purchase_plan(
            1202, await self.db.create_purchase_token(1202, plan_two)
        )
        user_handlers._last_totp_request.pop((1202, order_two.order_id), None)

        def make_two_cb() -> MagicMock:
            cb = MagicMock()
            cb.data = f"order:2fa:{order_two.order_id}"
            cb.from_user.id = 1202
            cb.from_user.username = "quota_one"
            cb.from_user.full_name = "Quota One"
            cb.answer = AsyncMock()
            cd_m = MagicMock()
            cd_m.edit_text = AsyncMock()
            cb.message.answer = AsyncMock(return_value=cd_m)
            return cb

        cb_first = make_two_cb()
        with patch("handlers.user.generate_totp_code", return_value=("444444", 26)):
            await user_handlers.cb_order_2fa(cb_first, MagicMock(), self.db, settings)
        self.assertEqual(
            (await self.db.get_order_details(order_two.order_id))["used_2fa_requests"], 1
        )

        await self.db.conn.execute(
            "UPDATE twofa_requests SET created_at = ? WHERE order_id = ?",
            (ten_sec_ago, order_two.order_id),
        )
        user_handlers._last_totp_request.pop((1202, order_two.order_id), None)

        cb_during_active = make_two_cb()
        with patch("handlers.user.generate_totp_code", return_value=("444444", 19)):
            await user_handlers.cb_order_2fa(
                cb_during_active, MagicMock(), self.db, settings
            )
        sent_text = cb_during_active.message.answer.call_args.args[0]
        self.assertNotIn("444444", sent_text)
        self.assertNotIn("این همان کد فعال قبلی است", sent_text)
        self.assertIn("هنوز فعال است", sent_text)
        self.assertIn("19 ثانیه", sent_text)
        self.assertEqual(
            (await self.db.get_order_details(order_two.order_id))["used_2fa_requests"], 1
        )
        await user_handlers.cancel_user_background_tasks()

        # 4. Once a NEW code appears while quota is 1/1, it is properly rejected with limit_reached
        user_handlers._last_totp_request.pop((1202, order.order_id), None)
        cb_new = make_cb()
        with patch("handlers.user.generate_totp_code", return_value=("333333", 28)):
            await user_handlers.cb_order_2fa(cb_new, MagicMock(), self.db, settings)
        self.assertTrue(cb_new.answer.call_args.kwargs.get("show_alert"))
        self.assertIn("سقف مجاز", cb_new.answer.call_args.args[0])
        self.assertEqual(
            (await self.db.get_order_details(order.order_id))["used_2fa_requests"], 1
        )

    async def test_sqlite_fsm_storage_survives_restart(self) -> None:
        from aiogram.fsm.storage.base import StorageKey

        from db import SQLiteStorage
        from states.forms import TopUpStates

        key_a = StorageKey(bot_id=1, chat_id=777, user_id=777, thread_id=None)
        key_b = StorageKey(bot_id=1, chat_id=777, user_id=777, thread_id=0)
        storage1 = SQLiteStorage(self.db)
        await storage1.set_state(key_a, TopUpStates.waiting_receipt)
        await storage1.set_data(
            key_a, {"amount": 250000, "payment_msg_id": 42, "back_to_plan_id": 3}
        )
        await storage1.set_state(key_b, TopUpStates.choosing_amount)

        # Simulate full bot restart by closing DB and reopening a new Database + SQLiteStorage
        await self.db.close()
        self.db = Database(self.db_path)
        await self.db.connect()
        storage2 = SQLiteStorage(self.db)

        self.assertEqual(await storage2.get_state(key_a), TopUpStates.waiting_receipt.state)
        self.assertEqual(
            await storage2.get_data(key_a),
            {"amount": 250000, "payment_msg_id": 42, "back_to_plan_id": 3},
        )
        # Distinct thread_id (None vs 0) must not collide
        self.assertEqual(await storage2.get_state(key_b), TopUpStates.choosing_amount.state)

        # Clearing state and data removes the row from fsm_states
        await storage2.set_state(key_a, None)
        await storage2.set_data(key_a, {})
        self.assertIsNone(await storage2.get_state(key_a))
        self.assertEqual(await storage2.get_data(key_a), {})

    async def test_broadcast_retries_on_telegram_retry_after(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.methods import CopyMessage

        from handlers.admin import _copy_with_retry, cb_admin_broadcast_confirm
        from states.forms import AdminBroadcastStates

        method = CopyMessage(chat_id=1, from_chat_id=999, message_id=10)
        bot = MagicMock()
        bot.copy_message = AsyncMock(
            side_effect=[
                TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=2),
                TelegramRetryAfter(method=method, message="Too Many Requests", retry_after=1),
                MagicMock(),
            ]
        )

        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        with patch("handlers.admin.asyncio.sleep", side_effect=fake_sleep):
            ok = await _copy_with_retry(bot, chat_id=1, from_chat_id=999, message_id=10)
        self.assertTrue(ok)
        self.assertEqual(bot.copy_message.await_count, 3)
        self.assertEqual(slept, [2.5, 1.5])

        # TelegramForbiddenError fails immediately without retry
        bot.copy_message = AsyncMock(
            side_effect=TelegramForbiddenError(method=method, message="Blocked")
        )
        ok_blocked = await _copy_with_retry(bot, chat_id=2, from_chat_id=999, message_id=10)
        self.assertFalse(ok_blocked)
        self.assertEqual(bot.copy_message.await_count, 1)

        # Full confirm handler counts RetryAfter-recovered message as SENT, not failed
        await self.db.upsert_user(1301, "r1", "Retry User")
        storage = MemoryStorage()
        state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=999, user_id=999))
        await state.set_state(AdminBroadcastStates.confirming_send)
        await state.update_data(broadcast_chat_id=999, broadcast_message_id=77)
        bot.copy_message = AsyncMock(
            side_effect=[
                TelegramRetryAfter(method=method, message="Flood", retry_after=1),
                MagicMock(),
            ]
        )
        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        cb = MagicMock()
        cb.from_user.id = 999
        cb.answer = AsyncMock()
        cb.message.edit_text = AsyncMock(return_value=status_msg)
        from handlers.admin import _background_tasks

        with patch("handlers.admin.asyncio.sleep", side_effect=fake_sleep):
            await cb_admin_broadcast_confirm(cb, state, bot, self.db)
            # Handler returned immediately after spawning background task
            self.assertEqual(len(_background_tasks), 1)
            await asyncio.gather(*list(_background_tasks))
        self.assertEqual(len(_background_tasks), 0)
        final_text = status_msg.edit_text.call_args.args[0]
        self.assertIn("ارسال موفق: <b>1</b>", final_text)
        self.assertIn("ناموفق (بلاک/خطا): <b>0</b>", final_text)

    async def test_global_error_handler_catches_and_sanitizes(self) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage
        from aiogram.types import ErrorEvent

        from main import handle_global_error

        # Callback query error -> handled, alert shown, secret NOT leaked
        cb_update = MagicMock()
        cb_update.update_id = 1
        cb_update.callback_query = MagicMock()
        cb_update.callback_query.answer = AsyncMock()
        cb_update.message = None
        event_cb = ErrorEvent.model_construct(
            update=cb_update,
            exception=RuntimeError("SECRET_PASSWORD_123"),
        )
        with self.assertLogs("main", level="ERROR"):
            handled_cb = await handle_global_error(event_cb)
        self.assertTrue(handled_cb)
        cb_update.callback_query.answer.assert_awaited_once()
        alert_text = cb_update.callback_query.answer.call_args.args[0]
        self.assertNotIn("SECRET_PASSWORD_123", alert_text)
        self.assertTrue(cb_update.callback_query.answer.call_args.kwargs.get("show_alert"))

        # Message error -> handled, safe notice sent, secret NOT leaked
        msg_update = MagicMock()
        msg_update.update_id = 2
        msg_update.callback_query = None
        msg_update.message = MagicMock()
        msg_update.message.answer = AsyncMock()
        event_msg = ErrorEvent.model_construct(
            update=msg_update,
            exception=RuntimeError("TOP_SECRET_TOKEN"),
        )
        with self.assertLogs("main", level="ERROR"):
            handled_msg = await handle_global_error(event_msg)
        self.assertTrue(handled_msg)
        msg_update.message.answer.assert_awaited_once()
        self.assertNotIn("TOP_SECRET_TOKEN", msg_update.message.answer.call_args.args[0])

        # TelegramForbiddenError -> swallowed quietly without attempting reply
        forb_update = MagicMock()
        forb_update.update_id = 3
        forb_update.callback_query = None
        forb_update.message = MagicMock()
        forb_update.message.answer = AsyncMock()
        forb_event = ErrorEvent.model_construct(
            update=forb_update,
            exception=TelegramForbiddenError(
                method=SendMessage(chat_id=1, text="x"), message="Forbidden"
            ),
        )
        handled_forb = await handle_global_error(forb_event)
        self.assertTrue(handled_forb)
        forb_update.message.answer.assert_not_awaited()

    async def test_private_chat_only_and_requirements_version(self) -> None:
        from datetime import datetime, timezone
        from pathlib import Path
        from unittest.mock import AsyncMock

        from aiogram import Dispatcher
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.types import CallbackQuery, Chat, Message, Update, User

        from config import Settings
        from handlers import admin_router, user_router

        req_text = Path("requirements.txt").read_text(encoding="utf-8")
        self.assertIn("aiogram>=3.34.0,<4.0.0", req_text)

        admin_id = 999
        settings = Settings(
            bot_token="1:test",
            admin_ids=frozenset({admin_id}),
            database_path=self.db_path,
            default_card_number="6037",
            default_card_holder="Test",
            default_support_username="@test",
            default_min_topup=50000,
        )
        dp = Dispatcher(storage=MemoryStorage())
        dp["db"] = self.db
        dp["settings"] = settings
        dp.include_router(admin_router)
        dp.include_router(user_router)

        bot_mock = AsyncMock()
        bot_mock.id = 1

        try:
            for chat_type in ("group", "supergroup", "channel"):
                group_chat = Chat(id=-10012345, type=chat_type, title="Grp")
                sender = User(id=admin_id, is_bot=False, first_name="Admin")

                # /start and /admin messages in non-private chat must be ignored
                for idx, txt in enumerate(("/start", "/admin"), start=1):
                    upd = Update(
                        update_id=idx,
                        message=Message(
                            message_id=idx,
                            date=datetime.now(timezone.utc),
                            chat=group_chat,
                            from_user=sender,
                            text=txt,
                        ),
                    )
                    await dp.feed_update(bot_mock, upd)

                # Callbacks originating from non-private chat must be ignored
                for idx, cb_data in enumerate(("adm:menu", "cat:list", "order:2fa:1"), start=10):
                    msg = Message(
                        message_id=idx,
                        date=datetime.now(timezone.utc),
                        chat=group_chat,
                        from_user=sender,
                        text="btn",
                    )
                    upd = Update(
                        update_id=idx,
                        callback_query=CallbackQuery(
                            id=f"cb-{idx}",
                            from_user=sender,
                            chat_instance="inst",
                            message=msg,
                            data=cb_data,
                        ),
                    )
                    await dp.feed_update(bot_mock, upd)

            # None of those non-private updates should send any bot response
            self.assertEqual(bot_mock.call_count, 0)
            self.assertIsNone(await self.db.get_user(admin_id))

            # Private chat /start still works normally
            priv_upd = Update(
                update_id=99,
                message=Message(
                    message_id=99,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=admin_id, type="private"),
                    from_user=User(id=admin_id, is_bot=False, first_name="Admin"),
                    text="/start",
                ),
            )
            await dp.feed_update(bot_mock, priv_upd)
            self.assertGreater(bot_mock.call_count, 0)
            self.assertIsNotNone(await self.db.get_user(admin_id))
        finally:
            dp.sub_routers.clear()
            admin_router._parent_router = None
            user_router._parent_router = None

    async def test_album_two_photos_creates_single_topup_with_event_isolation(self) -> None:
        from datetime import datetime, timezone
        from unittest.mock import AsyncMock

        from aiogram import Dispatcher
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import SimpleEventIsolation
        from aiogram.types import Chat, Message, PhotoSize, Update, User

        from config import Settings
        from db import SQLiteStorage
        from handlers import admin_router, user_router
        from states.forms import TopUpStates

        uid = 2001
        await self.db.upsert_user(uid, "album_user", "Album User")
        storage = SQLiteStorage(self.db)
        isolation = SimpleEventIsolation()
        settings = Settings(
            bot_token="1:test",
            admin_ids=frozenset({999}),
            database_path=self.db_path,
            default_card_number="6037",
            default_card_holder="Test",
            default_support_username="@test",
            default_min_topup=50000,
        )
        dp = Dispatcher(storage=storage, events_isolation=isolation)
        dp["db"] = self.db
        dp["settings"] = settings
        dp.include_router(admin_router)
        dp.include_router(user_router)

        state = FSMContext(
            storage=storage,
            key=StorageKey(bot_id=1, chat_id=uid, user_id=uid),
        )
        await state.set_state(TopUpStates.waiting_receipt)
        await state.update_data(amount=150000)

        bot_mock = AsyncMock()
        bot_mock.id = 1
        bot_mock.send_photo = AsyncMock()

        def make_photo_update(update_id: int, file_id: str) -> Update:
            return Update(
                update_id=update_id,
                message=Message(
                    message_id=update_id,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=uid, type="private"),
                    from_user=User(id=uid, is_bot=False, first_name="Album"),
                    media_group_id="album_99",
                    photo=[
                        PhotoSize(
                            file_id=file_id,
                            file_unique_id=f"uniq_{file_id}",
                            width=800,
                            height=600,
                        )
                    ],
                ),
            )

        try:
            await asyncio.gather(
                dp.feed_update(bot_mock, make_photo_update(1, "photo_1")),
                dp.feed_update(bot_mock, make_photo_update(2, "photo_2")),
            )
            pending = await self.db.list_pending_topups()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["amount"], 150000)
            self.assertIsNone(await state.get_state())
        finally:
            await isolation.close()
            dp.sub_routers.clear()
            admin_router._parent_router = None
            user_router._parent_router = None

    async def test_configure_bot_commands_hides_admin_from_regular_users(self) -> None:
        from unittest.mock import AsyncMock

        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SetMyCommands
        from aiogram.types import (
            BotCommandScopeAllPrivateChats,
            BotCommandScopeChat,
            BotCommandScopeDefault,
        )

        from main import configure_bot_commands

        bot = AsyncMock()
        bot.set_my_commands = AsyncMock(
            side_effect=[
                None,  # default
                None,  # all private chats
                None,  # admin 111
                TelegramBadRequest(
                    method=SetMyCommands(commands=[]), message="chat not found"
                ),  # admin 222 hasn't started bot yet
            ]
        )

        await configure_bot_commands(bot, frozenset({111, 222}))
        calls = bot.set_my_commands.call_args_list
        self.assertEqual(len(calls), 4)

        # Default and all-private scopes contain ONLY /start
        self.assertIsInstance(calls[0].kwargs["scope"], BotCommandScopeDefault)
        self.assertEqual([c.command for c in calls[0].args[0]], ["start"])
        self.assertIsInstance(calls[1].kwargs["scope"], BotCommandScopeAllPrivateChats)
        self.assertEqual([c.command for c in calls[1].args[0]], ["start"])

        # Admin scopes contain /start and /admin; API error for 222 does not abort startup
        self.assertIsInstance(calls[2].kwargs["scope"], BotCommandScopeChat)
        self.assertEqual(calls[2].kwargs["scope"].chat_id, 111)
        self.assertEqual([c.command for c in calls[2].args[0]], ["start", "admin"])
        self.assertEqual(calls[3].kwargs["scope"].chat_id, 222)

    async def test_live_prorated_purchase_expiry_exclusion_and_price_guard(self) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock, MagicMock

        from handlers.user import cb_cat_view, cb_plan_view

        now_utc = datetime.now(timezone.utc)
        expired_iso = (now_utc - timedelta(days=2)).isoformat(timespec="seconds")
        exp_17_iso = (now_utc + timedelta(days=17) - timedelta(seconds=10)).isoformat(
            timespec="seconds"
        )
        exp_25_iso = (now_utc + timedelta(days=25) - timedelta(seconds=10)).isoformat(
            timespec="seconds"
        )

        await self.db.upsert_user(3001, "prorated", "Prorated User")
        # Wallet has exact prorated price (107,000), LESS than full 190,000 price!
        await self.db.adjust_balance(3001, 107000, "topup", actor_id=1)

        cat_id = await self.db.create_category("ویندسکرایب ۱ ماهه")
        plan_id = await self.db.create_plan(
            "تک کاربر", 190000, duration_days=30, category_id=cat_id
        )

        # Expired account must be ignored by stock checks and counted in expired_accounts
        await self.db.add_account("old_expired", "pw", expires_at=expired_iso)
        self.assertEqual(await self.db.count_active_accounts(), 0)
        self.assertIsNone(await self.db.get_next_available_account())
        stats = await self.db.get_stats()
        self.assertEqual(stats["active_accounts"], 0)
        self.assertEqual(stats["expired_accounts"], 1)

        # Add valid account with 17 days left -> 190,000 * 17 / 30 = 107,666 -> 107,000
        acc1_id = await self.db.add_account("acc_17d", "pw1", expires_at=exp_17_iso)
        self.assertEqual(await self.db.count_active_accounts(), 1)

        # Category price table shows FULL period price (190,000 تومان), NOT prorated price
        cat_cb = MagicMock()
        cat_cb.data = f"cat:view:{cat_id}"
        cat_cb.from_user.id = 3001
        cat_cb.from_user.username = "prorated"
        cat_cb.from_user.full_name = "Prorated User"
        cat_cb.answer = AsyncMock()
        cat_cb.message.edit_text = AsyncMock()
        await cb_cat_view(cat_cb, self.db)
        cat_markup = cat_cb.message.edit_text.call_args.kwargs["reply_markup"]
        self.assertEqual(cat_markup.inline_keyboard[1][0].text, "190,000 تومان")
        self.assertNotIn("17 روز", cat_cb.message.edit_text.call_args.args[0])

        # Plan detail shows 107,000, considers user able to afford it, and binds quoted_price=107000
        view_cb = MagicMock()
        view_cb.data = f"plan:view:{plan_id}"
        view_cb.from_user.id = 3001
        view_cb.from_user.username = "prorated"
        view_cb.from_user.full_name = "Prorated User"
        view_cb.answer = AsyncMock()
        view_cb.message.edit_text = AsyncMock()
        await cb_plan_view(view_cb, self.db)
        view_text = view_cb.message.edit_text.call_args.args[0]
        view_markup = view_cb.message.edit_text.call_args.kwargs["reply_markup"]
        self.assertIn("107,000 تومان", view_text)
        self.assertIn("17 روز", view_text)
        self.assertIn("190,000 تومان", view_text)
        buy_token = view_markup.inline_keyboard[0][0].callback_data.split(":", 2)[2]

        # If admin changes expiry BEFORE user confirms -> price_changed error prevents unexpected charge
        await self.db.update_account_expiry(acc1_id, exp_25_iso)
        with self.assertRaises(PurchaseError) as ctx_price:
            await self.db.purchase_plan(3001, buy_token)
        self.assertEqual(ctx_price.exception.code, "price_changed")
        self.assertEqual((await self.db.get_user(3001))["balance"], 107000)

        # Revert to 17 days and purchase succeeds at exact 107,000 Toman
        await self.db.update_account_expiry(acc1_id, exp_17_iso)
        res = await self.db.purchase_plan(3001, buy_token)
        self.assertEqual(res.price_paid, 107000)
        self.assertEqual(res.remaining_days, 17)
        self.assertEqual(res.duration_days, 30)
        self.assertEqual(res.new_balance, 0)
        self.assertEqual(res.username, "acc_17d")

        # When account has MORE remaining days than plan duration (e.g. 369 vs 30),
        # hide the "اعتبار باقی‌مانده اکانت" line from both detail & delivery messages
        from handlers.user import cb_plan_buy

        exp_369_iso = (now_utc + timedelta(days=369) - timedelta(seconds=10)).isoformat(
            timespec="seconds"
        )
        await self.db.update_account_expiry(acc1_id, exp_369_iso)
        await self.db.adjust_balance(3001, 190000, "topup2", actor_id=1)

        view_cb2 = MagicMock()
        view_cb2.data = f"plan:view:{plan_id}"
        view_cb2.from_user.id = 3001
        view_cb2.from_user.username = "prorated"
        view_cb2.from_user.full_name = "Prorated User"
        view_cb2.answer = AsyncMock()
        view_cb2.message.edit_text = AsyncMock()
        await cb_plan_view(view_cb2, self.db)
        view_text2 = view_cb2.message.edit_text.call_args.args[0]
        self.assertNotIn("اعتبار باقی‌مانده اکانت", view_text2)
        self.assertNotIn("369", view_text2)
        self.assertIn("190,000 تومان", view_text2)

        buy_cb_data2 = (
            view_cb2.message.edit_text.call_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data
        )
        buy_cb2 = MagicMock()
        buy_cb2.data = buy_cb_data2
        buy_cb2.from_user.id = 3001
        buy_cb2.from_user.username = "prorated"
        buy_cb2.from_user.full_name = "Prorated User"
        buy_cb2.answer = AsyncMock()
        buy_cb2.message.edit_text = AsyncMock()
        buy_cb2.message.answer = AsyncMock()
        await cb_plan_buy(buy_cb2, self.db)
        delivered_text2 = buy_cb2.message.answer.call_args.args[0]
        self.assertNotIn("اعتبار باقی‌مانده اکانت", delivered_text2)
        self.assertNotIn("369", delivered_text2)


if __name__ == "__main__":
    unittest.main()
