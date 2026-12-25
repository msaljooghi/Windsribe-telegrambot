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
            ("user1", "pa:ss", "JBSWY3DPEHPK3PXP"),
        )
        # Legacy extra 4th column is safely ignored
        self.assertEqual(
            parse_account_line("user2|pass2||4"),
            ("user2", "pass2", None),
        )
        self.assertEqual(
            parse_account_line("user3:pass3"),
            ("user3", "pass3", None),
        )
        self.assertIsNone(parse_account_line("   # comment"))
        self.assertIsNone(parse_account_line("invalid_no_sep"))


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
        res1, res2 = await asyncio.gather(
            self.db.purchase_plan(201, plan1),
            self.db.purchase_plan(202, plan2),
        )
        self.assertNotEqual(res1.username, res2.username)

        # Third purchase MUST succeed (no capacity limit!)
        res3 = await self.db.purchase_plan(201, plan1)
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
            await self.db.record_totp_delivery(totp_order.order_id, totp_uid, "111111")
            await self.db.record_totp_delivery(totp_order.order_id, totp_uid, "222222")
            with self.assertRaises(TwoFARequestError) as ctx2:
                await self.db.record_totp_delivery(totp_order.order_id, totp_uid, "333333")
            self.assertEqual(ctx2.exception.code, "limit_reached")
        else:
            # plan2 has unlimited 2FA requests
            await self.db.record_totp_delivery(totp_order.order_id, totp_uid, "111111")
            await self.db.record_totp_delivery(totp_order.order_id, totp_uid, "222222")
            await self.db.record_totp_delivery(totp_order.order_id, totp_uid, "333333")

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

        # Same single account can be sold repeatedly across different plans
        r1 = await self.db.purchase_plan(301, plan1)
        r2 = await self.db.purchase_plan(301, plan2)
        r3 = await self.db.purchase_plan(301, plan1)
        self.assertEqual((r1.username, r2.username, r3.username), ("single_full_acc",) * 3)

        acc = await self.db.get_account(acc_id)
        self.assertEqual(acc["used_count"], 3)

        # Disabling the only active account makes purchases return out_of_stock
        await self.db.toggle_account(acc_id)
        self.assertEqual(await self.db.count_active_accounts(), 0)
        with self.assertRaises(PurchaseError) as ctx:
            await self.db.purchase_plan(301, plan1)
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
                res = await migrated_db.purchase_plan(1, 1)
                self.assertEqual(res.username, "legacy_acc")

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

        with self.assertRaises(PurchaseError) as ctx:
            await self.db.purchase_plan(401, plan_id)
        self.assertEqual(ctx.exception.code, "insufficient_balance")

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
        res = await self.db.purchase_plan(501, p1)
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
        detail_kb = plan_detail_kb(p1, category_id=cat1, in_stock=True, can_afford=False)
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
            await self.db.purchase_plan(501, p1)
        self.assertEqual(ctx.exception.code, "plan_unavailable")


if __name__ == "__main__":
    unittest.main()
