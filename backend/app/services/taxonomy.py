"""Canonical vocabulary primitives for the Palace taxonomy layer.

A term key is the exact string stored in ``items.tags``. ``stable_merge_tags``
(``app.pipelines.base``) lowercases and trims but keeps spaces and punctuation,
so the term key must do the same. Slugifying here would break the join with
existing tags such as ``10-delta put``.
"""

from __future__ import annotations

import re

TERM_KINDS = ("tag", "category")
TERM_STATUSES = ("active", "deprecated", "merged")

MAX_TERM_KEY_LENGTH = 160

INBOX_WING_NAME = "General"
INBOX_ROOM_NAME = "Inbox"
INBOX_ROOM_SLUG = "inbox"

# Mirrors ``_infer_room_stable_key`` in ``app.services.palace``: "<wing>:<room>".
INBOX_STABLE_KEY = "general:inbox"

DEFAULT_PLACEMENT_CONFIDENCE_THRESHOLD = 0.6
DEFAULT_ROOM_REUSE_SIMILARITY_THRESHOLD = 0.82

_WHITESPACE = re.compile(r"\s+")


def normalize_term_key(value: str) -> str:
    """Return the canonical key for a term or alias.

    Lowercase, trim, and collapse internal whitespace. Do not slugify: the key
    must equal the tag string already stored on items.
    """
    if not isinstance(value, str):
        raise TypeError("term key must be a string")
    normalized = _WHITESPACE.sub(" ", value.strip().lower())
    return normalized[:MAX_TERM_KEY_LENGTH]


def is_valid_term_key(value: str) -> bool:
    return bool(normalize_term_key(value))


def normalize_term_key_or_raise(value: str) -> str:
    """Return the canonical key, or raise ``ValueError`` for a blank term."""
    key = normalize_term_key(value)
    if not key:
        raise ValueError("term key must not be blank")
    return key


def inbox_stable_key(*, wing_name: str | None = None, room_slug: str | None = None) -> str:
    """Return the reserved stable key for the low-confidence holding room."""
    if wing_name or room_slug:
        wing = (wing_name or INBOX_WING_NAME).strip().lower().replace(" ", "-")
        room = (room_slug or INBOX_ROOM_SLUG).strip().lower().replace(" ", "-")
        return f"{wing}:{room}"
    return INBOX_STABLE_KEY
