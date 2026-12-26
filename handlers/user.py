from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from config import Settings
from db import (
    DEFAULT_PAYMENT_INFO_TEMPLATE,
    DEFAULT_PLAN_DETAIL_TEMPLATE,
    Database,
    PurchaseError,
    TwoFARequestError,
)
from keyboards.admin_kb import admin_2fa_action_kb, admin_topup_action_kb
from keyboards.user_kb import (
    BTN_BACK_PREV,
    BTN_BUY,
    BTN_CANCEL_PAYMENT,
    BTN_CANCEL_RECEIPT,
    BTN_HOME,
    BTN_ORDERS,
    BTN_RULES,
    BTN_SUPPORT,
    BTN_WALLET,
    back_prev_reply_kb,
    cancel_payment_reply_kb,
    cancel_receipt_reply_kb,
    categories_list_kb,
    category_plans_kb,
    confirm_cancel_payment_kb,
    delivery_2fa_kb,
    main_menu_kb,
    order_detail_kb,
    orders_list_kb,
    payment_info_kb,
    plan_detail_kb,
    topup_confirm_amount_kb,
    totp_refresh_kb,
    wallet_menu_kb,
)
from states.forms import TopUpStates
from utils import (
    compute_prorated_price,
    escape,
    format_toman,
    generate_totp_code,
    parse_positive_int,
    render_template,
    user_display_html,
)

logger = logging.getLogger(__name__)
router = Router(name="user")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

# Simple per-user/order anti-spam cooldown for TOTP button taps (seconds)
_TOTP_COOLDOWN_SECONDS = 5
# Refuse to consume quota on a code that is about to expire (seconds left)
_MIN_TOTP_REMAINING_SECONDS = 15
_last_totp_request: dict[tuple[int, int], float] = {}
_active_countdowns: dict[tuple[int, int], float] = {}
_user_background_tasks: set[asyncio.Task[None]] = set()


