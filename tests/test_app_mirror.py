"""Тесты автосинхронизации S3-зеркала APK Moschata VPN."""
from __future__ import annotations

import json
from pathlib import Path

import aiohttp
import pytest

from bot.config import settings
from bot.services import app_mirror, s3_mirror


class _FakeResp:
    def __init__(self, status: int, *, json_data=None, text_data: str = "") -> None:
        self.status = status
        self._json_data = json_data
        self._text_data = text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, content_type=None):
        return self._json_data

    async def text(self):
        return self._text_data


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        return self._handler("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        return self._handler(method, url, **kwargs)

    async def close(self):
        return None


def test_parse_version_code_and_html() -> None:
    gradle = """
    defaultConfig {
        applicationId = "com.moschata.vpn"
        versionCode = 79
        versionName = "1.7.7"
    }
    """
    assert app_mirror.parse_version_code(gradle) == 79
    assert app_mirror.parse_version_code("no code here") is None

    latest_str = app_mirror.build_latest_json(
        tag="v1.7.7",
        version_code=79,
        release_notes="Фикс входа через приложение VK",
        assets_map={"arm64-v8a": "https://storage.yandexcloud.net/moschata/app/moschata-vpn-1.7.7-arm64-v8a.apk"},
    )
    parsed = json.loads(latest_str)
    assert parsed["versionTag"] == "v1.7.7"
    assert parsed["versionCode"] == 79
    assert parsed["prerelease"] is False

    html = app_mirror.render_app_index_html(
        tag="v1.7.7",
        assets_map={
            "arm64-v8a": "https://storage.yandexcloud.net/moschata/app/moschata-vpn-1.7.7-arm64-v8a.apk",
            "universal": "https://storage.yandexcloud.net/moschata/app/moschata-vpn-1.7.7-universal.apk",
        },
        sizes_bytes={"arm64-v8a": 19 * 1024 * 1024, "universal": 46 * 1024 * 1024},
    )
    assert "Версия v1.7.7 · Android" in html
    assert "moschata-vpn-1.7.7-arm64-v8a.apk" in html
    assert "19 МБ" in html
    assert "46 МБ" in html


@pytest.mark.asyncio
async def test_app_mirror_skips_when_s3_latest_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "s3_bucket", "moschata")
    monkeypatch.setattr(settings, "s3_access_key", "ak")
    monkeypatch.setattr(settings, "s3_secret_key", "sk")

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(app_mirror.asyncio, "sleep", _no_sleep)

    calls: list[str] = []

    def handler(method: str, url: str, **kwargs):
        calls.append(url)
        if "latest.json" in url:
            raise aiohttp.ClientError("timeout")
        raise AssertionError(f"GitHub or upload should not be called: {url}")

    monkeypatch.setattr(app_mirror.aiohttp, "ClientSession", lambda **kw: _FakeSession(handler))

    res = await app_mirror.sync_android_app_mirror()
    assert res is None
    assert len(calls) == app_mirror._S3_READ_ATTEMPTS


@pytest.mark.asyncio
async def test_app_mirror_handles_404_and_200_states(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(app_mirror.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(settings, "s3_bucket", "moschata")

    sess_404 = _FakeSession(lambda m, u, **kw: _FakeResp(404))
    assert await app_mirror._fetch_s3_latest_state(sess_404) == (True, "", 0)

    sess_200 = _FakeSession(
        lambda m, u, **kw: _FakeResp(200, json_data={"versionTag": "v1.8.6", "versionCode": 86})
    )
    assert await app_mirror._fetch_s3_latest_state(sess_200) == (True, "v1.8.6", 86)

    sess_503 = _FakeSession(lambda m, u, **kw: _FakeResp(503))
    assert await app_mirror._fetch_s3_latest_state(sess_503) == (False, "", 0)


def test_release_notification_dedup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state_file = tmp_path / "app_mirror_notified_tag.txt"
    monkeypatch.setattr(app_mirror, "_notified_tag_path", lambda: state_file)

    assert app_mirror.should_notify_release("v1.8.6") is True
    app_mirror.mark_release_notified("v1.8.6")
    assert app_mirror.should_notify_release("v1.8.6") is False
    assert app_mirror.should_notify_release("v1.8.7") is True


@pytest.mark.asyncio
async def test_s3_put_bytes_retries_transient_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "s3_bucket", "moschata")
    monkeypatch.setattr(settings, "s3_access_key", "ak")
    monkeypatch.setattr(settings, "s3_secret_key", "sk")

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(s3_mirror.asyncio, "sleep", _no_sleep)

    attempts = 0

    def handler(method: str, url: str, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise aiohttp.ClientError("syn drop")
        if attempts == 2:
            return _FakeResp(503, text_data="busy")
        return _FakeResp(200)

    ok = await s3_mirror.s3_put_bytes(
        "sub/tok.json",
        b"{}",
        content_type="application/json",
        http_session=_FakeSession(handler),
    )
    assert ok is True
    assert attempts == 3
