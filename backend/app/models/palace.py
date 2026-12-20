import uuid
from datetime import date, datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class PalaceTenantState(Base):
    __tablename__ = "palace_tenant_state"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    dirty_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    indexed_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    active_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active_palace_run_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("palace_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class MemoryScopeProfile(Base):
    __tablename__ = "memory_scope_profiles"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    scope_type: Mapped[str] = mapped_column(String(20), nullable=False)
    scope_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    retain_mission: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    reflect_mission: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    reflection_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    quiet_recall: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('agent', 'workspace', 'session', 'tenant_shared')",
            name="ck_memory_scope_profiles_scope_type",
        ),
        CheckConstraint(
            "(scope_type = 'tenant_shared' AND scope_key IS NULL) "
            "OR (scope_type != 'tenant_shared' AND scope_key IS NOT NULL)",
            name="ck_memory_scope_profiles_scope_shape",
        ),
        Index(
            "uq_memory_scope_profiles_tenant_scope",
            "tenant_id",
            "scope_type",
            func.coalesce(scope_key, ""),
            unique=True,
        ),
    )


class MemoryEntry(Base):
    __tablename__ = "memory_entries"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope_type: Mapped[str] = mapped_column(String(20), nullable=False)
    scope_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_role: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    valid_from: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    supersedes_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("memory_entries.id", ondelete="SET NULL"),
        nullable=True,
    )
    superseded_by_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("memory_entries.id", ondelete="SET NULL"),
        nullable=True,
    )
    fact_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('agent', 'workspace', 'session', 'tenant_shared')",
            name="ck_memory_entries_scope_type",
        ),
        CheckConstraint(
            "(scope_type = 'tenant_shared' AND scope_key IS NULL) "
            "OR (scope_type != 'tenant_shared' AND scope_key IS NOT NULL)",
            name="ck_memory_entries_scope_shape",
        ),
        CheckConstraint(
            "fact_kind IS NULL OR fact_kind IN ('world', 'experience', 'observation')",
            name="ck_memory_entries_fact_kind",
        ),
        CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until >= valid_from",
            name="ck_memory_entries_valid_window",
        ),
        Index("uq_memory_entries_tenant_item", "tenant_id", "item_id", unique=True),
        Index(
            "uq_memory_entries_tenant_idempotency",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=idempotency_key.isnot(None),
        ),
        Index("ix_memory_entries_tenant_scope_created", "tenant_id", "scope_type", "scope_key", "created_at"),
        Index("ix_memory_entries_tenant_valid_window", "tenant_id", "valid_from", "valid_until"),
        Index("ix_memory_entries_tenant_supersession", "tenant_id", "supersedes_entry_id", "superseded_by_entry_id"),
    )


