"""Envío de anuncios y mensajes a Telegram."""

from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, TelegramError

from filters import format_price
from geo import (
    country_label,
    format_distance,
    is_outside_spain,
    listing_distance_km,
)
from sources.vinted import DISPLAY_NAME as VINTED_NAME
from sources.wallapop import DISPLAY_NAME as WALLAPOP_NAME

if TYPE_CHECKING:
    from db import Alert
    from sources.base import Listing

logger = logging.getLogger(__name__)

SOURCE_LABELS = {"wallapop": WALLAPOP_NAME, "vinted": VINTED_NAME}


def _listing_lines(
    listing: Listing,
    price_line: str | None = None,
    alert: Alert | None = None,
) -> list[str]:
    title = html.escape(listing.title)[:220]
    lines = [f"🛒 <b>{title}</b>", ""]
    if price_line is not None:
        lines.append(price_line)
    elif listing.price is not None:
        lines.append(f"💶 <b>{format_price(listing.price)}</b>")
    location_bits: list[str] = []
    if listing.location:
        location_bits.append(html.escape(listing.location))
    distance = listing_distance_km(listing, alert)
    if distance is not None:
        location_bits.append(format_distance(distance))
    if is_outside_spain(listing.country_code):
        location_bits.append(
            f"{country_label(listing.country_code)} · fuera de España"
        )
    if location_bits:
        lines.append(f"📍 <i>{' · '.join(location_bits)}</i>")
    if listing.seller:
        seller = listing.seller.strip()
        rating_text = (
            f"{listing.seller_rating:.1f}".replace(".", ",")
            if listing.seller_rating is not None
            else None
        )
        if rating_text is not None:
            lines.append(
                f"👤 <i>{html.escape(seller)}</i> ⭐ {rating_text}"
            )
        else:
            lines.append(f"👤 <i>{html.escape(seller)}</i>")
    elif listing.seller_rating is not None:
        rating_text = f"{listing.seller_rating:.1f}".replace(".", ",")
        lines.append(f"⭐ {rating_text}")
    return lines


def build_caption(listing: Listing, alert: Alert | None = None) -> str:
    return "\n".join(_listing_lines(listing, alert=alert))


def build_price_change_caption(
    listing: Listing, old_price: float, alert: Alert | None = None
) -> str:
    dropped = listing.price is not None and listing.price < old_price
    price_line = (
        f"💶 <s>{format_price(old_price)}</s> →"
        f" <b>{format_price(listing.price)}</b>"
    )
    if listing.price is not None and old_price > 0:
        percent = (listing.price - old_price) / old_price * 100
        if abs(percent) >= 0.5:
            sign = "+" if percent > 0 else "-"
            price_line += f" · <i>{sign}{abs(percent):.0f}%</i>"
    title = "📉 <b>¡Baja de precio!</b>" if dropped else "📈 <b>¡Sube el precio!</b>"
    lines = [
        title,
        *_listing_lines(listing, price_line, alert),
    ]
    return "\n".join(lines)


def _build_markup(alert: Alert, listing: Listing) -> InlineKeyboardMarkup:
    platform = SOURCE_LABELS.get(listing.source, listing.source.title())
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🔗 Abrir en {platform}", url=listing.url
                )
            ],
            [
                InlineKeyboardButton(
                    "🔕 Silenciar anuncio",
                    callback_data=f"muteitem:{listing.source}:{listing.item_id}",
                )
            ],
        ]
    )


class Notifier:
    def __init__(self, bot: Bot) -> None:
        self._bot = bot

    async def _send(
        self,
        chat_id: int,
        listing: Listing,
        caption: str,
        markup: InlineKeyboardMarkup,
    ) -> None:
        current = listing
        for attempt in (1, 2):
            try:
                if current.photo_url:
                    await self._bot.send_photo(
                        chat_id=chat_id,
                        photo=current.photo_url,
                        caption=caption,
                        parse_mode="HTML",
                        reply_markup=markup,
                    )
                else:
                    await self._bot.send_message(
                        chat_id=chat_id,
                        text=caption,
                        parse_mode="HTML",
                        reply_markup=markup,
                        disable_web_page_preview=False,
                    )
                return
            except RetryAfter as exc:
                wait = float(exc.retry_after) + 1
                logger.warning("Telegram pide esperar %.0f s", wait)
                await asyncio.sleep(wait)
            except TelegramError as exc:
                logger.warning(
                    "No se pudo enviar el anuncio %s (%s): %s",
                    current.item_id,
                    current.source,
                    exc,
                )
                if attempt == 1 and current.photo_url:
                    current = replace(current, photo_url=None)
                    continue
                raise

        raise TelegramError("No se pudo enviar el anuncio tras varios intentos")

    async def send_listing(self, alert: Alert, listing: Listing) -> None:
        await self._send(
            alert.chat_id,
            listing,
            build_caption(listing, alert),
            _build_markup(alert, listing),
        )

    async def send_price_change(
        self, alert: Alert, listing: Listing, old_price: float
    ) -> None:
        await self._send(
            alert.chat_id,
            listing,
            build_price_change_caption(listing, old_price, alert),
            _build_markup(alert, listing),
        )

    async def send_text(
        self,
        chat_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        try:
            await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 1)
            await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
