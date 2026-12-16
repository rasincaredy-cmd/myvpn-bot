"""Обход белых списков (wdtt) — self-service под устройство (Блок 9).

Юзер сам создаёт доступ обхода: выбирает сервер и устройство, к которому доступ
привязывается. Срок доступа = сроку подписки. Отдельный раздел меню «🛡 Обход БС».
Админ только включает/выключает доступность обхода на сервере (тумблер на карточке
сервера) — выдачу делают юзеры.
"""
from __future__ import annotations

from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.texts import ui
from bot.db import repo
from bot.db.models import AuditAction, PeerStatus
from bot.filters.admin import AdminFilter
from bot.keyboards.inline import (
    CB_WDTT,
    back_to_bypasses_kb,
    back_to_menu,
    cancel_only,
    limit_reached_kb,
    pick_location_kb,
    server_card,
    wdtt_created_kb,
    wdtt_link_kb,
    wdtt_platform_kb,
    wdtt_pick_device_kb,
    wdtt_unbind_result_kb,
    wdtt_user_card_kb,
    wdtt_user_list_kb,
)
from bot.services import bypass_issue, s3_mirror, wdtt as wdtt_svc
from bot.services.crypto import decrypt
from bot.services.ssh import SSHClient, SSHError
from bot.states.install import WdttStates
from bot.texts import t, ui
from bot.utils.timefmt import as_utc, fmt_msk

router = Router(name="wdtt")

_WDTT_PER_PAGE = 8

# platform → (подпись, название приложения, URL установки / инструкция).
_PLATFORMS = {
    # 21.08.2026: с мёртвого WDTT перешли на qWDTT. Прежнее приложение
    # архивировано автором («разработка и поддержка прекращены»), а qWDTT —
    # его развитие и обновляется до сих пор. Наши ссылки оно понимает: в
    # исходниках приложения старый формат `wdtt://` разбирается отдельной
    # веткой («legacy original WDTT scheme»), и кадр на проводе тот же —
    # 12-байтный RTP-заголовок и chacha20poly1305 с тем же nonce.
    "android": (
        "Android", "Moschata VPN",
        "https://github.com/rasincaredy-cmd/moschata-vpn-android/releases/latest",
    ),
    "ios": (
        "iOS", "VK Turn Proxy (iOS)",
        (
            "Установка через TestFlight:\n"
            "1. Скачай <a href=\"https://apps.apple.com/rs/app/testflight/id899247664\">TestFlight</a> из App Store.\n"
            "2. Открой <a href=\"https://testflight.apple.com/join/ANm6cmDv\">ссылку-приглашение</a> и установи <b>VK Turn Proxy</b>."
        ),
    ),
    "pc": (
        "ПК", "PWDTT (Windows/Linux/macOS)",
        "https://github.com/luminescq/PWDTT/releases",
    ),
}


# Платформы, для которых мы знаем ТОЧНЫЙ путь импорта ссылки в приложении.
# Для остальных формулировка общая: отправить человека искать кнопку, которой
# у него нет, — тот же тупик, что и промолчать.
_KNOWN_IMPORT_PLATFORMS = {"android"}


def _import_step(platform: str | None) -> str:
    """Третий шаг инструкции: куда вставлять ссылку."""
    return (
        t.wdtt_import_android if platform in _KNOWN_IMPORT_PLATFORMS
        else t.wdtt_import_generic
    )


def _import_hint(platform: str | None) -> str:
    """Короткое напоминание тому, кто вернулся за ссылкой."""
    return (
        t.wdtt_import_hint_android if platform in _KNOWN_IMPORT_PLATFORMS else ""
    )


def _app_block(platform: str) -> str:
    """Строка «где взять приложение» для t.wdtt_created."""
    if platform == "android":
        return s3_mirror.get_android_app_url()
    url = _PLATFORMS.get(platform, ("", "", None))[2]
    if url:
        return url
    return (
        "<i>Ссылку на приложение пришлём в поддержке — жми «🆘 Поддержка» "
        "в меню, ответим быстро.</i>"
    )


_link_for = bypass_issue.link_for


def _sub_active(user) -> bool:
    return user.sub_expires_at is None or as_utc(user.sub_expires_at) > datetime.now(timezone.utc)


# Помощники выдачи живут в services/bypass_issue: с 22.08.2026 их зовёт ещё и
# мини-приложение, а ёмкость сервера и срок доступа обязаны считаться одинаково
# на всех путях выдачи.
_wdtt_location_groups = bypass_issue.location_groups
_least_loaded = bypass_issue.least_loaded
_sub_days_left = bypass_issue.sub_days_left


