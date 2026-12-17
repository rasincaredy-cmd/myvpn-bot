#!/opt/myvpn-bot/.venv/bin/python
"""Автоматическая смена IP-адреса сервера myvpn-bot.

Выполняет полный цикл:
1. Сеть: /etc/network/interfaces, очистка старых IP на интерфейсе, маршрут src
2. TLS: выпуск короткоживущего сертификата Let's Encrypt на новый IP
3. БД: обновление host и server_endpoint в vpn_bot.sqlite3
4. Конфиги: MINIAPP_URL в .env, fail2ban ignoreip, /root/.harden_manager_ip
5. Перезапуск служб: fail2ban, nginx, wdtt, myvpn-bot, etis-bot
6. Проверка: miniapp_smoke.py, синхронизация S3, обновление ELMS-редиректа
7. Опционально: рассылка пользователям (--notify) и отчёт админу (--report-tg-id)
"""
from __future__ import annotations

import argparse
import asyncio
import html
import ipaddress
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime

DB_PATH = "/opt/myvpn-bot/data/vpn_bot.sqlite3"
ENV_PATH = "/opt/myvpn-bot/.env"
JAIL_LOCAL_PATH = "/etc/fail2ban/jail.local"
INTERFACES_PATH = "/etc/network/interfaces"
SMOKE_SCRIPT = "/opt/myvpn-bot/scripts/miniapp_smoke.py"
ELMS_UPDATE_SCRIPT = "/usr/local/bin/update-elms-redirect.sh"
BOT_ROOT = "/opt/myvpn-bot"


def log(msg: str) -> None:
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
    return row[0].strip() if row and row[0] else ""


