"""Telegram message inspection, author resolution, and caption formatting helpers."""

import logging
from datetime import UTC, datetime
from typing import Any

from tg_api.telegram_gateway import RPCError, TelegramGateway

LOGGER = logging.getLogger(__name__)
CAPTION_LIMIT = 1024
SOURCE_LINK_LABEL = "Ursprungsnachricht"


def is_voice_message(message: Any, *, include_video_notes: bool = False) -> bool:
    return bool(message.voice or (include_video_notes and message.video_note))


def media_duration_seconds(message: Any) -> float | None:
    """Return Telegram's media duration without downloading the media."""
    duration = getattr(getattr(message, "file", None), "duration", None)
    if duration is None:
        media = getattr(message, "voice", None) or getattr(message, "video_note", None)
        for attribute in getattr(media, "attributes", ()):
            duration = getattr(attribute, "duration", None)
            if duration is not None:
                break
    if duration is None:
        return None
    try:
        return float(duration)
    except (TypeError, ValueError):
        return None


def message_document_id(message: Any) -> int | None:
    document_id = getattr(getattr(message, "document", None), "id", None)
    return document_id if isinstance(document_id, int) else None


def message_timestamp(message: Any) -> datetime:
    forwarded = getattr(message, "fwd_from", None)
    value = getattr(forwarded, "date", None) or getattr(message, "date", None)
    if not isinstance(value, datetime):
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def telegram_message_link(
    source_id: int, message_id: int, *, username: str | None = None
) -> str | None:
    if username:
        return f"https://t.me/{username.lstrip('@')}/{message_id}"
    marked_id = str(source_id)
    if marked_id.startswith("-100"):
        return f"https://t.me/c/{marked_id[4:]}/{message_id}"
    return None


async def message_author(message: Any) -> str:
    _, label, _ = await message_author_details(message)
    return label


async def message_author_details(message: Any) -> tuple[str, str, frozenset[str]]:
    post_author = (getattr(message, "post_author", None) or "").strip()
    if post_author:
        label = " ".join(post_author.splitlines())
        key = f"signature:{label.casefold()}"
        return key, label, frozenset({key})

    sender = getattr(message, "sender", None)
    get_sender = getattr(message, "get_sender", None)
    if sender is None and callable(get_sender):
        try:
            sender = await get_sender()
        except RPCError:
            LOGGER.warning("Autor von Nachricht %s konnte nicht geladen werden", message.id)
    if sender is None:
        return "unknown", "Unbekannter Autor", frozenset({"unknown"})

    return _entity_author_details(
        sender,
        getattr(message, "sender_id", None) or getattr(sender, "id", None),
    )


def _entity_author_details(
    entity: Any,
    entity_id: int | None = None,
) -> tuple[str, str, frozenset[str]]:
    name = " ".join(TelegramGateway.display_name(entity).splitlines()).strip()
    if not name:
        name = " ".join(
            part
            for part in (
                (getattr(entity, "first_name", None) or "").strip(),
                (getattr(entity, "last_name", None) or "").strip(),
            )
            if part
        ) or (getattr(entity, "title", None) or "").strip()
    username = (getattr(entity, "username", None) or "").strip().lstrip("@")
    if name and username:
        label = f"{name} (@{username})"
    elif username:
        label = f"@{username}"
    else:
        label = name or "Unbekannter Autor"

    if entity_id is not None:
        key = f"sender:{entity_id}"
    elif username:
        key = f"username:{username.casefold()}"
    else:
        key = f"label:{label.casefold()}"
    identifiers = frozenset(
        token
        for token in (
            f"sender:{entity_id}" if entity_id is not None else None,
            f"username:{username.casefold()}" if username else None,
            key,
        )
        if token is not None
    )
    return key, label, identifiers


