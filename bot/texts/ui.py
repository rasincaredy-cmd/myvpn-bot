"""Дизайн-система экранов бота (Блок «Облик», 20.08.2026).

Зачем модуль: до него каждый экран верстался как придётся — где буллеты, где
абзац курсивом на шестьдесят слов, где «Моя подписка», а где «Подписка».
Правила должны быть кодом, иначе через месяц бот расползается обратно.

Направление выбрано Владом: **строки-иконки**. Экран собирается из четырёх
частей, любая кроме заголовка необязательна:

    <заголовок>          🎫 <b>Подписка</b>
    <lead>               одна живая фраза о главном
    <факты>              📱 Устройства — <b>2 из 3</b>
    <note>               одна строка-подсказка
    <справка>            свёрнутая цитата, разворачивается тапом

Длинные объяснения уезжают в `help_block` — сворачиваемую цитату. Так справка
остаётся на месте (юзер её найдёт), но не занимает экран у того, кто её уже
читал.

В Telegram нет моноширинного текста в обычных сообщениях, поэтому колонок и
выравнивания по правому краю здесь нет и быть не может: ритм держится длиной
строк, жирностью значений и раскладкой кнопок.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import Any, Iterable

from aiogram.exceptions import TelegramBadRequest
from aiogram.utils.text_decorations import html_decoration as _html

# Больше пяти фактов — это уже простыня. Ограничение намеренно жёсткое: если
# новый экран в него не влезает, значит он делает два дела и его надо делить.
MAX_FACTS = 5

# Живой ID последнего главного/корневого экрана по chat_id: при повторном
# /start или /menu убираем устаревший экран, чтобы чат оставался чистым.
_ACTIVE_SCREENS: dict[int, int] = {}
_MAX_TRACKED_CHATS = 10_000
_PENDING_EDIT_MSG: ContextVar[tuple[Any, str | None] | None] = ContextVar(
    "pending_edit_msg", default=None
)


@contextlib.contextmanager
def in_place_target(msg: Any, *, header: str | None = None):
    """Передаёт сообщение-источник в помощник вроде ask_config_format без смены сигнатуры."""
    token = _PENDING_EDIT_MSG.set((msg, header))
    try:
        yield
    finally:
        _PENDING_EDIT_MSG.reset(token)


def pop_in_place_target() -> tuple[Any, str | None] | None:
    val = _PENDING_EDIT_MSG.get()
    if val is not None:
        _PENDING_EDIT_MSG.set(None)
    return val


def safe(value: object | None) -> str:
    """Чужой текст → безопасный для HTML-разметки.

    Обязателен для всего, что пришло не от нас: имя из профиля Telegram, метка
    устройства, название локации. Имя вида «<Вася>» без экранирования делает
    сообщение непарсимым, Telegram его не принимает — и человек не может
    запустить бота ни разу (найдено 20.08.2026).
    """
    if value is None:
        return ""
    return _html.quote(str(value))


def title(emoji: str, name: str) -> str:
    """Заголовок экрана: одна эмодзи + существительное жирным.

    Без «Мои»/«Моя»: раздел обязан называться одинаково в кнопке меню и в
    заголовке — человек ищет глазами то же слово, на которое нажал.
    """
    return f"{emoji} <b>{safe(name)}</b>"


def fact(emoji: str, name: str, value: object) -> str:
    """Строка-факт: `📱 Устройства — <b>2 из 3</b>`.

    Значение всегда жирное и всегда справа: глаз сканирует столбик значений,
    не перечитывая названия.
    """
    return f"{emoji} {name} — <b>{safe(value)}</b>"


def help_block(heading: str, body: str) -> str:
    """Свёрнутая справка. Разворачивается тапом, свёрнутая занимает одну строку.

    Тег отдаём aiogram (`<blockquote expandable>`), чтобы не держать разметку
    Telegram в двух местах.
    """
    return _html.expandable_blockquote(f"{heading}\n{body}")


def help_block_raw(body: str) -> str:
    """Свернуть готовый блок, у которого заголовок уже внутри текста.

    Нужен там, где справка живёт отдельной константой в `ru.py` (её удобно
    править вместе с остальными текстами раздела), а `help_block` требует
    заголовок и тело порознь.
    """
    return _html.expandable_blockquote(body)


def screen(
    head: str,
    *,
    lead: str | None = None,
    facts: Iterable[str] = (),
    note: str | None = None,
    help: str | None = None,
) -> str:
    """Собирает экран из частей, пропуская пустые.

    Пустая часть не оставляет дыры: блоки склеиваются через одну пустую строку
    ПОСЛЕ отбрасывания пустых, иначе экран без lead выглядел бы разреженнее
    экрана с ним.
    """
    rows = list(facts)
    if len(rows) > MAX_FACTS:
        raise ValueError(
            f"на экране {len(rows)} фактов, максимум {MAX_FACTS} — "
            "значит экран делает два дела и его надо делить"
        )
    blocks = [head, lead, "\n".join(rows) if rows else None, note, help]
    return "\n\n".join(b for b in blocks if b)


# --- Движок единого живого экрана (v2) ---------------------------------------

def _chat_id_of(obj: Any) -> int | None:
    chat = getattr(obj, "chat", None)
    return getattr(chat, "id", None)


def _is_media_message(msg: Any) -> bool:
    """True для фото/документа/видео/инвойса, которые Telegram не разрешает
    редактировать через edit_text."""
    return bool(
        getattr(msg, "photo", None)
        or getattr(msg, "document", None)
        or getattr(msg, "video", None)
        or getattr(msg, "invoice", None)
    )


def track_screen(chat_id: int | None, message_id: int | None) -> None:
    """Запоминает ID активного экрана для чата."""
    if chat_id is None or message_id is None:
        return
    if len(_ACTIVE_SCREENS) >= _MAX_TRACKED_CHATS and chat_id not in _ACTIVE_SCREENS:
        # Простая защита памяти от бесконечного роста
        _ACTIVE_SCREENS.pop(next(iter(_ACTIVE_SCREENS)))
    _ACTIVE_SCREENS[chat_id] = message_id


def get_tracked_screen(chat_id: int | None) -> int | None:
    if chat_id is None:
        return None
    return _ACTIVE_SCREENS.get(chat_id)


async def delete_message_safe(msg: Any) -> None:
    """Молча удаляет сообщение (безопасно на старых сообщениях и тестовых стабах)."""
    if msg is None or not hasattr(msg, "delete"):
        return
    with contextlib.suppress(Exception):
        await msg.delete()


async def delete_by_id_safe(bot_obj: Any, chat_id: int | None, message_id: int | None) -> None:
    if bot_obj is None or chat_id is None or message_id is None:
        return
    if not hasattr(bot_obj, "delete_message"):
        return
    with contextlib.suppress(Exception):
        await bot_obj.delete_message(chat_id, message_id)


async def send_live_screen(
    target: Any,
    text: str,
    *,
    reply_markup: Any = None,
    delete_previous: bool = True,
    delete_trigger: bool = False,
) -> Any:
    """Отправляет новый живой экран, убирая предыдущий корневой экран и (опц.) команду."""
    chat_id = _chat_id_of(target)
    bot_obj = getattr(target, "bot", None)
    if delete_previous and chat_id is not None and bot_obj is not None:
        prev_id = _ACTIVE_SCREENS.get(chat_id)
        if prev_id and prev_id != getattr(target, "message_id", None):
            await delete_by_id_safe(bot_obj, chat_id, prev_id)
    if delete_trigger:
        await delete_message_safe(target)
    sent = await target.answer(text, reply_markup=reply_markup)
    track_screen(chat_id, getattr(sent, "message_id", None))
    return sent


async def edit_or_replace(
    call: Any,
    text: str,
    *,
    reply_markup: Any = None,
) -> Any:
    """Редактирует текущий экран на месте; если это медиа/инвойс/устаревшее
    сообщение — удаляет его и присылает новый чистый экран."""
    msg = getattr(call, "message", None)
    if msg is None:
        return None
    chat_id = _chat_id_of(msg)
    if _is_media_message(msg) or not hasattr(msg, "edit_text"):
        await delete_message_safe(msg)
        sent = await msg.answer(text, reply_markup=reply_markup)
        track_screen(chat_id, getattr(sent, "message_id", None))
        return sent
    try:
        res = await msg.edit_text(text, reply_markup=reply_markup)
        track_screen(chat_id, getattr(msg, "message_id", None))
        return res
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return msg
        await delete_message_safe(msg)
        sent = await msg.answer(text, reply_markup=reply_markup)
        track_screen(chat_id, getattr(sent, "message_id", None))
        return sent


async def remember_prompt(state: Any, msg: Any) -> None:
    """Сохраняет ID сообщения-запроса в FSM, чтобы ответ юзера редактировал его на месте."""
    if state is None or msg is None:
        return
    msg_id = getattr(msg, "message_id", None)
    chat_id = _chat_id_of(msg)
    if msg_id is not None and chat_id is not None:
        await state.update_data(prompt_msg_id=msg_id, prompt_chat_id=chat_id)


async def reply_live_prompt(
    message: Any,
    state: Any,
    text: str,
    *,
    reply_markup: Any = None,
    clear_state: bool = True,
) -> Any:
    """Удаляет текстовый ввод пользователя и обновляет живое сообщение-подсказку."""
    data: dict[str, Any] = {}
    if state is not None:
        data = await state.get_data()
        if clear_state:
            await state.clear()
    prompt_msg_id = data.get("prompt_msg_id")
    prompt_chat_id = data.get("prompt_chat_id") or _chat_id_of(message)

    await delete_message_safe(message)

    bot_obj = getattr(message, "bot", None)
    if prompt_msg_id and prompt_chat_id and bot_obj is not None and hasattr(bot_obj, "edit_message_text"):
        try:
            res = await bot_obj.edit_message_text(
                chat_id=prompt_chat_id,
                message_id=prompt_msg_id,
                text=text,
                reply_markup=reply_markup,
            )
            track_screen(prompt_chat_id, prompt_msg_id)
            return res
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return None
            await delete_by_id_safe(bot_obj, prompt_chat_id, prompt_msg_id)
        except Exception:
            pass

    sent = await message.answer(text, reply_markup=reply_markup)
    new_id = getattr(sent, "message_id", None)
    track_screen(_chat_id_of(message), new_id)
    if not clear_state and state is not None and new_id is not None:
        await state.update_data(prompt_msg_id=new_id, prompt_chat_id=_chat_id_of(message))
    return sent


async def replace_prompt_with_action(
    source: Any,
    state: Any = None,
    *,
    delete_user_msg: bool = False,
) -> None:
    """Удаляет устаревшее сообщение-подсказку перед отправкой медиа или инвойса."""
    if hasattr(source, "message") and getattr(source, "message", None) is not None:
        await delete_message_safe(source.message)
        return
    if state is not None:
        data = await state.get_data()
        prompt_msg_id = data.get("prompt_msg_id")
        prompt_chat_id = data.get("prompt_chat_id") or _chat_id_of(source)
        await delete_by_id_safe(getattr(source, "bot", None), prompt_chat_id, prompt_msg_id)
    if delete_user_msg:
        await delete_message_safe(source)


async def update_tracked_screen(
    target: Any,
    text: str,
    *,
    reply_markup: Any = None,
) -> Any:
    """Обновляет последний tracked-экран (например, статус «Создаю...» → «Готово»)."""
    chat_id = _chat_id_of(target)
    bot_obj = getattr(target, "bot", None)
    msg_id = get_tracked_screen(chat_id)
    if msg_id and chat_id is not None and bot_obj is not None and hasattr(bot_obj, "edit_message_text"):
        try:
            return await bot_obj.edit_message_text(
                chat_id=chat_id,
                message_id=msg_id,
                text=text,
                reply_markup=reply_markup,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return None
        except Exception:
            pass
    sent = await target.answer(text, reply_markup=reply_markup)
    track_screen(chat_id, getattr(sent, "message_id", None))
    return sent
