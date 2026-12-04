"""Tests de la preparación del archivo de anuncios para /exportar."""

from __future__ import annotations

import gzip
from types import SimpleNamespace

from bot.handlers import export_command, prepare_export


class FakeMessage:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.documents: list[tuple[object, str | None, str | None]] = []

    async def reply_text(self, text: str, **kwargs) -> None:
        self.texts.append(text)

    async def reply_document(
        self,
        document: object,
        caption: str | None = None,
        parse_mode: str | None = None,
    ) -> None:
        self.documents.append((document, caption, parse_mode))


def make_update(chat_id: int = 1) -> SimpleNamespace:
    message = FakeMessage()
    return SimpleNamespace(
        effective_message=message,
        effective_chat=SimpleNamespace(id=chat_id),
        message=message,
    )


def make_context(settings: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        application=SimpleNamespace(bot_data={"settings": settings})
    )


def make_settings(tmp_path, admin: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        listings_enabled=True,
        listings_path=tmp_path / "listings.jsonl",
        effective_admin_chat_ids=frozenset({1}) if admin else frozenset({99}),
    )


def test_archivo_pequeno_se_envia_tal_cual(tmp_path):
    path = tmp_path / "listings.jsonl"
    path.write_text('{"title": "Bici"}\n', encoding="utf-8")

    send_path, temporary = prepare_export(path, threshold=1024)

    assert send_path == path
    assert temporary is False


def test_archivo_grande_se_comprime(tmp_path):
    path = tmp_path / "listings.jsonl"
    path.write_text("x" * 100, encoding="utf-8")

    send_path, temporary = prepare_export(path, threshold=10)

    try:
        assert temporary is True
        assert send_path != path
        assert send_path.suffix == ".gz"
        with gzip.open(send_path, "rt", encoding="utf-8") as handle:
            assert handle.read() == "x" * 100
    finally:
        if temporary:
            send_path.unlink(missing_ok=True)


async def test_exportar_solo_administrador(tmp_path):
    update = make_update(chat_id=2)
    context = make_context(make_settings(tmp_path, admin=False))

    await export_command(update, context)

    assert update.effective_message.texts == [
        "Solo el administrador puede exportar los anuncios."
    ]


async def test_exportar_sin_archivo(tmp_path):
    update = make_update()
    context = make_context(make_settings(tmp_path))

    await export_command(update, context)

    assert update.effective_message.texts == [
        "Aún no hay anuncios guardados."
    ]


async def test_exportar_envia_documento(tmp_path):
    path = tmp_path / "listings.jsonl"
    path.write_text('{"title": "Bici"}\n', encoding="utf-8")
    update = make_update()
    context = make_context(make_settings(tmp_path))

    await export_command(update, context)

    assert update.effective_message.texts == ["📤 Preparando archivo…"]
    assert len(update.effective_message.documents) == 1
    document, caption, parse_mode = update.effective_message.documents[0]
    assert document.filename == "listings.jsonl"
    assert caption is not None and "Anuncios" in caption
    assert parse_mode == "HTML"