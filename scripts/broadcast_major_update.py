#!/opt/myvpn-bot/.venv/bin/python
"""Финальная рассылка пользователям о крупном обновлении: Moschata VPN, подписки в РФ и AWG 2.0 (UDP 443)."""
from __future__ import annotations

import argparse
import asyncio
import sqlite3

DB_PATH = "/opt/myvpn-bot/data/vpn_bot.sqlite3"
ENV_PATH = "/opt/myvpn-bot/.env"

MESSAGE_HTML = (
    "🦫 <b>Большое обновление Moschata VPN!</b>\n\n"
    "Мы прокачали сервис сразу по трём важным направлениям:\n\n"
    "1️⃣ <b>Выпустили своё Android-приложение — Moschata VPN</b>\n"
    "• <b>Обычный VPN</b> и <b>Резервное подключение</b> (на случай, если обычный не работает — например, при блокировке IP или Белых Списках) теперь в одном приложении: переключение в 1 тап.\n"
    "• <b>Встроенный тест Белого Списка</b> — показывает, ограничивает ли оператор сеть прямо сейчас.\n"
    "• <b>Удобство каждый день:</b> кнопка в шторке Android, исключения для банков и приложений РФ (VPN работает только там, где надо) и автообновление.\n\n"
    "2️⃣ <b>Подписки больше не зависят от блокировок IP</b>\n"
    "• Персональные ссылки подписок перенесены в <b>Yandex Облако</b> — они открываются даже при Белом Списке, "
    "а у каждого устройства теперь своя чистая ссылка без путаницы.\n"
    "• Получить новую ссылку можно за 5 секунд: «📱 Устройства» → «🔗 Ссылка подписки».\n\n"
    "3️⃣ <b>Усиленная защита от блокировок (порт 443 + AWG 2.0)</b>\n"
    "• Сервер Нидерланды переведён на порт <b>443</b> с обновлённой маскировкой под обычный веб-трафик.\n\n"
    "📌 <b>Что нужно сделать сейчас:</b>\n\n"
    "• <b>На Android:</b> скачайте <b>Moschata VPN</b> (кнопка ниже — работает даже при БС) и вставьте новую "
    "ссылку подписки из бота («Серверы и подписки» → «+» → «Из ссылки»). Если приложение уже стоит — "
    "обновите его до <b>v1.7.3</b> в Настройках и добавьте новую ссылку.\n\n"
    "• <b>На iOS / ПК (AmneziaVPN):</b> обновите AmneziaVPN до актуальной версии (<b>4.8.x+</b>) и заберите свежий "
    "конфиг в «📱 Устройства» → «📥 Получить конфиг». Старые конфиги на 585-м порту больше не подключаются."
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
        [InlineKeyboardButton(text="🎫 Моя подписка", callback_data="sub:my")],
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