class TemporalFact(Base):
    __tablename__ = "temporal_facts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "fact_key", name="uq_temporal_facts_tenant_fact_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    fact_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    predicate: Mapped[str] = mapped_column(Text, nullable=False)
    object_text: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, server_default="1.0")
    valid_from: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    valid_to: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    metadata_json: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    extracted_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    superseded_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class SyncSource(Base):
    __tablename__ = "sync_sources"
    __table_args__ = (
        UniqueConstraint("tenant_id", "root_path", name="uq_sync_sources_tenant_root"),
        CheckConstraint(
            "target_kind IN ('rooms', 'canon')",
            name="ck_sync_sources_target_kind",
        ),
        CheckConstraint(
            "canon_section_default IN "
            "('identity', 'rules', 'glossary', 'runbook', 'charter', 'faq', 'reference')",
            name="ck_sync_sources_canon_section",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    root_path: Mapped[str] = mapped_column(Text, nullable=False)
    source_kind: Mapped[str] = mapped_column(String(20), server_default="folder")
    credential_type: Mapped[str] = mapped_column(String(30), server_default="none")
    credential_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    bucket: Mapped[str | None] = mapped_column(Text, nullable=True)
    prefix: Mapped[str | None] = mapped_column(Text, nullable=True)
    endpoint_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    region: Mapped[str | None] = mapped_column(String(120), nullable=True)
    force_path_style: Mapped[bool] = mapped_column(Boolean, server_default="false")
    target_kind: Mapped[str] = mapped_column(Text, server_default="rooms")
    canon_section_default: Mapped[str] = mapped_column(Text, server_default="reference")
    canon_room_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="SET NULL"),
        nullable=True,
    )
    canon_owns_pages: Mapped[bool] = mapped_column(Boolean, server_default="true")
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    disabled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    disabled_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    disabled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    scan_interval_seconds: Mapped[int] = mapped_column(Integer, server_default="900")
    allowed_extensions: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    # A push hook lets the repository tell Palace when it changed, instead of
    # Palace finding out on the next poll. The token identifies the binding in
    # the URL; the secret is the credential and never leaves the server.
    webhook_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    webhook_secret_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class SyncRun(Base):
    __tablename__ = "sync_runs"
    __table_args__ = (
        CheckConstraint(
            "pages_created >= 0 AND pages_updated >= 0 "
            "AND pages_archived >= 0 AND pages_conflicted >= 0",
            name="ck_sync_runs_page_counts",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    sync_source_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sync_sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), server_default="queued")
    triggered_by: Mapped[str] = mapped_column(String(20), server_default="manual")
    files_seen: Mapped[int] = mapped_column(Integer, server_default="0")
    files_changed: Mapped[int] = mapped_column(Integer, server_default="0")
    files_skipped: Mapped[int] = mapped_column(Integer, server_default="0")
    items_created: Mapped[int] = mapped_column(Integer, server_default="0")
    items_updated: Mapped[int] = mapped_column(Integer, server_default="0")
    items_failed: Mapped[int] = mapped_column(Integer, server_default="0")
    pages_created: Mapped[int] = mapped_column(Integer, server_default="0")
    pages_updated: Mapped[int] = mapped_column(Integer, server_default="0")
    pages_archived: Mapped[int] = mapped_column(Integer, server_default="0")
    pages_conflicted: Mapped[int] = mapped_column(Integer, server_default="0")
    commit_sha: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation: Mapped[int] = mapped_column(Integer, server_default="0")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class SyncSourceFile(Base):
    __tablename__ = "sync_source_files"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "sync_source_id",
            "relative_path",
            name="uq_sync_source_files_relative_path",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    sync_source_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sync_sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    relative_path: Mapped[str] = mapped_column(Text, nullable=False)
    page_slug: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What the last run did to this path (create, update, skip-unchanged,
    # conflict, archive or error); null for rows written before it was recorded.
    last_action: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source_fingerprint: Mapped[str | None] = mapped_column(Text, nullable=True)
    file_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    modified_ns: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(String(20), server_default="active")
    last_seen_run_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sync_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class SourceRecord(Base):
    __tablename__ = "source_records"
    __table_args__ = (
        UniqueConstraint("tenant_id", "item_id", "source_version", name="uq_source_records_tenant_item_version"),
        UniqueConstraint("tenant_id", "id", name="uq_source_records_tenant_id_id"),
        CheckConstraint(
            "status IN ('active', 'stale', 'failed', 'deleted', 'superseded')",
            name="ck_source_records_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_kind: Mapped[str] = mapped_column(Text, nullable=False)
    source_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_version: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class SourceChunk(Base):
    __tablename__ = "source_chunks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "source_record_id", "chunk_index", name="uq_source_chunks_tenant_record_index"),
        UniqueConstraint("tenant_id", "source_record_id", "chunk_digest", name="uq_source_chunks_tenant_record_digest"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_record_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("source_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_digest: Mapped[str] = mapped_column(Text, nullable=False)
    span: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    token_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class Claim(Base):
    __tablename__ = "claims"
    __table_args__ = (
        UniqueConstraint("tenant_id", "claim_key", name="uq_claims_tenant_claim_key"),
        CheckConstraint(
            "claim_type IN ('fact', 'preference', 'decision', 'task_state', 'summary', 'classification', 'relationship')",
            name="ck_claims_claim_type",
        ),
        CheckConstraint(
            "status IN ('draft', 'active', 'stale', 'conflicted', 'rejected', 'superseded')",
            name="ck_claims_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    claim_key: Mapped[str] = mapped_column(Text, nullable=False)
    claim_text: Mapped[str] = mapped_column(Text, nullable=False)
    claim_type: Mapped[str] = mapped_column(String(30), nullable=False, server_default="fact")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, server_default="1.0")
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")
    superseded_by_claim_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("claims.id", ondelete="SET NULL"),
        nullable=True,
    )
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    # Recommendation 1 governance surface for derived claims: who owns the
    # claim, who reviews it, when does it expire, and how much harm does
    # citing a stale version cause. Nullable for the same reason as Item.
    governance_owner_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    governance_reviewer_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    governance_verification_state: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )
    governance_verified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    governance_verified_by_subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    governance_verification_deadline: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    governance_risk_class: Mapped[str | None] = mapped_column(String(20), nullable=True)


class ClaimSource(Base):
    __tablename__ = "claim_sources"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "claim_id",
            "source_record_id",
            "source_digest",
            "support_role",
            name="uq_claim_sources_support",
        ),
        CheckConstraint(
            "support_role IN ('supports', 'contradicts', 'context', 'derived_from')",
            name="ck_claim_sources_support_role",
        ),
        CheckConstraint(
            "status IN ('current', 'stale')",
            name="ck_claim_sources_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    claim_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("claims.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_record_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("source_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("source_chunks.id", ondelete="SET NULL"),
        nullable=True,
    )
    support_role: Mapped[str] = mapped_column(String(20), nullable=False, server_default="supports")
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="current")
    source_digest: Mapped[str] = mapped_column(Text, nullable=False)
    source_span: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class Wing(Base):
    __tablename__ = "wings"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_wings_tenant_slug"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(20), server_default="derived")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class Room(Base):
    __tablename__ = "rooms"
    __table_args__ = (UniqueConstraint("tenant_id", "stable_key", name="uq_rooms_tenant_stable_key"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    wing_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("wings.id", ondelete="CASCADE"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(String(160), nullable=False)
    stable_key: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(20), server_default="active")
    redirect_room_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="SET NULL"),
        nullable=True,
    )
    lineage_parent_room_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="SET NULL"),
        nullable=True,
    )
    membership_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    closet_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    snapshot_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    tunnel_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    retrieval_hint_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class RoomSnapshot(Base):
    __tablename__ = "room_snapshots"
    __table_args__ = (UniqueConstraint("room_id", "generation", name="uq_room_snapshots_room_generation"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, server_default="0")
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    representative_item_ids: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class RoomClosetArtifact(Base):
    __tablename__ = "room_closet_artifacts"
    __table_args__ = (UniqueConstraint("room_id", "generation", name="uq_room_closet_artifacts_room_generation"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, server_default="0")
    drawer_refs: Mapped[list[dict[str, object]]] = mapped_column(JSONB, server_default="[]")
    tag_profile: Mapped[dict[str, int]] = mapped_column(JSONB, server_default="{}")
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class RetrievalHintArtifact(Base):
    __tablename__ = "retrieval_hint_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "room_id",
            "source_item_id",
            "source_chunk_index",
            "generation",
            name="uq_retrieval_hint_artifacts_source_generation",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    hint_text: Mapped[str] = mapped_column(Text, nullable=False)
    source_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class RoomMembership(Base):
    __tablename__ = "room_memberships"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "room_id",
            "item_id",
            "source",
            name="uq_room_memberships_room_item_source",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    membership_kind: Mapped[str] = mapped_column(String(20), server_default="primary")
    source: Mapped[str] = mapped_column(String(20), server_default="auto")
    confidence: Mapped[float] = mapped_column(Float, server_default="1.0")
    placement_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class RoomTunnel(Base):
    __tablename__ = "room_tunnels"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "source_room_id",
            "target_room_id",
            "tunnel_type",
            name="uq_room_tunnels_edge",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    tunnel_type: Mapped[str] = mapped_column(String(30), server_default="shared-tag")
    strength: Mapped[float] = mapped_column(Float, server_default="0.0")
    activation_count: Mapped[int] = mapped_column(Integer, server_default="0")
    stability: Mapped[float] = mapped_column(Float, server_default="1.0")
    last_activated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class PalaceRun(Base):
    __tablename__ = "palace_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), server_default="queued")
    triggered_by: Mapped[str] = mapped_column(String(20), server_default="manual")
    scope: Mapped[str] = mapped_column(String(20), server_default="tenant")
    requested_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    applied_generation: Mapped[int] = mapped_column(Integer, server_default="0")
    attempt: Mapped[int] = mapped_column(Integer, server_default="1")
    source_sync_run_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sync_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class PalaceDirtyItem(Base):
    __tablename__ = "palace_dirty_items"
    __table_args__ = (UniqueConstraint("tenant_id", "item_id", name="uq_palace_dirty_items_tenant_item"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("items.id", ondelete="CASCADE"),
        nullable=False,
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(30), server_default="ingest")
    sync_source_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sync_sources.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class PalaceRoomEvent(Base):
    __tablename__ = "palace_room_events"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    room_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class PalaceRoomMerge(Base):
    """One room merge: what the source room held and where it went.

    The source room keeps its row, its ``stable_key`` and its memberships are
    moved to the target. ``membership_snapshot`` holds enough of each original
    source membership to restore it on unmerge inside the retention window.
    """

    __tablename__ = "palace_room_merges"
    __table_args__ = (
        # One active merge per source room; unmerged history stays free.
        Index(
            "uq_palace_room_merges_active_source",
            "tenant_id",
            "source_room_id",
            unique=True,
            postgresql_where=text("state = 'active'"),
        ),
        Index("ix_palace_room_merges_tenant_target", "tenant_id", "target_room_id"),
        CheckConstraint(
            "state IN ('active', 'unmerged')",
            name="ck_palace_room_merges_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    source_room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_room_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("rooms.id", ondelete="CASCADE"),
        nullable=False,
    )
    state: Mapped[str] = mapped_column(String(20), server_default="active")
    memberships_moved: Mapped[int] = mapped_column(Integer, server_default="0")
    memberships_deduped: Mapped[int] = mapped_column(Integer, server_default="0")
    items_affected: Mapped[int] = mapped_column(Integer, server_default="0")
    membership_snapshot: Mapped[list] = mapped_column(JSONB, server_default="[]")
    merged_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    unmerged_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=True,
    )
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
    )


class TenantLlmDailyUsage(Base):
    __tablename__ = "tenant_llm_daily_usage"
    __table_args__ = (
        CheckConstraint(
            "used_tokens >= 0",
            name="ck_tenant_llm_daily_usage_nonnegative",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    usage_day: Mapped[date] = mapped_column(Date, primary_key=True)
    used_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class CandidateCurationArtifact(Base):
    __tablename__ = "candidate_curation_artifacts"
    __table_args__ = (
        CheckConstraint(
            "artifact_kind IN ('candidate_skill', 'candidate_routing_manifest', 'candidate_prompt_guardrail', 'candidate_memory_reflection', 'candidate_source_drift')",
            name="ck_candidate_curation_artifact_kind",
        ),
        CheckConstraint(
            "status IN ('draft', 'needs_source', 'reviewable', 'promoted', 'proposed', 'approved', 'rejected', 'stale', 'deprecated', 'superseded')",
            name="ck_candidate_curation_artifact_status",
        ),
        CheckConstraint(
            "status != 'superseded' OR superseded_by_artifact_id IS NOT NULL",
            name="ck_candidate_curation_superseded_lineage",
        ),
        UniqueConstraint("tenant_id", "dedupe_key", name="uq_candidate_curation_tenant_dedupe"),
        ForeignKeyConstraint(
            ["tenant_id", "source_resource_id"],
            ["source_resources.tenant_id", "source_resources.id"],
            name="fk_candidate_curation_source_resource_tenant",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "previous_source_record_id"],
            ["source_records.tenant_id", "source_records.id"],
            name="fk_candidate_curation_previous_source_record_tenant",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "current_source_record_id"],
            ["source_records.tenant_id", "source_records.id"],
            name="fk_candidate_curation_current_source_record_tenant",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    target_runtime: Mapped[str] = mapped_column(String(80), nullable=False)
    target_surface: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="draft")
    source_item_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default="[]")
    source_digests: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False, server_default="{}")
    source_resource_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    previous_source_record_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    current_source_record_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    affected_item_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default="[]")
    affected_claim_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default="[]")
    evidence_diff: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    dedupe_key: Mapped[str | None] = mapped_column(String(180), nullable=True)
    candidate_body: Mapped[str] = mapped_column(Text, nullable=False)
    privacy_review: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    eval_summary: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    approval: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_by_principal: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="legacy:unknown"
    )
    approved_by_principal: Mapped[str | None] = mapped_column(Text, nullable=True)
    approval_decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, server_default="{}")
    supersedes_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("candidate_curation_artifacts.id", ondelete="SET NULL"),
        nullable=True,
    )
    superseded_by_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("candidate_curation_artifacts.id", ondelete="SET NULL"),
        nullable=True,
    )
    deprecated_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    approved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    deprecated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class CandidateCurationArtifactEvent(Base):
    __tablename__ = "candidate_curation_artifact_events"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    artifact_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("candidate_curation_artifacts.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    next_status: Mapped[str] = mapped_column(String(20), nullable=False)
    previous_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    next_snapshot: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )


