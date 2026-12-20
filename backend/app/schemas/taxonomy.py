"""Request and response models for the taxonomy vocabulary API."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class TermOut(BaseModel):
    id: str
    kind: str
    term_key: str
    label: str
    status: str
    merged_into_id: str | None = None
    merged_into_key: str | None = None
    aliases: list[str] = Field(default_factory=list)


class TermListOut(BaseModel):
    terms: list[TermOut]
    count: int


class TermCreateIn(BaseModel):
    term_key: str
    label: str | None = None
    kind: str = "tag"


class TermUpdateIn(BaseModel):
    label: str | None = None
    status: str | None = None


class TermMergeIn(BaseModel):
    target_id: uuid.UUID


class AliasCreateIn(BaseModel):
    alias_key: str


class AliasOut(BaseModel):
    term_id: str
    alias_key: str


class ImportTermIn(BaseModel):
    term_key: str
    label: str | None = None
    kind: str = "tag"
    aliases: list[str] = Field(default_factory=list)
    # Optional catalog placement pair. Give both or neither; the service
    # refuses a term with only one half.
    wing: str | None = None
    room: str | None = None


class ImportPreviewIn(BaseModel):
    terms: list[ImportTermIn]


class ImportEntryOut(BaseModel):
    term_key: str
    label: str
    action: str
    reason: str | None = None
    aliases: list[str] = Field(default_factory=list)
    wing: str | None = None
    room: str | None = None


class ImportPlanOut(BaseModel):
    plan_id: str
    entries: list[ImportEntryOut]
    counts: dict[str, int]


class ImportCommitIn(BaseModel):
    plan_id: str
    terms: list[ImportTermIn]


class ImportResultOut(BaseModel):
    term_key: str
    action: str
    aliases_added: int = 0
    aliases_skipped: list[str] = Field(default_factory=list)


class ImportCommitOut(BaseModel):
    results: list[ImportResultOut]
    applied: int
    skipped: int


class PlacementProposalPairOut(BaseModel):
    wing: str
    room: str
    item_count: int


class PlacementProposalReasonOut(BaseModel):
    reason: str
    item_count: int


class PlacementProposalSummaryOut(BaseModel):
    """What shadowed placement would do, and whether shadow is still on."""

    total: int
    shadow_mode: bool
    pairs: list[PlacementProposalPairOut] = Field(default_factory=list)
    reasons: list[PlacementProposalReasonOut] = Field(default_factory=list)
    updated_at: datetime | None = None
