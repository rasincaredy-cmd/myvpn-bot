from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from bot.db.base import Base


class ServerStatus(StrEnum):
    PENDING = "pending"
    INSTALLING = "installing"
    READY = "ready"
    FAILED = "failed"


class PeerStatus(StrEnum):
    ACTIVE = "active"
    REVOKED = "revoked"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    full_name: Mapped[str | None] = mapped_column(String(256))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Предупреждать пользователя о скором истечении его конфигов (можно выключить).
    expiry_warn_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Когда юзер принял условия (экран согласия при первом входе).
    # NULL — либо ещё не принял, либо пользовался ботом до появления экрана:
    # таких не трогаем, гейт только для новых. Колонку добавляет автомиграция
    # ALTER TABLE ADD COLUMN, поэтому она nullable и без REFERENCES.
    terms_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # Когда юзеру отправили руку помощи «конфиг забрал, но так и не подключился»
    # (планировщик, секция 1c). NULL = ещё не отправляли. Дата, а не флаг: по ней
    # видно, когда именно человек застрял, — а это единственная точка воронки,
    # где юзер уже дошёл до конфига и всё равно не поехал. Шлём ОДИН раз за всю
    # жизнь аккаунта: не подключился и после подсказки — это уже не «не понял»,
    # и вторым сообщением мы бы просто надоедали.
    onboard_help_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    # --- Подписка (Блок 9) ---
    # Лимит устройств у юзера. server_default="2" → существующие юзеры при миграции
    # получают 2 (грандфазер). Новым ставим триал в get_or_create_user.
    sub_max_devices: Mapped[int] = mapped_column(
        Integer, default=2, server_default="2", nullable=False
    )
    # Срок подписки. NULL = без ограничения по времени (грандфазер/бессрочно).
    # Единый таймер сервиса: истёк → планировщик отзывает ВСЕ устройства юзера.
    sub_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Лимит трафика на подписку (не на пир). NULL = безлимит. Расход считается
    # суммарно по всем пирам юзера за текущий период:
    #   расход_периода = Σ(peer.traffic_used_bytes) − sub_traffic_base_bytes.
    # base — снимок суммарного трафика на начало периода; сбрасывается при продлении.
    sub_traffic_limit_bytes: Mapped[int | None] = mapped_column(BigInteger)
    sub_traffic_base_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    # Лимит активных доступов обхода БС у юзера (по умолчанию 2).
    sub_max_bypass: Mapped[int] = mapped_column(
        Integer, default=2, server_default="2", nullable=False
    )
    # Триал vs платная подписка. Новый юзер = триал (лимит трафика/срок из конфига);
    # как только админ задаёт срок подписки — снимаем флаг (становится платным).
    is_trial: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    # Битовая маска отправленных предупреждений о скором истечении ПОДПИСКИ
    # (биты = scheduler.WARN_OFFSETS_HOURS). Сбрасывается при продлении срока.
    sub_warn_flags: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # На сколько месяцев юзер покупал подписку в последний раз — чтобы
    # автопродление брало тот же срок (и ту же скидку за срок), а не всегда
    # месяц. Пишется ТОЛЬКО при покупке с баланса. NULL = неизвестно: юзер
    # покупал до появления поля или срок выставил админ вручную — таким
    # автопродление даёт месяц, как раньше.
    sub_term_months: Mapped[int | None] = mapped_column(Integer)

    # ── Блок «Баланс» ────────────────────────────────────────────────────
    # Баланс в КОПЕЙКАХ (никаких float у денег). Меняется ТОЛЬКО через
    # repo.add_balance_tx — она же пишет строку журнала balance_txs.
    balance_kopeks: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    # Кто привёл (users.id). Ставится один раз при ПЕРВОМ /start по реф-ссылке;
    # без FK-констрейнта — SQLite ADD COLUMN на живой базе не умеет REFERENCES.
    referrer_id: Mapped[int | None] = mapped_column(Integer)
    # Именная реферальная ссылка: `?start=ref_vlad` вместо `?start=ref_7`
    # (20.08.2026). Влад распространяет её на форумах, и номер строки в базе
    # выглядит там мусором. Nullable: код выдаётся при первом заходе в раздел,
    # а старым юзерам колонку добавит авто-миграция пустой.
    ref_code: Mapped[str | None] = mapped_column(String(32), index=True, unique=True)
    # Персональный токен подписки для клиентов Amnezia Clean / Moschata VPN Android / V2Ray:
    # URL вида https://host/sub/<sub_token>
    sub_token: Mapped[str | None] = mapped_column(String(64), index=True, unique=True)
    # Автопродление при истечении: если хватает баланса — планировщик списывает
    # месяц текущего тарифа вместо отзыва устройств. Юзер может выключить.
    autopay: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    # «Друг» (Блок «Ревизия»): видит и получает конфиги с приватных серверов
    # (Server.is_private). Ставит админ в карточке юзера.
    is_vip: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # «Служебный» (этап D): свои люди и проверяющие из статистики исключаются —
    # тесты владельца и бесплатные друзья не должны выдавать себя за продажи.
    # Отдельно от is_vip намеренно: «друг» — это доступ к приватным серверам, и
    # друг однажды может ещё и платить; смешаешь — спрячешь настоящие деньги.
    is_staff: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )

    peers: Mapped[list["Peer"]] = relationship(back_populates="user")


