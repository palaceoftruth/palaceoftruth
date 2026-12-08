"""Request and response models for the taxonomy vocabulary API."""

from __future__ import annotations

import uuid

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


class ImportPreviewIn(BaseModel):
    terms: list[ImportTermIn]


class ImportEntryOut(BaseModel):
    term_key: str
    label: str
    action: str
    reason: str | None = None
    aliases: list[str] = Field(default_factory=list)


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