def _read_bot_token() -> str | None:
    if not os.path.exists(ENV_PATH):
        return None
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            if line.startswith("BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    return None


def _default_iface() -> str:
    res = subprocess.run(
        ["ip", "-o", "-4", "route", "show", "to", "default"],
        stdout=subprocess.PIPE,
        text=True,
    )
    parts = res.stdout.strip().split()
    if "dev" in parts:
        idx = parts.index("dev")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return "ens3"


def update_network(new_ip: str, old_ip: str) -> None:
    log("=== [1/6] Настройка сетевых интерфейсов и маршрутов ===")
    iface = _default_iface()
    hw_res = subprocess.run(
        ["cat", f"/sys/class/net/{iface}/address"],
        stdout=subprocess.PIPE,
        text=True,
    )
    mac = hw_res.stdout.strip() or "52:54:00:CA:FA:42"

    interfaces_content = (
        "# The loopback network interface\n"
        "auto lo\n"
        "iface lo inet loopback\n\n"
        "# The primary network interface\n"
        f"auto {iface}\n"
        f"iface {iface} inet static\n"
        f"    address   {new_ip}\n"
        "    netmask   255.255.255.255\n"
        "    gateway   10.0.0.1\n"
        f"    hwaddress ether {mac}\n"
        "    dns-nameservers 1.1.1.1 8.8.8.8\n"
    )
    with open(INTERFACES_PATH, "w", encoding="utf-8") as f:
        f.write(interfaces_content)
    log(f"Обновлён {INTERFACES_PATH} (iface={iface})")

    run_cmd(["ip", "addr", "add", f"{new_ip}/32", "dev", iface], check=False)
    run_cmd(["ip", "route", "replace", "default", "via", "10.0.0.1", "dev", iface, "onlink", "src", new_ip])

    # Удаляем все прочие IPv4-адреса на интерфейсе (включая старые алиасы хостера)
    addrs_out = subprocess.run(
        ["ip", "-4", "-o", "addr", "show", "dev", iface],
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    for line in addrs_out.splitlines():
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/\d+", line)
        if m and m.group(1) != new_ip:
            run_cmd(["ip", "addr", "del", f"{m.group(1)}/32", "dev", iface], check=False)

    try:
        out = subprocess.check_output(
            ["curl", "-4", "-s", "--connect-timeout", "5", "https://api.ipify.org"],
            text=True,
        ).strip()
        log(f"Проверка исходящего IP: {out}")
    except Exception as exc:
        log(f"Не удалось проверить исходящий IP через curl: {exc}")


def issue_ssl_certificate(new_ip: str) -> None:
    log("=== [2/6] Выпуск Let's Encrypt TLS-сертификата для голого IP ===")
    # Если фоновый certbot renew завис на старом IP — останавливаем, чтобы не упереться в lock
    subprocess.run(["systemctl", "stop", "certbot.service"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    certbot_bin = "/snap/bin/certbot" if os.path.exists("/snap/bin/certbot") else (shutil.which("certbot") or "certbot")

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
        "--preconfigured-renewal",
    ]
    run_cmd(cmd, check=True)
    log("Сертификат Let's Encrypt успешно получен!")


def update_database(new_ip: str, server_id: int = 1) -> None:
    log("=== [3/6] Обновление базы данных SQLite ===")
    run_cmd(["systemctl", "stop", "myvpn-bot"], check=False)
    con = sqlite3.connect(DB_PATH, timeout=30.0)
    cur = con.cursor()
    row = cur.execute("SELECT wg_port FROM servers WHERE id = ?", (server_id,)).fetchone()
    wg_port = int(row[0]) if row and row[0] else 443
    cur.execute(
        "UPDATE servers SET host = ?, server_endpoint = ? WHERE id = ?",
        (new_ip, f"{new_ip}:{wg_port}", server_id),
    )
    con.commit()
    updated = cur.execute(
        "SELECT id, name, host, server_endpoint FROM servers WHERE id = ?", (server_id,)
    ).fetchone()
    con.close()
    log(f"БД обновлена: {updated}")


def update_configs(new_ip: str, old_ip: str) -> None:
    log("=== [4/6] Обновление .env и fail2ban ===")
    if os.path.exists(ENV_PATH):
        with open(ENV_PATH, encoding="utf-8") as f:
            content = f.read()
        if old_ip and f"https://{old_ip}/app/" in content:
            content = content.replace(f"https://{old_ip}/app/", f"https://{new_ip}/app/")
        else:
            content = re.sub(r"MINIAPP_URL=https://[^/]+/app/", f"MINIAPP_URL=https://{new_ip}/app/", content)
        with open(ENV_PATH, "w", encoding="utf-8") as f:
            f.write(content)
        log("MINIAPP_URL в .env обновлён")

    if os.path.exists(JAIL_LOCAL_PATH):
        with open(JAIL_LOCAL_PATH, encoding="utf-8") as f:
            content = f.read()
        if old_ip and old_ip in content:
            content = content.replace(old_ip, new_ip)
        else:
            content = re.sub(r"(ignoreip\s*=\s*127\.0\.0\.1/8\s+::1)\s+([0-9.]+)", rf"\1 {new_ip}", content)
        with open(JAIL_LOCAL_PATH, "w", encoding="utf-8") as f:
            f.write(content)
        log("fail2ban jail.local обновлён")

    try:
        with open("/root/.harden_manager_ip", "w", encoding="utf-8") as f:
            f.write(f"{new_ip}\n")
    except Exception as exc:
        log(f"Предупреждение: не удалось записать .harden_manager_ip: {exc}")


def restart_services() -> dict[str, str]:
    log("=== [5/6] Перезапуск служб ===")
    services = ["fail2ban", "nginx", "wdtt", "myvpn-bot", "etis-bot"]
    for s in services:
        run_cmd(["systemctl", "restart", s], check=False)
    statuses: dict[str, str] = {}
    for s in services:
        res = subprocess.run(["systemctl", "is-active", s], stdout=subprocess.PIPE, text=True)
        statuses[s] = res.stdout.strip()
        log(f"Статус {s}: {statuses[s]}")
    return statuses


def run_verifications() -> str:
    log("=== [6/6] Проверка работы (smoke-тесты) ===")
    if not os.path.exists(SMOKE_SCRIPT):
        return "smoke-скрипт не найден"
    try:
        res = subprocess.run(
            ["/opt/myvpn-bot/.venv/bin/python", SMOKE_SCRIPT],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15,
        )
        out = res.stdout.strip()
        log(f"Smoke-тест мини-аппа:\n{out}")
        return out
    except Exception as exc:
        log(f"Ошибка выполнения smoke-теста: {exc}")
        return f"ошибка: {exc}"


async def sync_s3_subscriptions() -> tuple[int, int] | None:
    if BOT_ROOT not in sys.path:
        sys.path.insert(0, BOT_ROOT)
    os.chdir(BOT_ROOT)
    try:
        from bot.db.base import session_scope
        from bot.services import s3_mirror

        async with session_scope() as session:
            res = await s3_mirror.sync_all_subscriptions(session)
            log(f"S3 sync: {res[0]}/{res[1]}")
            return res
    except Exception as exc:
        log(f"Предупреждение: S3-синхронизация не удалась: {exc}")
        return None


def update_payment_dns(new_ip: str) -> str:
    """A DNS outage must not interrupt the remaining migration steps."""
    if not os.path.isfile("/etc/moschata-pay/callback-active"):
        return f"⚠️ Обнови Callback URL в Platega: https://{new_ip}/platega/webhook"
    try:
        job = subprocess.run(
            ["systemctl", "restart", "moschata-pay-dns.service"],
            timeout=40, capture_output=True,
        )
        if job.returncode == 0:
            return "DuckDNS: IP подтверждён сервисом"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "⚠️ Проверь DNS moschata-pay.duckdns.org и вебхук Platega"


def update_elms_redirect() -> str:
    if not os.path.exists(ELMS_UPDATE_SCRIPT):
        return ""
    try:
        res = subprocess.run(
            [ELMS_UPDATE_SCRIPT],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
        )
        out = res.stdout.strip()
        log(f"ELMS redirect: {out}")
        return "OK" if res.returncode == 0 else f"exit={res.returncode}"
    except Exception as exc:
        log(f"ELMS redirect error: {exc}")
        return str(exc)


async def send_broadcast(server_id: int = 1) -> tuple[int, int]:
    log("=== [ДОПОЛНИТЕЛЬНО] Отправка уведомлений пользователям в Telegram ===")
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    token = _read_bot_token()
    if not token:
        log("ОШИБКА: BOT_TOKEN не найден в .env, рассылка пропущена")
        return (0, 0)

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
        "Мы переехали на новый IP-адрес, чтобы соединение снова работало стабильно.\n\n"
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
    for tg_id, username, _full_name in users:
        try:
            await bot.send_message(chat_id=tg_id, text=text, parse_mode="HTML", reply_markup=kb)
            log(f"✅ Доставлено {tg_id} (@{username or 'no_user'})")
            sent += 1
            await asyncio.sleep(0.1)
        except TelegramAPIError as exc:
            log(f"❌ Ошибка отправки {tg_id}: {exc}")
            failed += 1

    await bot.session.close()
    log(f"ИТОГ РАССЫЛКИ: {sent} успешно, {failed} ошибок из {len(users)} получателей")
    return (sent, failed)


async def send_admin_report(tg_id: int, text_html: str) -> None:
    token = _read_bot_token()
    if not token:
        return
    from aiogram import Bot

    bot = Bot(token=token)
    try:
        await bot.send_message(chat_id=tg_id, text=text_html, parse_mode="HTML")
    finally:
        await bot.session.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Автоматическая смена IP-адреса сервера myvpn-bot")
    parser.add_argument("ip", help="Новый IPv4-адрес сервера")
    parser.add_argument("--server-id", type=int, default=1, help="ID сервера в таблице servers")
    parser.add_argument("--skip-cert", action="store_true", help="Пропустить выпуск Let's Encrypt сертификата")
    parser.add_argument("--notify", action="store_true", help="Отправить рассылку пользователям в Telegram")
    parser.add_argument("--report-tg-id", type=int, default=0, help="Отправить итог админу в Telegram")
    args = parser.parse_args()

    try:
        ipaddress.IPv4Address(args.ip)
    except ValueError:
        print(f"Ошибка: '{args.ip}' не является корректным IPv4 адресом", file=sys.stderr)
        sys.exit(1)

    new_ip = args.ip
    old_ip = get_current_server_ip(args.server_id)
    log(f"Старт смены IP для сервера ID={args.server_id}: {old_ip or 'нет'} -> {new_ip}")

    try:
        update_network(new_ip, old_ip)
        dns_report = update_payment_dns(new_ip)
        log(dns_report)
        if not args.skip_cert:
            issue_ssl_certificate(new_ip)
        else:
            log("Выпуск сертификата пропущен по флагу --skip-cert")

        update_database(new_ip, args.server_id)
        update_configs(new_ip, old_ip)
        statuses = restart_services()
        smoke = run_verifications()
        s3_res = asyncio.run(sync_s3_subscriptions())
        elms = update_elms_redirect()
        bc_res = asyncio.run(send_broadcast(args.server_id)) if args.notify else None

        log("🎉 Смена IP успешно завершена!")

        if args.report_tg_id:
            svc_line = ", ".join(f"{k}: {v}" for k, v in statuses.items())
            s3_line = f"{s3_res[0]}/{s3_res[1]}" if s3_res else "ошибка"
            lines = [
                f"✅ <b>Переезд на <code>{new_ip}</code> завершён</b>",
                f"• Службы: <code>{html.escape(svc_line)}</code>",
                f"• S3 подписки: <b>{s3_line}</b>",
            ]
            if elms:
                lines.append(f"• ELMS редирект: <b>{html.escape(elms)}</b>")
            if bc_res is not None:
                lines.append(f"• Рассылка: <b>{bc_res[0]}</b> доставлено, ошибок: {bc_res[1]}")
            lines.append(f"\n<pre>{html.escape(smoke[-700:])}</pre>")
            lines.append(html.escape(dns_report))
            asyncio.run(send_admin_report(args.report_tg_id, "\n".join(lines)))
    except Exception as exc:
        log(f"КРИТИЧЕСКАЯ ОШИБКА: {exc}")
        if args.report_tg_id:
            asyncio.run(
                send_admin_report(
                    args.report_tg_id,
                    f"❌ <b>Смена IP на <code>{new_ip}</code> упала:</b>\n<pre>{html.escape(str(exc)[:1000])}</pre>",
                )
            )
        raise


if __name__ == "__main__":
    main()
