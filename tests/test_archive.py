"""Tests del archivo JSONL de anuncios avisados."""

from __future__ import annotations

import json
from types import SimpleNamespace

from listing_archive import ListingArchive, make_listing_id
from sources.base import Listing


def make_listing(**overrides) -> Listing:
    values = {
        "source": "wallapop",
        "item_id": "1",
        "title": "Bici ñ",
        "price": 100.0,
        "currency": "EUR",
        "url": "https://example.com/1",
        "category": "Bicicletas",
        "seller": "vendedor",
        "seller_id": "42",
    }
    values.update(overrides)
    return Listing(**values)


def make_alert(**overrides) -> SimpleNamespace:
    values = {"id": 3, "name": "busqueda", "chat_id": 1}
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_archiva_los_cuatro_campos(tmp_path):
    path = tmp_path / "data" / "listings.jsonl"
    archive = ListingArchive(path)

    await archive.record(make_alert(), make_listing())

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert set(record) == {
        "date",
        "listing_id",
        "price",
        "title",
        "category",
        "seller",
        "seller_id",
    }
    assert record["price"] == 100.0
    assert record["title"] == "Bici ñ"
    assert record["category"] == "Bicicletas"
    assert record["seller"] == "vendedor"
    assert record["seller_id"] == "42"
    assert record["date"].endswith("+00:00")
    assert record["listing_id"] == make_listing_id("wallapop", "1")


def test_listing_id_estable_y_distinto_por_anuncio_y_plataforma():
    assert make_listing_id("wallapop", "1") == make_listing_id(
        "wallapop", "1"
    )
    assert make_listing_id("wallapop", "1") != make_listing_id(
        "wallapop", "2"
    )
    assert make_listing_id("wallapop", "1") != make_listing_id(
        "vinted", "1"
    )


async def test_categoria_fallback_al_nombre_de_busqueda(tmp_path):
    path = tmp_path / "listings.jsonl"
    archive = ListingArchive(path)

    await archive.record(
        make_alert(name="iPhone"), make_listing(category=None)
    )

    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["category"] == "iPhone"


async def test_vendedor_nulo(tmp_path):
    path = tmp_path / "listings.jsonl"
    archive = ListingArchive(path)

    await archive.record(
        make_alert(), make_listing(seller=None, seller_id=None)
    )

    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["seller"] is None
    assert record["seller_id"] is None


async def test_append_y_precio_nulo(tmp_path):
    path = tmp_path / "listings.jsonl"
    archive = ListingArchive(path)
    alert = make_alert()

    await archive.record(alert, make_listing())
    await archive.record(alert, make_listing(price=None, title="Sin precio"))

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["price"] is None


async def test_desactivado_no_escribe(tmp_path):
    path = tmp_path / "listings.jsonl"
    archive = ListingArchive(path, enabled=False)

    await archive.record(make_alert(), make_listing())

    assert not path.exists()


async def test_archivo_privado(tmp_path):
    path = tmp_path / "listings.jsonl"
    await ListingArchive(path).record(make_alert(), make_listing())

    assert (path.stat().st_mode & 0o777) == 0o600


async def test_fallo_de_disco_no_rompe(tmp_path, monkeypatch, caplog):
    archive = ListingArchive(tmp_path / "listings.jsonl")

    def boom(line: str) -> None:
        raise OSError("sin espacio")

    monkeypatch.setattr(archive, "_append", boom)

    await archive.record(make_alert(), make_listing())

    assert "No se pudo guardar el anuncio" in caplog.text