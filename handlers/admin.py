from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from config import Settings
from db import DEFAULT_SETTINGS_MAP, Database
from keyboards.admin_kb import (
    admin_2fa_action_kb,
    admin_account_detail_kb,
    admin_accounts_list_kb,
    admin_accounts_menu_kb,
    admin_back_kb,
    admin_broadcast_confirm_kb,
    admin_categories_kb,
    admin_category_detail_kb,
    admin_category_plans_kb,
    admin_menu_kb,
    admin_move_plan_category_kb,
    admin_plan_detail_kb,
    admin_setting_edit_kb,
    admin_settings_kb,
    admin_style_picker_kb,
    admin_topup_action_kb,
    admin_user_detail_kb,
    skip_or_cancel_kb,
    style_badge,
)
from keyboards.user_kb import (
    ALL_MENU_BUTTONS,
    BTN_ADMIN,
    BTN_BACK_PREV,
    BTN_CANCEL_PAYMENT,
    BTN_CANCEL_RECEIPT,
    cancel_inline_kb,
    totp_refresh_kb,
)
from states.forms import (
    AdminAddAccountStates,
    AdminAddCategoryStates,
    AdminAddPlanStates,
    AdminBroadcastStates,
    AdminBulkImportStates,
    AdminEditAccountExpiryStates,
    AdminEditAccountTotpStates,
    AdminEditCategoryStates,
    AdminEditPlanStates,
    AdminRejectTopUpStates,
    AdminSettingStates,
    AdminTwoFAReplyStates,
    AdminUserSearchStates,
)
from utils import (
    escape,
    format_expiry_summary,
    format_toman,
    get_remaining_days,
    normalize_digits,
    normalize_totp_secret,
    parse_account_line,
    parse_expiry_input,
    parse_positive_int,
    parse_signed_int,
    user_display_html,
)

logger = logging.getLogger(__name__)


def is_command_or_menu_text(text: str | None) -> bool:
    if not text:
        return False
    stripped = text.strip()
    return stripped.startswith("/") or stripped in ALL_MENU_BUTTONS


class IsAdminFilter(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery, settings: Settings) -> bool:
        user = event.from_user
        return bool(user and settings.is_admin(user.id))


class IsNotCommandOrMenuFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return not is_command_or_menu_text(message.text)


class IsInAdminStateFilter(BaseFilter):
    async def __call__(self, message: Message, state: FSMContext) -> bool:
        current = await state.get_state()
        return bool(current and current.startswith("Admin"))


class IsOtherCommandOrNavFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        if not message.text:
            return False
        stripped = message.text.strip()
        if stripped.startswith("/start"):
            # Let /start fall through to user_router
            cmd_token = stripped.split(maxsplit=1)[0].split("@", 1)[0]
            if cmd_token == "/start":
                return False
        return stripped.startswith("/") or stripped in {
            BTN_BACK_PREV,
            BTN_CANCEL_PAYMENT,
            BTN_CANCEL_RECEIPT,
        }


NOT_CMD_OR_MENU = IsNotCommandOrMenuFilter()
IN_ADMIN_STATE = IsInAdminStateFilter()
_broadcast_lock = asyncio.Lock()
_background_tasks: set[asyncio.Task[None]] = set()


