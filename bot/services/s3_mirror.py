"""Зеркалирование персональных подписок и APK в Yandex Object Storage (S3).

Подписки заливаются как статические файлы `sub/<token>.json` и `sub/<token>.html`
в публично читаемый S3-бакет с отключённым листингом. Это даёт две ключевые вещи:
1. Подписка открывается при жёстком Белом Списке (yandexcloud.net в РФ-контуре).
2. Ссылка не привязана к IP зарубежного VPN-сервера — при переезде или смене порта
   достаточно перезалить JSON в бакет, ссылка у пользователей остаётся прежней.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import html as html_lib
from typing import Any
from urllib.parse import urlparse

import aiohttp
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.texts.ru import WINDOWS_DOWNLOAD
from bot.db import repo
from bot.db.models import Device, User
from bot.services import subscriptions

GITHUB_RELEASES_URL = "https://github.com/rasincaredy-cmd/moschata-vpn-android/releases/latest"


def get_android_app_url() -> str:
    """Публичный URL скачивания Moschata VPN (сначала явный из .env, затем S3-зеркало, иначе GitHub)."""
    if settings.android_app_url.strip():
        return settings.android_app_url.strip()
    if settings.s3_enabled:
        return f"{settings.s3_base_url}/app/index.html"
    return GITHUB_RELEASES_URL


def sub_json_url(token: str) -> str:
    return f"{settings.s3_base_url}/sub/{token}.json"


def sub_html_url(token: str) -> str:
    return f"{settings.s3_base_url}/sub/{token}.html"


def build_sub_urls(token: str) -> tuple[str, str | None, str | None, bool]:
    """Возвращает (sub_url, info_url, lan_sub_url, is_public) для выдачи в боте."""
    from bot.utils.validators import get_lan_ip, is_valid_button_url

    if settings.s3_enabled:
        url = sub_json_url(token)
        info_url = sub_html_url(token)
        return url, info_url, None, True

    base = settings.miniapp_url.rstrip("/") if settings.miniapp_url else "http://localhost:8080"
    if base.endswith("/app"):
        base = base[:-4]
    elif "/app" in base:
        base = base.replace("/app", "")
    sub_url = f"{base}/sub/{token}"
    is_public = is_valid_button_url(sub_url)
    lan_sub_url: str | None = None
    if not is_public:
        port = settings.webhook_port or 8080
        lan_sub_url = f"http://{get_lan_ip()}:{port}/sub/{token}"
    return sub_url, (f"{sub_url}/info" if is_public else None), lan_sub_url, is_public


def render_subscription_info_html(
    data: dict[str, Any],
    *,
    sub_url: str,
    apk_url: str,
    json_url: str,
) -> str:
    """Единый HTML-шаблон карточки подписки (используется и в HTTP-эндпоинте, и в S3)."""
    status_color = "#10B981" if data["is_active"] else "#EF4444"
    status_text = (
        "Активна"
        if data["is_active"]
        else ("Заблокирована" if data.get("is_blocked") else "Истекла")
    )
    limit_str = f"{data['trafficLimitMb']} МБ" if data["trafficLimitMb"] > 0 else "Безлимит"

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Moschata VPN — Подписка</title>
  <style>
    :root {{
      --bg: #090a0f;
      --card: #13151f;
      --border: #232738;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #f59e0b;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      max-width: 480px;
      width: 100%;
      padding: 32px 24px;
      box-shadow: 0 20px 40px rgba(0,0,0,0.6);
    }}
    .header {{
      display: flex;
      align-items: center;
      gap: 12px;
      margin-bottom: 24px;
    }}
    .badge {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 9999px;
      background: rgba(16, 185, 129, 0.12);
      color: {status_color};
      border: 1px solid {status_color}40;
    }}
    .title {{ font-size: 22px; font-weight: 700; }}
    .status-box {{
      background: #0d0e15;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
      margin-bottom: 20px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .row {{
      display: flex;
      justify-content: space-between;
      font-size: 14px;
    }}
    .row .label {{ color: var(--muted); }}
    .row .val {{ font-weight: 600; font-family: ui-monospace, monospace; }}
    .link-box {{
      background: #0b0c13;
      border: 1px dashed var(--border);
      border-radius: 10px;
      padding: 12px;
      font-family: ui-monospace, monospace;
      font-size: 13px;
      word-break: break-all;
      color: var(--accent);
      margin-bottom: 16px;
      user-select: all;
    }}
    .btn {{
      display: block;
      width: 100%;
      text-align: center;
      padding: 12px 16px;
      border-radius: 10px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      border: none;
      transition: all 0.15s ease;
      text-decoration: none;
    }}
    .btn-primary {{
      background: #f59e0b;
      color: #000;
      margin-bottom: 10px;
    }}
    .btn-primary:hover {{ background: #d97706; }}
    .btn-secondary {{
      background: #1f2333;
      color: var(--text);
    }}
    .btn-secondary:hover {{ background: #2b3147; }}
    .hint {{
      font-size: 12px;
      color: var(--muted);
      text-align: center;
      margin-top: 16px;
      line-height: 1.5;
    }}
  </style>
</head>
<body>
  <div class="card">
    <div class="header">
      <div style="font-size: 32px;">🦫</div>
      <div>
        <div class="title">{html_lib.escape(data.get("subscriptionName") or "Moschata VPN")}</div>
        <div class="badge">● {status_text}</div>
      </div>
    </div>

    <div class="status-box">
      <div class="row">
        <span class="label">Срок действия</span>
        <span class="val">{html_lib.escape(data['description'])}</span>
      </div>
      <div class="row">
        <span class="label">Использовано</span>
        <span class="val">{data['trafficUsedMb']} МБ / {limit_str}</span>
      </div>
      <div class="row">
        <span class="label">Локаций VPN</span>
        <span class="val">{len(data['servers'])}</span>
      </div>
      <div class="row">
        <span class="label">Резервные подключения</span>
        <span class="val">{len(data['profiles'])}</span>
      </div>
    </div>

    <div style="font-size: 13px; font-weight: 600; margin-bottom: 8px; color: var(--muted);">Ссылка подписки:</div>
    <div class="link-box" id="subUrl">{html_lib.escape(sub_url)}</div>

    <button class="btn btn-primary" onclick="copyLink()">📋 Скопировать ссылку</button>
    <a href="{WINDOWS_DOWNLOAD}" class="btn btn-secondary" style="margin-bottom: 10px;" target="_blank" rel="noreferrer noopener">💻 Скачать Moschata VPN (Windows x64)</a>
    <a href="{html_lib.escape(apk_url)}" class="btn btn-secondary" style="margin-bottom: 10px;" target="_blank" rel="noopener">📲 Скачать Moschata VPN (Android)</a>
    <a href="{html_lib.escape(json_url)}" class="btn btn-secondary">📥 Скачать конфигурацию (.json)</a>

    <div class="hint">
      <b>Для Windows x64</b> · подтвердите установку службы, откройте Moschata VPN и вставьте ссылку выше. Нажмите «Добавить подписку».<br>
      <b>Для Android:</b> установите <b>Moschata VPN</b> и добавьте подписку по ссылке.<br>
      <b>Для других устройств (iOS, macOS, Linux):</b> используйте обычные конфиги из бота или <b>Amnezia Clean</b>.
    </div>
  </div>

  <script>
    function copyLink() {{
      const text = document.getElementById('subUrl').innerText;
      navigator.clipboard.writeText(text).then(() => {{
        alert('Ссылка на подписку скопирована в буфер обмена!');
      }});
    }}
  </script>
</body>
</html>
"""


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def build_sigv4_headers(
    *,
    method: str,
    object_key: str,
    payload: bytes = b"",
    content_type: str | None = None,
    cache_control: str | None = None,
    endpoint: str | None = None,
    bucket: str | None = None,
    region: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    """Подписывает S3 PUT/DELETE-запрос по AWS Signature Version 4 (без внешних SDK)."""
    ep = (endpoint or settings.s3_endpoint).strip().rstrip("/")
    parsed = urlparse(ep)
    host = parsed.netloc
    bkt = (bucket or settings.s3_bucket).strip()
    reg = (region or settings.s3_region).strip()
    ak = (access_key or settings.s3_access_key).strip()
    sk = (secret_key or settings.s3_secret_key).strip()

    dt = now or datetime.now(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    clean_key = object_key.lstrip("/")
    canonical_uri = f"/{bkt}/{clean_key}"
    payload_hash = hashlib.sha256(payload).hexdigest()

    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = (
        f"{method}\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    scope = f"{date_stamp}/{reg}/s3/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    k_date = _hmac_sha256(("AWS4" + sk).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, reg)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers = {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if content_type:
        headers["Content-Type"] = content_type
    if cache_control:
        headers["Cache-Control"] = cache_control
    return f"{ep}{canonical_uri}", headers


_S3_MAX_ATTEMPTS = 3
_S3_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def _s3_timeout(total: float = 20.0, sock_connect: float = 5.0) -> aiohttp.ClientTimeout:
    """Таймаут S3-запросов с быстрым обрывом зависшего TCP-рукопожатия."""
    return aiohttp.ClientTimeout(total=total, sock_connect=sock_connect)


async def _s3_request_with_retry(
    *,
    method: str,
    object_key: str,
    url: str,
    headers: dict[str, str],
    ok_statuses: tuple[int, ...],
    payload: bytes | None = None,
    http_session: aiohttp.ClientSession | None = None,
    default_total_timeout: float = 20.0,
) -> bool:
    own_session = http_session is None
    client = http_session or aiohttp.ClientSession(timeout=_s3_timeout(total=default_total_timeout))
    try:
        for attempt in range(1, _S3_MAX_ATTEMPTS + 1):
            try:
                async with client.request(method, url, data=payload, headers=headers) as resp:
                    if resp.status in ok_statuses:
                        return True
                    body = await resp.text()
                    if resp.status in _S3_RETRYABLE_STATUSES and attempt < _S3_MAX_ATTEMPTS:
                        logger.debug(
                            "S3 {} {} status {} (attempt {}/{}), retrying",
                            method, object_key, resp.status, attempt, _S3_MAX_ATTEMPTS,
                        )
                    else:
                        logger.warning(
                            "S3 {} {} failed ({}): {}",
                            method, object_key, resp.status, body[:200],
                        )
                        return False
            except Exception as exc:
                if attempt < _S3_MAX_ATTEMPTS:
                    logger.debug(
                        "S3 {} {} error (attempt {}/{}): {}",
                        method, object_key, attempt, _S3_MAX_ATTEMPTS, exc,
                    )
                else:
                    logger.warning("S3 {} {} error: {}", method, object_key, exc)
                    return False
            await asyncio.sleep(0.5 * attempt)
        return False
    finally:
        if own_session:
            await client.close()


async def s3_put_bytes(
    object_key: str,
    payload: bytes,
    *,
    content_type: str,
    cache_control: str = "no-cache, max-age=60",
    http_session: aiohttp.ClientSession | None = None,
) -> bool:
    if not settings.s3_enabled:
        return False
    url, headers = build_sigv4_headers(
        method="PUT",
        object_key=object_key,
        payload=payload,
        content_type=content_type,
        cache_control=cache_control,
    )
    return await _s3_request_with_retry(
        method="PUT",
        object_key=object_key,
        url=url,
        headers=headers,
        ok_statuses=(200, 201, 204),
        payload=payload,
        http_session=http_session,
        default_total_timeout=20.0,
    )


async def s3_delete_object(
    object_key: str,
    *,
    http_session: aiohttp.ClientSession | None = None,
) -> bool:
    if not settings.s3_enabled:
        return False
    url, headers = build_sigv4_headers(method="DELETE", object_key=object_key)
    return await _s3_request_with_retry(
        method="DELETE",
        object_key=object_key,
        url=url,
        headers=headers,
        ok_statuses=(200, 202, 204, 404),
        payload=None,
        http_session=http_session,
        default_total_timeout=15.0,
    )


async def delete_subscription_token(
    token: str | None,
    *,
    http_session: aiohttp.ClientSession | None = None,
) -> None:
    if not token or not settings.s3_enabled:
        return
    clean = token.strip()
    if not clean:
        return
    await asyncio.gather(
        s3_delete_object(f"sub/{clean}.json", http_session=http_session),
        s3_delete_object(f"sub/{clean}.html", http_session=http_session),
        return_exceptions=True,
    )


async def sync_subscription_target(
    session: AsyncSession,
    user: User,
    *,
    device: Device | None = None,
    token: str | None = None,
    http_session: aiohttp.ClientSession | None = None,
) -> bool:
    if not settings.s3_enabled:
        return False
    tok = (token or (device.sub_token if device is not None else user.sub_token) or "").strip()
    if not tok:
        return False

    data = await subscriptions.build_subscription_data(session, user, device=device)
    body_json, _ctype, _hdr = subscriptions.format_subscription_response(data, requested_format="json")
    sub_url = sub_json_url(tok)
    html_text = render_subscription_info_html(
        data,
        sub_url=sub_url,
        apk_url=get_android_app_url(),
        json_url=sub_url,
    )
    own_session = http_session is None
    client = http_session or aiohttp.ClientSession(timeout=_s3_timeout())
    try:
        # Последовательно по одной keep-alive сессии: если TCP-рукопожатие
        # прошло на .json, .html уходит в тот же сокет без нового handshake.
        ok_json = await s3_put_bytes(
            f"sub/{tok}.json",
            body_json.encode("utf-8"),
            content_type="application/json; charset=utf-8",
            http_session=client,
        )
        if not ok_json:
            return False
        ok_html = await s3_put_bytes(
            f"sub/{tok}.html",
            html_text.encode("utf-8"),
            content_type="text/html; charset=utf-8",
            http_session=client,
        )
        return bool(ok_html)
    finally:
        if own_session:
            await client.close()


async def sync_user_subscriptions(
    session: AsyncSession,
    user_id: int,
    *,
    http_session: aiohttp.ClientSession | None = None,
) -> int:
    """Обновляет на S3 все подписки пользователя (общую и персональные по устройствам)."""
    if not settings.s3_enabled:
        return 0
    user = await repo.get_user_by_id(session, user_id)
    if user is None:
        return 0

    own_session = http_session is None
    client = http_session or aiohttp.ClientSession(timeout=_s3_timeout())
    synced = 0
    try:
        if user.sub_token:
            if await sync_subscription_target(session, user, device=None, token=user.sub_token, http_session=client):
                synced += 1
        devices = await repo.list_devices_for_user(session, user.id, active_only=False)
        for dev in devices:
            if dev.sub_token:
                if await sync_subscription_target(session, user, device=dev, token=dev.sub_token, http_session=client):
                    synced += 1
        return synced
    except Exception as exc:
        logger.warning("S3 sync_user_subscriptions({}) failed: {}", user_id, exc)
        return synced
    finally:
        if own_session:
            await client.close()


async def sync_device_subscription(session: AsyncSession, device_id: int) -> bool:
    if not settings.s3_enabled:
        return False
    try:
        dev = await repo.get_device(session, device_id)
        if dev is None or not dev.sub_token:
            return False
        user = await repo.get_user_by_id(session, dev.user_id)
        if user is None:
            return False
        return await sync_subscription_target(session, user, device=dev, token=dev.sub_token)
    except Exception as exc:
        logger.warning("S3 sync_device_subscription({}) failed: {}", device_id, exc)
        return False


async def sync_all_subscriptions(session: AsyncSession) -> tuple[int, int]:
    """Полный перелив всех токенов пользователей и устройств в S3. Возвращает (ok, total)."""
    if not settings.s3_enabled:
        return 0, 0
    users = list((await session.execute(select(User))).scalars())
    users_by_id = {u.id: u for u in users}
    devices = list((await session.execute(select(Device))).scalars())

    ok_count = 0
    total = 0
    async with aiohttp.ClientSession(timeout=_s3_timeout()) as client:
        for u in users:
            if u.sub_token:
                total += 1
                if await sync_subscription_target(session, u, device=None, token=u.sub_token, http_session=client):
                    ok_count += 1
        for d in devices:
            if not d.sub_token:
                continue
            u = users_by_id.get(d.user_id)
            if u is None:
                continue
            total += 1
            if await sync_subscription_target(session, u, device=d, token=d.sub_token, http_session=client):
                ok_count += 1
    logger.info("S3 sync_all_subscriptions: {}/{} synced", ok_count, total)
    return ok_count, total