class Server(Base):
    """VPN-сервер, к которому бот подключается по SSH и где стоит AmneziaWG."""

    __tablename__ = "servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64))
    host: Mapped[str] = mapped_column(String(255))
    ssh_port: Mapped[int] = mapped_column(Integer, default=22)
    ssh_user: Mapped[str] = mapped_column(String(64), default="root")

    # Зашифрованные креды (Fernet). Не логировать, не показывать пользователю.
    ssh_password_enc: Mapped[bytes | None] = mapped_column()
    ssh_key_enc: Mapped[bytes | None] = mapped_column()
    ssh_key_passphrase_enc: Mapped[bytes | None] = mapped_column()

    wg_port: Mapped[int] = mapped_column(Integer)
    wg_interface: Mapped[str] = mapped_column(String(32), default="awg0")
    wg_subnet: Mapped[str] = mapped_column(String(32), default="10.8.0.0/24")

    # Серверные данные AmneziaWG (нужны для генерации peer-конфигов).
    server_public_key: Mapped[str | None] = mapped_column(String(64))
    server_endpoint: Mapped[str | None] = mapped_column(String(255))

    # Параметры обфускации AmneziaWG (Jc/Jmin/Jmax/S1/S2/H1..H4).
    awg_params_json: Mapped[str | None] = mapped_column(Text)

    status: Mapped[ServerStatus] = mapped_column(
        String(16), default=ServerStatus.PENDING
    )
    last_error: Mapped[str | None] = mapped_column(Text)

    # owner_tg_id — кем сервер установлен. С Блока 8 это лишь пометка: серверы —
    # общий пул сервиса, любой админ управляет всеми (владения больше нет).
    owner_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Локация (Блок 8): страна с флагом для витрины «🌍 Локации», напр. «🇩🇪 Германия».
    # NULL — не задана (показываем имя сервера как fallback).
    location: Mapped[str | None] = mapped_column(String(64))

    # DNS для выдаваемых конфигов. NULL → дефолт (1.1.1.1, 1.0.0.1). Меняется в
    # карточке сервера; влияет на новые конфиги (build_peer_conf).
    dns: Mapped[str | None] = mapped_column(String(128))

    # Обход белых списков (wdtt / proxy-turn-vk): включён ли демон на этом сервере
    # и его порты "dtls,wg,tun". Выдача wdtt-доступов доступна только при wdtt_enabled.
    wdtt_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    wdtt_ports: Mapped[str | None] = mapped_column(
        String(32), default="56000,56001,9000"
    )
    # Ёмкость обхода: максимум АКТИВНЫХ wdtt-доступов на сервере. NULL — без
    # лимита, 0 — новая выдача закрыта (существующие доступы продолжают жить).
    # Заполненный сервер не предлагается юзерам при создании доступа.
    wdtt_max_accesses: Mapped[int | None] = mapped_column(Integer)

    # Ёмкость по VPN-конфигам (Этап C): максимум АКТИВНЫХ пиров на сервере.
    # NULL — без лимита, 0 — новая выдача закрыта (выданные конфиги продолжают
    # работать). Цифру ставит админ руками: живую нагрузку не меряем, иначе
    # выбор сервера у юзера плавал бы от часа к часу. Действует ВЕЗДЕ, где
    # создаётся пир, — и при переезде, и при выдаче нового устройства: потолок,
    # который обходится кнопкой «добавить устройство», не потолок.
    max_peers: Mapped[int | None] = mapped_column(Integer)

    # Приватный сервер (Блок «Ревизия»): виден и выдаётся только админам и
    # юзерам-«друзьям» (User.is_vip). Уже выданные конфиги обычных юзеров при
    # включении приватности НЕ отзываются — закрывается только новая выдача.
    is_private: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )

    peers: Mapped[list["Peer"]] = relationship(
        back_populates="server", cascade="all, delete-orphan"
    )


