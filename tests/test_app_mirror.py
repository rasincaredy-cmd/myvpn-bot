"""Тесты автосинхронизации S3-зеркала APK Moschata VPN."""
from __future__ import annotations

import json

from bot.services import app_mirror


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
