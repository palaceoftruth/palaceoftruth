"""Vector + hybrid search service using pgvector halfvec and PostgreSQL full-text."""
import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.embedding_profile import EMBEDDING_DIMENSIONS, EmbeddingProfile, is_default_embedding_profile, resolve_embedding_profile
from app.schemas.search import (
    GovernanceCurrentnessState,
    GovernanceSurface,
    SearchContextChunk,
    SearchResult,
    split_system_provenance_tags,
)
from app.services.artifact_citations import build_artifact_citation
from app.services.embedder import EmbeddingRequestError, EmbeddingService
from app.services.memory_entries import source_project_from_memory_metadata
from app.services.item_dates import source_date_evidence
from app.services.retrieval_provenance import build_retrieval_provenance, classify_retrieval_trust
from app.services.retrieval_hints import report_retrieval_hint_candidates, score_retrieval_hints_for_items
from app.services.retrieval_lenses import resolve_retrieval_lens
from app.services.tag_vocabulary import resolve_tag_filters
from app.services.typesafe import (
    NoulRequest,
    TypeSafeClient,
    TypeSafeConfig,
    get_shared_typesafe_client,
    typesafe_config_from_settings,
)

logger = logging.getLogger(__name__)

_VECTOR_WEIGHT = 0.7
_TEXT_WEIGHT = 0.3
_MIN_CANDIDATE_LIMIT = 20
_MAX_CANDIDATE_LIMIT = 50
_MAX_EXPLICIT_CANDIDATE_LIMIT = 200
_SELECTIVE_ROOM_MAX_ROOMS = 8
_SELECTIVE_ROOM_MAX_ITEMS = 512
_SELECTIVE_ROOM_MAX_CHUNKS = 4096
_SELF_MEMORY_NOTE_PENALTY = 0.05
_NEGATIVE_SELF_MEMORY_NOTE_PENALTY = 0.18
_EXACT_TITLE_MATCH_BONUS = 0.12
_TITLE_PHRASE_MATCH_BONUS = 0.08
_SOURCE_URL_PHRASE_MATCH_BONUS = 0.07
_BODY_PHRASE_MATCH_BONUS = 0.05
_FULL_TOKEN_COVERAGE_BONUS = 0.04
_TITLE_TOKEN_COVERAGE_BONUS = 0.10
_BODY_TOKEN_COVERAGE_BONUS = 0.08
_STRONG_FIELD_PHRASE_MATCH_BONUS = 0.08
_LEADING_TITLE_PHRASE_MATCH_BONUS = 0.035
_SHORT_TITLE_PHRASE_MATCH_BONUS = 0.12
_MAX_LEXICAL_RESCUE_BONUS = 0.28
_SOURCE_AUTHORITY_URL_BONUS = 0.04
_SOURCE_AUTHORITY_METADATA_BONUS = 0.03
_SOURCE_OPERATIONAL_TAG_BONUS = 0.025
# Earned by a candidate whose tag is both authoritative and a canonical
# vocabulary term. There is no bonus for a canonical topic term on its own:
# every item is about something, so a topic bonus would reward vocabulary
# membership instead of evidence quality.
_CANONICAL_AUTHORITY_TERM_BONUS = 0.02


class RetrievalDependencyUnavailableError(RuntimeError):
    """Retryable retrieval failure after safe dependency degradation is exhausted."""

    def __init__(self, *, dependency: str, failure_kind: str) -> None:
        super().__init__(f"{dependency} is temporarily unavailable")
        self.dependency = dependency
        self.failure_kind = failure_kind
        self.retryable = True
