"""Tests de configuración de chats y administradores."""

from __future__ import annotations

import pytest

from config import Settings


def test_admin_usa_allowed_si_esta_vacio(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "1,2")
    monkeypatch.delenv("ADMIN_CHAT_IDS", raising=False)

    settings = Settings.from_env()

    assert settings.effective_admin_chat_ids == frozenset({1, 2})


def test_admin_explicito(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "1,2")
    monkeypatch.setenv("ADMIN_CHAT_IDS", "2")

    settings = Settings.from_env()

    assert settings.effective_admin_chat_ids == frozenset({2})


def test_admin_invalido(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("ADMIN_CHAT_IDS", "no-es-un-id")

    with pytest.raises(ValueError):
        Settings.from_env()


def test_archivo_de_anuncios_por_defecto(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.delenv("LISTINGS_ENABLED", raising=False)
    monkeypatch.delenv("LISTINGS_PATH", raising=False)

    settings = Settings.from_env()

    assert settings.listings_enabled is True
    assert settings.listings_path.name == "listings.jsonl"
    assert settings.listings_path.parent.name == "data"


def test_archivo_de_anuncios_configurable(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("LISTINGS_ENABLED", "false")
    path = tmp_path / "custom.jsonl"
    monkeypatch.setenv("LISTINGS_PATH", str(path))

    settings = Settings.from_env()

    assert settings.listings_enabled is False
    assert settings.listings_path == path


def test_archivo_de_anuncios_bool_invalido(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("LISTINGS_ENABLED", "quizá")

    with pytest.raises(ValueError):
        Settings.from_env()
