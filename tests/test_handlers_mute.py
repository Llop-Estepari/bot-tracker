"""Tests de los helpers para silenciar anuncios concretos."""

from __future__ import annotations

from types import SimpleNamespace

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.handlers import (
    _message_listing_meta,
    _muted_list_view,
    _parse_mute_data,
)
from db import MutedItem


def make_muted(**overrides) -> MutedItem:
    values = {
        "chat_id": 1,
        "source": "wallapop",
        "item_id": "1",
        "title": "Bici <Slim>",
        "url": "https://example.com/1",
        "muted_at": "2026-11-19T12:00:00+00:00",
    }
    values.update(overrides)
    return MutedItem(**values)


def test_parse_mute_data_valido():
    assert _parse_mute_data("muteitem:wallapop:123", "muteitem") == (
        "wallapop",
        "123",
    )
    assert _parse_mute_data(
        "unmuteitem:vinted:abc:def", "unmuteitem"
    ) == ("vinted", "abc:def")


def test_parse_mute_data_invalido():
    assert _parse_mute_data(None, "muteitem") is None
    assert _parse_mute_data("", "muteitem") is None
    assert _parse_mute_data("otro:wallapop:1", "muteitem") is None
    assert _parse_mute_data("muteitem:wallapop", "muteitem") is None
    assert _parse_mute_data("muteitem:ebay:1", "muteitem") is None
    assert _parse_mute_data("muteitem:wallapop:", "muteitem") is None


def test_message_listing_meta_desde_aviso_de_precio():
    message = SimpleNamespace(
        caption=(
            "📉 ¡Baja de precio!\n"
            "🛒 Bici <Slim>\n\n"
            "💶 300 € → 250 €"
        ),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Abrir", url="https://example.com/1"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "Silenciar",
                        callback_data="muteitem:wallapop:1",
                    )
                ],
            ]
        ),
    )

    title, url = _message_listing_meta(message)

    assert title == "Bici <Slim>"
    assert url == "https://example.com/1"


def test_message_listing_meta_sin_url():
    message = SimpleNamespace(
        text="🛒 Bici\n\n💶 100 €", reply_markup=None
    )

    assert _message_listing_meta(message) == ("Bici", None)


def test_message_listing_meta_sin_mensaje():
    assert _message_listing_meta(None) == (None, None)


def test_muted_list_view_vacia():
    text, markup = _muted_list_view([], 0)

    assert "No tienes anuncios silenciados" in text
    assert markup is None


def test_muted_list_view_con_anuncios_y_boton_reactivar():
    text, markup = _muted_list_view(
        [
            make_muted(),
            make_muted(
                source="vinted",
                item_id="42",
                title="Zapatillas",
                url="https://example.com/42",
            ),
        ],
        total=3,
    )

    assert markup is not None
    assert len(markup.inline_keyboard) == 2
    assert markup.inline_keyboard[0][0].callback_data == (
        "unmuteitem:wallapop:1"
    )
    assert markup.inline_keyboard[1][0].callback_data == (
        "unmuteitem:vinted:42"
    )
    assert "Bici &lt;Slim&gt;" in text
    assert "https://example.com/1" in text
    assert "… y 1 más." in text