async def forwarded_author_details(message: Any) -> tuple[str, str, frozenset[str]]:
    header = getattr(message, "fwd_from", None)
    if header is None:
        return await message_author_details(message)

    post_author = (getattr(header, "post_author", None) or "").strip()
    if post_author:
        label = " ".join(post_author.splitlines())
        key = f"forward-signature:{label.casefold()}"
        return key, label, frozenset({key})

    forward = getattr(message, "forward", None)
    entity = None
    entity_id: int | None = None
    if forward is not None:
        entity = getattr(forward, "sender", None) or getattr(forward, "chat", None)
        entity_id = getattr(forward, "sender_id", None) or getattr(
            forward, "chat_id", None
        )
        if entity is None:
            getter = (
                getattr(forward, "get_sender", None)
                if getattr(forward, "sender_id", None) is not None
                else getattr(forward, "get_chat", None)
            )
            if callable(getter):
                try:
                    entity = await getter()
                except (RPCError, ValueError):
                    LOGGER.warning(
                        "Originalautor von Nachricht %s konnte nicht geladen werden",
                        message.id,
                    )
    if entity is not None:
        return _entity_author_details(
            entity,
            entity_id or getattr(entity, "id", None),
        )

    from_name = (
        (getattr(header, "from_name", None) or "").strip()
        or (getattr(header, "saved_from_name", None) or "").strip()
    )
    if from_name:
        label = " ".join(from_name.splitlines())
        key = f"forward-name:{label.casefold()}"
        return key, label, frozenset({key})

    from_id = getattr(header, "from_id", None)
    if from_id is not None:
        try:
            key = f"sender:{TelegramGateway.peer_id(from_id)}"
            return key, "Unbekannter Originalautor", frozenset({key})
        except (TypeError, ValueError):
            pass
    return "forward:unknown", "Unbekannter Originalautor", frozenset({"forward:unknown"})


def forwarded_origin(message: Any) -> tuple[int, int] | None:
    header = getattr(message, "fwd_from", None)
    if header is None:
        return None

    origin_peer = getattr(header, "saved_from_peer", None)
    origin_message_id = getattr(header, "saved_from_msg_id", None)
    if origin_peer is None or not isinstance(origin_message_id, int):
        origin_peer = getattr(header, "from_id", None)
        origin_message_id = getattr(header, "channel_post", None)
    if origin_peer is None or not isinstance(origin_message_id, int):
        return None
    try:
        return TelegramGateway.peer_id(origin_peer), origin_message_id
    except (TypeError, ValueError):
        return None


def collection_header(author: str, count: int) -> str:
    noun = "Sprachnachricht" if count == 1 else "Sprachnachrichten"
    return f"👤 Autor: {author}\n🎙️ {count} {noun}"


def linked_caption(
    message: Any,
    link: str,
    *,
    original_date: str | None = None,
    author: str | None = None,
) -> tuple[str, list[Any]]:
    original = getattr(message, "raw_text", None) or ""
    separator = "\n\n" if original else ""
    label = original_date or SOURCE_LINK_LABEL
    author_text = f"👤 Autor: {author}\n" if author else ""
    link_text = f"🕒 {label}"
    suffix = separator + author_text + link_text
    caption = original + suffix
    entities = list(getattr(message, "entities", None) or [])

    if len(TelegramGateway.add_surrogate(caption)) > CAPTION_LIMIT:
        suffix_length = len(TelegramGateway.add_surrogate(suffix))
        available = max(0, CAPTION_LIMIT - suffix_length - 1)
        shortened = TelegramGateway.add_surrogate(original)[:available]
        if shortened and 0xD800 <= ord(shortened[-1]) <= 0xDBFF:
            shortened = shortened[:-1]
        original = (
            TelegramGateway.del_surrogate(shortened).rstrip() + "…" if shortened else ""
        )
        separator = "\n\n" if original else ""
        caption = original + separator + author_text + link_text
        entities = []

    label_prefix = original + separator + author_text + "🕒 "
    entities.append(
        TelegramGateway.make_text_link_entity(
            offset=len(TelegramGateway.add_surrogate(label_prefix)),
            length=len(TelegramGateway.add_surrogate(label)),
            url=link,
        )
    )
    return caption, entities
