from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from database.repo import SubRepo
from handlers.admin.utils import admin_edit_or_answer
from keyboards.admin import sub_control_kb, subs_list_kb

router = Router()

ITEMS_PER_PAGE = 20


async def render_subs_in_region(
    callback: CallbackQuery,
    state: FSMContext | None,
    region: str,
    page: int = 0,
) -> None:
    all_subs = await SubRepo.get_subs_by_region(region)
    total_items = len(all_subs)

    if total_items == 0:
        await callback.answer("В этом регионе нет ключей", show_alert=True)
        return

    total_pages = (total_items + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE
    safe_page = max(0, min(page, total_pages - 1))

    start_idx = safe_page * ITEMS_PER_PAGE
    end_idx = start_idx + ITEMS_PER_PAGE
    current_subs = all_subs[start_idx:end_idx]

    text = (
        f"<blockquote>📂 Регион: <b>{region}</b>\n\n"
        f"Всего ключей: <b>{total_items}</b>\n"
        f"Страница: <b>{safe_page + 1}/{total_pages}</b>\n\n"
        f"👇 Нажмите на ключ для управления.</blockquote>"
    )

    await admin_edit_or_answer(
        callback,
        state,
        text,
        reply_markup=subs_list_kb(
            current_subs,
            region,
            safe_page,
            total_pages,
            index_offset=start_idx,
        ),
    )


async def render_sub_details(
    callback: CallbackQuery,
    state: FSMContext | None,
    sub_id: int,
) -> None:
    sub = await SubRepo.get_sub_by_id(sub_id)
    if not sub:
        await callback.answer("Ключ не найден (возможно удален)", show_alert=True)
        return

    status_emoji = "🟢 АКТИВЕН" if sub.is_active else "🔴 ОТКЛЮЧЕН"
    ai_status = "✅ Да" if sub.ai_available else "❌ Нет"
    no_ads_status = "✅ Да" if sub.no_ads else "❌ Нет"

    text = (
        f"<blockquote>🆔 ID: <code>{sub.id}</code>\n"
        f"🌍 Страна: {sub.region}\n"
        f"📶 Статус: <b>{status_emoji}</b>\n"
        f"⚡️ Скорость: {sub.speed_mbps:.1f} Mbps\n"
        f"🤖 AI доступ: {ai_status}\n"
        f"🛡 No-Ads: {no_ads_status}\n\n"
        f"🔑 <b>Конфиг (Full):</b>\n<pre>{sub.vless_key}</pre></blockquote>"
    )

    await admin_edit_or_answer(
        callback,
        state,
        text,
        reply_markup=sub_control_kb(sub.id, sub.is_active, sub.region),
    )


@router.callback_query(F.data.startswith("manage_region_"))
async def list_subs_in_region(callback: CallbackQuery, state: FSMContext):
    if not callback.data:
        return
    data_part = callback.data.split("manage_region_")[1]

    if ":" in data_part:
        region, page_str = data_part.rsplit(":", 1)
        try:
            page = int(page_str)
        except ValueError:
            page = 0
    else:
        region = data_part
        page = 0

    await render_subs_in_region(callback, state, region, page)


@router.callback_query(F.data.startswith("sub_detail_"))
async def show_sub_details(callback: CallbackQuery, state: FSMContext):
    if not callback.data:
        return
    try:
        sub_id = int(callback.data.split("sub_detail_")[1])
    except ValueError:
        await callback.answer("Invalid ID")
        return

    await render_sub_details(callback, state, sub_id)


@router.callback_query(F.data.startswith("sub_toggle_"))
async def toggle_sub(callback: CallbackQuery, state: FSMContext):
    if not callback.data:
        return
    try:
        sub_id = int(callback.data.split("sub_toggle_")[1])
    except ValueError:
        return

    sub = await SubRepo.get_sub_by_id(sub_id)
    if sub:
        await SubRepo.toggle_active(sub_id, sub.is_active)
        await render_sub_details(callback, state, sub_id)
    else:
        await callback.answer("Ключ не найден", show_alert=True)
