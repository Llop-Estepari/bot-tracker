"""Comandos y asistentes del bot de Telegram."""

from __future__ import annotations

import asyncio
import gzip
import html
import logging
import os
import shutil
import tempfile
import warnings
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from db import Alert, Database, MutedItem, NewAlert
from filters import format_price, parse_distance, parse_price, parse_price_range
from geo import (
    country_label,
    format_distance,
    is_outside_spain,
    listing_distance_km,
    parse_coordinates,
)
from notifier import Notifier
from updates import fetch_remote_version, is_newer
from version import __release_date__, __version__

if TYPE_CHECKING:
    from config import Settings
    from scheduler import Tracker

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent

PLATFORM_LABELS = {"wallapop": "Wallapop", "vinted": "Vinted"}
IPHONE_ALERT_NAME = "🧪 Prueba iPhone"
EXPORT_GZIP_THRESHOLD = 40 * 1024 * 1024

HELP_TEXT = """🤖 <b>Tracker de Wallapop y Vinted</b>

Creo búsquedas con filtros y te aviso por aquí cada vez que aparece un anuncio nuevo.

<b>Búsquedas</b>
/nuevo — crear una búsqueda paso a paso
/lista — ver todas tus búsquedas
/silenciados — ver y reactivar anuncios silenciados
/ver &lt;id&gt; — detalle de una búsqueda
/probar &lt;id&gt; — ver resultados ahora sin guardar nada
/editar &lt;id&gt; &lt;campo&gt; &lt;valor&gt; — modificar una búsqueda
/avanzado &lt;id&gt; clave=valor — categorías, marcas y estado
/ubicacion — definir tu ubicación para el filtro de distancia
/pausar &lt;id&gt; · /reanudar &lt;id&gt; · /borrar &lt;id&gt;

<b>Campos de /editar</b>
<code>nombre</code>, <code>palabras</code>, <code>min</code>, <code>max</code>,
<code>intervalo</code>, <code>excluir</code>, <code>plataformas</code>,
<code>envio</code>, <code>estricto</code>,
<code>distancia</code>

📏 <b>Distancia</b> (solo Wallapop)
Define tu origen una vez con /ubicacion y luego limita cada búsqueda:
<code>/editar 3 distancia 25</code> · <code>/editar 3 distancia todo</code>.
Por defecto no hay límite: verás anuncios de todo el feed, incluidos
Portugal, Italia y otros países. Los anuncios de fuera de España se marcan
como <i>fuera de España</i>.

El <b>modo estricto</b> (activado por defecto) descarta anuncios cuyo título
no contenga ninguna palabra clave. Desactívalo con
<code>/editar 3 estricto off</code>.

El <b>filtro de envío</b> de Wallapop está activado por defecto: solo se
avisan anuncios con envío disponible. Desactívalo con
<code>/editar 3 envio off</code>.

Los <b>términos excluidos</b> son opcionales: <code>/editar 3 excluir -</code>
los borra.

Los <b>cambios de precio</b> de anuncios ya vistos se avisan tanto si suben
como si bajan, salvo que hayas silenciado ese anuncio concreto.

<b>Ejemplos</b>
<code>/editar 3 min 100</code>
<code>/editar 3 envio off</code>
<code>/editar 3 estricto off</code>
<code>/editar 3 plataformas ambas</code>
<code>/editar 3 distancia 25</code>
<code>/avanzado 3 vinted_brand=53,417</code>

Cada aviso lleva un botón «Silenciar anuncio»: oculta ese anuncio concreto
en todas tus búsquedas, aunque cambie de precio. Consúltalos o reactívalos
con /silenciados. Para pausar una búsqueda entera, usa /pausar &lt;id&gt;.

/estado — estado del bot
/exportar — descargar los anuncios en JSONL (solo administrador)
/actualizar — actualizar el bot (solo administrador)
/ayuda — este mensaje

<i>Las plataformas no ofrecen API oficial: el bot usa sus endpoints internos con un ritmo bajo y puede dejar de funcionar si cambian.</i>"""

(
    WIZ_NAME,
    WIZ_PLATFORMS,
    WIZ_KEYWORDS,
    WIZ_PRICE,
    WIZ_DISTANCE,
    WIZ_EXCLUDE,
    WIZ_INTERVAL,
    WIZ_NOTIFY,
) = range(8)


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #


def _db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


def _tracker(context: ContextTypes.DEFAULT_TYPE) -> Tracker:
    return context.application.bot_data["tracker"]


def _settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    return context.application.bot_data["settings"]


def _notifier(context: ContextTypes.DEFAULT_TYPE) -> Notifier:
    return context.application.bot_data["notifier"]


