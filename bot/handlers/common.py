from __future__ import annotations

from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import repo
from bot.keyboards.inline import (
    origin_of,
    CB_CANCEL,
    CB_MENU,
    CB_NOP,
    back_to_menu,
    howto_kb,
    MenuState,
    main_menu,
    more_menu,
    notify_settings_kb,
    server_card,
)
from bot.services import s3_mirror
from bot.texts import t, ui

router = Router(name="common")



def build_sub_status_line(user) -> str:
    """Строка о подписке для главного меню: раньше за сроком нужно было идти
    в отдельный раздел «Подписка».

    NULL в sub_expires_at — БЕССРОЧНАЯ подписка (грандфазер, спец-юзеры, админ),
    а не отсутствие подписки: так это поле трактует весь остальной код
    (devices._sub_active, wdtt, billing, revive)."""
    expires = user.sub_expires_at
    if expires is None:
        return "🎫 Подписка: <b>бессрочно</b>"
    # SQLite отдаёт naive datetime — сравнивать с aware нельзя.
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if expires <= now:
        return "🎫 Подписка: <b>не активна</b>"
    # Полные оставшиеся сутки, но не меньше 1: «0» на работающей подписке
    # читалось бы как «уже отключено».
    #
    # Округление ВВЕРХ обещало бы день, которого нет («5 суток и 1 час» → 6);
    # чистое округление вниз даёт 6 на ровно семи сутках, потому что доли
    # секунды между выдачей и показом уже съедены. Поэтому считаем сутки,
    # отбрасывая доли секунды.
    # Секунда допуска — на дорогу от выдачи подписки до показа экрана: без неё
    # ровно семь выданных суток превращались бы в «6 дней».
    left = expires - now
    days = max(1, int((left.total_seconds() + 1) // 86400))
    return f"🎫 Подписка: <b>активна</b>, осталось дней: <b>{days}</b>"


async def build_menu_state(session: AsyncSession, user) -> MenuState:
    """Состояние, от которого зависит набор кнопок главного меню.

    Считается в одном месте: меню собирается из /start, /menu и возврата
    «‹ Меню», и три копии этой логики разъехались бы на первой же правке.
    """
    from bot.handlers.devices import _sub_active

    return MenuState(
        sub_active=_sub_active(user),
        has_devices=await repo.count_active_devices(session, user.id) > 0,
        is_trial=bool(user.is_trial),
    )


async def build_home_text(
    session: AsyncSession,
    user,
    *,
    is_start: bool = False,
    is_new: bool = False,
    display_name: str | None = None,
) -> str:
    """Единый компактный экран главного меню со сводкой подписки, устройств и баланса."""
    from bot.config import settings
    from bot.handlers.devices import _sub_active
    from bot.services.pricing import fmt_rub, monthly_price_kopeks

    name = ui.safe(display_name or user.full_name) or "друг"
    if user.is_admin and is_start:
        return t.start_admin.format(name=name)

    used_dev = await repo.count_active_devices(session, user.id)
    used_byp = await repo.count_active_wdtt_for_user(session, user.id)
    sub_active = _sub_active(user)

    expires = user.sub_expires_at
    if expires is None:
        sub_val = "бессрочно"
    else:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if expires <= now:
            sub_val = "не активна"
        else:
            days = max(1, int(((expires - now).total_seconds() + 1) // 86400))
            sub_val = f"активна · {days} дн."

    facts = [
        ui.fact("🎫", "Подписка", sub_val),
        ui.fact("📱", "Устройства", f"{used_dev} из {user.sub_max_devices}"),
        ui.fact("⚡", "Резервные", f"{used_byp} из {user.sub_max_bypass}"),
        ui.fact("💰", "Баланс", fmt_rub(user.balance_kopeks)),
    ]

    lead: str | None = None
    note: str | None = None
    help_txt: str | None = None

    if is_start:
        head = f"👋 <b>Привет, {name}!</b>"
        if is_new or (user.is_trial and sub_active and used_dev == 0):
            base_price = fmt_rub(monthly_price_kopeks(1, 0))
            lead = (
                f"Пробный период открыт — <b>{settings.trial_days} дн.</b> "
                f"бесплатно, дальше от <b>{base_price}/мес</b>."
            )
            help_txt = ui.help_block("💡 Что тут есть", t.start_help_block)
    else:
        head = t.menu_title

    if sub_active and used_dev == 0:
        note = "Нажми «🚀 Подключить устройство» ниже — через пару минут VPN заработает."
    elif not sub_active:
        note = "Продли подписку, чтобы вернуть доступ на всех устройствах."

    return ui.screen(head, lead=lead, facts=facts, note=note, help=help_txt)


async def send_start_screens(
    message: Message,
    user,
    *,
    is_new: bool,
    session: AsyncSession,
    display_name: str | None = None,
) -> None:
    """Единый живой хаб при /start или после согласия с условиями (без 2-го спам-сообщения)."""
    menu_state = await build_menu_state(session, user)
    text = await build_home_text(
        session,
        user,
        is_start=True,
        is_new=is_new,
        display_name=display_name or user.full_name,
    )
    await _send_main_menu(message, user.is_admin, menu_state, text_override=text)




# --- /start ------------------------------------------------------------------

@router.message(CommandStart(deep_link=True))
async def cmd_start_deep(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    await state.clear()
    # Для рефералки важно знать, был ли юзер в базе ДО этого /start:
    # реферер привязывается только к действительно новым.
    existed = await repo.get_user_by_tg_id(session, message.from_user.id) is not None
    user = await repo.get_or_create_user(
        session,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )

    token = (command.args or "").strip()

    # Реф-ссылка t.me/<bot>?start=ref_<код> — код именной («ref_vlad»), но
    # старые числовые ссылки понимаются тоже: они уже разосланы (Блок «Рефка»).
    if token.startswith("ref_"):
        if not existed and user.referrer_id is None:
            from bot.services import referral

            referrer = await referral.resolve(session, token[4:])
            if referrer is not None and referrer.id != user.id:
                user.referrer_id = referrer.id
                await session.commit()
                logger.info("Referral: user {} invited by {}", user.id, referrer.id)
        # Гейт и здесь: иначе новый юзер по реф-ссылке получал бы меню, минуя
        # экран условий. Реферер уже привязан выше — согласие его не отменяет.
        await send_start_screens(message, user, is_new=not existed, session=session)
        return

    # Незнакомый токен в /start больше ничего не значит: инвайты удалены
    # 20.08.2026, а реферальные ссылки разобраны выше. Молча показываем меню —
    # ругаться на ссылку, которой просто нет, незачем.
    await send_start_screens(message, user, is_new=not existed, session=session)


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    await state.clear()
    existed = await repo.get_user_by_tg_id(session, message.from_user.id) is not None
    user = await repo.get_or_create_user(
        session,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    await send_start_screens(message, user, is_new=not existed, session=session)


async def _send_main_menu(
    message: Message,
    is_admin: bool,
    state: MenuState,
    *,
    text_override: str | None = None,
) -> None:
    if text_override is not None:
        await ui.send_live_screen(
            message,
            text_override,
            reply_markup=main_menu(is_admin, state),
            delete_previous=True,
        )
        return
    if is_admin:
        text = t.start_admin.format(name=ui.safe(message.from_user.full_name) or "друг")
    else:
        from bot.config import settings
        from bot.services.pricing import fmt_rub, monthly_price_kopeks

        text = t.start_user.format(
            name=ui.safe(message.from_user.full_name) or "друг",
            trial_days=settings.trial_days,
            trial_devices=settings.trial_devices,
            trial_bypass=settings.trial_bypass,
            trial_gb=settings.trial_traffic_gb,
            # «от» — значит от САМОГО дешёвого тарифа, а это одна позиция
            # (90 ₽). Подставлять сюда типовой 1+1 за 120 ₽ значит обещать
            # «от 120», когда есть тариф за 90.
            base_price=fmt_rub(monthly_price_kopeks(1, 0)),
        )
    await message.answer(text, reply_markup=main_menu(is_admin, state))


# Кнопки-заглушки (числа в конструкторе тарифа, «−»/«+» на границах): без этого
# хендлера Telegram крутил бы на них спиннер до таймаута.
@router.callback_query(F.data == CB_NOP)
async def cb_nop(call: CallbackQuery) -> None:
    await call.answer()


# --- /menu, /help ------------------------------------------------------------

@router.message(Command("menu"))
async def cmd_menu(message: Message, session: AsyncSession, state: FSMContext) -> None:
    await state.clear()
    user = await repo.get_or_create_user(
        session,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    text = await build_home_text(session, user, display_name=message.from_user.full_name)
    await ui.send_live_screen(
        message,
        text,
        reply_markup=main_menu(user.is_admin, await build_menu_state(session, user)),
        delete_previous=True,
        delete_trigger=True,
    )


@router.callback_query(F.data == f"{CB_MENU}:open")
async def cb_menu_open(call: CallbackQuery, session: AsyncSession, state: FSMContext) -> None:
    await state.clear()
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    text = await build_home_text(session, user, display_name=call.from_user.full_name)
    await ui.edit_or_replace(
        call,
        text,
        reply_markup=main_menu(user.is_admin, await build_menu_state(session, user)),
    )
    await call.answer()


@router.callback_query(F.data == f"{CB_MENU}:more")
async def cb_menu_more(call: CallbackQuery) -> None:
    """Раздел «Ещё»: настройки, витрина и документы."""
    await ui.edit_or_replace(call, t.more_title, reply_markup=more_menu())
    await call.answer()


@router.callback_query(F.data.in_({f"{CB_MENU}:locations", f"{CB_MENU}:locations:more"}))
async def cb_menu_locations(call: CallbackQuery, session: AsyncSession) -> None:
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    await ui.edit_or_replace(
        call,
        await build_locations_text(session, user),
        reply_markup=back_to_menu(origin_of(call.data)),
    )
    await call.answer()


async def build_locations_text(session: AsyncSession, user) -> str:
    """Витрина доступных стран.

    Названия локаций ЭКРАНИРУЕМ: их вводит админ свободным текстом, они нигде
    не проверяются, а этот экран видят все юзеры — одна угловая скобка в
    названии обрушила бы его целиком (аудит 20.08.2026).
    """
    servers = await repo.list_ready_servers(session, for_user=user)
    lines = [t.locations_intro]
    if not servers:
        lines.append("\nПока идёт подготовка — заглядывай позже.")
    else:
        seen: list[str] = []
        for s in servers:
            loc = s.location or s.name  # fallback, если локация не задана
            if loc not in seen:
                seen.append(loc)
        for loc in seen:
            lines.append(f"{ui.safe(loc)} — ✅ Доступно")
    lines.append(t.locations_footer)
    return "\n".join(lines)


def _notify_text(enabled: bool) -> str:
    # Заголовок дословно повторяет кнопку меню «🔔 Оповещения» — связка
    # «нажал → увидел» без синонимов.
    state = "включены ✅" if enabled else "выключены 🔕"
    return (
        "🔔 <b>Оповещения</b>\n\n"
        f"Сейчас: <b>{state}</b>\n\n"
        "Бот заранее пришлёт сообщение, когда подписка будет заканчиваться — "
        "за 24 часа и за 1 час до отключения устройств."
    )


@router.callback_query(F.data.in_({f"{CB_MENU}:notify", f"{CB_MENU}:notify:more"}))
async def cb_menu_notify(call: CallbackQuery, session: AsyncSession) -> None:
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    await call.message.edit_text(
        _notify_text(user.expiry_warn_enabled),
        reply_markup=notify_settings_kb(user.expiry_warn_enabled, origin_of(call.data)),
    )
    await call.answer()


@router.callback_query(
    F.data.in_({f"{CB_MENU}:notify_toggle", f"{CB_MENU}:notify_toggle:more"})
)
async def cb_menu_notify_toggle(call: CallbackQuery, session: AsyncSession) -> None:
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    user.expiry_warn_enabled = not user.expiry_warn_enabled
    await session.commit()
    await call.message.edit_text(
        _notify_text(user.expiry_warn_enabled),
        reply_markup=notify_settings_kb(user.expiry_warn_enabled, origin_of(call.data)),
    )
    await call.answer("Готово")


@router.callback_query(F.data.in_({f"{CB_MENU}:howto", f"{CB_MENU}:howto:more"}))
async def cb_menu_howto(call: CallbackQuery) -> None:
    """Справка «как подключить» с выбором платформы (Android / iPhone / ПК)."""
    origin = origin_of(call.data)
    await ui.edit_or_replace(
        call,
        t.howto_intro,
        reply_markup=howto_kb(origin),
    )
    await call.answer()


@router.callback_query(
    F.data.regexp(rf"^{CB_MENU}:howto:(android|ios|pc)(:more)?$")
)
async def cb_menu_howto_platform(call: CallbackQuery) -> None:
    """Показывает инструкцию только для выбранной платформы."""
    from bot.texts.ru import IOS_INSTALL

    parts = (call.data or "").split(":")
    platform = parts[2]
    origin = origin_of(call.data)
    android_url = s3_mirror.get_android_app_url()
    if platform == "android":
        text = t.howto_android
    elif platform == "ios":
        text = t.howto_ios.format(ios_install=IOS_INSTALL.strip())
    else:
        text = t.howto_pc
    await ui.edit_or_replace(
        call,
        text,
        reply_markup=howto_kb(origin, android_url=android_url, active_platform=platform),
    )
    await call.answer()


@router.message(Command("help"))
@router.callback_query(F.data == f"{CB_MENU}:help")
async def cmd_help(event: Message | CallbackQuery) -> None:
    from bot.config import settings
    from bot.keyboards.inline import support_intro_kb
    # Прямой контакт — опциональное дополнение к сапорт-чату (если задан в .env).
    contact_block = (
        f"\nНапрямую: {settings.support_contact}" if settings.support_contact else ""
    )
    text = t.help_text.format(contact_block=contact_block)
    if isinstance(event, CallbackQuery):
        await ui.edit_or_replace(event, text, reply_markup=support_intro_kb())
        await event.answer()
    else:
        await ui.send_live_screen(
            event, text, reply_markup=support_intro_kb(), delete_trigger=True
        )


# --- /exit, /cancel — отмена любого состояния --------------------------------

@router.message(Command("exit", "cancel"))
async def cmd_exit(message: Message, state: FSMContext, session: AsyncSession) -> None:
    current = await state.get_state()
    if current is None:
        await state.clear()
        await ui.delete_message_safe(message)
        await message.answer(t.nothing_to_cancel)
        return
    user = await repo.get_or_create_user(
        session,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    menu_state = await build_menu_state(session, user)
    await ui.reply_live_prompt(
        message,
        state,
        t.cancelled,
        reply_markup=main_menu(user.is_admin, menu_state),
        clear_state=True,
    )


@router.callback_query(F.data == CB_CANCEL)
async def cb_cancel(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    """Единая отмена: возвращаем ровно туда, откуда пришли (в тот же экран, in-place).

    Приоритет назначения (`cancel_to` кладут сами потоки в FSM-данные):
      • wdtt   → список обхода БС;
      • dev    → список устройств;
      • ref    → реферальный экран (ввод своего имени в ссылке);
      • server_id → карточка сервера (создание peer/инвайта с карточки);
      • panel  → админ-панель (установка VPN, выбор сервера из панели);
      • иначе  → главное меню.
    Рендер делегируем реальным хендлерам, чтобы не дублировать экраны.
    """
    data = await state.get_data()
    await state.clear()
    dest = data.get("cancel_to")
    server_id = data.get("server_id")

    if dest == "wdtt":
        from bot.handlers.wdtt import cb_wdtt_my
        await cb_wdtt_my(call, state, session)
        return
    if dest == "dev":
        from bot.handlers.devices import cb_dev_list
        await cb_dev_list(call, session)
        return
    if dest == "bal":
        from bot.handlers.balance import cb_bal_my
        await cb_bal_my(call, state, session)
        return
    if dest == "ref":
        from bot.handlers.balance import cb_bal_ref
        await cb_bal_ref(call, session, origin=data.get("ref_origin"))
        return
    if server_id is not None:
        server = await repo.get_server(session, server_id)
        if server is not None:
            peers = await repo.list_peers_for_server(session, server.id)
            error_block = (
                f"\n<i>Last error:</i> <code>{ui.safe(server.last_error[:200])}</code>"
                if server.last_error
                else ""
            )
            text = t.server_card.format(
                name=server.name,
                host=server.host,
                wg_port=server.wg_port,
                status=server.status,
                peers=len(peers),
                error_block=error_block,
            )
            text += f"\n🌍 Локация: {ui.safe(server.location) or '—'}"
            await call.message.edit_text(
                text,
                reply_markup=server_card(server.id, server.wdtt_enabled, server.is_private),
            )
            await call.answer("Отменено")
            return
    if dest == "panel":
        from bot.handlers.admin import cmd_admin
        await cmd_admin(call, state)
        return

    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    await call.message.edit_text(
        t.cancelled,
        reply_markup=main_menu(user.is_admin, await build_menu_state(session, user)),
    )
    await call.answer()
