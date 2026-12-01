#!/opt/myvpn-bot/.venv/bin/python
"""
Инструмент автоматической смены IP-адреса для myvpn-bot и инфраструктуры сервера.
Выполняет полный цикл:
1. Сеть: /etc/network/interfaces, очистка старых IP, установка основного маршрута src
2. TLS: выпуск официального короткоживущего сертификата Let's Encrypt на новый IP
3. База данных: обновление host и server_endpoint в vpn_bot.sqlite3
4. Конфиги: обновление MINIAPP_URL в .env и fail2ban ignoreip
5. Перезапуск служб: nginx, myvpn-bot, wdtt, etis-bot, fail2ban
6. Проверка (smoke-тесты)
7. Опционально (--notify): авто-рассылка активным пользователям в Telegram
"""

import sys
import os
import re
import argparse
import ipaddress
import sqlite3
import subprocess
import asyncio
from datetime import datetime

DB_PATH = "/opt/myvpn-bot/data/vpn_bot.sqlite3"
ENV_PATH = "/opt/myvpn-bot/.env"
JAIL_LOCAL_PATH = "/etc/fail2ban/jail.local"
INTERFACES_PATH = "/etc/network/interfaces"
SMOKE_SCRIPT = "/opt/myvpn-bot/scripts/miniapp_smoke.py"

def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)

def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    log(f"CMD: {' '.join(cmd)}")
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if res.returncode != 0 and check:
        log(f"ERROR (exit code {res.returncode}):\n{res.stdout}")
        raise RuntimeError(f"Command failed: {' '.join(cmd)}")
    return res

def get_current_server_ip(server_id: int = 1) -> str:
    con = sqlite3.connect(DB_PATH)
    row = con.execute("SELECT host FROM servers WHERE id = ?", (server_id,)).fetchone()
    con.close()
    if row and row[0]:
        return row[0].strip()
    return ""

def update_network(new_ip: str, old_ip: str):
    log("=== [1/6] Настройка сетевых интерфейсов и маршрутов ===")
    
    # 1. Запись чистого /etc/network/interfaces
    interfaces_content = f"""# The loopback network interface
auto lo
iface lo inet loopback

# The primary network interface
auto ens3
iface ens3 inet static
    address   {new_ip}
    netmask   255.255.255.255
    gateway   10.0.0.1
    hwaddress ether 52:54:00:CA:FA:42
    dns-nameservers 1.1.1.1 8.8.8.8
"""
    with open(INTERFACES_PATH, "w") as f:
        f.write(interfaces_content)
    log(f"Обновлен {INTERFACES_PATH}")

    # 2. Добавление нового IP на ens3
    run_cmd(["ip", "addr", "add", f"{new_ip}/32", "dev", "ens3"], check=False)

    # 3. Переключение default route
    run_cmd(["ip", "route", "replace", "default", "via", "10.0.0.1", "dev", "ens3", "onlink", "src", new_ip])

    # 4. Удаление старых адресов с ens3
    if old_ip and old_ip != new_ip:
        run_cmd(["ip", "addr", "del", f"{old_ip}/32", "dev", "ens3"], check=False)
    
    # Удаление возможного остатка 201.58.186.66 или 13.143.175.31
    for legacy in ["201.58.186.66", "13.143.175.31"]:
        if legacy != new_ip:
            run_cmd(["ip", "addr", "del", f"{legacy}/32", "dev", "ens3"], check=False)

    # Проверка исходящего IP
    try:
        out = subprocess.check_output(["curl", "-s", "--connect-timeout", "5", "https://api.ipify.org"], text=True).strip()
        log(f"Проверка исходящего IP: {out}")
        if out != new_ip:
            log(f"ВНИМАНИЕ: api.ipify.org вернул {out}, а ожидался {new_ip}")
    except Exception as e:
        log(f"Не удалось проверить исходящий IP через curl: {e}")

def issue_ssl_certificate(new_ip: str):
    log("=== [2/6] Выпуск Let's Encrypt TLS-сертификата для голого IP ===")
    certbot_bin = "/snap/bin/certbot"
    if not os.path.exists(certbot_bin):
        certbot_bin = "certbot"

    cmd = [
        certbot_bin, "certonly",
        "--webroot", "-w", "/var/www/html",
        "--preferred-profile", "shortlived",
        "--ip-address", new_ip,
        "--non-interactive",
        "--agree-tos",
        "--email", "admin@play2go.cloud",
        "--cert-name", "ip-cert",
        "--force-renewal",
        "--preconfigured-renewal"
    ]
    res = run_cmd(cmd, check=True)
    log("Сертификат Let's Encrypt успешно получен!")

