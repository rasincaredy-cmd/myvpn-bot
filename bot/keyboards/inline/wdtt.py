"""Резервное подключение (wdtt): выбор платформы, список и карточка."""
from __future__ import annotations

from aiogram.types import CopyTextButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.keyboards.inline.prefixes import CB_BAL, CB_CANCEL, CB_MENU, CB_WDTT


def wdtt_platform_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🤖 Android", callback_data=f"{CB_WDTT}:plat:android")
    kb.button(text="🍏 iOS", callback_data=f"{CB_WDTT}:plat:ios")
    kb.button(text="💻 ПК", callback_data=f"{CB_WDTT}:plat:pc")
    kb.button(text="✖️ Отмена", callback_data=CB_CANCEL)
    kb.adjust(3, 1)
    return kb.as_markup()


def wdtt_user_list_kb(
    rows: list[tuple[int, str, str, str]],  # (access_id, mark, label, server_name)
    can_create: bool = True,
    page: int = 0,
    has_prev: bool = False,
    has_next: bool = False,
    offer_tariff: bool = False,  # в тарифе ноль подключений — предложить добавить
) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for access_id, mark, label, server_name in rows:
        kb.button(
            text=f"{mark} {label} @ {server_name}",
            callback_data=f"{CB_WDTT}:myopen:{access_id}",
        )
    if can_create:
        kb.button(text="➕ Добавить", callback_data=f"{CB_WDTT}:new")
    elif offer_tariff:
        # Текст говорил «добавь в подписке», а кнопки не было: человека
        # отправляли искать раздел руками (Блок «Тариф»).
        kb.button(text="⚙️ Сменить тариф", callback_data=f"{CB_BAL}:extend",
                  style="primary")
    if has_prev:
        kb.button(text="← Назад",  callback_data=f"{CB_WDTT}:my:{page - 1}")
    if has_next:
        kb.button(text="Вперёд →", callback_data=f"{CB_WDTT}:my:{page + 1}")
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    kb.adjust(1)
    return kb.as_markup()


def wdtt_user_card_kb(access_id: int, can_get: bool, show_unbind: bool = True) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    sizes: list[int] = []
    if can_get:
        kb.button(text="🔗 Получить ссылку", callback_data=f"{CB_WDTT}:mylink:{access_id}", style="primary")
        sizes.append(1)
        if show_unbind:
            kb.button(text="📱 Сменить устройство", callback_data=f"{CB_WDTT}:myunbind:{access_id}")
            sizes.append(1)
        kb.button(text="🗑 Удалить", callback_data=f"{CB_WDTT}:myrevoke:{access_id}",
                  style="danger")
        sizes.append(1)
    kb.button(text="‹ Подключения", callback_data=f"{CB_WDTT}:my")
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    sizes.append(2)
    kb.adjust(*sizes)
    return kb.as_markup()


def wdtt_link_kb(
    access_id: int,
    *,
    link: str | None = None,
    apk_url: str | None = None,
) -> InlineKeyboardMarkup:
    """Карточка ссылки резервного подключения — с кнопкой копирования и возвратом."""
    kb = InlineKeyboardBuilder()
    sizes: list[int] = []
    if link and len(link) <= 256:
        kb.button(
            text="📋 Скопировать ссылку",
            copy_text=CopyTextButton(text=link),
            style="primary",
        )
        sizes.append(1)
    if apk_url:
        kb.button(text="📲 Скачать Moschata VPN", url=apk_url)
        sizes.append(1)
    kb.button(text="‹ Подключение", callback_data=f"{CB_WDTT}:myopen:{access_id}")
    kb.button(text="‹ Подключения", callback_data=f"{CB_WDTT}:my")
    sizes.append(2)
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    sizes.append(1)
    kb.adjust(*sizes)
    return kb.as_markup()


def wdtt_unbind_result_kb(access_id: int) -> InlineKeyboardMarkup:
    """Возврат после отвязки резервного подключения."""
    kb = InlineKeyboardBuilder()
    kb.button(text="‹ Подключение", callback_data=f"{CB_WDTT}:myopen:{access_id}")
    kb.button(text="‹ Подключения", callback_data=f"{CB_WDTT}:my")
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    kb.adjust(2, 1)
    return kb.as_markup()


def wdtt_created_kb(
    access_id: int,
    *,
    link: str | None = None,
    apk_url: str | None = None,
) -> InlineKeyboardMarkup:
    """После создания резервного подключения: копирование, приложение, возврат."""
    kb = InlineKeyboardBuilder()
    sizes: list[int] = []
    if link and len(link) <= 256:
        kb.button(
            text="📋 Скопировать ссылку",
            copy_text=CopyTextButton(text=link),
            style="primary",
        )
        sizes.append(1)
    if apk_url:
        kb.button(text="📲 Скачать Moschata VPN", url=apk_url)
        sizes.append(1)
    kb.button(text="‹ Подключения", callback_data=f"{CB_WDTT}:my")
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    sizes.append(2)
    kb.adjust(*sizes)
    return kb.as_markup()


def wdtt_pick_device_kb(devices: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """devices: (device_id, label). Выбор устройства, под которое создаётся обход."""
    kb = InlineKeyboardBuilder()
    for device_id, label in devices:
        kb.button(text=f"📱 {label}", callback_data=f"{CB_WDTT}:dev:{device_id}")
    kb.button(text="✖️ Отмена", callback_data=CB_CANCEL)
    kb.adjust(1)
    return kb.as_markup()


def back_to_bypasses_kb() -> InlineKeyboardMarkup:
    """Возврат после удаления своего резервного подключения — в список доступов,
    а не в меню (Блок «Мелочи 2»). То же, что back_to_devices_kb у устройств."""
    kb = InlineKeyboardBuilder()
    kb.button(text="‹ Подключения", callback_data=f"{CB_WDTT}:my")
    kb.button(text="‹ Меню", callback_data=f"{CB_MENU}:open")
    kb.adjust(1)
    return kb.as_markup()
