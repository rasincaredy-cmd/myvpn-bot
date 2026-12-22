"""Устройства и подписка (Блок 9).

Устройство = единица, которую лимитирует подписка; сейчас (1 сервер) это один
WG-пир. Self-service: юзер сам добавляет устройства до лимита подписки, бот
автоматически выдаёт конфиг. Доступы обхода БС привязываются к устройству
отдельно (см. handlers/wdtt.py).
"""
from __future__ import annotations

from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import repo
from bot.db.models import PeerStatus
from bot.keyboards.inline import (
    CB_DEVICE,
    CB_MENU,
    CB_SUB,
    back_to_devices_kb,
    back_to_menu,
    cancel_only,
    device_card_kb,
    device_created_kb,
    device_sub_kb,
    devices_list_kb,
    limit_reached_kb,
    sub_devices_pick_kb,
    subscription_kb,
)
from bot.loader import bot
from bot.services import amnezia, bypass_issue, relocate, s3_mirror
from bot.services.ssh import SSHError
from bot.states.install import DeviceStates
from bot.texts import t, ui
from bot.utils.timefmt import as_utc, fmt_msk
from bot.utils.validators import is_valid_label

# Переиспользуем машинерию создания пиров и единый экран выбора формата.
from bot.handlers.config_delivery import (
    ask_config_format,
    ask_config_format_for_device,
)
from bot.handlers.configs import provision_device_peers

router = Router(name="devices")

_DEVICES_PER_PAGE = 8


def _sub_active(user) -> bool:
    """Подписка активна: срок не задан (бессрочно) или ещё не истёк."""
    if user.sub_expires_at is None:
        return True
    return as_utc(user.sub_expires_at) > datetime.now(timezone.utc)


def _sub_line(user) -> str:
    if user.sub_expires_at is None:
        return "бессрочно"
    if not _sub_active(user):
        return f"истёк {fmt_msk(user.sub_expires_at, with_time=False)}"
    return f"до {fmt_msk(user.sub_expires_at)} (МСК)"


def _sub_base_url() -> str:
    from bot.config import settings

    if settings.s3_enabled:
        return settings.s3_base_url
    base = settings.miniapp_url.rstrip("/") if settings.miniapp_url else "http://localhost:8080"
    if base.endswith("/app"):
        base = base[:-4]
    elif "/app" in base:
        base = base.replace("/app", "")
    return base


def _build_sub_urls(token: str) -> tuple[str, str | None, str | None, bool]:
    return s3_mirror.build_sub_urls(token)


async def _can_auto_add_bypass(session: AsyncSession, user, device_id: int) -> bool:
    return await bypass_issue.can_auto_add_for_device(session, user, device_id)


async def _auto_issue_bypass_for_device(
    session: AsyncSession, user, device, preferred_servers: list | None = None
) -> bool:
    """Автоматически выдаёт резервное подключение устройству, если в тарифе есть слот."""
    return await bypass_issue.auto_issue_for_device(session, user, device, preferred_servers)


def _format_device_sub_text(
    device_label: str,
    sub_url: str,
    lan_sub_url: str | None,
    is_public: bool,
    *,
    rotated: bool = False,
) -> str:
    title = (
        f"🔄 <b>Ссылка подписки «{ui.safe(device_label)}» обновлена!</b>"
        if rotated
        else f"🔗 <b>Подписка · {ui.safe(device_label)}</b>"
    )
    lines = [title, "", f"<code>{sub_url}</code>"]
    if not is_public and lan_sub_url:
        lines.extend(["", "<b>Для подключения в домашней сети:</b>", f"<code>{lan_sub_url}</code>"])
    if rotated:
        lines.extend(["", "⚠️ <i>Прежняя ссылка отключена только у этого устройства — остальные устройства работают как раньше.</i>"])
    lines.extend([
        "",
        "💡 <i>Нажми на ссылку, чтобы скопировать её.</i>",
        "",
        "<b>Как подключиться:</b>",
        "Скачай <b>Moschata VPN</b> для своего устройства кнопкой ниже.",
        "💻 <b>Windows x64</b> · Установи приложение, подтверди установку службы и открой Moschata VPN. Вставь ссылку и нажми «Добавить подписку».",
        "📲 <b>Android</b> · Нажми «Добавить подписку» и вставь ссылку.",
        "",
        f"Внутри этой ссылки — настройки <b>только для «{ui.safe(device_label)}»</b> (обычный VPN и резервное подключение). Они обновляются сами.",
    ])
    return "\n".join(lines)


