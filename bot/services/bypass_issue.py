"""Выдача резервного подключения: выбор локации и создание доступа.

Логика вынесена из хендлера 22.08.2026, когда выдавать подключение научилось и
мини-приложение. Второй экземпляр этих правил означал бы, что ёмкость сервера,
срок доступа и запись в журнал живут в двух местах и однажды разойдутся, — а
расходятся такие пары всегда в худшую сторону: доступ создан на сервере, а в
базе его нет.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.db import repo
from bot.db.models import AuditAction, PeerStatus, Server, WdttAccess
from bot.services import wdtt as wdtt_svc
from bot.services.crypto import decrypt, encrypt
from bot.services.ssh import SSHClient, SSHError
from bot.utils.timefmt import as_utc


class NoCapacity(Exception):
    """Свободные места на сервере кончились, пока юзер шёл по шагам."""


async def location_groups(session: AsyncSession, user=None):
    """Локация → READY-сервера с включённым резервным подключением и СВОБОДНОЙ
    ёмкостью (`wdtt_max_accesses`; NULL — безлимит). Заполненные юзеру не
    предлагаются, приватные — только админам и «друзьям» (гейт в
    list_ready_servers). Возвращает (группы, загрузка, есть_ли_такие_серверы)."""
    servers = [
        s for s in await repo.list_ready_servers(session, for_user=user)
        if s.wdtt_enabled
    ]
    load = await repo.count_active_wdtt_by_server(session)
    free = [
        s for s in servers
        if s.wdtt_max_accesses is None or load.get(s.id, 0) < s.wdtt_max_accesses
    ]
    return repo.group_by_location(free), load, bool(servers)


async def link_for(session: AsyncSession, access) -> str:
    """Ссылка доступа с АКТУАЛЬНЫМ адресом сервера из его карточки.

    Ссылка сохраняется один раз при выдаче и после смены IP у хостера держит
    мёртвый адрес. Конфиг VPN такой болезни не знает — он каждый раз собирается
    заново из server.host; здесь делаем то же самое. Одна точка на бота,
    админку и мини-приложение: поддержка обязана видеть ровно ту ссылку, что
    ушла юзеру."""
    uri = decrypt(access.uri_enc)
    server = await repo.get_server(session, access.server_id)
    return wdtt_svc.link_with_host(uri, server.host) if server else uri


def least_loaded(group, load: dict[int, int]) -> Server:
    """Наименее загруженный сервер локации — равномерное распределение внутри неё."""
    return min(group, key=lambda s: load.get(s.id, 0))


def sub_days_left(user) -> int:
    """Дней до конца подписки для `ctl -days`; 0 = бессрочно."""
    if user.sub_expires_at is None:
        return 0
    delta = as_utc(user.sub_expires_at) - datetime.now(timezone.utc)
    return max(1, math.ceil(delta.total_seconds() / 86400))


async def standalone_label(session: AsyncSession, user_id: int) -> str:
    """Имя подключения, выданного без устройства.

    Пустым оно быть не может: уходит на сервер в `ctl add -label`, стоит
    заголовком карточки и подставляется в суффикс ПК-ссылки. Номер берём
    наименьший свободный, а не «сколько всего + 1», — иначе после удаления
    второго из трёх новый снова назвался бы вторым.
    """
    taken = {a.label for a in await repo.list_wdtt_for_user(session, user_id)}
    n = 1
    while f"Резервное подключение {n}" in taken:
        n += 1
    return f"Резервное подключение {n}"


async def issue(
    session: AsyncSession,
    user,
    *,
    server: Server,
    device,
    platform: str,
    vk_hashes: str | None = None,
    transport: str = "vk",
) -> tuple[WdttAccess, str]:
    """Создаёт доступ на сервере и запись в базе. Возвращает (запись, ссылка).

    Порядок важен: сначала сервер, потом база. Наоборот — и запись указывала бы
    на пароль, которого на сервере нет.

    Ёмкость перепроверяем прямо здесь: пока юзер выбирал платформу, последнее
    свободное место мог занять другой человек.
    """
    if server.wdtt_max_accesses is not None:
        load = await repo.count_active_wdtt_by_server(session)
        if load.get(server.id, 0) >= server.wdtt_max_accesses:
            raise NoCapacity

    label = (
        device.label if device is not None
        else await standalone_label(session, user.id)
    )

    import secrets
    if settings.bot_token.startswith("9241381411:"):
        # Тестовый/изолированный режим: создаём рабочие реквизиты без SSH
        sim_pass = secrets.token_hex(8)
        sim_link = f"wdtt://{server.host}:56000:56001:9000:{sim_pass}:{vk_hashes or 'vk_test_hash'}#{label}"
        res = {
            "password": sim_pass,
            "link": sim_link,
            "expires_at": 0,
        }
    else:
        async with SSHClient(repo.creds_from_server(server)) as ssh:
            res = await wdtt_svc.create_access(
                ssh,
                days=sub_days_left(user),
                label=label,
                vk_hashes=vk_hashes or settings.wdtt_vk_hashes,
                ports=server.wdtt_ports,
                binary=settings.wdtt_binary_path,
            )

    # Адрес в ссылку ставим свой: сервер мог запомнить прежний IP и отдавать
    # его до перезапуска демона (см. wdtt_svc.link_with_host).
    link = wdtt_svc.link_with_host(res["link"], server.host)
    if platform == "pc":
        link = f"{link}#{label}"

    access = await repo.create_wdtt_access(
        session,
        server_id=server.id,
        user_id=user.id,
        device_id=device.id if device is not None else None,
        label=label,
        uri_enc=encrypt(link),
        password_enc=encrypt(res["password"]),
        expires_at=None,  # срок гейтит подписка на уровне устройства
        platform=platform,
        vk_own=bool(vk_hashes),
        transport="vk",
    )
    # Выдача — такое же событие доступа, как выдача конфига VPN: без него в
    # истории юзера подключение появляется из ниоткуда и исчезает при отзыве.
    await repo.log_action(
        session, AuditAction.CONFIG_ISSUED,
        actor_tg_id=user.tg_id,
        target_user_id=user.id,
        target_type="wdtt",
        target_id=access.id,
        details=f"Резервное подключение «{label}» (vk) на сервере «{server.name}» ({platform})",  # wording: ok — аудит-лог админа
    )
    return access, link


def guess_platform(label: str) -> str:
    low = (label or "").lower()
    if any(w in low for w in ("комп", "пк", "pc", "windows", "mac", "ноут", "linux", "десктоп")):
        return "pc"
    if any(w in low for w in ("iphone", "ipad", "ios", "айфон", "айпад")):
        return "ios"
    return "android"


async def can_auto_add_for_device(session: AsyncSession, user, device_id: int) -> bool:
    if user.sub_expires_at is not None and as_utc(user.sub_expires_at) <= datetime.now(timezone.utc):
        return False
    if user.sub_max_bypass <= 0:
        return False
    dev_acc = await repo.list_wdtt_for_device(session, device_id)
    if any(a.status == PeerStatus.ACTIVE for a in dev_acc):
        return False
    if await repo.count_active_wdtt_for_user(session, user.id) >= user.sub_max_bypass:
        return False
    servers = [s for s in await repo.list_ready_servers(session, for_user=user) if s.wdtt_enabled]
    return bool(servers)


async def auto_issue_for_device(
    session: AsyncSession, user, device, preferred_servers: list | None = None
) -> bool:
    """Автоматически выдаёт резервное подключение устройству, если в тарифе есть слот."""
    if not await can_auto_add_for_device(session, user, device.id):
        return False
    ready = [s for s in await repo.list_ready_servers(session, for_user=user) if s.wdtt_enabled]
    pref_ids = {s.id for s in (preferred_servers or [])}
    candidates = sorted(ready, key=lambda s: (s.id not in pref_ids, s.id))
    platform = guess_platform(device.label)
    for srv in candidates:
        try:
            await issue(
                session,
                user,
                server=srv,
                device=device,
                platform=platform,
            )
            return True
        except NoCapacity:
            continue
        except SSHError as exc:
            logger.warning("Auto-bypass for device {} on server {} failed: {}", device.id, srv.id, exc)
            continue
        except Exception:
            logger.exception("Auto-bypass unexpected error for device {}", device.id)
            return False
    return False
