#!/opt/myvpn-bot/.venv/bin/python
"""Рассылка пользователям о возвращении анонимного обхода БС и Moschata VPN v1.8.2."""
from __future__ import annotations

import argparse
import asyncio
import sqlite3

DB_PATH = "/opt/myvpn-bot/data/vpn_bot.sqlite3"
ENV_PATH = "/opt/myvpn-bot/.env"

MESSAGE_HTML = (
    "🦫 <b>Резервное подключение снова работает без входа в VK!</b>\n\n"
    "Мы обновили сервер и приложение <b>Moschata VPN (v1.8.2)</b> — теперь при "
    "Белых Списках и жёстких ограничениях мобильного интернета обход снова "
    "работает <b>полностью анонимно</b>, без входа в аккаунт ВКонтакте.\n\n"
    "✨ <b>Почему удобно пользоваться Moschata VPN:</b>\n"
    "• <b>Всё в одном приложении:</b> и быстрый <b>Обычный VPN</b>, и "
    "<b>Резервное подключение</b> — переключение в 1 тап на главном экране.\n"
    "• <b>Проверка сети на БС:</b> встроенный тест сразу показывает, "
    "режет ли оператор интернет прямо сейчас.\n"
    "• <b>Автоподбор под оператора:</b> если связь тупит, приложение само "
    "переберёт режимы и выберет самый быстрый вариант.\n"
    "• <b>Не боится блокировок сервера:</b> ваша ссылка подписки хранится в "
    "<b>Yandex Облаке</b> — если адрес сервера поменяется, достаточно "
    "обновить подписку, или приложение <b>подтянет новый адрес само автоматически</b>.\n"
    "• <b>Комфорт каждый день:</b> кнопка в шторке Android, исключения для "
    "банков и приложений РФ, а также автообновление самой программы.\n\n"
    "📌 <b>Что сделать сейчас:</b>\n"
    "Откройте <b>Moschata VPN</b> на телефоне — оно само предложит обновиться "
    "до <b>v1.8.2</b>. Если приложения ещё нет, скачайте по кнопке ниже "
    "(ссылка открывается даже при Белом Списке) и вставьте подписку из бота."
)


def load_bot_token() -> str:
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("BOT_TOKEN not found")


def get_recipients() -> list[tuple[int, str | None, str | None]]:
    con = sqlite3.connect(DB_PATH)
    rows = con.execute("""
        SELECT DISTINCT u.tg_id, u.username, u.full_name
        FROM users u
        JOIN devices d ON d.user_id = u.id
        LEFT JOIN peers p ON p.device_id = d.id AND p.status = 'active'
        LEFT JOIN wdtt_accesses w ON w.device_id = d.id AND w.status = 'active'
        WHERE (p.id IS NOT NULL OR w.id IS NOT NULL)
          AND u.is_blocked = 0
        ORDER BY u.id
    """).fetchall()
    con.close()
    return rows


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--send", action="store_true", help="Отправить рассылку реальным пользователям")
    args = parser.parse_args()

    recipients = get_recipients()
    print(f"Recipients count: {len(recipients)}")
    for tg_id, username, full_name in recipients:
        print(f" - {tg_id} (@{username or '-'}, {full_name or '-'})")

    if not args.send:
        print("DRY RUN ONLY (pass --send to actually broadcast)")
        return

    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    bot = Bot(token=load_bot_token())
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📲 Скачать Moschata VPN", url="https://storage.yandexcloud.net/moschata/app/index.html")],
        [InlineKeyboardButton(text="📱 Мои устройства", callback_data="dev:list")],
        [InlineKeyboardButton(text="🔗 Ссылка подписки", callback_data="sub:link")],
    ])

    ok, fail = 0, 0
    for tg_id, username, full_name in recipients:
        try:
            await bot.send_message(chat_id=tg_id, text=MESSAGE_HTML, parse_mode="HTML", reply_markup=kb)
            ok += 1
            print(f"OK {tg_id} (@{username or '-'})")
            await asyncio.sleep(0.1)
        except TelegramAPIError as exc:
            fail += 1
            print(f"FAIL {tg_id}: {exc}")
    await bot.session.close()
    print(f"DONE: {ok}/{len(recipients)} sent, {fail} failed")


if __name__ == "__main__":
    asyncio.run(main())
