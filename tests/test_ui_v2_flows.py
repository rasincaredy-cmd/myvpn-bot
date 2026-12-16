"""Тесты UX-переработки Variant 2: единый живой экран, платформенный онбординг,
бесшовная выдача конфигов и обхода, отсутствие устаревших формулировок."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import repo
from bot.db.models import Peer, PeerStatus, ServerStatus
from bot.services.amnezia import AmneziaParams
from bot.services.crypto import encrypt
from bot.texts import t, ui


def _fsm() -> FSMContext:
    return FSMContext(
        storage=MemoryStorage(),
        key=StorageKey(bot_id=1, chat_id=500, user_id=500),
    )


class _StubBot:
    def __init__(self) -> None:
        self.edited: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.documents: list[tuple[int, bytes, str, object]] = []
        self.photos: list[tuple[int, bytes, object]] = []
        self.messages: list[tuple[int, str, object]] = []

    async def edit_message_text(self, *, chat_id: int, message_id: int, text: str, reply_markup=None):
        self.edited.append((chat_id, message_id, text))
        return True

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted.append((chat_id, message_id))

    async def send_document(self, chat_id: int, document, caption=None, reply_markup=None, **kw) -> None:
        self.documents.append((chat_id, document.data, document.filename, reply_markup))

    async def send_photo(self, chat_id: int, photo, caption=None, reply_markup=None, **kw) -> None:
        self.photos.append((chat_id, photo.data, reply_markup))

    async def send_message(self, chat_id: int, text: str, reply_markup=None, **kw) -> None:
        self.messages.append((chat_id, text, reply_markup))


class _StubMsg:
    def __init__(
        self,
        *,
        chat_id: int = 500,
        message_id: int = 10,
        text: str | None = "hello",
        photo=None,
        bot_obj=None,
        uid: int = 500,
        full_name: str = "Влад",
    ) -> None:
        self.chat = type("C", (), {"id": chat_id})()
        self.message_id = message_id
        self.text = text
        self.photo = photo
        self.bot = bot_obj
        self.from_user = type("U", (), {"id": uid, "username": "vlad", "full_name": full_name})()
        self.deleted = False
        self.edited: list[tuple[str, object]] = []
        self.answered: list[tuple[str, object]] = []

    async def delete(self) -> None:
        self.deleted = True

    async def edit_text(self, text: str, reply_markup=None, **kw):
        self.edited.append((text, reply_markup))
        return self

    async def answer(self, text: str, reply_markup=None, **kw):
        self.answered.append((text, reply_markup))
        return _StubMsg(chat_id=self.chat.id, message_id=self.message_id + 1, text=text, bot_obj=self.bot)


class _StubCall:
    def __init__(self, data: str, message: _StubMsg, *, uid: int = 500, full_name: str = "Влад") -> None:
        self.data = data
        self.message = message
        self.from_user = type("U", (), {"id": uid, "username": "vlad", "full_name": full_name})()
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str = "", show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


class TestSingleStartAndLiveHub:
    @pytest.mark.asyncio
    async def test_start_sends_single_live_hub_with_summary(self, session: AsyncSession) -> None:
        from bot.handlers.common import send_start_screens

        user = await repo.get_or_create_user(session, tg_id=8101, username="u", full_name="<Влад>")
        user.balance_kopeks = 250_00
        await session.commit()

        bot_obj = _StubBot()
        msg = _StubMsg(chat_id=8101, message_id=1, bot_obj=bot_obj, uid=8101, full_name="<Влад>")
        await send_start_screens(msg, user, is_new=True, session=session, display_name="<Влад>")

        assert len(msg.answered) == 1, "при /start должно приходить ровно 1 сообщение, без второй подсказки"
        text, kb = msg.answered[0]
        assert "&lt;Влад&gt;" in text
        assert "250 ₽" in text
        assert "0 из" in text
        assert kb is not None


class TestPlatformAwareGuidance:
    @pytest.mark.asyncio
    async def test_howto_android_uses_s3_mirror_and_real_ui_path(self, monkeypatch) -> None:
        from bot.config import settings
        from bot.handlers.common import cb_menu_howto_platform

        monkeypatch.setattr(settings, "s3_access_key", "ak")
        monkeypatch.setattr(settings, "s3_secret_key", "sk")
        monkeypatch.setattr(settings, "s3_bucket", "moschata")

        msg = _StubMsg(message_id=20)
        call = _StubCall("menu:howto:android:more", msg)
        await cb_menu_howto_platform(call)

        text, kb = msg.edited[-1]
        assert "Moschata VPN" in text
        assert "Локации и серверы" in text
        assert "Вставить из буфера" in text
        assert "iPhone" not in text
        assert "AmneziaVPN" not in text
        urls = [b.url for row in kb.inline_keyboard for b in row if b.url]
        assert any("/app/index.html" in u for u in urls)
        assert any(b.callback_data == "menu:more" for row in kb.inline_keyboard for b in row)

    @pytest.mark.asyncio
    async def test_howto_ios_never_mentions_android(self) -> None:
        from bot.handlers.common import cb_menu_howto_platform

        msg = _StubMsg(message_id=21)
        call = _StubCall("menu:howto:ios", msg)
        await cb_menu_howto_platform(call)

        text, kb = msg.edited[-1]
        assert "AmneziaVPN" in text
        assert "App Store" in text
        assert "Android" not in text
        assert "Moschata VPN" not in text
        assert any(b.callback_data == "menu:open" for row in kb.inline_keyboard for b in row)

    @pytest.mark.asyncio
    async def test_howto_pc_shows_only_pc(self) -> None:
        from bot.handlers.common import cb_menu_howto_platform

        msg = _StubMsg(message_id=22)
        call = _StubCall("menu:howto:pc", msg)
        await cb_menu_howto_platform(call)

        text, _kb = msg.edited[-1]
        assert "AmneziaVPN" in text
        assert "amnezia.org/downloads" in text
        assert "Android" not in text
        assert "App Store" not in text


class TestNoLegacyUserFacingStrings:
    def test_no_qwdtt_openflux_or_port_585_in_user_copy(self) -> None:
        root = Path(__file__).resolve().parent.parent
        for rel in ("bot/texts/ru.py", "bot/handlers/wdtt.py", "bot/handlers/devices.py", "bot/services/s3_mirror.py"):
            src = (root / rel).read_text(encoding="utf-8")
            assert "OpenFlux" not in src
            assert "Из ссылки" not in src
        wdtt_src = (root / "bot/handlers/wdtt.py").read_text(encoding="utf-8")
        assert "qWDTT — Android" not in wdtt_src
        ru_src = (root / "bot/texts/ru.py").read_text(encoding="utf-8")
        assert "585" not in ru_src.split("# ---------- Установка VPN ----------")[0]
        assert "585" not in ru_src.split("# ---------- Peers ----------")[1]


class TestAntiClutterEngine:
    @pytest.mark.asyncio
    async def test_reply_live_prompt_deletes_user_msg_and_edits_prompt(self) -> None:
        state = _fsm()
        bot_obj = _StubBot()
        prompt = _StubMsg(chat_id=500, message_id=42, bot_obj=bot_obj)
        await ui.remember_prompt(state, prompt)

        user_msg = _StubMsg(chat_id=500, message_id=43, text="Телефон", bot_obj=bot_obj)
        await ui.reply_live_prompt(user_msg, state, "✅ Готово", clear_state=True)

        assert user_msg.deleted is True
        assert bot_obj.edited == [(500, 42, "✅ Готово")]
        assert await state.get_data() == {}

    @pytest.mark.asyncio
    async def test_validation_error_keeps_prompt_alive_for_retry(self) -> None:
        state = _fsm()
        bot_obj = _StubBot()
        prompt = _StubMsg(chat_id=500, message_id=42, bot_obj=bot_obj)
        await ui.remember_prompt(state, prompt)

        bad_msg = _StubMsg(chat_id=500, message_id=44, text="???", bot_obj=bot_obj)
        await ui.reply_live_prompt(bad_msg, state, "Неверно", clear_state=False)

        assert bad_msg.deleted is True
        assert bot_obj.edited == [(500, 42, "Неверно")]
        assert (await state.get_data()).get("prompt_msg_id") == 42

    @pytest.mark.asyncio
    async def test_edit_or_replace_deletes_media_and_sends_clean_screen(self) -> None:
        media_msg = _StubMsg(chat_id=500, message_id=77, text=None, photo=["qr"])
        call = _StubCall("dev:open:1", media_msg)

        await ui.edit_or_replace(call, "📱 <b>Телефон</b>")

        assert media_msg.deleted is True
        assert media_msg.edited == []
        assert len(media_msg.answered) == 1
        assert "Телефон" in media_msg.answered[0][0]


class TestSeamlessDeliveryAndBypass:
    @pytest.mark.asyncio
    async def test_media_delivery_deletes_prompt_and_attaches_back_buttons(
        self, session: AsyncSession, monkeypatch
    ) -> None:
        from bot.handlers import config_delivery as cd

        fake = _StubBot()
        monkeypatch.setattr(cd, "bot", fake)

        user = await repo.get_or_create_user(session, tg_id=8201, username="u", full_name="U")
        user.sub_max_devices = 2
        user.sub_expires_at = datetime.now(timezone.utc) + timedelta(days=30)
        srv = await repo.create_server(
            session, name="s", host="1.1.1.1", wg_port=585,
            owner_tg_id=8201, status=ServerStatus.READY,
            server_public_key="PUB", server_endpoint="1.1.1.1:585",
            awg_params_json=AmneziaParams(Jc=5, Jmin=50, Jmax=1000, S1=50, S2=80, H1=10, H2=20, H3=30, H4=40).to_json(),
        )
        dev = await repo.create_device(session, user_id=user.id, label="iPhone")
        await session.flush()
        peer = Peer(
            server_id=srv.id, user_id=user.id, device_id=dev.id,
            label="iPhone", ip="10.8.0.2", public_key="PP",
            private_key_enc=encrypt("PRIV"), status=PeerStatus.ACTIVE,
        )
        session.add(peer)
        await session.commit()

        prompt_msg = _StubMsg(chat_id=8201, message_id=99)
        call = _StubCall(f"cfg:qr:{peer.id}", prompt_msg, uid=8201)
        await cd.cb_config_format(call, session)

        assert prompt_msg.deleted is True
        assert len(fake.photos) == 1
        kb = fake.photos[0][2]
        datas = [b.callback_data for row in kb.inline_keyboard for b in row]
        assert f"dev:open:{dev.id}" in datas
        assert "menu:open" in datas

    @pytest.mark.asyncio
    async def test_bypass_open_link_and_unbind_edit_in_place(
        self, session: AsyncSession, monkeypatch
    ) -> None:
        from bot.handlers import wdtt as h

        user = await repo.get_or_create_user(session, tg_id=8301, username="u", full_name="U")
        srv = await repo.create_server(
            session, name="s", host="1.1.1.1", wg_port=585,
            owner_tg_id=8301, status=ServerStatus.READY,
            server_public_key="PUB", server_endpoint="1.1.1.1:585",
        )
        await session.flush()
        acc = await repo.create_wdtt_access(
            session, server_id=srv.id, user_id=user.id, label="Телефон",
            uri_enc=encrypt("wdtt://1.1.1.1:56000:56002:56003:PASS:HASH"),
            password_enc=encrypt("PASS"), expires_at=None, platform="android",
        )
        await session.commit()

        msg = _StubMsg(chat_id=8301, message_id=120, uid=8301)
        await h.cb_wdtt_my_open(_StubCall(f"wdtt:myopen:{acc.id}", msg, uid=8301), session)
        _text, card_kb = msg.edited[-1]
        assert any(b.callback_data == f"wdtt:myunbind:{acc.id}" for row in card_kb.inline_keyboard for b in row)

        await h.cb_wdtt_my_link(_StubCall(f"wdtt:mylink:{acc.id}", msg, uid=8301), session)
        link_text, link_kb = msg.edited[-1]
        assert "wdtt://" in link_text
        assert any(b.copy_text is not None for row in link_kb.inline_keyboard for b in row)
        assert any(b.callback_data == f"wdtt:myopen:{acc.id}" for row in link_kb.inline_keyboard for b in row)

        async def fake_unbind(*a, **kw):
            return True

        monkeypatch.setattr(h, "_unbind_access", fake_unbind)
        await h.cb_wdtt_my_unbind(_StubCall(f"wdtt:myunbind:{acc.id}", msg, uid=8301), session)
        unbind_text, unbind_kb = msg.edited[-1]
        assert "Готово" in unbind_text
        assert any(b.callback_data == f"wdtt:myopen:{acc.id}" for row in unbind_kb.inline_keyboard for b in row)
        assert msg.answered == []
