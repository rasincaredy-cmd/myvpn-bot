from bot.handlers.devices import _format_device_sub_text
from bot.keyboards.inline.devices import device_created_kb, device_sub_kb
from bot.services.s3_mirror import render_subscription_info_html
from bot.texts.ru import WINDOWS_DOWNLOAD, t


def test_download_windows_and_android():
    apk = "https://example.org/android"
    for builder in (device_created_kb, device_sub_kb):
        keyboard = builder(1, apk_url=apk, info_url="https://example.org/info")
        downloads = keyboard.inline_keyboard[0]
        assert [item.url for item in downloads] == [apk, WINDOWS_DOWNLOAD]
        assert "Windows" in downloads[1].text
        assert "Android" in downloads[0].text
    assert WINDOWS_DOWNLOAD.endswith("/MoschataVPN-Windows-x64.msi")
    assert WINDOWS_DOWNLOAD in t.howto
    assert len(t.howto) < 4096
    url = "https://example.org/sub"
    text = _format_device_sub_text("PC", url, None, True)
    assert "Добавить подписку" in text and url in text
    html = render_subscription_info_html(
        dict(is_active=True, trafficLimitMb=0, trafficUsedMb=1, servers=[], profiles=[], description="Test"),
        sub_url=url, apk_url=apk, json_url=url + ".json",
    )
    assert WINDOWS_DOWNLOAD in html
    assert "noreferrer" in html and apk in html
