"""Переходы из карточек юзера в серверные карточки объектов."""
from __future__ import annotations

from bot.keyboards.inline import admin_user_bypass_card_kb, admin_user_device_card_kb


def _callbacks(markup) -> list[str]:
    return [b.callback_data for row in markup.inline_keyboard for b in row]


class TestJumpToServerCard:
    def test_device_card_links_to_peer(self) -> None:
        """Из устройства юзера админ должен попадать в карточку пира на
        сервере — там трафик, хендшейк и отзыв."""
        kb = admin_user_device_card_kb(
            device_id=7, user_id=3, page=0, configs=[(42, "🇳🇱 Нидерланды")]
        )

        assert "adm:peer:42" in _callbacks(kb)

    def test_bypass_card_links_to_bypass(self) -> None:
        kb = admin_user_bypass_card_kb(
            access_id=15, user_id=3, page=0, is_active=True, server_id=9
        )

        assert "srv:wopen:15" in _callbacks(kb)

    def test_revoked_bypass_still_links(self) -> None:
        """Отозванный обход тоже надо уметь открыть: разбор жалобы начинается
        как раз с того, что доступ уже погас."""
        kb = admin_user_bypass_card_kb(
            access_id=15, user_id=3, page=0, is_active=False, server_id=9
        )

        assert "srv:wopen:15" in _callbacks(kb)


class TestServerPeerLimitButton:
    def test_peers_list_has_limit_button(self) -> None:
        """Лимит конфигов правится оттуда же, откуда админ смотрит пиры, —
        как «✏️ Лимит обходов» в списке обходов сервера."""
        from bot.keyboards.inline import server_peers_admin

        kb = server_peers_admin([], server_id=9)

        assert "srv:plim:9" in _callbacks(kb)


class TestAdminMoveButton:
    def test_active_peer_card_has_move(self) -> None:
        from bot.keyboards.inline import admin_peer_card

        kb = admin_peer_card(peer_id=42, server_id=9, can_revoke=True, can_move=True)

        assert "adm:move:42" in _callbacks(kb)

    def test_no_move_when_nowhere_to_go(self) -> None:
        """Кнопки нет, когда переселять некуда: живая кнопка, отвечающая
        «некуда», — это обещание, которого админу не выполнят."""
        from bot.keyboards.inline import admin_peer_card

        kb = admin_peer_card(peer_id=42, server_id=9, can_revoke=True, can_move=False)

        assert "adm:move:42" not in _callbacks(kb)

    def test_revoked_peer_has_no_move(self) -> None:
        from bot.keyboards.inline import admin_peer_card

        kb = admin_peer_card(peer_id=42, server_id=9, can_revoke=False, can_move=False)

        assert "adm:move:42" not in _callbacks(kb)


class TestRestoredAdminAndServerOps:
    def test_admin_menu_has_web_panel_link(self) -> None:
        from bot.keyboards.inline import admin_panel_menu, main_menu
        from bot.keyboards.inline.menu import MenuState

        adm_kb = admin_panel_menu()
        assert "pnl:web_link" in _callbacks(adm_kb)

        menu_kb = main_menu(is_admin=True, state=MenuState(True, True, False))
        assert "pnl:main" in _callbacks(menu_kb)

    def test_server_card_has_ip_and_console(self) -> None:
        from bot.keyboards.inline import server_card

        kb = server_card(server_id=5, wdtt_enabled=True)
        cbs = _callbacks(kb)
        assert "srv:chgip:5" in cbs
        assert "srv:cmd:5" in cbs

    def test_server_ops_keyboards(self) -> None:
        from bot.handlers.servers.ops import _chgip_confirm_kb, _console_kb

        console_cbs = _callbacks(_console_kb(5))
        assert "srv:cmdrun:5:svc" in console_cbs
        assert "srv:open:5" in console_cbs

        chgip_cbs = _callbacks(_chgip_confirm_kb(5))
        assert "srv:chgipgo:5:1" in chgip_cbs
        assert "srv:chgipgo:5:0" in chgip_cbs