async def enforce_auth(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Bloquea cualquier interacción de chats que no estén en la whitelist."""
    settings = _settings(context)
    chat = update.effective_chat
    if chat is None:
        return
    if chat.id in settings.allowed_chat_ids:
        return

    logger.warning(
        "Acceso denegado al chat %s (@%s)",
        chat.id,
        chat.username or chat.full_name or "?",
    )
    if update.callback_query is not None:
        await update.callback_query.answer("Sin permiso", show_alert=True)
    elif update.effective_message is not None:
        await update.effective_message.reply_text(
            "⛔ No tienes acceso a este bot.\n\n"
            f"Tu chat_id es <code>{chat.id}</code>.\n"
            "Añádelo a <code>ALLOWED_CHAT_IDS</code> en el .env y reinicia el bot.",
            parse_mode="HTML",
        )
    raise ApplicationHandlerStop


def format_local_time(raw: str | None, tz: tzinfo | None = None) -> str:
    """Convierte un ISO en UTC a la hora local del móvil."""
    if not raw:
        return "nunca"
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return raw
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(tz) if tz is not None else value.astimezone()
    return value.strftime("%d/%m/%Y %H:%M:%S")


def format_age(seconds: float) -> str:
    """Duración corta: 45s, 9m, 2h 5m, 3d."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, _ = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if hours else f"{days}d"


def format_alert(alert: Alert) -> str:
    platforms = " + ".join(
        PLATFORM_LABELS.get(platform, platform) for platform in alert.platforms
    )
    lines = [f"<b>#{alert.id} · {html.escape(alert.name)}</b>"]
    lines.append(f"🏪 <i>{platforms}</i>")
    if alert.keywords:
        lines.append(f"🔎 <code>{html.escape(alert.keywords)}</code>")
    if alert.min_price is not None or alert.max_price is not None:
        minimum = (
            format_price(alert.min_price)
            if alert.min_price is not None
            else "sin mínimo"
        )
        maximum = (
            format_price(alert.max_price)
            if alert.max_price is not None
            else "sin máximo"
        )
        lines.append(f"💶 <b>{minimum} – {maximum}</b>")
    if "wallapop" in alert.platforms:
        shipping = (
            "📦 <i>solo con envío</i>"
            if alert.wallapop_shipping
            else "📦 <i>envío indiferente</i>"
        )
        lines.append(shipping)
        if alert.radius_km is None:
            lines.append("🌍 <i>sin límite de distancia</i>")
        elif alert.origin_latitude is None or alert.origin_longitude is None:
            lines.append(
                f"📏 <i>hasta {alert.radius_km} km · falta /ubicacion</i>"
            )
        else:
            suffix = (
                " (solo Wallapop)" if len(alert.platforms) > 1 else ""
            )
            lines.append(
                f"📏 <i>hasta {alert.radius_km} km{suffix}</i>"
            )
    if alert.exclude_words:
        lines.append(f"🚫 <i>excluye: {html.escape(alert.exclude_words)}</i>")

    extra: list[str] = []
    if alert.wallapop_category_id:
        extra.append(f"cat. Wallapop {alert.wallapop_category_id}")
    if alert.vinted_catalog_ids:
        extra.append(
            "cat. Vinted " + ",".join(str(v) for v in alert.vinted_catalog_ids)
        )
    if alert.vinted_brand_ids:
        extra.append(
            "marcas " + ",".join(str(v) for v in alert.vinted_brand_ids)
        )
    if alert.vinted_condition_ids:
        extra.append(
            "estado " + ",".join(str(v) for v in alert.vinted_condition_ids)
        )
    if extra:
        lines.append("🎛 <i>" + " · ".join(extra) + "</i>")

    status = "🟢 <b>activa</b>" if alert.active else "⏸ <b>pausada</b>"
    strict = " · 🎯 estricto" if alert.strict_keywords else ""
    lines.append(
        f"⏱ <i>cada {alert.interval_seconds}s</i> · {status}{strict}"
    )
    if alert.last_checked_at:
        checked_text = format_local_time(alert.last_checked_at)
        if alert.last_check_ok is False:
            reason = html.escape(
                (alert.last_check_error or "error").strip()
            )
            lines.append(f"👁 <i>último intento: {checked_text}</i>")
            lines.append(f"⚠️ <i>falló: {reason}</i>")
        elif alert.last_check_ok is True:
            lines.append(
                f"👁 <i>última comprobación correcta: {checked_text}</i>"
            )
        else:
            lines.append(f"👁 <i>último intento: {checked_text}</i>")
    else:
        lines.append("👁 <i>sin comprobaciones todavía</i>")

    if alert.active and alert.last_checked_at:
        try:
            checked = datetime.fromisoformat(alert.last_checked_at)
        except ValueError:
            checked = None
        if checked is not None:
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - checked).total_seconds()
            if age > alert.interval_seconds * 3:
                lines.append(
                    f"⚠️ <i>sin intentos desde hace {format_age(age)}</i>"
                )
    return "\n".join(lines)


