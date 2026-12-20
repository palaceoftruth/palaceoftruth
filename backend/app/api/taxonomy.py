"""Taxonomy vocabulary API.

Read is open to any principal holding the read capability, so an agent can see
the canonical list and its aliases before it tags anything. Write is closed to
every human-excluded principal: ``require_human_author`` runs before the
capability check, so an agent with a write grant receives
``403 taxonomy_human_author_only`` rather than an insufficient-scope error.

There is no delete route, by design. A term is deprecated or merged, never
removed, so a key that appears on an old item still resolves.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_auth_context, require_api_capability, require_human_author
from app.database import get_db
from app.schemas.taxonomy import (
    AliasCreateIn,
    AliasOut,
    ImportCommitIn,
    ImportCommitOut,
    ImportEntryOut,
    ImportPlanOut,
    ImportPreviewIn,
    ImportResultOut,
    ImportTermIn,
    PlacementProposalSummaryOut,
    TermCreateIn,
    TermListOut,
    TermMergeIn,
    TermOut,
    TermUpdateIn,
)
from app.services import taxonomy

router = APIRouter(prefix="/taxonomy", tags=["taxonomy"])
logger = logging.getLogger(__name__)

TAXONOMY_HUMAN_AUTHOR_REASON = (
    "The vocabulary is owned by a human. An agent may read it and propose terms, "
    "but only a human session may change it."
)

_READ = [Depends(require_api_capability("read"))]
# Write: human session first, then the write capability. Order is the policy.
_WRITE = [
    Depends(
        require_human_author(
            error_code="taxonomy_human_author_only",
            reason=TAXONOMY_HUMAN_AUTHOR_REASON,
        )
    ),
    Depends(require_api_capability("write")),
]


def _author_subject(request: Request) -> str:
    context = get_auth_context(request)
    metadata = context.audit_metadata or {}
    api_key_id = metadata.get("api_key_id")
    if api_key_id:
        return f"api_key:{api_key_id}"
    return context.subject_id or str(context.client_id or context.auth_mode)


def _raise_for(exc: taxonomy.TaxonomyError) -> HTTPException:
    if isinstance(exc, taxonomy.TaxonomyNotFound):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, taxonomy.TaxonomyConflict):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, taxonomy.TaxonomyValidationError):
        return HTTPException(status_code=422, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def _term_out(row: dict) -> TermOut:
    return TermOut(**row)


@router.get("/terms", response_model=TermListOut, dependencies=_READ)
async def get_taxonomy_terms(
    request: Request,
    kind: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
    db: AsyncSession = Depends(get_db),
) -> TermListOut:
    """List the canonical vocabulary, with aliases and merge targets."""
    rows = await taxonomy.list_terms(
        db,
        tenant_id=request.state.tenant_id,
        kind=kind,
        status=status,
        limit=limit,
    )
    return TermListOut(terms=[_term_out(row) for row in rows], count=len(rows))


@router.post("/terms", response_model=TermOut, status_code=201, dependencies=_WRITE)
async def post_taxonomy_term(
    request: Request,
    body: TermCreateIn,
    db: AsyncSession = Depends(get_db),
) -> TermOut:
    """Create one term. The key is normalized exactly as items.tags stores it."""
    try:
        term = await taxonomy.create_term(
            db,
            tenant_id=request.state.tenant_id,
            kind=body.kind,
            term_key=body.term_key,
            label=body.label,
            created_by=_author_subject(request),
        )
        await db.commit()
    except taxonomy.TaxonomyError as exc:
        await db.rollback()
        raise _raise_for(exc) from exc
    rows = await taxonomy.list_terms(db, tenant_id=request.state.tenant_id, limit=5000)
    row = next((item for item in rows if item["id"] == str(term.id)), None)
    if row is None:  # pragma: no cover - the row was just written
        raise HTTPException(status_code=500, detail="term disappeared after write")
    return _term_out(row)


@router.patch("/terms/{term_id}", response_model=TermOut, dependencies=_WRITE)
async def patch_taxonomy_term(
    request: Request,
    term_id: uuid.UUID,
    body: TermUpdateIn,
    db: AsyncSession = Depends(get_db),
) -> TermOut:
    """Rename a term or change its status. A merge is a separate route."""
    try:
        term = await taxonomy.update_term(
            db,
            tenant_id=request.state.tenant_id,
            term_id=term_id,
            label=body.label,
            status=body.status,
        )
        await db.commit()
    except taxonomy.TaxonomyError as exc:
        await db.rollback()
        raise _raise_for(exc) from exc
    rows = await taxonomy.list_terms(db, tenant_id=request.state.tenant_id, limit=5000)
    row = next((item for item in rows if item["id"] == str(term.id)), None)
    if row is None:  # pragma: no cover
        raise HTTPException(status_code=500, detail="term disappeared after write")
    return _term_out(row)


@router.post("/terms/{term_id}/merge", response_model=TermOut, dependencies=_WRITE)
async def post_taxonomy_merge(
    request: Request,
    term_id: uuid.UUID,
    body: TermMergeIn,
    db: AsyncSession = Depends(get_db),
) -> TermOut:
    """Mark a term replaced by another. items.tags is untouched until P5."""
    try:
        term = await taxonomy.merge_term(
            db,
            tenant_id=request.state.tenant_id,
            term_id=term_id,
            target_id=body.target_id,
        )
        await db.commit()
    except taxonomy.TaxonomyError as exc:
        await db.rollback()
        raise _raise_for(exc) from exc
    rows = await taxonomy.list_terms(db, tenant_id=request.state.tenant_id, limit=5000)
    row = next((item for item in rows if item["id"] == str(term.id)), None)
    if row is None:  # pragma: no cover
        raise HTTPException(status_code=500, detail="term disappeared after write")
    return _term_out(row)


@router.post("/terms/{term_id}/aliases", response_model=AliasOut, status_code=201, dependencies=_WRITE)
async def post_taxonomy_alias(
    request: Request,
    term_id: uuid.UUID,
    body: AliasCreateIn,
    db: AsyncSession = Depends(get_db),
) -> AliasOut:
    """Add an alias. It must already occur in items.tags."""
    try:
        alias = await taxonomy.add_alias(
            db,
            tenant_id=request.state.tenant_id,
            term_id=term_id,
            alias_key=body.alias_key,
            created_by=_author_subject(request),
        )
        await db.commit()
    except taxonomy.TaxonomyError as exc:
        await db.rollback()
        raise _raise_for(exc) from exc
    return AliasOut(term_id=str(alias.term_id), alias_key=alias.alias_key)


@router.post("/terms/import/preview", response_model=ImportPlanOut, dependencies=_WRITE)
async def post_taxonomy_import_preview(
    request: Request,
    body: ImportPreviewIn,
    db: AsyncSession = Depends(get_db),
) -> ImportPlanOut:
    """Plan an import without writing anything. The commit must quote plan_id."""
    try:
        plan = await taxonomy.plan_import(
            db,
            tenant_id=request.state.tenant_id,
            terms=[term.model_dump() for term in body.terms],
        )
    except taxonomy.TaxonomyError as exc:
        raise _raise_for(exc) from exc
    return ImportPlanOut(
        plan_id=plan.plan_id,
        entries=[
            ImportEntryOut(
                term_key=entry.term_key,
                label=entry.label,
                action=entry.action,
                reason=entry.reason,
                aliases=entry.aliases,
                wing=entry.wing or None,
                room=entry.room or None,
            )
            for entry in plan.entries
        ],
        counts=plan.counts,
    )


@router.post("/terms/import/commit", response_model=ImportCommitOut, dependencies=_WRITE)
async def post_taxonomy_import_commit(
    request: Request,
    body: ImportCommitIn,
    db: AsyncSession = Depends(get_db),
) -> ImportCommitOut:
    """Apply a previewed import as one transaction. A stale plan is refused."""
    try:
        results = await taxonomy.commit_import(
            db,
            tenant_id=request.state.tenant_id,
            plan_id=body.plan_id,
            terms=[term.model_dump() for term in body.terms],
            created_by=_author_subject(request),
        )
        await db.commit()
    except taxonomy.TaxonomyError as exc:
        await db.rollback()
        raise _raise_for(exc) from exc
    return ImportCommitOut(
        results=[
            ImportResultOut(
                term_key=result.term_key,
                action=result.action,
                aliases_added=result.aliases_added,
                aliases_skipped=result.aliases_skipped,
            )
            for result in results
        ],
        applied=sum(1 for result in results if result.action in {"created", "updated"}),
        skipped=sum(1 for result in results if result.action in {"conflict", "unchanged"}),
    )


@router.get(
    "/placement-proposals",
    response_model=PlacementProposalSummaryOut,
    dependencies=_READ,
)
async def get_placement_proposals(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> PlacementProposalSummaryOut:
    """Show what a shadowed placement pass decided, without moving anything.

    Read-only. The summary carries the shadow switch so a caller can tell an
    active proposal set from one left behind after shadow was turned off.
    """
    data = await taxonomy.placement_proposal_summary(
        db, tenant_id=request.state.tenant_id, limit=limit
    )
    return PlacementProposalSummaryOut(**data)
