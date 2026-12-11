"""Canonical vocabulary primitives for the Palace taxonomy layer.

A term key is the exact string stored in ``items.tags``. ``stable_merge_tags``
(``app.pipelines.base``) lowercases and trims but keeps spaces and punctuation,
so the term key must do the same. Slugifying here would break the join with
existing tags such as ``10-delta put``.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.item import Item
from app.models.palace import TagAlias, TagTerm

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

# Mirrors ``TOKEN_RE`` and the eight-token cap in ``app.services.palace.slugify``.
# Duplicated rather than imported: ``app.services.palace`` is a heavy module and
# will import this one once placement lands, so a top-level import would be a
# cycle. ``test_inbox_stable_key_matches_room_inference`` pins the two together.
_STABLE_KEY_TOKEN = re.compile(r"[a-z0-9]+")
_MAX_STABLE_KEY_TOKENS = 8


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


def stable_key_part(value: str) -> str:
    """Slug one half of a room stable key exactly as ``app.services.palace.slugify`` does."""
    parts = _STABLE_KEY_TOKEN.findall(value.lower())
    return "-".join(parts[:_MAX_STABLE_KEY_TOKENS]) or "room"


def inbox_stable_key(*, wing_name: str | None = None, room_slug: str | None = None) -> str:
    """Return the reserved stable key for the low-confidence holding room.

    With no arguments this is the reserved constant. With a wing or room name it
    returns the key that ``_infer_room_stable_key`` would create for that pair,
    which is not a space-to-hyphen replacement: punctuation is dropped and only
    the first eight tokens survive, so ``AI & Agents`` becomes ``ai-agents``.
    """
    if wing_name or room_slug:
        wing = stable_key_part(wing_name or INBOX_WING_NAME)
        room = stable_key_part(room_slug or INBOX_ROOM_SLUG)
        return f"{wing}:{room}"
    return INBOX_STABLE_KEY


# --- Storage operations -----------------------------------------------------


class TaxonomyError(Exception):
    """Base class for taxonomy failures; the router maps it to a status code."""


class TaxonomyNotFound(TaxonomyError):
    pass


class TaxonomyConflict(TaxonomyError):
    pass


class TaxonomyValidationError(TaxonomyError):
    pass


MAX_MERGE_CHAIN = 10


@dataclass
class ImportEntry:
    term_key: str
    label: str
    action: str
    reason: str | None = None
    aliases: list[str] = field(default_factory=list)
    wing: str = ""
    room: str = ""


@dataclass
class ImportPlan:
    plan_id: str
    entries: list[ImportEntry]

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self.entries:
            counts[entry.action] = counts.get(entry.action, 0) + 1
        return counts


@dataclass
class ImportResult:
    term_key: str
    action: str
    aliases_added: int = 0
    aliases_skipped: list[str] = field(default_factory=list)


def _clean_label(label: str | None, fallback: str) -> str:
    text = (label or "").strip()
    return text or fallback


def _catalog_pair(raw: dict) -> tuple[str, str]:
    """Read the wing and room a term places into.

    Both or neither. A term with only one half would create a room in a wing
    that does not match it, which is worse than sending the item to the Inbox.
    """
    wing = str(raw.get("wing") or "").strip()
    room = str(raw.get("room") or "").strip()
    if bool(wing) != bool(room):
        raise TaxonomyValidationError("wing and room must be given together or not at all")
    return wing, room


async def _term_by_id(db: AsyncSession, tenant_id: str, term_id: uuid.UUID) -> TagTerm:
    row = await db.get(TagTerm, term_id)
    if row is None or row.tenant_id != tenant_id:
        raise TaxonomyNotFound("term not found")
    return row


async def _term_by_key(
    db: AsyncSession, tenant_id: str, kind: str, term_key: str
) -> TagTerm | None:
    stmt = select(TagTerm).where(
        TagTerm.tenant_id == tenant_id,
        TagTerm.kind == kind,
        TagTerm.term_key == term_key,
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _resolve_merge_target(
    db: AsyncSession, tenant_id: str, target_id: uuid.UUID
) -> TagTerm:
    """Follow a merge chain to the term a key finally resolves to."""
    seen: set[uuid.UUID] = set()
    current = await _term_by_id(db, tenant_id, target_id)
    for _ in range(MAX_MERGE_CHAIN):
        if current.status != "merged" or current.merged_into_id is None:
            return current
        if current.id in seen:
            raise TaxonomyConflict("merge chain contains a cycle")
        seen.add(current.id)
        current = await _term_by_id(db, tenant_id, current.merged_into_id)
    raise TaxonomyConflict("merge chain is too deep")


async def list_terms(
    db: AsyncSession,
    *,
    tenant_id: str,
    kind: str | None = None,
    status: str | None = None,
    limit: int = 500,
) -> list[dict]:
    """Return terms with their aliases and the key each one resolves to."""
    stmt = select(TagTerm).where(TagTerm.tenant_id == tenant_id)
    if kind is not None:
        stmt = stmt.where(TagTerm.kind == kind)
    if status is not None:
        stmt = stmt.where(TagTerm.status == status)
    stmt = stmt.order_by(TagTerm.term_key).limit(max(1, min(limit, 5000)))
    terms = list((await db.execute(stmt)).scalars())

    alias_stmt = select(TagAlias).where(TagAlias.tenant_id == tenant_id)
    aliases = list((await db.execute(alias_stmt)).scalars())
    by_term: dict[uuid.UUID, list[str]] = {}
    for alias in aliases:
        by_term.setdefault(alias.term_id, []).append(alias.alias_key)

    keys = {term.id: term.term_key for term in terms}
    missing = {term.merged_into_id for term in terms if term.merged_into_id} - set(keys)
    if missing:
        rows = (
            await db.execute(select(TagTerm.id, TagTerm.term_key).where(TagTerm.id.in_(missing)))
        ).all()
        keys.update({row[0]: row[1] for row in rows})

    out: list[dict] = []
    for term in terms:
        out.append(
            {
                "id": str(term.id),
                "kind": term.kind,
                "term_key": term.term_key,
                "label": term.label,
                "status": term.status,
                "merged_into_id": str(term.merged_into_id) if term.merged_into_id else None,
                "merged_into_key": keys.get(term.merged_into_id) if term.merged_into_id else None,
                "aliases": sorted(by_term.get(term.id, [])),
                "created_at": term.created_at,
                "updated_at": term.updated_at,
            }
        )
    return out


async def create_term(
    db: AsyncSession,
    *,
    tenant_id: str,
    kind: str,
    term_key: str,
    label: str | None,
    created_by: str | None = None,
    wing_name: str | None = None,
    room_name: str | None = None,
) -> TagTerm:
    if kind not in TERM_KINDS:
        raise TaxonomyValidationError(f"kind must be one of {', '.join(TERM_KINDS)}")
    try:
        key = normalize_term_key_or_raise(term_key)
    except ValueError as exc:
        raise TaxonomyValidationError(str(exc)) from exc

    if await _term_by_key(db, tenant_id, kind, key) is not None:
        raise TaxonomyConflict(f"term {key!r} already exists")

    alias_taken = (
        await db.execute(
            select(TagAlias).where(TagAlias.tenant_id == tenant_id, TagAlias.alias_key == key)
        )
    ).scalar_one_or_none()
    if alias_taken is not None:
        raise TaxonomyConflict(f"{key!r} is already an alias of another term")

    term = TagTerm(
        tenant_id=tenant_id,
        kind=kind,
        term_key=key,
        label=_clean_label(label, key),
        status="active",
        created_by=created_by,
        wing_name=(wing_name or None),
        room_name=(room_name or None),
    )
    db.add(term)
    await db.flush()
    # The id and timestamps are server defaults; read them back in the async
    # context or the first attribute access raises MissingGreenlet.
    await db.refresh(term)
    return term


async def update_term(
    db: AsyncSession,
    *,
    tenant_id: str,
    term_id: uuid.UUID,
    label: str | None = None,
    status: str | None = None,
) -> TagTerm:
    term = await _term_by_id(db, tenant_id, term_id)
    if label is not None:
        term.label = _clean_label(label, term.term_key)
    if status is not None:
        if status not in TERM_STATUSES:
            raise TaxonomyValidationError(f"status must be one of {', '.join(TERM_STATUSES)}")
        if status == "merged":
            raise TaxonomyValidationError("use the merge route to set status 'merged'")
        if term.status == "merged":
            raise TaxonomyValidationError("a merged term cannot change status; merge is final")
        term.status = status
    await db.flush()
    return term


async def merge_term(
    db: AsyncSession,
    *,
    tenant_id: str,
    term_id: uuid.UUID,
    target_id: uuid.UUID,
) -> TagTerm:
    if term_id == target_id:
        raise TaxonomyValidationError("a term cannot merge into itself")
    term = await _term_by_id(db, tenant_id, term_id)
    target = await _resolve_merge_target(db, tenant_id, target_id)
    if target.id == term.id:
        raise TaxonomyValidationError("a term cannot merge into itself")
    if target.status == "deprecated":
        raise TaxonomyValidationError("cannot merge into a deprecated term")
    if term.status == "merged":
        if term.merged_into_id == target.id:
            return term
        raise TaxonomyConflict("term is already merged into another term")
    term.status = "merged"
    term.merged_into_id = target.id
    await db.flush()
    return term


async def alias_in_corpus(db: AsyncSession, *, tenant_id: str, alias_key: str) -> bool:
    """The Stack Overflow rule: an alias must already exist as a real tag."""
    stmt = (
        select(func.count())
        .select_from(Item)
        .where(Item.tenant_id == tenant_id, Item.tags.any(alias_key))
    )
    return bool((await db.execute(stmt)).scalar())


async def add_alias(
    db: AsyncSession,
    *,
    tenant_id: str,
    term_id: uuid.UUID,
    alias_key: str,
    created_by: str | None = None,
) -> TagAlias:
    term = await _term_by_id(db, tenant_id, term_id)
    try:
        key = normalize_term_key_or_raise(alias_key)
    except ValueError as exc:
        raise TaxonomyValidationError(str(exc)) from exc
    if key == term.term_key:
        raise TaxonomyValidationError("an alias cannot repeat its own term key")

    existing = (
        await db.execute(
            select(TagAlias).where(TagAlias.tenant_id == tenant_id, TagAlias.alias_key == key)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.term_id == term.id:
            return existing
        raise TaxonomyConflict(f"{key!r} is already an alias of another term")

    if await _term_by_key(db, tenant_id, term.kind, key) is not None:
        raise TaxonomyConflict(f"{key!r} is already a term")

    if not await alias_in_corpus(db, tenant_id=tenant_id, alias_key=key):
        raise TaxonomyValidationError(
            f"alias {key!r} does not occur in items.tags; map only tags that exist"
        )

    alias = TagAlias(tenant_id=tenant_id, term_id=term.id, alias_key=key, created_by=created_by)
    db.add(alias)
    await db.flush()
    await db.refresh(alias)
    return alias


def _canonical_payload(tenant_id: str, terms: list[dict]) -> str:
    normalized = []
    for entry in terms:
        raw_key = str(entry.get("term_key", ""))
        key = normalize_term_key(raw_key)
        normalized.append(
            {
                "term_key": key,
                "label": _clean_label(entry.get("label"), key),
                "kind": entry.get("kind") or "tag",
                # The catalog pair is part of the plan identity: a payload that
                # moves a term to a different room must not reuse a stale plan.
                "wing": str(entry.get("wing") or "").strip(),
                "room": str(entry.get("room") or "").strip(),
                "aliases": sorted(
                    {normalize_term_key(str(a)) for a in entry.get("aliases") or [] if str(a).strip()}
                ),
            }
        )
    normalized.sort(key=lambda item: (item["kind"], item["term_key"]))
    blob = json.dumps(
        {"tenant": tenant_id, "terms": normalized}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


async def plan_import(db: AsyncSession, *, tenant_id: str, terms: list[dict]) -> ImportPlan:
    """Describe what an import would do, without writing anything."""
    plan_id = _canonical_payload(tenant_id, terms)
    entries: list[ImportEntry] = []
    seen: set[tuple[str, str]] = set()

    for raw in terms:
        try:
            key = normalize_term_key_or_raise(str(raw.get("term_key", "")))
        except ValueError as exc:
            raise TaxonomyValidationError(str(exc)) from exc
        kind = raw.get("kind") or "tag"
        if kind not in TERM_KINDS:
            raise TaxonomyValidationError(f"kind must be one of {', '.join(TERM_KINDS)}")
        label = _clean_label(raw.get("label"), key)
        wing, room = _catalog_pair(raw)
        aliases = sorted(
            {normalize_term_key(str(a)) for a in raw.get("aliases") or [] if str(a).strip()}
        )

        if (kind, key) in seen:
            entries.append(
                ImportEntry(key, label, "conflict", "duplicate key in payload", aliases, wing, room)
            )
            continue
        seen.add((kind, key))

        existing = await _term_by_key(db, tenant_id, kind, key)
        if existing is None:
            action, reason = "create", None
        elif existing.label != label:
            action, reason = "update", f"label {existing.label!r} -> {label!r}"
        elif ((existing.wing_name or ""), (existing.room_name or "")) != (wing, room):
            action, reason = (
                "update",
                f"placement {(existing.wing_name, existing.room_name)!r} -> {(wing, room)!r}",
            )
        else:
            action, reason = "unchanged", None
        entries.append(ImportEntry(key, label, action, reason, aliases, wing, room))

    return ImportPlan(plan_id=plan_id, entries=entries)


async def commit_import(
    db: AsyncSession,
    *,
    tenant_id: str,
    plan_id: str,
    terms: list[dict],
    created_by: str | None = None,
) -> list[ImportResult]:
    """Apply a previewed import. A stale or unquoted plan is refused."""
    expected = _canonical_payload(tenant_id, terms)
    if plan_id != expected:
        raise TaxonomyConflict("plan_id does not match this payload; preview it again")

    plan = await plan_import(db, tenant_id=tenant_id, terms=terms)
    results: list[ImportResult] = []
    for entry in plan.entries:
        if entry.action in {"conflict", "unchanged"}:
            results.append(ImportResult(entry.term_key, entry.action))
            continue

        if entry.action == "create":
            term = await create_term(
                db,
                tenant_id=tenant_id,
                kind="tag",
                term_key=entry.term_key,
                label=entry.label,
                created_by=created_by,
                wing_name=entry.wing,
                room_name=entry.room,
            )
            action = "created"
        else:
            existing = await _term_by_key(db, tenant_id, "tag", entry.term_key)
            if existing is None:
                results.append(ImportResult(entry.term_key, "conflict"))
                continue
            existing.label = entry.label
            existing.wing_name = entry.wing or None
            existing.room_name = entry.room or None
            await db.flush()
            term = existing
            action = "updated"

        added = 0
        skipped: list[str] = []
        for alias_key in entry.aliases:
            try:
                await add_alias(
                    db,
                    tenant_id=tenant_id,
                    term_id=term.id,
                    alias_key=alias_key,
                    created_by=created_by,
                )
                added += 1
            except TaxonomyError:
                skipped.append(alias_key)
        results.append(ImportResult(entry.term_key, action, added, skipped))
    return results


async def placement_proposal_summary(
    db: AsyncSession, *, tenant_id: str, limit: int = 50
) -> dict:
    """Count the shadowed placement decisions for a tenant.

    The summary answers two questions: what the rule would do to the corpus, and
    whether shadow is still on. Reading the switch here means a caller cannot
    mistake an old proposal set for an active one after shadow was turned off.
    """
    from app.models.palace import PlacementProposal, TenantTaxonomySettings

    settings = await db.get(TenantTaxonomySettings, tenant_id)
    base = select(func.count()).select_from(PlacementProposal).where(
        PlacementProposal.tenant_id == tenant_id
    )
    total = int(await db.scalar(base) or 0)

    pairs = (
        await db.execute(
            select(
                PlacementProposal.wing_name,
                PlacementProposal.room_name,
                func.count().label("item_count"),
            )
            .where(PlacementProposal.tenant_id == tenant_id)
            .group_by(PlacementProposal.wing_name, PlacementProposal.room_name)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()

    reasons = (
        await db.execute(
            select(PlacementProposal.placement_reason, func.count().label("item_count"))
            .where(PlacementProposal.tenant_id == tenant_id)
            .group_by(PlacementProposal.placement_reason)
            .order_by(func.count().desc())
            .limit(limit)
        )
    ).all()

    latest = await db.scalar(
        select(func.max(PlacementProposal.updated_at)).where(
            PlacementProposal.tenant_id == tenant_id
        )
    )
    return {
        "total": total,
        "shadow_mode": bool(settings.shadow_mode) if settings is not None else False,
        "pairs": [
            {"wing": w, "room": r, "item_count": int(n)} for w, r, n in pairs
        ],
        "reasons": [{"reason": r, "item_count": int(n)} for r, n in reasons],
        "updated_at": latest,
    }