_NIST_SOURCE_ROLE_MATCH_BONUS = 0.18
_NIST_SOURCE_ROLE_DECOY_PENALTY = 0.14
_LOW_SIGNAL_SOURCE_PENALTY = 0.08
_LOW_SIGNAL_TAG_PENALTY = 0.05
_CURATED_SOURCE_BONUS = {
    # Authored canon outranks every curated capture type. A canon page is
    # human-ratified text about this tenant, so when it ties a raw capture on
    # semantic score the page must win. It sits above the highest existing
    # curated bonus (0.06) with room to spare, and the body still reaches the
    # caller only as a snippet.
    "canon": 0.12,
    "media": 0.06,
    "feed_article": 0.05,
    "pdf": 0.05,
    "doc": 0.05,
    "web": 0.04,
    "markdown": 0.04,
}
_AUTHORITY_URL_PATTERNS = (
    "doi.org/",
    "nist.gov",
    "csrc.nist.gov",
    ".gov/",
    ".mil/",
)
_AUTHORITY_SOURCE_TYPES = {"pdf", "doc", "markdown", "web", "feed_article"}
_AUTHORITY_TAGS = {
    "authority",
    "authoritative",
    "official",
    "primary-source",
    "standard",
    "standards",
    "policy",
    "compliance",
    "nist-sp800",
}
_OPERATIONAL_TAGS = {"runbook", "incident", "ops", "operational", "control-tower"}
_LOW_SIGNAL_SOURCE_TYPES = {"transcript", "log", "chat", "conversation"}
_LOW_SIGNAL_TAGS = {
    "transcript",
    "raw-transcript",
    "chat-log",
    "conversation-log",
    "debug-log",
    "logs",
}
_DERIVED_ARTIFACT_METADATA_KEYS = (
    "memory_dream",
    "diary_rollup",
    "wakeup_brief",
    "retrieval_hint",
    "conversation_fact",
)
_DERIVED_ARTIFACT_SOURCE_URL_PREFIXES = {
    "memory://dream/": "memory_dream",
    "memory://diary-rollup/": "diary_rollup",
    "memory://wakeup-brief/": "wakeup_brief",
}
_DERIVED_ARTIFACT_TAG_KEYS = {
    "memory-dream": "memory_dream",
    "diary-rollup": "diary_rollup",
    "wake-up-brief": "wakeup_brief",
    "wakeup-brief": "wakeup_brief",
    "palace-routing-manifest": "memory_dream",
    "retrieval-hint": "retrieval_hint",
    "conversation-fact": "conversation_fact",
}
_ARTIFACT_PROVENANCE_LABELS = {
    "canon": "Authored canon",
    "canonical_memory": "Canonical memory",
    "legacy_memory_artifact": "Legacy memory artifact",
    "memory_dream": "Memory Dream",
    "diary_rollup": "Diary rollup",
    "wakeup_brief": "Wake-up brief",
    "retrieval_hint": "Retrieval hint",
    "conversation_fact": "Conversation fact",
    "corpus_item": "Broad corpus item",
}
_DERIVED_ARTIFACT_PENALTY = 0.45
_INTENT_RECENCY_MAX_BONUS = 0.12
_INTENT_RECENCY_HALF_LIFE_DAYS = 14.0
_STALE_CURRENTNESS_PENALTY = 0.55
_GOVERNANCE_EXPIRED_HIGH_RISK_PENALTY = 0.35
_GOVERNANCE_SUPERSEDED_PENALTY = 0.10
_EXACT_IDENTIFIER_MATCH_BONUS = 0.40
_EFFECTIVE_DATE_QUALITY_WEIGHT = {
    "high": 1.0,
    "medium": 0.75,
    "low": 0.35,
}
_STARTUP_CONTEXT_QUERY_PHRASES = (
    "startup context",
    "start up context",
    "wake up",
    "wake-up",
    "wakeup",
    "opening brief",
    "session brief",
)
_CATCH_UP_QUERY_PHRASES = (
    "catch me up",
    "catch-up",
    "catch up",
    "what did i miss",
    "recap",
    "summarize",
    "summary",
    "briefing",
    "brief",
    "digest",
)
_LATEST_STATUS_QUERY_TERMS = {
    "latest",
    "current",
    "currently",
    "status",
    "recent",
    "newest",
    "today",
    "yesterday",
    "tonight",
    "update",
    "updates",
    "now",
}
_EXPLICIT_HISTORICAL_QUERY_PHRASES = (
    "as of",
    "at the time",
    "prior version",
    "previous version",
    "historical version",
    "used to",
)
_EXPLICIT_HISTORICAL_QUERY_TERMS = {"former", "formerly", "historical", "history", "prior", "previous"}
_EXACT_VERSION_RE = re.compile(r"(?<![\w.])v?\d+\.\d+(?:\.\d+)+(?![\w.])", re.IGNORECASE)
_REVISION_QUERY_RE = re.compile(
    r"\b(?:sha|commit|revision|rev)\b(?:\s+(?:is|was|at))?\s*[:#]?\s*[0-9a-f]{7,40}\b",
    re.IGNORECASE,
)
_REVISION_ID_RE = re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE)
_TEMPORAL_QUERY_TERMS = {
    "before",
    "after",
    "since",
    "until",
    "during",
    "when",
    "timeline",
    "history",
    "week",
    "month",
    "year",
}
_EXPLORATORY_QUERY_PHRASES = (
    "find anything",
    "anything about",
    "related to",
    "explore",
    "brainstorm",
    "ideas",
    "similar",
)
_CANONICAL_QUERY_TERMS = {
    "canonical",
    "factual",
    "official",
    "governing",
    "source",
    "policy",
    "standard",
    "standards",
    "nist",
    "rmf",
    "framework",
    "definition",
    "define",
}
_NEGATIVE_SELF_MEMORY_PATTERNS = (
    "don't have any stored knowledge",
    "do not have any stored knowledge",
    "don't know",
    "do not know",
    "doesn't appear",
    "does not appear",
    "not in memory",
    "not in palace of truth",
    "not in palaceoftruth",
    "couldn't find",
    "could not find",
    "can't find",
    "cannot find",
    "didn't surface",
    "did not surface",
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_NIST_PUBLICATION_RE = re.compile(
    r"\b800[-\s]?(53ar5|53a|53b|160v1r1|160v2r1|[0-9]+(?:r[0-9]+)?)\b",
    re.IGNORECASE,
)

_NIST_PUBLICATION_SOURCE_ROLES = {
    "80053r5": "control-catalog",
    "80053ar5": "control-assessment",
    "80053b": "control-baseline",
    "80037r2": "rmf-lifecycle",
    "80039": "enterprise-risk",
    "80030r1": "risk-assessment",
    "800144": "public-cloud-risk",
    "800145": "cloud-definition",
    "800207": "zero-trust-architecture",
    "800160v1r1": "systems-security-engineering",
    "800160v2r1": "cyber-resiliency",
    "800161r1": "supply-chain-risk",
    "800218": "secure-software-framework",
}
_NIST_SOURCE_ROLE_QUERY_PHRASES = {
    "control-assessment": (
        "assessment procedure",
        "assessment procedures",
        "control assessment",
    ),
    "control-baseline": (
        "control baseline",
        "control baselines",
        "baseline material",
        "baselines",
    ),
    "control-catalog": (
        "control catalog",
        "security and privacy controls",
    ),
    "rmf-lifecycle": (
        "risk management framework",
        "rmf steps",
        "categorize select implement assess authorize monitor",
    ),
    "enterprise-risk": (
        "organization level risk",
        "organization mission business process",
        "enterprise risk",
        "risk framing",
    ),
    "risk-assessment": (
        "risk assessment process",
        "conducting risk assessments",
        "threat vulnerability likelihood impact",
    ),
    "cloud-definition": (
        "cloud definition",
        "cloud characteristics",
        "essential characteristics",
        "service models deployment models",
    ),
    "public-cloud-risk": (
        "public cloud risk",
        "public cloud computing outsourcing risk",
        "risk guidance",
    ),
    "zero-trust-architecture": (
        "zero trust architecture",
        "policy engine",
        "policy administrator",
    ),
    "systems-security-engineering": (
        "systems security engineering",
        "trustworthy secure resilient systems",
    ),
    "cyber-resiliency": (
        "cyber resiliency",
        "cyber resilient",
        "resiliency technique",
        "resiliency techniques",
    ),
    "supply-chain-risk": (
        "supply chain risk",
        "cybersecurity supply chain risk management",
        "suppliers acquirers",
    ),
    "secure-software-framework": (
        "secure software development framework",
        "secure software framework",
        "ssdf",
        "practices tasks",
    ),
}
_NIST_SOURCE_ROLE_DECOYS = {
    "control-assessment": {"control-catalog", "control-baseline"},
    "control-baseline": {"control-catalog", "control-assessment"},
    "control-catalog": {"control-baseline", "control-assessment"},
    "rmf-lifecycle": {"enterprise-risk", "risk-assessment"},
    "enterprise-risk": {"rmf-lifecycle", "risk-assessment"},
    "risk-assessment": {"rmf-lifecycle", "enterprise-risk"},
    "cloud-definition": {"public-cloud-risk"},
    "public-cloud-risk": {"cloud-definition"},
    "systems-security-engineering": {"cyber-resiliency"},
    "cyber-resiliency": {"systems-security-engineering"},
    "supply-chain-risk": {"control-catalog", "enterprise-risk"},
    "secure-software-framework": {"supply-chain-risk", "control-catalog"},
    "zero-trust-architecture": {"control-catalog"},
}


@dataclass(frozen=True)
class _EmbeddingSearchPlan:
    table_name: str
    vector_column: str
    half_column: str
    dimensions: int
    profile_filter: str
    profile_name: str | None


def _embedding_search_plan(profile: EmbeddingProfile) -> _EmbeddingSearchPlan:
    if is_default_embedding_profile(profile):
        return _EmbeddingSearchPlan(
            table_name="embeddings",
            vector_column="embedding",
            half_column="embedding_half",
            dimensions=EMBEDDING_DIMENSIONS,
            profile_filter="",
            profile_name=None,
        )
    if profile.dimensions not in {384, 768, 1024, 1536}:
        raise ValueError(f"unsupported embedding profile dimensions: {profile.dimensions}")
    return _EmbeddingSearchPlan(
        table_name="embedding_profile_vectors",
        vector_column=f"embedding_{profile.dimensions}",
        half_column=f"embedding_half_{profile.dimensions}",
        dimensions=profile.dimensions,
        # Keep dimensions literal so PostgreSQL can prove the predicate implies the
        # dimension-specific partial HNSW index predicate.
        profile_filter=(
            f"AND e.profile_name = :embedding_profile_name AND e.dimensions = {profile.dimensions}"
        ),
        profile_name=profile.profile_name,
    )


def _selective_room_guard_ctes(plan: _EmbeddingSearchPlan) -> str:
    """One-snapshot, bounded eligibility probe; never use a truncated set as results."""
    return f"""
            eligible_room_items AS MATERIALIZED (
                SELECT DISTINCT member.item_id
                FROM unnest(CAST(:room_ids AS uuid[])) requested(room_id)
                JOIN LATERAL (
                    SELECT DISTINCT rm.item_id FROM room_memberships rm
                    WHERE rm.tenant_id = :tenant_id AND rm.room_id = requested.room_id
                    ORDER BY rm.item_id
                    LIMIT :item_probe_limit
                ) member ON true
                LIMIT :item_probe_limit
            ), selective_chunk_window AS MATERIALIZED (
                SELECT e.item_id FROM eligible_room_items member
                JOIN LATERAL (
                    SELECT e.item_id FROM {plan.table_name} e
                    WHERE e.tenant_id = :tenant_id AND e.item_id = member.item_id
                    {plan.profile_filter}
                    LIMIT :chunk_probe_limit
                ) e ON true
                WHERE (SELECT count(*) FROM eligible_room_items) < :item_probe_limit
                LIMIT :chunk_probe_limit
            ),
            selective_guard AS MATERIALIZED (
                SELECT (SELECT count(*) FROM eligible_room_items) < :item_probe_limit
                    AND (SELECT count(*) FROM selective_chunk_window) < :chunk_probe_limit AS use_selective
            )
    """


@dataclass(frozen=True)
class QueryIntent:
    name: str
    allow_recency: bool
    allow_salience: bool
    allow_derived_artifacts: bool
    allow_graph_expansion: bool
    allow_strict_source_boosts: bool
    currentness_mode: str = "current"


_QUERY_INTENTS = {
    "canonical_factual": QueryIntent(
        name="canonical_factual",
        allow_recency=False,
        allow_salience=False,
        allow_derived_artifacts=False,
        allow_graph_expansion=False,
        allow_strict_source_boosts=True,
    ),
    "latest_status": QueryIntent(
        name="latest_status",
        allow_recency=True,
        allow_salience=True,
        allow_derived_artifacts=False,
        allow_graph_expansion=False,
        allow_strict_source_boosts=False,
    ),
    "catch_up_summary": QueryIntent(
        name="catch_up_summary",
        allow_recency=True,
        allow_salience=True,
        allow_derived_artifacts=True,
        allow_graph_expansion=False,
        allow_strict_source_boosts=False,
    ),
    "temporal": QueryIntent(
        name="temporal",
        allow_recency=True,
        allow_salience=False,
        allow_derived_artifacts=False,
        allow_graph_expansion=False,
        allow_strict_source_boosts=False,
        currentness_mode="historical",
    ),
    "exploratory": QueryIntent(
        name="exploratory",
        allow_recency=False,
        allow_salience=True,
        allow_derived_artifacts=False,
        allow_graph_expansion=True,
        allow_strict_source_boosts=False,
    ),
    "startup_context": QueryIntent(
        name="startup_context",
        allow_recency=True,
        allow_salience=True,
        allow_derived_artifacts=True,
        allow_graph_expansion=True,
        allow_strict_source_boosts=False,
    ),
}


@dataclass(frozen=True)
class _SearchCandidate:
    item_id: Any
    title: str
    summary: str | None
    source_type: str
    source_url: str | None
    tags: list[str]
    created_at: datetime
    effective_date: datetime | None
    effective_date_source: str | None
    effective_date_quality: str | None
    chunk_text: str
    chunk_index: int
    score: float
    item_metadata: dict[str, Any] | None
    # This identifier comes only from the server-owned memory_entries join.
    # Client metadata must never be enough to grant curated-memory trust.
    canonical_memory_entry_id: Any | None = None
    # Recommendation 1 governance surface (server-owned columns). Nullable
    # across the board so untriaged rows stay "unassigned / unverified" until
    # an operator touches them.
    governance_owner_subject: str | None = None
    governance_reviewer_subject: str | None = None
    governance_verification_state: str | None = None
    governance_verified_at: datetime | None = None
    governance_verified_by_subject: str | None = None
    governance_verification_deadline: datetime | None = None
    governance_risk_class: str | None = None
    governance_superseded_by_item_id: Any | None = None


def _filter_candidates_by_corpus(
    candidates: list[_SearchCandidate],
    corpus_class: Literal["all", "raw_capture", "curated_memory_entry"],
) -> list[_SearchCandidate]:
    if corpus_class == "raw_capture":
        return [
            candidate
            for candidate in candidates
            if candidate.canonical_memory_entry_id is None
        ]
    if corpus_class == "curated_memory_entry":
        return [
            candidate
            for candidate in candidates
            if candidate.canonical_memory_entry_id is not None
        ]
    return candidates


@dataclass(frozen=True)
class _RuntimeRerankDecision:
    item_id: Any
    score: float
    reason: str


class _RuntimeReranker(Protocol):
    name: str

    async def rerank(self, *, query: str, candidates: list[_SearchCandidate]) -> list[_RuntimeRerankDecision]:
        ...


class _LexicalOverlapRuntimeReranker:
    name = "lexical-overlap"

    async def rerank(self, *, query: str, candidates: list[_SearchCandidate]) -> list[_RuntimeRerankDecision]:
        query_tokens = _token_set(query)
        if not query_tokens:
            return []
        decisions: list[_RuntimeRerankDecision] = []
        for candidate in candidates:
            candidate_tokens = (
                _token_set(candidate.title)
                | _token_set(candidate.summary)
                | _token_set(candidate.chunk_text)
            )
            overlap = len(query_tokens & candidate_tokens) / len(query_tokens)
            if overlap:
                decisions.append(
                    _RuntimeRerankDecision(
                        item_id=candidate.item_id,
                        score=round(overlap, 6),
                        reason="query_token_overlap",
                    )
                )
        return decisions


# The query is echoed into every per-candidate question. Jev reads
# instructions literally and loses accuracy when the decision is buried in
# unrelated text, so an overlong query is trimmed rather than sent whole.
_JEV_MAX_QUERY_CHARS = 500


class _JevRuntimeReranker:
    """Scores each candidate against the query with one TypeSafe noul call.

    This mirrors TypeSafe's own re-ranking recipe: the candidate is the
    ``state``, the query rides in the question, and the returned probability
    is the rank key. One request per candidate is deliberate -- packing every
    candidate into a single state triggers the documented "large state with
    irrelevant detail" failure mode, because all but one candidate is noise
    for any given judgement.
    """

    name = "jev"

    def __init__(self, config: TypeSafeConfig, *, client: TypeSafeClient | None = None) -> None:
        self._config = config
        self._client = client

    @staticmethod
    def _candidate_state(candidate: _SearchCandidate) -> str:
        # Title and summary carry signal the raw chunk often lacks, and the
        # chunk carries the detail the title lacks. Blank parts are dropped so
        # the state never contains empty labelled sections.
        parts = [
            ("Title", (candidate.title or "").strip()),
            ("Summary", (candidate.summary or "").strip()),
            ("Passage", (candidate.chunk_text or "").strip()),
        ]
        return "\n\n".join(f"{label}: {value}" for label, value in parts if value)

    async def rerank(self, *, query: str, candidates: list[_SearchCandidate]) -> list[_RuntimeRerankDecision]:
        cleaned_query = " ".join(query.split())[:_JEV_MAX_QUERY_CHARS]
        if not cleaned_query or not candidates:
            return []

        instructions = (
            "The passage contains information that directly answers this search query: "
            f"{cleaned_query}"
        )
        requests = []
        for candidate in candidates:
            state = self._candidate_state(candidate)
            if not state:
                continue
            requests.append(
                NoulRequest(
                    key=candidate.item_id,
                    state=state,
                    instructions=instructions,
                    true_meaning="The passage states information that answers the query.",
                    false_meaning=(
                        "The passage is only on a similar topic, or mentions the subject "
                        "without answering the query."
                    ),
                )
            )
        if not requests:
            return []

        client = self._client or await get_shared_typesafe_client(self._config)
        results = await client.score_noul_batch(requests)
        return [
            _RuntimeRerankDecision(
                item_id=result.key,
                score=round(result.noul, 6),
                reason="jev_noul_answers_query",
            )
            for result in results
        ]


def _runtime_reranker_from_settings() -> _RuntimeReranker | None:
    provider = settings.retrieval_second_stage_reranker_provider.strip().lower()
    if not provider:
        return None
    if provider == "lexical-overlap":
        return _LexicalOverlapRuntimeReranker()
    if provider == "jev":
        # Config validation already rejects a boot with jev enabled and no key,
        # but the guard is repeated here because tests and operators can flip
        # the provider at runtime without re-running that validator.
        if not settings.retrieval_second_stage_reranker_allow_external_content:
            raise ValueError(
                "jev reranker requires retrieval_second_stage_reranker_allow_external_content"
            )
        config = typesafe_config_from_settings(settings)
        if not config.enabled:
            raise ValueError("jev reranker requires TYPESAFE_API_KEY")
        return _JevRuntimeReranker(config)
    raise ValueError(f"unsupported second-stage reranker provider: {provider}")


def _candidate_fetch_limit(limit: int, candidate_limit: int | None = None) -> int:
    if candidate_limit is None:
        return min(max(limit * 4, _MIN_CANDIDATE_LIMIT), _MAX_CANDIDATE_LIMIT)
    return min(max(candidate_limit, limit, 1), _MAX_EXPLICIT_CANDIDATE_LIMIT)


def _is_agent_self_note(candidate: _SearchCandidate) -> bool:
    memory_entry = (candidate.item_metadata or {}).get("memory_entry") or {}
    scope = memory_entry.get("scope") or {}
    return (
        candidate.source_type == "note"
        and memory_entry.get("source") == "hermes-agent"
        and memory_entry.get("created_by_role") == "assistant"
        and scope.get("type") == "agent"
    )


def _looks_like_negative_self_memory(candidate: _SearchCandidate) -> bool:
    haystack = " ".join(
        part for part in (candidate.title, candidate.summary, candidate.chunk_text) if part
    ).lower()
    return any(pattern in haystack for pattern in _NEGATIVE_SELF_MEMORY_PATTERNS)


def _metadata_value(candidate: _SearchCandidate, key: str) -> Any:
    metadata = candidate.item_metadata or {}
    memory_entry = metadata.get("memory_entry") if isinstance(metadata.get("memory_entry"), dict) else {}
    return metadata.get(key) or memory_entry.get(key)


# Trust and provenance assertions a writer could place in its own metadata.
# Retrieval computes these from server-owned facts, so the stored copies are
# dropped before any trust decision reads them.
_CLIENT_ASSERTED_TRUST_KEYS = (
    "retrieval_provenance",
    "retrieval_trust",
    "trust_class",
    "source_support_level",
    "source_support_state",
)


def _strip_client_asserted_trust(metadata: dict[str, Any]) -> dict[str, Any]:
    """Remove writer-supplied trust claims from every metadata layer."""
    for key in _CLIENT_ASSERTED_TRUST_KEYS:
        metadata.pop(key, None)
    memory_entry = metadata.get("memory_entry")
    if isinstance(memory_entry, dict):
        memory_entry = dict(memory_entry)
        for key in _CLIENT_ASSERTED_TRUST_KEYS:
            memory_entry.pop(key, None)
        client_metadata = memory_entry.get("metadata")
        if isinstance(client_metadata, dict):
            client_metadata = dict(client_metadata)
            for key in _CLIENT_ASSERTED_TRUST_KEYS:
                client_metadata.pop(key, None)
            memory_entry["metadata"] = client_metadata
        metadata["memory_entry"] = memory_entry
    return metadata


def _with_canonical_currentness(row: Any) -> dict[str, Any]:
    """Overlay DB-owned memory temporal fields without trusting item metadata."""
    metadata = _strip_client_asserted_trust(dict(row.item_metadata or {}))
    memory_entry = dict(metadata.get("memory_entry") or {})
    for key in ("valid_until", "superseded_by_entry_id", "superseded", "source_status"):
        metadata.pop(key, None)
        memory_entry.pop(key, None)
    valid_until = getattr(row, "canonical_valid_until", None)
    superseded_by = getattr(row, "canonical_superseded_by_entry_id", None)
    source_status = getattr(row, "canonical_source_status", None)
    if valid_until is not None:
        memory_entry["valid_until"] = valid_until
    else:
        memory_entry.pop("valid_until", None)
    if superseded_by is not None:
        memory_entry["superseded_by_entry_id"] = superseded_by
    else:
        memory_entry.pop("superseded_by_entry_id", None)
    if source_status is not None:
        memory_entry["source_status"] = source_status
    if memory_entry:
        metadata["memory_entry"] = memory_entry
    return metadata


def _retrieved_scope_from_metadata(item_metadata: dict[str, Any] | None) -> tuple[str | None, str | None, str]:
    memory_entry = (item_metadata or {}).get("memory_entry")
    if not isinstance(memory_entry, dict):
        return None, None, "general"
    scope = memory_entry.get("scope")
    if not isinstance(scope, dict):
        return None, None, "general"
    scope_type = str(scope.get("type") or "").strip()
    scope_key = str(scope.get("key") or "").strip() or None
    if not scope_type:
        return None, None, "general"
    if scope_type == "tenant_shared":
        return scope_type, None, "tenant_shared"
    if scope_key:
        return scope_type, scope_key, f"{scope_type}/{scope_key}"
    return scope_type, None, scope_type


def _conversation_fact_metadata(item_metadata: dict[str, Any] | None) -> dict[str, Any]:
    metadata = item_metadata or {}
    top_level = metadata.get("conversation_fact")
    if isinstance(top_level, dict):
        return top_level
    memory_entry = metadata.get("memory_entry")
    if not isinstance(memory_entry, dict):
        return {}
    client_metadata = memory_entry.get("metadata")
    if not isinstance(client_metadata, dict):
        return {}
    nested = client_metadata.get("conversation_fact")
    return nested if isinstance(nested, dict) else {}


def _conversation_fact_source_item_id(item_metadata: dict[str, Any] | None) -> Any | None:
    value = _conversation_fact_metadata(item_metadata).get("source_item_id")
    if value is None:
        return None
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _conversation_fact_source_span(item_metadata: dict[str, Any] | None) -> dict[str, Any] | None:
    span = _conversation_fact_metadata(item_metadata).get("source_span")
    return span if isinstance(span, dict) else None


def _derived_artifact_keys(candidate: _SearchCandidate) -> tuple[str, ...]:
    metadata = candidate.item_metadata or {}
    keys = [
        key
        for key in _DERIVED_ARTIFACT_METADATA_KEYS
        if isinstance(metadata.get(key), dict)
    ]
    source_url = (candidate.source_url or "").lower()
    for prefix, key in _DERIVED_ARTIFACT_SOURCE_URL_PREFIXES.items():
        if source_url.startswith(prefix) and key not in keys:
            keys.append(key)
    for tag in candidate.tags:
        key = _DERIVED_ARTIFACT_TAG_KEYS.get(tag.lower())
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


def _is_canon_candidate(candidate: _SearchCandidate) -> bool:
    """A canon page is authored by a human, so it is never an unsourced capture."""
    if candidate.source_type == "canon":
        return True
    metadata = candidate.item_metadata or {}
    return isinstance(metadata.get("canon"), dict)


def _artifact_provenance(candidate: _SearchCandidate) -> tuple[str, str]:
    if _is_canon_candidate(candidate):
        return "canon", _ARTIFACT_PROVENANCE_LABELS["canon"]

    derived_keys = _derived_artifact_keys(candidate)
    if derived_keys:
        key = derived_keys[0]
        return key, _ARTIFACT_PROVENANCE_LABELS.get(key, key.replace("_", " ").title())

    metadata = candidate.item_metadata or {}
    memory_entry = metadata.get("memory_entry")
    if candidate.canonical_memory_entry_id is not None:
        key = (
            "legacy_memory_artifact"
            if isinstance(memory_entry, dict) and memory_entry.get("legacy_kind")
            else "canonical_memory"
        )
        return key, _ARTIFACT_PROVENANCE_LABELS[key]

    return "corpus_item", _ARTIFACT_PROVENANCE_LABELS["corpus_item"]


def _trace_counts(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        value = row.get(key)
        if isinstance(value, str) and value:
            counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _source_support_level(candidate: _SearchCandidate) -> str | None:
    value = _metadata_value(candidate, "source_support_level")
    if isinstance(value, str) and value:
        return value
    # Authored canon is a first-party source, never a partial or unsourced one.
    if _is_canon_candidate(candidate):
        return "direct_source"
    return None


def _tags_request_derived_artifacts(tags: list[str] | None) -> bool:
    return any(tag.lower() in _DERIVED_ARTIFACT_TAG_KEYS for tag in (tags or []))


def classify_query_intent(query: str) -> QueryIntent:
    normalized = " ".join(_TOKEN_RE.findall(query.lower()))
    if not normalized:
        return _QUERY_INTENTS["canonical_factual"]
    tokens = set(normalized.split())
    if _contains_normalized_phrase(normalized, _STARTUP_CONTEXT_QUERY_PHRASES):
        return _QUERY_INTENTS["startup_context"]
    if _contains_normalized_phrase(normalized, _CATCH_UP_QUERY_PHRASES):
        return _QUERY_INTENTS["catch_up_summary"]
    if (
        _contains_normalized_phrase(normalized, _EXPLICIT_HISTORICAL_QUERY_PHRASES)
        or tokens & _EXPLICIT_HISTORICAL_QUERY_TERMS
        or _YEAR_RE.search(normalized)
        or _EXACT_VERSION_RE.search(query)
        or _REVISION_QUERY_RE.search(query)
    ):
        return _QUERY_INTENTS["temporal"]
    if tokens & _LATEST_STATUS_QUERY_TERMS:
        return _QUERY_INTENTS["latest_status"]
    if tokens & _TEMPORAL_QUERY_TERMS:
        return _QUERY_INTENTS["temporal"]
    if _contains_normalized_phrase(normalized, _EXPLORATORY_QUERY_PHRASES):
        return _QUERY_INTENTS["exploratory"]
    if tokens & _CANONICAL_QUERY_TERMS:
        return _QUERY_INTENTS["canonical_factual"]
    return _QUERY_INTENTS["canonical_factual"]


def _contains_normalized_phrase(normalized_query: str, phrases: tuple[str, ...]) -> bool:
    return any(" ".join(_TOKEN_RE.findall(phrase)) in normalized_query for phrase in phrases)


def _query_allows_derived_artifacts(query: str) -> bool:
    return classify_query_intent(query).allow_derived_artifacts


def _apply_derived_artifact_policy(intent: QueryIntent, *, include_derived_artifacts: bool) -> QueryIntent:
    if not include_derived_artifacts or intent.allow_derived_artifacts:
        return intent
    return replace(intent, allow_derived_artifacts=True)


def _normalized_phrase(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(_TOKEN_RE.findall(value.lower()))


def _token_set(value: str | None) -> set[str]:
    return set(_TOKEN_RE.findall((value or "").lower()))


def _token_list(value: str | None) -> list[str]:
    return _TOKEN_RE.findall((value or "").lower())


def _requested_identifiers(query: str) -> set[str]:
    identifiers = {
        match.group(0).lower().removeprefix("v")
        for match in _EXACT_VERSION_RE.finditer(query)
    }
    if _REVISION_QUERY_RE.search(query):
        identifiers.update(match.group(0).lower() for match in _REVISION_ID_RE.finditer(query))
    return identifiers


def _candidate_contains_identifier(candidate: _SearchCandidate, identifiers: set[str]) -> bool:
    candidate_text = " ".join(
        part for part in (candidate.title, candidate.summary, candidate.chunk_text, candidate.source_url) if part
    ).lower()
    return any(identifier in candidate_text for identifier in identifiers)


def _candidate_matches_or_is_identifier_neutral(
    candidate: _SearchCandidate,
    requested_identifiers: set[str],
) -> bool:
    candidate_text = " ".join(
        part for part in (candidate.title, candidate.summary, candidate.chunk_text, candidate.source_url) if part
    ).lower()
    advertised = {
        match.group(0).lower().removeprefix("v")
        for match in _EXACT_VERSION_RE.finditer(candidate_text)
    }
    if _REVISION_QUERY_RE.search(candidate_text):
        advertised.update(match.group(0).lower() for match in _REVISION_ID_RE.finditer(candidate_text))
    return not advertised or bool(advertised & requested_identifiers)


def _normalize_nist_publication_id(value: str | None) -> str | None:
    if not value:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "", value.lower())
    if normalized.startswith("nistsp"):
        normalized = normalized[6:]
    if normalized.startswith("sp"):
        normalized = normalized[2:]
    if normalized in _NIST_PUBLICATION_SOURCE_ROLES:
        return normalized
    return None


def _candidate_nist_publication_id(candidate: _SearchCandidate) -> str | None:
    metadata_value = _metadata_value(candidate, "publication_id")
    if (publication_id := _normalize_nist_publication_id(str(metadata_value) if metadata_value else None)):
        return publication_id

    nist_metadata = _metadata_value(candidate, "nist")
    if isinstance(nist_metadata, dict):
        publication = nist_metadata.get("publication_id")
        if (publication_id := _normalize_nist_publication_id(str(publication) if publication else None)):
            return publication_id

    haystack = " ".join(
        part
        for part in (candidate.title, candidate.summary, candidate.source_url, candidate.chunk_text[:200])
        if part
    )
    for match in _NIST_PUBLICATION_RE.finditer(haystack):
        if (publication_id := _normalize_nist_publication_id(match.group(0))):
            return publication_id
    return None


def _candidate_nist_source_role(candidate: _SearchCandidate) -> str | None:
    publication_id = _candidate_nist_publication_id(candidate)
    if publication_id is None:
        return None
    return _NIST_PUBLICATION_SOURCE_ROLES.get(publication_id)


def _query_nist_source_role(query: str) -> str | None:
    normalized_query = _normalized_phrase(query)
    if not normalized_query:
        return None

    matches: list[tuple[int, int, str]] = []
    for role, phrases in _NIST_SOURCE_ROLE_QUERY_PHRASES.items():
        for phrase in phrases:
            normalized_phrase = _normalized_phrase(phrase)
            position = normalized_query.find(normalized_phrase)
            if position >= 0:
                matches.append((position, -len(normalized_phrase), role))
    if not matches:
        return None
    matches.sort()
    return matches[0][2]


def _nist_source_role_adjustments(query: str, candidate: _SearchCandidate) -> dict[str, float]:
    query_role = _query_nist_source_role(query)
    candidate_role = _candidate_nist_source_role(candidate)
    if not query_role or not candidate_role:
        return {}
    if candidate_role == query_role:
        return {"nist_source_role_match": _NIST_SOURCE_ROLE_MATCH_BONUS}
    if candidate_role in _NIST_SOURCE_ROLE_DECOYS.get(query_role, set()):
        return {"nist_source_role_decoy": -_NIST_SOURCE_ROLE_DECOY_PENALTY}
    return {}


def _has_contiguous_token_overlap(query_tokens: list[str], field_tokens: list[str], *, min_length: int) -> bool:
    if len(query_tokens) < min_length or len(field_tokens) < min_length:
        return False
    query_windows = {
        tuple(query_tokens[index : index + min_length])
        for index in range(len(query_tokens) - min_length + 1)
    }
    return any(
        tuple(field_tokens[index : index + min_length]) in query_windows
        for index in range(len(field_tokens) - min_length + 1)
    )


def _has_leading_query_phrase_in_field(
    query_tokens: list[str],
    field_tokens: list[str],
    *,
    min_length: int,
) -> bool:
    if len(query_tokens) < min_length or len(field_tokens) < min_length:
        return False
    leading_query_phrase = tuple(query_tokens[:min_length])
    return any(
        tuple(field_tokens[index : index + min_length]) == leading_query_phrase
        for index in range(len(field_tokens) - min_length + 1)
    )


def _token_coverage_bonus(
    query_tokens: set[str],
    field_tokens: set[str],
    *,
    weight: float,
    min_coverage: float,
) -> float:
    if len(query_tokens) < 4:
        return 0.0
    coverage = len(query_tokens & field_tokens) / len(query_tokens)
    if coverage < min_coverage:
        return 0.0
    return weight * coverage


def _lexical_rescue_bonus(query: str, candidate: _SearchCandidate) -> float:
    if _is_agent_self_note(candidate):
        return 0.0

    normalized_query = _normalized_phrase(query)
    if len(normalized_query) < 3:
        return 0.0

    title_phrase = _normalized_phrase(candidate.title)
    summary_phrase = _normalized_phrase(candidate.summary)
    chunk_phrase = _normalized_phrase(candidate.chunk_text)
    source_url_phrase = _normalized_phrase(candidate.source_url)
    title_tokens = _token_set(candidate.title)
    summary_tokens = _token_set(candidate.summary)
    chunk_tokens = _token_set(candidate.chunk_text)
    source_url_tokens = _token_set(candidate.source_url)
    query_tokens = _token_set(query)
    query_token_list = _token_list(query)
    title_token_list = _token_list(candidate.title)
    summary_token_list = _token_list(candidate.summary)
    chunk_token_list = _token_list(candidate.chunk_text)

    bonus = 0.0
    if title_phrase == normalized_query:
        bonus += _EXACT_TITLE_MATCH_BONUS
    elif normalized_query in title_phrase:
        bonus += _TITLE_PHRASE_MATCH_BONUS

    if 2 <= len(query_token_list) <= 4 and _has_contiguous_token_overlap(
        query_token_list,
        title_token_list,
        min_length=len(query_token_list),
    ):
        bonus += _SHORT_TITLE_PHRASE_MATCH_BONUS

    if (
        _has_contiguous_token_overlap(query_token_list, title_token_list, min_length=3)
        or _has_contiguous_token_overlap(query_token_list, summary_token_list, min_length=3)
        or _has_contiguous_token_overlap(query_token_list, chunk_token_list, min_length=4)
    ):
        bonus += _STRONG_FIELD_PHRASE_MATCH_BONUS

    if _has_leading_query_phrase_in_field(
        query_token_list,
        title_token_list,
        min_length=3,
    ):
        bonus += _LEADING_TITLE_PHRASE_MATCH_BONUS

    if source_url_phrase and normalized_query in source_url_phrase:
        bonus += _SOURCE_URL_PHRASE_MATCH_BONUS

    if normalized_query in summary_phrase or normalized_query in chunk_phrase:
        bonus += _BODY_PHRASE_MATCH_BONUS

    if len(query_tokens) >= 2:
        body_tokens = summary_tokens | chunk_tokens
        searchable_tokens = title_tokens | body_tokens | source_url_tokens
        if query_tokens.issubset(searchable_tokens):
            bonus += _FULL_TOKEN_COVERAGE_BONUS
        bonus += _token_coverage_bonus(
            query_tokens,
            title_tokens,
            weight=_TITLE_TOKEN_COVERAGE_BONUS,
            min_coverage=0.35,
        )
        bonus += _token_coverage_bonus(
            query_tokens,
            body_tokens,
            weight=_BODY_TOKEN_COVERAGE_BONUS,
            min_coverage=0.6,
        )

    return min(bonus, _MAX_LEXICAL_RESCUE_BONUS)


def _source_aware_adjustments(
    candidate: _SearchCandidate, *, canonical_terms: frozenset[str] = frozenset()
) -> dict[str, float]:
    adjustments: dict[str, float] = {}
    source_url = (candidate.source_url or "").lower()
    tags = {tag.lower() for tag in candidate.tags}
    source_kind = str(_metadata_value(candidate, "source_kind") or "").lower()
    authority = str(_metadata_value(candidate, "authority") or "").lower()

    if candidate.source_type in _AUTHORITY_SOURCE_TYPES and any(
        pattern in source_url for pattern in _AUTHORITY_URL_PATTERNS
    ):
        adjustments["authority_url"] = _SOURCE_AUTHORITY_URL_BONUS
    if tags & _AUTHORITY_TAGS or authority in {"primary", "official", "governing"}:
        adjustments["authority_metadata"] = _SOURCE_AUTHORITY_METADATA_BONUS
    if canonical_terms and (tags & _AUTHORITY_TAGS) and (tags & canonical_terms):
        adjustments["canonical_authority_term"] = _CANONICAL_AUTHORITY_TERM_BONUS
    if tags & _OPERATIONAL_TAGS:
        adjustments["operational_tags"] = _SOURCE_OPERATIONAL_TAG_BONUS
    if candidate.source_type in _LOW_SIGNAL_SOURCE_TYPES or source_kind in _LOW_SIGNAL_SOURCE_TYPES:
        adjustments["low_signal_source"] = -_LOW_SIGNAL_SOURCE_PENALTY
    if tags & _LOW_SIGNAL_TAGS:
        adjustments["low_signal_tags"] = -_LOW_SIGNAL_TAG_PENALTY
    return adjustments


def _recency_adjustment(candidate: _SearchCandidate, *, now: datetime | None = None) -> float:
    effective_date = candidate.effective_date or candidate.created_at
    if effective_date.tzinfo is None:
        effective_date = effective_date.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    age_days = max((reference - effective_date.astimezone(timezone.utc)).total_seconds() / 86400, 0.0)
    freshness = 1 / (1 + (age_days / _INTENT_RECENCY_HALF_LIFE_DAYS))
    quality_weight = _EFFECTIVE_DATE_QUALITY_WEIGHT.get(candidate.effective_date_quality or "high", 1.0)
    return _INTENT_RECENCY_MAX_BONUS * quality_weight * freshness


def _metadata_datetime(candidate: _SearchCandidate, key: str) -> datetime | None:
    value = _metadata_value(candidate, key)
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _candidate_currentness(candidate: _SearchCandidate, *, now: datetime | None = None) -> dict[str, Any]:
    """Interpret only canonical temporal metadata; absence remains an evergreen item."""
    reference = now or datetime.now(timezone.utc)
    valid_until = _metadata_datetime(candidate, "valid_until")
    superseded_by = _metadata_value(candidate, "superseded_by_entry_id")
    superseded = superseded_by is not None
    source_status = str(_metadata_value(candidate, "source_status") or "").lower()
    expired = valid_until is not None and valid_until <= reference
    last_verified = _metadata_datetime(candidate, "last_verified_at") or _metadata_datetime(candidate, "last_verified")
    if superseded:
        state = "superseded"
    elif expired:
        state = "expired"
    elif source_status in {"stale", "failed", "deleted", "superseded"}:
        state = "stale"
    else:
        state = "current"
    return {
        "state": state,
        "last_verified_at": last_verified,
        "valid_until": valid_until,
        "superseded_by_entry_id": str(superseded_by) if superseded_by is not None else None,
    }


def _candidate_governance_currentness(candidate: _SearchCandidate, *, now: datetime | None = None) -> dict[str, Any]:
    """Interpret Recommendation 1 governance accountability as a single state.

    Absence of accountability (``governance_owner_subject IS NULL`` and no
    verification_state) is its own state (``"unassigned"``) so callers can
    tell "no owner" apart from "owner exists and item is verified". A
    ``rejected`` verification_state is treated as superseded: the item is
    no longer current truth even though the supersession chain lives
    elsewhere.
    """
    reference = now or datetime.now(timezone.utc)
    deadline = candidate.governance_verification_deadline
    if deadline is not None and deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    superseded_by = candidate.governance_superseded_by_item_id
    verification_state = candidate.governance_verification_state
    expired = deadline is not None and deadline <= reference

    if superseded_by is not None:
        state = "superseded"
    elif verification_state == "rejected":
        state = "superseded"
    elif expired:
        state = "expired"
    elif verification_state in {"verified", "stale"} and (deadline is None or deadline > reference):
        state = "current"
    else:
        state = "unassigned"

    return {
        "state": state,
        "deadline": deadline,
        "superseded_by_item_id": str(superseded_by) if superseded_by is not None else None,
        "verification_state": verification_state,
    }


def _score_candidate(
    candidate: _SearchCandidate,
    query: str,
    *,
    intent: QueryIntent,
    source_ranking_enabled: bool,
    relationship_graph_score: float | None = None,
    relationship_graph_weight: float = 1.0,
    retrieval_hint_score: float | None = None,
    canonical_terms: frozenset[str] = frozenset(),
) -> tuple[float, dict[str, float]]:
    adjustments: dict[str, float] = {}
    curated_source_bonus = _CURATED_SOURCE_BONUS.get(candidate.source_type, 0.0)
    if curated_source_bonus:
        adjustments["curated_source"] = curated_source_bonus
    lexical_rescue_bonus = _lexical_rescue_bonus(query, candidate)
    if lexical_rescue_bonus:
        adjustments["lexical_rescue"] = lexical_rescue_bonus
    requested_identifiers = _requested_identifiers(query)
    if requested_identifiers and _candidate_contains_identifier(candidate, requested_identifiers):
        adjustments["exact_identifier"] = _EXACT_IDENTIFIER_MATCH_BONUS
    if _is_agent_self_note(candidate):
        adjustments["self_memory_note"] = -_SELF_MEMORY_NOTE_PENALTY
        if _looks_like_negative_self_memory(candidate):
            adjustments["negative_self_memory_note"] = -_NEGATIVE_SELF_MEMORY_NOTE_PENALTY
    if _derived_artifact_keys(candidate) and not intent.allow_derived_artifacts:
        adjustments["derived_artifact"] = -_DERIVED_ARTIFACT_PENALTY
    if intent.allow_recency:
        adjustments["intent_recency"] = _recency_adjustment(candidate)
    currentness = _candidate_currentness(candidate)
    if intent.currentness_mode != "historical" and currentness["state"] != "current":
        adjustments["stale_currentness"] = -_STALE_CURRENTNESS_PENALTY
    # Recommendation 1: accountably-owned knowledge. Expired high-risk items
    # must be visibly demoted (penalty + explicit warning in the wire) without
    # being silently hidden; superseded items only appear defensively if the
    # current-mode SQL pre-filter did not strip them, so we still nudge them
    # down to keep the contract honest.
    governance_currentness = _candidate_governance_currentness(candidate)
    if intent.currentness_mode != "historical":
        if (
            governance_currentness["state"] == "expired"
            and candidate.governance_risk_class in {"high", "critical"}
        ):
            adjustments["governance_expired_high_risk"] = -_GOVERNANCE_EXPIRED_HIGH_RISK_PENALTY
        if governance_currentness["state"] == "superseded":
            adjustments["governance_superseded"] = -_GOVERNANCE_SUPERSEDED_PENALTY
    if source_ranking_enabled and intent.allow_strict_source_boosts:
        adjustments.update(
            _source_aware_adjustments(candidate, canonical_terms=canonical_terms)
        )
        adjustments.update(_nist_source_role_adjustments(query, candidate))
    if relationship_graph_score:
        adjustments["relationship_graph"] = min(
            settings.retrieval_relationship_max_bonus,
            settings.retrieval_relationship_max_bonus * max(relationship_graph_score, 0.0) * relationship_graph_weight,
        )
    if retrieval_hint_score:
        adjustments["retrieval_hint"] = min(
            settings.retrieval_hint_ranking_max_bonus,
            settings.retrieval_hint_ranking_max_bonus * max(retrieval_hint_score, 0.0),
        )
    adjusted = candidate.score + sum(adjustments.values())
    return adjusted, adjustments


def _second_stage_candidate_limit(effective_candidate_limit: int) -> int:
    configured = max(settings.retrieval_second_stage_reranker_candidate_limit, 1)
    return min(configured, effective_candidate_limit)


def _build_disabled_reranker_trace(*, reason: str = "disabled") -> dict[str, Any]:
    return {
        "enabled": False,
        "provider": None,
        "status": reason,
        "candidate_limit": None,
        "candidate_count": 0,
        "latency_ms": None,
        "changed_top_k": False,
        "top_k_before": [],
        "top_k_after": [],
    }


async def _apply_second_stage_reranker(
    *,
    query: str,
    limit: int,
    effective_candidate_limit: int,
    scored_candidates: list[tuple[float, dict[str, float], _SearchCandidate]],
) -> tuple[list[tuple[float, dict[str, float], _SearchCandidate]], dict[str, Any], dict[Any, dict[str, Any]]]:
    if not settings.retrieval_second_stage_reranker_enabled:
        return scored_candidates, _build_disabled_reranker_trace(), {}

    provider = settings.retrieval_second_stage_reranker_provider.strip()
    bounded_limit = _second_stage_candidate_limit(effective_candidate_limit)
    candidate_rows = scored_candidates[:bounded_limit]
    trace: dict[str, Any] = {
        "enabled": True,
        "provider": provider or None,
        "model": provider or None,
        "status": "disabled",
        "candidate_limit": bounded_limit,
        "candidate_count": len(candidate_rows),
        "timeout_ms": settings.retrieval_second_stage_reranker_timeout_ms,
        "latency_ms": None,
        "changed_top_k": False,
        "top_k_before": [str(candidate.item_id) for _, _, candidate in scored_candidates[:limit]],
        "top_k_after": [str(candidate.item_id) for _, _, candidate in scored_candidates[:limit]],
    }
    if not candidate_rows:
        trace["status"] = "empty_candidates"
        return scored_candidates, trace, {}

    try:
        reranker = _runtime_reranker_from_settings()
    except ValueError as exc:
        trace["status"] = "fallback_error"
        trace["error_class"] = exc.__class__.__name__
        logger.warning("Second-stage reranker disabled by invalid provider: %s", exc)
        return scored_candidates, trace, {}
    if reranker is None:
        trace["status"] = "missing_provider"
        return scored_candidates, trace, {}

    # A provider that reaches the network must be cancelled at the budget, not
    # merely measured after the fact. wait_for enforces the deadline for any
    # provider that awaits; the elapsed-time check below still catches a purely
    # synchronous provider that never yields to the loop.
    timeout_ms = settings.retrieval_second_stage_reranker_timeout_ms
    start = time.perf_counter()
    try:
        decisions = await asyncio.wait_for(
            reranker.rerank(
                query=query,
                candidates=[candidate for _, _, candidate in candidate_rows],
            ),
            timeout=max(timeout_ms, 1) / 1000,
        )
    except asyncio.TimeoutError:
        trace["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
        trace["status"] = "fallback_timeout"
        logger.warning(
            "Second-stage reranker exceeded %sms; falling back to baseline ranking", timeout_ms
        )
        return scored_candidates, trace, {}
    except Exception as exc:  # pragma: no cover - exercised through monkeypatched tests
        trace["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
        trace["status"] = "fallback_error"
        trace["error_class"] = exc.__class__.__name__
        logger.warning("Second-stage reranker failed; falling back to baseline ranking", exc_info=True)
        return scored_candidates, trace, {}

    latency_ms = round((time.perf_counter() - start) * 1000, 3)
    trace["latency_ms"] = latency_ms
    if latency_ms > timeout_ms:
        trace["status"] = "fallback_timeout"
        return scored_candidates, trace, {}

    decision_by_item = {decision.item_id: decision for decision in decisions}
    if not decision_by_item:
        trace["status"] = "no_decisions"
        return scored_candidates, trace, {}

    max_bonus = max(settings.retrieval_second_stage_reranker_max_bonus, 0.0)
    per_item_trace: dict[Any, dict[str, Any]] = {}
    reranked_rows: list[tuple[float, dict[str, float], _SearchCandidate]] = []
    for adjusted_score, adjustments, candidate in scored_candidates:
        decision = decision_by_item.get(candidate.item_id)
        if decision is None:
            reranked_rows.append((adjusted_score, adjustments, candidate))
            continue
        normalized_score = max(min(float(decision.score), 1.0), 0.0)
        bonus = max_bonus * normalized_score
        updated_adjustments = dict(adjustments)
        if bonus:
            updated_adjustments["second_stage_reranker"] = bonus
        per_item_trace[candidate.item_id] = {
            "score": round(normalized_score, 6),
            "bonus": round(bonus, 6),
            "reason": decision.reason,
            "provider": reranker.name,
        }
        reranked_rows.append((adjusted_score + bonus, updated_adjustments, candidate))

    reranked_rows.sort(key=lambda pair: pair[0], reverse=True)
    trace["status"] = "applied"
    trace["provider"] = reranker.name
    trace["model"] = reranker.name
    trace["top_k_after"] = [str(candidate.item_id) for _, _, candidate in reranked_rows[:limit]]
    trace["changed_top_k"] = trace["top_k_before"] != trace["top_k_after"]
    return reranked_rows, trace, per_item_trace


class SearchService:
    def __init__(self, db: AsyncSession, embedder: EmbeddingService, tenant_id: str):
        if not tenant_id.strip():
            raise ValueError("tenant_id is required")
        self.db = db
        self.embedder = embedder
        self.embedding_profile = getattr(embedder, "profile", resolve_embedding_profile())
        self.tenant_id = tenant_id
        self.last_ranking_trace: dict[str, Any] | None = None

    async def _lexical_fallback_rows(
        self,
        *,
        query: str,
        embedding_plan: _EmbeddingSearchPlan,
        candidate_limit: int,
        source_type: str | None,
        item_ids: list | None,
        room_ids: list | None,
        scope_type: str | None,
        scope_key: str | None,
        scope_labels: list[str] | None,
        tags: list[str] | None,
        tags_mode: str,
        date_from: datetime | None,
        date_to: datetime | None,
        exclude_private_memory_scopes: bool,
        historical_mode: bool,
    ) -> list[Any]:
        """Return bounded lexical results when query embedding is unavailable."""
        sql = text(f"""
            WITH lexical_match_window AS MATERIALIZED (
                SELECT i.id AS item_id
                FROM items i
                WHERE i.status = 'ready'
                  AND i.deleted_at IS NULL
                  AND i.tenant_id = :tenant_id
                  AND i.search_vector @@ plainto_tsquery('english', :query)
                  AND (
                      CAST(:historical_mode AS boolean) IS TRUE
                      OR NOT EXISTS (
                          SELECT 1 FROM memory_entries current_me
                          WHERE current_me.tenant_id = i.tenant_id
                            AND current_me.item_id = i.id
                            AND (
                                current_me.superseded_by_entry_id IS NOT NULL
                                OR current_me.valid_until <= CURRENT_TIMESTAMP
                            )
                      )
                  )
                  AND (
                      CAST(:historical_mode AS boolean) IS TRUE
                      OR NOT EXISTS (
                          SELECT 1 FROM source_records current_sr
                          WHERE current_sr.tenant_id = i.tenant_id
                            AND current_sr.item_id = i.id
                            AND current_sr.status IN ('stale', 'failed', 'deleted', 'superseded')
                      )
                  )
                  AND (CAST(:source_type AS varchar) IS NULL OR i.source_type = :source_type)
                  AND (CAST(:item_ids AS uuid[]) IS NULL OR i.id = ANY(CAST(:item_ids AS uuid[])))
                  AND (
                      CAST(:room_ids AS uuid[]) IS NULL
                      OR EXISTS (
                          SELECT 1 FROM room_memberships rm
                          WHERE rm.tenant_id = :tenant_id
                            AND rm.item_id = i.id
                            AND rm.room_id = ANY(CAST(:room_ids AS uuid[]))
                      )
                  )
                  AND (
                      CAST(:scope_type AS text) IS NULL
                      OR COALESCE(
                          i.metadata->'memory_entry'->'scope'->>'type',
                          CASE WHEN CAST(:scope_type AS text) = 'tenant_shared' THEN 'tenant_shared' ELSE NULL END
                      ) = CAST(:scope_type AS text)
                  )
                  AND (
                      CAST(:scope_key AS text) IS NULL
                      OR i.metadata->'memory_entry'->'scope'->>'key' = CAST(:scope_key AS text)
                  )
                  AND (
                      CAST(:scope_labels AS text[]) IS NULL
                      OR (
                          CASE
                              WHEN COALESCE(
                                  NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'type'), ''),
                                  'tenant_shared'
                              ) = 'tenant_shared' THEN 'tenant_shared'
                              WHEN NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'key'), '') IS NOT NULL
                                  THEN BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                                       || '/'
                                       || BTRIM(i.metadata->'memory_entry'->'scope'->>'key')
                              ELSE BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                          END
                      ) = ANY(CAST(:scope_labels AS text[]))
                  )
                  AND (
                      CAST(:exclude_private_memory_scopes AS boolean) IS FALSE
                      OR i.metadata->'memory_entry' IS NULL
                      OR COALESCE(i.metadata->'memory_entry'->'scope'->>'type', 'tenant_shared') = 'tenant_shared'
                  )
                  AND (
                      CAST(:tags AS text[]) IS NULL
                      OR (CAST(:tags_mode AS text) = 'all' AND i.tags @> CAST(:tags AS text[]))
                      OR (CAST(:tags_mode AS text) = 'any' AND i.tags && CAST(:tags AS text[]))
                  )
                  AND (CAST(:date_from AS timestamptz) IS NULL OR COALESCE(i.effective_date, i.created_at) >= :date_from)
                  AND (CAST(:date_to AS timestamptz) IS NULL OR COALESCE(i.effective_date, i.created_at) <= :date_to)
                  AND EXISTS (
                      SELECT 1
                      FROM {embedding_plan.table_name} eligible_embedding
                      WHERE eligible_embedding.item_id = i.id
                        {embedding_plan.profile_filter.replace('e.', 'eligible_embedding.')}
                  )
                LIMIT :candidate_limit
            ),
            lexical_items AS MATERIALIZED (
                SELECT
                    i.id AS item_id,
                    ts_rank(i.search_vector, plainto_tsquery('english', :query)) AS text_score
                FROM lexical_match_window lexical_window
                JOIN items i ON i.id = lexical_window.item_id
                ORDER BY text_score DESC, i.id ASC
            )
            SELECT
                i.id AS item_id,
                best_chunk.chunk_text,
                best_chunk.chunk_index,
                i.title,
                i.summary,
                i.source_type,
                i.source_url,
                i.tags,
                i.created_at,
                COALESCE(i.effective_date, i.created_at) AS effective_date,
                i.effective_date_source,
                i.effective_date_quality,
                i.metadata AS item_metadata,
                me.id AS canonical_memory_entry_id,
                me.valid_until AS canonical_valid_until,
                me.superseded_by_entry_id AS canonical_superseded_by_entry_id,
                (SELECT sr.status FROM source_records sr
                 WHERE sr.tenant_id = i.tenant_id AND sr.item_id = i.id
                 ORDER BY (sr.status = 'active') ASC, sr.id ASC LIMIT 1) AS canonical_source_status,
                i.governance_owner_subject,
                i.governance_reviewer_subject,
                i.governance_verification_state AS governance_verification_state,
                i.governance_verified_at,
                i.governance_verified_by_subject,
                i.governance_verification_deadline,
                i.governance_risk_class,
                i.governance_superseded_by_item_id,
                li.text_score AS score
            FROM lexical_items li
            JOIN items i ON i.id = li.item_id
            LEFT JOIN memory_entries me
              ON me.tenant_id = i.tenant_id AND me.item_id = i.id
            JOIN LATERAL (
                SELECT e.chunk_text, e.chunk_index
                FROM {embedding_plan.table_name} e
                WHERE e.item_id = li.item_id
                  {embedding_plan.profile_filter}
                ORDER BY e.chunk_index ASC, e.chunk_text ASC
                LIMIT 1
            ) best_chunk ON TRUE
            ORDER BY score DESC, item_id ASC
            LIMIT :candidate_limit
        """)
        return (
            await self.db.execute(
                sql,
                {
                    "query": query,
                    "tenant_id": self.tenant_id,
                    "source_type": source_type,
                    "item_ids": item_ids,
                    "room_ids": room_ids,
                    "scope_type": scope_type,
                    "scope_key": scope_key,
                    "scope_labels": scope_labels,
                    "tags": tags,
                    "tags_mode": tags_mode,
                    "date_from": date_from,
                    "date_to": date_to,
                    "candidate_limit": candidate_limit,
                    "exclude_private_memory_scopes": exclude_private_memory_scopes,
                    "historical_mode": historical_mode,
                    "embedding_profile_name": embedding_plan.profile_name,
                },
            )
        ).fetchall()

    async def _verified_source_item_ids(self, claimed: Any) -> set[uuid.UUID]:
        """Keep only claimed source item ids that exist in this tenant."""
        candidate_ids = {value for value in claimed if value is not None}
        if not candidate_ids:
            return set()
        try:
            rows = await self.db.execute(
                text("SELECT id FROM items WHERE tenant_id = :tenant_id AND id = ANY(CAST(:verify_item_ids AS uuid[]))"),
                {"tenant_id": self.tenant_id, "verify_item_ids": [str(value) for value in candidate_ids]},
            )
        except Exception:  # pragma: no cover - fail closed, never fail the search
            logger.warning("source item verification failed; treating source references as unsupported", exc_info=True)
            return set()
        verified: set[uuid.UUID] = set()
        for row in rows.fetchall():
            try:
                verified.add(uuid.UUID(str(row[0])))
            except (ValueError, TypeError):
                continue
        return verified

    async def _execute_candidate_sql(self, statement, params: dict, *, stage: str):
        started = time.perf_counter()
        status = "error"
        try:
            result = await self.db.execute(statement, params)
            status = "ok"
            return result
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000, 3)
            self.last_sql_timings_ms[stage] = duration_ms
            if status != "ok":
                # SQLAlchemy exceptions can contain bound query and memory content.
                logger.warning("retrieval_sql_failed", extra={
                    "stage": stage, "duration_ms": duration_ms, "status": status,
                })

    async def _can_use_selective_rooms(self, room_ids: list, plan: _EmbeddingSearchPlan) -> bool:
        """Bound the strategy probe, including chunk fanout, without fetching content.

        The main query repeats these guards in its own snapshot before using any
        bounded member set. Growth between statements triggers a standard retry;
        a truncated set can never become a partial search result.
        """
        rows = (await self._execute_candidate_sql(text(f"""
            /* selective_room_probe */
            WITH {_selective_room_guard_ctes(plan)}
            SELECT use_selective FROM selective_guard
        """), {
            "tenant_id": self.tenant_id, "room_ids": room_ids,
            "item_probe_limit": _SELECTIVE_ROOM_MAX_ITEMS + 1,
            "chunk_probe_limit": _SELECTIVE_ROOM_MAX_CHUNKS + 1,
            "embedding_profile_name": plan.profile_name,
        }, stage="room_strategy_probe")).fetchall()
        return bool(rows[0].use_selective)

    async def vector_search(
        self,
        query: str,
        limit: int = 10,
        source_type: str | None = None,
        retrieval_lens: str | None = None,
        item_ids: list | None = None,
        room_ids: list | None = None,
        scope_type: str | None = None,
        scope_key: str | None = None,
        # Batched multi-scope filter, given as retrieved_scope_label values
        # ("<type>/<key>", or bare "tenant_shared"). One query over many scopes
        # replaces one query per scope, which is what makes cross-scope reach
        # affordable, and the label on each row is how the caller splits the
        # results back apart. None keeps the single-scope scope_type/scope_key
        # behaviour untouched.
        scope_labels: list[str] | None = None,
        # Caps how many semantic candidates a single scope_label can contribute
        # before the flat candidate limit is applied, so a batched multi-scope
        # search cannot let one scope with many close matches starve the others
        # of a candidate slot. None preserves the prior flat-LIMIT behaviour
        # (no per-scope partitioning) for every other caller.
        per_scope_candidate_cap: int | None = None,
        tags: list[str] | None = None,
        tags_mode: str = "any",
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        min_score: float | None = None,
        query_vector: list[float] | None = None,
        query_embedding_error: EmbeddingRequestError | None = None,
        exclude_private_memory_scopes: bool = False,
        candidate_limit: int | None = None,
        include_neighbor_chunks: bool = False,
        neighbor_chunk_window: int = 1,
        context_budget_chars: int | None = None,
        include_derived_artifacts: bool = False,
        corpus_class: Literal["all", "raw_capture", "curated_memory_entry"] = "all",
        _allow_selective_rooms: bool = True,
    ) -> list[SearchResult]:
        self.last_sql_timings_ms: dict[str, float] = {}
        self.last_candidate_strategy = "standard"
        if tags:
            # Aliases and merged terms resolve to canonical keys before the SQL
            # filter sees them, so a filter for an old term still reaches the
            # items tagged with its merge target.
            tags = await resolve_tag_filters(
                self.db, self.tenant_id, tags, tags_mode=tags_mode
            )
        lens_profile = resolve_retrieval_lens(retrieval_lens)
        derived_artifacts_requested = include_derived_artifacts or _tags_request_derived_artifacts(tags)
        query_intent = _apply_derived_artifact_policy(
            classify_query_intent(query),
            include_derived_artifacts=derived_artifacts_requested,
        )
        historical_mode = query_intent.currentness_mode == "historical"
        effective_candidate_limit = _candidate_fetch_limit(limit, candidate_limit)
        embedding_plan = _embedding_search_plan(self.embedding_profile)
        embedding_error = query_embedding_error
        if embedding_error is not None and not embedding_error.retryable:
            raise embedding_error
        if embedding_error is not None:
            query_vec = None
        else:
            try:
                query_vec = query_vector or await self.embedder.embed_single(query)
            except EmbeddingRequestError as exc:
                if not exc.retryable:
                    raise
                embedding_error = exc
                query_vec = None

        vec_str = "[" + ",".join(str(v) for v in query_vec) + "]" if query_vec is not None else None

        canonical_terms: frozenset[str] = frozenset()
        try:
            # A nested transaction keeps a failed catalog read from aborting
            # the search transaction under a restricted role.
            async with self.db.begin_nested():
                canonical_terms = frozenset(
                    (
                        await self.db.execute(
                            text(
                                "SELECT term_key FROM tag_terms"
                                " WHERE tenant_id = :tenant_id AND kind = 'tag' AND status = 'active'"
                            ),
                            {"tenant_id": self.tenant_id},
                        )
                    ).scalars()
                )
        except Exception:
            # The scoring bonus is a ranking improvement, never a precondition.
            # A catalog that cannot be read leaves the score exactly as it was.
            canonical_terms = frozenset()

        # Generate semantic and lexical candidates independently before applying the
        # existing weighted rerank. The old query ranked the complete eligible corpus,
        # which made candidate_limit an output cap rather than a work bound and kept
        # PostgreSQL from using the HNSW/GIN indexes as candidate generators.
        # Use CAST() instead of :: to avoid conflict with SQLAlchemy :param syntax.
        #
        # semantic_candidates_where is shared by both the flat and the per-scope
        # ranked variant below, so the candidate-generation filters can never
        # drift between them.
        item_eligibility = """
                i.status = 'ready'
                  AND i.deleted_at IS NULL
                  AND i.tenant_id = :tenant_id
                  AND (
                      CAST(:historical_mode AS boolean) IS TRUE
                      OR NOT EXISTS (
                          SELECT 1 FROM memory_entries current_me
                          WHERE current_me.tenant_id = i.tenant_id
                            AND current_me.item_id = i.id
                            AND (
                                current_me.superseded_by_entry_id IS NOT NULL
                                OR current_me.valid_until <= CURRENT_TIMESTAMP
                            )
                      )
                  )
                  AND (
                      CAST(:historical_mode AS boolean) IS TRUE
                      OR NOT EXISTS (
                          SELECT 1 FROM source_records current_sr
                          WHERE current_sr.tenant_id = i.tenant_id
                            AND current_sr.item_id = i.id
                            AND current_sr.status IN ('stale', 'failed', 'deleted', 'superseded')
                      )
                  )
                  AND (CAST(:source_type AS varchar) IS NULL OR i.source_type = :source_type)
                  AND (CAST(:item_ids AS uuid[]) IS NULL OR i.id = ANY(CAST(:item_ids AS uuid[])))
                  AND (
                      CAST(:room_ids AS uuid[]) IS NULL
                      OR EXISTS (
                          SELECT 1
                          FROM room_memberships rm
                          WHERE rm.tenant_id = :tenant_id
                            AND rm.item_id = i.id
                            AND rm.room_id = ANY(CAST(:room_ids AS uuid[]))
                      )
                  )
                  AND (
                      CAST(:scope_type AS text) IS NULL
                      OR COALESCE(
                          i.metadata->'memory_entry'->'scope'->>'type',
                          CASE
                              WHEN CAST(:scope_type AS text) = 'tenant_shared' THEN 'tenant_shared'
                              ELSE NULL
                          END
                      ) = CAST(:scope_type AS text)
                  )
                  AND (
                      CAST(:scope_key AS text) IS NULL
                      OR i.metadata->'memory_entry'->'scope'->>'key' = CAST(:scope_key AS text)
                  )
                  AND (
                      CAST(:scope_labels AS text[]) IS NULL
                      OR (
                          CASE
                              WHEN COALESCE(
                                  NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'type'), ''),
                                  'tenant_shared'
                              ) = 'tenant_shared' THEN 'tenant_shared'
                              WHEN NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'key'), '') IS NOT NULL
                                  THEN BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                                       || '/'
                                       || BTRIM(i.metadata->'memory_entry'->'scope'->>'key')
                              ELSE BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                          END
                      ) = ANY(CAST(:scope_labels AS text[]))
                  )
                  AND (
                      CAST(:exclude_private_memory_scopes AS boolean) IS FALSE
                      OR i.metadata->'memory_entry' IS NULL
                      OR COALESCE(
                          i.metadata->'memory_entry'->'scope'->>'type',
                          'tenant_shared'
                      ) = 'tenant_shared'
                  )
                  AND (
                      CAST(:tags AS text[]) IS NULL
                      OR (CAST(:tags_mode AS text) = 'all' AND i.tags @> CAST(:tags AS text[]))
                      OR (CAST(:tags_mode AS text) = 'any' AND i.tags && CAST(:tags AS text[]))
                  )
                  AND (CAST(:date_from AS timestamptz) IS NULL OR COALESCE(i.effective_date, i.created_at) >= :date_from)
                  AND (CAST(:date_to   AS timestamptz) IS NULL OR COALESCE(i.effective_date, i.created_at) <= :date_to)
        """
        semantic_candidates_where = f"WHERE {item_eligibility} {embedding_plan.profile_filter}"
        selective_rooms = False
        if (
            settings.retrieval_selective_room_search_enabled and _allow_selective_rooms
            and room_ids and len(room_ids) <= _SELECTIVE_ROOM_MAX_ROOMS
            and per_scope_candidate_cap is None and embedding_error is None
        ):
            selective_rooms = await self._can_use_selective_rooms(room_ids, embedding_plan)
        lexical_item_source = "items i"
        lexical_exists_barrier = ""
        if selective_rooms:
            self.last_candidate_strategy = "selective_room"
            # Start with room membership instead of sorting every embedding before
            # selective filters. OFFSET 0 keeps each point lookup correlated.
            semantic_candidates_cte = f"""
            WITH {_selective_room_guard_ctes(embedding_plan)}, eligible_items AS MATERIALIZED (
                SELECT scoped.id FROM eligible_room_items member
                JOIN LATERAL (
                    SELECT i.id FROM items i
                    WHERE i.id = member.item_id AND ({item_eligibility})
                    OFFSET 0
                ) scoped ON true
                WHERE (SELECT use_selective FROM selective_guard)
            ), semantic_candidates AS MATERIALIZED (
                SELECT e.item_id, e.chunk_text, e.chunk_index, e.distance
                FROM eligible_items eligible
                JOIN LATERAL (
                    SELECT e.item_id, e.chunk_text, e.chunk_index,
                        e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) AS distance
                    FROM {embedding_plan.table_name} e
                    WHERE e.tenant_id = :tenant_id AND e.item_id = eligible.id
                    {embedding_plan.profile_filter}
                    OFFSET 0
                ) e ON true
                ORDER BY e.distance ASC
                LIMIT :semantic_candidate_limit
            ),
            """
            lexical_item_source = "eligible_items eligible JOIN items i ON i.id = eligible.id"
            # Prevent EXISTS from becoming a full embedding-ID aggregation before
            # the much smaller keyword/room eligibility set is considered.
            lexical_exists_barrier = "OFFSET 0"
        elif per_scope_candidate_cap is None:
            # No cap requested: keep the exact prior flat-LIMIT behaviour, with
            # no partitioning overhead, for every caller that doesn't ask for it.
            semantic_candidates_cte = f"""
            WITH semantic_candidates AS MATERIALIZED (
                SELECT
                    e.item_id,
                    e.chunk_text,
                    e.chunk_index,
                    e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) AS distance
                FROM {embedding_plan.table_name} e
                JOIN items i ON e.item_id = i.id
                {semantic_candidates_where}
                ORDER BY
                    e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) ASC
                LIMIT :semantic_candidate_limit
            ),
            """
        else:
            # A cap is requested: rank candidates within each scope_label before
            # the flat limit applies, so a scope with many close matches cannot
            # use up every slot and starve scopes with fewer, lower-scoring hits.
            #
            # Eligibility is resolved once per item, before the embedding join,
            # and chunk_text is hydrated only for the capped rows. Filtering the
            # embedding table directly repeated every item predicate once per
            # embedding (measured: 153786 item lookups, 17.8s on live data).
            semantic_candidates_cte = f"""
            WITH eligible_scoped_items AS MATERIALIZED (
                SELECT
                    i.id,
                    (
                        CASE
                            WHEN COALESCE(
                                NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'type'), ''),
                                'tenant_shared'
                            ) = 'tenant_shared' THEN 'tenant_shared'
                            WHEN NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'key'), '') IS NOT NULL
                                THEN BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                                     || '/'
                                     || BTRIM(i.metadata->'memory_entry'->'scope'->>'key')
                            ELSE BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                        END
                    ) AS scope_label_partition
                FROM items i
                WHERE {item_eligibility}
            ),
            semantic_ranked AS MATERIALIZED (
                SELECT
                    e.id AS embedding_id,
                    e.item_id,
                    e.chunk_index,
                    e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) AS distance,
                    eligible.scope_label_partition
                FROM eligible_scoped_items eligible
                JOIN {embedding_plan.table_name} e ON e.item_id = eligible.id
                WHERE TRUE {embedding_plan.profile_filter}
            ),
            semantic_candidates AS MATERIALIZED (
                SELECT
                    capped.item_id,
                    hydrate.chunk_text,
                    capped.chunk_index,
                    capped.distance
                FROM (
                    SELECT embedding_id, item_id, chunk_index, distance
                    FROM (
                        SELECT
                            embedding_id, item_id, chunk_index, distance,
                            ROW_NUMBER() OVER (
                                PARTITION BY scope_label_partition
                                ORDER BY distance ASC
                            ) AS rn
                        FROM semantic_ranked
                    ) ranked_by_scope
                    WHERE rn <= :per_scope_candidate_cap
                    ORDER BY ranked_by_scope.distance ASC
                    LIMIT :semantic_candidate_limit
                ) capped
                JOIN {embedding_plan.table_name} hydrate
                  ON hydrate.id = capped.embedding_id
                ORDER BY capped.distance ASC
            ),
            """
        guarded_result_prefix = ", guarded_results AS (" if selective_rooms else ""
        guarded_result_suffix = """
            )
            SELECT guard.use_selective AS selective_guard_passed, result.*
            FROM selective_guard guard LEFT JOIN guarded_results result ON guard.use_selective
            ORDER BY result.score DESC, result.item_id ASC
        """ if selective_rooms else ""
        sql = text(f"""
            {semantic_candidates_cte}
            lexical_match_window AS MATERIALIZED (
                SELECT i.id AS item_id
                FROM {lexical_item_source}
                WHERE {item_eligibility}
                  AND i.search_vector @@ plainto_tsquery('english', :query)
                  AND EXISTS (
                      SELECT 1
                      FROM {embedding_plan.table_name} eligible_embedding
                      WHERE eligible_embedding.item_id = i.id
                        {embedding_plan.profile_filter.replace('e.', 'eligible_embedding.')}
                        {lexical_exists_barrier}
                  )
                LIMIT :lexical_candidate_limit
            ),
            lexical_items AS MATERIALIZED (
                SELECT
                    i.id AS item_id,
                    ts_rank(i.search_vector, plainto_tsquery('english', :query)) AS text_score
                FROM lexical_match_window lexical_window
                JOIN items i ON i.id = lexical_window.item_id
                ORDER BY text_score DESC, i.id ASC
            ),
            lexical_candidates AS MATERIALIZED (
                SELECT
                    li.item_id,
                    best_chunk.chunk_text,
                    best_chunk.chunk_index,
                    best_chunk.distance
                FROM lexical_items li
                JOIN LATERAL (
                    SELECT
                        e.chunk_text,
                        e.chunk_index,
                        e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) AS distance
                    FROM {embedding_plan.table_name} e
                    WHERE e.item_id = li.item_id
                      {embedding_plan.profile_filter}
                    ORDER BY
                        e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) ASC
                    LIMIT 1
                ) best_chunk ON TRUE
            ),
            candidate_chunks AS MATERIALIZED (
                SELECT item_id, chunk_text, chunk_index FROM semantic_candidates
                UNION
                SELECT item_id, chunk_text, chunk_index FROM lexical_candidates
            ),
            scored AS (
                SELECT
                    e.item_id,
                    e.chunk_text,
                    e.chunk_index,
                    1 - (e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions}))) AS vec_score,
                    COALESCE(ts_rank(i.search_vector, plainto_tsquery('english', :query)), 0) AS text_score,
                    i.title,
                    i.summary,
                    i.source_type,
                    i.source_url,
                    i.tags,
                    i.created_at,
                    COALESCE(i.effective_date, i.created_at) AS effective_date,
                    i.effective_date_source,
                    i.effective_date_quality,
                    i.metadata AS item_metadata,
                    me.id AS canonical_memory_entry_id,
                    me.valid_until AS canonical_valid_until,
                    me.superseded_by_entry_id AS canonical_superseded_by_entry_id,
                    (SELECT sr.status FROM source_records sr
                     WHERE sr.tenant_id = i.tenant_id AND sr.item_id = i.id
                     ORDER BY (sr.status = 'active') ASC, sr.id ASC LIMIT 1) AS canonical_source_status,
                    i.governance_owner_subject,
                    i.governance_reviewer_subject,
                    i.governance_verification_state AS governance_verification_state,
                    i.governance_verified_at,
                    i.governance_verified_by_subject,
                    i.governance_verification_deadline,
                    i.governance_risk_class,
                    i.governance_superseded_by_item_id
                FROM candidate_chunks candidate
                JOIN {embedding_plan.table_name} e
                  ON e.item_id = candidate.item_id
                 AND e.chunk_index = candidate.chunk_index
                 AND e.chunk_text = candidate.chunk_text
                 {embedding_plan.profile_filter}
                JOIN items i ON i.id = e.item_id
                LEFT JOIN memory_entries me
                  ON me.tenant_id = i.tenant_id AND me.item_id = i.id
            ),
            ranked AS (
                SELECT
                    scored.*,
                    ROW_NUMBER() OVER (
                        PARTITION BY item_id
                        ORDER BY (:vw * vec_score + :tw * text_score) DESC, chunk_index ASC
                    ) AS rn
                FROM scored
            )
            {guarded_result_prefix}
            SELECT
                item_id, chunk_text, chunk_index,
                title, summary, source_type, source_url, tags, created_at,
                effective_date, effective_date_source, effective_date_quality, item_metadata,
                canonical_memory_entry_id, canonical_valid_until,
                canonical_superseded_by_entry_id, canonical_source_status,
                governance_owner_subject, governance_reviewer_subject,
                governance_verification_state, governance_verified_at,
                governance_verified_by_subject, governance_verification_deadline,
                governance_risk_class, governance_superseded_by_item_id,
                (:vw * vec_score + :tw * text_score) AS score
            FROM ranked
            WHERE rn = 1
            ORDER BY score DESC, item_id ASC
            LIMIT :candidate_limit
            {guarded_result_suffix}
        """)

        if embedding_error is not None:
            rows = await self._lexical_fallback_rows(
                query=query,
                embedding_plan=embedding_plan,
                candidate_limit=effective_candidate_limit,
                source_type=source_type,
                item_ids=item_ids,
                room_ids=room_ids,
                scope_type=scope_type,
                scope_key=scope_key,
                scope_labels=scope_labels,
                tags=tags,
                tags_mode=tags_mode,
                date_from=date_from,
                date_to=date_to,
                exclude_private_memory_scopes=exclude_private_memory_scopes,
                historical_mode=historical_mode,
            )
        else:
            rows = (
                await self._execute_candidate_sql(
                sql,
                {
                    "vec": vec_str,
                    "query": query,
                    "vw": _VECTOR_WEIGHT,
                    "tw": _TEXT_WEIGHT,
                    "tenant_id": self.tenant_id,
                    "source_type": source_type,
                    "item_ids": item_ids,
                    "room_ids": room_ids,
                    "scope_type": scope_type,
                    "scope_key": scope_key,
                    "scope_labels": scope_labels,
                    "tags": tags,
                    "tags_mode": tags_mode,
                    "date_from": date_from,
                    "date_to": date_to,
                    "candidate_limit": effective_candidate_limit,
                    "semantic_candidate_limit": effective_candidate_limit,
                    "lexical_candidate_limit": effective_candidate_limit,
                    "per_scope_candidate_cap": per_scope_candidate_cap,
                    "exclude_private_memory_scopes": exclude_private_memory_scopes,
                    "historical_mode": historical_mode,
                    "embedding_profile_name": embedding_plan.profile_name,
                    "item_probe_limit": _SELECTIVE_ROOM_MAX_ITEMS + 1,
                    "chunk_probe_limit": _SELECTIVE_ROOM_MAX_CHUNKS + 1,
                    },
                    stage="hybrid_query",
                )
            ).fetchall()

        if selective_rooms:
            if rows and not rows[0].selective_guard_passed:
                previous_timings = dict(self.last_sql_timings_ms)
                try:
                    # Preserve the full request and reuse the embedding. This retry
                    # is standard-only, so concurrent writers cannot cause a loop.
                    return await self.vector_search(
                        query=query, limit=limit, source_type=source_type,
                        retrieval_lens=retrieval_lens, item_ids=item_ids, room_ids=room_ids,
                        scope_type=scope_type, scope_key=scope_key, scope_labels=scope_labels,
                        per_scope_candidate_cap=per_scope_candidate_cap,
                        tags=tags, tags_mode=tags_mode, date_from=date_from, date_to=date_to,
                        min_score=min_score, query_vector=query_vec,
                        query_embedding_error=embedding_error,
                        exclude_private_memory_scopes=exclude_private_memory_scopes,
                        candidate_limit=candidate_limit, include_neighbor_chunks=include_neighbor_chunks,
                        neighbor_chunk_window=neighbor_chunk_window, context_budget_chars=context_budget_chars,
                        include_derived_artifacts=include_derived_artifacts, corpus_class=corpus_class,
                        _allow_selective_rooms=False,
                    )
                finally:
                    for stage, duration in previous_timings.items():
                        self.last_sql_timings_ms[stage] = self.last_sql_timings_ms.get(stage, 0.0) + duration
                    if self.last_ranking_trace is not None:
                        self.last_ranking_trace["sql_timings_ms"] = dict(self.last_sql_timings_ms)
                        self.last_ranking_trace["selective_room_retry"] = True
            rows = [row for row in rows if row.item_id is not None]

        candidates = [
            _SearchCandidate(
                item_id=r.item_id,
                title=r.title,
                summary=r.summary,
                source_type=r.source_type,
                source_url=r.source_url,
                tags=r.tags or [],
                created_at=r.created_at,
                effective_date=getattr(r, "effective_date", None),
                effective_date_source=getattr(r, "effective_date_source", None),
                effective_date_quality=getattr(r, "effective_date_quality", None),
                chunk_text=r.chunk_text,
                chunk_index=r.chunk_index,
                score=float(r.score),
                item_metadata=_with_canonical_currentness(r),
                canonical_memory_entry_id=getattr(r, "canonical_memory_entry_id", None),
                governance_owner_subject=getattr(r, "governance_owner_subject", None),
                governance_reviewer_subject=getattr(r, "governance_reviewer_subject", None),
                governance_verification_state=getattr(r, "governance_verification_state", None),
                governance_verified_at=getattr(r, "governance_verified_at", None),
                governance_verified_by_subject=getattr(r, "governance_verified_by_subject", None),
                governance_verification_deadline=getattr(r, "governance_verification_deadline", None),
                governance_risk_class=getattr(r, "governance_risk_class", None),
                governance_superseded_by_item_id=getattr(r, "governance_superseded_by_item_id", None),
            )
            for r in rows
        ]
        candidates = _filter_candidates_by_corpus(candidates, corpus_class)
        relationship_graph_scores: dict[Any, float] = {}
        relationship_graph_candidate_count = 0
        relationship_graph_expansion_enabled = (
            (bool(settings.retrieval_relationship_expansion_enabled) or lens_profile.graph_expansion_enabled)
            and embedding_error is None
            and query_intent.allow_graph_expansion
            and item_ids is None
            and bool(candidates)
        )
        if relationship_graph_expansion_enabled:
            graph_candidates, relationship_graph_scores = await self._relationship_graph_candidates(
                query=query,
                vec_str=vec_str,
                embedding_plan=embedding_plan,
                seed_candidates=candidates,
                source_type=source_type,
                room_ids=room_ids,
                scope_type=scope_type,
                scope_key=scope_key,
                scope_labels=scope_labels,
                tags=tags,
                tags_mode=tags_mode,
                date_from=date_from,
                date_to=date_to,
                exclude_private_memory_scopes=exclude_private_memory_scopes,
                historical_mode=historical_mode,
            )
            graph_candidates = _filter_candidates_by_corpus(
                graph_candidates, corpus_class
            )
            allowed_graph_item_ids = {
                candidate.item_id for candidate in graph_candidates
            }
            relationship_graph_scores = {
                item_id: score
                for item_id, score in relationship_graph_scores.items()
                if item_id in allowed_graph_item_ids
            }
            relationship_graph_candidate_count = len(graph_candidates)
            existing_item_ids = {candidate.item_id for candidate in candidates}
            candidates.extend(
                candidate
                for candidate in graph_candidates
                if candidate.item_id not in existing_item_ids
            )
        retrieval_hint_ranking_enabled = (
            bool(settings.retrieval_hint_ranking_enabled)
            and query_intent.allow_salience
        )
        hint_scores: dict[Any, float] = {}
        if retrieval_hint_ranking_enabled:
            hint_scores = await score_retrieval_hints_for_items(
                self.db,
                tenant_id=self.tenant_id,
                query=query,
                candidate_item_ids=[candidate.item_id for candidate in candidates],
                room_ids=room_ids,
                limit=effective_candidate_limit,
            )
        source_ranking_enabled = (
            bool(settings.retrieval_source_ranking_enabled)
            and query_intent.allow_strict_source_boosts
        )
        scored_candidates = [
            (
                *_score_candidate(
                    candidate,
                    query,
                    intent=query_intent,
                    source_ranking_enabled=source_ranking_enabled,
                    relationship_graph_score=relationship_graph_scores.get(candidate.item_id),
                    relationship_graph_weight=lens_profile.graph_signal_weight,
                    retrieval_hint_score=hint_scores.get(candidate.item_id),
                    canonical_terms=canonical_terms,
                ),
                candidate,
            )
            for candidate in candidates
        ]
        reranked = sorted(
            scored_candidates,
            key=lambda pair: pair[0],
            reverse=True,
        )
        reranked, second_stage_trace, second_stage_item_trace = await _apply_second_stage_reranker(
            query=query,
            limit=limit,
            effective_candidate_limit=effective_candidate_limit,
            scored_candidates=reranked,
        )
        excluded_currentness_counts: dict[str, int] = {}
        excluded_governance_counts: dict[str, int] = {}
        requested_identifiers = _requested_identifiers(query)
        if requested_identifiers:
            reranked = [
                row for row in reranked
                if _candidate_matches_or_is_identifier_neutral(row[2], requested_identifiers)
            ]
        if query_intent.currentness_mode != "historical":
            eligible_reranked = []
            for row in reranked:
                state = _candidate_currentness(row[2])["state"]
                if state in {"expired", "superseded"}:
                    excluded_currentness_counts[state] = excluded_currentness_counts.get(state, 0) + 1
                    continue
                # Recommendation 1: items explicitly superseded via the
                # governance column are treated as no-longer-current-truth and
                # are excluded from current-mode results. Expired items stay
                # visible (ranked down via the governance_expired_high_risk
                # penalty) so the wire still carries the explicit warning
                # rather than silently dropping them.
                governance_state = _candidate_governance_currentness(row[2])["state"]
                if governance_state == "superseded":
                    excluded_governance_counts[governance_state] = (
                        excluded_governance_counts.get(governance_state, 0) + 1
                    )
                    continue
                eligible_reranked.append(row)
            reranked = eligible_reranked

        results: list[SearchResult] = []
        ranking_trace_rows: list[dict[str, Any]] = []
        # A stored source reference only counts as support once the referenced
        # item is confirmed to exist in this tenant. Writers control the claim;
        # they do not control the row.
        verified_source_item_ids = await self._verified_source_item_ids(
            _conversation_fact_source_item_id(candidate.item_metadata)
            for _, _, candidate in reranked
        )
        for adjusted_score, adjustments, candidate in reranked:
            reranker_item_trace = second_stage_item_trace.get(candidate.item_id)
            retrieved_scope_type, retrieved_scope_key, retrieved_scope_label = (
                _retrieved_scope_from_metadata(candidate.item_metadata)
            )
            source_item_id = _conversation_fact_source_item_id(candidate.item_metadata)
            if source_item_id is not None and source_item_id not in verified_source_item_ids:
                source_item_id = None
            source_span = (
                _conversation_fact_source_span(candidate.item_metadata)
                if source_item_id is not None
                else None
            )
            artifact_provenance_type, artifact_provenance_label = _artifact_provenance(candidate)
            derived_artifact_keys = list(_derived_artifact_keys(candidate))
            source_project = source_project_from_memory_metadata(candidate.item_metadata)
            artifact_citation = build_artifact_citation(
                candidate.item_metadata,
                source_url=candidate.source_url,
                original_artifact_url=f"/api/v1/items/{candidate.item_id}/artifact",
            )
            retrieval_provenance = build_retrieval_provenance(
                candidate.item_metadata,
                item_id=candidate.item_id,
                source_type=candidate.source_type,
                source_url=candidate.source_url,
                source_item_id=source_item_id,
                source_span=source_span,
                artifact_citation=artifact_citation,
            )
            trust_metadata = classify_retrieval_trust(
                source_type=candidate.source_type,
                source_url=candidate.source_url,
                artifact_provenance_type=artifact_provenance_type,
                derived_artifact_keys=derived_artifact_keys,
                retrieval_provenance=retrieval_provenance,
                source_item_id=source_item_id,
                source_span=source_span,
                retrieved_scope_label=retrieved_scope_label,
                effective_date_source=candidate.effective_date_source,
                effective_date_quality=candidate.effective_date_quality,
                source_support_level=_source_support_level(candidate),
            )
            currentness = _candidate_currentness(candidate)
            governance_currentness = _candidate_governance_currentness(candidate)
            governance_currentness_state: GovernanceCurrentnessState = governance_currentness["state"]  # type: ignore[assignment]
            # Build the nested GovernanceSurface only when at least one
            # governance column is populated. ``exclude_if`` on the schema
            # then drops the field for rows the corpus has not triaged yet,
            # which keeps the legacy wire contract bit-identical.
            governance_surface: GovernanceSurface | None = None
            if any(
                value is not None
                for value in (
                    candidate.governance_owner_subject,
                    candidate.governance_reviewer_subject,
                    candidate.governance_verification_state,
                    candidate.governance_verified_at,
                    candidate.governance_verification_deadline,
                    candidate.governance_risk_class,
                    candidate.governance_superseded_by_item_id,
                )
            ):
                governance_surface = GovernanceSurface(
                    owner_subject=candidate.governance_owner_subject,
                    reviewer_subject=candidate.governance_reviewer_subject,
                    verification_state=candidate.governance_verification_state,
                    verified_at=candidate.governance_verified_at,
                    verification_deadline=candidate.governance_verification_deadline,
                    risk_class=candidate.governance_risk_class,
                    governance_currentness_state=governance_currentness_state,
                )
            ranking_trace_rows.append(
                {
                    "item_id": str(candidate.item_id),
                    "source_type": candidate.source_type,
                    "source_project": source_project,
                    "artifact_provenance_type": artifact_provenance_type,
                    "artifact_provenance_label": artifact_provenance_label,
                    "derived_artifact_keys": derived_artifact_keys,
                    "retrieved_scope_type": retrieved_scope_type,
                    "retrieved_scope_key": retrieved_scope_key,
                    "retrieved_scope_label": retrieved_scope_label,
                    "source_item_id": str(source_item_id) if source_item_id else None,
                    "source_span": source_span,
                    "trust_class": trust_metadata.trust_class,
                    "source_support_state": trust_metadata.source_support_state,
                    "freshness": trust_metadata.freshness,
                    "derived_raw_classification": trust_metadata.derived_raw_classification,
                    "reuse_metrics": {
                        "returned_to_client": True,
                        "answer_reuse_tracked": False,
                        "session_context_reuse_tracked": bool(include_neighbor_chunks),
                        "operator_promotion_tracked": artifact_provenance_type in {
                            "canonical_memory",
                            "legacy_memory_artifact",
                        },
                    },
                    "candidate_modality": retrieval_provenance.modality if retrieval_provenance else None,
                    "candidate_source": retrieval_provenance.candidate_source if retrieval_provenance else None,
                    "support_level": retrieval_provenance.support_level if retrieval_provenance else None,
                    "candidate_provenance": (
                        retrieval_provenance.model_dump(mode="json", exclude_none=True)
                        if retrieval_provenance
                        else None
                    ),
                    "base_score": round(candidate.score, 6),
                    "effective_date_source": candidate.effective_date_source,
                    "effective_date_quality": candidate.effective_date_quality,
                    "currentness": currentness["state"],
                    "last_verified_at": (
                        currentness["last_verified_at"].isoformat()
                        if currentness["last_verified_at"] else None
                    ),
                    "valid_until": (
                        currentness["valid_until"].isoformat() if currentness["valid_until"] else None
                    ),
                    "superseded_by_entry_id": currentness["superseded_by_entry_id"],
                    "governance_owner_subject": candidate.governance_owner_subject,
                    "governance_reviewer_subject": candidate.governance_reviewer_subject,
                    "governance_verification_state": candidate.governance_verification_state,
                    "governance_verified_at": (
                        candidate.governance_verified_at.isoformat()
                        if candidate.governance_verified_at else None
                    ),
                    "governance_verification_deadline": (
                        candidate.governance_verification_deadline.isoformat()
                        if candidate.governance_verification_deadline else None
                    ),
                    "governance_risk_class": candidate.governance_risk_class,
                    "governance_currentness_state": governance_currentness_state,
                    "governance_expired_high_risk": (
                        "governance_expired_high_risk" in adjustments
                    ),
                    "governance_superseded": (
                        "governance_superseded" in adjustments
                        or bool(candidate.governance_superseded_by_item_id)
                    ),
                    "adjustments": {
                        name: round(value, 6)
                        for name, value in adjustments.items()
                        if value
                    },
                    "source_ranking_contributors": sorted(
                        name
                        for name in adjustments
                        if name
                        in {
                            "authority_url",
                            "authority_metadata",
                            "operational_tags",
                            "low_signal_source",
                            "low_signal_tags",
                            "nist_source_role_match",
                            "nist_source_role_decoy",
                        }
                    ),
                    "source_publication_id": _candidate_nist_publication_id(candidate),
                    "source_role": _candidate_nist_source_role(candidate),
                    "query_source_role": _query_nist_source_role(query),
                    "retrieval_hint_score": (
                        round(hint_scores[candidate.item_id], 6)
                        if candidate.item_id in hint_scores
                        else None
                    ),
                    "relationship_graph_score": (
                        round(relationship_graph_scores[candidate.item_id], 6)
                        if candidate.item_id in relationship_graph_scores
                        else None
                    ),
                    "reranker_score": (
                        reranker_item_trace["score"] if reranker_item_trace else None
                    ),
                    "reranker_bonus": (
                        reranker_item_trace["bonus"] if reranker_item_trace else None
                    ),
                    "reranker_provider": (
                        reranker_item_trace["provider"] if reranker_item_trace else None
                    ),
                    "reranker_reason": (
                        reranker_item_trace["reason"] if reranker_item_trace else None
                    ),
                    "adjusted_score": round(adjusted_score, 6),
                }
            )
            if min_score is not None and adjusted_score < min_score:
                continue
            system_tags, semantic_tags = split_system_provenance_tags(candidate.tags)
            results.append(
                SearchResult(
                    item_id=candidate.item_id,
                    title=candidate.title,
                    summary=candidate.summary,
                    source_type=candidate.source_type,
                    corpus_class=(
                        "curated_memory_entry"
                        if candidate.canonical_memory_entry_id is not None
                        else "raw_capture"
                    ),
                    source_url=candidate.source_url,
                    tags=candidate.tags,
                    system_tags=system_tags,
                    semantic_tags=semantic_tags,
                    source_project=source_project,
                    retrieved_scope_type=retrieved_scope_type,
                    retrieved_scope_key=retrieved_scope_key,
                    retrieved_scope_label=retrieved_scope_label,
                    source_item_id=source_item_id,
                    source_span=source_span,
                    created_at=candidate.created_at,
                    **source_date_evidence(candidate.item_metadata),
                    chunk_text=candidate.chunk_text,
                    chunk_index=candidate.chunk_index,
                    score=float(adjusted_score),
                    artifact_citation=artifact_citation,
                    retrieval_provenance=retrieval_provenance,
                    trust_class=trust_metadata.trust_class,
                    source_support_state=trust_metadata.source_support_state,
                    freshness=trust_metadata.freshness,
                    derived_raw_classification=trust_metadata.derived_raw_classification,
                    currentness=currentness["state"],
                    last_verified_at=currentness["last_verified_at"],
                    valid_until=currentness["valid_until"],
                    superseded_by_entry_id=currentness["superseded_by_entry_id"],
                    governance=governance_surface,
                    governance_owner_subject=candidate.governance_owner_subject,
                    governance_reviewer_subject=candidate.governance_reviewer_subject,
                    governance_verification_state=candidate.governance_verification_state,
                    governance_verified_at=candidate.governance_verified_at,
                    governance_verification_deadline=candidate.governance_verification_deadline,
                    governance_risk_class=candidate.governance_risk_class,
                    governance_superseded_by_item_id=(
                        str(candidate.governance_superseded_by_item_id)
                        if candidate.governance_superseded_by_item_id is not None
                        else None
                    ),
                    governance_currentness_state=governance_currentness_state,
                )
            )
            if len(results) >= limit:
                break

        context_budget_truncated = False
        if include_neighbor_chunks:
            context_budget_truncated = await self._hydrate_neighbor_chunks(
                results,
                neighbor_chunk_window=neighbor_chunk_window,
                context_budget_chars=context_budget_chars,
            )

        hint_report = None
        if settings.retrieval_hint_report_enabled:
            hint_report = await report_retrieval_hint_candidates(
                self.db,
                tenant_id=self.tenant_id,
                query=query,
                current_results=results,
                room_ids=room_ids,
                limit=max(settings.retrieval_hint_report_limit, 1),
            )

        self.last_ranking_trace = {
            "candidate_strategy": "selective_room" if selective_rooms else "standard",
            "sql_timings_ms": dict(self.last_sql_timings_ms),
            "ranking_features_version": 2,
            "retrieval_mode": "lexical_degraded" if embedding_error is not None else "hybrid",
            "dependency_degradation": (
                {
                    "dependency": "embedding_provider",
                    "failure_kind": embedding_error.failure_kind,
                    "retryable": embedding_error.retryable,
                }
                if embedding_error is not None
                else None
            ),
            "query_intent": query_intent.name,
            "currentness_mode": query_intent.currentness_mode,
            "excluded_currentness_counts": excluded_currentness_counts,
            "excluded_governance_counts": excluded_governance_counts,
            "governance_state_counts": _trace_counts(ranking_trace_rows, "governance_currentness_state"),
            "retrieval_lens": lens_profile.name,
            "retrieval_lens_profile": lens_profile.as_trace(),
            "source_ranking_enabled": source_ranking_enabled,
            "retrieval_hint_ranking_enabled": retrieval_hint_ranking_enabled,
            "relationship_graph_expansion_enabled": relationship_graph_expansion_enabled,
            "retrieval_hint_report": hint_report,
            "query_allows_derived_artifacts": query_intent.allow_derived_artifacts,
            "ranking_feature_flags": {
                "recency": query_intent.allow_recency,
                "salience": query_intent.allow_salience,
                "derived_artifacts": query_intent.allow_derived_artifacts,
                "derived_artifacts_explicit": derived_artifacts_requested,
                "graph_expansion": relationship_graph_expansion_enabled,
                "strict_source_boosts": source_ranking_enabled,
                "retrieval_hints": retrieval_hint_ranking_enabled,
                "second_stage_reranker": bool(second_stage_trace.get("enabled")),
                "retrieval_lens": lens_profile.name != "default",
            },
            "embedding_profile": {
                "profile_name": self.embedding_profile.profile_name,
                "provider": self.embedding_profile.provider,
                "model": self.embedding_profile.model,
                "dimensions": self.embedding_profile.dimensions,
                "storage": embedding_plan.table_name,
            },
            "second_stage_reranker": second_stage_trace,
            "display_limit": limit,
            "candidate_limit": effective_candidate_limit,
            "candidate_count": len(candidates),
            "relationship_graph_candidate_count": relationship_graph_candidate_count,
            "trust_class_counts": _trace_counts(ranking_trace_rows, "trust_class"),
            "source_support_counts": _trace_counts(ranking_trace_rows, "source_support_state"),
            "freshness_counts": _trace_counts(ranking_trace_rows, "freshness"),
            "derived_raw_counts": _trace_counts(ranking_trace_rows, "derived_raw_classification"),
            "reuse_metrics": {
                "returned_to_client": len(results),
                "answer_reuse_tracked": False,
                "session_context_reuse_tracked": bool(include_neighbor_chunks),
                "operator_promotion_tracked": any(
                    row.get("reuse_metrics", {}).get("operator_promotion_tracked")
                    for row in ranking_trace_rows
                    if isinstance(row.get("reuse_metrics"), dict)
                ),
            },
            "include_neighbor_chunks": include_neighbor_chunks,
            "neighbor_chunk_window": neighbor_chunk_window if include_neighbor_chunks else None,
            "context_budget_chars": context_budget_chars if include_neighbor_chunks else None,
            "context_budget_truncated": context_budget_truncated,
            "results": ranking_trace_rows[: max(limit, 1)],
        }
        return results

    async def _relationship_graph_candidates(
        self,
        *,
        query: str,
        vec_str: str,
        embedding_plan: _EmbeddingSearchPlan,
        seed_candidates: list[_SearchCandidate],
        source_type: str | None,
        room_ids: list | None,
        scope_type: str | None,
        scope_key: str | None,
        scope_labels: list[str] | None,
        tags: list[str] | None,
        tags_mode: str,
        date_from: datetime | None,
        date_to: datetime | None,
        exclude_private_memory_scopes: bool,
        historical_mode: bool,
    ) -> tuple[list[_SearchCandidate], dict[Any, float]]:
        seed_item_ids = [candidate.item_id for candidate in seed_candidates]
        if not seed_item_ids:
            return [], {}

        graph_limit = max(settings.retrieval_relationship_fanout_limit, 1) * len(seed_item_ids)
        rows = (
            await self.db.execute(
                text(f"""
                    WITH seed_ids AS MATERIALIZED (
                        SELECT UNNEST(CAST(:seed_item_ids AS uuid[])) AS seed_item_id
                    ),
                    edges AS MATERIALIZED (
                        SELECT
                            seed.seed_item_id,
                            edge.related_item_id,
                            edge.confidence,
                            edge.relationship
                        FROM seed_ids seed
                        CROSS JOIN LATERAL (
                            SELECT
                                ir.target_item_id AS related_item_id,
                                ir.confidence,
                                ir.relationship
                            FROM item_relationships ir
                            WHERE ir.source_item_id = seed.seed_item_id
                              AND ir.tenant_id = :tenant_id
                              AND ir.confidence >= :min_confidence
                            ORDER BY ir.confidence DESC, ir.target_item_id ASC, ir.relationship ASC
                            LIMIT :fanout_limit
                        ) edge
                        UNION ALL
                        SELECT
                            seed.seed_item_id,
                            edge.related_item_id,
                            edge.confidence,
                            edge.relationship
                        FROM seed_ids seed
                        CROSS JOIN LATERAL (
                            SELECT
                                ir.source_item_id AS related_item_id,
                                ir.confidence,
                                ir.relationship
                            FROM item_relationships ir
                            WHERE ir.target_item_id = seed.seed_item_id
                              AND ir.tenant_id = :tenant_id
                              AND ir.confidence >= :min_confidence
                            ORDER BY ir.confidence DESC, ir.source_item_id ASC, ir.relationship ASC
                            LIMIT :fanout_limit
                        ) edge
                    ),
                    ranked AS (
                        SELECT
                            edges.seed_item_id,
                            edges.confidence,
                            edges.relationship,
                            e.item_id,
                            e.chunk_text,
                            e.chunk_index,
                            i.title,
                            i.summary,
                            i.source_type,
                            i.source_url,
                            i.tags,
                            i.created_at,
                            COALESCE(i.effective_date, i.created_at) AS effective_date,
                            i.effective_date_source,
                            i.effective_date_quality,
                            i.metadata AS item_metadata,
                            me.id AS canonical_memory_entry_id,
                            me.valid_until AS canonical_valid_until,
                            me.superseded_by_entry_id AS canonical_superseded_by_entry_id,
                            (SELECT sr.status FROM source_records sr
                             WHERE sr.tenant_id = i.tenant_id AND sr.item_id = i.id
                             ORDER BY (sr.status = 'active') ASC, sr.id ASC LIMIT 1) AS canonical_source_status,
                            i.governance_owner_subject,
                            i.governance_reviewer_subject,
                            i.governance_verification_state AS governance_verification_state,
                            i.governance_verified_at,
                            i.governance_verified_by_subject,
                            i.governance_verification_deadline,
                            i.governance_risk_class,
                            i.governance_superseded_by_item_id,
                            (
                                :vw * (1 - (e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})))) +
                                :tw * COALESCE(
                                    ts_rank(i.search_vector, plainto_tsquery('english', :query)),
                                    0
                                )
                            ) AS score,
                            ROW_NUMBER() OVER (
                                PARTITION BY edges.seed_item_id
                                ORDER BY edges.confidence DESC, (
                                    :vw * (1 - (e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})))) +
                                    :tw * COALESCE(
                                        ts_rank(i.search_vector, plainto_tsquery('english', :query)),
                                        0
                                    )
                                ) DESC
                            ) AS seed_rank,
                            ROW_NUMBER() OVER (
                                PARTITION BY e.item_id
                                ORDER BY edges.confidence DESC, (
                                    :vw * (1 - (e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})))) +
                                    :tw * COALESCE(
                                        ts_rank(i.search_vector, plainto_tsquery('english', :query)),
                                        0
                                    )
                                ) DESC
                            ) AS item_rank
                        FROM edges
                        JOIN items seed ON seed.id = edges.seed_item_id
                        JOIN items i ON i.id = edges.related_item_id
                        LEFT JOIN memory_entries me
                          ON me.tenant_id = i.tenant_id AND me.item_id = i.id
                        JOIN LATERAL (
                            SELECT e.*
                            FROM {embedding_plan.table_name} e
                            WHERE e.item_id = i.id
                              {embedding_plan.profile_filter}
                            ORDER BY e.{embedding_plan.half_column} <=> CAST(:vec AS halfvec({embedding_plan.dimensions})) ASC
                            LIMIT 1
                        ) e ON TRUE
                        WHERE seed.tenant_id = :tenant_id
                          AND seed.status = 'ready'
                          AND seed.deleted_at IS NULL
                          AND i.status = 'ready'
                          AND i.deleted_at IS NULL
                          AND i.tenant_id = :tenant_id
                          AND (
                              CAST(:historical_mode AS boolean) IS TRUE
                              OR NOT EXISTS (
                                  SELECT 1 FROM memory_entries current_me
                                  WHERE current_me.tenant_id = i.tenant_id
                                    AND current_me.item_id = i.id
                                    AND (
                                        current_me.superseded_by_entry_id IS NOT NULL
                                        OR current_me.valid_until <= CURRENT_TIMESTAMP
                                    )
                              )
                          )
                          AND (
                              CAST(:historical_mode AS boolean) IS TRUE
                              OR NOT EXISTS (
                                  SELECT 1 FROM source_records current_sr
                                  WHERE current_sr.tenant_id = i.tenant_id
                                    AND current_sr.item_id = i.id
                                    AND current_sr.status IN ('stale', 'failed', 'deleted', 'superseded')
                              )
                          )
                          AND i.id <> ALL(CAST(:seed_item_ids AS uuid[]))
                          AND (CAST(:source_type AS varchar) IS NULL OR i.source_type = :source_type)
                          AND (
                              CAST(:room_ids AS uuid[]) IS NULL
                              OR EXISTS (
                                  SELECT 1
                                  FROM room_memberships rm
                                  WHERE rm.tenant_id = :tenant_id
                                    AND rm.item_id = i.id
                                    AND rm.room_id = ANY(CAST(:room_ids AS uuid[]))
                              )
                          )
                          AND (
                              CAST(:scope_type AS text) IS NULL
                              OR COALESCE(
                                  i.metadata->'memory_entry'->'scope'->>'type',
                                  CASE
                                      WHEN CAST(:scope_type AS text) = 'tenant_shared' THEN 'tenant_shared'
                                      ELSE NULL
                                  END
                              ) = CAST(:scope_type AS text)
                          )
                          AND (
                              CAST(:scope_key AS text) IS NULL
                              OR i.metadata->'memory_entry'->'scope'->>'key' = CAST(:scope_key AS text)
                          )
                          AND (
                              CAST(:scope_labels AS text[]) IS NULL
                              OR (
                                  CASE
                                      WHEN COALESCE(
                                          NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'type'), ''),
                                          'tenant_shared'
                                      ) = 'tenant_shared' THEN 'tenant_shared'
                                      WHEN NULLIF(BTRIM(i.metadata->'memory_entry'->'scope'->>'key'), '') IS NOT NULL
                                          THEN BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                                               || '/'
                                               || BTRIM(i.metadata->'memory_entry'->'scope'->>'key')
                                      ELSE BTRIM(i.metadata->'memory_entry'->'scope'->>'type')
                                  END
                              ) = ANY(CAST(:scope_labels AS text[]))
                          )
                          AND (
                              CAST(:exclude_private_memory_scopes AS boolean) IS FALSE
                              OR i.metadata->'memory_entry' IS NULL
                              OR COALESCE(
                                  i.metadata->'memory_entry'->'scope'->>'type',
                                  'tenant_shared'
                              ) = 'tenant_shared'
                          )
                          AND (
                              CAST(:tags AS text[]) IS NULL
                              OR (CAST(:tags_mode AS text) = 'all' AND i.tags @> CAST(:tags AS text[]))
                              OR (CAST(:tags_mode AS text) = 'any' AND i.tags && CAST(:tags AS text[]))
                          )
                          AND (CAST(:date_from AS timestamptz) IS NULL OR COALESCE(i.effective_date, i.created_at) >= :date_from)
                          AND (CAST(:date_to AS timestamptz) IS NULL OR COALESCE(i.effective_date, i.created_at) <= :date_to)
                    )
                    SELECT *
                    FROM ranked
                    WHERE seed_rank <= :fanout_limit
                      AND item_rank = 1
                    ORDER BY confidence DESC, score DESC
                    LIMIT :graph_limit
                """),
                {
                    "seed_item_ids": seed_item_ids,
                    "min_confidence": settings.retrieval_relationship_min_confidence,
                    "fanout_limit": max(settings.retrieval_relationship_fanout_limit, 1),
                    "graph_limit": graph_limit,
                    "vec": vec_str,
                    "query": query,
                    "vw": _VECTOR_WEIGHT,
                    "tw": _TEXT_WEIGHT,
                    "tenant_id": self.tenant_id,
                    "source_type": source_type,
                    "room_ids": room_ids,
                    "scope_type": scope_type,
                    "scope_key": scope_key,
                    "scope_labels": scope_labels,
                    "tags": tags,
                    "tags_mode": tags_mode,
                    "date_from": date_from,
                    "date_to": date_to,
                    "exclude_private_memory_scopes": exclude_private_memory_scopes,
                    "historical_mode": historical_mode,
                    "embedding_profile_name": embedding_plan.profile_name,
                    "embedding_dimensions": embedding_plan.dimensions,
                },
            )
        ).fetchall()

        graph_scores: dict[Any, float] = {}
        graph_candidates: list[_SearchCandidate] = []
        for row in rows:
            graph_scores[row.item_id] = max(
                graph_scores.get(row.item_id, 0.0),
                float(row.confidence) * settings.retrieval_relationship_hop_decay,
            )
            graph_candidates.append(
                _SearchCandidate(
                    item_id=row.item_id,
                    title=row.title,
                    summary=row.summary,
                    source_type=row.source_type,
                    source_url=row.source_url,
                    tags=row.tags or [],
                    created_at=row.created_at,
                    effective_date=getattr(row, "effective_date", None),
                    effective_date_source=getattr(row, "effective_date_source", None),
                    effective_date_quality=getattr(row, "effective_date_quality", None),
                    chunk_text=row.chunk_text,
                    chunk_index=row.chunk_index,
                    score=float(row.score),
                    item_metadata=_with_canonical_currentness(row),
                    canonical_memory_entry_id=getattr(row, "canonical_memory_entry_id", None),
                    governance_owner_subject=getattr(row, "governance_owner_subject", None),
                    governance_reviewer_subject=getattr(row, "governance_reviewer_subject", None),
                    governance_verification_state=getattr(row, "governance_verification_state", None),
                    governance_verified_at=getattr(row, "governance_verified_at", None),
                    governance_verified_by_subject=getattr(row, "governance_verified_by_subject", None),
                    governance_verification_deadline=getattr(row, "governance_verification_deadline", None),
                    governance_risk_class=getattr(row, "governance_risk_class", None),
                    governance_superseded_by_item_id=getattr(row, "governance_superseded_by_item_id", None),
                )
            )
        return graph_candidates, graph_scores

    async def _hydrate_neighbor_chunks(
        self,
        results: list[SearchResult],
        *,
        neighbor_chunk_window: int,
        context_budget_chars: int | None,
    ) -> bool:
        if not results:
            return False

        window = max(1, min(neighbor_chunk_window, 5))
        item_ids = [result.item_id for result in results]
        min_chunk = min(result.chunk_index for result in results) - window
        max_chunk = max(result.chunk_index for result in results) + window
        embedding_plan = _embedding_search_plan(self.embedding_profile)
        rows = (
            await self.db.execute(
                text(f"""
                    SELECT e.item_id, e.chunk_index, e.chunk_text
                    FROM {embedding_plan.table_name} e
                    JOIN items i ON i.id = e.item_id
                    WHERE i.tenant_id = :tenant_id
                      AND e.item_id = ANY(CAST(:item_ids AS uuid[]))
                      AND e.chunk_index BETWEEN :min_chunk AND :max_chunk
                      {embedding_plan.profile_filter}
                    ORDER BY e.item_id, e.chunk_index
                """),
                {
                    "tenant_id": self.tenant_id,
                    "item_ids": item_ids,
                    "min_chunk": min_chunk,
                    "max_chunk": max_chunk,
                    "embedding_profile_name": embedding_plan.profile_name,
                    "embedding_dimensions": embedding_plan.dimensions,
                },
            )
        ).fetchall()

        chunks_by_item: dict[Any, list[Any]] = {}
        for row in rows:
            chunks_by_item.setdefault(row.item_id, []).append(row)

        remaining_budget = context_budget_chars
        truncated = False
        for result in results:
            lower = result.chunk_index - window
            upper = result.chunk_index + window
            context_chunks: list[SearchContextChunk] = []
            for row in chunks_by_item.get(result.item_id, []):
                if row.chunk_index < lower or row.chunk_index > upper:
                    continue
                chunk_text = row.chunk_text or ""
                if remaining_budget is not None:
                    if len(chunk_text) > remaining_budget:
                        truncated = True
                        continue
                    remaining_budget -= len(chunk_text)
                if row.chunk_index < result.chunk_index:
                    relation = "previous"
                elif row.chunk_index > result.chunk_index:
                    relation = "next"
                else:
                    relation = "matched"
                context_chunks.append(
                    SearchContextChunk(
                        chunk_index=row.chunk_index,
                        chunk_text=chunk_text,
                        relation=relation,
                    )
                )
            result.context_chunks = context_chunks
        return truncated
