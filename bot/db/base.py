from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from bot.config import settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.db_url,
    echo=False,
    future=True,
)

# ВНИМАНИЕ: PRAGMA foreign_keys НАМЕРЕННО не включается — это не недосмотр.
# Стирание юзера (services/user_wipe.py) рассчитывает, что строка users уходит,
# а её REVOKED-пиры/обходы ОСТАЮТСЯ висеть: в них лежат ключи, по которым
# ретеншн планировщика повторяет SSH-снятие, если при отзыве сервер был
# недоступен. Включить FK = каскадом снести эти строки = живой пир удалённого
# юзера навсегда остаётся на VPS (бесплатный доступ, снять нечем).
# Чистка везде идёт по статусу/дате, владелец не нужен. Прежде чем включать FK,
# нужно вынести «долги перед сервером» в отдельную таблицу — см. README.

SessionMaker: async_sessionmaker[AsyncSession] = async_sessionmaker(
    engine,
    expire_on_commit=False,
    class_=AsyncSession,
)


async def init_db() -> None:
    # Импорт здесь, чтобы модели зарегистрировались в Base.metadata.
    from bot.db import models  # noqa: F401
    from bot.db.migrate import run_migrations

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all создаёт недостающие таблицы, но не колонки — добираем их.
        await run_migrations(conn)

    # Грандфазер (Блок 9): существующие активные пиры → устройства. Идемпотентно.
    # ВАЖНО: отозванные wdtt-строки на старте НЕ чистим — с Блока «Ревайв» они
    # ждут продления подписки (retention в планировщике, как у пиров).
    from loguru import logger
    from bot.db.repo import backfill_device_sub_tokens, backfill_devices
    async with session_scope() as session:
        n = await backfill_devices(session)
        n_tokens = await backfill_device_sub_tokens(session)
    if n:
        logger.info("Backfill: обёрнуто пиров в устройства: {}", n)
    if n_tokens:
        logger.info("Backfill: выдано device sub_token: {}", n_tokens)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    async with SessionMaker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
