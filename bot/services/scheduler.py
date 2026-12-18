"""Фоновый планировщик: автоотзыв по истечению ПОДПИСКИ и лимиту трафика подписки.

Единый таймер сервиса — подписка юзера (`User.sub_expires_at` + `sub_traffic_limit_bytes`).
У отдельных пиров/доступов своего срока больше нет: устройства живут и умирают вместе
с подпиской. Трафик считается суммарно по юзеру за период."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.texts import ui
from bot.db import repo
from bot.db.base import session_scope
from bot.db.models import Device, Peer, PeerStatus, User, WdttAccess
from bot.keyboards.inline import support_intro_kb
from bot.loader import bot
from bot.services import amnezia
from bot.services import wdtt as wdtt_svc
from bot.services.crypto import decrypt
from bot.services.ssh import SSHClient, SSHError
from bot.texts import t, ui
from bot.utils.timefmt import as_utc


# Пороги предупреждений о скором истечении подписки (часов до отзыва). Порядок =
# номер бита в User.sub_warn_flags. v1 — фиксированные; позже можно сделать настройку.
WARN_OFFSETS_HOURS = (24, 1)

# Через сколько часов после выдачи конфига человек считается застрявшим на
# установке: устройство создано, конфиг на руках, а трафика — ноль. Сутки, а не
# пара часов: конфиг часто забирают вечером с одного телефона, а ставят
# приложение на следующий день, и торопливая подсказка выглядела бы навязчиво.
ONBOARD_STUCK_HOURS = 24

# Сколько дней отозванные пиры/wdtt-доступы хранятся в БД, прежде чем
# планировщик удалит их. Отзыв не удаляет строки сразу — они «ждут» продления
# подписки (Блок «Ревайв»: пир держит свои ключи+IP, wdtt — пароль, который
# сервер восстанавливает через ctl add -password). По истечении срока чистим,
# чтобы не копить мусор и освободить IP.
REVOKED_RETENTION_DAYS = 30


async def _notify(tg_id: int, text: str, reply_markup=None) -> None:
    """Уведомление юзеру. Недоставка НЕ валит тик: юзер мог закрыть бота.

    Но и молчать о ней нельзя — по этим строкам потом видно, дошла ли подсказка
    до человека или он просто заблокировал бота. Раньше исключение глоталось
    целиком, и «отправлено» в базе ничего не значило.
    """
    try:
        await bot.send_message(tg_id, text, reply_markup=reply_markup)
    except Exception as exc:
        logger.warning("Notify to {} failed: {}", tg_id, exc)


def _humanize_left(delta: timedelta) -> str:
    """Грубое «сколько осталось» для текста предупреждения."""
    minutes = int(delta.total_seconds() // 60)
    if minutes >= 1440:
        return f"{minutes // 1440} дн"
    if minutes >= 60:
        return f"{minutes // 60} ч"
    return f"{max(minutes, 1)} мин"


async def find_onboard_stuck_users(session, now: datetime) -> list[User]:
    """Кто забрал конфиг и не передал ни байта — кандидаты на руку помощи (1c).

    Отдельной функцией, а не куском тика: это единственное место, где сервис
    решает «человек застрял», и цена ошибки — рассылка живым юзерам. Проверяется
    тестом, а не глазами по логам прода.

    Условия: конфиг живой и выдан не меньше ONBOARD_STUCK_HOURS назад, суммарный
    трафик по всем пирам и обходам ровно ноль, подсказку ещё не слали, и это не
    свой человек (админ/стафф) и не заблокированный.
    """
    candidates = list((await session.execute(
        select(User)
        .where(User.onboard_help_sent_at.is_(None))
        .where(User.is_admin.is_(False))
        .where(User.is_staff.is_(False))
        .where(User.is_blocked.is_(False))
    )).scalars())

    stuck: list[User] = []
    for user in candidates:
        peers = list((await session.execute(
            select(Peer).where(Peer.user_id == user.id)
        )).scalars())
        # Ждём именно ЖИВОЙ конфиг, выданный достаточно давно: у отозванного
        # подключаться уже некуда, и подсказка «нажми Подключиться» звучала бы
        # издевательством.
        if not any(
            p.status == PeerStatus.ACTIVE
            and now - as_utc(p.created_at) >= timedelta(hours=ONBOARD_STUCK_HOURS)
            for p in peers
        ):
            continue
        # Ноль считаем по ВСЕМ пирам и доступам обхода, включая отозванные:
        # человек мог однажды подключиться со старого устройства — он
        # разобрался, и помощь ему не нужна.
        used = sum(p.traffic_used_bytes for p in peers)
        if used == 0:
            used += (await session.execute(
                select(func.coalesce(func.sum(WdttAccess.traffic_used_bytes), 0))
                .where(WdttAccess.user_id == user.id)
            )).scalar_one()
        if used:
            continue
        stuck.append(user)
    return stuck


async def purge_stale_peers(session, stale: list) -> int:
    """Снимает с серверов и удаляет из БД давно отозванные пиры. Возвращает число
    удалённых строк.

    Правило одно, и оно важнее экономии строк: **строку удаляем только если пир
    правда снят с сервера**. В строке лежат единственные ключи, которыми его
    можно снять; удалив её раньше, мы оставляем на VPS живой конфиг, который
    больше нечем закрыть — бесплатный VPN навсегда, находимый только ручной
    сверкой.

    До 20.08.2026 это соблюдалось лишь для сбоя КОННЕКТА. Если коннект
    поднимался, а снятие конкретного пира падало (`awg set … remove` и
    `awg-quick save` идут с check=True — упасть может любая из двух), ошибку
    писали в лог и строку всё равно удаляли. Теперь такой пир тоже остаётся до
    следующего тика.

    Группируем по серверу: один SSH-коннект на сервер, а не на пир.
    """
    by_srv: dict[int, list] = {}
    for peer in stale:
        by_srv.setdefault(peer.server_id, []).append(peer)

    kept: set[int] = set()      # id пиров, которые снять не удалось
    for server_id, plist in by_srv.items():
        server = await repo.get_server(session, server_id)
        if not server:
            continue
        try:
            async with SSHClient(repo.creds_from_server(server)) as ssh:
                for peer in plist:
                    try:
                        await amnezia.remove_peer_on_server(ssh, public_key=peer.public_key)
                    except SSHError as exc:
                        logger.warning(
                            "Stale-peer remove SSH error peer {}: {} — строку оставляем",
                            peer.id, exc,
                        )
                        kept.add(peer.id)
        except SSHError as exc:
            logger.warning("Stale-peer SSH connect error server {}: {}", server_id, exc)
            kept.update(p.id for p in plist)

    deleted = 0
    for peer in stale:
        if peer.id in kept:
            logger.warning(
                "Skipping DB delete peer {} — пир не снят с сервера, повторим на следующем тике",
                peer.id,
            )
            continue
        await repo.delete_peer(session, peer.id)
        deleted += 1
        logger.info("Auto-deleted stale revoked peer {} ({})", peer.id, peer.label)
    return deleted


async def purge_stale_wdtt(session, stale: list) -> int:
    """Снимает с серверов и удаляет давно отозванные резервные подключения.

    Правило то же, что у пиров (`purge_stale_peers`), и по той же причине: в
    строке лежит единственный пароль, которым доступ снимается с wdtt-сервера.
    Удалив строку раньше снятия, мы оставляем рабочее подключение, закрыть
    которое больше нечем.
    """
    by_srv: dict[int, list] = {}
    for acc in stale:
        by_srv.setdefault(acc.server_id, []).append(acc)

    kept: set[int] = set()
    for server_id, alist in by_srv.items():
        server = await repo.get_server(session, server_id)
        if not server:
            continue
        try:
            async with SSHClient(repo.creds_from_server(server)) as ssh:
                for acc in alist:
                    try:
                        await wdtt_svc.remove_access(
                            ssh, password=decrypt(acc.password_enc),
                            binary=settings.wdtt_binary_path,
                        )
                    except SSHError as exc:
                        logger.warning(
                            "Stale-wdtt remove SSH error acc {}: {} — строку оставляем",
                            acc.id, exc,
                        )
                        kept.add(acc.id)
        except SSHError as exc:
            logger.warning("Stale-wdtt SSH connect error server {}: {}", server_id, exc)
            kept.update(a.id for a in alist)

    deleted = 0
    for acc in stale:
        if acc.id in kept:
            logger.warning(
                "Skipping DB delete wdtt {} — доступ не снят с сервера, повторим позже",
                acc.id,
            )
            continue
        await repo.delete_wdtt_access(session, acc.id)
        deleted += 1
        logger.info("Auto-deleted stale revoked wdtt access {} ({})", acc.id, acc.label)
    return deleted


async def _poll_platega_payments(session) -> None:
    """Сверяет неоплаченные счета Platega: CONFIRMED → зачислить (идемпотентно),
    CANCELED/CHARGEBACKED → закрыть. Ошибки API не валят тик.

    Статусы спрашиваем по одному: пакетного запроса у провайдера нет, а счетов
    в работе одновременно единицы (счёт живёт 30 минут)."""
    from bot.services import billing, platega

    if not platega.enabled():
        return
    rows = await repo.list_open_platega_payments(session)
    if not rows:
        return
    changed = False
    for row in rows:
        try:
            status = await platega.get_status(row.transaction_id)
        except platega.PlategaError as exc:
            logger.warning("Platega poll failed for {}: {}", row.transaction_id, exc)
            continue
        if status == "CONFIRMED":
            dep = await billing.apply_paid_platega(session, row)
            changed = True
            from bot.handlers.balance import notify_deposit
            await notify_deposit(dep)
        elif status == "CANCELED":
            row.status = "canceled"
            changed = True
        elif status == "CHARGEBACKED":
            # Деньги вернули плательщику. Баланс НЕ трогаем: юзер мог их уже
            # потратить, и автоматический минус сделает хуже. Разбирает админ.
            row.status = "canceled"
            changed = True
            logger.error(
                "Platega chargeback: payment {} (user {}, {} kopeks)",
                row.transaction_id, row.user_id, row.amount_kopeks,
            )
            await _alert_admins_chargeback(row)
    if changed:
        await session.commit()


async def _alert_admins_chargeback(row) -> None:
    """Возврат по платежу — админам в личку. Ошибки Telegram глотаем: тик
    планировщика важнее доставки одного сообщения."""
    from bot.services.pricing import fmt_rub

    text = (
        "⚠️ <b>Возврат платежа Platega</b>\n"
        f"Счёт: <code>{row.transaction_id}</code>\n"
        f"Юзер: {row.user_id}, сумма: {fmt_rub(row.amount_kopeks)}\n"
        "Баланс юзера не тронут — разбери вручную."
    )
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


async def _revoke_all_devices_for_user(session, user_id: int, *, reason: str) -> bool:
    """Отзыв всех устройств юзера — общая логика в revive.revoke_devices_for_user
    (зеркало ревайва; её же зовёт админка при мгновенном отключении подписки).

    Причину передаём внутрь: событие журнала пишет сама функция отзыва, а какая
    из двух секций тика погасила доступ, знает только вызывающий. Причина —
    короткая фраза без метки устройства и без счётчика: строку для ленты
    собирает функция отзыва, по строке на устройство. Актора не передаём —
    гасит планировщик, не человек (см. комментарии у вызывающих)."""
    from bot.services import revive as revive_svc

    return await revive_svc.revoke_devices_for_user(session, user_id, reason=reason)


async def _poll_crypto_invoices(session) -> None:
    """Сверяет активные инвойсы с Crypto Pay: paid → зачислить (идемпотентно),
    expired → пометить. Ошибки API не валят тик — попробуем на следующем."""
    from bot.services import billing, cryptopay

    if not cryptopay.enabled():
        return
    open_invoices = await repo.list_open_invoices(session)
    if not open_invoices:
        return
    try:
        statuses = await cryptopay.get_invoice_statuses(
            [inv.invoice_id for inv in open_invoices]
        )
    except cryptopay.CryptoPayError as exc:
        logger.warning("CryptoPay poll failed: {}", exc)
        return
    changed = False
    for inv in open_invoices:
        status = statuses.get(inv.invoice_id)
        if status == "paid":
            dep = await billing.apply_paid_invoice(session, inv)
            changed = True
            from bot.handlers.balance import notify_deposit
            await notify_deposit(dep)
        elif status == "expired":
            inv.status = "expired"
            changed = True
    if changed:
        await session.commit()


async def _try_autopay(session, user: User) -> bool:
    """Автопродление при истечении: если включено и баланса хватает — списываем
    1 месяц ТЕКУЩЕГО тарифа вместо отзыва устройств. True — подписка продлена.

    Логика и уведомление общие с мгновенным продлением после пополнения
    (billing.autopay_if_expired / balance.notify_autopay): сюда подписка
    доходит, только если деньги появились не через бот (или тик успел первым)."""
    from bot.handlers.balance import notify_autopay
    from bot.services import billing

    res = await billing.autopay_if_expired(session, user)
    if res is None:
        return False
    logger.info(
        "Autopay: user {} charged {} kopeks, until {}",
        user.id, res.price_kopeks, res.new_expires_at,
    )
    await notify_autopay(user, res)
    return True


async def _cleanup_audit(session: AsyncSession) -> None:
    """Чистка журнала по ретеншну. Идёт последней: если упадёт, важные секции
    (отзыв, автопродление) уже отработали."""
    removed = await repo.delete_audit_older_than(session, settings.audit_retention_days)
    if removed:
        logger.info("Ретеншн журнала: удалено записей {}", removed)


def apply_wdtt_traffic(access: WdttAccess, *, raw: int) -> None:
    """Копит трафик обхода и отмечает время, если он вырос.

    Отдельной функцией, а не строчками внутри тика: это единственное место, где
    решается вопрос «пользовались обходом или нет», и его надо уметь проверить
    тестом, не поднимая весь планировщик.

    Прирост определяется тем же accumulate_traffic, что и у пиров, — он же
    переживает сброс счётчика при рестарте сервера обхода. Считаем сброс
    трафиком: байты после рестарта настоящие.
    """
    before = access.traffic_used_bytes
    access.traffic_used_bytes, access.traffic_last_raw_bytes = (
        amnezia.accumulate_traffic(
            access.traffic_used_bytes, access.traffic_last_raw_bytes, raw
        )
    )
    if access.traffic_used_bytes > before:
        access.last_seen_at = datetime.now(timezone.utc)


async def _run_checks() -> None:
    now = datetime.now(timezone.utc)

    async with session_scope() as session:

        # ── 0. Поллинг инвойсов Crypto Pay (Блок «Баланс») ───────────────────
        # Вебхуков нет: добираем оплаты, которые юзер не подтвердил кнопкой
        # «Проверить» (закрыл экран). Зачисление идемпотентно, гонка с кнопкой
        # не задваивает депозит. Делаем ДО истечения — свежие деньги могут
        # спасти подписку автопродлением в секции 1.
        # Секции изолированы try/except + rollback: сбой одной (например, 500 от
        # Crypto Pay) не должен лишать тик истечений, ретеншна и учёта трафика.
        try:
            await _poll_crypto_invoices(session)
        except Exception:
            logger.exception("Scheduler section 0 (crypto poll) failed")
            await session.rollback()

        # Платёжки опрашиваем по отдельности: 500 от одной не должна лишать
        # юзеров другой их денег до следующего тика.
        try:
            await _poll_platega_payments(session)
        except Exception:
            logger.exception("Scheduler section 0 (platega poll) failed")
            await session.rollback()

        # ── 1. Истечение подписки: отзыв ВСЕХ устройств юзера ────────────────
        # Единый гейт сервиса — срок подписки. У кого sub_expires_at <= now, отзываем
        # все активные устройства (WG-пиры + доступы обхода) и уведомляем один раз.
        # У кого устройств уже нет (отозвали на прошлом тике) — helper вернёт False,
        # повторно не уведомляем. Перед отзывом — попытка автопродления с баланса.
        try:
            expired_users = list((await session.execute(
                select(User)
                .where(User.sub_expires_at.isnot(None))
                .where(User.sub_expires_at <= now)
            )).scalars())

            touched = False
            for user in expired_users:
                if await _try_autopay(session, user):
                    touched = True
                    continue
                # Инициатор — планировщик, не человек: актора не передаём.
                # Поставить сюда tg_id владельца значило бы, что админ,
                # разбирая жалобу «я ничего не отключал», увидел бы
                # инициатором самого жалующегося.
                # Событие пишет сама revoke_devices_for_user — врезки здесь
                # больше нет, иначе на одно отключение вышло бы две строки.
                # Сколько устройств погасло, админ считает по числу строк:
                # функция пишет по строке на устройство, и счётчик в тексте
                # только врал бы про масштаб, повторяясь в каждой из них.
                if await _revoke_all_devices_for_user(
                    session, user.id,
                    reason="истекла подписка",
                ):
                    touched = True
                    await _notify(
                        user.tg_id,
                        "⏱ <b>Подписка закончилась</b> — VPN и резервное "
                        "подключение встали на паузу.\n"
                        f"Ничего не пропало: конфиги хранятся {REVOKED_RETENTION_DAYS} "
                        "дней, продлишь — все устройства включатся сами, "
                        "перенастраивать не нужно.\n"
                        "Продлить: меню → «🎫 Подписка» → «🔁 Продлить подписку».",
                    )
            if touched:
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 1 (expiry) failed")
            await session.rollback()

        # ── 1b. Предупреждения о скором истечении подписки ──────────────────
        try:
            soon_users = list((await session.execute(
                select(User)
                .where(User.sub_expires_at.isnot(None))
                .where(User.sub_expires_at > now)
            )).scalars())

            warned = False
            for user in soon_users:
                try:
                    remaining = as_utc(user.sub_expires_at) - now
                    fireable = [
                        i for i, hours in enumerate(WARN_OFFSETS_HOURS)
                        if not (user.sub_warn_flags & (1 << i))
                        and remaining <= timedelta(hours=hours)
                    ]
                    if not fireable:
                        continue
                    # Помечаем пороги всегда (чтобы не копить «долги» и не слать
                    # протухшее), само сообщение — только при включённых
                    # предупреждениях и если есть что терять (активные
                    # устройства). Одно сообщение за тик.
                    for i in fireable:
                        user.sub_warn_flags |= (1 << i)
                    warned = True
                    if user.expiry_warn_enabled and await repo.count_active_devices(session, user.id):
                        # Триальщику на суточном пороге — не сухое предупреждение,
                        # а мягкий питч с ценой: это последний момент повлиять на
                        # конверсию. Пороги общие (sub_warn_flags), дублей нет.
                        if user.is_trial and 0 in fireable:
                            from bot.services.pricing import fmt_rub, monthly_price_kopeks

                            text = (
                                "🎁 <b>Пробный период заканчивается</b> примерно через "
                                f"{_humanize_left(remaining)}.\n"
                                "Понравилось? Подписка — от "
                                # «от» — от самого дешёвого тарифа (одна
                                # позиция), а не от типового 1+1.
                                f"{fmt_rub(monthly_price_kopeks(1, 0))}/мес, все твои "
                                "устройства продолжат работать без перенастройки.\n"
                                "Продлить: меню → «🎫 Подписка» → «🔁 Продлить подписку»."
                            )
                        else:
                            text = (
                                "⏳ Подписка истекает примерно через "
                                f"{_humanize_left(remaining)}. "
                                "Продли, чтобы устройства и резервное "
                                "подключение не отключились."
                            )
                            # Сумма списания — заранее, а не постфактум: юзер
                            # должен успеть пополнить или выключить автопродление.
                            # Триальщику не пишем — он ещё ничего не покупал,
                            # ему выше идёт питч с ценой.
                            from bot.handlers.balance import autopay_forecast_line

                            forecast = autopay_forecast_line(user)
                            if forecast:
                                text += f"\n\n{forecast}"
                        await _notify(user.tg_id, text)
                except Exception:
                    logger.exception("Sub expiry-warning failed for user {}", user.id)
            if warned:
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 1b (expiry warnings) failed")
            await session.rollback()

        # ── 1c. Рука помощи застрявшим на установке ──────────────────────────
        # Юзер добавил устройство, забрал конфиг — и не передал ни байта. Это
        # не «передумал»: он уже сказал «да» и уперся в установку приложения.
        # Сам такой в поддержку не пишет — он молча уходит, и в статистике
        # выглядит как обычный отвал. Поэтому пишем первыми.
        try:
            stuck = await find_onboard_stuck_users(session, now)
            for user in stuck:
                # Метку ставим ДО отправки и не снимаем, если отправка не
                # прошла: юзер, закрывший бота, иначе собирал бы эту подсказку
                # заново каждый тик до конца подписки.
                user.onboard_help_sent_at = now
                await _notify(user.tg_id, t.onboard_help, reply_markup=support_intro_kb())
            if stuck:
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 1c (onboard help) failed")
            await session.rollback()

        # ── 2. Автоудаление давно отозванных пиров ──────────────────────────
        # Чистим строки со status=REVOKED, отозванные более REVOKED_RETENTION_DAYS
        # назад. Освобождает IP (revoked-пир держит его в БД до удаления) и не даёт
        # копиться мусору. Сравнение делаем в SQL, чтобы не спотыкаться о naive
        # datetime из SQLite (см. as_utc в utils/timefmt): обе стороны биндятся одинаково.
        try:
            cutoff = now - timedelta(days=REVOKED_RETENTION_DAYS)
            stale = list((await session.execute(
                select(Peer)
                .where(Peer.status == PeerStatus.REVOKED)
                .where(Peer.revoked_at.isnot(None))
                .where(Peer.revoked_at < cutoff)
            )).scalars())

            if stale:
                await purge_stale_peers(session, stale)
                # Фиксируем удаления сразу — как и отзывы выше, чтобы поздний сбой
                # в секции трафика их не откатил.
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 2 (stale peers) failed")
            await session.rollback()

        # ── 2a. Автоудаление давно отозванных wdtt-доступов ─────────────────
        # Симметрично пирам: REVOKED-строки ждут ревайва retention-срок, затем
        # удаляются. Пароль с сервера снят ещё при отзыве; на случай, если тот
        # SSH тогда не прошёл, — best-effort снимаем повторно (идемпотентно),
        # а при неудачном коннекте строку оставляем до следующего тика.
        try:
            stale_wdtt = list((await session.execute(
                select(WdttAccess)
                .where(WdttAccess.status == PeerStatus.REVOKED)
                .where(WdttAccess.revoked_at.isnot(None))
                .where(WdttAccess.revoked_at < cutoff)
            )).scalars())

            if stale_wdtt:
                await purge_stale_wdtt(session, stale_wdtt)
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 2a (stale wdtt) failed")
            await session.rollback()

        # ── 2b. Зомби-устройства ─────────────────────────────────────────────
        # REVOKED-устройство, у которого retention уже удалил все пиры и обходы,
        # восстанавливать нечем — убираем строку, чтобы не висела в списке 🚫.
        try:
            zombies = list((await session.execute(
                select(Device)
                .where(Device.status == PeerStatus.REVOKED)
                .where(~select(Peer.id).where(Peer.device_id == Device.id).exists())
                .where(~select(WdttAccess.id).where(WdttAccess.device_id == Device.id).exists())
            )).scalars())
            if zombies:
                for d in zombies:
                    await session.delete(d)
                    logger.info("Auto-deleted zombie revoked device {} ({})", d.id, d.label)
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 2b (zombie devices) failed")
            await session.rollback()

        # ── 2c. Чистка старых маршрутов сапорт-чата ─────────────────────────
        # Пары «сообщение юзера ↔ копия у админа» старше 30 дней: реплай на них
        # уже не доставится (support_route_lost), держать строки незачем.
        try:
            purged = await repo.purge_old_support_routes(session, days=REVOKED_RETENTION_DAYS)
            if purged:
                await session.commit()
                logger.info("Purged {} old support routes", purged)
        except Exception:
            logger.exception("Scheduler section 2c (support routes) failed")
            await session.rollback()

        # ── 2d. Конец грейса после переезда конфига (Этап C) ─────────────────
        # Переехавший конфиг сутки работает со старого сервера, чтобы юзер успел
        # заменить файл в приложении. Сутки вышли — снимаем его с VPS и метим
        # REVOKED; дальше строку подберёт обычный ретеншн (секция 2). Изоляция
        # та же, что у соседей: свой try/except + rollback.
        try:
            from bot.services import relocate as relocate_svc

            expired_moved = await relocate_svc.expire_grace_peers(session, now)
            if expired_moved:
                await session.commit()
                logger.info("Grace ended for {} moved peer(s)", len(expired_moved))
        except Exception:
            logger.exception("Scheduler section 2d (moved peers grace) failed")
            await session.rollback()

        # ── 3. Учёт трафика (накопление по пирам) ───────────────────────────
        # Копим трафик для ВСЕХ активных пиров, чтобы счётчик пережил ребут сервера.
        # Лимит теперь на ПОДПИСКУ (см. 3b), а не на отдельный пир.
        try:
            active = list((await session.execute(
                select(Peer).where(Peer.status == PeerStatus.ACTIVE)
            )).scalars())

            if active:
                by_server: dict[int, list[Peer]] = {}
                for p in active:
                    by_server.setdefault(p.server_id, []).append(p)

                for server_id, peers in by_server.items():
                    server = await repo.get_server(session, server_id)
                    if not server:
                        continue
                    try:
                        async with SSHClient(repo.creds_from_server(server)) as ssh:
                            traffic_list = await amnezia.get_peer_traffic(ssh)
                    except SSHError as exc:
                        logger.warning("Traffic check SSH error server {}: {}", server_id, exc)
                        continue

                    traffic_map = {ti.public_key: ti for ti in traffic_list}
                    for peer in peers:
                        ti = traffic_map.get(peer.public_key)
                        if ti is None:
                            continue
                        raw = ti.rx_bytes + ti.tx_bytes
                        peer.traffic_used_bytes, peer.traffic_last_raw_bytes = (
                            amnezia.accumulate_traffic(
                                peer.traffic_used_bytes, peer.traffic_last_raw_bytes, raw
                            )
                        )
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 3 (peer traffic) failed")
            await session.rollback()

        # ── 3a. Учёт трафика обхода БС (wdtt) ───────────────────────────────
        # wdtt-сервер сам считает Up/DownBytes по паролю; берём их через `ctl list`
        # и копим на WdttAccess (с защитой от сброса, как у пиров). Идёт в лимит
        # подписки. Группируем активные доступы по серверу — один SSH на сервер.
        try:
            wdtt_active = list((await session.execute(
                select(WdttAccess).where(WdttAccess.status == PeerStatus.ACTIVE)
            )).scalars())
            if wdtt_active:
                by_srv_w: dict[int, list[WdttAccess]] = {}
                for a in wdtt_active:
                    by_srv_w.setdefault(a.server_id, []).append(a)
                for server_id, accs in by_srv_w.items():
                    server = await repo.get_server(session, server_id)
                    if not server:
                        continue
                    try:
                        async with SSHClient(repo.creds_from_server(server)) as ssh:
                            rows = await wdtt_svc.list_accesses(
                                ssh, binary=settings.wdtt_binary_path
                            )
                    except SSHError as exc:
                        logger.warning("Wdtt traffic list SSH error server {}: {}", server_id, exc)
                        continue
                    by_pw = {r.get("password"): r for r in rows}
                    for acc in accs:
                        r = by_pw.get(decrypt(acc.password_enc))
                        if r is None:
                            continue
                        apply_wdtt_traffic(
                            acc,
                            raw=int(r.get("down_bytes", 0)) + int(r.get("up_bytes", 0)),
                        )
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 3a (wdtt traffic) failed")
            await session.rollback()

        # ── 3b. Лимит трафика на ПОДПИСКУ ───────────────────────────────────
        # Расход считается суммарно по юзеру за период (Σ пиров − base). Превысил
        # заданный лимит → отзываем все устройства (как истечение срока) + уведомляем.
        try:
            capped_users = list((await session.execute(
                select(User).where(User.sub_traffic_limit_bytes.isnot(None))
            )).scalars())

            limit_touched = False
            for user in capped_users:
                used = await repo.sub_traffic_used(session, user)
                if used < (user.sub_traffic_limit_bytes or 0):
                    continue
                # Инициатор — планировщик, не человек: актора не передаём.
                # Причина обязана отличаться от «истёк срок»: это два разных
                # разговора с юзером — там надо продлить срок, тут лимит
                # выбран ВНУТРИ уже оплаченного периода. Цифры те же, что
                # ушли юзеру в уведомлении ниже, — админ в журнале видит
                # ровно то, что видел человек. Пишет саму строку функция
                # отзыва; врезка отсюда убрана, чтобы не задваивать событие.
                if await _revoke_all_devices_for_user(
                    session, user.id,
                    reason=(
                        "выбран лимит трафика подписки "
                        f"({amnezia.fmt_bytes(used)} из "
                        f"{amnezia.fmt_bytes(user.sub_traffic_limit_bytes)})"
                    ),
                ):
                    limit_touched = True
                    logger.info("Auto-revoked user {} devices (traffic limit)", user.id)
                    await _notify(
                        user.tg_id,
                        f"📊 <b>Трафик подписки закончился</b> "
                        f"({amnezia.fmt_bytes(used)} из "
                        f"{amnezia.fmt_bytes(user.sub_traffic_limit_bytes)}) — "
                        "устройства встали на паузу.\n"
                        "Счётчик обнулится при продлении на новый срок. Продлить: "
                        "меню → «🎫 Подписка». Нужно больше трафика — напиши "
                        "в поддержку.",
                    )
            if limit_touched:
                await session.commit()
        except Exception:
            logger.exception("Scheduler section 3b (traffic limit) failed")
            await session.rollback()

        # ── 3c. Ретеншн журнала действий ─────────────────────────────────────
        # Держим журнал не длиннее audit_retention_days (0 = хранить вечно).
        # Идёт ПОСЛЕДНЕЙ: чистка — самое необязательное дело тика, её сбой не
        # должен стоять на пути отзыва по истечению, автопродления и учёта
        # трафика. Изоляция та же, что у соседей: try/except + rollback.
        try:
            await _cleanup_audit(session)
            await session.commit()
        except Exception:
            logger.exception("Scheduler section 3c (audit retention) failed")
            await session.rollback()


async def run() -> None:
    """Запускать как asyncio.create_task() при старте бота."""
    from bot.services import backup as backup_svc

    logger.info("Peer limit scheduler started (interval: 5 min)")
    if backup_svc.enabled():
        logger.info("Backup enabled, will run nightly at {:02d}:00 UTC", settings.backup_hour_utc)
    else:
        logger.warning("Backup DISABLED (BACKUP_PASSWORD not set) — балансы и пиры БЕЗ ЗАЩИТЫ")

    tick_num = 0
    while True:
        await asyncio.sleep(300)
        tick_num += 1
        try:
            await _run_checks()
        except Exception:
            logger.exception("Scheduler _run_checks crashed")

        if settings.s3_enabled and (tick_num == 1 or tick_num % 6 == 0):
            try:
                from bot.services import app_mirror, s3_mirror

                if tick_num % 6 == 0:
                    async with session_scope() as s3_session:
                        await s3_mirror.sync_all_subscriptions(s3_session)

                updated_app_tag = await app_mirror.sync_android_app_mirror()
                if updated_app_tag and app_mirror.should_notify_release(updated_app_tag):
                    for admin_id in settings.admin_ids:
                        await _notify(
                            admin_id,
                            f"📲 <b>S3-зеркало Moschata VPN обновлено до {ui.safe(updated_app_tag)}</b>",
                        )
                    app_mirror.mark_release_notified(updated_app_tag)
            except Exception:
                logger.exception("Scheduler S3 periodic sync failed")

        # ── 4. Ночной бэкап ──────────────────────────────────────────────────
        # Раз в день в backup_hour_utc отправляем админам зашифрованный tar
        # (БД + .env). Маркер-файл last_backup_date.txt переживает рестарт.
        try:
            now = datetime.now(timezone.utc)
            if backup_svc.nightly_due(now):
                logger.info("Starting nightly backup")
                try:
                    filename = await backup_svc.send_backup_to_admins()
                except Exception as exc:
                    logger.exception("Nightly backup failed")
                    # Молчащий бэкап — классический способ однажды потерять всё:
                    # в логи никто не смотрит, а файл просто перестаёт приходить.
                    # Текстовую тревогу шлём один раз за ночь и ОТДЕЛЬНЫМ
                    # сообщением: она пролезет даже тогда, когда не пролезает сам
                    # архив (например, база переросла лимит Telegram в 50 МБ —
                    # самая вероятная причина постоянного отказа).
                    if backup_svc.mark_attempt(now):
                        left = backup_svc.MAX_ATTEMPTS_PER_DAY - 1
                        for admin_id in settings.admin_ids:
                            await _notify(
                                admin_id,
                                "⚠️ <b>Ночной бэкап не ушёл</b>\n"
                                f"<code>{ui.safe(str(exc)[:200])}</code>\n\n"
                                f"Попробую ещё {left} раз(а) сегодня. "
                                "Если бэкапов нет несколько дней — проверь "
                                "размер базы: Telegram не принимает файлы "
                                "больше 50 МБ.",
                            )
                else:
                    backup_svc.mark_done(now)
                    logger.info("Nightly backup sent: {}", filename)
        except Exception:
            logger.exception("Nightly backup section failed")

        # ── 5. Проверка живости ссылок на обход-приложения ──────────────────
        # Раз в linkcheck_interval_days дней курлим ссылки из wdtt._PLATFORMS
        # (GitHub-релизы, TestFlight). Сломанные — алертом админам; всё живо —
        # молчим. Маркер ставим и при проблемах: алерт уже ушёл, долбить
        # каждые 5 минут не надо.
        try:
            from bot.services import linkcheck as linkcheck_svc

            now = datetime.now(timezone.utc)
            if linkcheck_svc.due(now):
                problems = await linkcheck_svc.run_check()
                linkcheck_svc.mark_done(now)
                if problems:
                    await linkcheck_svc.notify_admins(problems)
                logger.info("Linkcheck done: {} problem(s)", len(problems))
        except Exception:
            logger.exception("Linkcheck failed")

        # ── 6. Тревоги о состоянии серверов (этап 2B) ────────────────────────
        # Раз в health_interval_minutes обходим серверы по SSH: упавшие службы,
        # диск, память, сосед по железу, потери пакетов, самобан. Пишет админам
        # только когда что-то сломалось, и отдельно — когда отпустило.
        # Своя сессия: обход длинный (SSH к каждому серверу), а держать сессию
        # тика открытой всё это время незачем.
        try:
            from bot.services import health as health_svc

            now = datetime.now(timezone.utc)
            if health_svc.due(now):
                async with session_scope() as session:
                    await health_svc.run_round(session)
        except Exception:
            logger.exception("Health round failed")
