"""Операции на сервере из админ-панели бота: смена IP и SSH-консоль с телефона."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import shlex
import time

import aiohttp
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import repo
from bot.filters.admin import AdminFilter
from bot.keyboards.inline import CB_SERVERS
from bot.services import s3_mirror, watchdog
from bot.services.ssh import SSHClient, SSHError
from bot.states.install import ServerEditStates
from bot.texts import ui

router = Router(name="server_ops")

_CHECK_HOST_NODES = (
    "ru1.node.check-host.net",
    "ru2.node.check-host.net",
    "ru3.node.check-host.net",
    "ru4.node.check-host.net",
    "ru5.node.check-host.net",
    "de1.node.check-host.net",
)

_PRESETS: dict[str, tuple[str, str]] = {
    "svc": (
        "Статус служб",
        "uptime; echo '---'; for s in myvpn-bot wdtt nginx fail2ban etis-bot elms-vlad elms-marat; do "
        "echo \"$s: $(systemctl is-active $s 2>/dev/null)\"; done; echo '---'; ip -4 -o addr show | awk '{print $2, $4}'",
    ),
    "botlog": ("Логи бота", "journalctl -u myvpn-bot -n 30 --no-pager"),
    "wdttlog": ("Логи обхода", "journalctl -u wdtt -n 30 --no-pager"),
    "awg": ("AmneziaWG", "awg show awg0 | head -n 60"),
    "sys": ("Диск и RAM", "free -m; echo '---'; df -h /; echo '---'; ss -tulnp | grep -E '443|5600|808|844'"),
}


def _console_kb(server_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Службы", callback_data=f"{CB_SERVERS}:cmdrun:{server_id}:svc")
    kb.button(text="📋 Логи бота", callback_data=f"{CB_SERVERS}:cmdrun:{server_id}:botlog")
    kb.button(text="⚡ Логи обхода", callback_data=f"{CB_SERVERS}:cmdrun:{server_id}:wdttlog")
    kb.button(text="🔌 AmneziaWG", callback_data=f"{CB_SERVERS}:cmdrun:{server_id}:awg")
    kb.button(text="💾 Система", callback_data=f"{CB_SERVERS}:cmdrun:{server_id}:sys")
    kb.button(text="« К серверу", callback_data=f"{CB_SERVERS}:open:{server_id}")
    kb.adjust(2, 2, 1, 1)
    return kb.as_markup()


def _chgip_confirm_kb(server_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="🚀 Сменить и оповестить", callback_data=f"{CB_SERVERS}:chgipgo:{server_id}:1", style="primary")
    kb.button(text="🔧 Сменить без рассылки", callback_data=f"{CB_SERVERS}:chgipgo:{server_id}:0")
    kb.button(text="✖️ Отмена", callback_data=f"{CB_SERVERS}:open:{server_id}")
    kb.adjust(1)
    return kb.as_markup()


async def _run_check_host(ip: str) -> dict[str, str]:
    """Проверяет Ping, TCP 22 и TCP 443 нового IP через Check-Host API."""
    nodes_qs = "&".join(f"node={n}" for n in _CHECK_HOST_NODES)
    headers = {"Accept": "application/json"}
    timeout = aiohttp.ClientTimeout(total=15)
    out: dict[str, str] = {}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as http:
        req_ids: dict[str, str] = {}
        for kind, target in (("Ping", ip), ("TCP 22", f"{ip}:22"), ("TCP 443", f"{ip}:443")):
            endpoint = "check-ping" if kind == "Ping" else "check-tcp"
            async with http.get(f"https://check-host.net/{endpoint}?host={target}&{nodes_qs}") as r:
                data = await r.json()
                if data.get("request_id"):
                    req_ids[kind] = data["request_id"]
        await asyncio.sleep(6.0)
        for kind, rid in req_ids.items():
            async with http.get(f"https://check-host.net/check-result/{rid}") as r:
                res = await r.json()
            ru_ok = 0
            ru_total = 0
            de_ok = False
            bad_nodes: list[str] = []
            for node, val in res.items():
                short = node.split(".")[0]
                ok = False
                if kind == "Ping" and isinstance(val, list) and val and isinstance(val[0], list):
                    ok = any(isinstance(p, list) and p and p[0] == "OK" for p in val[0])
                elif kind != "Ping" and isinstance(val, list) and val and isinstance(val[0], dict):
                    ok = "address" in val[0]
                if short.startswith("ru"):
                    ru_total += 1
                    if ok:
                        ru_ok += 1
                    else:
                        bad_nodes.append(short)
                elif short.startswith("de"):
                    de_ok = ok
            de_mark = "de1 OK" if de_ok else "de1 FAIL"
            bad_str = f" (мимо: {', '.join(bad_nodes)})" if bad_nodes else ""
            out[kind] = f"РФ {ru_ok}/{ru_total}{bad_str} · {de_mark}"
    return out


async def _preflight_new_ip(server, new_ip: str) -> tuple[str, bool]:
    """Собирает отчёт доступности нового IP перед переключением."""
    lines = [f"🔍 <b>Проверка нового IP</b> <code>{new_ip}</code>\n"]
    try:
        ch = await _run_check_host(new_ip)
        for k in ("Ping", "TCP 443", "TCP 22"):
            lines.append(f"• {k}: <b>{ui.safe(ch.get(k, 'нет ответа'))}</b>")
    except Exception as exc:
        lines.append(f"• Check-Host: ⚠️ ошибка ({ui.safe(str(exc)[:120])})")

    creds = repo.creds_from_server(server)
    creds.host = new_ip
    ssh_ok = False
    try:
        async with SSHClient(creds) as ssh:
            res = await ssh.run(
                f"hostname; curl -4 -sI -m 5 --interface {shlex.quote(new_ip)} "
                "https://storage.yandexcloud.net/moschata/app/latest.json | head -n 1",
                check=False,
            )
            ssh_ok = True
            out_lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            host_name = out_lines[0] if out_lines else "?"
            s3_line = out_lines[1] if len(out_lines) > 1 else "нет ответа"
            is_host = await watchdog.is_bot_host(ssh)
            lines.append(f"• SSH на {new_ip}: ✅ <b>OK</b> (<code>{ui.safe(host_name)}</code>)")
            lines.append(f"• Яндекс S3 с нового IP: <b>{ui.safe(s3_line)}</b>")
            lines.append(f"• Тип узла: <b>{'сервер бота' if is_host else 'удалённая нода'}</b>")
    except Exception as exc:
        lines.append(f"• SSH на {new_ip}: ❌ <b>{ui.safe(str(exc)[:180])}</b>")
    return "\n".join(lines), ssh_ok


async def _exec_and_format(server, cmd: str) -> tuple[str, str | None]:
    """Выполняет bash-команду на сервере и готовит ответ (текст или файл при длинном выводе)."""
    async with SSHClient(repo.creds_from_server(server)) as ssh:
        res = await ssh.run(cmd, timeout=60, check=False)
    combined = (res.stdout or "") + (f"\n[stderr]\n{res.stderr}" if res.stderr else "")
    combined = combined.strip() or "(пустой вывод)"
    head = f"💻 <b>{ui.safe(server.name)}</b> · код <code>{res.code}</code>\n<code>$ {ui.safe(cmd[:140])}</code>\n\n"
    if len(combined) > 3300:
        return head + "<i>Вывод длинный — прикрепил файлом.</i>", combined
    return head + f"<pre>{ui.safe(combined)}</pre>", None


# ======================= SSH-консоль в боте =================================

@router.callback_query(F.data.startswith(f"{CB_SERVERS}:cmd:"))
async def cb_server_cmd_open(
    call: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    server_id = int(call.data.rsplit(":", 1)[-1])
    server = await repo.get_server(session, server_id)
    if server is None:
        await call.answer("Не найдено", show_alert=True)
        return
    await state.set_state(ServerEditStates.ssh_cmd)
    await state.update_data(server_id=server_id)
    await call.message.edit_text(
        f"💻 <b>Консоль сервера «{ui.safe(server.name)}»</b> (<code>{server.host}</code>)\n\n"
        "Нажми быструю кнопку ниже или отправь любую bash-команду в чат.",
        reply_markup=_console_kb(server_id),
    )
    await call.answer()


@router.callback_query(F.data.startswith(f"{CB_SERVERS}:cmdrun:"))
async def cb_server_cmd_preset(
    call: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    parts = call.data.split(":")
    server_id, preset_key = int(parts[2]), parts[3]
    preset = _PRESETS.get(preset_key)
    server = await repo.get_server(session, server_id)
    if server is None or preset is None:
        await call.answer("Не найдено", show_alert=True)
        return
    title, cmd = preset
    await call.answer(f"Выполняю: {title}…")
    await state.set_state(ServerEditStates.ssh_cmd)
    await state.update_data(server_id=server_id)
    try:
        text, full_file = await _exec_and_format(server, cmd)
    except Exception as exc:
        with contextlib.suppress(TelegramBadRequest):
            await call.message.edit_text(
                f"❌ Ошибка SSH: <code>{ui.safe(str(exc)[:400])}</code>",
                reply_markup=_console_kb(server_id),
            )
        return
    if full_file is not None:
        await call.message.answer_document(
            BufferedInputFile(full_file.encode("utf-8"), filename=f"{preset_key}.txt"),
            caption=f"💻 {server.name}: {title}",
            reply_markup=_console_kb(server_id),
        )
    else:
        with contextlib.suppress(TelegramBadRequest):
            await call.message.edit_text(text, reply_markup=_console_kb(server_id))


@router.message(ServerEditStates.ssh_cmd, F.text, AdminFilter())
async def step_server_ssh_cmd(
    message: Message, state: FSMContext, session: AsyncSession
) -> None:
    cmd = message.text.strip()
    if not cmd:
        return
    data = await state.get_data()
    server_id = data.get("server_id")
    server = await repo.get_server(session, server_id) if server_id else None
    if server is None:
        await state.clear()
        await message.answer("Сервер не найден.")
        return
    wait_msg = await message.answer("⏳ Выполняю команду…")
    try:
        text, full_file = await _exec_and_format(server, cmd)
    except Exception as exc:
        await wait_msg.edit_text(
            f"❌ Ошибка SSH: <code>{ui.safe(str(exc)[:400])}</code>",
            reply_markup=_console_kb(server_id),
        )
        return
    if full_file is not None:
        with contextlib.suppress(Exception):
            await wait_msg.delete()
        await message.answer_document(
            BufferedInputFile(full_file.encode("utf-8"), filename="output.txt"),
            caption=f"💻 {server.name}: вывод команды",
            reply_markup=_console_kb(server_id),
        )
    else:
        await wait_msg.edit_text(text, reply_markup=_console_kb(server_id))


# ======================= Смена IP в боте ====================================

@router.callback_query(F.data.startswith(f"{CB_SERVERS}:chgip:"))
async def cb_server_chgip_ask(
    call: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    server_id = int(call.data.rsplit(":", 1)[-1])
    server = await repo.get_server(session, server_id)
    if server is None:
        await call.answer("Не найдено", show_alert=True)
        return
    await state.set_state(ServerEditStates.change_ip)
    await state.update_data(server_id=server_id)
    kb = InlineKeyboardBuilder()
    kb.button(text="✖️ Отмена", callback_data=f"{CB_SERVERS}:open:{server_id}")
    await call.message.edit_text(
        f"🌐 <b>Смена IP сервера «{ui.safe(server.name)}»</b>\n"
        f"Текущий IP: <code>{ui.safe(server.host)}</code>\n\n"
        "Пришли новый IPv4-адрес — я проверю его по РФ (Check-Host), по SSH и до Яндекс S3, "
        "а затем предложу подтвердить переключение.",
        reply_markup=kb.as_markup(),
    )
    await call.answer()


@router.message(ServerEditStates.change_ip, F.text, AdminFilter())
async def step_server_chgip_check(
    message: Message, state: FSMContext, session: AsyncSession
) -> None:
    raw = message.text.strip()
    try:
        new_ip = str(ipaddress.IPv4Address(raw))
    except ValueError:
        await message.answer("❌ Это не похоже на IPv4-адрес. Пришли адрес вида <code>201.58.182.65</code>:")
        return
    data = await state.get_data()
    server_id = data.get("server_id")
    server = await repo.get_server(session, server_id) if server_id else None
    if server is None:
        await state.clear()
        await message.answer("Сервер не найден.")
        return
    if new_ip == server.host:
        await message.answer("Этот IP уже задан на сервере. Пришли другой адрес:")
        return

    wait_msg = await message.answer(f"⏳ Проверяю <code>{new_ip}</code> по Check-Host и SSH (около 7 сек)…")
    report_text, ssh_ok = await _preflight_new_ip(server, new_ip)
    await state.update_data(new_ip=new_ip)
    if not ssh_ok:
        report_text += "\n\n⚠️ <i>SSH на новый IP пока не отвечает — возможно, адрес ещё не поднялся на интерфейсе.</i>"
    await wait_msg.edit_text(report_text, reply_markup=_chgip_confirm_kb(server_id))


@router.callback_query(F.data.startswith(f"{CB_SERVERS}:chgipgo:"))
async def cb_server_chgip_go(
    call: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    parts = call.data.split(":")
    server_id, notify_flag = int(parts[2]), parts[3] == "1"
    data = await state.get_data()
    new_ip = data.get("new_ip")
    await state.clear()

    server = await repo.get_server(session, server_id)
    if server is None or not new_ip:
        await call.answer("Сессия устарела — начни смену IP заново.", show_alert=True)
        return

    # Определяем, локальный ли это хост бота: на нём рестарт myvpn-bot убьёт текущий процесс
    is_host = False
    try:
        creds = repo.creds_from_server(server)
        async with SSHClient(creds) as ssh:
            is_host = await watchdog.is_bot_host(ssh)
    except Exception:
        # Пробуем зайти на новый IP, если старый уже отвалился
        try:
            creds2 = repo.creds_from_server(server)
            creds2.host = new_ip
            async with SSHClient(creds2) as ssh2:
                is_host = await watchdog.is_bot_host(ssh2)
        except Exception:
            is_host = False

    if is_host:
        await call.answer("Запускаю переезд…")
        await call.message.edit_text(
            f"⏳ Запускаю переезд сервера и бота на <code>{new_ip}</code>…\n"
            "Бот перезапустится через 15–30 секунд и сам пришлёт итоговый отчёт в этот чат."
        )
        notify_arg = "--notify" if notify_flag else ""
        unit = f"myvpn-ip-change-{int(time.time())}"
        cmd = (
            f"systemd-run --unit={unit} --quiet "
            f"/opt/myvpn-bot/.venv/bin/python /opt/myvpn-bot/scripts/change_server_ip.py "
            f"{shlex.quote(new_ip)} --server-id {server_id} --report-tg-id {call.from_user.id} {notify_arg}"
        )
        proc = await asyncio.create_subprocess_shell(cmd)
        await proc.wait()
        return

    # Удалённая нода (не хост бота): обновляем по SSH + БД + S3 прямо здесь
    await call.answer("Переключаю удалённый сервер…")
    await call.message.edit_text(f"⏳ Переключаю сервер «{ui.safe(server.name)}» на <code>{new_ip}</code>…")

    old_ip = server.host
    creds = repo.creds_from_server(server)
    try:
        async with SSHClient(creds) as ssh:
            await ssh.run(
                f"sed -i 's/{shlex.quote(old_ip)}/{shlex.quote(new_ip)}/g' /etc/fail2ban/jail.local 2>/dev/null || true; "
                f"systemctl restart fail2ban 2>/dev/null || true",
                check=False,
            )
    except SSHError:
        # Если старый IP уже отвязан — пробуем подключиться по новому
        creds.host = new_ip
        try:
            async with SSHClient(creds) as ssh2:
                await ssh2.run(
                    f"sed -i 's/{shlex.quote(old_ip)}/{shlex.quote(new_ip)}/g' /etc/fail2ban/jail.local 2>/dev/null || true; "
                    f"systemctl restart fail2ban 2>/dev/null || true",
                    check=False,
                )
        except Exception as exc:
            logger.warning("Remote IP fail2ban update failed: {}", exc)

    server.host = new_ip
    server.server_endpoint = f"{new_ip}:{server.wg_port}"
    await session.commit()
    s3_res = await s3_mirror.sync_all_subscriptions(session)

    kb = InlineKeyboardBuilder()
    kb.button(text="« К серверу", callback_data=f"{CB_SERVERS}:open:{server_id}")
    await call.message.edit_text(
        f"✅ <b>IP сервера «{ui.safe(server.name)}» обновлён:</b> <code>{new_ip}</code>\n"
        f"• Подписки S3: <b>{s3_res[0]}/{s3_res[1]}</b>",
        reply_markup=kb.as_markup(),
    )
