"""Тесты выдачи и форматов персонализированных подписок (/sub/{token})."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import repo
from bot.db.models import Peer, PeerStatus, Server, ServerStatus, User, WdttAccess
from bot.services import subscriptions
from bot.services.amnezia import AmneziaParams
from bot.services.crypto import encrypt


@pytest.mark.asyncio
async def test_sub_token_generation_and_lookup(session: AsyncSession) -> None:
    user = await repo.get_or_create_user(session, tg_id=999001, username="sub_test", full_name="Sub Test")
    token = await repo.get_or_create_sub_token(session, user.id)
    assert token is not None
    assert len(token) > 20

    # Повторный вызов возвращает тот же токен
    token2 = await repo.get_or_create_sub_token(session, user.id)
    assert token == token2

    # Поиск юзера по токену
    found = await repo.get_user_by_sub_token(session, token)
    assert found is not None
    assert found.id == user.id

    # Ротация токена
    new_token = await repo.rotate_sub_token(session, user.id)
    assert new_token != token
    assert await repo.get_user_by_sub_token(session, token) is None
    assert (await repo.get_user_by_sub_token(session, new_token)).id == user.id


@pytest.mark.asyncio
async def test_build_subscription_payload(session: AsyncSession) -> None:
    # 1. Создаем пользователя с активной подпиской
    user = await repo.get_or_create_user(session, tg_id=999002, username="sub_user2", full_name="User Two")
    user.sub_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    user.sub_traffic_limit_bytes = 10 * 1024**3
    user.is_trial = False
    await session.commit()

    # 2. Создаем сервер
    params = AmneziaParams(Jc=3, Jmin=40, Jmax=800, S1=0, S2=0, H1=1, H2=2, H3=3, H4=4)
    server = Server(
        name="Сервер Нидерланды",
        host="48.102.173.96",
        ssh_port=22,
        wg_port=585,
        wg_interface="awg0",
        wg_subnet="10.8.0.0/24",
        server_public_key="pubkey_server_1234567890123456789012345678=",
        server_endpoint="48.102.173.96:585",
        awg_params_json=params.to_json(),
        status=ServerStatus.READY,
        owner_tg_id=0,
        location="🇳🇱 Нидерланды",
        wdtt_enabled=True,
    )
    session.add(server)
    await session.flush()

    # 3. Добавляем пир WireGuard
    peer = Peer(
        server_id=server.id,
        user_id=user.id,
        label="Телефон",
        ip="10.8.0.2",
        public_key="pubkey_peer_123=",
        private_key_enc=encrypt("privkey_peer_123="),
        status=PeerStatus.ACTIVE,
        traffic_used_bytes=50 * 1024**2,
    )
    session.add(peer)

    # 4. Добавляем доступ обхода БС (qWDTT)
    wdtt = WdttAccess(
        server_id=server.id,
        user_id=user.id,
        label="Обход БС",
        uri_enc=encrypt("wdtt://127.0.0.1:56000:56001:9000:pass123:vk.com/call/join/xyz#Обход"),
        password_enc=encrypt("pass123"),
        status=PeerStatus.ACTIVE,
        traffic_used_bytes=10 * 1024**2,
    )
    session.add(wdtt)
    await session.commit()

    # 5. Генерируем подписку
    sub_data = await subscriptions.build_subscription_data(session, user)

    assert sub_data["is_active"] is True
    assert sub_data["subscriptionName"] == "Moschata VPN"
    assert len(sub_data["servers"]) == 1
    assert "🇳🇱 Нидерланды" in sub_data["servers"][0]["name"]
    assert "[Interface]" in sub_data["servers"][0]["config"]
    assert "Jc = 3" in sub_data["servers"][0]["config"]

    assert len(sub_data["profiles"]) == 1
    prof = sub_data["profiles"][0]
    assert "48.102.173.96:56000" in prof["peer"]
    assert prof["password"] == "pass123"
    assert prof["workers"] == 9
    assert prof["device"] == "phone"

    # 6. Проверяем форматирование ответа
    body_json, ctype_json, headers_json = subscriptions.format_subscription_response(sub_data, "json")
    assert ctype_json.startswith("application/json")
    parsed = json.loads(body_json)
    assert parsed["version"] == 1
    assert "Subscription-Userinfo" in headers_json
    assert "upload=0" in headers_json["Subscription-Userinfo"]

    # Проверяем base64
    body_b64, ctype_b64, _ = subscriptions.format_subscription_response(sub_data, "base64")
    assert ctype_b64.startswith("text/plain")
    import base64
    decoded = base64.b64decode(body_b64).decode("utf-8")
    assert "wdtt://" in decoded


@pytest.mark.asyncio
async def test_device_sub_token_generation_and_lookup(session: AsyncSession) -> None:
    user = await repo.get_or_create_user(session, tg_id=999003, username="dev_sub", full_name="Dev Sub")
    dev = await repo.create_device(session, user_id=user.id, label="Телефон")
    token = await repo.get_or_create_device_sub_token(session, dev.id)
    assert token is not None
    assert len(token) > 20

    assert await repo.get_or_create_device_sub_token(session, dev.id) == token

    found = await repo.get_device_by_sub_token(session, token)
    assert found is not None
    assert found.id == dev.id

    new_token = await repo.rotate_device_sub_token(session, dev.id)
    assert new_token != token
    assert await repo.get_device_by_sub_token(session, token) is None
    assert (await repo.get_device_by_sub_token(session, new_token)).id == dev.id


@pytest.mark.asyncio
async def test_build_device_subscription_isolation(session: AsyncSession) -> None:
    user = await repo.get_or_create_user(session, tg_id=999004, username="dev_iso", full_name="Dev Iso")
    user.sub_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    user.sub_traffic_limit_bytes = 20 * 1024**3
    user.is_trial = False
    await session.flush()

    phone = await repo.create_device(session, user_id=user.id, label="Телефон")
    pc = await repo.create_device(session, user_id=user.id, label="Комп")

    params = AmneziaParams(Jc=3, Jmin=40, Jmax=800, S1=0, S2=0, H1=1, H2=2, H3=3, H4=4)
    server = Server(
        name="Сервер Нидерланды",
        host="48.102.173.96",
        ssh_port=22,
        wg_port=585,
        wg_interface="awg0",
        wg_subnet="10.8.0.0/24",
        server_public_key="pubkey_server_1234567890123456789012345678=",
        server_endpoint="48.102.173.96:585",
        awg_params_json=params.to_json(),
        status=ServerStatus.READY,
        owner_tg_id=0,
        location="🇳🇱 Нидерланды",
        wdtt_enabled=True,
    )
    session.add(server)
    await session.flush()

    session.add_all([
        Peer(
            server_id=server.id,
            user_id=user.id,
            device_id=phone.id,
            label="Телефон",
            ip="10.8.0.10",
            public_key="pubkey_phone=",
            private_key_enc=encrypt("privkey_phone="),
            status=PeerStatus.ACTIVE,
        ),
        Peer(
            server_id=server.id,
            user_id=user.id,
            device_id=pc.id,
            label="Комп",
            ip="10.8.0.11",
            public_key="pubkey_pc=",
            private_key_enc=encrypt("privkey_pc="),
            status=PeerStatus.ACTIVE,
        ),
        WdttAccess(
            server_id=server.id,
            user_id=user.id,
            device_id=phone.id,
            label="Обход Телефон",
            uri_enc=encrypt("wdtt://127.0.0.1:56000:56001:9000:pass_p:vk.com/call/join/p#Телефон"),
            password_enc=encrypt("pass_p"),
            status=PeerStatus.ACTIVE,
        ),
        WdttAccess(
            server_id=server.id,
            user_id=user.id,
            device_id=pc.id,
            label="Обход Комп",
            uri_enc=encrypt("wdtt://127.0.0.1:56000:56001:9000:pass_pc:vk.com/call/join/c#Комп"),
            password_enc=encrypt("pass_pc"),
            status=PeerStatus.ACTIVE,
        ),
    ])
    await session.commit()

    phone_sub = await subscriptions.build_subscription_data(session, user, device=phone)
    assert phone_sub["is_active"] is True
    assert phone_sub["deviceId"] == phone.id
    assert phone_sub["deviceLabel"] == "Телефон"
    assert phone_sub["subscriptionName"] == "Moschata VPN · Телефон"
    assert len(phone_sub["servers"]) == 1
    assert "10.8.0.10" in phone_sub["servers"][0]["config"]
    assert len(phone_sub["profiles"]) == 1
    assert "Обход Телефон" in phone_sub["profiles"][0]["name"]

    # Общая подписка без device по-прежнему отдаёт оба устройства (обратная совместимость)
    full_sub = await subscriptions.build_subscription_data(session, user)
    assert full_sub["deviceId"] is None
    assert len(full_sub["servers"]) == 2
    assert len(full_sub["profiles"]) == 2

    # Отзыв устройства делает его подписку неактивной
    phone.status = PeerStatus.REVOKED
    await session.commit()
    revoked_sub = await subscriptions.build_subscription_data(session, user, device=phone)
    assert revoked_sub["is_active"] is False
@pytest.mark.asyncio
async def test_auto_issue_bypass_and_device_sub_isolation(session: AsyncSession, monkeypatch) -> None:
    from bot.handlers.devices import _auto_issue_bypass_for_device, _sub_base_url
    from bot.keyboards.inline import device_card_kb, device_sub_kb, sub_devices_pick_kb
    from bot.services import bypass_issue

    async def _fake_issue(sess, usr, *, server, device, platform="android", transport="vk", vk_hashes=None, yandex_doc=False):
        acc = WdttAccess(
            server_id=server.id,
            user_id=usr.id,
            device_id=device.id,
            label=device.label,
            uri_enc=encrypt(f"wdtt://{server.host}:56000:56001:9000:fake_pw:vk_hash#{device.label}"),
            password_enc=encrypt("fake_pw"),
            status=PeerStatus.ACTIVE,
        )
        sess.add(acc)
        await sess.flush()
        return acc, ""

    monkeypatch.setattr(bypass_issue, "issue", _fake_issue)

    user = await repo.get_or_create_user(session, tg_id=999005, username="auto_bp", full_name="Auto BP")
    user.sub_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    user.sub_max_devices = 2
    user.sub_max_bypass = 1
    await session.flush()

    server = Server(
        name="Сервер NL",
        host="48.102.173.96",
        ssh_port=22,
        wg_port=585,
        wg_interface="awg0",
        wg_subnet="10.8.0.0/24",
        server_public_key="pubkey_server_1234567890123456789012345678=",
        server_endpoint="48.102.173.96:585",
        awg_params_json=AmneziaParams(Jc=3, Jmin=40, Jmax=800, S1=0, S2=0, H1=1, H2=2, H3=3, H4=4).to_json(),
        status=ServerStatus.READY,
        owner_tg_id=0,
        location="🇳🇱 Нидерланды",
        wdtt_enabled=True,
    )
    session.add(server)
    await session.flush()

    phone = await repo.create_device(session, user_id=user.id, label="Телефон")
    pc = await repo.create_device(session, user_id=user.id, label="Комп")
    await session.flush()

    # Первое устройство получает резервное подключение автоматически
    assert await _auto_issue_bypass_for_device(session, user, phone, [server]) is True
    # Повторный вызов для того же устройства не дублирует
    assert await _auto_issue_bypass_for_device(session, user, phone, [server]) is False
    # Второе устройство при лимите 1 не ломается, а просто возвращает False
    assert await _auto_issue_bypass_for_device(session, user, pc, [server]) is False

    # Проверяем ротацию токена одного устройства — у второго токен остаётся прежним
    tok_phone = await repo.get_or_create_device_sub_token(session, phone.id)
    tok_pc = await repo.get_or_create_device_sub_token(session, pc.id)
    new_tok_phone = await repo.rotate_device_sub_token(session, phone.id)
    assert new_tok_phone != tok_phone
    assert await repo.get_or_create_device_sub_token(session, pc.id) == tok_pc

    # Проверяем, что в карточке устройства есть и подписка, и классический конфиг
    card = device_card_kb(phone.id, can_get=True, can_revoke=True, locations=[(1, "🇳🇱")], can_add_bypass=True)
    card_texts = [b.text for row in card.inline_keyboard for b in row]
    assert "🔗 Ссылка подписки" in card_texts
    assert "📥 Получить конфиг" in card_texts
    assert "⚡ Подключить резерв" in card_texts

    sub_kb = device_sub_kb(phone.id, apk_url="https://example.com/apk", info_url="https://example.com/info")
    pick_kb = sub_devices_pick_kb([(phone.id, phone.label), (pc.id, pc.label)])
    assert any("🔄 Сменить ссылку" == b.text for row in sub_kb.inline_keyboard for b in row)
    assert any("🌐 Общая ссылка (все)" == b.text for row in pick_kb.inline_keyboard for b in row)
    assert isinstance(_sub_base_url(), str)
@pytest.mark.asyncio
async def test_subscription_info_page_with_prefix_and_device(session: AsyncSession, monkeypatch) -> None:
    from aiohttp.test_utils import make_mocked_request
    from contextlib import asynccontextmanager
    from bot.config import settings
    from bot.services import subscriptions_http

    monkeypatch.setattr(settings, "s3_bucket", "")
    monkeypatch.setattr(settings, "android_app_url", "")

    user = await repo.get_or_create_user(session, tg_id=999006, username="sub_web", full_name="Sub Web")
    user.sub_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
    await session.flush()
    dev = await repo.create_device(session, user_id=user.id, label="Pixel 9")
    await session.commit()

    @asynccontextmanager
    async def _fake_scope():
        yield session

    monkeypatch.setattr(subscriptions_http, "session_scope", _fake_scope)

    req = make_mocked_request(
        "GET",
        f"/sub/{dev.sub_token}/info",
        match_info={"token": dev.sub_token},
        headers={"Host": "48.102.173.96", "X-Forwarded-Proto": "https", "X-Forwarded-Prefix": "/test"},
    )
    resp = await subscriptions_http.handle_subscription_info_page(req)
    assert resp.status == 200
    body = resp.text
    assert "Moschata VPN · Pixel 9" in body
    assert f"https://48.102.173.96/test/sub/{dev.sub_token}" in body
    assert "https://github.com/rasincaredy-cmd/moschata-vpn-android/releases/latest" in body


def test_amnezia_awg2_params_and_native_link() -> None:
    from bot.services import amnezia_native

    params = AmneziaParams(
        Jc=6, Jmin=50, Jmax=120, S1=40, S2=65,
        H1=11111, H2=22222, H3=33333, H4=44444,
        S3=24, S4=12, I1="<b 0xc00000000108><r 128>",
    )
    restored = AmneziaParams.from_json(params.to_json())
    assert restored.S3 == 24
    assert restored.S4 == 12
    assert restored.I1 == "<b 0xc00000000108><r 128>"

    block = restored.to_interface_block()
    assert "S3 = 24\n" in block
    assert "S4 = 12\n" in block
    assert "I1 = <b 0xc00000000108><r 128>\n" in block

    conf = (
        "[Interface]\n"
        "PrivateKey = AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\n"
        "Address = 10.8.0.2/32\n"
        "DNS = 1.1.1.1, 1.0.0.1\n"
        f"{block}\n"
        "[Peer]\n"
        "PublicKey = BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=\n"
        "AllowedIPs = 0.0.0.0/0, ::/0\n"
        "Endpoint = 144.31.203.169:443\n"
        "PersistentKeepalive = 25\n"
    )
    link = amnezia_native.build_vpn_link(conf=conf, name="NL AWG2", port=443)
    decoded = amnezia_native.decode_vpn_link(link)
    awg = decoded["containers"][0]["awg"]
    assert awg["port"] == "443"
    assert awg["S3"] == "24"
    assert awg["I1"] == "<b 0xc00000000108><r 128>"


def test_s3_mirror_urls_and_sigv4(monkeypatch) -> None:
    from bot.config import settings
    from bot.services import s3_mirror

    monkeypatch.setattr(settings, "s3_bucket", "moschata")
    monkeypatch.setattr(settings, "s3_access_key", "YCAJ_TEST")
    monkeypatch.setattr(settings, "s3_secret_key", "YCPf_SECRET")
    monkeypatch.setattr(settings, "s3_public_base_url", "")
    monkeypatch.setattr(settings, "android_app_url", "")

    assert settings.s3_enabled is True
    sub_url, info_url, lan_url, is_public = s3_mirror.build_sub_urls("tok123")
    assert sub_url == "https://storage.yandexcloud.net/moschata/sub/tok123.json"
    assert info_url == "https://storage.yandexcloud.net/moschata/sub/tok123.html"
    assert lan_url is None
    assert is_public is True
    assert s3_mirror.get_android_app_url() == "https://storage.yandexcloud.net/moschata/app/index.html"

    url, headers = s3_mirror.build_sigv4_headers(
        method="PUT",
        object_key="sub/tok123.json",
        payload=b'{"ok":true}',
        content_type="application/json",
    )
    assert url == "https://storage.yandexcloud.net/moschata/sub/tok123.json"
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=YCAJ_TEST/")
    assert "x-amz-date" in headers
