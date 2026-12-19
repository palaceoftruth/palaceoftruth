"""The canonical vocabulary a tagger is allowed to use.

This module is the read side of the catalog for generation time. It answers three
questions and nothing else:

* What may a model tag with, given this tenant's switch? (:func:`load_vocabulary`)
* Which of the model's answers map onto that list, and which do not?
  (:func:`constrain`)
* How does the constrained set compare with the free set? (:func:`shadow_diff`)

The catalog itself lives in ``app.services.taxonomy``. Nothing here writes.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.palace import TagAlias, TagTerm, TenantTaxonomySettings
from app.services.taxonomy import normalize_term_key

logger = logging.getLogger(__name__)

# A hint longer than this stops helping: the model starts to copy the tail of the
# list instead of reading the text. Both bounds apply, whichever is reached first.
MAX_HINT_TERMS = 200
MAX_HINT_CHARS = 4000

# Bound for the ``SELECT DISTINCT unnest(tags)`` hints. Without a limit the hint
# grows with the corpus until it crowds out the document itself.
VOCABULARY_SQL_LIMIT = 2000


@dataclass(frozen=True)
class Vocabulary:
    """The tagger's view of the catalog.

    ``enabled`` false means the tenant has not switched the taxonomy layer on, so
    generation behaves exactly as it did before: free tags, no constraint.
    """

    enabled: bool = False
    shadow: bool = False
    terms: tuple[str, ...] = ()
    labels: dict[str, str] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.terms)

    @property
    def term_set(self) -> frozenset[str]:
        return frozenset(self.terms)

    def canonical(self, value: str) -> str | None:
        """Map one generated value onto a term key, or None when it is off-list."""
        key = normalize_term_key(str(value))
        if not key:
            return None
        if key in self.term_set:
            return key
        return self.aliases.get(key)


@dataclass
class ConstraintResult:
    tags: list[str]
    unmapped: list[str]
    mapped: list[str]


async def load_vocabulary(db: AsyncSession, tenant_id: str) -> Vocabulary:
    """Read the tenant switch and the active terms in one round of queries.

    A merged term is not offered to the model, but its aliases still resolve to
    the term it was merged into, so a key that exists on an old item keeps working.

    This fails open: enrichment is best effort, and a catalog read that cannot
    complete must not fail the item. The tenant gets the pre-taxonomy behaviour
    (free tags) and a warning names the cause.
    """
    try:
        return await _load_vocabulary(db, tenant_id)
    except Exception as exc:  # pragma: no cover - defensive, exercised by fakes
        logger.warning("taxonomy vocabulary unavailable for tenant %s: %s", tenant_id, exc)
        return Vocabulary()


async def _load_vocabulary(db: AsyncSession, tenant_id: str) -> Vocabulary:
    settings = await db.get(TenantTaxonomySettings, tenant_id)
    if settings is None or not settings.enabled:
        return Vocabulary()

    rows = list(
        (
            await db.execute(
                select(TagTerm).where(
                    TagTerm.tenant_id == tenant_id,
                    TagTerm.kind == "tag",
                )
            )
        ).scalars()
    )
    if not rows:
        return Vocabulary(enabled=True, shadow=bool(settings.shadow_mode))

    by_id = {row.id: row for row in rows}
    resolve: dict[str, str] = {}
    for row in rows:
        seen: set[str] = set()
        current = row
        while current.status == "merged" and current.merged_into_id is not None:
            if current.id in seen:
                break
            seen.add(current.id)
            nxt = by_id.get(current.merged_into_id)
            if nxt is None:
                break
            current = nxt
        if current.status == "active":
            resolve[row.term_key] = current.term_key

    aliases: dict[str, str] = {}
    # A merged term's own key must still resolve, because items tagged before the
    # merge carry it until the backfill rewrites them.
    for key, target in resolve.items():
        if key != target:
            aliases[key] = target
    for alias in (
        await db.execute(select(TagAlias).where(TagAlias.tenant_id == tenant_id))
    ).scalars():
        target = resolve.get(by_id[alias.term_id].term_key) if alias.term_id in by_id else None
        if target is not None:
            aliases[alias.alias_key] = target

    active_rows = [row for row in rows if resolve.get(row.term_key) == row.term_key]
    return Vocabulary(
        enabled=True,
        shadow=bool(settings.shadow_mode),
        terms=tuple(sorted(row.term_key for row in active_rows)),
        labels={row.term_key: row.label for row in active_rows},
        aliases=aliases,
    )


async def resolve_tag_filters(
    db: AsyncSession,
    tenant_id: str,
    tags: list[str] | None,
    *,
    tags_mode: str = "any",
) -> list[str] | None:
    """Expand requested tag filters onto canonical keys.

    A filter for an alias or a merged term must reach the items that carry the
    canonical key. With ``tags_mode="any"`` each requested key contributes both
    itself and its resolution target, because a merged term's items still carry
    the old key until a backfill rewrites them. With ``tags_mode="all"`` only
    the canonical target is kept, because an item rarely carries both.

    Fails open: a catalog read that cannot complete leaves the caller's keys as
    given, normalized the same way the stored tags are.
    """
    if not tags:
        return tags
    try:
        # A nested transaction keeps a failed catalog read from aborting the
        # caller's transaction. Under a restricted role that cannot read the
        # settings table, this path is skipped without poisoning the search.
        async with db.begin_nested():
            vocabulary = await _load_vocabulary(db, tenant_id)
    except Exception as exc:  # pragma: no cover - defensive, exercised by fakes
        logger.warning("taxonomy filter resolution unavailable for tenant %s: %s", tenant_id, exc)
        vocabulary = Vocabulary()
    resolved: list[str] = []
    for raw in tags:
        key = normalize_term_key(str(raw))
        if not key:
            continue
        target = vocabulary.canonical(key)
        if tags_mode == "all":
            wanted = target or key
            if wanted not in resolved:
                resolved.append(wanted)
            continue
        if key not in resolved:
            resolved.append(key)
        if target and target not in resolved:
            resolved.append(target)
    return resolved or tags


def constrain(values: list[str], vocabulary: Vocabulary, *, limit: int) -> ConstraintResult:
    """Split generated values into canonical tags and unmapped output.

    Off-list output is returned, not dropped. It is the evidence a human needs to
    decide whether the vocabulary is missing a term or the model is wandering.
    """
    if not vocabulary.active:
        tags: list[str] = []
        seen: set[str] = set()
        for value in values:
            key = normalize_term_key(str(value))
            if not key or key in seen:
                continue
            seen.add(key)
            tags.append(key)
            if len(tags) >= limit:
                break
        return ConstraintResult(tags=tags, unmapped=[], mapped=[])

    tags = []
    mapped = []
    unmapped: list[str] = []
    seen = set()
    for value in values:
        raw = str(value).strip()
        if not raw:
            continue
        key = vocabulary.canonical(raw)
        if key is None:
            if normalize_term_key(raw) not in unmapped:
                unmapped.append(normalize_term_key(raw))
            continue
        if key in seen:
            continue
        seen.add(key)
        tags.append(key)
        if key != normalize_term_key(raw):
            mapped.append(f"{normalize_term_key(raw)} -> {key}")
        if len(tags) >= limit:
            break
    return ConstraintResult(tags=tags, unmapped=unmapped, mapped=mapped)


def render_hint(vocabulary: Vocabulary) -> str:
    """Render the enumerated list for the prompt, bounded in terms and characters."""
    if not vocabulary.active:
        return ""
    chosen: list[str] = []
    used = 0
    for term in vocabulary.terms[:MAX_HINT_TERMS]:
        label = vocabulary.labels.get(term) or term
        piece = term if label == term else f"{term} ({label})"
        if used + len(piece) + 2 > MAX_HINT_CHARS:
            break
        chosen.append(piece)
        used += len(piece) + 2
    return ", ".join(chosen)


def shadow_diff(free: list[str], canonical: list[str]) -> dict:
    """Compare the free set with the constrained set for one item."""
    free_set = {normalize_term_key(value) for value in free if str(value).strip()}
    canonical_set = {normalize_term_key(value) for value in canonical if str(value).strip()}
    return {
        "free": sorted(free_set),
        "canonical": sorted(canonical_set),
        "overlap": sorted(free_set & canonical_set),
        "free_only": sorted(free_set - canonical_set),
        "canonical_only": sorted(canonical_set - free_set),
    }


def taxonomy_record(vocabulary: Vocabulary, generation, *, free_tags: list[str]) -> dict | None:
    """The ``items.metadata.taxonomy`` entry, or None when nothing was constrained.

    ``generation`` is duck-typed on purpose: ``llm`` imports this module, so this
    module must not import ``llm`` back.
    """
    if not getattr(generation, "constrained", False):
        return None
    record = {
        "mode": "shadow" if vocabulary.shadow else "canonical",
        "confidence": getattr(generation, "confidence", None),
        "abstained": bool(getattr(generation, "abstained", False)),
        "mapped": list(getattr(generation, "mapped", []) or []),
        "unmapped": list(getattr(generation, "unmapped", []) or []),
    }
    if vocabulary.shadow:
        record["shadow"] = shadow_diff(free_tags, getattr(generation, "tags", []) or [])
    return record


def shadow_report(records: list[dict]) -> dict:
    """Aggregate shadow records into a per-source-type match rate.

    Each record carries ``source_type``, ``free`` and ``canonical``. The rate is
    ``overlap / free``: the share of what the model would have written that the
    vocabulary already covers. A low rate means the vocabulary is thin, not that
    the model is wrong.
    """
    report: dict[str, dict] = {}
    for record in records:
        source = str(record.get("source_type") or "unknown")
        diff = shadow_diff(record.get("free") or [], record.get("canonical") or [])
        bucket = report.setdefault(
            source,
            {"items": 0, "free_terms": 0, "canonical_terms": 0, "overlap_terms": 0},
        )
        bucket["items"] += 1
        bucket["free_terms"] += len(diff["free"])
        bucket["canonical_terms"] += len(diff["canonical"])
        bucket["overlap_terms"] += len(diff["overlap"])

    for bucket in report.values():
        free_terms = bucket["free_terms"]
        bucket["match_rate"] = round(bucket["overlap_terms"] / free_terms, 3) if free_terms else 0.0
    return report
