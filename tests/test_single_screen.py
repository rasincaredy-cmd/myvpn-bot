"""Тесты одноэкранного поведения (Вариант 1: без лишних сообщений и тупиков)."""
from __future__ import annotations

from bot.keyboards.inline import config_format_device_kb, config_format_kb
from bot.texts import t, ui


def _callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def test_config_format_kbs_have_back_navigation() -> None:
    single = config_format_kb(12, device_id=7)
    assert "dev:open:7" in _callbacks(single)
    assert "menu:open" in _callbacks(single)

    dev = config_format_device_kb(7)
    assert "dev:open:7" in _callbacks(dev)
    assert "menu:open" in _callbacks(dev)


def test_edit_context_consumes_target_once() -> None:
    marker = object()
    assert ui.consume_edit_target() is None
    with ui.edit_context(marker):
        assert ui.consume_edit_target() is marker
        assert ui.consume_edit_target() is None
    assert ui.consume_edit_target() is None


def test_stale_port_585_removed_from_howto_and_install() -> None:
    assert "585" not in t.install_ask_wg_port
    assert "storage.yandexcloud.net/moschata/app/index.html" in t.howto
    assert "github.com" not in t.howto