def update_database(new_ip: str, server_id: int = 1):
    log("=== [3/6] Обновление базы данных SQLite ===")
    # Останавливаем бота, чтобы не словить database is locked
    run_cmd(["systemctl", "stop", "myvpn-bot"], check=False)
    
    con = sqlite3.connect(DB_PATH, timeout=30.0)
    cur = con.cursor()
    row = cur.execute("SELECT wg_port FROM servers WHERE id = ?", (server_id,)).fetchone()
    wg_port = int(row[0]) if row and row[0] else 443
    cur.execute(
        "UPDATE servers SET host = ?, server_endpoint = ? WHERE id = ?",
        (new_ip, f"{new_ip}:{wg_port}", server_id)
    )
    con.commit()
    updated = cur.execute("SELECT id, name, host, server_endpoint FROM servers WHERE id = ?", (server_id,)).fetchone()
    con.close()
    log(f"БД обновлена: {updated}")

def update_configs(new_ip: str, old_ip: str):
    log("=== [4/6] Обновление .env и fail2ban ===")
    
    # 1. /opt/myvpn-bot/.env
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, "r") as f:
            content = f.read()
        if old_ip and old_ip in content:
            content = content.replace(f"https://{old_ip}/app/", f"https://{new_ip}/app/")
        else:
            content = re.sub(r"MINIAPP_URL=https://[^/]+/app/", f"MINIAPP_URL=https://{new_ip}/app/", content)
        with open(ENV_PATH, "w") as f:
            f.write(content)
        log("MINIAPP_URL в .env обновлен")

    # 2. fail2ban /etc/fail2ban/jail.local
    if os.path.exists(JAIL_LOCAL_PATH):
        with open(JAIL_LOCAL_PATH, "r") as f:
            content = f.read()
        if old_ip and old_ip in content:
            content = content.replace(old_ip, new_ip)
        else:
            content = re.sub(r"(ignoreip\s*=\s*127\.0\.0\.1/8\s+::1)\s+([0-9\.]+)", rf"\1 {new_ip}", content)
        with open(JAIL_LOCAL_PATH, "w") as f:
            f.write(content)
        log("fail2ban jail.local обновлен")

    # 3. .harden_manager_ip
    try:
        with open("/root/.harden_manager_ip", "w") as f:
            f.write(f"{new_ip}\n")
    except Exception as e:
        log(f"Предупреждение: не удалось записать .harden_manager_ip: {e}")

def restart_services():
    log("=== [5/6] Перезапуск служб ===")
    services = ["fail2ban", "nginx", "wdtt", "myvpn-bot", "etis-bot"]
    for s in services:
        run_cmd(["systemctl", "restart", s], check=False)
        log(f"Служба {s} перезапущена")

    # Проверка статусов
    for s in services:
        res = subprocess.run(["systemctl", "is-active", s], stdout=subprocess.PIPE, text=True)
        status = res.stdout.strip()
        log(f"Статус {s}: {status}")

def run_verifications():
    log("=== [6/6] Проверка работы (smoke-тесты) ===")
    if os.path.exists(SMOKE_SCRIPT):
        try:
            res = subprocess.run(
                ["/opt/myvpn-bot/.venv/bin/python", SMOKE_SCRIPT],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=15
            )
            log(f"Smoke-тест мини-аппа:\n{res.stdout.strip()}")
        except Exception as e:
            log(f"Ошибка выполнения smoke-теста: {e}")