def split_message(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = block
    if current:
        chunks.append(current)
    return chunks


async def send_long(update: Update, text: str) -> None:
    message = update.effective_message
    if message is None:
        return
    for chunk in split_message(text):
        await message.reply_text(
            chunk, parse_mode="HTML", disable_web_page_preview=True
        )


async def fetch_owned_alert(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw_id: str
) -> Alert | None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return None
    try:
        alert_id = int(raw_id)
    except (TypeError, ValueError):
        await message.reply_text(
            "Indica un número de búsqueda válido. Mira /lista."
        )
        return None
    alert = await _db(context).get_alert(alert_id)
    if alert is None or alert.chat_id != chat.id:
        await message.reply_text(f"No encontré la búsqueda #{alert_id}.")
        return None
    return alert


def format_uptime(seconds: int) -> str:
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def parse_toggle(value: str) -> bool:
    normalized = value.lower()
    if normalized in {"on", "si", "sí", "true", "1", "activar"}:
        return True
    if normalized in {"off", "no", "false", "0", "desactivar"}:
        return False
    raise ValueError("usa on u off")


# --------------------------------------------------------------------------- #
# Comandos básicos
# --------------------------------------------------------------------------- #


async def help_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await send_long(update, f"{HELP_TEXT}\n\n<i>v{__version__}</i>")


async def list_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat is None:
        return
    alerts = await _db(context).list_alerts(chat_id=chat.id)
    if not alerts:
        await update.effective_message.reply_text(
            "Todavía no tienes búsquedas. Crea la primera con /nuevo."
        )
        return
    body = "\n\n".join(format_alert(alert) for alert in alerts)
    await send_long(update, f"🔎 <b>Tus búsquedas ({len(alerts)})</b>\n\n{body}")


async def view_alert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.effective_message.reply_text("Uso: /ver <id>")
        return
    alert = await fetch_owned_alert(update, context, context.args[0])
    if alert is not None:
        await send_long(update, format_alert(alert))


async def pause_alert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.effective_message.reply_text("Uso: /pausar <id>")
        return
    alert = await fetch_owned_alert(update, context, context.args[0])
    if alert is None:
        return
    await _db(context).update_alert(alert.id, active=False)
    await update.effective_message.reply_text(
        f"⏸ Búsqueda #{alert.id} pausada. /reanudar {alert.id} para activarla."
    )


async def resume_alert(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not context.args:
        await update.effective_message.reply_text("Uso: /reanudar <id>")
        return
    alert = await fetch_owned_alert(update, context, context.args[0])
    if alert is None:
        return
    await _db(context).update_alert(alert.id, active=True)
    await update.effective_message.reply_text(
        f"▶️ Búsqueda #{alert.id} reactivada."
    )


async def delete_alert(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if not context.args:
        await update.effective_message.reply_text("Uso: /borrar <id>")
        return
    alert = await fetch_owned_alert(update, context, context.args[0])
    if alert is None:
        return
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🗑 Sí, borrar", callback_data=f"del:{alert.id}:yes"
                ),
                InlineKeyboardButton(
                    "Cancelar", callback_data=f"del:{alert.id}:no"
                ),
            ]
        ]
    )
    await update.effective_message.reply_text(
        f"¿Seguro que quieres borrar la búsqueda #{alert.id} "
        f"(<b>{html.escape(alert.name)}</b>)?",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


# --------------------------------------------------------------------------- #
# /ubicacion
# --------------------------------------------------------------------------- #


def _location_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[KeyboardButton("📍 Enviar mi ubicación", request_location=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


async def location_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    args = context.args or []
    db = _db(context)

    if args and args[0].lower() in {"borrar", "quitar", "delete", "-"}:
        removed = await db.delete_location(chat.id)
        await message.reply_text(
            (
                "🗑 Ubicación borrada. Las búsquedas con distancia volverán a"
                " mostrar todo el feed hasta que definas otra."
                if removed
                else "No había ninguna ubicación guardada."
            ),
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if args:
        try:
            latitude, longitude = parse_coordinates(" ".join(args))
        except ValueError as exc:
            await message.reply_text(f"⚠️ {exc}")
            return
        await db.set_location(chat.id, latitude, longitude)
        await message.reply_text(
            f"📌 Origen guardado: <code>{latitude:.5f}, {longitude:.5f}</code>\n"
            "Todas tus búsquedas con distancia usarán este punto.",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    current = await db.get_location(chat.id)
    lines = ["📍 <b>Tu ubicación</b>", ""]
    if current is None:
        lines.append("Todavía no has definido un origen.")
    else:
        lines.append(
            "Origen actual:"
            f" <code>{current[0]:.5f}, {current[1]:.5f}</code>"
        )
    lines += [
        "",
        "Pulsa el botón para enviarla o escríbela a mano:",
        "<code>/ubicacion 41.3874, 2.1686</code>",
        "Para borrarla: <code>/ubicacion borrar</code>",
        "",
        (
            "<i>Solo se usa en Wallapop: Vinted no permite filtrar por"
            " distancia.</i>"
        ),
    ]
    await message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=_location_keyboard(),
    )


async def location_shared(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or message.location is None:
        return
    latitude = message.location.latitude
    longitude = message.location.longitude
    await _db(context).set_location(chat.id, latitude, longitude)
    await message.reply_text(
        f"📌 Origen guardado: <code>{latitude:.5f}, {longitude:.5f}</code>\n"
        "Puedes limitar la distancia con"
        " <code>/editar &lt;id&gt; distancia 25</code>.",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )


def format_status(stats: dict[str, int], status: dict[str, object]) -> str:
    lines = [
        "🤖 <b>Estado del bot</b>",
        (
            f"🧩 <b>Versión:</b> <code>v{__version__}</code> ·"
            f" <i>{__release_date__}</i>"
        ),
        (
            f"⏳ <b>Activo:</b>"
            f" <i>{format_uptime(int(status['uptime_seconds']))}</i>"
        ),
        (
            f"🔎 <b>Búsquedas:</b> {stats['active_alerts']} activas de"
            f" {stats['alerts']}"
        ),
        f"👁 <b>Anuncios:</b> {stats['seen_items']} registrados",
    ]
    cooldowns = status.get("cooldowns") or {}
    if cooldowns:
        text = ", ".join(
            f"{PLATFORM_LABELS.get(platform, platform)} {int(seconds)}s"
            for platform, seconds in dict(cooldowns).items()
        )
        lines.append(f"🚧 <b>Enfriando:</b> <i>{text}</i>")
    last_cycle = status.get("last_cycle_seconds_ago")
    if isinstance(last_cycle, int):
        lines.append(
            f"⚙️ <b>Último ciclo:</b> <i>hace {format_age(last_cycle)} ·"
            f" {status.get('cycle_alerts', 0)} alertas</i>"
        )
    return "\n".join(lines)


async def status_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    stats = await _db(context).stats()
    status = _tracker(context).status()
    await send_long(update, format_status(stats, status))


# --------------------------------------------------------------------------- #
# /actualizar
# --------------------------------------------------------------------------- #


def _is_admin(update: Update, settings: Settings) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.id in settings.effective_admin_chat_ids


def prepare_export(
    path: Path, threshold: int = EXPORT_GZIP_THRESHOLD
) -> tuple[Path, bool]:
    """Devuelve (archivo a enviar, es_temporal). Comprime si es grande."""
    if path.stat().st_size <= threshold:
        return path, False

    fd, name = tempfile.mkstemp(
        prefix="bot-tracker-", suffix=".jsonl.gz"
    )
    os.close(fd)
    target = Path(name)
    try:
        with path.open("rb") as source, gzip.open(target, "wb") as dest:
            shutil.copyfileobj(source, dest)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return target, True


async def export_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    if message is None:
        return
    settings = _settings(context)
    if not _is_admin(update, settings):
        await message.reply_text(
            "Solo el administrador puede exportar los anuncios."
        )
        return
    if not settings.listings_enabled:
        await message.reply_text(
            "La recogida de anuncios está desactivada."
        )
        return

    path = settings.listings_path
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    if size <= 0:
        await message.reply_text("Aún no hay anuncios guardados.")
        return

    await message.reply_text("📤 Preparando archivo…")
    try:
        send_path, temporary = await asyncio.to_thread(
            prepare_export, path
        )
    except Exception:
        logger.exception("No se pudo preparar el archivo de anuncios")
        await message.reply_text("⚠️ No pude preparar el archivo.")
        return

    try:
        size_mb = send_path.stat().st_size / (1024 * 1024)
        caption = f"📄 <b>Anuncios</b> · {size_mb:.1f} MB"
        filename = send_path.name
        if temporary:
            caption += " · comprimido"
            filename = "listings.jsonl.gz"
        with send_path.open("rb") as handle:
            await message.reply_document(
                document=InputFile(handle, filename=filename),
                caption=caption,
                parse_mode="HTML",
            )
    except Exception:
        logger.exception("No se pudo enviar el archivo de anuncios")
        await message.reply_text("⚠️ No pude enviar el archivo.")
    finally:
        if temporary:
            send_path.unlink(missing_ok=True)


def _update_lock() -> Path:
    return ROOT / ".update-lock"


def build_iphone_alert(chat_id: int, settings: Settings) -> NewAlert:
    """Búsqueda de prueba: iPhone en ambas plataformas y sin filtros."""
    return NewAlert(
        chat_id=chat_id,
        name=IPHONE_ALERT_NAME,
        platforms=["wallapop", "vinted"],
        keywords="iphone",
        wallapop_shipping=False,
        strict_keywords=False,
        interval_seconds=settings.min_interval,
        notify_existing=True,
    )


async def iphone_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return

    settings = _settings(context)
    if not _is_admin(update, settings):
        await message.reply_text(
            "⛔ Solo el administrador puede usar /iphone."
        )
        return

    db = _db(context)
    alerts = await db.list_alerts(chat_id=chat.id)
    existing = [alert for alert in alerts if alert.name == IPHONE_ALERT_NAME]
    for alert in existing:
        await db.delete_alert(alert.id)

    if existing:
        await message.reply_text(
            "🧪 Búsqueda de prueba iPhone desactivada y eliminada."
        )
        return

    alert = await db.create_alert(build_iphone_alert(chat.id, settings))
    await send_long(
        update,
        "🧪 <b>Búsqueda de prueba creada</b>\n\n"
        + format_alert(alert)
        + "\n\nEscribe /iphone otra vez para desactivarla.",
    )


async def update_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.effective_message
    if message is None:
        return
    if not _is_admin(update, _settings(context)):
        await message.reply_text(
            "⛔ Solo el administrador del bot puede actualizarlo."
        )
        return
    if _update_lock().exists():
        await message.reply_text(
            "⏳ Ya hay una actualización en curso. Espera a que termine."
        )
        return

    try:
        remote = await asyncio.to_thread(fetch_remote_version)
    except (OSError, ValueError) as exc:
        await message.reply_text(
            f"⚠️ No pude comprobar la última versión: {exc}"
        )
        return

    if not is_newer(remote, __version__):
        await message.reply_text(
            f"✅ Ya estás en la última versión (v{__version__})."
        )
        return

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Sí, actualizar", callback_data="upd:yes"
                ),
                InlineKeyboardButton(
                    "Cancelar", callback_data="upd:no"
                ),
            ]
        ]
    )
    await message.reply_text(
        f"🔄 Versión actual: <b>v{__version__}</b>\n"
        f"🆕 Disponible: <b>v{remote}</b>\n\n"
        "¿Actualizar ahora? El bot estará offline unos 20-30 s.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def update_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    assert query is not None
    settings = _settings(context)
    if not _is_admin(update, settings):
        await query.answer("Sin permiso", show_alert=True)
        return

    await query.answer()
    if query.data == "upd:no":
        await query.edit_message_text("Actualización cancelada.")
        return

    if _update_lock().exists():
        await query.edit_message_text(
            "⏳ Ya hay una actualización en curso. Espera a que termine."
        )
        return

    script = ROOT / "deploy" / "self-update.sh"
    if not script.is_file():
        await query.edit_message_text(
            "⚠️ No encuentro deploy/self-update.sh en la instalación."
        )
        return

    chat = update.effective_chat
    if chat is None:
        return

    try:
        await asyncio.create_subprocess_exec(
            "bash",
            str(script),
            str(chat.id),
            cwd=str(ROOT),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        await query.edit_message_text(f"⚠️ No pude iniciar la actualización: {exc}")
        return

    await query.edit_message_text(
        "🔄 Actualización iniciada. El bot se reiniciará y te avisaré al"
        " terminar."
    )


# --------------------------------------------------------------------------- #
# /probar
# --------------------------------------------------------------------------- #


async def test_alert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.effective_message.reply_text("Uso: /probar <id>")
        return
    alert = await fetch_owned_alert(update, context, context.args[0])
    if alert is None:
        return

    await update.effective_message.reply_text("🔎 Consultando ahora mismo…")
    results = await _tracker(context).preview(alert)

    lines: list[str] = [f"🧪 <b>Prueba de #{alert.id}</b>"]
    for platform, listings, error, muted_count in results:
        label = PLATFORM_LABELS.get(platform, platform)
        if error:
            lines.append(f"⚠️ <b>{label}</b>: {html.escape(error)}")
            continue
        if not listings:
            if muted_count:
                plural = "s" if muted_count != 1 else ""
                lines.append(
                    f"· <b>{label}</b>: {muted_count} silenciado{plural},"
                    " sin resultados visibles"
                )
            else:
                lines.append(f"· <b>{label}</b>: sin resultados ahora mismo")
            continue
        lines.append(f"<b>{label}</b>")
        for listing in listings:
            price = format_price(listing.price) if listing.price is not None else "?"
            extra: list[str] = []
            distance = listing_distance_km(listing, alert)
            if distance is not None:
                extra.append(format_distance(distance))
            if is_outside_spain(listing.country_code):
                extra.append(
                    f"{country_label(listing.country_code)} · fuera de España"
                )
            suffix = f" · {' · '.join(extra)}" if extra else ""
            lines.append(
                f"• <a href=\"{html.escape(listing.url, quote=True)}\">"
                f"{html.escape(listing.title)}</a> — <b>{price}</b>{suffix}"
            )
        if muted_count:
            plural = "s" if muted_count != 1 else ""
            lines.append(
                f"<i>{muted_count} silenciado{plural} oculto{plural}</i>"
            )
    await send_long(update, "\n".join(lines))


# --------------------------------------------------------------------------- #
# /editar
# --------------------------------------------------------------------------- #


async def edit_alert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    args = context.args or []
    if len(args) < 3:
        await send_long(
            update,
            "Uso: <code>/editar &lt;id&gt; &lt;campo&gt; &lt;valor&gt;</code>\n\n"
            "Campos: nombre, palabras, min, max, intervalo, excluir,"
            " plataformas, estricto, envio, distancia.\n"
            "Ej.: <code>/editar 3 min 100</code> · "
            "<code>/editar 3 estricto off</code>",
        )
        return

    alert = await fetch_owned_alert(update, context, args[0])
    if alert is None:
        return

    field = args[1].lower()
    value = " ".join(args[2:]).strip()
    settings = _settings(context)
    db = _db(context)

    try:
        if field == "nombre":
            await db.update_alert(alert.id, name=value[:80])
        elif field == "palabras":
            if not value:
                raise ValueError("las palabras clave no pueden estar vacías")
            await db.update_alert(alert.id, keywords=value)
        elif field in {"min", "max"}:
            price = None if value in {"-", ""} else parse_price(value)
            if field == "min":
                await db.update_alert(alert.id, min_price=price)
            else:
                await db.update_alert(alert.id, max_price=price)
        elif field == "intervalo":
            try:
                interval = int(value)
            except ValueError as exc:
                raise ValueError(
                    "el intervalo debe ser un número de segundos"
                ) from exc
            interval = max(interval, settings.min_interval)
            if interval > 3600:
                raise ValueError("el intervalo máximo es 3600 segundos")
            await db.update_alert(alert.id, interval_seconds=interval)
        elif field in {"excluir", "excluidas"}:
            exclude = "" if value in {"-", ""} else value
            await db.update_alert(alert.id, exclude_words=exclude)
        elif field in {"plataformas", "plataforma"}:
            raw = value.lower()
            if raw in {"ambas", "ambos", "both", "wallapop,vinted", "vinted,wallapop"}:
                platforms = ["wallapop", "vinted"]
            elif raw in {"wallapop", "vinted"}:
                platforms = [raw]
            else:
                raise ValueError("usa wallapop, vinted o ambas")
            await db.update_alert(alert.id, platforms=platforms)
        elif field in {"estricto", "strict"}:
            await db.update_alert(
                alert.id, strict_keywords=parse_toggle(value)
            )
        elif field in {"envio", "envío", "shipping"}:
            await db.update_alert(
                alert.id, wallapop_shipping=parse_toggle(value)
            )
        elif field in {"distancia", "radio", "distance"}:
            radius = parse_distance(value)
            if radius is not None:
                if "wallapop" not in alert.platforms:
                    raise ValueError(
                        "la distancia solo se aplica a Wallapop; añade esa"
                        " plataforma primero"
                    )
                origin = await db.get_location(alert.chat_id)
                if origin is None:
                    raise ValueError(
                        "primero comparte tu ubicación con /ubicacion y"
                        " vuelve a intentarlo"
                    )
            await db.update_alert(alert.id, radius_km=radius)
        else:
            raise ValueError(f"campo desconocido: {field}")
    except ValueError as exc:
        await update.effective_message.reply_text(f"⚠️ {exc}")
        return

    updated = await db.get_alert(alert.id)
    if updated is not None:
        await send_long(update, f"✅ Actualizada\n\n{format_alert(updated)}")


# --------------------------------------------------------------------------- #
# /avanzado
# --------------------------------------------------------------------------- #

ADVANCED_KEYS = {
    "wallapop_category": ("wallapop_category_id", "int"),
    "vinted_catalog": ("vinted_catalog_ids", "ids"),
    "vinted_brand": ("vinted_brand_ids", "ids"),
    "vinted_condition": ("vinted_condition_ids", "ids"),
}

ADVANCED_HELP = (
    "Uso: <code>/avanzado &lt;id&gt; clave=valor</code>\n\n"
    "Claves disponibles:\n"
    "· <code>wallapop_category=ID</code>\n"
    "· <code>vinted_catalog=ID</code>\n"
    "· <code>vinted_brand=ID,ID</code>\n"
    "· <code>vinted_condition=ID</code>\n\n"
    "Los IDs se leen en la URL de la web: por ejemplo, una categoría de"
    " Vinted aparece como <code>?catalog[]=1904</code>.\n"
    "Usa <code>-</code> para borrar un filtro.\n\n"
    "Ej.: <code>/avanzado 3 vinted_brand=53,417</code>"
)


async def advanced_alert(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    args = context.args or []
    if len(args) < 2 or any("=" not in pair for pair in args[1:]):
        await send_long(update, ADVANCED_HELP)
        return

    alert = await fetch_owned_alert(update, context, args[0])
    if alert is None:
        return

    updates: dict[str, Any] = {}
    try:
        for pair in args[1:]:
            key, raw_value = pair.split("=", 1)
            key = key.strip().lower()
            raw_value = raw_value.strip()
            if key not in ADVANCED_KEYS:
                raise ValueError(
                    f"clave desconocida: {key}. Válidas: "
                    + ", ".join(ADVANCED_KEYS)
                )
            column, kind = ADVANCED_KEYS[key]
            if raw_value in {"-", ""}:
                updates[column] = None if kind == "int" else []
            elif kind == "int":
                updates[column] = int(raw_value)
            else:
                updates[column] = [int(part) for part in raw_value.split(",") if part.strip()]
    except ValueError as exc:
        await update.effective_message.reply_text(
            f"⚠️ {html.escape(str(exc))}\n\n{ADVANCED_HELP}",
            parse_mode="HTML",
        )
        return

    updated = await _db(context).update_alert(alert.id, **updates)
    if updated is not None:
        await send_long(update, f"✅ Filtros actualizados\n\n{format_alert(updated)}")


# --------------------------------------------------------------------------- #
# Asistente /nuevo
# --------------------------------------------------------------------------- #


def _wizard(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    return context.user_data.setdefault("wizard", {})


DISTANCE_PRESETS = (
    ("none", "🌍 Sin límite (todo el feed)"),
    ("5", "5 km"),
    ("10", "10 km"),
    ("25", "25 km"),
    ("50", "50 km"),
    ("100", "100 km"),
    ("200", "200 km"),
)


def _distance_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    DISTANCE_PRESETS[0][1], callback_data="wizdist:none"
                )
            ],
            [
                InlineKeyboardButton(label, callback_data=f"wizdist:{value}")
                for value, label in DISTANCE_PRESETS[1:4]
            ],
            [
                InlineKeyboardButton(label, callback_data=f"wizdist:{value}")
                for value, label in DISTANCE_PRESETS[4:7]
            ],
            [
                InlineKeyboardButton(
                    "✏️ Otra distancia", callback_data="wizdist:custom"
                )
            ],
        ]
    )


async def _ask_exclude(
    update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = False
) -> int:
    text = (
        "(6/8) Palabras o frases que deben excluirse, separadas por comas."
        " Ej: <code>roto, para piezas, bisagras</code>.\n"
        "Escribe <code>-</code> o pulsa <b>Ninguna</b> si no quieres excluir"
        " nada."
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🚫 Ninguna", callback_data="wizexclude:none"
                )
            ]
        ]
    )
    query = update.callback_query
    if edit and query is not None:
        await query.edit_message_text(
            text, parse_mode="HTML", reply_markup=keyboard
        )
    else:
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=keyboard
        )
    return WIZ_EXCLUDE