def _mark(status: PeerStatus) -> str:
    return "✅" if status == PeerStatus.ACTIVE else "🚫"


# ======================= Список доступов юзера ==============================

@router.callback_query(F.data.regexp(rf"^{CB_WDTT}:my(:\d+)?$"))
async def cb_wdtt_my(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    await state.clear()
    parts = call.data.split(":")
    page = int(parts[2]) if len(parts) > 2 else 0
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    # Показываем и отозванные (🚫): с Блока «Ревайв» они ждут продления подписки
    # и оживут сами — пусть юзер видит, что доступ не пропал. Лимит считаем
    # только по активным.
    accesses = await repo.list_wdtt_for_user(session, user.id)
    accesses.sort(key=lambda a: (a.status != PeerStatus.ACTIVE, a.id))
    active_total = sum(1 for a in accesses if a.status == PeerStatus.ACTIVE)
    total = len(accesses)
    start = page * _WDTT_PER_PAGE
    page_items = accesses[start:start + _WDTT_PER_PAGE]
    labels = await repo.server_labels_map(session)
    rows = []
    for a in page_items:
        plat = _PLATFORMS.get(a.platform, ("", ""))[0] if a.platform else ""
        label = f"{a.label} · {plat}" if plat else a.label
        mark = _mark(a.status) if a.status != PeerStatus.ACTIVE else "⚡"
        rows.append((a.id, mark, label, labels.get(a.server_id, "?")))

    # Лимит доступов юзер видит в шапке — как у устройств.
    can_create = _sub_active(user) and active_total < user.sub_max_bypass
    text = t.wdtt_intro.format(used=active_total, limit=user.sub_max_bypass)
    if not _sub_active(user):
        text += (
            "\n<i>Подписка закончилась — добавить резервное подключение пока "
            "нельзя. Доступы сохраняются 30 дней и оживут при продлении сами.</i>"
        )
    elif user.sub_max_bypass == 0 and not accesses:
        text += (
            "\nВ твоём тарифе сейчас нет резервных подключений — добавь их "
            "кнопкой ниже. Неиспользованные дни не сгорят."
        )
    elif not accesses:
        text += "\nПока пусто. Жми «➕ Добавить»."

    # Справка идёт последней и свёрнутой: статусная строка выше должна
    # оставаться на виду, а «как это работает» нужно ровно один раз.
    text += "\n\n" + ui.help_block_raw(t.wdtt_intro_help)

    await ui.edit_or_replace(
        call,
        text,
        reply_markup=wdtt_user_list_kb(
            rows, can_create=can_create, page=page,
            has_prev=page > 0, has_next=start + _WDTT_PER_PAGE < total,
            offer_tariff=user.sub_max_bypass == 0 and _sub_active(user),
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_WDTT}:myopen:"))
async def cb_wdtt_my_open(call: CallbackQuery, session: AsyncSession) -> None:
    access = await repo.get_wdtt_access(session, int(call.data.rsplit(":", 1)[-1]))
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if access is None or user is None or access.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    labels = await repo.server_labels_map(session)
    plat = _PLATFORMS.get(access.platform, ("—", ""))[0] if access.platform else "—"
    from bot.services import amnezia
    facts = [
        ui.fact("📱", "Платформа", plat),
        ui.fact("🌍", "Локация", labels.get(access.server_id, "—")),
        ui.fact("⚡", "Статус", t.STATUS_RU.get(access.status, access.status)),
        ui.fact("📊", "Трафик", amnezia.fmt_bytes(access.traffic_used_bytes)),
    ]
    if access.expires_at:
        facts.append(ui.fact("⏱", "Действует до", fmt_msk(access.expires_at, with_time=False)))
    note = None
    if access.status != PeerStatus.ACTIVE:
        note = (
            "⏸ Отключён до продления подписки. Прежняя ссылка оживёт "
            "при продлении сама — удалять доступ не нужно."
        )
    text = ui.screen(
        ui.title("⚡", access.label),
        facts=facts,
        note=note,
    )
    await ui.edit_or_replace(
        call,
        text,
        reply_markup=wdtt_user_card_kb(
            access.id, can_get=access.status == PeerStatus.ACTIVE, show_unbind=True
        ),
    )
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_WDTT}:mylink:"))
async def cb_wdtt_my_link(call: CallbackQuery, session: AsyncSession) -> None:
    access = await repo.get_wdtt_access(session, int(call.data.rsplit(":", 1)[-1]))
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if access is None or user is None or access.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    if access.status != PeerStatus.ACTIVE:
        await call.answer("Доступ отозван", show_alert=True)
        return
    # Имя приложения — по платформе доступа; для старых доступов без платформы
    # остаётся общее перечисление.
    app = _PLATFORMS.get(access.platform, ("", "", None))[1] if access.platform else ""
    app_line = (
        f"Импортируй её в приложение резервного подключения — <b>{app}</b>." if app
        else "Импортируй её в приложение резервного подключения (Moschata VPN — Android, VK Turn Proxy — iOS, PWDTT — ПК)."
    )
    link = await _link_for(session, access)
    apk_url = s3_mirror.get_android_app_url() if access.platform == "android" else None
    await ui.edit_or_replace(
        call,
        t.wdtt_link.format(
            link=link, app_line=app_line,
            import_hint=_import_hint(access.platform),
        ),
        reply_markup=wdtt_link_kb(access.id, link=link, apk_url=apk_url),
    )
    await call.answer()


async def _unbind_access(
    session: AsyncSession,
    access,
    *,
    actor_tg_id: int | None,
    actor_is_admin: bool = False,
) -> bool | None:
    """Снимает на сервере обхода привязку доступа к устройству.

    Сервер запоминает первое устройство, подключившееся по ссылке, и остальным
    отвечает отказом — приложение переводит этот отказ как «неверный пароль».
    Пока привязку не снять, человек со новым телефоном (или с другим клиентом
    вместо WDTT) уверен, что ссылка битая, и уходит молча.

    True — привязка была и снята, False — доступ и так был свободен, None —
    сервер не ответил. Одна точка на юзера и на поддержку: путей два, а
    поведение и запись в журнале обязаны быть одни."""
    server = await repo.get_server(session, access.server_id)
    if server is None:
        return None
    try:
        async with SSHClient(repo.creds_from_server(server)) as ssh:
            was_bound = await wdtt_svc.unbind_device(
                ssh, password=decrypt(access.password_enc),
                binary=settings.wdtt_binary_path,
            )
    except SSHError as exc:
        logger.warning("Wdtt unbind {} ssh err: {}", access.id, exc)
        return None
    await repo.log_action(
        session, AuditAction.WDTT_UNBOUND,
        actor_tg_id=actor_tg_id,
        actor_is_admin=actor_is_admin,
        target_user_id=access.user_id,
        target_type="wdtt",
        target_id=access.id,
        # Отдельная формулировка на «привязки не было»: по журналу должно быть
        # видно, чинили реальную проблему или человек нажал наугад.
        details=(
            f"Обход БС «{access.label}» отвязан от устройства" if was_bound  # wording: ok — аудит-лог админа
            else f"Обход БС «{access.label}»: привязки к устройству не было"  # wording: ok — аудит-лог админа
        ),
    )
    return was_bound


def _unbind_result_text(was_bound: bool | None) -> str:
    if was_bound is None:
        return t.wdtt_unbind_failed
    return t.wdtt_unbound if was_bound else t.wdtt_unbound_already


@router.callback_query(F.data.startswith(f"{CB_WDTT}:myunbind:"))
async def cb_wdtt_my_unbind(call: CallbackQuery, session: AsyncSession) -> None:
    """«Подключаюсь с другого устройства» — юзер сам освобождает своё
    подключение. Без лимита: решение осознанное — привязка перестаёт работать
    как защита от передачи ссылки друзьям, зато человек не отваливается из-за
    чужого сообщения об ошибке в приложении."""
    access = await repo.get_wdtt_access(session, int(call.data.rsplit(":", 1)[-1]))
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if access is None or user is None or access.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    if access.status != PeerStatus.ACTIVE:
        await call.answer("Доступ отозван", show_alert=True)
        return
    await call.answer("Отвязываю…")
    was_bound = await _unbind_access(session, access, actor_tg_id=user.tg_id)
    await session.commit()
    await ui.edit_or_replace(
        call,
        _unbind_result_text(was_bound),
        reply_markup=wdtt_unbind_result_kb(access.id),
    )


@router.callback_query(F.data.startswith(f"{CB_WDTT}:myrevoke:"))
async def cb_wdtt_my_revoke(call: CallbackQuery, session: AsyncSession) -> None:
    access = await repo.get_wdtt_access(session, int(call.data.rsplit(":", 1)[-1]))
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if access is None or user is None or access.user_id != user.id:
        await call.answer("Не найдено", show_alert=True)
        return
    from bot.services import teardown
    await teardown.revoke_bypass(
        session, access,
        actor_tg_id=user.tg_id,
        details=f"Обход БС «{access.label}» удалён юзером",  # wording: ok — аудит-лог админа
    )
    await session.commit()
    # Удаление необратимо (ревайв невозможен) — фиксируем в лог.
    logger.info("User {} deleted wdtt access {} ({})", user.id, access.id, access.label)
    # Возврат в список обходов, а не в меню (Блок «Мелочи 2»).
    await call.message.edit_text(
        t.wdtt_revoked.format(label=access.label), reply_markup=back_to_bypasses_kb()
    )
    await call.answer()


# ======================= Создание доступа (FSM) =============================

_standalone_label = bypass_issue.standalone_label


async def _ask_platform(call: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(WdttStates.platform)
    await call.message.edit_text(t.wdtt_ask_platform, reply_markup=wdtt_platform_kb())
    await call.answer()


async def _ask_device(call: CallbackQuery, state: FSMContext, session: AsyncSession, user) -> None:
    """Шаг «к какому устройству привязать» — если привязывать не к чему, шага нет.

    Устройство для обхода — метка, а не владелец (решение Влада 4.08): тариф
    продаёт устройства и резервные подключения отдельными позициями, и «0
    устройств + 1 подключение» — покупаемый тариф.
    """
    devices = await repo.list_devices_for_user(session, user.id, active_only=True)
    if not devices:
        await state.update_data(device_id=None)
        await _ask_platform(call, state)
        return
    await state.set_state(WdttStates.pick_device)
    await call.message.edit_text(
        t.wdtt_pick_device,
        reply_markup=wdtt_pick_device_kb([(d.id, d.label) for d in devices]),
    )
    await call.answer()


@router.callback_query(F.data == f"{CB_WDTT}:new")
async def cb_wdtt_new(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    # Отмена в этом потоке → назад к списку обхода (не в меню/карточку сервера).
    await state.update_data(cancel_to="wdtt")
    if not _sub_active(user):
        await call.answer("Подписка истекла.", show_alert=True)
        return
    if not settings.wdtt_vk_hashes:
        await call.answer(t.wdtt_disabled, show_alert=True)
        return
    used = await repo.count_active_wdtt_for_user(session, user.id)
    if used >= user.sub_max_bypass:
        # Экран с выходом, а не всплывашка (Блок «Тариф») — как и на устройствах.
        if user.sub_max_bypass == 0:
            lead = "В твоём тарифе нет резервных подключений."
        else:
            lead = (
                f"Все резервные подключения тарифа заняты: "
                f"{used} из {user.sub_max_bypass}."
            )
        await call.message.edit_text(
            ui.screen(
                ui.title("⚡", "Нужно ещё подключение"),
                lead=lead,
                note=(
                    "Добавь их в тариф — неиспользованные дни не сгорят, они "
                    "пересчитаются под новый тариф."
                ),
            ),
            reply_markup=limit_reached_kb(f"{CB_WDTT}:my"),
        )
        await call.answer()
        return
    groups, load, any_wdtt = await _wdtt_location_groups(session, user)
    if not any_wdtt:
        await call.answer(
            "Резервное подключение пока недоступно ни в одной локации — попробуй позже.",
            show_alert=True,
        )
        return
    if not groups:
        await call.answer(
            "Свободные места закончились — попробуй чуть позже.", show_alert=True
        )
        return
    if len(groups) == 1:
        (group,) = groups.values()
        await state.update_data(server_id=_least_loaded(group, load).id)
        await _ask_device(call, state, session, user)
        return
    keys = list(groups)
    # Сервер без локации попал бы в кнопки как «#id» — показываем его имя.
    names = [k if not k.startswith("#") else groups[k][0].name for k in keys]
    await state.update_data(wdtt_loc_keys=keys)
    await state.set_state(WdttStates.pick_server)
    await call.message.edit_text(
        t.wdtt_pick_server, reply_markup=pick_location_kb(names, f"{CB_WDTT}:loc")
    )
    await call.answer()


@router.callback_query(WdttStates.pick_server, F.data.startswith(f"{CB_WDTT}:loc:"))
async def cb_wdtt_pick_location(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    data = await state.get_data()
    keys = data.get("wdtt_loc_keys") or []
    idx = int(call.data.rsplit(":", 1)[-1])
    if idx >= len(keys):
        await call.answer("Список устарел, начни заново.", show_alert=True)
        return
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    # Свежая выборка: пока юзер думал, ёмкость локации могла закончиться.
    groups, load, _ = await _wdtt_location_groups(session, user)
    group = groups.get(keys[idx])
    if not group:
        await call.answer("В этой локации не осталось свободных мест — выбери другую.", show_alert=True)
        return
    await state.update_data(server_id=_least_loaded(group, load).id)
    await _ask_device(call, state, session, user)


@router.callback_query(WdttStates.pick_device, F.data.startswith(f"{CB_WDTT}:dev:"))
async def cb_wdtt_pick_device(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    device_id = int(call.data.rsplit(":", 1)[-1])
    device = await repo.get_device(session, device_id)
    user = await repo.get_user_by_tg_id(session, call.from_user.id)
    if device is None or user is None or device.user_id != user.id or device.status != PeerStatus.ACTIVE:
        await call.answer("Устройство недоступно", show_alert=True)
        return
    await state.update_data(device_id=device_id)
    await _ask_platform(call, state)


@router.callback_query(WdttStates.platform, F.data.startswith(f"{CB_WDTT}:plat:"))
async def cb_wdtt_platform(call: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    platform = call.data.rsplit(":", 1)[-1]
    if platform not in _PLATFORMS:
        await call.answer("Неизвестная платформа", show_alert=True)
        return
    data = await state.get_data()
    await state.clear()
    user = await repo.get_or_create_user(
        session,
        tg_id=call.from_user.id,
        username=call.from_user.username,
        full_name=call.from_user.full_name,
    )
    server = await repo.get_server(session, data["server_id"])
    # device_id пуст, когда устройств у юзера нет вовсе, — шага выбора не было.
    device_id = data.get("device_id")
    device = await repo.get_device(session, device_id) if device_id is not None else None
    if server is None or not server.wdtt_enabled or (device_id is not None and device is None):
        await call.message.edit_text("Сервер или устройство недоступны.", reply_markup=back_to_menu())
        await call.answer()
        return
    await call.message.edit_text(t.wdtt_creating)
    try:
        access, link = await bypass_issue.issue(
            session, user,
            server=server, device=device, platform=platform,
        )
    except bypass_issue.NoCapacity:
        await call.message.edit_text(
            "Свободные места только что закончились — "
            "попробуй ещё раз чуть позже.",
            reply_markup=back_to_menu(),
        )
        await call.answer()
        return
    except SSHError as exc:
        # Сырой exc юзеру не показываем — техножаргон на английском пугает.
        logger.warning("wdtt create failed: {}", exc)
        await call.message.edit_text(
            "😔 Не получилось создать резервное подключение — на сервере "
            "какая-то заминка.\n"
            "Попробуй ещё раз через пару минут. Если не поможет — жми "
            "«🆘 Поддержка» в меню, разберёмся.",
            reply_markup=back_to_menu(),
        )
        await call.answer()
        return
    except Exception:
        logger.exception("Unexpected wdtt create error")
        await call.message.edit_text(t.error_generic, reply_markup=back_to_menu())
        await call.answer()
        return
    label = access.label
    await session.commit()
    from bot.services import s3_mirror
    await s3_mirror.sync_user_subscriptions(session, user.id)

    labels = await repo.server_labels_map(session)
    app_name = _PLATFORMS[platform][1]
    apk_url = s3_mirror.get_android_app_url() if platform == "android" else None
    msg_text = t.wdtt_created.format(
        label=ui.safe(label), server=ui.safe(labels.get(server.id, server.name)),
        app=app_name, app_block=_app_block(platform), link=link,
        import_step=_import_step(platform),
    )
    await ui.edit_or_replace(
        call,
        msg_text,
        reply_markup=wdtt_created_kb(access.id, link=link, apk_url=apk_url),
    )
    await call.answer("Готово")


# ============================ Админ: тумблер ================================

router_admin = Router(name="wdtt_admin")
router_admin.message.filter(AdminFilter())
router_admin.callback_query.filter(AdminFilter())


@router_admin.callback_query(F.data.startswith(f"{CB_WDTT}:toggle:"))
async def cb_wdtt_toggle(call: CallbackQuery, session: AsyncSession) -> None:
    server_id = int(call.data.rsplit(":", 1)[-1])
    server = await repo.get_server(session, server_id)
    if server is None:
        await call.answer("Не найдено", show_alert=True)
        return
    server.wdtt_enabled = not server.wdtt_enabled
    await session.commit()
    note = ""
    if server.wdtt_enabled and not settings.wdtt_vk_hashes:
        note = " (не задан WDTT_VK_HASHES — выдача работать не будет)"
    await call.message.edit_reply_markup(
        reply_markup=server_card(server_id, server.wdtt_enabled, server.is_private)
    )
    await call.answer(
        # Админская карточка сервера — формулировки остаются (часть 3 дизайна).
        ("Обход БС включён" if server.wdtt_enabled else "Обход БС выключен") + note,  # wording: ok
        show_alert=bool(note),
    )


router.include_router(router_admin)