class Peer(Base):
    """Клиентский peer на конкретном сервере, выданный конкретному Telegram-юзеру."""

    __tablename__ = "peers"
    __table_args__ = (
        UniqueConstraint("server_id", "ip", name="uq_peer_server_ip"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(
        ForeignKey("servers.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Устройство, к которому относится пир (Блок 9). NULL — легаси-пиры до миграции.
    # ВНИМАНИЕ, тройное расхождение (см. README, раздел про PRAGMA foreign_keys):
    # 1) FK нигде не enforce'ится — PRAGMA foreign_keys выключен намеренно;
    # 2) в проде этого FK нет и в DDL — колонку добавила миграция ALTER TABLE
    #    ADD COLUMN, а она REFERENCES не переносит (в новых базах из create_all —
    #    есть); 3) реальное поведение задаёт repo.delete_device: он пиры УДАЛЯЕТ,
    # а не зануляет. Строка ниже — декларация ради полноты модели, не контракт.
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), index=True
    )

    label: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str] = mapped_column(String(64))
    public_key: Mapped[str] = mapped_column(String(64))

    # Приватник peer'а нужен для регенерации конфига позже — храним зашифрованным.
    private_key_enc: Mapped[bytes] = mapped_column()

    status: Mapped[PeerStatus] = mapped_column(String(16), default=PeerStatus.ACTIVE)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at:           Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    traffic_limit_bytes:  Mapped[int | None]       = mapped_column(BigInteger)

    # Учёт трафика с защитой от сброса счётчика awg (ребут / awg-quick down-up).
    # traffic_used_bytes     — накопленный трафик (rx+tx) за всё время пира;
    # traffic_last_raw_bytes — последнее сырое показание awg, чтобы считать дельту.
    traffic_used_bytes:     Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    traffic_last_raw_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )

    # Битовая маска уже отправленных предупреждений об истечении.
    # Биты соответствуют порогам scheduler.WARN_OFFSETS_HOURS (бит 0 = 24ч, бит 1 = 1ч).
    # Сбрасывается при смене срока действия пира.
    expiry_warn_flags: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )

    # Переезд конфига на другой сервер (Этап C). Бесшовного переезда не бывает:
    # у нового сервера свой публичный ключ и адрес, файл в приложении юзер
    # обязан заменить. Поэтому старый пир не гасится сразу, а доживает сутки:
    # grace_until — момент, когда планировщик снимет его с сервера. Поле
    # остаётся заполненным и ПОСЛЕ снятия: по нему ревайв узнаёт, что этот
    # конфиг переехал, и не поднимает его обратно при продлении подписки.
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Когда ЭТОТ конфиг появился в результате переезда (у обычных пиров NULL).
    # На нём держится ограничение «переезжать не чаще раза в сутки»: иначе
    # серверы дёргали бы каждые пять минут.
    moved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    server: Mapped[Server] = relationship(back_populates="peers")
    user: Mapped[User] = relationship(back_populates="peers")