async def _ask_distance(
    update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = False
) -> int:
    query = update.callback_query
    chat = update.effective_chat
    wizard = _wizard(context)

    if "wallapop" not in wizard.get("platforms", []):
        wizard["radius_km"] = None
        text = (
            "(5/8) Vinted no permite filtrar por distancia: se buscará en"
            " todo su catálogo.\n\n"
            "(6/8) Palabras o frases que deben excluirse, separadas por comas."
            " Ej: <code>roto, para piezas</code>.\n"
            "Escribe <code>-</code> si no quieres excluir nada."
        )
        if edit and query is not None:
            await query.edit_message_text(text, parse_mode="HTML")
        else:
            await update.effective_message.reply_text(
                text, parse_mode="HTML"
            )
        return WIZ_EXCLUDE

    origin = await _db(context).get_location(chat.id) if chat else None
    if origin is None:
        origin_line = (
            "⚠️ Aún no has definido tu ubicación: elige un radio y te pediré"
            " que la compartas, o usa /ubicacion."
        )
    else:
        origin_line = f"📍 Origen: <code>{origin[0]:.4f}, {origin[1]:.4f}</code>"

    text = (
        "(5/8) ¿A qué distancia de tu origen busco en Wallapop?\n\n"
        f"{origin_line}\n\n"
        "Por defecto <b>sin límite</b>: verás todo el feed, también anuncios"
        " de Portugal, Italia y otros países."
    )
    if edit and query is not None:
        await query.edit_message_text(
            text, parse_mode="HTML", reply_markup=_distance_keyboard()
        )
    else:
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=_distance_keyboard()
        )
    return WIZ_DISTANCE


