"""Archivo JSONL de los anuncios avisados, para análisis posterior."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from db import Alert
    from sources.base import Listing

logger = logging.getLogger(__name__)


def make_listing_id(source: str, item_id: str) -> str:
    """ID corto y estable para agrupar avisos y cambios de precio."""
    raw = f"{source}:{item_id}".encode()
    return hashlib.sha256(raw).hexdigest()[:12]


class ListingArchive:
    """Escribe una línea JSON por cada aviso enviado a Telegram."""

    def __init__(self, path: Path | str, enabled: bool = True) -> None:
        self._path = Path(path)
        self._enabled = enabled
        self._lock = asyncio.Lock()

    @property
    def path(self) -> Path:
        return self._path

    async def record(self, alert: Alert, listing: Listing) -> None:
        """Añade un anuncio. Un fallo de disco nunca rompe el bot."""
        if not self._enabled:
            return

        record = {
            "date": datetime.now(UTC).isoformat(timespec="seconds"),
            "listing_id": make_listing_id(
                listing.source, listing.item_id
            ),
            "price": listing.price,
            "title": listing.title,
            "category": listing.category or alert.name,
            "seller": listing.seller or None,
            "seller_id": listing.seller_id or None,
        }
        line = json.dumps(
            record, ensure_ascii=False, separators=(",", ":")
        ) + "\n"

        async with self._lock:
            try:
                await asyncio.to_thread(self._append, line)
            except Exception:
                logger.exception(
                    "No se pudo guardar el anuncio %s en %s",
                    listing.item_id,
                    self._path,
                )

    def _append(self, line: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(line)
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass
