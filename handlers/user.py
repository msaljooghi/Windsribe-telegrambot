from __future__ import annotations

import logging
import time
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from config import Settings
from db import Database, PurchaseError, TwoFARequestError
from keyboards.admin_kb import admin_2fa_action_kb, admin_topup_action_kb
from keyboards.user_kb import (
    BTN_BUY,
    BTN_ORDERS,
    BTN_RULES,
    BTN_SUPPORT,
    BTN_WALLET,
    cancel_inline_kb,
    delivery_2fa_kb,
    main_menu_kb,
    order_detail_kb,
    orders_list_kb,
    plan_detail_kb,
    plans_list_kb,
    topup_confirm_amount_kb,
    totp_refresh_kb,
    wallet_menu_kb,
)
from states.forms import TopUpStates
from utils import (
    escape,
    format_toman,
    generate_totp_code,
    parse_positive_int,
    user_display_html,
)

logger = logging.getLogger(__name__)
router = Router(name="user")

# Simple per-user/order anti-spam cooldown for TOTP button taps (seconds)
_TOTP_COOLDOWN_SECONDS = 5
_last_totp_request: dict[tuple[int, int], float] = {}


def _format_2fa_limit(max_req: int, used_req: int | None = None) -> str:
    if max_req <= 0:
        if used_req is None:
            return "نامحدود"
        return f"{used_req} بار استفاده شده (نامحدود)"
    if used_req is None:
        return f"حداکثر {max_req} بار"
    return f"{used_req} از {max_req} بار"


async def _ensure_user(message_or_cb: Message | CallbackQuery, db: Database) -> dict[str, Any] | None:
    tg_user = message_or_cb.from_user
    if tg_user is None:
        return None
    user = await db.upsert_user(
        user_id=tg_user.id,
        username=tg_user.username,
        full_name=tg_user.full_name,
    )
    if user["is_blocked"]:
        text = "⛔ دسترسی حساب کاربری شما محدود شده است. برای پیگیری با پشتیبانی تماس بگیرید."
        if isinstance(message_or_cb, CallbackQuery):
            await message_or_cb.answer(text, show_alert=True)
        else:
            await message_or_cb.answer(text)
        return None
    return user


async def _send_plans_view(
    target: Message | CallbackQuery, db: Database, *, edit: bool = False
) -> None:
    plans = await db.list_plans(active_only=True)
    if not plans:
        text = "😔 در حال حاضر هیچ پلن فعالی برای فروش وجود ندارد. لطفاً بعداً سر بزنید."
        if isinstance(target, CallbackQuery):
            if edit and target.message:
                await target.message.edit_text(text)
            else:
                await target.message.answer(text)
            await target.answer()
        else:
            await target.answer(text)
        return

    text = "🛒 <b>پلن‌های موجود اکانت ویندسکرایب:</b>\n\nلطفاً پلن مورد نظر خود را انتخاب کنید:"
    in_stock = (await db.count_active_accounts()) > 0
    kb = plans_list_kb(plans, in_stock=in_stock)
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        else:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.message(CommandStart())
async def cmd_start(
    message: Message, state: FSMContext, db: Database, settings: Settings
) -> None:
    await state.clear()
    user = await _ensure_user(message, db)
    if not user:
        return

    welcome = await db.get_setting("welcome_message")
    balance_text = format_toman(int(user["balance"]))
    text = f"{escape(welcome)}\n\n💰 موجودی فعلی کیف پول: <b>{balance_text}</b>"
    await message.answer(
        text,
        reply_markup=main_menu_kb(is_admin=settings.is_admin(message.from_user.id)),
    )


