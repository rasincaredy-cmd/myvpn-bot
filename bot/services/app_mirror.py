"""Автосинхронизация Android-релиза Moschata VPN с GitHub Releases в Yandex S3.

Гарантирует, что зеркало автообновления (`app/latest.json`, `app/index.html` и APK)
в S3 всегда совпадает с последним стабильным релизом на GitHub.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import json
from pathlib import Path
import re
from typing import Any

import aiohttp
from loguru import logger

from bot.config import settings
from bot.services import s3_mirror

GITHUB_REPO = "rasincaredy-cmd/moschata-vpn-android"
GITHUB_LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
_ARCH_ORDER = ("arm64-v8a", "armeabi-v7a", "x86_64", "universal")


def parse_version_code(gradle_text: str) -> int | None:
    """Извлекает numeric versionCode из app/build.gradle.kts."""
    m = re.search(r"\bversionCode\s*=\s*(\d+)", gradle_text)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _detect_abi(filename: str) -> str | None:
    low = filename.lower()
    if not low.endswith(".apk"):
        return None
    for abi in _ARCH_ORDER:
        if abi in low:
            return abi
    return None


def _clean_release_notes(body: str, tag: str) -> str:
    lines: list[str] = []
    for raw in (body or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith("**full changelog**"):
            continue
        line = re.sub(r"^#{1,4}\s*", "", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        lines.append(line)
    cleaned = "\n".join(lines).strip()
    if cleaned:
        return cleaned[:1500]
    return f"Обновление Moschata VPN {tag}: улучшение стабильности и работы резервных подключений."


def build_latest_json(
    *,
    tag: str,
    version_code: int,
    release_notes: str,
    assets_map: dict[str, str],
) -> str:
    payload: dict[str, Any] = {
        "versionTag": tag,
        "versionCode": version_code,
        "releaseUrl": f"{settings.s3_base_url}/app/index.html",
        "releaseNotes": release_notes,
        "prerelease": False,
        "assets": assets_map,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_app_index_html(
    *,
    tag: str,
    assets_map: dict[str, str],
    sizes_bytes: dict[str, int] | None = None,
) -> str:
    sizes = sizes_bytes or {}
    arm64_url = assets_map.get("arm64-v8a") or assets_map.get("universal") or GITHUB_RELEASES_URL
    uni_url = assets_map.get("universal") or ""

    def _mb(abi: str, fallback: str) -> str:
        sz = sizes.get(abi, 0)
        return f"{max(1, round(sz / (1024 * 1024)))} МБ" if sz > 0 else fallback

    arm64_label = f"📲 Скачать APK (для большинства телефонов, {_mb('arm64-v8a', '~19 МБ')})"
    uni_btn = ""
    if uni_url:
        uni_btn = (
            f'    <a class="btn btn-secondary" href="{html_lib.escape(uni_url)}">'
            f"📦 Универсальный APK (под любой процессор, {_mb('universal', '~46 МБ')})</a>\n"
        )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Moschata VPN — Скачать для Android</title>
  <style>
    :root {{ --bg:#090a0f; --card:#13151f; --border:#232738; --text:#f3f4f6; --muted:#9ca3af; --accent:#f59e0b; }}
    * {{ box-sizing:border-box; margin:0; padding:0; }}
    body {{ background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px; }}
    .card {{ background:var(--card); border:1px solid var(--border); border-radius:18px; max-width:460px; width:100%; padding:28px 22px; box-shadow:0 20px 40px rgba(0,0,0,0.6); }}
    .head {{ display:flex; align-items:center; gap:14px; margin-bottom:18px; }}
    .ver {{ display:inline-block; margin-top:4px; font-size:12px; font-weight:600; padding:3px 10px; border-radius:999px; background:rgba(16,185,129,0.12); color:#10b981; border:1px solid rgba(16,185,129,0.35); }}
    .desc {{ font-size:14px; color:var(--muted); line-height:1.5; margin-bottom:20px; }}
    .btn {{ display:block; width:100%; text-align:center; padding:14px 16px; border-radius:12px; font-size:15px; font-weight:700; text-decoration:none; margin-bottom:10px; }}
    .btn-primary {{ background:var(--accent); color:#000; }}
    .btn-secondary {{ background:#1f2333; color:var(--text); font-weight:600; font-size:13px; }}
    .note {{ font-size:12px; color:var(--muted); text-align:center; margin-top:12px; line-height:1.45; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="head">
      <div style="font-size:38px;">🦫</div>
      <div>
        <div style="font-size:22px;font-weight:800;">Moschata VPN</div>
        <span class="ver">Версия {html_lib.escape(tag)} · Android</span>
      </div>
    </div>
    <p class="desc">Быстрый VPN (AmneziaWG) + Резервное подключение + автообновление и импорт подписки в 1 клик.</p>
    <a class="btn btn-primary" href="{html_lib.escape(arm64_url)}">{html_lib.escape(arm64_label)}</a>
{uni_btn}    <a class="btn btn-secondary" href="{GITHUB_RELEASES_URL}" target="_blank" rel="noopener">🌐 Открыть на GitHub Releases</a>
    <p class="note">Прямая ссылка из Yandex Облака — скачивается даже при жёстких ограничениях мобильной сети.</p>
  </div>
</body>
</html>
"""