async def send_broadcast(server_id: int = 1):
    log("=== [ДОПОЛНИТЕЛЬНО] Отправка уведомлений пользователям в Telegram ===")
    from aiogram import Bot
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    from aiogram.exceptions import TelegramAPIError

    token = None
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH) as f:
            for line in f:
                if line.startswith("BOT_TOKEN="):
                    token = line.split("=", 1)[1].strip()
                    break

    if not token:
        log("ОШИБКА: BOT_TOKEN не найден в .env, рассылка пропущена")
        return

    bot = Bot(token=token)
    con = sqlite3.connect(DB_PATH)
    query = """
    SELECT DISTINCT u.tg_id, u.username, u.full_name
    FROM users u
    JOIN devices d ON d.user_id = u.id
    LEFT JOIN peers p ON p.device_id = d.id AND p.status = 'active' AND p.server_id = ?
    LEFT JOIN wdtt_accesses w ON w.device_id = d.id AND w.status = 'active' AND w.server_id = ?
    WHERE (p.id IS NOT NULL OR w.id IS NOT NULL)
      AND u.is_blocked = 0
    """
    users = con.execute(query, (server_id, server_id)).fetchall()
    con.close()

    text = (
        "⚡ <b>Обновлён адрес сервера (Нидерланды)</b>\n\n"
        f"Мы переехали на новый IP-адрес, чтобы соединение снова работало стабильно.\n\n"
        "<b>Как обновить подключение:</b>\n"
        "1. Если пользуетесь подпиской — просто обновите её в приложении.\n"
        "2. Для <b>AmneziaVPN</b>: откройте «📱 Устройства» → выберите устройство → «📥 Получить конфиг».\n"
        "3. Для <b>Резервного подключения</b>: заберите обновлённую ссылку в разделе «⚡ Резервное подключение».\n\n"
        "<i>Прежние файлы и ссылки со старым адресом больше не работают — замените их на новые.</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎫 Подписка", callback_data="sub:my")],
        [InlineKeyboardButton(text="📱 Устройства", callback_data="dev:list")],
    ])

    sent = 0
    failed = 0
    for tg_id, username, full_name in users:
        try:
            await bot.send_message(chat_id=tg_id, text=text, parse_mode="HTML", reply_markup=kb)
            log(f"✅ Доставлено {tg_id} (@{username or 'no_user'}, {full_name})")
            sent += 1
            await asyncio.sleep(0.1)
        except TelegramAPIError as e:
            log(f"❌ Ошибка отправки {tg_id}: {e}")
            failed += 1

    await bot.session.close()
    log(f"ИТОГ РАССЫЛКИ: {sent} успешно, {failed} ошибок из {len(users)} получателей")

def main():
    parser = argparse.ArgumentParser(description="Автоматическая смена IP-адреса сервера myvpn-bot")
    parser.add_argument("ip", help="Новый IPv4-адрес сервера")
    parser.add_argument("--server-id", type=int, default=1, help="ID сервера в таблице servers (по умолчанию: 1)")
    parser.add_argument("--skip-cert", action="store_true", help="Пропустить выпуск Let's Encrypt сертификата")
    parser.add_argument("--notify", action="store_true", help="Отправить рассылку пользователям в Telegram")
    args = parser.parse_args()

    # Валидация IP
    try:
        ipaddress.IPv4Address(args.ip)
    except ValueError:
        print(f"Ошибка: '{args.ip}' не является корректным IPv4 адресом", file=sys.stderr)
        sys.exit(1)

    new_ip = args.ip
    old_ip = get_current_server_ip(args.server_id)
    log(f"Старт смены IP для сервера ID={args.server_id}: старый={old_ip or 'нет'} -> новый={new_ip}")

    update_network(new_ip, old_ip)
    
    if not args.skip_cert:
        issue_ssl_certificate(new_ip)
    else:
        log("Выпуск сертификата пропущен по флагу --skip-cert")

    update_database(new_ip, args.server_id)
    update_configs(new_ip, old_ip)
    restart_services()
    run_verifications()

    try:
        subprocess.run(
            ["/opt/myvpn-bot/.venv/bin/python", "-c",
             "import asyncio; from bot.db.base import session_scope; from bot.services import s3_mirror; "
             "async def main():\n  async with session_scope() as s: print('S3 sync:', await s3_mirror.sync_all_subscriptions(s))\n"
             "asyncio.run(main())"],
            cwd="/opt/myvpn-bot",
            check=False,
            timeout=60,
        )
    except Exception as e:
        log(f"Предупреждение: S3-синхронизация не удалась: {e}")

    if args.notify:
        asyncio.run(send_broadcast(args.server_id))

    log(f"⚠️ ВАЖНО: Обновите Callback URL в ЛК Platega: https://{new_ip}/platega/webhook")
    log("🎉 Смена IP успешно завершена!")

if __name__ == "__main__":
    main()