class TagTerm(Base):
    """One canonical vocabulary term for a tenant.

    ``term_key`` is the join key stored in ``items.tags``. ``label`` is the
    display form, so a rename never rewrites item rows. ``status`` plus
    ``merged_into_id`` give deprecation and merge without deleting anything.
    """

    __tablename__ = "tag_terms"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, server_default="tag")
    term_key: Mapped[str] = mapped_column(String(160), nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False)
    # The catalog places an item through its terms. Without this pair the only
    # option left to placement was copying the first tag into a room name,
    # which produced rooms called ``Ibm`` and ``Tlt``.
    wing_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    room_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        # RESTRICT keeps ck_tag_terms_merge_shape satisfiable: a merge target is
        # deprecated, never deleted, because deleting it would null the child's
        # merged_into_id while the child still carries status='merged'.
        ForeignKey("tag_terms.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "kind",
            "term_key",
            name="uq_tag_terms_tenant_kind_key",
        ),
        CheckConstraint(
            "kind IN ('tag', 'category')",
            name="ck_tag_terms_kind",
        ),
        CheckConstraint(
            "status IN ('active', 'deprecated', 'merged')",
            name="ck_tag_terms_status",
        ),
        CheckConstraint(
            "(status = 'merged') = (merged_into_id IS NOT NULL)",
            name="ck_tag_terms_merge_shape",
        ),
        CheckConstraint(
            "merged_into_id IS NULL OR merged_into_id <> id",
            name="ck_tag_terms_merge_not_self",
        ),
        Index("ix_tag_terms_tenant_status", "tenant_id", "status"),
    )


