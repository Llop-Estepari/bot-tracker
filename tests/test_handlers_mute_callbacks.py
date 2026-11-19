"""Tests de los callbacks para silenciar y reactivar anuncios."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers import mute_item_callback, unmute_item_callback
from db import Database


class FakeQuery:
    def __init__(self, data: str, message: object) -> None:
        self.data = data
        self.message = message
        self.answers: list[str | None] = []
        self.markups: list[InlineKeyboardMarkup | None] = []
        self.texts: list[tuple[str, dict[str, Any]]] = []

    async def answer(
        self, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.answers.append(text)

    async def edit_message_reply_markup(
        self, reply_markup: InlineKeyboardMarkup | None = None
    ) -> None:
        self.markups.append(reply_markup)

    async def edit_message_text(self, text: str, **kwargs: Any) -> None:
        self.texts.append((text, kwargs))


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, object]] = []

    async def send_text(
        self, chat_id: int, text: str, reply_markup: object = None
    ) -> None:
        self.sent.append((chat_id, text, reply_markup))


def make_context(
    db: Database, notifier: FakeNotifier
) -> SimpleNamespace:
    return SimpleNamespace(
        application=SimpleNamespace(
            bot_data={"db": db, "notifier": notifier}
        )
    )


def make_update(query: FakeQuery, chat_id: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        callback_query=query,
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=None,
    )


@pytest.fixture
async def database(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    yield db
    await db.close()


async def test_mute_item_callback_guarda_y_quita_boton(database):
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Abrir", url="https://example.com/1")],
            [
                InlineKeyboardButton(
                    "🔕 Silenciar anuncio",
                    callback_data="muteitem:wallapop:1",
                )
            ],
        ]
    )
    message = SimpleNamespace(
        caption="🛒 Bici <Slim>\n\n💶 100 €",
        text=None,
        reply_markup=markup,
    )
    query = FakeQuery("muteitem:wallapop:1", message)
    notifier = FakeNotifier()
    context = make_context(database, notifier)

    await mute_item_callback(make_update(query), context)

    assert await database.is_item_muted(1, "wallapop", "1") is True
    assert query.answers == ["Anuncio silenciado"]
    assert len(query.markups) == 1
    edited = query.markups[0]
    assert edited is not None
    assert len(edited.inline_keyboard) == 1
    assert edited.inline_keyboard[0][0].text == "Abrir"

    assert len(notifier.sent) == 1
    chat_id, text, undo_markup = notifier.sent[0]
    assert chat_id == 1
    assert "Anuncio silenciado" in text
    assert "Bici &lt;Slim&gt;" in text
    assert undo_markup.inline_keyboard[0][0].callback_data == (
        "unmuteitem:wallapop:1"
    )


async def test_mute_item_callback_ya_silenciado_no_duplica(database):
    await database.mute_item(1, "wallapop", "1")
    message = SimpleNamespace(
        caption="🛒 Bici",
        text=None,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Abrir", url="https://example.com/1")]]
        ),
    )
    query = FakeQuery("muteitem:wallapop:1", message)
    notifier = FakeNotifier()
    context = make_context(database, notifier)

    await mute_item_callback(make_update(query), context)

    assert query.answers == ["Ya estaba silenciado"]
    assert notifier.sent == []
    assert await database.muted_count(1) == 1


async def test_unmute_item_callback_actualiza_lista(database):
    await database.mute_item(
        1, "wallapop", "1", "Bici", "https://example.com/1"
    )
    message = SimpleNamespace(
        text="🔕 Anuncios silenciados\n\n• Bici",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🔔 Reactivar: Bici",
                        callback_data="unmuteitem:wallapop:1",
                    )
                ]
            ]
        ),
    )
    query = FakeQuery("unmuteitem:wallapop:1", message)
    context = make_context(database, FakeNotifier())

    await unmute_item_callback(make_update(query), context)

    assert await database.is_item_muted(1, "wallapop", "1") is False
    assert query.answers == ["Anuncio reactivado"]
    assert query.texts
    text, kwargs = query.texts[0]
    assert "No tienes anuncios silenciados" in text
    assert kwargs["reply_markup"] is None


async def test_unmute_item_callback_desde_confirmacion(database):
    await database.mute_item(1, "vinted", "42")
    message = SimpleNamespace(
        text="🔕 Anuncio silenciado: Zapatillas",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🔔 Reactivar",
                        callback_data="unmuteitem:vinted:42",
                    )
                ]
            ]
        ),
    )
    query = FakeQuery("unmuteitem:vinted:42", message)
    context = make_context(database, FakeNotifier())

    await unmute_item_callback(make_update(query), context)

    assert await database.is_item_muted(1, "vinted", "42") is False
    assert query.texts == [
        ("🔔 Anuncio reactivado.", {"reply_markup": None})
    ]