async def _apply_distance(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    radius: int | None,
    edit: bool = False,
) -> int:
    chat = update.effective_chat
    wizard = _wizard(context)
    query = update.callback_query

    if radius is not None:
        origin = await _db(context).get_location(chat.id) if chat else None
        if origin is None:
            wizard["pending_radius_km"] = radius
            wizard["radius_km"] = None
            text = (
                f"📏 Radio elegido: <b>{radius} km</b>.\n\n"
                "Para aplicarlo necesito tu ubicación: pulsa el botón de abajo"
                " o usa /ubicacion."
            )
            if edit and query is not None:
                await query.edit_message_text(
                    text,
                    parse_mode="HTML",
                    reply_markup=_location_keyboard(),
                )
            else:
                await update.effective_message.reply_text(
                    text,
                    parse_mode="HTML",
                    reply_markup=_location_keyboard(),
                )
            return WIZ_DISTANCE

    wizard.pop("pending_radius_km", None)
    wizard["radius_km"] = radius
    return await _ask_exclude(update, context, edit=edit)


async def new_distance_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    choice = query.data.split(":", 1)[1]
    if choice == "custom":
        await query.edit_message_text(
            "(5/8) Escribe el radio en km (1-500) o <code>todo</code> para"
            " sin límite.",
            parse_mode="HTML",
        )
        return WIZ_DISTANCE
    radius = None if choice == "none" else int(choice)
    return await _apply_distance(update, context, radius, edit=True)