class TagAlias(Base):
    """A non-canonical spelling that resolves to one canonical term."""

    __tablename__ = "tag_aliases"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    term_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tag_terms.id", ondelete="CASCADE"),
        nullable=False,
    )
    alias_key: Mapped[str] = mapped_column(String(160), nullable=False)
    created_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "alias_key",
            name="uq_tag_aliases_tenant_alias",
        ),
        Index("ix_tag_aliases_tenant_term", "tenant_id", "term_id"),
    )


class TenantTaxonomySettings(Base):
    """Per-tenant switch and thresholds for the controlled vocabulary.

    Follows the ``memory_scope_profiles`` precedent: a tenant-keyed row read at
    request time, not a process environment variable.
    """

    __tablename__ = "tenant_taxonomy_settings"

    tenant_id: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    # When true, generation keeps the free tags on the item and records the
    # constrained set beside them, so the comparison does not change ranking.
    shadow_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    placement_confidence_threshold: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="0.6"
    )
    room_reuse_similarity_threshold: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="0.82"
    )
    inbox_room_stable_key: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="general:inbox"
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
    __table_args__ = (
        CheckConstraint(
            "placement_confidence_threshold >= 0 AND placement_confidence_threshold <= 1",
            name="ck_tenant_taxonomy_settings_confidence",
        ),
        CheckConstraint(
            "room_reuse_similarity_threshold >= 0 AND room_reuse_similarity_threshold <= 1",
            name="ck_tenant_taxonomy_settings_reuse",
        ),
    )