async def cancel_background_tasks() -> None:
    """Cancel and wait for active background tasks (e.g. broadcasts) on shutdown."""
    tasks = list(_background_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

router = Router(name="admin")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
router.message.filter(IsAdminFilter())
router.callback_query.filter(IsAdminFilter())


def _setting_label(key: str) -> str:
    labels = {
        "card_number": "شماره کارت",
        "card_holder": "نام صاحب کارت",
        "min_topup": "حداقل مبلغ شارژ (تومان)",
        "support_username": "آیدی پشتیبانی",
        "payment_info_template": "متن مشخصات واریز",
        "plan_detail_template": "متن جزئیات محصول",
        "welcome_message": "پیام خوش‌آمدگویی",
        "rules_message": "متن قوانین و راهنما",
    }
    return labels.get(key, key)


_TEMPLATE_HELP: dict[str, str] = {
    "payment_info_template": (
        "متغیرهای قابل استفاده:\n"
        "• <code>{amount_toman}</code> — مبلغ به تومان\n"
        "• <code>{amount_rial}</code> — مبلغ به ریال\n"
        "• <code>{card_number}</code> — شماره کارت\n"
        "• <code>{card_holder}</code> — نام صاحب کارت"
    ),
    "plan_detail_template": (
        "متغیرهای قابل استفاده:\n"
        "• <code>{title}</code> — نام کامل (دسته — پلن)\n"
        "• <code>{category_name}</code> — نام دسته‌بندی\n"
        "• <code>{plan_name}</code> — نام پلن\n"
        "• <code>{description}</code> — توضیحات\n"
        "• <code>{description_block}</code> — توضیحات (در صورت وجود)\n"
        "• <code>{price}</code> — قیمت\n"
        "• <code>{full_price}</code> — قیمت کامل دوره\n"
        "• <code>{remaining_days}</code> — روزهای باقی‌مانده اکانت\n"
        "• <code>{expiry_note}</code> — توضیح قیمت لحظه‌ای و روزهای باقی‌مانده\n"
        "• <code>{duration_days}</code> — مدت اعتبار (روز)\n"
        "• <code>{twofa_limit}</code> — سقف کد 2FA\n"
        "• <code>{stock_status}</code> — وضعیت موجودی\n"
        "• <code>{balance}</code> — موجودی کیف پول کاربر\n"
        "• <code>{afford_note}</code> — پیام کافی بودن یا کسری موجودی"
    ),
}


def _plan_field_label(field: str) -> str:
    labels = {
        "name": "نام محصول (مثلاً تک کاربر)",
        "price": "قیمت (تومان)",
        "duration_days": "مدت اعتبار (روز)",
        "max_2fa_requests": "سقف درخواست 2FA (۰ = نامحدود)",
        "description": "توضیحات",
        "sort_order": "ترتیب نمایش (عدد کوچکتر بالاتر)",
    }
    return labels.get(field, field)


def _cat_field_label(field: str) -> str:
    labels = {
        "name": "نام نوع محصول",
        "description": "توضیحات نوع محصول",
        "sort_order": "ترتیب نمایش (عدد کوچکتر بالاتر)",
    }
    return labels.get(field, field)


async def _show_admin_menu(
    target: Message | CallbackQuery, db: Database, *, edit: bool = False
) -> None:
    stats = await db.get_stats()
    text = (
        "🛠 <b>پنل مدیریت فروشگاه ویندسکرایب</b>\n\n"
        f"👥 کاربران: <b>{stats['users_count']}</b> | "
        f"📦 سفارش‌ها: <b>{stats['orders_count']}</b>\n"
        f"🔑 اکانت‌های فعال: <b>{stats['active_accounts']}</b> (بدون محدودیت فروش)\n"
        f"💳 شارژهای در انتظار: <b>{stats['pending_topups']}</b> | "
        f"🔐 درخواست‌های 2FA: <b>{stats['pending_2fa']}</b>"
    )
    kb = admin_menu_kb(
        pending_topups=stats["pending_topups"], pending_2fa=stats["pending_2fa"]
    )
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.message(Command("admin"))
@router.message(F.text == BTN_ADMIN)
async def cmd_admin(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await _show_admin_menu(message, db, edit=False)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext, db: Database) -> None:
    current = await state.get_state()
    await state.clear()
    if current:
        await message.answer("❌ عملیات فعلی لغو شد.")
    await _show_admin_menu(message, db, edit=False)


@router.callback_query(F.data == "adm:menu")
async def cb_admin_menu(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    await _show_admin_menu(callback, db, edit=True)


# ---------- Stats ----------


@router.callback_query(F.data == "adm:stats")
async def cb_admin_stats(callback: CallbackQuery, db: Database) -> None:
    stats = await db.get_stats()
    plans = await db.list_plans(active_only=False)
    expired_line = (
        f" (منقضی‌شده: <b>{stats['expired_accounts']}</b>)"
        if stats.get("expired_accounts", 0) > 0
        else ""
    )
    lines = [
        "📊 <b>آمار و گزارش کامل فروشگاه</b>\n",
        f"👥 تعداد کل کاربران: <b>{stats['users_count']}</b>",
        f"💰 مجموع موجودی کیف پول‌ها: <b>{format_toman(stats['total_balance'])}</b>",
        f"📦 تعداد کل سفارش‌ها: <b>{stats['orders_count']}</b>",
        f"💵 مجموع فروش: <b>{format_toman(stats['total_revenue'])}</b>",
        f"🔑 اکانت‌های فعال در انبار مشترک: <b>{stats['active_accounts']}</b> از {stats['total_accounts']}{expired_line} (بدون محدودیت فروش)",
        f"💳 شارژهای در انتظار بررسی: <b>{stats['pending_topups']}</b>",
        f"🔐 درخواست‌های 2FA در انتظار: <b>{stats['pending_2fa']}</b>",
    ]
    if plans:
        lines.append("\n📋 <b>آمار فروش به تفکیک محصول:</b>")
        for p in plans:
            state = "🟢" if p["is_active"] else "🔴"
            cat_prefix = f"{escape(p['category_name'])} — " if p.get("category_name") else ""
            lines.append(
                f"{state} {cat_prefix}{escape(p['name'])}: <b>{p['sold_count']}</b> سفارش ثبت‌شده"
            )
    if callback.message:
        await callback.message.edit_text("\n".join(lines), reply_markup=admin_back_kb())
    await callback.answer()


# ---------- Categories (Product Types) Management ----------


@router.callback_query(F.data.in_({"adm:cats", "adm:plans"}))
async def cb_admin_categories(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await state.clear()
    categories = await db.list_categories(active_only=False)
    text = (
        "📋 <b>مدیریت محصولات (نوع محصول ← قیمت و تعداد کاربر)</b>\n\n"
        "ابتدا نوع محصول (مثلاً یکماهه، سه‌ماهه، یکساله) را بسازید یا انتخاب کنید "
        "تا قیمت‌ها و تعداد کاربرهای آن را مدیریت نمایید:"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=admin_categories_kb(categories))
    await callback.answer()


@router.callback_query(F.data == "adm:cat:add")
async def cb_admin_cat_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminAddCategoryStates.waiting_name)
    if callback.message:
        await callback.message.edit_text(
            "➕ <b>افزودن نوع محصول جدید</b>\n\n"
            "نام نوع محصول را ارسال کنید (مثلاً: <code>ویندسکرایب یکماهه قانونی</code>):",
            reply_markup=cancel_inline_kb("adm:cats"),
        )
    await callback.answer()


@router.message(AdminAddCategoryStates.waiting_name, F.text, NOT_CMD_OR_MENU)
async def msg_cat_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("⚠️ نام نوع محصول نمی‌تواند خالی باشد.")
        return
    await state.update_data(name=name)
    await state.set_state(AdminAddCategoryStates.waiting_style)
    await message.answer(
        "🎨 رنگ دکمه این نوع محصول را انتخاب کنید:",
        reply_markup=admin_style_picker_kb("adm:cat:newstyle", "adm:cats"),
    )


@router.callback_query(AdminAddCategoryStates.waiting_style, F.data.startswith("adm:cat:newstyle:"))
async def cb_cat_new_style(callback: CallbackQuery, state: FSMContext) -> None:
    raw = callback.data.split(":")[3]
    style = "" if raw == "none" else raw
    await state.update_data(button_style=style)
    await state.set_state(AdminAddCategoryStates.waiting_description)
    if callback.message:
        await callback.message.edit_text(
            "📝 توضیحات کوتاه نوع محصول را ارسال کنید (یا دکمه رد کردن را بزنید):",
            reply_markup=skip_or_cancel_kb("adm:cat:skip_desc", "adm:cats"),
        )
    await callback.answer()


async def _finalize_add_category(
    target: Message | CallbackQuery, state: FSMContext, db: Database, description: str
) -> None:
    data = await state.get_data()
    cat_id = await db.create_category(
        name=data["name"],
        description=description,
        button_style=data.get("button_style", ""),
    )
    await state.clear()
    await _render_category_detail(
        target, cat_id, db, edit=isinstance(target, CallbackQuery), notice="✅ نوع محصول با موفقیت ایجاد شد!\n\n"
    )


@router.callback_query(AdminAddCategoryStates.waiting_description, F.data == "adm:cat:skip_desc")
async def cb_cat_skip_desc(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await _finalize_add_category(callback, state, db, "")


@router.message(AdminAddCategoryStates.waiting_description, F.text, NOT_CMD_OR_MENU)
async def msg_cat_desc(message: Message, state: FSMContext, db: Database) -> None:
    await _finalize_add_category(message, state, db, (message.text or "").strip())


async def _render_category_detail(
    target: Message | CallbackQuery,
    category_id: int,
    db: Database,
    *,
    edit: bool = True,
    notice: str = "",
) -> None:
    cat = await db.get_category(category_id)
    if not cat:
        if isinstance(target, CallbackQuery):
            await target.answer("نوع محصول یافت نشد.", show_alert=True)
        return
    status = "فعال 🟢" if cat["is_active"] else "غیرفعال 🔴"
    text = (
        f"{notice}"
        f"📂 <b>نوع محصول #{cat['id']}</b>\n\n"
        f"نام: <b>{escape(cat['name'])}</b>\n"
        f"وضعیت: <b>{status}</b>\n"
        f"رنگ دکمه: <b>{style_badge(cat.get('button_style'))}</b>\n"
        f"ترتیب نمایش: <b>{cat['sort_order']}</b>\n"
        f"تعداد قیمت‌ها/پلن‌ها: <b>{cat['plans_count']}</b> (فعال: {cat['active_plans_count']})\n"
        f"توضیحات: {escape(cat['description'] or 'ندارد')}"
    )
    kb = admin_category_detail_kb(
        category_id, bool(cat["is_active"]), int(cat["plans_count"])
    )
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("adm:cat:view:"))
async def cb_admin_cat_view(callback: CallbackQuery, db: Database) -> None:
    cat_id = int(callback.data.split(":")[3])
    await _render_category_detail(callback, cat_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:cat:toggle:"))
async def cb_admin_cat_toggle(callback: CallbackQuery, db: Database) -> None:
    cat_id = int(callback.data.split(":")[3])
    cat = await db.get_category(cat_id)
    if not cat:
        await callback.answer("نوع محصول یافت نشد.", show_alert=True)
        return
    await db.update_category_field(cat_id, "is_active", 0 if cat["is_active"] else 1)
    await _render_category_detail(callback, cat_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:cat:del:"))
async def cb_admin_cat_del(callback: CallbackQuery, db: Database) -> None:
    cat_id = int(callback.data.split(":")[3])
    ok, msg = await db.delete_category(cat_id)
    if not ok:
        await callback.answer(msg, show_alert=True)
        return
    categories = await db.list_categories(active_only=False)
    if callback.message:
        await callback.message.edit_text(
            f"✅ {msg}\n\n📋 <b>مدیریت محصولات:</b>",
            reply_markup=admin_categories_kb(categories),
        )
    await callback.answer("حذف شد")


@router.callback_query(F.data.startswith("adm:cat:style:"))
async def cb_admin_cat_style(callback: CallbackQuery) -> None:
    cat_id = int(callback.data.split(":")[3])
    if callback.message:
        await callback.message.edit_text(
            "🎨 رنگ جدید دکمه این نوع محصول را انتخاب کنید:",
            reply_markup=admin_style_picker_kb(
                f"adm:cat:setstyle:{cat_id}", f"adm:cat:view:{cat_id}"
            ),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:cat:setstyle:"))
async def cb_admin_cat_setstyle(callback: CallbackQuery, db: Database) -> None:
    _, _, _, cat_id_str, raw_style = callback.data.split(":")
    cat_id = int(cat_id_str)
    style = "" if raw_style == "none" else raw_style
    await db.update_category_field(cat_id, "button_style", style)
    await _render_category_detail(callback, cat_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:cat:edit:"))
async def cb_admin_cat_edit(callback: CallbackQuery, state: FSMContext) -> None:
    _, _, _, cat_id_str, field = callback.data.split(":")
    cat_id = int(cat_id_str)
    await state.update_data(category_id=cat_id, field=field)
    await state.set_state(AdminEditCategoryStates.waiting_value)
    if callback.message:
        await callback.message.edit_text(
            f"✏️ مقدار جدید برای <b>{_cat_field_label(field)}</b> را ارسال کنید:",
            reply_markup=cancel_inline_kb(f"adm:cat:view:{cat_id}"),
        )
    await callback.answer()


@router.message(AdminEditCategoryStates.waiting_value, F.text, NOT_CMD_OR_MENU)
async def msg_admin_cat_edit_value(
    message: Message, state: FSMContext, db: Database
) -> None:
    data = await state.get_data()
    cat_id = int(data["category_id"])
    field = str(data["field"])
    raw = (message.text or "").strip()

    value: Any
    if field == "sort_order":
        parsed = parse_signed_int(raw)
        if parsed is None:
            await message.answer("⚠️ لطفاً یک عدد صحیح وارد کنید (مثلاً <code>1</code>).")
            return
        value = parsed
    else:
        if field == "name" and not raw:
            await message.answer("⚠️ نام نوع محصول نمی‌تواند خالی باشد.")
            return
        value = raw

    await db.update_category_field(cat_id, field, value)
    await state.clear()
    await message.answer("✅ تغییر با موفقیت ذخیره شد.")
    await _render_category_detail(message, cat_id, db, edit=False)


@router.callback_query(F.data.startswith("adm:cat:plans:"))
async def cb_admin_cat_plans(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await state.clear()
    cat_id = int(callback.data.split(":")[3])
    cat = await db.get_category(cat_id)
    if not cat:
        await callback.answer("نوع محصول یافت نشد.", show_alert=True)
        return
    plans = await db.list_plans(active_only=False, category_id=cat_id)
    text = (
        f"📦 <b>قیمت‌ها و تعداد کاربر — {escape(cat['name'])}</b>\n\n"
        "برای ویرایش یا حذف هر مورد روی آن بزنید یا گزینه جدید اضافه کنید:"
    )
    if callback.message:
        await callback.message.edit_text(
            text, reply_markup=admin_category_plans_kb(cat_id, plans)
        )
    await callback.answer()


# ---------- Plans (User-count / Price Variants) Management ----------


@router.callback_query(F.data.startswith("adm:plan:add:"))
async def cb_admin_plan_add(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    cat_id = int(callback.data.split(":")[3])
    cat = await db.get_category(cat_id)
    if not cat:
        await callback.answer("نوع محصول یافت نشد.", show_alert=True)
        return
    await state.update_data(category_id=cat_id, button_style=cat.get("button_style", ""))
    await state.set_state(AdminAddPlanStates.waiting_name)
    if callback.message:
        await callback.message.edit_text(
            f"➕ <b>افزودن قیمت/تعداد کاربر جدید به «{escape(cat['name'])}»</b>\n\n"
            "نام محصول را ارسال کنید (مثلاً: <code>تک کاربر</code> یا <code>دو کاربر</code> یا <code>15 کاربر روی ایمیل شخصی</code>):",
            reply_markup=cancel_inline_kb(f"adm:cat:plans:{cat_id}"),
        )
    await callback.answer()


@router.message(AdminAddPlanStates.waiting_name, F.text, NOT_CMD_OR_MENU)
async def msg_plan_name(message: Message, state: FSMContext) -> None:
    name = (message.text or "").strip()
    if not name:
        await message.answer("⚠️ نام محصول نمی‌تواند خالی باشد.")
        return
    data = await state.get_data()
    await state.update_data(name=name)
    await state.set_state(AdminAddPlanStates.waiting_price)
    await message.answer(
        "💵 قیمت را به <b>تومان</b> وارد کنید (مثلاً: <code>190000</code>):",
        reply_markup=cancel_inline_kb(f"adm:cat:plans:{data['category_id']}"),
    )


@router.message(AdminAddPlanStates.waiting_price, F.text, NOT_CMD_OR_MENU)
async def msg_plan_price(message: Message, state: FSMContext) -> None:
    price = parse_positive_int(message.text or "", allow_zero=True)
    if price is None:
        await message.answer("⚠️ لطفاً یک عدد معتبر برای قیمت وارد کنید.")
        return
    data = await state.get_data()
    await state.update_data(price=price)
    await state.set_state(AdminAddPlanStates.waiting_2fa_limit)
    await message.answer(
        "🔐 سقف مجاز دریافت کد 2FA برای هر سفارش را وارد کنید:\n"
        "(عدد <code>0</code> یعنی نامحدود، مثلاً: <code>1</code> یا <code>3</code>)",
        reply_markup=cancel_inline_kb(f"adm:cat:plans:{data['category_id']}"),
    )


@router.message(AdminAddPlanStates.waiting_2fa_limit, F.text, NOT_CMD_OR_MENU)
async def msg_plan_2fa_limit(message: Message, state: FSMContext) -> None:
    limit = parse_positive_int(message.text or "", allow_zero=True)
    if limit is None:
        await message.answer("⚠️ لطفاً عدد ۰ یا بیشتر وارد کنید.")
        return
    data = await state.get_data()
    await state.update_data(max_2fa_requests=limit)
    await state.set_state(AdminAddPlanStates.waiting_duration)
    await message.answer(
        "📅 مدت اعتبار را به <b>روز</b> وارد کنید (یا دکمه رد کردن برای پیش‌فرض <code>30</code> روز):",
        reply_markup=skip_or_cancel_kb("adm:plan:skip_dur", f"adm:cat:plans:{data['category_id']}"),
    )


@router.callback_query(AdminAddPlanStates.waiting_duration, F.data == "adm:plan:skip_dur")
async def cb_plan_skip_dur(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    await state.update_data(duration_days=30)
    await state.set_state(AdminAddPlanStates.waiting_description)
    if callback.message:
        await callback.message.edit_text(
            "📝 توضیحات کوتاه را ارسال کنید (یا دکمه رد کردن را بزنید):",
            reply_markup=skip_or_cancel_kb("adm:plan:skip_desc", f"adm:cat:plans:{data['category_id']}"),
        )
    await callback.answer()


@router.message(AdminAddPlanStates.waiting_duration, F.text, NOT_CMD_OR_MENU)
async def msg_plan_duration(message: Message, state: FSMContext) -> None:
    days = parse_positive_int(message.text or "", allow_zero=False)
    if days is None:
        await message.answer("⚠️ لطفاً یک عدد مثبت برای مدت اعتبار (روز) وارد کنید.")
        return
    data = await state.get_data()
    await state.update_data(duration_days=days)
    await state.set_state(AdminAddPlanStates.waiting_description)
    await message.answer(
        "📝 توضیحات کوتاه را ارسال کنید (یا دکمه رد کردن را بزنید):",
        reply_markup=skip_or_cancel_kb("adm:plan:skip_desc", f"adm:cat:plans:{data['category_id']}"),
    )


async def _finalize_add_plan(
    target: Message | CallbackQuery, state: FSMContext, db: Database, description: str
) -> None:
    data = await state.get_data()
    cat_id = int(data["category_id"])
    plan_id = await db.create_plan(
        name=data["name"],
        price=int(data["price"]),
        duration_days=int(data.get("duration_days", 30)),
        max_2fa_requests=int(data["max_2fa_requests"]),
        description=description,
        category_id=cat_id,
        button_style=data.get("button_style", ""),
    )
    await state.clear()
    await _render_plan_detail(
        target,
        plan_id,
        db,
        edit=isinstance(target, CallbackQuery),
        notice="✅ پلن/قیمت جدید با موفقیت ایجاد شد!\n\n",
    )


@router.callback_query(AdminAddPlanStates.waiting_description, F.data == "adm:plan:skip_desc")
async def cb_plan_skip_desc(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await _finalize_add_plan(callback, state, db, "")


@router.message(AdminAddPlanStates.waiting_description, F.text, NOT_CMD_OR_MENU)
async def msg_plan_desc(message: Message, state: FSMContext, db: Database) -> None:
    await _finalize_add_plan(message, state, db, (message.text or "").strip())


async def _render_plan_detail(
    target: Message | CallbackQuery,
    plan_id: int,
    db: Database,
    *,
    edit: bool = True,
    notice: str = "",
) -> None:
    plan = await db.get_plan(plan_id)
    if not plan:
        if isinstance(target, CallbackQuery):
            await target.answer("پلن یافت نشد.", show_alert=True)
        return
    status = "فعال 🟢" if plan["is_active"] else "غیرفعال 🔴"
    limit_text = (
        "نامحدود" if int(plan["max_2fa_requests"]) == 0 else f"{plan['max_2fa_requests']} بار"
    )
    cat_id = int(plan["category_id"]) if plan.get("category_id") is not None else None
    text = (
        f"{notice}"
        f"📋 <b>جزئیات قیمت/پلن #{plan['id']}</b>\n\n"
        f"نوع محصول: <b>{escape(plan.get('category_name') or 'بدون دسته')}</b>\n"
        f"نام: <b>{escape(plan['name'])}</b>\n"
        f"وضعیت: <b>{status}</b>\n"
        f"قیمت: <b>{format_toman(int(plan['price']))}</b>\n"
        f"رنگ دکمه: <b>{style_badge(plan.get('button_style'))}</b>\n"
        f"ترتیب نمایش: <b>{plan['sort_order']}</b>\n"
        f"مدت اعتبار: <b>{plan['duration_days']} روز</b>\n"
        f"سقف 2FA: <b>{limit_text}</b>\n"
        f"تعداد فروش: <b>{plan['sold_count']} سفارش</b>\n"
        f"توضیحات: {escape(plan['description'] or 'ندارد')}\n\n"
        f"ℹ️ همه پلن‌ها به صورت مشترک از اکانت‌های فعال انبار (بدون محدودیت ظرفیت) تحویل داده می‌شوند."
    )
    kb = admin_plan_detail_kb(plan_id, cat_id, bool(plan["is_active"]))
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("adm:plan:view:"))
async def cb_admin_plan_view(callback: CallbackQuery, db: Database) -> None:
    plan_id = int(callback.data.split(":")[3])
    await _render_plan_detail(callback, plan_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:plan:toggle:"))
async def cb_admin_plan_toggle(callback: CallbackQuery, db: Database) -> None:
    plan_id = int(callback.data.split(":")[3])
    plan = await db.get_plan(plan_id)
    if not plan:
        await callback.answer("پلن یافت نشد.", show_alert=True)
        return
    new_val = 0 if plan["is_active"] else 1
    await db.update_plan_field(plan_id, "is_active", new_val)
    await _render_plan_detail(callback, plan_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:plan:style:"))
async def cb_admin_plan_style(callback: CallbackQuery) -> None:
    plan_id = int(callback.data.split(":")[3])
    if callback.message:
        await callback.message.edit_text(
            "🎨 رنگ جدید دکمه این ردیف را انتخاب کنید:",
            reply_markup=admin_style_picker_kb(
                f"adm:plan:setstyle:{plan_id}", f"adm:plan:view:{plan_id}"
            ),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:plan:setstyle:"))
async def cb_admin_plan_setstyle(callback: CallbackQuery, db: Database) -> None:
    _, _, _, plan_id_str, raw_style = callback.data.split(":")
    plan_id = int(plan_id_str)
    style = "" if raw_style == "none" else raw_style
    await db.update_plan_field(plan_id, "button_style", style)
    await _render_plan_detail(callback, plan_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:plan:movecat:"))
async def cb_admin_plan_movecat(callback: CallbackQuery, db: Database) -> None:
    plan_id = int(callback.data.split(":")[3])
    categories = await db.list_categories(active_only=False)
    if callback.message:
        await callback.message.edit_text(
            "📂 نوع محصول مقصد را انتخاب کنید:",
            reply_markup=admin_move_plan_category_kb(plan_id, categories),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:plan:setcat:"))
async def cb_admin_plan_setcat(callback: CallbackQuery, db: Database) -> None:
    _, _, _, plan_id_str, cat_id_str = callback.data.split(":")
    plan_id = int(plan_id_str)
    cat_id = int(cat_id_str)
    await db.update_plan_field(plan_id, "category_id", cat_id)
    await _render_plan_detail(callback, plan_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:plan:del:"))
async def cb_admin_plan_del(callback: CallbackQuery, db: Database) -> None:
    plan_id = int(callback.data.split(":")[3])
    plan = await db.get_plan(plan_id)
    cat_id = int(plan["category_id"]) if plan and plan.get("category_id") is not None else None
    ok, msg = await db.delete_plan(plan_id)
    if not ok:
        await callback.answer(msg, show_alert=True)
        return
    if callback.message:
        if cat_id is not None:
            plans = await db.list_plans(active_only=False, category_id=cat_id)
            await callback.message.edit_text(
                f"✅ {msg}\n\n📦 <b>لیست قیمت‌ها:</b>",
                reply_markup=admin_category_plans_kb(cat_id, plans),
            )
        else:
            categories = await db.list_categories(active_only=False)
            await callback.message.edit_text(
                f"✅ {msg}\n\n📋 <b>مدیریت محصولات:</b>",
                reply_markup=admin_categories_kb(categories),
            )
    await callback.answer("حذف شد")


@router.callback_query(F.data.startswith("adm:plan:edit:"))
async def cb_admin_plan_edit(callback: CallbackQuery, state: FSMContext) -> None:
    _, _, _, plan_id_str, field = callback.data.split(":")
    plan_id = int(plan_id_str)
    await state.update_data(plan_id=plan_id, field=field)
    await state.set_state(AdminEditPlanStates.waiting_value)
    if callback.message:
        await callback.message.edit_text(
            f"✏️ مقدار جدید برای <b>{_plan_field_label(field)}</b> را ارسال کنید:",
            reply_markup=cancel_inline_kb(f"adm:plan:view:{plan_id}"),
        )
    await callback.answer()


@router.message(AdminEditPlanStates.waiting_value, F.text, NOT_CMD_OR_MENU)
async def msg_admin_plan_edit_value(
    message: Message, state: FSMContext, db: Database
) -> None:
    data = await state.get_data()
    plan_id = int(data["plan_id"])
    field = str(data["field"])
    raw = (message.text or "").strip()

    value: Any
    if field in ("price", "max_2fa_requests"):
        parsed = parse_positive_int(raw, allow_zero=True)
        if parsed is None:
            await message.answer("⚠️ لطفاً یک عدد معتبر (۰ یا بیشتر) وارد کنید.")
            return
        value = parsed
    elif field == "duration_days":
        parsed = parse_positive_int(raw, allow_zero=False)
        if parsed is None:
            await message.answer("⚠️ لطفاً یک عدد مثبت وارد کنید.")
            return
        value = parsed
    elif field == "sort_order":
        parsed = parse_signed_int(raw)
        if parsed is None:
            await message.answer("⚠️ لطفاً یک عدد صحیح وارد کنید.")
            return
        value = parsed
    else:
        if field == "name" and not raw:
            await message.answer("⚠️ نام محصول نمی‌تواند خالی باشد.")
            return
        value = raw

    await db.update_plan_field(plan_id, field, value)
    await state.clear()
    await message.answer("✅ تغییر با موفقیت ذخیره شد.")
    await _render_plan_detail(message, plan_id, db, edit=False)


# ---------- Accounts Management ----------


@router.callback_query(F.data == "adm:accounts")
async def cb_admin_accounts(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    active_cnt = await db.count_active_accounts()
    if callback.message:
        await callback.message.edit_text(
            "🔑 <b>مدیریت انبار مشترک اکانت‌ها</b>\n\n"
            f"تعداد اکانت‌های فعال فعلی: <b>{active_cnt}</b>\n"
            "هر اکانتی که اضافه کنید برای همه پلن‌ها و بدون محدودیت تعداد فروش قابل تحویل است.\n"
            "می‌توانید برای هر اکانت کلید TOTP ثبت کنید تا کد 2FA آن خودکار تولید شود.",
            reply_markup=admin_accounts_menu_kb(),
        )
    await callback.answer()


@router.callback_query(F.data == "adm:acc:add")
async def cb_admin_acc_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminAddAccountStates.waiting_username)
    if callback.message:
        await callback.message.edit_text(
            "➕ <b>افزودن اکانت جدید</b>\n\n"
            "نام کاربری (Username/Email) اکانت ویندسکرایب را ارسال کنید:",
            reply_markup=cancel_inline_kb("adm:accounts"),
        )
    await callback.answer()


@router.message(AdminAddAccountStates.waiting_username, F.text, NOT_CMD_OR_MENU)
async def msg_acc_username(message: Message, state: FSMContext) -> None:
    username = (message.text or "").strip()
    if not username:
        await message.answer("⚠️ نام کاربری نمی‌تواند خالی باشد.")
        return
    await state.update_data(username=username)
    await state.set_state(AdminAddAccountStates.waiting_password)
    await message.answer(
        "🔑 رمز عبور اکانت را ارسال کنید:",
        reply_markup=cancel_inline_kb("adm:accounts"),
    )


@router.message(AdminAddAccountStates.waiting_password, F.text, NOT_CMD_OR_MENU)
async def msg_acc_password(message: Message, state: FSMContext) -> None:
    password = (message.text or "").strip()
    if not password:
        await message.answer("⚠️ رمز عبور نمی‌تواند خالی باشد.")
        return
    await state.update_data(password=password)
    await state.set_state(AdminAddAccountStates.waiting_totp)
    await message.answer(
        "🔐 کلید <b>TOTP Secret</b> (یا لینک <code>otpauth://</code>) را برای تولید خودکار کد 2FA ارسال کنید.\n\n"
        "اگر می‌خواهید کد 2FA این اکانت <b>دستی توسط ادمین</b> ارسال شود، دکمه «رد کردن» را بزنید:",
        reply_markup=skip_or_cancel_kb("adm:acc:skip_totp", "adm:accounts"),
    )


_EXPIRY_PROMPT_HELP = (
    "مثال‌های مجاز (ارقام فارسی هم پشتیبانی می‌شود):\n"
    "• تعداد روز باقی‌مانده: <code>20</code> یا <code>20 روز</code>\n"
    "• تاریخ شمسی: <code>1405/11/05</code> یا <code>1405/11/05 18:30</code>\n"
    "• تاریخ میلادی: <code>2027-01-25</code> یا <code>2027-01-25 18:30</code>"
)


async def _finalize_add_account(
    target: Message | CallbackQuery,
    state: FSMContext,
    db: Database,
    expires_at: str | None,
) -> None:
    data = await state.get_data()
    totp_secret = data.get("totp_secret")
    acc_id = await db.add_account(
        username=data["username"],
        password=data["password"],
        totp_secret=totp_secret,
        expires_at=expires_at,
    )
    await state.clear()
    mode = "خودکار (TOTP) ⚡" if totp_secret else "دستی توسط ادمین 👤"
    expiry_text = format_expiry_summary(expires_at)
    text = (
        f"✅ اکانت <b>#{acc_id}</b> با موفقیت به انبار مشترک اضافه شد!\n\n"
        f"👤 یوزرنیم: <code>{escape(data['username'])}</code>\n"
        f"♾ ظرفیت فروش: <b>نامحدود</b> (مشترک برای همه پلن‌ها)\n"
        f"🔐 نحوه 2FA: <b>{mode}</b>\n"
        f"📅 انقضای پلن پرو: <b>{expiry_text}</b>"
    )
    kb = admin_back_kb("adm:accounts", "🔑 بازگشت به اکانت‌ها")
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=kb)
        await target.answer("اکانت اضافه شد ✅")
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb)


async def _prompt_account_expiry(
    target: Message | CallbackQuery, state: FSMContext
) -> None:
    await state.set_state(AdminAddAccountStates.waiting_expiry)
    text = (
        "📅 <b>زمان انقضای پلن پروی این اکانت را وارد کنید:</b>\n\n"
        f"{_EXPIRY_PROMPT_HELP}\n\n"
        "اگر نمی‌خواهید قیمت لحظه‌ای بر اساس انقضا محاسبه شود، دکمه «رد کردن» را بزنید:"
    )
    kb = skip_or_cancel_kb("adm:acc:skip_expiry", "adm:accounts")
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=kb)
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=kb)


@router.callback_query(AdminAddAccountStates.waiting_totp, F.data == "adm:acc:skip_totp")
async def cb_acc_skip_totp(callback: CallbackQuery, state: FSMContext) -> None:
    await state.update_data(totp_secret=None)
    await _prompt_account_expiry(callback, state)


@router.message(AdminAddAccountStates.waiting_totp, F.text, NOT_CMD_OR_MENU)
async def msg_acc_totp(message: Message, state: FSMContext) -> None:
    normalized = normalize_totp_secret(message.text or "")
    if not normalized:
        await message.answer(
            "⚠️ کلید TOTP معتبر نیست. لطفاً یک کلید Base32 صحیح یا لینک <code>otpauth://</code> ارسال کنید "
            "یا دکمه رد کردن را بزنید.",
            reply_markup=skip_or_cancel_kb("adm:acc:skip_totp", "adm:accounts"),
        )
        return
    await state.update_data(totp_secret=normalized)
    await _prompt_account_expiry(message, state)


@router.callback_query(AdminAddAccountStates.waiting_expiry, F.data == "adm:acc:skip_expiry")
async def cb_acc_skip_expiry(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await _finalize_add_account(callback, state, db, None)


@router.message(AdminAddAccountStates.waiting_expiry, F.text, NOT_CMD_OR_MENU)
async def msg_acc_expiry(message: Message, state: FSMContext, db: Database) -> None:
    expires_at = parse_expiry_input(message.text or "")
    if not expires_at:
        await message.answer(
            f"⚠️ فرمت تاریخ/مدت انقضا نامعتبر است.\n\n{_EXPIRY_PROMPT_HELP}",
            reply_markup=skip_or_cancel_kb("adm:acc:skip_expiry", "adm:accounts"),
        )
        return
    rem = get_remaining_days(expires_at)
    if rem is None or rem <= 0:
        await message.answer(
            "⚠️ تاریخ انقضا باید در آینده باشد. لطفاً زمان معتبری وارد کنید یا رد کردن را بزنید:",
            reply_markup=skip_or_cancel_kb("adm:acc:skip_expiry", "adm:accounts"),
        )
        return
    await _finalize_add_account(message, state, db, expires_at)


# ---------- Bulk Account Import ----------


@router.callback_query(F.data == "adm:acc:bulk")
async def cb_admin_acc_bulk(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminBulkImportStates.waiting_lines)
    if callback.message:
        await callback.message.edit_text(
            "📥 <b>افزودن دسته‌ای اکانت (Bulk Import)</b>\n\n"
            "لیست اکانت‌ها را در هر خط به یکی از فرمت‌های زیر ارسال کنید:\n\n"
            "<code>user|pass</code>\n"
            "<code>user|pass|TOTP_SECRET</code>\n"
            "<code>user|pass|TOTP_SECRET|EXPIRES_AT</code>\n"
            "<code>user|pass||EXPIRES_AT</code>\n"
            "مثال انقضا: <code>20</code> (روز) یا <code>1405/11/05</code> یا <code>2027-01-25</code>\n"
            "(فرمت <code>user:pass</code> هم پشتیبانی می‌شود؛ استفاده از <code>|</code> برای رمزها و ساعت‌های دارای <code>:</code> پیشنهاد می‌شود.)",
            reply_markup=cancel_inline_kb("adm:accounts"),
        )
    await callback.answer()


@router.message(AdminBulkImportStates.waiting_lines, F.text, NOT_CMD_OR_MENU)
async def msg_bulk_lines(message: Message, state: FSMContext, db: Database) -> None:
    added = 0
    errors: list[str] = []
    for idx, line in enumerate((message.text or "").splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parsed = parse_account_line(stripped)
        if parsed is None:
            errors.append(f"خط {idx}: فرمت نامعتبر")
            continue
        username, password, raw_totp, raw_expiry = parsed
        normalized_totp: str | None = None
        if raw_totp:
            normalized_totp = normalize_totp_secret(raw_totp)
            if not normalized_totp:
                errors.append(f"خط {idx} ({escape(username)}): کلید TOTP نامعتبر")
                continue
        expires_at: str | None = None
        if raw_expiry:
            expires_at = parse_expiry_input(raw_expiry)
            if not expires_at:
                errors.append(f"خط {idx} ({escape(username)}): تاریخ انقضا نامعتبر")
                continue
            rem = get_remaining_days(expires_at)
            if rem is None or rem <= 0:
                errors.append(f"خط {idx} ({escape(username)}): تاریخ انقضا در گذشته است")
                continue
        await db.add_account(
            username=username,
            password=password,
            totp_secret=normalized_totp,
            expires_at=expires_at,
        )
        added += 1

    await state.clear()
    lines = [f"✅ تعداد <b>{added}</b> اکانت با موفقیت به انبار مشترک ثبت شد."]
    if errors:
        preview = "\n".join(errors[:10])
        more = f"\n... و {len(errors) - 10} خطای دیگر" if len(errors) > 10 else ""
        lines.append(f"\n⚠️ <b>خطاها ({len(errors)}):</b>\n{preview}{more}")
    await message.answer(
        "\n".join(lines),
        reply_markup=admin_back_kb("adm:accounts", "🔑 بازگشت به اکانت‌ها"),
    )


# ---------- List / View / Edit Accounts ----------


@router.callback_query(F.data.startswith("adm:acc:list:"))
async def cb_admin_acc_list(callback: CallbackQuery, db: Database) -> None:
    parts = callback.data.split(":")
    page = max(0, int(parts[-1]))
    page_size = 10

    rows = await db.list_accounts(limit=page_size + 1, offset=page * page_size)
    has_next = len(rows) > page_size
    accounts = rows[:page_size]

    if not accounts:
        text = "📭 هیچ اکانتی در این بخش ثبت نشده است."
    else:
        text = f"📄 <b>لیست اکانت‌ها</b> (صفحه {page + 1}):\nروی هر اکانت بزنید تا جزئیات و تنظیمات را ببینید:"
    if callback.message:
        await callback.message.edit_text(
            text, reply_markup=admin_accounts_list_kb(accounts, page, has_next)
        )
    await callback.answer()


async def _render_account_detail(
    target: Message | CallbackQuery, account_id: int, db: Database, *, edit: bool = True
) -> None:
    acc = await db.get_account(account_id)
    if not acc:
        if isinstance(target, CallbackQuery):
            await target.answer("اکانت یافت نشد.", show_alert=True)
        return
    status = "فعال 🟢" if acc["is_active"] else "غیرفعال 🔴"
    totp_status = "خودکار (TOTP ثبت شده) ⚡" if acc.get("totp_secret") else "دستی توسط ادمین 👤"
    text = (
        f"🔑 <b>جزئیات اکانت #{acc['id']}</b>\n\n"
        f"وضعیت: <b>{status}</b>\n"
        f"👤 یوزرنیم: <code>{escape(acc['username'])}</code>\n"
        f"🔑 پسورد: <code>{escape(acc['password'])}</code>\n"
        f"📊 تعداد دفعات فروش: <b>{acc['used_count']} بار</b> (ظرفیت نامحدود ♾)\n"
        f"🔐 نحوه 2FA: <b>{totp_status}</b>\n"
        f"📅 انقضای پلن پرو: <b>{format_expiry_summary(acc.get('expires_at'))}</b>"
    )
    kb = admin_account_detail_kb(account_id, bool(acc["is_active"]))
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("adm:acc:view:"))
async def cb_admin_acc_view(callback: CallbackQuery, db: Database) -> None:
    acc_id = int(callback.data.split(":")[3])
    await _render_account_detail(callback, acc_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:acc:toggle:"))
async def cb_admin_acc_toggle(callback: CallbackQuery, db: Database) -> None:
    acc_id = int(callback.data.split(":")[3])
    res = await db.toggle_account(acc_id)
    if res is None:
        await callback.answer("اکانت یافت نشد.", show_alert=True)
        return
    await _render_account_detail(callback, acc_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:acc:del:"))
async def cb_admin_acc_del(callback: CallbackQuery, db: Database) -> None:
    acc_id = int(callback.data.split(":")[3])
    ok, msg = await db.delete_account(acc_id)
    if not ok:
        await callback.answer(msg, show_alert=True)
        return
    if callback.message:
        await callback.message.edit_text(
            f"✅ {msg}", reply_markup=admin_back_kb("adm:acc:list:0", "📄 بازگشت به لیست اکانت‌ها")
        )
    await callback.answer("حذف شد")


@router.callback_query(F.data.startswith("adm:acc:totp:"))
async def cb_admin_acc_totp(callback: CallbackQuery, state: FSMContext) -> None:
    acc_id = int(callback.data.split(":")[3])
    await state.update_data(account_id=acc_id)
    await state.set_state(AdminEditAccountTotpStates.waiting_secret)
    if callback.message:
        await callback.message.edit_text(
            f"🔐 کلید جدید <b>TOTP Secret</b> (یا لینک <code>otpauth://</code>) برای اکانت <code>#{acc_id}</code> را ارسال کنید.\n"
            "برای حذف کلید و تبدیل به حالت دستی، دکمه «رد کردن / حذف کلید» را بزنید:",
            reply_markup=skip_or_cancel_kb("adm:acc:clear_totp", f"adm:acc:view:{acc_id}"),
        )
    await callback.answer()


@router.callback_query(AdminEditAccountTotpStates.waiting_secret, F.data == "adm:acc:clear_totp")
async def cb_admin_acc_clear_totp(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    data = await state.get_data()
    acc_id = int(data["account_id"])
    await db.update_account_totp(acc_id, None)
    await state.clear()
    await _render_account_detail(callback, acc_id, db, edit=True)


@router.message(AdminEditAccountTotpStates.waiting_secret, F.text, NOT_CMD_OR_MENU)
async def msg_admin_acc_totp(message: Message, state: FSMContext, db: Database) -> None:
    normalized = normalize_totp_secret(message.text or "")
    if not normalized:
        await message.answer("⚠️ کلید TOTP نامعتبر است. لطفاً کلید Base32 صحیح وارد کنید.")
        return
    data = await state.get_data()
    acc_id = int(data["account_id"])
    await db.update_account_totp(acc_id, normalized)
    await state.clear()
    await message.answer("✅ کلید TOTP با موفقیت به‌روزرسانی شد.")
    await _render_account_detail(message, acc_id, db, edit=False)


@router.callback_query(F.data.startswith("adm:acc:expiry:"))
async def cb_admin_acc_expiry(callback: CallbackQuery, state: FSMContext) -> None:
    acc_id = int(callback.data.split(":")[3])
    await state.update_data(account_id=acc_id)
    await state.set_state(AdminEditAccountExpiryStates.waiting_expiry)
    if callback.message:
        await callback.message.edit_text(
            f"📅 زمان انقضای جدید پلن پرو برای اکانت <code>#{acc_id}</code> را ارسال کنید:\n\n"
            f"{_EXPIRY_PROMPT_HELP}\n\n"
            "برای حذف تاریخ انقضا (محاسبه با قیمت کامل)، دکمه «رد کردن» را بزنید:",
            reply_markup=skip_or_cancel_kb("adm:acc:clear_expiry", f"adm:acc:view:{acc_id}"),
        )
    await callback.answer()


@router.callback_query(
    AdminEditAccountExpiryStates.waiting_expiry, F.data == "adm:acc:clear_expiry"
)
async def cb_admin_acc_clear_expiry(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    data = await state.get_data()
    acc_id = int(data["account_id"])
    await db.update_account_expiry(acc_id, None)
    await state.clear()
    await _render_account_detail(callback, acc_id, db, edit=True)


@router.message(AdminEditAccountExpiryStates.waiting_expiry, F.text, NOT_CMD_OR_MENU)
async def msg_admin_acc_expiry(
    message: Message, state: FSMContext, db: Database
) -> None:
    expires_at = parse_expiry_input(message.text or "")
    if not expires_at:
        await message.answer(
            f"⚠️ فرمت تاریخ/مدت انقضا نامعتبر است.\n\n{_EXPIRY_PROMPT_HELP}",
            reply_markup=skip_or_cancel_kb(
                "adm:acc:clear_expiry",
                f"adm:acc:view:{(await state.get_data())['account_id']}",
            ),
        )
        return
    rem = get_remaining_days(expires_at)
    if rem is None or rem <= 0:
        await message.answer(
            "⚠️ تاریخ انقضا باید در آینده باشد.",
            reply_markup=skip_or_cancel_kb(
                "adm:acc:clear_expiry",
                f"adm:acc:view:{(await state.get_data())['account_id']}",
            ),
        )
        return
    data = await state.get_data()
    acc_id = int(data["account_id"])
    await db.update_account_expiry(acc_id, expires_at)
    await state.clear()
    await message.answer("✅ تاریخ انقضا با موفقیت به‌روزرسانی شد.")
    await _render_account_detail(message, acc_id, db, edit=False)


# ---------- Top-up Approvals ----------


@router.callback_query(F.data == "adm:topups")
async def cb_admin_topups(callback: CallbackQuery, bot: Bot, db: Database) -> None:
    pending = await db.list_pending_topups(limit=10)
    if not pending:
        if callback.message:
            await callback.message.edit_text(
                "✅ هیچ درخواست شارژ در انتظاری وجود ندارد.",
                reply_markup=admin_back_kb(),
            )
        await callback.answer()
        return

    await callback.answer(f"{len(pending)} درخواست در انتظار")
    if callback.message:
        await callback.message.answer(
            f"💳 <b>{len(pending)} درخواست شارژ در انتظار بررسی:</b>"
        )
    for t in pending:
        caption = (
            f"💳 <b>درخواست شارژ #{t['id']}</b>\n\n"
            f"👤 کاربر: {user_display_html(t['user_id'], t['user_full_name'], t.get('user_username'))}\n"
            f"💵 مبلغ: <b>{format_toman(int(t['amount']))}</b>"
        )
        if t.get("user_note"):
            caption += f"\n📝 توضیح کاربر: {escape(t['user_note'])}"
        kb = admin_topup_action_kb(int(t["id"]))
        chat_id = callback.from_user.id
        try:
            if t["receipt_type"] == "photo":
                await bot.send_photo(chat_id, photo=t["receipt_file_id"], caption=caption, reply_markup=kb)
            else:
                await bot.send_document(chat_id, document=t["receipt_file_id"], caption=caption, reply_markup=kb)
        except Exception:
            await bot.send_message(chat_id, caption + "\n(عدم دسترسی به فایل رسید)", reply_markup=kb)


@router.callback_query(F.data.startswith("adm:topup:ok:"))
async def cb_admin_topup_approve(
    callback: CallbackQuery, bot: Bot, db: Database
) -> None:
    topup_id = int(callback.data.split(":")[3])
    result = await db.approve_topup(topup_id, callback.from_user.id)
    if result is None:
        await callback.answer("این درخواست قبلاً بررسی شده است.", show_alert=True)
        return

    if callback.message:
        new_note = f"\n\n✅ تایید شد توسط ادمین (مبلغ {format_toman(int(result['amount']))} به کیف پول افزوده شد)."
        try:
            if callback.message.caption is not None:
                await callback.message.edit_caption(caption=(callback.message.caption or "") + new_note)
            else:
                await callback.message.edit_text((callback.message.text or "") + new_note)
        except Exception:
            pass

    try:
        await bot.send_message(
            int(result["user_id"]),
            f"✅ <b>شارژ کیف پول شما تایید شد!</b>\n\n"
            f"🧾 شماره پیگیری: <code>#{topup_id}</code>\n"
            f"💵 مبلغ واریزی: <b>{format_toman(int(result['amount']))}</b>\n"
            f"💰 موجودی جدید: <b>{format_toman(int(result['user_balance']))}</b>",
        )
    except Exception:
        logger.exception("Failed to notify user %s about approved topup %s", result["user_id"], topup_id)

    await callback.answer("شارژ تایید و اعمال شد ✅")


@router.callback_query(F.data.startswith("adm:topup:no:"))
async def cb_admin_topup_reject_start(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    topup_id = int(callback.data.split(":")[3])
    topup = await db.get_topup(topup_id)
    if not topup or topup["status"] != "pending":
        await callback.answer("این درخواست قبلاً بررسی شده است.", show_alert=True)
        return

    await state.update_data(topup_id=topup_id)
    await state.set_state(AdminRejectTopUpStates.waiting_reason)
    if callback.message:
        await callback.message.answer(
            f"❌ دلیل رد کردن درخواست شارژ <code>#{topup_id}</code> را بنویسید (یا «رد کردن» بدون توضیح را بزنید):",
            reply_markup=skip_or_cancel_kb("adm:topup:no_skip", "adm:menu"),
        )
    await callback.answer()


async def _finalize_reject_topup(
    target: Message | CallbackQuery,
    state: FSMContext,
    bot: Bot,
    db: Database,
    reason: str,
) -> None:
    data = await state.get_data()
    topup_id = int(data["topup_id"])
    admin_id = target.from_user.id
    result = await db.reject_topup(topup_id, admin_id, reason)
    await state.clear()

    if result is None:
        msg = "این درخواست قبلاً بررسی شده است."
        if isinstance(target, CallbackQuery):
            await target.answer(msg, show_alert=True)
        else:
            await target.answer(msg)
        return

    reason_line = f"\n📝 دلیل: {escape(reason)}" if reason else ""
    try:
        await bot.send_message(
            int(result["user_id"]),
            f"❌ <b>درخواست شارژ #{topup_id} رد شد.</b>\n"
            f"💵 مبلغ: {format_toman(int(result['amount']))}{reason_line}\n\n"
            "در صورت بروز اشتباه با پشتیبانی تماس بگیرید.",
        )
    except Exception:
        logger.exception("Failed to notify user %s about rejected topup %s", result["user_id"], topup_id)

    confirm = f"❌ درخواست شارژ #{topup_id} رد شد و به کاربر اطلاع داده شد."
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(confirm, reply_markup=admin_back_kb())
        await target.answer("رد شد")
    elif isinstance(target, Message):
        await target.answer(confirm, reply_markup=admin_back_kb())


@router.callback_query(AdminRejectTopUpStates.waiting_reason, F.data == "adm:topup:no_skip")
async def cb_admin_topup_reject_skip(
    callback: CallbackQuery, state: FSMContext, bot: Bot, db: Database
) -> None:
    await _finalize_reject_topup(callback, state, bot, db, "")


@router.message(AdminRejectTopUpStates.waiting_reason, F.text, NOT_CMD_OR_MENU)
async def msg_admin_topup_reject_reason(
    message: Message, state: FSMContext, bot: Bot, db: Database
) -> None:
    await _finalize_reject_topup(message, state, bot, db, (message.text or "").strip())


# ---------- Manual 2FA Queue ----------


@router.callback_query(F.data == "adm:2fa_queue")
async def cb_admin_2fa_queue(callback: CallbackQuery, db: Database) -> None:
    pending = await db.list_pending_2fa_requests(limit=15)
    if not pending:
        if callback.message:
            await callback.message.edit_text(
                "✅ هیچ درخواست کد 2FA در انتظاری وجود ندارد.",
                reply_markup=admin_back_kb(),
            )
        await callback.answer()
        return

    await callback.answer(f"{len(pending)} درخواست در انتظار")
    if callback.message:
        await callback.message.answer(
            f"🔐 <b>{len(pending)} درخواست 2FA در انتظار پاسخ:</b>"
        )
        for r in pending:
            text = (
                f"🔐 <b>درخواست 2FA (#{r['id']})</b>\n"
                f"🧾 سفارش: <code>#{r['order_id']}</code> ({escape(r['plan_name'])})\n"
                f"👤 مشتری: {user_display_html(r['user_id'], r['user_full_name'], r.get('user_username'))}\n"
                f"🔑 اکانت: <code>{escape(r['account_username'])}</code>"
            )
            await callback.message.answer(
                text, reply_markup=admin_2fa_action_kb(int(r["id"]))
            )


@router.callback_query(F.data.startswith("adm:2fa:reply:"))
async def cb_admin_2fa_reply_start(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    req_id = int(callback.data.split(":")[3])
    req = await db.get_twofa_request(req_id)
    if not req or req["status"] != "pending":
        await callback.answer("این درخواست قبلاً پاسخ داده یا رد شده است.", show_alert=True)
        return

    await state.update_data(req_id=req_id)
    await state.set_state(AdminTwoFAReplyStates.waiting_code)
    if callback.message:
        await callback.message.answer(
            f"✍️ کد 2FA برای درخواست <code>#{req_id}</code> "
            f"(اکانت <code>{escape(req['account_username'])}</code>) را ارسال کنید:",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
    await callback.answer()


@router.message(AdminTwoFAReplyStates.waiting_code, F.text, NOT_CMD_OR_MENU)
async def msg_admin_2fa_reply_code(
    message: Message, state: FSMContext, bot: Bot, db: Database
) -> None:
    code = normalize_digits(message.text or "").strip()
    if not code or len(code) > 32:
        await message.answer("⚠️ لطفاً کد 2FA معتبر ارسال کنید.")
        return

    data = await state.get_data()
    req_id = int(data["req_id"])
    result = await db.answer_2fa_request(req_id, code, message.from_user.id)
    await state.clear()

    if result is None:
        await message.answer(
            "⚠️ این درخواست قبلاً توسط ادمین دیگری پاسخ داده یا رد شده است.",
            reply_markup=admin_back_kb(),
        )
        return

    order_id = int(result["order_id"])
    try:
        await bot.send_message(
            int(result["user_id"]),
            f"🔐 <b>کد 2FA سفارش #{order_id} دریافت شد!</b>\n\n"
            f"کد ورود: <code>{escape(code)}</code>\n\n"
            "لطفاً سریعاً کد را در اپلیکیشن یا سایت ویندسکرایب وارد کنید.",
            reply_markup=totp_refresh_kb(order_id),
        )
        delivery_status = "و برای مشتری ارسال شد ✅"
    except Exception:
        logger.exception("Failed to send 2FA code to user %s", result["user_id"])
        delivery_status = "اما ارسال پیام به مشتری با خطا مواجه شد ⚠️"

    await message.answer(
        f"✅ کد <code>{escape(code)}</code> برای درخواست #{req_id} ثبت {delivery_status}",
        reply_markup=admin_back_kb(),
    )


@router.callback_query(F.data.startswith("adm:2fa:reject:"))
async def cb_admin_2fa_reject(
    callback: CallbackQuery, bot: Bot, db: Database
) -> None:
    req_id = int(callback.data.split(":")[3])
    result = await db.reject_2fa_request(req_id, callback.from_user.id)
    if result is None:
        await callback.answer("این درخواست قبلاً بررسی شده است.", show_alert=True)
        return

    if callback.message:
        try:
            await callback.message.edit_text(
                (callback.message.text or "") + "\n\n❌ این درخواست رد شد."
            )
        except Exception:
            pass

    try:
        await bot.send_message(
            int(result["user_id"]),
            f"❌ درخواست کد 2FA شماره <code>#{req_id}</code> (سفارش #{result['order_id']}) رد شد.\n"
            "در صورت نیاز می‌توانید دوباره درخواست دهید یا با پشتیبانی تماس بگیرید.",
        )
    except Exception:
        logger.exception("Failed to notify user %s about rejected 2FA %s", result["user_id"], req_id)

    await callback.answer("درخواست رد شد")


# ---------- Users Management ----------


@router.callback_query(F.data == "adm:users")
async def cb_admin_users(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminUserSearchStates.waiting_query)
    if callback.message:
        await callback.message.edit_text(
            "👤 <b>مدیریت کاربران</b>\n\n"
            "آیدی عددی یا یوزرنیم کاربر (مثلاً <code>@username</code> یا <code>123456789</code>) را ارسال کنید:",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
    await callback.answer()


async def _render_user_detail(
    target: Message | CallbackQuery, user_id: int, db: Database, *, edit: bool = False
) -> None:
    user = await db.get_user(user_id)
    if not user:
        if isinstance(target, CallbackQuery):
            await target.answer("کاربر یافت نشد.", show_alert=True)
        else:
            await target.answer("کاربر یافت نشد.")
        return

    orders = await db.get_user_orders(user_id, limit=50)
    status = "مسدود 🚫" if user["is_blocked"] else "عادی 🟢"
    text = (
        f"👤 <b>پروفایل کاربر</b>\n\n"
        f"{user_display_html(user['user_id'], user['full_name'], user.get('username'))}\n"
        f"💰 موجودی کیف پول: <b>{format_toman(int(user['balance']))}</b>\n"
        f"📦 تعداد سفارش‌ها: <b>{len(orders)}</b>\n"
        f"وضعیت حساب: <b>{status}</b>"
    )
    kb = admin_user_detail_kb(user_id, bool(user["is_blocked"]))
    if isinstance(target, CallbackQuery):
        if edit and target.message:
            await target.message.edit_text(text, reply_markup=kb)
        elif target.message:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


@router.message(AdminUserSearchStates.waiting_query, F.text, NOT_CMD_OR_MENU)
async def msg_admin_user_search(message: Message, state: FSMContext, db: Database) -> None:
    query = normalize_digits(message.text or "").strip()
    user = await db.find_user(query)
    if not user:
        await message.answer(
            "⚠️ کاربری با این مشخصات یافت نشد. دوباره تلاش کنید یا انصراف بزنید.",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
        return
    await state.clear()
    await _render_user_detail(message, int(user["user_id"]), db, edit=False)


@router.callback_query(F.data.startswith("adm:user:block:"))
async def cb_admin_user_block(callback: CallbackQuery, db: Database) -> None:
    user_id = int(callback.data.split(":")[3])
    user = await db.get_user(user_id)
    if not user:
        await callback.answer("کاربر یافت نشد.", show_alert=True)
        return
    await db.set_user_blocked(user_id, not bool(user["is_blocked"]))
    await _render_user_detail(callback, user_id, db, edit=True)


@router.callback_query(F.data.startswith("adm:user:balance:"))
async def cb_admin_user_balance(callback: CallbackQuery, state: FSMContext) -> None:
    user_id = int(callback.data.split(":")[3])
    await state.update_data(target_user_id=user_id)
    await state.set_state(AdminUserSearchStates.waiting_balance_delta)
    if callback.message:
        await callback.message.answer(
            f"💰 مقدار تغییر موجودی برای کاربر <code>{user_id}</code> را به تومان ارسال کنید:\n"
            "برای افزایش: <code>+100000</code> یا <code>100000</code>\n"
            "برای کسر: <code>-50000</code>",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
    await callback.answer()


@router.message(AdminUserSearchStates.waiting_balance_delta, F.text, NOT_CMD_OR_MENU)
async def msg_admin_user_balance_delta(
    message: Message, state: FSMContext, bot: Bot, db: Database
) -> None:
    delta = parse_signed_int(message.text or "")
    if delta is None or delta == 0:
        await message.answer("⚠️ لطفاً یک عدد غیرصفر معتبر وارد کنید (مثلاً <code>+50000</code> یا <code>-20000</code>).")
        return

    data = await state.get_data()
    target_user_id = int(data["target_user_id"])
    try:
        new_balance = await db.adjust_balance(
            target_user_id, delta, "تغییر دستی توسط ادمین", actor_id=message.from_user.id
        )
    except ValueError as exc:
        await message.answer(f"⚠️ {exc}")
        return

    await state.clear()
    action_text = "افزایش" if delta > 0 else "کسر"
    try:
        await bot.send_message(
            target_user_id,
            f"💰 موجودی کیف پول شما توسط پشتیبانی <b>{format_toman(abs(delta))}</b> {action_text} یافت.\n"
            f"موجودی فعلی: <b>{format_toman(new_balance)}</b>",
        )
    except Exception:
        pass

    await message.answer(
        f"✅ موجودی کاربر <code>{target_user_id}</code> به‌روزرسانی شد.\n"
        f"موجودی جدید: <b>{format_toman(new_balance)}</b>"
    )
    await _render_user_detail(message, target_user_id, db, edit=False)


# ---------- Settings ----------


@router.callback_query(F.data == "adm:settings")
async def cb_admin_settings(callback: CallbackQuery, db: Database) -> None:
    s = await db.get_all_settings()
    text = (
        "⚙️ <b>تنظیمات ربات</b>\n\n"
        f"💳 شماره کارت: <code>{escape(s.get('card_number', ''))}</code>\n"
        f"👤 صاحب کارت: <b>{escape(s.get('card_holder', ''))}</b>\n"
        f"💵 حداقل شارژ: <b>{format_toman(int(s.get('min_topup', '0') or 0))}</b>\n"
        f"📞 پشتیبانی: <b>{escape(s.get('support_username', ''))}</b>\n\n"
        "برای تغییر هر مورد روی آن کلیک کنید:"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=admin_settings_kb())
    await callback.answer()


@router.callback_query(F.data.startswith("adm:set:"))
async def cb_admin_set_start(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    key = callback.data.split(":")[2]
    await state.update_data(setting_key=key)
    await state.set_state(AdminSettingStates.waiting_value)
    current = await db.get_setting(key, DEFAULT_SETTINGS_MAP.get(key, ""))
    help_text = _TEMPLATE_HELP.get(key, "")
    parts = [f"⚙️ مقدار جدید برای <b>{_setting_label(key)}</b> را ارسال کنید:"]
    if help_text:
        parts.append(f"\n{help_text}")
    if current:
        parts.append(f"\n📄 <b>مقدار فعلی:</b>\n<code>{escape(current)}</code>")
    if callback.message:
        await callback.message.edit_text(
            "\n".join(parts),
            reply_markup=admin_setting_edit_kb(key, can_reset=key in _TEMPLATE_HELP),
        )
    await callback.answer()


@router.callback_query(F.data.startswith("adm:setreset:"))
async def cb_admin_set_reset(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    key = callback.data.split(":")[2]
    if key not in DEFAULT_SETTINGS_MAP:
        await callback.answer("کلید نامعتبر است.", show_alert=True)
        return
    await db.set_setting(key, DEFAULT_SETTINGS_MAP[key])
    await state.clear()
    if callback.message:
        await callback.message.edit_text(
            f"✅ <b>{_setting_label(key)}</b> به متن پیش‌فرض بازگردانده شد.",
            reply_markup=admin_back_kb("adm:settings", "⚙️ بازگشت به تنظیمات"),
        )
    await callback.answer("بازگردانی شد ✅")


@router.message(AdminSettingStates.waiting_value, F.text, NOT_CMD_OR_MENU)
async def msg_admin_set_value(message: Message, state: FSMContext, db: Database) -> None:
    data = await state.get_data()
    key = str(data["setting_key"])
    raw = (message.text or "").strip()
    if not raw:
        await message.answer("⚠️ مقدار نمی‌تواند خالی باشد.")
        return

    if key == "min_topup":
        val = parse_positive_int(raw, allow_zero=True)
        if val is None:
            await message.answer("⚠️ لطفاً یک عدد معتبر وارد کنید.")
            return
        raw = str(val)

    await db.set_setting(key, raw)
    await state.clear()
    await message.answer(
        f"✅ <b>{_setting_label(key)}</b> با موفقیت ذخیره شد.",
        reply_markup=admin_back_kb("adm:settings", "⚙️ بازگشت به تنظیمات"),
    )


# ---------- Broadcast ----------


@router.callback_query(F.data == "adm:broadcast")
async def cb_admin_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(AdminBroadcastStates.waiting_message)
    if callback.message:
        await callback.message.edit_text(
            "📢 <b>ارسال پیام همگانی</b>\n\n"
            "پیام متنی (یا عکس/فایل دارای کپشن) مورد نظر را ارسال کنید.\n"
            "قبل از ارسال برای کاربران، پیش‌نمایش و تأیید نهایی از شما گرفته می‌شود.\n"
            "(برای لغو می‌توانید /cancel یا دکمه انصراف را بزنید.)",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
    await callback.answer()


@router.message(AdminBroadcastStates.waiting_message, NOT_CMD_OR_MENU)
async def msg_admin_broadcast_preview(
    message: Message, state: FSMContext, bot: Bot, db: Database
) -> None:
    if message.text is not None and not message.text.strip():
        await message.answer(
            "⚠️ پیام خالی نمی‌تواند ارسال شود. لطفاً متن یا رسانه معتبر ارسال کنید.",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
        return

    try:
        await bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
        )
    except Exception:
        logger.exception("Failed to preview broadcast message")
        await message.answer(
            "⚠️ امکان پیش‌نمایش این پیام وجود ندارد. لطفاً پیام دیگری ارسال کنید یا انصراف بزنید.",
            reply_markup=cancel_inline_kb("adm:menu"),
        )
        return

    recipients_count = len(await db.get_all_user_ids())
    await state.update_data(
        broadcast_chat_id=message.chat.id,
        broadcast_message_id=message.message_id,
    )
    await state.set_state(AdminBroadcastStates.confirming_send)
    await message.answer(
        "⚠️ <b>تأیید نهایی ارسال همگانی</b>\n\n"
        f"پیام بالا برای <b>{recipients_count}</b> کاربر فعال ارسال خواهد شد.\n"
        "آیا از ارسال آن مطمئن هستید؟",
        reply_markup=admin_broadcast_confirm_kb(),
    )


@router.message(AdminBroadcastStates.confirming_send, NOT_CMD_OR_MENU)
async def msg_admin_broadcast_confirm_reminder(message: Message) -> None:
    await message.answer(
        "⚠️ پیام شما هنوز ارسال نشده است.\n"
        "لطفاً از دکمه‌های «✅ تأیید و ارسال به همه»، «✏️ تغییر پیام» یا «❌ لغو» استفاده کنید.",
        reply_markup=admin_broadcast_confirm_kb(),
    )


@router.callback_query(
    AdminBroadcastStates.confirming_send, F.data == "adm:broadcast:cancel"
)
async def cb_admin_broadcast_cancel(
    callback: CallbackQuery, state: FSMContext
) -> None:
    await state.clear()
    if callback.message:
        await callback.message.edit_text(
            "❌ ارسال همگانی لغو شد و هیچ پیامی برای کاربران ارسال نشد.",
            reply_markup=admin_back_kb(),
        )
    await callback.answer("لغو شد")


async def _copy_with_retry(
    bot: Bot,
    chat_id: int,
    from_chat_id: int,
    message_id: int,
    *,
    max_retries: int = 5,
) -> bool:
    for attempt in range(max_retries + 1):
        try:
            await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=from_chat_id,
                message_id=message_id,
            )
            return True
        except TelegramRetryAfter as exc:
            if attempt >= max_retries:
                logger.warning(
                    "Broadcast to %s hit RetryAfter %s times; giving up",
                    chat_id,
                    max_retries + 1,
                )
                return False
            wait_for = max(float(exc.retry_after), 0.1) + 0.5
            logger.info(
                "Broadcast rate limited for user %s; sleeping %.2fs (attempt %s/%s)",
                chat_id,
                wait_for,
                attempt + 1,
                max_retries,
            )
            await asyncio.sleep(wait_for)
        except (TelegramForbiddenError, TelegramBadRequest):
            return False
        except TelegramAPIError:
            logger.warning("Broadcast API error for user %s", chat_id, exc_info=True)
            return False
        except Exception:
            logger.exception("Unexpected broadcast error for user %s", chat_id)
            return False
    return False


async def _run_broadcast(
    bot: Bot,
    user_ids: list[int],
    from_chat_id: int,
    message_id: int,
    status_msg: Message,
) -> None:
    sent = 0
    failed = 0
    try:
        for uid in user_ids:
            ok = await _copy_with_retry(
                bot,
                chat_id=uid,
                from_chat_id=from_chat_id,
                message_id=message_id,
            )
            if ok:
                sent += 1
            else:
                failed += 1
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        logger.info("Broadcast task cancelled (%s sent, %s failed)", sent, failed)
        raise
    except Exception:
        logger.exception("Unexpected failure inside broadcast background task")
        try:
            await status_msg.edit_text(
                f"⚠️ ارسال همگانی با خطای غیرمنتظره متوقف شد.\n"
                f"ارسال موفق تا قبل از توقف: <b>{sent}</b>\n"
                f"ناموفق: <b>{failed}</b>",
                reply_markup=admin_back_kb(),
            )
        except TelegramAPIError:
            logger.warning("Failed to update error broadcast status message", exc_info=True)
        return

    try:
        await status_msg.edit_text(
            f"✅ ارسال همگانی به پایان رسید.\n"
            f"ارسال موفق: <b>{sent}</b>\n"
            f"ناموفق (بلاک/خطا): <b>{failed}</b>",
            reply_markup=admin_back_kb(),
        )
    except TelegramAPIError:
        logger.warning("Failed to update final broadcast status message", exc_info=True)


@router.callback_query(
    AdminBroadcastStates.confirming_send, F.data == "adm:broadcast:confirm"
)
async def cb_admin_broadcast_confirm(
    callback: CallbackQuery, state: FSMContext, bot: Bot, db: Database
) -> None:
    async with _broadcast_lock:
        data = await state.get_data()
        from_chat_id = data.get("broadcast_chat_id")
        message_id = data.get("broadcast_message_id")
        if from_chat_id is None or message_id is None:
            await state.clear()
            await callback.answer(
                "این ارسال قبلاً انجام یا لغو شده است.", show_alert=True
            )
            return
        await state.clear()

    user_ids = await db.get_all_user_ids()
    await callback.answer("ارسال همگانی در پس‌زمینه آغاز شد")
    if callback.message:
        status_msg = await callback.message.edit_text(
            f"⏳ در حال ارسال پیام به {len(user_ids)} کاربر در پس‌زمینه...\n"
            "می‌توانید هم‌زمان از ربات استفاده کنید."
        )
    else:
        status_msg = await bot.send_message(
            callback.from_user.id,
            f"⏳ در حال ارسال پیام به {len(user_ids)} کاربر در پس‌زمینه...\n"
            "می‌توانید هم‌زمان از ربات استفاده کنید.",
        )

    task = asyncio.create_task(
        _run_broadcast(
            bot,
            user_ids=user_ids,
            from_chat_id=int(from_chat_id),
            message_id=int(message_id),
            status_msg=status_msg,
        )
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@router.callback_query(F.data.in_({"adm:broadcast:confirm", "adm:broadcast:cancel"}))
async def cb_admin_broadcast_stale(callback: CallbackQuery) -> None:
    await callback.answer(
        "این تأیید ارسال همگانی منقضی یا قبلاً انجام شده است.", show_alert=True
    )


@router.message(IN_ADMIN_STATE, IsOtherCommandOrNavFilter())
async def msg_admin_ignore_command_or_nav(message: Message) -> None:
    await message.answer(
        "⚠️ دستورات و دکمه‌های منو در این مرحله به‌عنوان ورودی پذیرفته نمی‌شوند.\n"
        "برای لغو این مرحله، دستور /cancel یا دکمه انصراف را بزنید."
    )