_S3_READ_ATTEMPTS = 3


def _notified_tag_path() -> Path:
    return settings.data_dir / "app_mirror_notified_tag.txt"


def should_notify_release(tag: str) -> bool:
    """Возвращает True, если об этом релизе ещё не отправляли уведомление админу."""
    clean = tag.strip()
    if not clean:
        return False
    path = _notified_tag_path()
    try:
        if path.exists():
            return path.read_text(encoding="utf-8").strip() != clean
    except Exception:
        pass
    return True


def mark_release_notified(tag: str) -> None:
    """Запоминает тег релиза, чтобы не повторять уведомление."""
    clean = tag.strip()
    if not clean:
        return
    path = _notified_tag_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(clean, encoding="utf-8")
    except Exception as exc:
        logger.debug("App mirror: failed to persist notified tag {}: {}", clean, exc)


async def _fetch_s3_latest_state(client: aiohttp.ClientSession) -> tuple[bool, str, int]:
    """Читает текущую версию в S3 (`app/latest.json`).

    Возвращает `(ok, current_tag, current_code)`:
    - `(True, tag, code)` — ответ 200 с валидным JSON;
    - `(True, "", 0)` — ответ 404 (файла ещё нет в бакете);
    - `(False, "", 0)` — сетевой сбой/таймаут/5xx: состояние S3 неизвестно,
      поэтому перезаливать зеркало и слать уведомление нельзя.
    """
    url = f"{settings.s3_base_url}/app/latest.json"
    read_timeout = aiohttp.ClientTimeout(total=15, sock_connect=5)
    for attempt in range(1, _S3_READ_ATTEMPTS + 1):
        try:
            async with client.get(url, timeout=read_timeout) as s3_resp:
                if s3_resp.status == 200:
                    cur = await s3_resp.json(content_type=None)
                    if isinstance(cur, dict):
                        tag = str(cur.get("versionTag") or "").strip()
                        code = int(cur.get("versionCode") or 0)
                        return True, tag, code
                    logger.warning("App mirror: unexpected latest.json payload in S3")
                    return False, "", 0
                if s3_resp.status == 404:
                    return True, "", 0
                logger.debug(
                    "App mirror: S3 latest.json HTTP {} (attempt {}/{})",
                    s3_resp.status, attempt, _S3_READ_ATTEMPTS,
                )
        except Exception as exc:
            if attempt < _S3_READ_ATTEMPTS:
                logger.debug(
                    "App mirror: failed to read S3 latest.json (attempt {}/{}): {}",
                    attempt, _S3_READ_ATTEMPTS, exc,
                )
            else:
                logger.warning("App mirror: S3 latest.json unreachable, skipping sync: {}", exc)
                return False, "", 0
        if attempt < _S3_READ_ATTEMPTS:
            await asyncio.sleep(0.5 * attempt)
    logger.warning("App mirror: S3 latest.json returned non-200/404, skipping sync")
    return False, "", 0