@router.callback_query(F.data == "cancel_flow")
async def cb_cancel_flow(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        try:
            await callback.message.edit_text("❌ عملیات لغو شد.")
        except Exception:
            await callback.message.answer("❌ عملیات لغو شد.")
    await callback.answer("لغو شد")


# ---------- Buy Flow ----------


@router.message(F.text == BTN_BUY)
async def msg_buy(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not await _ensure_user(message, db):
        return
    await _send_plans_view(message, db, edit=False)


@router.callback_query(F.data == "plan:list")
async def cb_plan_list(callback: CallbackQuery, db: Database) -> None:
    if not await _ensure_user(callback, db):
        return
    await _send_plans_view(callback, db, edit=True)


@router.callback_query(F.data.startswith("plan:view:"))
async def cb_plan_view(callback: CallbackQuery, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    plan_id = int(callback.data.split(":")[2])
    plan = await db.get_plan(plan_id)
    if not plan or not plan["is_active"]:
        await callback.answer("این پلن در دسترس نیست.", show_alert=True)
        return

    price = int(plan["price"])
    balance = int(user["balance"])
    in_stock = (await db.count_active_accounts()) > 0
    can_afford = balance >= price

    desc = f"\n📝 توضیحات: {escape(plan['description'])}" if plan["description"] else ""
    stock_text = "موجود (تحویل آنی) ✅" if in_stock else "ناموجود ❌"
    afford_note = (
        "\n\n✅ موجودی کیف پول شما برای خرید این پلن کافی است."
        if can_afford
        else f"\n\n⚠️ برای خرید این پلن به <b>{format_toman(price - balance)}</b> شارژ بیشتر نیاز دارید."
    )

    text = (
        f"📦 <b>{escape(plan['name'])}</b>"
        f"{desc}\n\n"
        f"💵 قیمت: <b>{format_toman(price)}</b>\n"
        f"📅 مدت اعتبار: <b>{plan['duration_days']} روز</b>\n"
        f"🔐 سقف دریافت کد 2FA: <b>{_format_2fa_limit(int(plan['max_2fa_requests']))}</b>\n"
        f"📊 وضعیت موجودی: <b>{stock_text}</b>\n"
        f"💰 موجودی کیف پول شما: <b>{format_toman(balance)}</b>"
        f"{afford_note}"
    )
    if callback.message:
        await callback.message.edit_text(
            text,
            reply_markup=plan_detail_kb(plan_id, in_stock=in_stock, can_afford=can_afford),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("plan:buy:"))
async def cb_plan_buy(callback: CallbackQuery, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    plan_id = int(callback.data.split(":")[2])
    try:
        result = await db.purchase_plan(user["user_id"], plan_id)
    except PurchaseError as exc:
        await callback.answer(exc.message, show_alert=True)
        return

    twofa_note = (
        "این اکانت دارای کد 2FA خودکار است؛ هر زمان ویندسکرایب کد خواست دکمه زیر را بزنید."
        if result.has_totp
        else "هنگام ورود اگر ویندسکرایب کد 2FA خواست، دکمه زیر را بزنید تا ادمین کد را بلافاصله برای شما ارسال کند."
    )
    text = (
        f"🎉 <b>خرید شما با موفقیت انجام شد!</b>\n\n"
        f"🧾 شماره سفارش: <code>#{result.order_id}</code>\n"
        f"📦 پلن: <b>{escape(result.plan_name)}</b>\n"
        f"💵 مبلغ کسر شده: <b>{format_toman(result.price_paid)}</b>\n"
        f"💰 موجودی باقی‌مانده: <b>{format_toman(result.new_balance)}</b>\n\n"
        f"━━━━━━━━━━━━━━\n"
        f"👤 نام کاربری: <code>{escape(result.username)}</code>\n"
        f"🔑 رمز عبور: <code>{escape(result.password)}</code>\n"
        f"━━━━━━━━━━━━━━\n\n"
        f"🔐 <b>مرحله دریافت کد 2FA:</b>\n{twofa_note}\n"
        f"سقف درخواست 2FA: <b>{_format_2fa_limit(result.max_2fa_requests)}</b>"
    )
    kb = delivery_2fa_kb(result.order_id, has_totp=result.has_totp)
    if callback.message:
        try:
            await callback.message.edit_text(
                f"✅ سفارش <code>#{result.order_id}</code> با موفقیت ثبت و تحویل داده شد."
            )
        except Exception:
            pass
        await callback.message.answer(text, reply_markup=kb)
    await callback.answer("خرید با موفقیت انجام شد! 🎉")


# ---------- Orders & 2FA ----------


async def _send_orders_view(
    target: Message | CallbackQuery, user_id: int, db: Database, *, edit: bool = False
) -> None:
    orders = await db.get_user_orders(user_id, limit=20)
    if not orders:
        text = "📦 شما هنوز هیچ سفارشی ثبت نکرده‌اید.\nاز دکمه «🛒 خرید اکانت» می‌توانید اولین اکانت خود را تهیه کنید."
        if isinstance(target, CallbackQuery):
            if edit and target.message:
                await target.message.edit_text(text)
            else:
                await target.message.answer(text)
            await target.answer()
        else:
            await target.answer(text)
        return

    text = "📦 <b>سفارش‌های اخیر شما:</b>\nبرای مشاهده مشخصات ورود و دریافت کد 2FA روی سفارش کلیک کنید:"
    kb = orders_list_kb(orders)
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        else:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.message(F.text == BTN_ORDERS)
async def msg_orders(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    user = await _ensure_user(message, db)
    if not user:
        return
    await _send_orders_view(message, user["user_id"], db, edit=False)


@router.callback_query(F.data == "order:list")
async def cb_order_list(callback: CallbackQuery, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return
    await _send_orders_view(callback, user["user_id"], db, edit=True)


@router.callback_query(F.data.startswith("order:view:"))
async def cb_order_view(callback: CallbackQuery, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    order_id = int(callback.data.split(":")[2])
    order = await db.get_order_details(order_id)
    if not order or int(order["user_id"]) != user["user_id"]:
        await callback.answer("سفارش یافت نشد.", show_alert=True)
        return

    has_totp = bool(order.get("totp_secret"))
    mode_label = "خودکار (آنی)" if has_totp else "توسط ادمین"
    text = (
        f"🧾 <b>جزئیات سفارش #{order['id']}</b>\n\n"
        f"📦 پلن: <b>{escape(order['plan_name'])}</b>\n"
        f"💵 مبلغ پرداختی: <b>{format_toman(int(order['price_paid']))}</b>\n"
        f"🔐 نحوه تحویل 2FA: <b>{mode_label}</b>\n"
        f"📊 تعداد دریافت 2FA: <b>{_format_2fa_limit(int(order['max_2fa_requests']), int(order['used_2fa_requests']))}</b>\n\n"
        f"━━━━━━━━━━━━━━\n"
        f"👤 نام کاربری: <code>{escape(order['username'])}</code>\n"
        f"🔑 رمز عبور: <code>{escape(order['password'])}</code>\n"
        f"━━━━━━━━━━━━━━"
    )
    if callback.message:
        await callback.message.edit_text(
            text, reply_markup=order_detail_kb(order_id, has_totp=has_totp)
        )
    await callback.answer()


@router.callback_query(F.data.startswith("order:2fa:"))
async def cb_order_2fa(
    callback: CallbackQuery, bot: Bot, db: Database, settings: Settings
) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    order_id = int(callback.data.split(":")[2])
    order = await db.get_order_details(order_id)
    if not order or int(order["user_id"]) != user["user_id"]:
        await callback.answer("سفارش یافت نشد.", show_alert=True)
        return

    if not order.get("account_active"):
        await callback.answer(
            "این اکانت موقتاً غیرفعال است. لطفاً با پشتیبانی تماس بگیرید.",
            show_alert=True,
        )
        return

    totp_secret = order.get("totp_secret")
    if totp_secret:
        key = (user["user_id"], order_id)
        now = time.monotonic()
        last = _last_totp_request.get(key, 0.0)
        if now - last < _TOTP_COOLDOWN_SECONDS:
            wait_sec = int(_TOTP_COOLDOWN_SECONDS - (now - last)) + 1
            await callback.answer(
                f"لطفاً {wait_sec} ثانیه صبر کنید و دوباره امتحان کنید.",
                show_alert=True,
            )
            return

        try:
            code, remaining = generate_totp_code(str(totp_secret))
        except Exception:
            logger.exception("Failed to generate TOTP code for order %s", order_id)
            await callback.answer(
                "خطا در تولید خودکار کد 2FA. لطفاً به پشتیبانی پیام دهید.",
                show_alert=True,
            )
            return

        try:
            await db.record_totp_delivery(order_id, user["user_id"], code)
        except TwoFARequestError as exc:
            await callback.answer(exc.message, show_alert=True)
            return

        _last_totp_request[key] = now
        updated = await db.get_order_details(order_id)
        usage_line = _format_2fa_limit(
            int(updated["max_2fa_requests"]), int(updated["used_2fa_requests"])
        )
        expire_warning = (
            "\n⚠️ این کد تا چند ثانیه دیگر منقضی می‌شود؛ در صورت نیاز روی «دریافت کد جدید» بزنید."
            if remaining <= 6
            else ""
        )
        text = (
            f"🔐 <b>کد 2FA سفارش #{order_id}</b>\n\n"
            f"کد ورود: <code>{escape(code)}</code>\n"
            f"⏳ اعتبار باقی‌مانده: <b>{remaining} ثانیه</b>\n"
            f"📊 مصرف 2FA: <b>{usage_line}</b>"
            f"{expire_warning}"
        )
        if callback.message:
            await callback.message.answer(text, reply_markup=totp_refresh_kb(order_id))
        await callback.answer("کد 2FA تولید شد ✅")
        return

    # Manual 2FA flow -> send request to admins
    try:
        req_id = await db.create_manual_2fa_request(order_id, user["user_id"])
    except TwoFARequestError as exc:
        await callback.answer(exc.message, show_alert=True)
        return

    admin_text = (
        f"🔐 <b>درخواست جدید کد 2FA (#{req_id})</b>\n\n"
        f"🧾 سفارش: <code>#{order_id}</code> ({escape(order['plan_name'])})\n"
        f"👤 مشتری: {user_display_html(user['user_id'], user['full_name'], user.get('username'))}\n"
        f"🔑 اکانت: <code>{escape(order['username'])}</code>\n\n"
        f"لطفاً کد 2FA را برای مشتری ارسال کنید:"
    )
    notified = 0
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(
                admin_id, admin_text, reply_markup=admin_2fa_action_kb(req_id)
            )
            notified += 1
        except Exception:
            logger.exception("Failed to notify admin %s for 2FA request %s", admin_id, req_id)

    if notified == 0:
        logger.warning("No admins were notified for 2FA request %s", req_id)

    if callback.message:
        await callback.message.answer(
            f"⏳ درخواست کد 2FA شما (شماره <code>#{req_id}</code>) برای ادمین ارسال شد.\n"
            "به محض پاسخ ادمین، کد همین‌جا برای شما ارسال می‌شود."
        )
    await callback.answer("درخواست به ادمین ارسال شد ✅")


# ---------- Wallet & Top-up Flow ----------


@router.message(F.text == BTN_WALLET)
async def msg_wallet(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    user = await _ensure_user(message, db)
    if not user:
        return

    min_topup = int(await db.get_setting("min_topup", "50000"))
    text = (
        f"💰 <b>کیف پول شما</b>\n\n"
        f"موجودی فعلی: <b>{format_toman(int(user['balance']))}</b>\n"
        f"حداقل مبلغ شارژ: <b>{format_toman(min_topup)}</b>\n\n"
        "برای افزایش موجودی از دکمه زیر استفاده کنید:"
    )
    await message.answer(text, reply_markup=wallet_menu_kb())


@router.callback_query(F.data == "wallet:topup")
async def cb_wallet_topup(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    min_topup = int(await db.get_setting("min_topup", "50000"))
    await state.set_state(TopUpStates.waiting_amount)
    text = (
        f"💳 <b>شارژ کیف پول (کارت به کارت)</b>\n\n"
        f"مبلغ مورد نظر برای شارژ را به <b>تومان</b> وارد کنید یا یکی از گزینه‌های زیر را بزنید:\n"
        f"(حداقل مبلغ: <b>{format_toman(min_topup)}</b>)"
    )
    if callback.message:
        await callback.message.answer(text, reply_markup=topup_confirm_amount_kb())
    await callback.answer()


async def _show_card_instructions(
    target: Message | CallbackQuery, state: FSMContext, db: Database, amount: int
) -> None:
    min_topup = int(await db.get_setting("min_topup", "50000"))
    if amount < min_topup:
        msg = f"⚠️ حداقل مبلغ شارژ <b>{format_toman(min_topup)}</b> است. لطفاً مبلغ معتبر وارد کنید."
        if isinstance(target, CallbackQuery):
            await target.answer(f"حداقل مبلغ شارژ {format_toman(min_topup)} است.", show_alert=True)
        else:
            await target.answer(msg, reply_markup=cancel_inline_kb())
        return

    card_number = await db.get_setting("card_number", "تنظیم نشده")
    card_holder = await db.get_setting("card_holder", "تنظیم نشده")

    await state.update_data(amount=amount)
    await state.set_state(TopUpStates.waiting_receipt)

    text = (
        f"💳 <b>اطلاعات واریز کارت به کارت</b>\n\n"
        f"💵 مبلغ قابل واریز: <b>{format_toman(amount)}</b>\n"
        f"🔢 شماره کارت: <code>{escape(card_number)}</code>\n"
        f"👤 به نام: <b>{escape(card_holder)}</b>\n\n"
        "پس از واریز، <b>تصویر یا فایل رسید پرداخت</b> را همین‌جا ارسال کنید.\n"
        "(می‌توانید شماره پیگیری را در کپشن رسید بنویسید.)"
    )
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=cancel_inline_kb())
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=cancel_inline_kb())


@router.callback_query(TopUpStates.waiting_amount, F.data.startswith("topup:preset:"))
async def cb_topup_preset(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    amount = int(callback.data.split(":")[2])
    await _show_card_instructions(callback, state, db, amount)


@router.message(TopUpStates.waiting_amount, F.text)
async def msg_topup_amount(message: Message, state: FSMContext, db: Database) -> None:
    amount = parse_positive_int(message.text or "")
    if amount is None:
        await message.answer(
            "⚠️ لطفاً مبلغ را فقط به صورت عدد (تومان) وارد کنید، مثلاً: <code>150000</code>",
            reply_markup=cancel_inline_kb(),
        )
        return
    await _show_card_instructions(message, state, db, amount)


@router.message(TopUpStates.waiting_receipt, F.photo | F.document)
async def msg_topup_receipt(
    message: Message, state: FSMContext, bot: Bot, db: Database, settings: Settings
) -> None:
    user = await _ensure_user(message, db)
    if not user:
        await state.clear()
        return

    data = await state.get_data()
    amount = int(data.get("amount", 0))
    if amount <= 0:
        await state.clear()
        await message.answer("⚠️ مشکلی پیش آمد. لطفاً دوباره فرآیند شارژ را شروع کنید.")
        return

    if message.photo:
        file_id = message.photo[-1].file_id
        receipt_type = "photo"
    else:
        assert message.document is not None
        file_id = message.document.file_id
        receipt_type = "document"

    caption_note = (message.caption or "").strip()
    topup_id = await db.create_topup(
        user_id=user["user_id"],
        amount=amount,
        receipt_file_id=file_id,
        receipt_type=receipt_type,
        user_note=caption_note,
    )
    await state.clear()

    admin_caption = (
        f"💳 <b>درخواست شارژ جدید (#{topup_id})</b>\n\n"
        f"👤 کاربر: {user_display_html(user['user_id'], user['full_name'], user.get('username'))}\n"
        f"💵 مبلغ: <b>{format_toman(amount)}</b>"
    )
    if caption_note:
        admin_caption += f"\n📝 توضیح کاربر: {escape(caption_note)}"

    kb = admin_topup_action_kb(topup_id)
    for admin_id in settings.admin_ids:
        try:
            if receipt_type == "photo":
                await bot.send_photo(
                    admin_id, photo=file_id, caption=admin_caption, reply_markup=kb
                )
            else:
                await bot.send_document(
                    admin_id, document=file_id, caption=admin_caption, reply_markup=kb
                )
        except Exception:
            logger.exception("Failed to notify admin %s for topup %s", admin_id, topup_id)

    await message.answer(
        f"✅ رسید پرداخت شما با شماره پیگیری <code>#{topup_id}</code> ثبت شد.\n"
        f"💵 مبلغ: <b>{format_toman(amount)}</b>\n\n"
        "پس از بررسی و تایید توسط ادمین، کیف پول شما شارژ شده و به شما اطلاع داده می‌شود."
    )


@router.message(TopUpStates.waiting_receipt)
async def msg_topup_receipt_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ لطفاً <b>تصویر یا فایل رسید پرداخت</b> را ارسال کنید یا دکمه انصراف را بزنید.",
        reply_markup=cancel_inline_kb(),
    )


# ---------- Rules & Support ----------


@router.message(F.text == BTN_RULES)
async def msg_rules(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not await _ensure_user(message, db):
        return
    rules = await db.get_setting("rules_message")
    await message.answer(escape(rules))


@router.message(F.text == BTN_SUPPORT)
async def msg_support(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not await _ensure_user(message, db):
        return
    support = await db.get_setting("support_username", "@support")
    await message.answer(
        f"📞 <b>پشتیبانی فروشگاه</b>\n\n"
        f"در صورت بروز هرگونه سوال یا مشکل با ادمین در ارتباط باشید:\n"
        f"{escape(support)}"
    )