# --- Мои устройства ----------------------------------------------------------

@router.callback_query(F.data.regexp(rf"^{CB_DEVICE}:list(:\d+)?$"))
async def cb_dev_list(call: CallbackQuery, session: AsyncSession) -> None:
    parts = call.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    devices = await repo.list_devices_for_user(session, user.id, active_only=False)
    devices.sort(key=lambda d: (d.status != PeerStatus.ACTIVE, d.id))
    used = sum(1 for d in devices if d.status == PeerStatus.ACTIVE)
    total = len(devices)
    start = page * _DEVICES_PER_PAGE
    page_items = devices[start:start + _DEVICES_PER_PAGE]
    rows = [
        (d.id, "✅" if d.status == PeerStatus.ACTIVE else "🚫", d.label)
        for d in page_items
    ]
    can_add = _sub_active(user) and used < user.sub_max_devices

    head = "📱 <b>Мои устройства</b>"
    if not _sub_active(user):
        head += (
            "\n<i>Подписка закончилась — устройства на паузе, конфиги хранятся "
            "30 дней. Продли её в «🎫 Подписка» (кнопка ниже) — всё "
            "заработает само, заново ничего настраивать не нужно.</i>"
        )
    elif user.sub_max_devices == 0 and not devices:
        head += (
            "\n\nВ твоём тарифе сейчас нет устройств — только резервное "
            "подключение. Понадобится VPN — добавь их в «🎫 Подписка» → "
            "«⚙️ Сменить тариф»."
        )
    elif not devices:
        head += (
            "\n\nПока пусто. Устройство — это твой телефон, планшет или "
            "компьютер, на котором будет работать VPN.\n"
            "Жми «➕ Добавить устройство» — пришлю всё нужное для подключения "
            "и подскажу, как настроить."
        )

    await call.message.edit_text(
        head,
        reply_markup=devices_list_kb(
            rows, used, user.sub_max_devices, can_add, page,
            has_prev=page > 0, has_next=start + _DEVICES_PER_PAGE < total,
        ),
    )
    await call.answer()