async def sync_android_app_mirror() -> str | None:
    """Проверяет свежий релиз на GitHub и при расхождении заливает его в Yandex S3.

    Возвращает тег обновлённой версии (например, 'v1.7.7'), если зеркало было обновлено,
    иначе None.
    """
    if not settings.s3_enabled:
        return None

    timeout = aiohttp.ClientTimeout(total=180, sock_connect=6)
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "MoschataVPN-Bot/1.0"}
    async with aiohttp.ClientSession(timeout=timeout) as client:
        ok_s3, current_tag, current_code = await _fetch_s3_latest_state(client)
        if not ok_s3:
            return None

        try:
            async with client.get(GITHUB_LATEST_API, headers=headers) as gh_resp:
                if gh_resp.status != 200:
                    logger.debug("App mirror: GitHub API returned {}", gh_resp.status)
                    return None
                rel = await gh_resp.json()
        except Exception as exc:
            logger.debug("App mirror: failed to check GitHub releases: {}", exc)
            return None

        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            return None
        tag = str(rel.get("tag_name") or "").strip()
        if not tag or tag == current_tag:
            return None

        raw_assets = rel.get("assets") or []
        apk_assets: dict[str, tuple[str, str]] = {}
        sha_asset: tuple[str, str] | None = None
        for item in raw_assets:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            dl_url = str(item.get("browser_download_url") or "").strip()
            if not name or not dl_url:
                continue
            if name == "SHA256SUMS.txt":
                sha_asset = (name, dl_url)
                continue
            abi = _detect_abi(name)
            if abi:
                apk_assets[abi] = (name, dl_url)

        if "arm64-v8a" not in apk_assets and "universal" not in apk_assets:
            logger.debug("App mirror: release {} has no APK assets yet", tag)
            return None

        version_code = max(current_code + 1, 1)
        gradle_url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{tag}/app/build.gradle.kts"
        try:
            async with client.get(gradle_url, headers={"User-Agent": headers["User-Agent"]}) as gr_resp:
                if gr_resp.status == 200:
                    parsed_code = parse_version_code(await gr_resp.text())
                    if parsed_code:
                        version_code = parsed_code
        except Exception:
            pass

        uploaded_assets: dict[str, str] = {}
        sizes_bytes: dict[str, int] = {}
        for abi in _ARCH_ORDER:
            pair = apk_assets.get(abi)
            if not pair:
                continue
            name, dl_url = pair
            try:
                async with client.get(dl_url, headers={"User-Agent": headers["User-Agent"]}) as dl_resp:
                    if dl_resp.status != 200:
                        logger.warning("App mirror: download {} failed ({})", name, dl_resp.status)
                        return None
                    data = await dl_resp.read()
            except Exception as exc:
                logger.warning("App mirror: download {} error: {}", name, exc)
                return None

            ok_put = await s3_mirror.s3_put_bytes(
                f"app/{name}",
                data,
                content_type="application/vnd.android.package-archive",
                cache_control="public, max-age=3600",
                http_session=client,
            )
            if not ok_put:
                return None
            uploaded_assets[abi] = f"{settings.s3_base_url}/app/{name}"
            sizes_bytes[abi] = len(data)

        if sha_asset is not None:
            sha_name, sha_url = sha_asset
            try:
                async with client.get(sha_url, headers={"User-Agent": headers["User-Agent"]}) as sr:
                    if sr.status == 200:
                        await s3_mirror.s3_put_bytes(
                            f"app/{sha_name}",
                            await sr.read(),
                            content_type="text/plain; charset=utf-8",
                            cache_control="public, max-age=3600",
                            http_session=client,
                        )
            except Exception:
                pass

        notes = _clean_release_notes(str(rel.get("body") or ""), tag)
        latest_json = build_latest_json(
            tag=tag,
            version_code=version_code,
            release_notes=notes,
            assets_map=uploaded_assets,
        )
        index_html = render_app_index_html(
            tag=tag,
            assets_map=uploaded_assets,
            sizes_bytes=sizes_bytes,
        )

        ok_json = await s3_mirror.s3_put_bytes(
            "app/latest.json",
            latest_json.encode("utf-8"),
            content_type="application/json; charset=utf-8",
            cache_control="no-cache, max-age=60",
            http_session=client,
        )
        ok_html = await s3_mirror.s3_put_bytes(
            "app/index.html",
            index_html.encode("utf-8"),
            content_type="text/html; charset=utf-8",
            cache_control="no-cache, max-age=60",
            http_session=client,
        )
        if not (ok_json and ok_html):
            return None

        logger.info("App mirror: S3 app mirror updated {} -> {} (versionCode={})", current_tag or "none", tag, version_code)
        return tag