async def cancel_user_background_tasks() -> None:
    """Cancel and await active user background tasks (e.g. 2FA countdowns) on shutdown."""
    tasks = list(_user_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _format_countdown_text(
    order_id: int, seconds_left: int, *, reason: str = "expiring"
) -> str:
    if reason == "active":
        return (
            f"⏳ <b>کد 2FA قبلی سفارش #{order_id} هنوز فعال است</b>\n\n"
            f"از سهمیه شما کسر نشد.\n"
            f"⏱ زمان باقی‌مانده تا آماده شدن کد جدید: <b>{seconds_left} ثانیه</b>"
        )
    return (
        f"⏳ <b>کد 2FA فعلی سفارش #{order_id} در حال انقضا است</b>\n\n"
        f"برای جلوگیری از سوختن سهمیه، از سهمیه شما کسر نشد.\n"
        f"⏱ زمان باقی‌مانده تا آماده شدن کد جدید: <b>{seconds_left} ثانیه</b>"
    )


async def _run_totp_countdown(
    key: tuple[int, int],
    order_id: int,
    countdown_msg: Message,
    end_at: float,
    initial_seconds: int,
    *,
    reason: str = "expiring",
) -> None:
    last_shown: int = initial_seconds
    try:
        while True:
            remaining_f = end_at - time.monotonic()
            if remaining_f <= 0:
                break
            await asyncio.sleep(min(1.0, max(0.05, remaining_f)))
            remaining_f = end_at - time.monotonic()
            if remaining_f <= 0:
                break
            seconds_left = min(initial_seconds, max(1, math.ceil(remaining_f)))
            if seconds_left != last_shown:
                try:
                    await countdown_msg.edit_text(
                        _format_countdown_text(order_id, seconds_left, reason=reason)
                    )
                    last_shown = seconds_left
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(max(float(exc.retry_after), 0.5))
                    continue
                except TelegramForbiddenError:
                    return
                except TelegramBadRequest as exc:
                    if "not modified" not in str(exc).lower():
                        return
                except TelegramAPIError:
                    logger.warning(
                        "Failed to update 2FA countdown message for order %s",
                        order_id,
                        exc_info=True,
                    )

        try:
            await countdown_msg.edit_text(
                f"✅ <b>کد 2FA جدید سفارش #{order_id} آماده است!</b>\n\n"
                "برای دریافت کد تازه (با اعتبار کامل ۳۰ ثانیه) روی دکمه زیر بزنید:",
                reply_markup=totp_refresh_kb(order_id),
            )
        except TelegramAPIError:
            logger.warning(
                "Failed to finalize 2FA countdown message for order %s",
                order_id,
                exc_info=True,
            )
    except asyncio.CancelledError:
        raise
    finally:
        if _active_countdowns.get(key) == end_at:
            _active_countdowns.pop(key, None)


async def _start_totp_countdown(
    callback: CallbackQuery,
    key: tuple[int, int],
    order_id: int,
    remaining: int,
    *,
    reason: str = "expiring",
) -> None:
    active_end = _active_countdowns.get(key)
    now_after = time.monotonic()
    if active_end is not None and now_after < active_end:
        left = max(1, math.ceil(active_end - now_after))
        await callback.answer(
            f"⏳ شمارش معکوس فعال است؛ لطفاً {left} ثانیه دیگر صبر کنید (از سهمیه شما کسر نشد).",
            show_alert=True,
        )
        return

    end_at = now_after + remaining + 0.2
    _active_countdowns[key] = end_at
    countdown_msg: Message | None = None
    if callback.message:
        try:
            countdown_msg = await callback.message.answer(
                _format_countdown_text(order_id, remaining, reason=reason)
            )
        except Exception:
            _active_countdowns.pop(key, None)
            logger.warning(
                "Failed to send 2FA countdown message for order %s",
                order_id,
                exc_info=True,
            )

    if countdown_msg is not None:
        task = asyncio.create_task(
            _run_totp_countdown(
                key, order_id, countdown_msg, end_at, remaining, reason=reason
            )
        )
        _user_background_tasks.add(task)
        task.add_done_callback(_user_background_tasks.discard)
    else:
        _active_countdowns.pop(key, None)

    alert_lead = (
        f"⏳ کد قبلی هنوز فعال است و تا {remaining} ثانیه دیگر اعتبار دارد (از سهمیه شما کسر نشد)."
        if reason == "active"
        else f"⏳ کد فعلی تا {remaining} ثانیه دیگر منقضی می‌شود و از سهمیه شما کسر نشد."
    )
    await callback.answer(
        f"{alert_lead}\nلطفاً تا پایان شمارش معکوس صبر کنید تا کد جدید آماده شود.",
        show_alert=True,
    )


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


async def _send_home_menu(
    target: Message | CallbackQuery,
    state: FSMContext,
    db: Database,
    settings: Settings,
) -> None:
    await state.clear()
    user = await _ensure_user(target, db)
    if not user:
        return

    welcome = await db.get_setting("welcome_message")
    balance_text = format_toman(int(user["balance"]))
    text = f"{escape(welcome)}\n\n💰 موجودی فعلی کیف پول: <b>{balance_text}</b>"
    kb = main_menu_kb(is_admin=settings.is_admin(target.from_user.id))
    if isinstance(target, CallbackQuery):
        if target.message:
            try:
                await target.message.delete()
            except Exception:
                pass
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


async def _send_categories_view(
    target: Message | CallbackQuery, db: Database, *, edit: bool = False
) -> None:
    categories = await db.list_categories(active_only=True)
    if not categories:
        text = "😔 در حال حاضر هیچ محصول فعالی برای فروش وجود ندارد. لطفاً بعداً سر بزنید."
        if isinstance(target, CallbackQuery):
            if edit and target.message:
                await target.message.edit_text(text)
            elif target.message:
                await target.message.answer(text)
            await target.answer()
        else:
            await target.answer(text)
        return

    text = "انتخاب نوع محصول"
    kb = categories_list_kb(categories)
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


async def _send_category_plans_view(
    callback: CallbackQuery, category_id: int, db: Database
) -> None:
    category = await db.get_category(category_id)
    if not category or not category["is_active"]:
        await callback.answer("این دسته‌بندی در دسترس نیست.", show_alert=True)
        return

    plans = await db.list_plans(active_only=True, category_id=category_id)
    if not plans:
        await callback.answer("فعلاً هیچ پلن فعالی در این دسته‌بندی ثبت نشده است.", show_alert=True)
        return

    in_stock = (await db.count_active_accounts()) > 0
    desc = f"\n{escape(category['description'])}" if category.get("description") else ""
    text = f"<b>انتخاب نوع محصول</b>\n\n📦 {escape(category['name'])}{desc}"
    if callback.message:
        await callback.message.edit_text(
            text, reply_markup=category_plans_kb(plans, in_stock=in_stock)
        )
    await callback.answer()


@router.message(CommandStart())
@router.message(F.text == BTN_HOME)
async def cmd_start(
    message: Message, state: FSMContext, db: Database, settings: Settings
) -> None:
    await _send_home_menu(message, state, db, settings)


@router.callback_query(F.data == "home")
async def cb_home(
    callback: CallbackQuery, state: FSMContext, db: Database, settings: Settings
) -> None:
    await _send_home_menu(callback, state, db, settings)


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == "cancel_flow")
async def cb_cancel_flow(
    callback: CallbackQuery, state: FSMContext, settings: Settings
) -> None:
    await state.clear()
    if callback.message:
        try:
            await callback.message.edit_text("❌ عملیات لغو شد.")
        except Exception:
            await callback.message.answer(
                "❌ عملیات لغو شد.",
                reply_markup=main_menu_kb(is_admin=settings.is_admin(callback.from_user.id)),
            )
    await callback.answer("لغو شد")