class TaxonomyBackfillRun(Base):
    """One operator backfill: its cursor, its lease, and its counters.

    The row is the resume point. A crashed run keeps its cursor, so the next
    invocation continues instead of starting over and re-paying for the same
    items, and the lease stops two operators running at once.
    """

    __tablename__ = "taxonomy_backfill_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="running")
    cursor_updated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    cursor_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True))
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    changed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    unmapped_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    estimated_input_tokens: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    estimated_cost_usd: Mapped[float] = mapped_column(
        Numeric(12, 6), nullable=False, server_default="0"
    )
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    options: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default="{}")
    report: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        CheckConstraint("mode IN ('tags', 'placement', 'both')", name="ck_taxonomy_backfill_mode"),
        CheckConstraint(
            "status IN ('running', 'paused', 'completed', 'failed', 'cancelled')",
            name="ck_taxonomy_backfill_status",
        ),
        Index("ix_taxonomy_backfill_runs_tenant_status", "tenant_id", "status"),
    )


class PlacementProposal(Base):
    """Where placement would put an item, recorded while shadow mode is on.

    One row per item. A later decision replaces the row instead of appending,
    because the row answers "where does this item belong now", not "what did
    every run think". Turning shadow off and running the same rule writes the
    membership; no promotion step is needed, and an approved proposal cannot go
    stale while it waits for one.
    """

    __tablename__ = "placement_proposals"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("items.id", ondelete="CASCADE"), nullable=False
    )
    wing_name: Mapped[str] = mapped_column(Text, nullable=False)
    room_name: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    placement_reason: Mapped[str] = mapped_column(Text, nullable=False)
    generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        UniqueConstraint("tenant_id", "item_id", name="uq_placement_proposals_item"),
        Index("ix_placement_proposals_tenant_pair", "tenant_id", "wing_name", "room_name"),
    )
