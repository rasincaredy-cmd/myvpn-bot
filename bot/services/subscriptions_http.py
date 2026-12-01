"""HTTP-эндпоинты для отдачи ссылок на подписки (/sub/{token})."""
from __future__ import annotations

import html
import io
import qrcode
from aiohttp import web
from loguru import logger

from bot.db.base import session_scope
from bot.db import repo
from bot.services import subscriptions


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

    status_color = "#10B981" if data["is_active"] else "#EF4444"
    status_text = "Активна" if data["is_active"] else ("Заблокирована" if data["is_blocked"] else "Истекла")

    proto = request.headers.get("X-Forwarded-Proto", request.scheme)
    prefix = request.headers.get("X-Forwarded-Prefix", "").strip()
    if prefix and not prefix.startswith("/"):
        prefix = "/" + prefix
    prefix = prefix.rstrip("/")
    full_url = str(request.url.with_scheme(proto).with_path(f"{prefix}/sub/{token}").with_query(""))

    html_content = f"""<!DOCTYPE html>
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
      --emerald: #10b981;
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
        <div class="title">{html.escape(data.get("subscriptionName") or "Moschata VPN")}</div>
        <div class="badge">● {status_text}</div>
      </div>
    </div>

    <div class="status-box">
      <div class="row">
        <span class="label">Срок действия</span>
        <span class="val">{html.escape(data['description'])}</span>
      </div>
      <div class="row">
        <span class="label">Использовано</span>
        <span class="val">{data['trafficUsedMb']} МБ / {f"{data['trafficLimitMb']} МБ" if data['trafficLimitMb'] > 0 else "Безлимит"}</span>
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
    <div class="link-box" id="subUrl">{full_url}</div>

    <button class="btn btn-primary" onclick="copyLink()">📋 Скопировать ссылку</button>
    <a href="https://github.com/rasincaredy-cmd/moschata-vpn-android/releases/latest" class="btn btn-secondary" style="margin-bottom: 10px;" target="_blank" rel="noopener">📲 Скачать Moschata VPN (Android)</a>
    <a href="{full_url}?format=json" class="btn btn-secondary">📥 Скачать конфигурацию (.json)</a>

    <div class="hint">
      <b>Для Android:</b> установите <b>Moschata VPN</b> и вставьте ссылку («Профили» → «+» → «Из ссылки»).<br>
      <b>Для других устройств (iOS, ПК, Amnezia):</b> используйте обычные конфиги из бота или <b>Amnezia Clean</b>.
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