async def new_distance_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    text = (update.effective_message.text or "").strip()
    try:
        radius = parse_distance(text)
    except ValueError as exc:
        await update.effective_message.reply_text(f"⚠️ {exc}")
        return WIZ_DISTANCE
    return await _apply_distance(update, context, radius, edit=False)


async def new_distance_location(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None or message.location is None:
        return WIZ_DISTANCE
    await _db(context).set_location(
        chat.id, message.location.latitude, message.location.longitude
    )
    wizard = _wizard(context)
    radius = wizard.pop("pending_radius_km", None)
    if radius is not None:
        wizard["radius_km"] = radius
    await message.reply_text(
        "📌 Origen guardado:"
        f" <code>{message.location.latitude:.5f},"
        f" {message.location.longitude:.5f}</code>",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    return await _ask_exclude(update, context, edit=False)



async def start_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["wizard"] = {}
    await update.effective_message.reply_text(
        "🆕 <b>Nueva búsqueda</b> (1/8)\n\n"
        "¿Cómo la llamamos? Ej: <i>PS5 barata</i>\n\n"
        "<i>Escribe /cancelar para salir.</i>",
        parse_mode="HTML",
    )
    return WIZ_NAME


async def new_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    name = (update.effective_message.text or "").strip()[:80]
    if not name:
        await update.effective_message.reply_text("Necesito un nombre.")
        return WIZ_NAME
    _wizard(context)["name"] = name
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Wallapop", callback_data="wizpf:wallapop")],
            [InlineKeyboardButton("Vinted", callback_data="wizpf:vinted")],
            [InlineKeyboardButton("Ambas", callback_data="wizpf:both")],
        ]
    )
    await update.effective_message.reply_text(
        "(2/8) ¿Dónde buscamos?", reply_markup=keyboard
    )
    return WIZ_PLATFORMS


async def new_platforms(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    choice = query.data.split(":", 1)[1]
    mapping = {
        "wallapop": ["wallapop"],
        "vinted": ["vinted"],
        "both": ["wallapop", "vinted"],
    }
    platforms = mapping.get(choice)
    if platforms is None:
        return WIZ_PLATFORMS
    _wizard(context)["platforms"] = platforms
    label = " + ".join(PLATFORM_LABELS[p] for p in platforms)
    await query.edit_message_text(
        f"🏪 Plataformas: <b>{label}</b>\n\n"
        "(3/8) ¿Qué palabras clave busco? Ej: <i>playstation 5</i>",
        parse_mode="HTML",
        reply_markup=None,
    )
    return WIZ_KEYWORDS


async def new_keywords(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    keywords = (update.effective_message.text or "").strip()
    if not keywords:
        await update.effective_message.reply_text(
            "Necesito al menos una palabra clave."
        )
        return WIZ_KEYWORDS
    _wizard(context)["keywords"] = keywords
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "💶 Sin filtro", callback_data="wizprice:none"
                )
            ]
        ]
    )
    await update.effective_message.reply_text(
        "(4/8) Precio: <code>mín-máx</code>.\n\n"
        "Ejemplos: <code>100-400</code>, <code>100-</code> (solo mínimo),"
        " <code>-400</code> (solo máximo), <code>-</code> (sin filtro).\n\n"
        "También puedes pulsar <b>Sin filtro</b>.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )
    return WIZ_PRICE


async def _apply_price(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    minimum: float | None,
    maximum: float | None,
    edit: bool = False,
) -> int:
    wizard = _wizard(context)
    wizard["min_price"] = minimum
    wizard["max_price"] = maximum
    return await _ask_distance(update, context, edit=edit)


async def new_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.effective_message.text or ""
    try:
        minimum, maximum = parse_price_range(text)
    except ValueError as exc:
        await update.effective_message.reply_text(f"⚠️ {exc}")
        return WIZ_PRICE
    return await _apply_price(update, context, minimum, maximum)


async def new_price_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    if query.data != "wizprice:none":
        return WIZ_PRICE
    return await _apply_price(update, context, None, None, edit=True)


async def _apply_exclude(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    exclude: str,
    edit: bool = False,
) -> int:
    _wizard(context)["exclude_words"] = exclude
    return await _ask_interval(update, context, edit=edit)


async def new_exclude(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    text = (update.effective_message.text or "").strip()
    return await _apply_exclude(
        update, context, "" if text == "-" else text
    )


async def new_exclude_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    return await _apply_exclude(update, context, "", edit=True)


async def _ask_interval(
    update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = False
) -> int:
    settings = _settings(context)
    text = (
        "(7/8) ¿Cada cuántos segundos reviso?"
        f" Mínimo {settings.min_interval}, por defecto"
        f" {settings.default_interval}. Escribe <code>-</code> o pulsa el"
        " botón."
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"⏱ Por defecto ({settings.default_interval} s)",
                    callback_data="wizinterval:default",
                )
            ]
        ]
    )
    query = update.callback_query
    if edit and query is not None:
        await query.edit_message_text(
            text, parse_mode="HTML", reply_markup=keyboard
        )
    else:
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=keyboard
        )
    return WIZ_INTERVAL


async def _ask_notify(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    interval: int,
    edit: bool = False,
) -> int:
    _wizard(context)["interval_seconds"] = interval
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔔 Sí, avisar de los ya publicados",
                    callback_data="wiznotify:yes",
                )
            ],
            [
                InlineKeyboardButton(
                    "🤫 No, solo anuncios nuevos", callback_data="wiznotify:no"
                )
            ],
        ]
    )
    text = (
        "(8/8) ¿Quieres que avise también de los anuncios que ya existen?"
        "\n\nLo normal es <b>No</b>: solo te llegarán los que se publiquen"
        " a partir de ahora."
    )
    query = update.callback_query
    if edit and query is not None:
        await query.edit_message_text(
            text, parse_mode="HTML", reply_markup=keyboard
        )
    else:
        await update.effective_message.reply_text(
            text, parse_mode="HTML", reply_markup=keyboard
        )
    return WIZ_NOTIFY


