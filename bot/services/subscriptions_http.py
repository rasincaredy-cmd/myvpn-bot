"""HTTP-эндпоинты для отдачи ссылок на подписки (/sub/{token})."""
from __future__ import annotations

import io
import qrcode
from aiohttp import web
from loguru import logger

from bot.db.base import session_scope
from bot.db import repo
from bot.services import s3_mirror, subscriptions


async def _resolve_subscription_target(session, token: str):
    """Ищет сначала персональный токен устройства, затем общий токен пользователя."""
    device = await repo.get_device_by_sub_token(session, token)
    if device is not None:
        user = await repo.get_user_by_id(session, device.user_id)
        return user, device
    user = await repo.get_user_by_sub_token(session, token)
    return user, None


async def handle_subscription_feed(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "").strip()
    if not token:
        raise web.HTTPNotFound(text="Subscription token missing")

    async with session_scope() as session:
        user, device = await _resolve_subscription_target(session, token)
        if user is None:
            logger.warning("Запрос подписки с неверным токеном: {}", token[:8])
            raise web.HTTPNotFound(text="Subscription not found or expired")

        data = await subscriptions.build_subscription_data(session, user, device=device)

    # Определение формата:
    # 1. Явный query param ?format=json|raw|base64|text
    # 2. По заголовкам Accept / User-Agent
    fmt = request.query.get("format", "").lower()
    if not fmt:
        ua = request.headers.get("User-Agent", "").lower()
        accept = request.headers.get("Accept", "").lower()
        if "amnezia" in ua or "moschata" in ua or "application/json" in accept:
            fmt = "json"
        elif "v2ray" in ua or "clash" in ua or "sing-box" in ua:
            fmt = "base64"
        else:
            fmt = "json"

    body, content_type, headers = subscriptions.format_subscription_response(
        data, requested_format=fmt
    )
    return web.Response(text=body, content_type=content_type, charset="utf-8", headers=headers)


async def handle_subscription_info_page(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "").strip()
    if not token:
        raise web.HTTPNotFound

    async with session_scope() as session:
        user, device = await _resolve_subscription_target(session, token)
        if user is None:
            raise web.HTTPNotFound(text="Подписка не найдена")
        data = await subscriptions.build_subscription_data(session, user, device=device)

    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    prefix = request.headers.get("X-Forwarded-Prefix", "").strip()
    if prefix and not prefix.startswith("/"):
        prefix = "/" + prefix
    prefix = prefix.rstrip("/")
    full_url = str(request.url.with_scheme(proto).with_path(f"{prefix}/sub/{token}").with_query(""))

    html_content = s3_mirror.render_subscription_info_html(
        data,
        sub_url=full_url,
        apk_url=s3_mirror.get_android_app_url(),
        json_url=f"{full_url}?format=json",
    )
    return web.Response(text=html_content, content_type="text/html", charset="utf-8")


async def handle_subscription_unbind(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "").strip()
    if not token:
        raise web.HTTPNotFound(text="Subscription token missing")

    try:
        body = await request.json()
    except Exception:
        body = {}

    target_password = str(body.get("password", "")).strip()

    async with session_scope() as session:
        user, device = await _resolve_subscription_target(session, token)
        if user is None:
            return web.json_response({"ok": False, "error": "Subscription not found or expired"}, status=404)

        from bot.services.crypto import decrypt
        from bot.handlers.wdtt import _unbind_access

        accesses = (
            await repo.list_wdtt_for_device(session, device.id)
            if device is not None
            else await repo.list_wdtt_for_user(session, user.id)
        )

        if not target_password or target_password in ("all", "*"):
            for acc in accesses:
                await _unbind_access(session, acc, actor_tg_id=user.tg_id)
            await session.commit()
            return web.json_response({"ok": True, "unbound": True, "message": "Все профили успешно отвязаны от устройств!"})

        target_access = None
        for acc in accesses:
            if decrypt(acc.password_enc) == target_password:
                target_access = acc
                break

        if target_access is None:
            return web.json_response({"ok": False, "error": "Профиль не найден или доступ отозван"}, status=404)

        was_bound = await _unbind_access(session, target_access, actor_tg_id=user.tg_id)
        await session.commit()
        return web.json_response({
            "ok": True,
            "unbound": True,
            "was_bound": was_bound,
            "message": "Привязка устройства успешно сброшена!"
        })


def add_sub_routes(app: web.Application) -> None:
    app.router.add_get("/sub/{token}", handle_subscription_feed)
    app.router.add_get("/sub/{token}/", handle_subscription_feed)
    app.router.add_get("/sub/{token}/info", handle_subscription_info_page)
    app.router.add_post("/sub/{token}/unbind", handle_subscription_unbind)