@router.callback_query(F.data == f"{CB_DEVICE}:add")
async def cb_dev_add(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    if not _sub_active(user):
        # Экран, а не всплывашка: человек только что нажал «добавить», то есть
        # готов пользоваться сервисом — ему нужна кнопка оплаты, а не отказ.
        await call.message.edit_text(
            ui.screen(
                ui.title("🎫", "Подписка закончилась"),
                lead="Добавить устройство сейчас нельзя — VPN на паузе.",
                note=(
                    "Продли подписку — прежние устройства оживут сами, "
                    "заново настраивать ничего не придётся."
                ),
            ),
            reply_markup=limit_reached_kb(f"{CB_DEVICE}:list", "🔁 Продлить подписку"),
        )
        await call.answer()
        return
    used = await repo.count_active_devices(session, user.id)
    if used >= user.sub_max_devices:
        # Не всплывашка, а экран с выходом (Блок «Тариф»): человек упирался в
        # стену ровно в тот момент, когда готов был платить больше, и ему не
        # предлагали ничего. Теперь у стены есть дверь.
        if user.sub_max_devices == 0:
            # Не «(0/0)» — это читается как баг. Объясняем: таков тариф.
            lead = "В твоём тарифе нет устройств."
        else:
            lead = f"Все устройства тарифа заняты: {used} из {user.sub_max_devices}."
        await call.message.edit_text(
            ui.screen(
                ui.title("📱", "Нужно ещё устройство"),
                lead=lead,
                note=(
                    "Добавь их в тариф — неиспользованные дни не сгорят, они "
                    "пересчитаются под новый тариф. Или освободи место, удалив "
                    "ненужное устройство."
                ),
            ),
            reply_markup=limit_reached_kb(f"{CB_DEVICE}:list"),
        )
        await call.answer()
        return
    if not await repo.list_ready_servers(session, for_user=user):
        await call.answer("Локации сейчас недоступны — попробуй чуть позже.", show_alert=True)
        return
    await state.set_state(DeviceStates.label)
    await state.update_data(cancel_to="dev", ui_msg_id=call.message.message_id)  # отмена → список устройств
    await call.message.edit_text(t.device_ask_label, reply_markup=cancel_only())
    await call.answer()


@router.message(DeviceStates.label, F.text)
async def step_device_label(message: Message, state: FSMContext, session: AsyncSession) -> None:
    label = message.text.strip()
    if not is_valid_label(label):
        await ui.edit_fsm_or_answer(
            bot, state, message,
            "Такое название не подходит. До 32 символов: буквы, цифры, пробелы, "
            "дефис или подчёркивание — например, «Телефон мамы». Попробуй ещё раз:",
            reply_markup=cancel_only(),
        )
        return
    data = await state.get_data()
    ui_msg_id = data.get("ui_msg_id") if isinstance(data, dict) else None
    await state.clear()
    user = await repo.get_or_create_user(
        session,
        tg_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
    )
    # Повторная проверка лимита/срока (мог измениться, пока вводил метку).
    if not _sub_active(user) or await repo.count_active_devices(session, user.id) >= user.sub_max_devices:
        await ui.clean_message(message)
        text_lim = (
            "Не получилось добавить устройство: достигнут лимит по подписке "
            "или она закончилась. Загляни в «🎫 Подписка»."
        )
        if ui_msg_id:
            try:
                await bot.edit_message_text(chat_id=message.chat.id, message_id=ui_msg_id, text=text_lim, reply_markup=back_to_menu())
                return
            except Exception:
                pass
        await message.answer(text_lim, reply_markup=back_to_menu())
        return
    if not await repo.list_ready_servers(session, for_user=user):
        await ui.clean_message(message)
        text_nosrv = "Локации сейчас недоступны — попробуй чуть позже."
        if ui_msg_id:
            try:
                await bot.edit_message_text(chat_id=message.chat.id, message_id=ui_msg_id, text=text_nosrv, reply_markup=back_to_menu())
                return
            except Exception:
                pass
        await message.answer(text_nosrv, reply_markup=back_to_menu())
        return

    await ui.clean_message(message)
    status_msg = None
    if ui_msg_id:
        try:
            status_msg = await bot.edit_message_text(
                chat_id=message.chat.id, message_id=ui_msg_id, text="⏳ Создаю устройство..."
            )
        except Exception:
            status_msg = None
    if status_msg is None:
        status_msg = await message.answer("⏳ Создаю устройство...")
    device = await repo.create_device(session, user_id=user.id, label=label)
    try:
        # Устройство = группа конфигов по всем READY-локациям (Блок 8). expires_at=None:
        # срок гейтит подписка на уровне устройства (планировщик), а не пир.
        made = await provision_device_peers(session, user, device)
        if not made:
            raise SSHError("не удалось создать конфиг ни на одной локации")
        bypass_added = await _auto_issue_bypass_for_device(
            session, user, device, [srv for srv, _p in made]
        )
        dev_token = await repo.get_or_create_device_sub_token(session, device.id)
        await session.commit()
    except SSHError as exc:
        await session.rollback()
        # Сырой exc юзеру не показываем: пугает, может раскрыть host:port
        # сервера и сломать HTML-разметку символом «<».
        logger.warning("Device create failed: {}", exc)
        await status_msg.edit_text(
            "⚠️ Не получилось создать устройство — что-то сбоит на нашей "
            "стороне. Подожди пару минут и попробуй ещё раз. Не помогло — "
            "загляни в «🆘 Поддержка», разберёмся.",
            reply_markup=back_to_menu(),
        )
        return
    except Exception:
        await session.rollback()
        logger.exception("Unexpected device create error")
        await status_msg.edit_text(t.error_generic, reply_markup=back_to_menu())
        return

    await s3_mirror.sync_user_subscriptions(session, user.id)

    sub_url, info_url, lan_sub_url, is_public = _build_sub_urls(dev_token)
    bypass_note = (
        "⚡ Резервное подключение уже добавлено внутрь ссылки."
        if bypass_added
        else "⚡ Резервное подключение можно добавить отдельно, если оно есть в тарифе."
    )
    msg_lines = [
        f"🎉 <b>Устройство «{ui.safe(label)}» добавлено</b>\n",
        f"🔗 <b>Персональная ссылка подписки</b> (нажми, чтобы скопировать):",
        f"<code>{sub_url}</code>",
    ]
    if not is_public and lan_sub_url:
        msg_lines.append(f"<code>{lan_sub_url}</code>")
    msg_lines.extend([
        "",
        "Скачай <b>Moschata VPN</b> кнопкой ниже.",
        "💻 <b>Windows x64</b> · Подтверди установку службы. Открой Moschata VPN, вставь ссылку и нажми «Добавить подписку».",
        "📲 <b>Android</b> · Нажми «Добавить подписку» и вставь ссылку.",
        bypass_note,
        "Если пользуешься <b>AmneziaVPN</b> (iOS, Mac, Linux, роутер) — жми «📥 Конфиг (AmneziaVPN)» ниже.",
    ])
    kb_created = device_created_kb(
        device.id,
        apk_url=s3_mirror.get_android_app_url(),
        info_url=info_url,
    )
    if hasattr(status_msg, "edit_text"):
        await status_msg.edit_text("\n".join(msg_lines), reply_markup=kb_created)
    else:
        await message.answer("\n".join(msg_lines), reply_markup=kb_created)


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:open:"))
async def cb_dev_open(call: CallbackQuery, session: AsyncSession) -> None:
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    active = device.status == PeerStatus.ACTIVE

    # Дозакинуть недостающие локации (Блок 8): если появилась новая страна —
    # устройство получает там конфиг при открытии, и мы сразу его присылаем.
    if active and _sub_active(user):
        made = await provision_device_peers(session, user, device)
        if made:
            await session.commit()
            for _server, peer in made:
                await ask_config_format(call.message.chat.id, session, peer)

    peers = await repo.list_peers_for_device(session, device.id)
    accesses = await repo.list_wdtt_for_device(session, device.id)
    # Доживающий после переезда конфиг (Этап C) в списке не показываем: он уже
    # заменён новым в той же локации, и две строки одной страны читались бы как
    # удвоение. Работать он при этом продолжает — сутки на замену файла есть.
    active_peers = relocate.visible_peers(peers)
    lines = [
        f"📱 <b>{device.label}</b>",
        f"• Статус: <b>{t.STATUS_RU.get(device.status, device.status)}</b>",
    ]
    if not active:
        lines.append(
            "\n⏸ <i>Отключено до продления подписки. Конфиги сохраняются "
            "30 дней и оживут при продлении сами — удалять устройство не нужно.</i>"
        )
    locations: list[tuple[int, str]] = []
    if active_peers:
        labels = await repo.server_labels_map(session)
        lines.append("• Конфиги по локациям:")
        for p in active_peers:
            loc = labels.get(p.server_id, "?")
            # Расход по каждому конфигу (Блок «Мелочи 2»): раньше в карточке был
            # только список локаций, и юзер не видел, что куда потратил.
            lines.append(f"   • {loc} — {amnezia.fmt_bytes(p.traffic_used_bytes)}")
            locations.append((p.id, loc))
    active_acc = [a for a in accesses if a.status == PeerStatus.ACTIVE]
    lines.append(f"• Резервных подключений: <b>{len(active_acc)}</b>")
    # Итог по устройству — конфиги плюс обходы, привязанные к нему. Отозванные
    # тоже в сумме: трафик уже потрачен и в лимит подписки он вошёл.
    dev_total = sum(p.traffic_used_bytes for p in peers) + sum(
        a.traffic_used_bytes for a in accesses
    )
    lines.append(f"• 📊 Всего трафика: <b>{amnezia.fmt_bytes(dev_total)}</b>")
    # Кнопка «Сменить сервер» (Этап C): есть что переселять, устройство живо и
    # подписка не кончилась. Кулдаун здесь не смотрим — он живёт на экранах
    # переезда: карточка не должна ходить на каждый конфиг за его сроком.
    can_move = bool(active_peers) and active and _sub_active(user)
    can_add_bypass = active and await _can_auto_add_bypass(session, user, device.id)
    await call.message.edit_text(
        "\n".join(lines),
        reply_markup=device_card_kb(
            device.id, can_get=active, can_revoke=active,
            locations=locations, can_move=can_move,
            can_add_bypass=can_add_bypass,
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:send1:"))
async def cb_dev_send_one(call: CallbackQuery, session: AsyncSession) -> None:
    """Отправить конфиг одной локации устройства (кнопка на локацию)."""
    peer_id = int(call.data.rsplit(":", 1)[-1])
    peer = await repo.get_peer(session, peer_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if peer is None or user is None or peer.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    if peer.status != PeerStatus.ACTIVE:
        await call.answer("Конфиг отозван", show_alert=True)
        return
    # Третья точка выдачи (Этап C): кнопки на доживающий конфиг карточка больше
    # не рисует, но старое сообщение в чате нажимается — и юзер настроил бы в
    # приложении файл, который через сутки погаснет сам.
    if peer.grace_until is not None:
        await call.answer(
            "Этот конфиг заменён новым — открой карточку устройства.",
            show_alert=True,
        )
        return
    with ui.edit_context(call.message):
        await ask_config_format(call.message.chat.id, session, peer)
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:send:"))
async def cb_dev_send(call: CallbackQuery, session: AsyncSession) -> None:
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    # Та же фильтрация, что в карточке: «получить все» не должно слать
    # доживающий после переезда конфиг — в приложении уже нужен новый.
    peers = relocate.visible_peers(await repo.list_peers_for_device(session, device.id))
    if not peers:
        await call.answer("Нет активных конфигов", show_alert=True)
        return
    # Вопрос про формат задаём один раз на устройство: до 10.08.2026 он
    # приходил на каждую локацию, и юзер отвечал на него столько раз,
    # сколько у него конфигов.
    with ui.edit_context(call.message):
        await ask_config_format_for_device(call.message.chat.id, session, device, peers)
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:ren:"))
async def cb_dev_rename(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    """Переименование своего устройства (Блок «Ревизия»). Только метка в БД:
    конфиги на руках не трогаем, у них имя из локации (config_display_base)."""
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    await state.set_state(DeviceStates.rename)
    await state.update_data(device_id=device_id, cancel_to="dev", ui_msg_id=call.message.message_id)
    await call.message.edit_text(
        "✏️ <b>Переименование устройства</b>\n\n"
        f"Сейчас: <code>{device.label}</code>\n\n"
        "Введи новое название (до 32 символов: буквы, цифры, пробелы, дефис "
        "или подчёркивание):",
        reply_markup=cancel_only(),
    )
    await call.answer()


@router.message(DeviceStates.rename, F.text)
async def step_device_rename(message: Message, state: FSMContext, session: AsyncSession) -> None:
    label = message.text.strip()
    if not is_valid_label(label):
        await ui.edit_fsm_or_answer(
            bot, state, message,
            "Такое название не подходит. До 32 символов: буквы, цифры, пробелы, "
            "дефис или подчёркивание. Попробуй ещё раз:",
            reply_markup=cancel_only(),
        )
        return
    data = await state.get_data()
    device = await repo.get_device(session, data["device_id"])
    user = await repo.get_user_by_tg_id(session, message.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await ui.edit_fsm_or_answer(
            bot, state, message, "Устройство не найдено.", reply_markup=back_to_menu(), clear_ui=True
        )
        await state.clear()
        return
    old = device.label
    device.label = label
    # Метки пиров и wdtt-доступов копируют метку устройства при создании —
    # тянем их за собой, чтобы админ-вью и wdtt-карточки не разъезжались.
    for p in await repo.list_peers_for_device(session, device.id):
        p.label = label
    for a in await repo.list_wdtt_for_device(session, device.id):
        a.label = label
    await session.commit()
    await s3_mirror.sync_user_subscriptions(session, user.id)
    logger.info("User {} renamed device {}: {} -> {}", user.id, device.id, old, label)
    from aiogram.utils.keyboard import InlineKeyboardBuilder as IKB
    kb = IKB()
    kb.button(text="‹ Устройство", callback_data=f"{CB_DEVICE}:open:{device.id}")
    await ui.edit_fsm_or_answer(
        bot, state, message,
        f"✅ Устройство теперь называется <b>{ui.safe(label)}</b>.\n"
        "<i>Конфиги на твоих устройствах перенастраивать не нужно — название "
        "меняется только в боте.</i>",
        reply_markup=kb.as_markup(),
        clear_ui=True,
    )
    await state.clear()


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:revoke:"))
async def cb_dev_revoke(call: CallbackQuery, session: AsyncSession) -> None:
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    # Снимаем всё с серверов и удаляем устройство из БД целиком (освобождает IP).
    from bot.services import teardown
    label = device.label
    # Резервные подключения устройство переживают (решение Влада 4.08) — но
    # молча это выглядит как их пропажа: юзер видел их числом в карточке
    # устройства, а после удаления карточки нет. Говорим, куда они делись.
    kept = len(await repo.list_wdtt_for_device(session, device_id))
    # Журнал пишет сама delete_device, одной транзакцией с удалением: иначе при
    # сбое ниже (например, Telegram не принял edit_text) устройство осталось бы
    # снесённым, а следа в истории юзера не осталось. Врезки здесь больше нет —
    # она бы задвоила событие.
    old_dev_token = device.sub_token
    await teardown.delete_device(
        session, device,
        actor_tg_id=user.tg_id,
        details=f"Устройство «{label}» удалено юзером",
    )
    await session.commit()
    await s3_mirror.delete_subscription_token(old_dev_token)
    await s3_mirror.sync_user_subscriptions(session, user.id)
    # Удаление необратимо (ревайв невозможен) — фиксируем в лог, кто и что снёс.
    logger.info("User {} deleted device {} ({})", user.id, device_id, label)
    # Возврат в список устройств, а не в меню (Блок «Мелочи 2»).
    text = t.device_revoked.format(label=label)
    if kept:
        text += "\n\n" + t.device_revoked_bypass_kept
    await call.message.edit_text(text, reply_markup=back_to_devices_kb())
    await call.answer()


# --- Подписка ------------------------------------------------------------

@router.callback_query(F.data == f"{CB_SUB}:my")
async def cb_sub_my(call: CallbackQuery, session: AsyncSession) -> None:
    """Экран подписки.

    Переверстан 20.08.2026 (Блок «Облик»): было пять буллетов и два абзаца
    курсивом на шестьдесят слов каждый — про триал и про автопродление. Абзацы
    уехали в свёрнутую справку, факты стали строками-иконками.
    """
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    used = await repo.count_active_devices(session, user.id)
    bypass = await repo.count_active_wdtt_for_user(session, user.id)
    from bot.config import settings
    from bot.services import cryptopay
    from bot.services.pricing import fmt_rub, monthly_price_kopeks

    active = _sub_active(user)
    can_pay = cryptopay.enabled()
    on_trial = user.is_trial and active and user.sub_expires_at is not None
    perpetual = user.sub_expires_at is None and not user.is_trial

    facts = [
        ui.fact("📱", "Устройства", f"{used} из {user.sub_max_devices}"),
        ui.fact("⚡", "Резервные подключения", f"{bypass} из {user.sub_max_bypass}"),
        ui.fact("📅", "Срок", _sub_line(user)),
        ui.fact(
            "📊", "Трафик",
            amnezia.fmt_traffic_line(
                await repo.sub_traffic_used(session, user),
                user.sub_traffic_limit_bytes,
                expired=not active,
            ),
        ),
        ui.fact("💰", "Баланс", fmt_rub(user.balance_kopeks)),
    ]

    if on_trial:
        lead = f"Идёт бесплатный пробный период — {settings.trial_days} дней."
    elif not active:
        lead = "Подписка закончилась, VPN на паузе."
    elif perpetual:
        lead = "Подписка бессрочная."
    else:
        lead = None

    note = None
    if not active:
        note = (
            "Всё сохранено — заново настраивать ничего не придётся. "
            + ("Жми «🔁 Продлить подписку»: устройства включатся сами."
               if can_pay else
               "Напиши в «🆘 Поддержка» — продлим.")
        )

    # Справка длинная, поэтому свёрнутая: развернёт тот, кому она нужна.
    help_parts = []
    if on_trial:
        help_parts.append(
            "🎁 <b>Что будет после пробного периода</b>\n"
            "VPN просто встанет на паузу — ничего настраивать заново не "
            "придётся, все конфиги сохранятся. Дальше — "
            # Состав назван прямо, поэтому и цена точная, без «от»: «от 120 ₽
            # за 1 устройство + 1 подключение» читалось бы как «бывает и
            # дороже за то же самое».
            f"{fmt_rub(monthly_price_kopeks(1, 1))}/мес за 1 устройство + "
            "1 резервное подключение, есть тарифы и дешевле."
            + (" Продлить можно уже сейчас: оплаченный срок прибавится к "
               "пробному, ни дня не сгорит." if can_pay else "")
        )
    if can_pay and not perpetual:
        # Текст нарочно не зависит от user.autopay: тумблер обновляет только
        # кнопки, и «включено/выключено» в тексте после нажатия начало бы врать.
        # Текущее состояние видно прямо на кнопке «♻️ Автопродление: ВКЛ/выкл».
        help_parts.append(
            "♻️ <b>Автопродление</b>\n"
            "Включено — когда срок закончится, бот сам продлит подписку с "
            "баланса на тот же срок, что ты покупал в прошлый раз, и VPN не "
            "прервётся. Не хватит на полный срок — продлит на меньший и "
            "напишет, сколько не хватило. Не хватит даже на месяц — ничего не "
            "спишется, бот подождёт пополнения. Выключено — VPN встанет на "
            "паузу, пока не продлишь вручную."
        )
        help_parts.append(
            "⚙️ <b>Смена тарифа</b>\n"
            "Менять число устройств и подключений можно в любой момент. "
            "Неиспользованные дни не сгорают: они пересчитываются в новый "
            "тариф. Дороже тариф — дней меньше, дешевле — больше."
        )

    text = ui.screen(
        ui.title("🎫", "Подписка"),
        lead=lead,
        facts=facts,
        note=note,
        help=ui.help_block("💡 Подробности", "\n\n".join(help_parts)) if help_parts else None,
    )

    # Смену тарифа предлагаем только тому, кому есть что менять: у триала дни
    # подарены, у бессрочной менять нечего, у истёкшей пересчитывать нечего.
    can_switch = can_pay and not perpetual and not user.is_trial and active

    await call.message.edit_text(
        text,
        reply_markup=subscription_kb(
            can_pay=can_pay and not perpetual,
            autopay=user.autopay if (can_pay and not perpetual) else None,
            can_switch=can_switch,
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:sub:"))
async def cb_dev_sub(call: CallbackQuery, session: AsyncSession) -> None:
    """Показывает персональную ссылку подписки конкретного устройства."""
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    token = await repo.get_or_create_device_sub_token(session, device.id)
    await session.commit()
    await s3_mirror.sync_device_subscription(session, device.id)
    sub_url, info_url, lan_sub_url, is_public = _build_sub_urls(token)
    await call.message.edit_text(
        _format_device_sub_text(device.label, sub_url, lan_sub_url, is_public),
        reply_markup=device_sub_kb(
            device.id,
            apk_url=s3_mirror.get_android_app_url(),
            info_url=info_url,
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:subrot:"))
async def cb_dev_sub_rotate(call: CallbackQuery, session: AsyncSession) -> None:
    """Смена персональной ссылки подписки только у выбранного устройства."""
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    old_token = device.sub_token
    new_token = await repo.rotate_device_sub_token(session, device.id)
    await session.commit()
    await s3_mirror.delete_subscription_token(old_token)
    await s3_mirror.sync_device_subscription(session, device.id)
    sub_url, info_url, lan_sub_url, is_public = _build_sub_urls(new_token)
    await call.message.edit_text(
        _format_device_sub_text(device.label, sub_url, lan_sub_url, is_public, rotated=True),
        reply_markup=device_sub_kb(
            device.id,
            apk_url=s3_mirror.get_android_app_url(),
            info_url=info_url,
        ),
    )
    await call.answer("✅ Ссылка устройства обновлена! Прежняя больше не действует.", show_alert=True)


@router.callback_query(F.data.startswith(f"{CB_DEVICE}:bypass:"))
async def cb_dev_bypass(call: CallbackQuery, session: AsyncSession) -> None:
    """Быстрое добавление резервного подключения к существующему устройству в 1 тап."""
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    if device.status != PeerStatus.ACTIVE or not _sub_active(user):
        await call.answer("Устройство не активно", show_alert=True)
        return
    if await repo.count_active_wdtt_for_user(session, user.id) >= user.sub_max_bypass:
        await call.message.edit_text(
            ui.screen(
                ui.title("⚡", "Все резервные подключения заняты"),
                lead=f"В тарифе доступно {user.sub_max_bypass}.",
                note="Добавь ещё одно в тарифе — неиспользованные дни не сгорят.",
            ),
            reply_markup=limit_reached_kb(f"{CB_DEVICE}:open:{device.id}"),
        )
        await call.answer()
        return
    await call.answer("Подключаю…")
    ok = await _auto_issue_bypass_for_device(session, user, device)
    if not ok:
        await call.message.edit_text(
            "⚠️ Не получилось создать резервное подключение — попробуй ещё раз чуть позже.",
            reply_markup=back_to_menu(),
        )
        return
    await session.commit()
    token = await repo.get_or_create_device_sub_token(session, device.id)
    await session.commit()
    await s3_mirror.sync_user_subscriptions(session, user.id)
    sub_url, info_url, lan_sub_url, is_public = _build_sub_urls(token)
    await call.message.edit_text(
        f"✅ <b>Резервное подключение добавлено к «{ui.safe(device.label)}»</b>\n\n"
        + _format_device_sub_text(device.label, sub_url, lan_sub_url, is_public),
        reply_markup=device_sub_kb(
            device.id,
            apk_url=s3_mirror.get_android_app_url(),
            info_url=info_url,
        ),
    )


async def _send_legacy_account_sub(call: CallbackQuery, session: AsyncSession, *, rotated: bool = False) -> None:
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    old_token = user.sub_token if rotated else None
    token = (
        await repo.rotate_sub_token(session, user.id)
        if rotated
        else await repo.get_or_create_sub_token(session, user.id)
    )
    await session.commit()
    if rotated and old_token:
        await s3_mirror.delete_subscription_token(old_token)
    await s3_mirror.sync_subscription_target(session, user, device=None, token=token)
    sub_url, info_url, lan_sub_url, is_public = _build_sub_urls(token)
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    head = (
        "🔄 <b>Общая ссылка подписки обновлена!</b>"
        if rotated
        else "🌐 <b>Общая ссылка подписки (все устройства)</b>"
    )
    text_lines = [head, "", f"<code>{sub_url}</code>"]
    if not is_public and lan_sub_url:
        text_lines.extend(["", "<b>Для подключения в домашней сети:</b>", f"<code>{lan_sub_url}</code>"])
    text_lines.extend([
        "",
        "💡 <i>В общей ссылке собраны конфиги сразу всех устройств аккаунта (режим совместимости).</i>",
        "Для одного устройства лучше брать его персональную ссылку в «📱 Устройства».",
    ])

    kb = InlineKeyboardBuilder()
    sizes: list[int] = []
    if is_public and info_url:
        kb.button(text="🌐 Открыть в браузере", url=info_url)
        sizes.append(1)
    kb.button(text="🔄 Сменить общую ссылку", callback_data=f"{CB_SUB}:rotate")
    sizes.append(1)
    kb.button(text="‹ Подписка", callback_data=f"{CB_SUB}:my")
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    sizes.append(2)
    kb.adjust(*sizes)

    await call.message.edit_text("\n".join(text_lines), reply_markup=kb.as_markup())
    if rotated:
        await call.answer("✅ Общая ссылка обновлена! Прежняя больше не действует.", show_alert=True)
    else:
        await call.answer()


@router.callback_query(F.data == f"{CB_SUB}:link")
async def cb_sub_link(call: CallbackQuery, session: AsyncSession) -> None:
    """Умная выдача подписки: по одному устройству сразу, при 2+ — выбор устройства."""
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    active_devs = await repo.list_devices_for_user(session, user.id, active_only=True)
    if not active_devs:
        from aiogram.utils.keyboard import InlineKeyboardBuilder

        kb = InlineKeyboardBuilder()
        if _sub_active(user) and user.sub_max_devices > 0:
            kb.button(text="➕ Добавить устройство", callback_data=f"{CB_DEVICE}:add", style="primary")
        kb.button(text="‹ Подписка", callback_data=f"{CB_SUB}:my")
        kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
        kb.adjust(1)
        await call.message.edit_text(
            "🔗 <b>Ссылки подписки</b>\n\n"
            "Сначала добавь устройство — у каждого устройства будет своя чистая ссылка "
            "подписки без перемешивания конфигов.",
            reply_markup=kb.as_markup(),
        )
        await call.answer()
        return

    if len(active_devs) == 1:
        dev = active_devs[0]
        token = await repo.get_or_create_device_sub_token(session, dev.id)
        await session.commit()
        await s3_mirror.sync_device_subscription(session, dev.id)
        sub_url, info_url, lan_sub_url, is_public = _build_sub_urls(token)
        await call.message.edit_text(
            _format_device_sub_text(dev.label, sub_url, lan_sub_url, is_public),
            reply_markup=device_sub_kb(
                dev.id,
                apk_url=s3_mirror.get_android_app_url(),
                info_url=info_url,
            ),
        )
        await call.answer()
        return

    rows = [(d.id, d.label) for d in active_devs]
    await call.message.edit_text(
        "🔗 <b>Персональные ссылки по устройствам</b>\n\n"
        "У каждого устройства своя ссылка — так настройки телефона и компьютера не "
        "смешиваются в одном приложении.\n\n"
        "Выбери устройство:",
        reply_markup=sub_devices_pick_kb(rows),
    )
    await call.answer()


@router.callback_query(F.data == f"{CB_SUB}:legacy")
async def cb_sub_legacy(call: CallbackQuery, session: AsyncSession) -> None:
    await _send_legacy_account_sub(call, session, rotated=False)


@router.callback_query(F.data == f"{CB_SUB}:rotate")
async def cb_sub_rotate(call: CallbackQuery, session: AsyncSession) -> None:
    await _send_legacy_account_sub(call, session, rotated=True)