async def new_interval(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    settings = _settings(context)
    text = (update.effective_message.text or "").strip()
    if text in {"-", ""}:
        interval = settings.default_interval
    else:
        try:
            interval = int(text)
        except ValueError:
            await update.effective_message.reply_text(
                "Escribe un número de segundos, <code>-</code> o pulsa el"
                " botón.",
                parse_mode="HTML",
            )
            return WIZ_INTERVAL
        interval = max(interval, settings.min_interval)
        if interval > 3600:
            await update.effective_message.reply_text(
                "El máximo son 3600 segundos (1 hora)."
            )
            return WIZ_INTERVAL
    return await _ask_notify(update, context, interval)


async def new_interval_choice(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    settings = _settings(context)
    return await _ask_notify(
        update, context, settings.default_interval, edit=True
    )


async def new_notify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    assert query is not None
    await query.answer()
    notify_existing = query.data.split(":", 1)[1] == "yes"
    wizard = _wizard(context)

    try:
        new = NewAlert(
            chat_id=update.effective_chat.id,
            name=wizard["name"],
            platforms=wizard["platforms"],
            keywords=wizard["keywords"],
            min_price=wizard.get("min_price"),
            max_price=wizard.get("max_price"),
            exclude_words=wizard.get("exclude_words", ""),
            interval_seconds=wizard["interval_seconds"],
            notify_existing=notify_existing,
            radius_km=wizard.get("radius_km"),
        )
    except KeyError:
        await query.edit_message_text(
            "Se perdió el estado del asistente. Empieza de nuevo con /nuevo."
        )
        context.user_data.pop("wizard", None)
        return ConversationHandler.END

    alert = await _db(context).create_alert(new)
    await query.edit_message_text(
        f"✅ Búsqueda #{alert.id} creada. La primera comprobación llegará en"
        " unos segundos.",
        reply_markup=None,
    )
    await send_long(
        update,
        format_alert(alert)
        + "\n\n"
        + (
            "Te avisaré de los anuncios nuevos. Si quieres ver qué hay ahora,"
            f" usa /probar {alert.id}."
            if not notify_existing
            else "También te avisaré de los anuncios ya publicados en la"
            " primera pasada."
        )
        + (
            f"\n\n🎯 Modo estricto activado: descarto anuncios cuyo título no"
            f" contenga ninguna palabra clave. Desactívalo con"
            f" /editar {alert.id} estricto off."
            if alert.strict_keywords
            else ""
        )
        + (
            f"\n\n📦 Solo avisaré anuncios de Wallapop con envío disponible."
            f" Desactívalo con /editar {alert.id} envio off."
            if "wallapop" in alert.platforms
            else ""
        )
        + (
            (
                f"\n\n📏 Solo avisaré anuncios de Wallapop a menos de"
                f" {alert.radius_km} km de tu ubicación."
                if alert.radius_km is not None
                else "\n\n🌍 Sin límite de distancia: te avisaré de todo el"
                " feed de Wallapop, también de otros países."
            )
            if "wallapop" in alert.platforms
            else ""
        )
        + (
            "\n\n📈📉 Los cambios de precio de anuncios que ya te he avisado"
            " se avisan siempre, tanto subidas como bajadas."
        ),
    )
    context.user_data.pop("wizard", None)
    return ConversationHandler.END


async def cancel_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.pop("wizard", None)
    await update.effective_message.reply_text("Creación cancelada.")
    return ConversationHandler.END


# --------------------------------------------------------------------------- #
# Callbacks de avisos y borrado
# --------------------------------------------------------------------------- #


async def mute_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    assert query is not None
    chat = update.effective_chat
    if chat is None:
        return
    try:
        alert_id = int(query.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return

    alert = await _db(context).get_alert(alert_id)
    if alert is None or alert.chat_id != chat.id:
        await query.answer("Esa búsqueda ya no existe", show_alert=True)
        return

    await _db(context).update_alert(alert.id, active=False)
    await query.answer("Búsqueda silenciada")
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    await _notifier(context).send_text(
        chat.id,
        f"🔕 Búsqueda <b>#{alert.id}</b> ({html.escape(alert.name)}) pausada."
        f" Usa /reanudar {alert.id} para volver a activarla.",
    )


async def delete_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    assert query is not None
    chat = update.effective_chat
    if chat is None:
        return
    parts = query.data.split(":")
    if len(parts) != 3:
        await query.answer()
        return
    try:
        alert_id = int(parts[1])
    except ValueError:
        await query.answer()
        return
    action = parts[2]

    alert = await _db(context).get_alert(alert_id)
    if alert is None or alert.chat_id != chat.id:
        await query.answer("Esa búsqueda ya no existe", show_alert=True)
        return

    if action == "yes":
        await _db(context).delete_alert(alert_id)
        await query.answer("Búsqueda eliminada")
        await query.edit_message_text(
            f"🗑 Búsqueda #{alert_id} eliminada.", reply_markup=None
        )
    else:
        await query.answer("Cancelado")
        await query.edit_message_text(
            "Operación cancelada.", reply_markup=None
        )


# --------------------------------------------------------------------------- #
# Silenciar anuncios concretos
# --------------------------------------------------------------------------- #


def _parse_mute_data(
    data: str | None, prefix: str
) -> tuple[str, str] | None:
    """Extrae (plataforma, id) de un callback muteitem/unmuteitem."""
    if not data:
        return None
    parts = data.split(":", 2)
    if len(parts) != 3 or parts[0] != prefix:
        return None
    source = parts[1].strip()
    item_id = parts[2].strip()
    if source not in PLATFORM_LABELS or not item_id:
        return None
    return source, item_id


def _message_listing_meta(
    message: object | None,
) -> tuple[str | None, str | None]:
    """Título y URL del anuncio a partir del aviso de Telegram."""
    if message is None:
        return None, None
    text = (
        getattr(message, "caption", None)
        or getattr(message, "text", None)
        or ""
    )
    title = None
    for line in text.splitlines():
        if line.startswith("🛒 "):
            title = line.removeprefix("🛒 ").strip() or None
            break
    url = None
    markup = getattr(message, "reply_markup", None)
    if markup is not None:
        for row in markup.inline_keyboard:
            for button in row:
                if getattr(button, "url", None):
                    url = button.url
                    break
            if url:
                break
    return title, url


def _muted_list_view(
    items: list[MutedItem], total: int
) -> tuple[str, InlineKeyboardMarkup | None]:
    if not items:
        return "🔕 No tienes anuncios silenciados.", None
    lines = ["🔕 <b>Anuncios silenciados</b>", ""]
    rows: list[list[InlineKeyboardButton]] = []
    for item in items:
        platform = PLATFORM_LABELS.get(item.source, item.source)
        label = item.title or f"{platform} · {item.item_id}"
        if item.url:
            lines.append(
                f"• <a href=\"{html.escape(item.url, quote=True)}\">"
                f"{html.escape(label)}</a> · {platform}"
            )
        else:
            lines.append(f"• {html.escape(label)} · {platform}")
        short = label if len(label) <= 24 else f"{label[:23]}…"
        rows.append(
            [
                InlineKeyboardButton(
                    f"🔔 Reactivar: {short}",
                    callback_data=(
                        f"unmuteitem:{item.source}:{item.item_id}"
                    ),
                )
            ]
        )
    if total > len(items):
        lines.append("")
        lines.append(f"… y {total - len(items)} más.")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def mute_item_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    assert query is not None
    chat = update.effective_chat
    if chat is None:
        return
    parsed = _parse_mute_data(query.data, "muteitem")
    if parsed is None:
        await query.answer()
        return
    source, item_id = parsed
    message = query.message
    title, url = _message_listing_meta(message)

    inserted = await _db(context).mute_item(
        chat.id, source, item_id, title, url
    )
    await query.answer(
        "Anuncio silenciado" if inserted else "Ya estaba silenciado"
    )

    # Quita solo el botón de silencio; el de abrir sigue disponible.
    markup = getattr(message, "reply_markup", None)
    if markup is not None:
        rows = [
            [
                button
                for button in row
                if not (button.callback_data or "").startswith(
                    "muteitem:"
                )
            ]
            for row in markup.inline_keyboard
        ]
        rows = [row for row in rows if row]
        try:
            await query.edit_message_reply_markup(
                InlineKeyboardMarkup(rows) if rows else None
            )
        except TelegramError:
            pass

    if not inserted:
        return

    label = title or f"{PLATFORM_LABELS[source]} · {item_id}"
    await _notifier(context).send_text(
        chat.id,
        f"🔕 Anuncio silenciado: <b>{html.escape(label)}</b>\n"
        "No volverás a recibir avisos de este anuncio en ninguna búsqueda.\n"
        "Puedes reactivarlo aquí o desde /silenciados.",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🔔 Reactivar",
                        callback_data=f"unmuteitem:{source}:{item_id}",
                    )
                ]
            ]
        ),
    )