# ---------- Buy Flow (Categories -> Variants/Prices -> Confirm) ----------


@router.message(F.text == BTN_BUY)
async def msg_buy(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    if not await _ensure_user(message, db):
        return
    await _send_categories_view(message, db, edit=False)


@router.callback_query(F.data.in_({"cat:list", "plan:list"}))
async def cb_cat_list(callback: CallbackQuery, db: Database) -> None:
    if not await _ensure_user(callback, db):
        return
    await _send_categories_view(callback, db, edit=True)


@router.callback_query(F.data.startswith("cat:view:"))
async def cb_cat_view(callback: CallbackQuery, db: Database) -> None:
    if not await _ensure_user(callback, db):
        return
    category_id = int(callback.data.split(":")[2])
    await _send_category_plans_view(callback, category_id, db)


@router.callback_query(F.data.startswith("plan:view:"))
async def cb_plan_view(callback: CallbackQuery, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    plan_id = int(callback.data.split(":")[2])
    plan = await db.get_plan(plan_id)
    if (
        not plan
        or not plan["is_active"]
        or (plan.get("category_is_active") is not None and not plan["category_is_active"])
    ):
        await callback.answer("این پلن در دسترس نیست.", show_alert=True)
        return

    full_price = int(plan["price"])
    duration_days = int(plan["duration_days"])
    balance = int(user["balance"])
    next_acc = await db.get_next_available_account()
    in_stock = next_acc is not None
    if not in_stock:
        await callback.answer(
            "😔 این محصول در حال حاضر ناموجود است. لطفاً بعداً دوباره بررسی کنید.",
            show_alert=True,
        )
        return
    price, remaining_days = compute_prorated_price(
        full_price, duration_days, next_acc.get("expires_at")
    )
    can_afford = balance >= price

    title_plain = (
        f"{plan['category_name']} — {plan['name']}"
        if plan.get("category_name")
        else str(plan["name"])
    )
    description_raw = str(plan.get("description") or "").strip()
    description_block = (
        f"\n📝 توضیحات: {escape(description_raw)}" if description_raw else ""
    )
    stock_text = "موجود (تحویل آنی) ✅"
    afford_note = (
        "✅ موجودی کیف پول شما برای خرید این پلن کافی است."
        if can_afford
        else f"⚠️ برای خرید این پلن به <b>{format_toman(price - balance)}</b> شارژ بیشتر نیاز دارید."
    )
    if remaining_days is not None and remaining_days < duration_days:
        if price < full_price:
            expiry_note = (
                f"\n⏳ محاسبه لحظه‌ای برای <b>{remaining_days} روز</b> باقی‌مانده "
                f"(قیمت کامل {duration_days} روز: {format_toman(full_price)})"
            )
        else:
            expiry_note = f"\n⏳ اعتبار باقی‌مانده اکانت: <b>{remaining_days} روز</b>"
    else:
        expiry_note = ""

    plan_template = await db.get_setting(
        "plan_detail_template", DEFAULT_PLAN_DETAIL_TEMPLATE
    )
    text = render_template(
        plan_template,
        {
            "title": f"<b>{escape(title_plain)}</b>",
            "category_name": escape(plan.get("category_name") or ""),
            "plan_name": escape(plan["name"]),
            "description": escape(description_raw),
            "description_block": description_block,
            "price": f"<b>{format_toman(price)}</b>",
            "full_price": f"<b>{format_toman(full_price)}</b>",
            "remaining_days": str(remaining_days) if remaining_days is not None else "نامشخص",
            "expiry_note": expiry_note,
            "duration_days": f"<b>{duration_days}</b>",
            "twofa_limit": f"<b>{_format_2fa_limit(int(plan['max_2fa_requests']))}</b>",
            "stock_status": f"<b>{stock_text}</b>",
            "balance": f"<b>{format_toman(balance)}</b>",
            "afford_note": afford_note,
        },
    )
    # Preserve expiry/proration visibility for existing customized templates without {expiry_note}
    if (
        expiry_note
        and "{expiry_note}" not in plan_template
        and "{remaining_days}" not in plan_template
    ):
        text = f"{text}\n{expiry_note.lstrip()}"

    purchase_token: str | None = None
    if in_stock and can_afford:
        purchase_token = await db.create_purchase_token(
            user["user_id"], plan_id, quoted_price=price
        )

    if callback.message:
        await callback.message.edit_text(
            text,
            reply_markup=plan_detail_kb(
                plan_id,
                category_id=int(plan["category_id"]) if plan.get("category_id") is not None else None,
                in_stock=in_stock,
                can_afford=can_afford,
                purchase_token=purchase_token,
            ),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("plan:buy:"))
async def cb_plan_buy(callback: CallbackQuery, db: Database) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return

    parts = (callback.data or "").split(":", 2)
    purchase_token = parts[2].strip() if len(parts) == 3 else ""
    if not purchase_token:
        await callback.answer(
            "شناسه تایید خرید نامعتبر است. لطفاً دوباره محصول را انتخاب کنید.",
            show_alert=True,
        )
        return

    try:
        result = await db.purchase_plan(user["user_id"], purchase_token)
    except PurchaseError as exc:
        await callback.answer(exc.message, show_alert=True)
        return

    twofa_note = (
        "این اکانت دارای کد 2FA خودکار است؛ هر زمان ویندسکرایب کد خواست دکمه زیر را بزنید."
        if result.has_totp
        else "هنگام ورود اگر ویندسکرایب کد 2FA خواست، دکمه زیر را بزنید تا ادمین کد را بلافاصله برای شما ارسال کند."
    )
    show_remaining = (
        result.remaining_days is not None
        and (
            result.duration_days is None
            or result.remaining_days < result.duration_days
        )
    )
    expiry_line = (
        f"⏳ اعتبار باقی‌مانده اکانت: <b>{result.remaining_days} روز</b>\n"
        if show_remaining
        else ""
    )
    text = (
        f"🎉 <b>خرید شما با موفقیت انجام شد!</b>\n\n"
        f"🧾 شماره سفارش: <code>#{result.order_id}</code>\n"
        f"📦 پلن: <b>{escape(result.plan_name)}</b>\n"
        f"💵 مبلغ کسر شده: <b>{format_toman(result.price_paid)}</b>\n"
        f"{expiry_line}"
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
            elif target.message:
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
        elif target.message:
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
        prev = _last_totp_request.get(key)
        if prev is not None and now - prev < _TOTP_COOLDOWN_SECONDS:
            wait_sec = int(_TOTP_COOLDOWN_SECONDS - (now - prev)) + 1
            await callback.answer(
                f"لطفاً {wait_sec} ثانیه صبر کنید و دوباره امتحان کنید.",
                show_alert=True,
            )
            return

        # Reserve cooldown slot synchronously before any await to stop concurrent double-clicks
        _last_totp_request[key] = now

        def _release_cooldown() -> None:
            if _last_totp_request.get(key) == now:
                if prev is None:
                    _last_totp_request.pop(key, None)
                else:
                    _last_totp_request[key] = prev

        try:
            code, remaining = generate_totp_code(str(totp_secret))
        except Exception:
            _release_cooldown()
            logger.exception("Failed to generate TOTP code for order %s", order_id)
            await callback.answer(
                "خطا در تولید خودکار کد 2FA. لطفاً به پشتیبانی پیام دهید.",
                show_alert=True,
            )
            return

        before_used = int(order["used_2fa_requests"])
        max_req = int(order["max_2fa_requests"])
        has_remaining_quota = max_req <= 0 or before_used < max_req
        if remaining <= _MIN_TOTP_REMAINING_SECONDS and has_remaining_quota:
            _release_cooldown()
            await _start_totp_countdown(
                callback, key, order_id, remaining, reason="expiring"
            )
            return

        try:
            await db.record_totp_delivery(
                order_id,
                user["user_id"],
                code,
                cooldown_seconds=_TOTP_COOLDOWN_SECONDS,
                window_seconds=30,
            )
        except TwoFARequestError as exc:
            if exc.code != "cooldown":
                _release_cooldown()
            await callback.answer(exc.message, show_alert=True)
            return
        except Exception:
            _release_cooldown()
            raise

        updated = await db.get_order_details(order_id)
        after_used = int(updated["used_2fa_requests"])
        reused = after_used == before_used
        if reused:
            _release_cooldown()
            if max_req <= 0 or after_used < max_req:
                await _start_totp_countdown(
                    callback, key, order_id, remaining, reason="active"
                )
            else:
                await callback.answer(
                    f"سقف مجاز دریافت کد 2FA برای این سفارش ({max_req} بار) به پایان رسیده است.\n"
                    f"کد قبلی شما همچنان تا {remaining} ثانیه دیگر معتبر است.",
                    show_alert=True,
                )
            return

        usage_line = _format_2fa_limit(int(updated["max_2fa_requests"]), after_used)
        text = (
            f"🔐 <b>کد 2FA سفارش #{order_id}</b>\n\n"
            f"کد ورود: <code>{escape(code)}</code>\n"
            f"⏳ اعتبار باقی‌مانده: <b>{remaining} ثانیه</b>\n"
            f"📊 مصرف 2FA: <b>{usage_line}</b>"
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


# ---------- Wallet & Two-step Card-to-Card Payment Flow ----------


def _topup_back_cb(data: dict[str, Any]) -> str:
    plan_id = data.get("back_to_plan_id")
    if plan_id is not None:
        return f"plan:view:{int(plan_id)}"
    return "wallet:menu"


async def _send_wallet_view(
    target: Message | CallbackQuery, db: Database, user_id: int, *, edit: bool = False
) -> None:
    user = await db.get_user(user_id)
    if not user:
        return
    min_topup = int(await db.get_setting("min_topup", "50000"))
    text = (
        f"💰 <b>کیف پول شما</b>\n\n"
        f"موجودی فعلی: <b>{format_toman(int(user['balance']))}</b>\n"
        f"حداقل مبلغ شارژ: <b>{format_toman(min_topup)}</b>\n\n"
        "برای افزایش موجودی از دکمه زیر استفاده کنید:"
    )
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=wallet_menu_kb())
        elif target.message:
            await target.message.answer(text, reply_markup=wallet_menu_kb())
        await target.answer()
    else:
        await target.answer(text, reply_markup=wallet_menu_kb())


async def _send_topup_amounts_view(
    target: Message | CallbackQuery,
    state: FSMContext,
    db: Database,
    *,
    edit: bool = False,
) -> None:
    data = await state.get_data()
    back_cb = _topup_back_cb(data)
    min_topup = int(await db.get_setting("min_topup", "50000"))
    await state.set_state(TopUpStates.choosing_amount)
    text = (
        "💸 <b>مبلغ مورد نظر را برای شارژ کیف پول انتخاب کنید:</b>\n"
        f"(حداقل مبلغ: <b>{format_toman(min_topup)}</b>)"
    )
    kb = topup_confirm_amount_kb(back_cb=back_cb)
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


def _format_payment_info_text(
    template: str, amount_toman: int, card_number: str, card_holder: str
) -> str:
    amount_rial = amount_toman * 10
    card_clean = card_number.replace("-", "").replace(" ", "")
    return render_template(
        template,
        {
            "amount_toman": f"<b>{amount_toman:,}</b>",
            "amount_rial": f"{amount_rial:,}",
            "card_number": f"<code>{escape(card_clean)}</code>",
            "card_holder": f"<b>{escape(card_holder)}</b>",
        },
    )


async def _show_card_instructions(
    target: Message | CallbackQuery,
    state: FSMContext,
    db: Database,
    amount: int,
) -> None:
    min_topup = int(await db.get_setting("min_topup", "50000"))
    if amount < min_topup:
        msg = f"⚠️ حداقل مبلغ شارژ <b>{format_toman(min_topup)}</b> است. لطفاً مبلغ معتبر وارد کنید."
        if isinstance(target, CallbackQuery):
            await target.answer(f"حداقل مبلغ شارژ {format_toman(min_topup)} است.", show_alert=True)
        else:
            await target.answer(msg, reply_markup=back_prev_reply_kb())
        return

    card_number = await db.get_setting("card_number", "تنظیم نشده")
    card_holder = await db.get_setting("card_holder", "تنظیم نشده")
    template = await db.get_setting(
        "payment_info_template", DEFAULT_PAYMENT_INFO_TEMPLATE
    )

    text = _format_payment_info_text(template, amount, card_number, card_holder)
    kb = payment_info_kb(card_number, amount)

    if isinstance(target, CallbackQuery) and target.message:
        try:
            await target.message.delete()
        except Exception:
            pass
        await target.message.answer(
            "💳 مشخصات واریز آماده است 👇",
            reply_markup=cancel_payment_reply_kb(),
        )
        pay_msg = await target.message.answer(text, reply_markup=kb)
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(
            "💳 مشخصات واریز آماده است 👇",
            reply_markup=cancel_payment_reply_kb(),
        )
        pay_msg = await target.answer(text, reply_markup=kb)
    else:
        return

    await state.update_data(amount=amount, payment_msg_id=pay_msg.message_id)
    await state.set_state(TopUpStates.viewing_payment)


async def _ask_cancel_payment_confirmation(
    target: Message | CallbackQuery, state: FSMContext
) -> None:
    data = await state.get_data()
    payment_msg_id = data.get("payment_msg_id")
    await state.set_state(TopUpStates.confirming_cancel_payment)
    text = (
        "⚠️ <b>لغو پرداخت و بازگشت؟</b>\n\n"
        "هر پرداختی که با این روش فعلی داشتید از بین خواهد رفت!"
    )
    kb = confirm_cancel_payment_kb()
    msg_obj = target.message if isinstance(target, CallbackQuery) else target
    if msg_obj:
        if payment_msg_id:
            try:
                await msg_obj.answer(
                    text,
                    reply_markup=kb,
                    reply_to_message_id=int(payment_msg_id),
                )
            except Exception:
                await msg_obj.answer(text, reply_markup=kb)
        else:
            await msg_obj.answer(text, reply_markup=kb)
    if isinstance(target, CallbackQuery):
        await target.answer()


@router.message(F.text == BTN_WALLET)
async def msg_wallet(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    user = await _ensure_user(message, db)
    if not user:
        return
    await _send_wallet_view(message, db, user["user_id"], edit=False)


@router.callback_query(F.data == "wallet:menu")
async def cb_wallet_menu(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await state.clear()
    user = await _ensure_user(callback, db)
    if not user:
        return
    await _send_wallet_view(callback, db, user["user_id"], edit=True)


@router.callback_query(F.data == "wallet:topup")
async def cb_wallet_topup(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return
    await state.update_data(back_to_plan_id=None)
    await _send_topup_amounts_view(callback, state, db, edit=True)


@router.callback_query(F.data.startswith("wallet:topup:"))
async def cb_wallet_topup_for_plan(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    user = await _ensure_user(callback, db)
    if not user:
        return
    plan_id = int(callback.data.split(":")[2])
    await state.update_data(back_to_plan_id=plan_id)
    await _send_topup_amounts_view(callback, state, db, edit=True)


@router.callback_query(TopUpStates.choosing_amount, F.data.startswith("topup:preset:"))
async def cb_topup_preset(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    amount = int(callback.data.split(":")[2])
    await _show_card_instructions(callback, state, db, amount)


@router.callback_query(TopUpStates.choosing_amount, F.data == "topup:custom")
async def cb_topup_custom(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    min_topup = int(await db.get_setting("min_topup", "50000"))
    await state.set_state(TopUpStates.waiting_amount)
    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.message.answer(
            f"💸 <b>مبلغ را وارد کنید:</b>\n(به تومان — حداقل: <b>{format_toman(min_topup)}</b>)",
            reply_markup=back_prev_reply_kb(),
        )
    await callback.answer()


@router.message(TopUpStates.waiting_amount, F.text == BTN_BACK_PREV)
async def msg_topup_custom_back(
    message: Message, state: FSMContext, db: Database, settings: Settings
) -> None:
    await message.answer(
        "↩️ بازگشت به انتخاب مبلغ",
        reply_markup=main_menu_kb(is_admin=settings.is_admin(message.from_user.id)),
    )
    await _send_topup_amounts_view(message, state, db, edit=False)


@router.message(TopUpStates.waiting_amount, F.text)
async def msg_topup_amount(
    message: Message, state: FSMContext, db: Database
) -> None:
    amount = parse_positive_int(message.text or "")
    if amount is None:
        await message.answer(
            "⚠️ لطفاً مبلغ را فقط به صورت عدد (تومان) وارد کنید، مثلاً: <code>150000</code>",
            reply_markup=back_prev_reply_kb(),
        )
        return
    await _show_card_instructions(message, state, db, amount)


@router.callback_query(TopUpStates.viewing_payment, F.data == "topup:back_to_amounts")
async def cb_topup_back_to_amounts(
    callback: CallbackQuery, state: FSMContext
) -> None:
    await _ask_cancel_payment_confirmation(callback, state)


@router.message(TopUpStates.viewing_payment, F.text == BTN_CANCEL_PAYMENT)
async def msg_topup_cancel_payment_btn(
    message: Message, state: FSMContext
) -> None:
    await _ask_cancel_payment_confirmation(message, state)


@router.callback_query(TopUpStates.confirming_cancel_payment, F.data == "topup:cancel_no")
async def cb_topup_cancel_no(
    callback: CallbackQuery, state: FSMContext
) -> None:
    await state.set_state(TopUpStates.viewing_payment)
    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            pass
    await callback.answer("ادامه پرداخت")


@router.callback_query(TopUpStates.confirming_cancel_payment, F.data == "topup:cancel_yes")
async def cb_topup_cancel_yes(
    callback: CallbackQuery, bot: Bot, state: FSMContext, db: Database, settings: Settings
) -> None:
    data = await state.get_data()
    payment_msg_id = data.get("payment_msg_id")
    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            pass
        if payment_msg_id:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=callback.message.chat.id,
                    message_id=int(payment_msg_id),
                    reply_markup=None,
                )
            except Exception:
                pass
        await callback.message.answer(
            "↩️ پرداخت لغو شد.",
            reply_markup=main_menu_kb(is_admin=settings.is_admin(callback.from_user.id)),
        )
        await _send_topup_amounts_view(callback.message, state, db, edit=False)
    await callback.answer("پرداخت لغو شد")


@router.message(TopUpStates.confirming_cancel_payment, F.text == BTN_CANCEL_PAYMENT)
async def msg_topup_cancel_confirm_again(message: Message) -> None:
    await message.answer(
        "لطفاً یکی از گزینه‌های «✅ بله» یا «❌ خیر» را انتخاب کنید.",
        reply_markup=cancel_payment_reply_kb(),
    )


@router.message(TopUpStates.viewing_payment)
async def msg_topup_viewing_payment_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ لطفاً از دکمه «ارسال رسید پرداخت» یا «❌ لغو پرداخت و بازگشت» استفاده کنید.",
        reply_markup=cancel_payment_reply_kb(),
    )


@router.callback_query(TopUpStates.viewing_payment, F.data == "topup:send_receipt")
async def cb_topup_send_receipt(
    callback: CallbackQuery, state: FSMContext
) -> None:
    data = await state.get_data()
    if int(data.get("amount", 0)) <= 0:
        await state.clear()
        await callback.answer("نشست منقضی شده است. لطفاً دوباره شروع کنید.", show_alert=True)
        return

    await state.set_state(TopUpStates.waiting_receipt)
    if callback.message:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await callback.message.answer(
            "لطفا تصویر رسید پرداخت خود را ارسال نمایید: 👇",
            reply_markup=cancel_receipt_reply_kb(),
        )
    await callback.answer()


@router.message(TopUpStates.waiting_receipt, F.text == BTN_CANCEL_RECEIPT)
async def msg_topup_cancel_receipt(
    message: Message, state: FSMContext, db: Database, settings: Settings
) -> None:
    data = await state.get_data()
    amount = int(data.get("amount", 0))
    if amount <= 0:
        await state.clear()
        await message.answer(
            "↩️ ارسال رسید لغو شد.",
            reply_markup=main_menu_kb(is_admin=settings.is_admin(message.from_user.id)),
        )
        return

    card_number = await db.get_setting("card_number", "تنظیم نشده")
    card_holder = await db.get_setting("card_holder", "تنظیم نشده")
    template = await db.get_setting(
        "payment_info_template", DEFAULT_PAYMENT_INFO_TEMPLATE
    )
    await message.answer(
        "↩️ ارسال رسید لغو شد.",
        reply_markup=cancel_payment_reply_kb(),
    )
    pay_msg = await message.answer(
        _format_payment_info_text(template, amount, card_number, card_holder),
        reply_markup=payment_info_kb(card_number, amount),
    )
    await state.update_data(payment_msg_id=pay_msg.message_id)
    await state.set_state(TopUpStates.viewing_payment)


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
        await message.answer(
            "⚠️ مشکلی پیش آمد. لطفاً دوباره فرآیند شارژ را شروع کنید.",
            reply_markup=main_menu_kb(is_admin=settings.is_admin(message.from_user.id)),
        )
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
        "پس از بررسی و تایید توسط ادمین، کیف پول شما شارژ شده و به شما اطلاع داده می‌شود.",
        reply_markup=main_menu_kb(is_admin=settings.is_admin(message.from_user.id)),
    )


@router.message(TopUpStates.waiting_receipt)
async def msg_topup_receipt_invalid(message: Message) -> None:
    await message.answer(
        "⚠️ لطفاً <b>تصویر یا فایل رسید پرداخت</b> را ارسال کنید یا دکمه «لغو ارسال رسید و بازگشت» را بزنید.",
        reply_markup=cancel_receipt_reply_kb(),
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