class Device(Base):
    """Устройство пользователя (Блок 9) — единица, которую лимитирует подписка.

    Группирует конфиги: сейчас (1 сервер) это один WG-пир; при мультилокации —
    по пиру на локацию. Доступы обхода БС (WdttAccess) привязываются к устройству
    отдельно, по кнопке, с выбором сервера.
    """

    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    label: Mapped[str] = mapped_column(String(64))
    status: Mapped[PeerStatus] = mapped_column(String(16), default=PeerStatus.ACTIVE)
    # Персональный токен подписки конкретного устройства (/sub/<device_sub_token>)
    sub_token: Mapped[str | None] = mapped_column(String(64), index=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


# Модель Invite удалена 20.08.2026 вместе с самой механикой одноразовых
# ссылок (решение Влада). Таблица `invites` в БОЕВОЙ базе оставлена как
# есть: там история шести погашенных инвайтов, а сносить данные ради
# чистоты схемы — плохой размен.

class WdttAccess(Base):
    """Доступ обхода белых списков (wdtt): пароль на wdtt-сервере + wdtt://-ссылка.

    В отличие от Peer, WG-ключи/IP генерит сам wdtt-сервер при первом коннекте,
    поэтому здесь храним только выданную ссылку (с паролем) и сам пароль — оба
    зашифрованы Fernet, т.к. это секреты.
    """

    __tablename__ = "wdtt_accesses"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    server_id: Mapped[int] = mapped_column(
        ForeignKey("servers.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Устройство, к которому привязан доступ обхода (Блок 9). NULL — легаси.
    # То же расхождение, что у Peer.device_id: FK не enforce'ится, в проде его
    # нет в DDL, а удаление делает repo.delete_device явным DELETE.
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"), index=True
    )
    label: Mapped[str] = mapped_column(String(64))
    # Платформа доступа (android/ios/pc) — показываем в карточке. NULL — легаси.
    platform: Mapped[str | None] = mapped_column(String(16))
    # Транспорт резервного подключения: 'vk' (qWDTT/VK звонки) или 'yandex' (OpenFlux/Яндекс.Документы)
    transport: Mapped[str | None] = mapped_column(String(16), default="vk", server_default="'vk'")
    # Чья VK-ссылка или документ зашит в доступ: True — своя ссылка юзера, False — сервисная
    # из конфига. NULL — доступы, выданные до появления флага (не знаем).
    # Саму ссылку не храним: она внутри uri_enc, а тут нужен только ответ
    # «свой или сервиса» для поддержки.
    vk_own: Mapped[bool | None] = mapped_column(Boolean)

    # Fernet-шифрование: ссылка содержит пароль-секрет. Не логировать, не показывать сырыми.
    uri_enc: Mapped[bytes] = mapped_column()
    password_enc: Mapped[bytes] = mapped_column()

    status: Mapped[PeerStatus] = mapped_column(String(16), default=PeerStatus.ACTIVE)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Учёт трафика обхода: wdtt-сервер сам считает Up/DownBytes по паролю и отдаёт
    # их в `ctl list`. Копим с защитой от сброса (как у Peer) — идёт в лимит подписки.
    traffic_used_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )
    traffic_last_raw_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0", nullable=False
    )

    # Когда планировщик в последний раз увидел ПРИРОСТ трафика. Сервер обхода
    # времени последнего контакта не отдаёт вовсе, поэтому «пользовались» мы
    # выводим из роста счётчиков — точность равна периоду тика (5 мин).
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Битовая маска отправленных предупреждений об истечении (как у Peer).
    expiry_warn_flags: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )


class SupportMsg(Base):
    """Маршрут сапорт-чата (Блок «Сапорт-чат»). Одна строка связывает сообщение
    в чате юзера с сообщением в чате админа — в ОБЕ стороны:

    • юзер написал в поддержку → копия у админа: реплай админа на неё по
      (admin_tg_id, admin_msg_id) находит юзера и его исходное сообщение;
    • ответ поддержки доставлен юзеру → реплай юзера на него по
      (user_tg_id, user_msg_id) уходит обратно в поддержку без режима диалога.

    Старые строки чистит планировщик (retention 30 дней, как у пиров)."""

    __tablename__ = "support_msgs"
    __table_args__ = (
        Index("ix_support_admin_msg", "admin_tg_id", "admin_msg_id"),
        Index("ix_support_user_msg", "user_tg_id", "user_msg_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Денормализованный tg_id юзера: доставка не требует джойна с users.
    user_tg_id: Mapped[int] = mapped_column(BigInteger)
    # Сообщение в чате юзера (его вопрос ИЛИ доставленный ему ответ поддержки).
    user_msg_id: Mapped[int] = mapped_column(Integer)
    admin_tg_id: Mapped[int] = mapped_column(BigInteger)
    # Сообщение в чате админа (копия вопроса ИЛИ его собственный ответ).
    admin_msg_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class BalanceTx(Base):
    """Журнал движения баланса (Блок «Баланс»). Каждая смена User.balance_kopeks —
    строка здесь (repo.add_balance_tx — единственная точка входа). Сумма со знаком:
    + пополнение/награда, − списание."""

    __tablename__ = "balance_txs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    amount_kopeks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # deposit — пополнение через Crypto Pay; charge — оплата подписки;
    # ref — реф-награда с пополнения реферала; admin — ручная правка админом.
    kind: Mapped[str] = mapped_column(String(16), index=True)
    note: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class CryptoInvoice(Base):
    """Инвойс Crypto Pay (@CryptoBot) на пополнение баланса. Статус меняется
    поллингом планировщика или кнопкой «Проверить оплату»; зачисление — строго
    через billing.apply_paid_invoice (идемпотентно)."""

    __tablename__ = "crypto_invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # ID инвойса на стороне Crypto Pay.
    invoice_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    amount_kopeks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(  # active | paid | expired
        String(16), default="active", server_default="'active'", nullable=False
    )
    url: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlategaPayment(Base):
    """Счёт Platega на пополнение баланса (карта/СБП/крипта одной формой).

    Отдельно от CryptoInvoice: там id счёта числовой и свой набор статусов, а
    здесь id — UUID провайдера. Статус меняется поллингом планировщика или
    кнопкой «Проверить»; зачисление — строго через billing.apply_paid_platega
    (идемпотентно).

    Юзер и сумма берутся ИЗ ЭТОЙ строки, а не из ответа провайдера: по чужому
    id их API отдаёт чужие транзакции, и доверять ответу как источнику правды
    нельзя.
    """

    __tablename__ = "platega_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # UUID транзакции на стороне Platega.
    transaction_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    amount_kopeks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(  # pending | paid | canceled
        String(16), default="pending", server_default="'pending'", nullable=False
    )
    url: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StarPayment(Base):
    """Оплата звёздами Telegram. Хранится ради двух вещей: защиты от двойного
    зачисления (Telegram может доставить событие оплаты повторно) и возврата —
    charge_id это единственное, чем звёзды возвращаются юзеру.

    Первичный ключ — сам charge_id, а не суррогатный id: идемпотентность тогда
    держится базой, а не аккуратностью вызывающего."""

    __tablename__ = "star_payments"

    charge_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Сколько зачислили на баланс и сколько звёзд за это отдал юзер: курс и
    # наценка со временем поменяются, а по старой строке должно быть видно,
    # сколько звёзд возвращать.
    amount_kopeks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stars: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AuditAction(StrEnum):
    """Коды событий журнала. Значение пишется в базу — не переименовывать
    задним числом, иначе старые записи потеряют смысл."""

    # Деньги
    BALANCE_TOPUP = "balance_topup"        # пополнение (крипта/платёжка)
    BALANCE_CHARGE = "balance_charge"      # списание за подписку
    REFERRAL_REWARD = "referral_reward"    # начисление пригласившему
    ADMIN_CREDIT = "admin_credit"          # ручное начисление админом

    # Доступ
    CONFIG_ISSUED = "config_issued"        # выдан конфиг
    CONFIG_REVOKED = "config_revoked"      # конфиг отозван
    CONFIG_REVIVED = "config_revived"      # конфиг ожил после оплаты
    CONFIG_MOVED = "config_moved"          # конфиг переехал на другой сервер
    WDTT_UNBOUND = "wdtt_unbound"          # обход отвязан от устройства
    SUB_GRANTED = "sub_granted"            # подписка выдана админом
    SUB_REVOKED = "sub_revoked"            # админ отключил подписку
    USER_BLOCKED = "user_blocked"
    USER_UNBLOCKED = "user_unblocked"

    # Админское
    TARIFF_CHANGED = "tariff_changed"      # админ поменял тариф юзеру
    USER_WIPED = "user_wiped"              # стирание юзера

    # Серверное
    SERVER_DOWN = "server_down"
    SERVER_UP = "server_up"


class AuditLog(Base):
    """Журнал важных действий: деньги, доступ, админские операции, серверы.

    Пишется в той же транзакции, что и само действие, — если действие
    откатилось, записи о нём не остаётся. Читает только админ.
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    # Кто сделал. NULL — сделал бот сам (планировщик, автопродление).
    actor_tg_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    actor_is_admin: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )

    action: Mapped[AuditAction] = mapped_column(String(32), index=True)

    # Над кем. Хранится User.id (не tg_id) — чтобы история собиралась одним
    # запросом по карточке юзера в админке.
    target_user_id: Mapped[int | None] = mapped_column(Integer, index=True)
    # Над чем: "peer" | "device" | "wdtt" | "server" | "user" | NULL.
    target_type: Mapped[str | None] = mapped_column(String(16))
    target_id: Mapped[int | None] = mapped_column(Integer)

    # Заполняется только у денежных событий. В копейках, как и везде.
    # BigInteger — как у BalanceTx/CryptoInvoice: на Postgres обычный Integer
    # упёрся бы в ~21 млн рублей на запись, и тип разъехался бы с соседями.
    #
    # ЗНАК: сумма хранится по модулю, направление денег читается из кода события
    # (BALANCE_TOPUP/REFERRAL_REWARD — юзеру, BALANCE_CHARGE — с юзера). Это НЕ
    # как в BalanceTx, где «плюс пополнение, минус списание». Исключение —
    # ADMIN_CREDIT: админ одним кодом и начисляет, и списывает, поэтому там знак
    # значащий и брать его по модулю нельзя. Лента админки (fmt_audit_row)
    # опирается ровно на эту конвенцию.
    amount_kopeks: Mapped[int | None] = mapped_column(BigInteger)

    # Человекочитаемое пояснение для админа («Подписка 3 мес», метка устройства).
    details: Mapped[str | None] = mapped_column(Text)