async def unmute_item_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    assert query is not None
    chat = update.effective_chat
    if chat is None:
        return
    parsed = _parse_mute_data(query.data, "unmuteitem")
    if parsed is None:
        await query.answer()
        return
    source, item_id = parsed
    db = _db(context)
    removed = await db.unmute_item(chat.id, source, item_id)
    await query.answer(
        "Anuncio reactivado" if removed else "No estaba silenciado"
    )

    message = query.message
    message_text = getattr(message, "text", None) or ""
    if message_text.startswith("🔕 Anuncios silenciados"):
        items = await db.list_muted_items(chat.id, limit=20)
        total = await db.muted_count(chat.id)
        text, markup = _muted_list_view(items, total)
        try:
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
        except TelegramError:
            pass
        return

    try:
        await query.edit_message_text(
            "🔔 Anuncio reactivado.", reply_markup=None
        )
    except TelegramError:
        try:
            await query.edit_message_reply_markup(None)
        except TelegramError:
            pass


async def muted_list_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    chat = update.effective_chat
    message = update.effective_message
    if chat is None or message is None:
        return
    db = _db(context)
    items = await db.list_muted_items(chat.id, limit=20)
    total = await db.muted_count(chat.id)
    text, markup = _muted_list_view(items, total)
    await message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )


# --------------------------------------------------------------------------- #
# Registro
# --------------------------------------------------------------------------- #


def build_new_conversation() -> ConversationHandler:
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r"If 'per_message=False'.*",
            category=PTBUserWarning,
        )
        return _build_conversation()


def _build_conversation() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("nuevo", start_new)],
        states={
            WIZ_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, new_name)],
            WIZ_PLATFORMS: [CallbackQueryHandler(new_platforms, pattern=r"^wizpf:")],
            WIZ_KEYWORDS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, new_keywords)
            ],
            WIZ_PRICE: [
                CallbackQueryHandler(
                    new_price_choice, pattern=r"^wizprice:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, new_price),
            ],
            WIZ_DISTANCE: [
                CallbackQueryHandler(
                    new_distance_choice, pattern=r"^wizdist:"
                ),
                MessageHandler(filters.LOCATION, new_distance_location),
                MessageHandler(
                    filters.TEXT & ~filters.COMMAND, new_distance_text
                ),
            ],
            WIZ_EXCLUDE: [
                CallbackQueryHandler(
                    new_exclude_choice, pattern=r"^wizexclude:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, new_exclude),
            ],
            WIZ_INTERVAL: [
                CallbackQueryHandler(
                    new_interval_choice, pattern=r"^wizinterval:"
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, new_interval),
            ],
            WIZ_NOTIFY: [CallbackQueryHandler(new_notify, pattern=r"^wiznotify:")],
        },
        fallbacks=[CommandHandler("cancelar", cancel_new)],
        allow_reentry=True,
        conversation_timeout=600,
    )


def register_handlers(app: Application, settings: Settings) -> None:
    app.add_handler(TypeHandler(Update, enforce_auth), group=-1)
    app.add_handler(build_new_conversation())
    app.add_handler(CommandHandler(["start", "ayuda", "help"], help_command))
    app.add_handler(CommandHandler("lista", list_alerts))
    app.add_handler(CommandHandler("silenciados", muted_list_command))
    app.add_handler(CommandHandler("ver", view_alert))
    app.add_handler(CommandHandler("probar", test_alert))
    app.add_handler(CommandHandler("ubicacion", location_command))
    app.add_handler(MessageHandler(filters.LOCATION, location_shared))
    app.add_handler(CommandHandler("editar", edit_alert))
    app.add_handler(CommandHandler("avanzado", advanced_alert))
    app.add_handler(CommandHandler("pausar", pause_alert))
    app.add_handler(CommandHandler("reanudar", resume_alert))
    app.add_handler(CommandHandler("borrar", delete_alert))
    app.add_handler(CommandHandler("estado", status_command))
    app.add_handler(CommandHandler("exportar", export_command))
    app.add_handler(CommandHandler("actualizar", update_command))
    app.add_handler(CommandHandler("iphone", iphone_command))
    app.add_handler(CallbackQueryHandler(update_callback, pattern=r"^upd:"))
    app.add_handler(
        CallbackQueryHandler(mute_item_callback, pattern=r"^muteitem:")
    )
    app.add_handler(
        CallbackQueryHandler(unmute_item_callback, pattern=r"^unmuteitem:")
    )
    app.add_handler(CallbackQueryHandler(mute_callback, pattern=r"^mute:"))
    app.add_handler(CallbackQueryHandler(delete_callback, pattern=r"^del:"))
    app.add_handler(CommandHandler("cancelar", cancel_new))
