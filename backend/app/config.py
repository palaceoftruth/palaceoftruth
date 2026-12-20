from __future__ import annotations

import os

from typing import Literal

from pydantic import Field, field_validator, model_validator
from urllib.parse import parse_qs, urlparse
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.embedding_profile import (
    DEFAULT_LOCAL_HTTP_EMBEDDING_PATH,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_EMBEDDING_PROFILE_NAME,
    DEFAULT_EMBEDDING_PROVIDER,
    EMBEDDING_DIMENSIONS,
    resolve_embedding_profile,
)

# B-03 / M-05: exact values published in .env.example. A blank secret already
# fails required-field validation; these are the placeholders someone would
# have if they copied .env.example and forgot to replace it. Compared with
# strip()+equality, never substring, so a real secret that happens to contain
# one of these words is never rejected.
_PLACEHOLDER_CREDENTIAL_VALUES = frozenset(
    {
        "change_me_api_key",
        "change_me_secure_password",
        "change_me_admin_secret",
        "change_me_redis_password",
        "sk-...",
        "sk-or-...",
        "sk-refuseless-...",
    }
)

# Retired vision gateway model aliases. The gateway does not serve these any
# more, and a stale value must fail loudly instead of being rewritten silently
# to a different model.
_DEPRECATED_VISION_GATEWAY_MODELS = frozenset({"qwen3-vl"})


def _is_placeholder_credential(value: str) -> bool:
    return value.strip() in _PLACEHOLDER_CREDENTIAL_VALUES


# Palace routes every generation request (chat, summarize, tag, entity
# extraction, relationship classification, and cloud image analysis) through
# MiniMax. These are the only accepted model identifiers; any other configured
# or request-time value fails visibly instead of silently generating text on a
# non-MiniMax provider. Embeddings and transcription are separate OpenAI paths
# and are deliberately not covered by this policy.
SUPPORTED_TEXT_MODELS = frozenset(
    {
        "minimax/minimax-m3",
        "minimax/minimax-m2.7",
        # Text-only canary candidate. It must never be selected for cloud
        # vision (openrouter_vision_model stays pinned to M3) and it does not
        # advertise every M3 request capability — see below.
        "minimax/minimax-m3.1-flash",
    }
)

# Text generation providers. "refuseless" is the default and talks to the
# [OI]-compatible endpoint at LLM_BASE_URL; "openrouter" keeps the historical
# MiniMax-only OpenRouter route intact. Each provider accepts only its own
# catalog, so a model id from the other provider fails at boot instead of
# being sent to an endpoint that does not serve it.
TEXT_PROVIDERS = frozenset({"openrouter", "refuseless"})
DEFAULT_TEXT_PROVIDER = "refuseless"
# Primary model for every text task on the refuseless provider. Named so the
# OpenRouter compatibility path can recognize "still the refuseless default".
DEFAULT_REFUSELESS_TEXT_MODEL = "deepseek-v4.1-flash-fast"

# Models served by the refuseless endpoint (verified live with the deployment
# key against https://api.refuseless.com/v1/models). The abliterated and glm
# variants are deliberately excluded: generation must stay on the reviewed
# pair so the frozen classification profile keeps a known behavior.
REFUSELESS_TEXT_MODELS = frozenset(
    {
        "deepseek-v4.1-flash-fast",
        "minimax-m3.1-flash",
    }
)


def active_text_models(provider: str) -> frozenset[str]:
    """Return the text-generation catalog allowed for ``provider``."""

    if provider == "refuseless":
        return REFUSELESS_TEXT_MODELS
    return SUPPORTED_TEXT_MODELS


# Advertised request capabilities plus the verified reasoning-disable policy.
# ``structured_outputs`` means the model can be sent a strict ``json_schema``
# response format; models without it still accept a plain ``json_object``
# response format and are validated by the same Pydantic schema locally.
# ``seed`` means the provider accepts a sampling seed. Omitted capabilities are
# deliberately never sent, so a request is not rejected for an unsupported
# parameter; the typed validation/JSON retry path remains mandatory either way.
# ``disable_reasoning`` is separate from advertised reasoning support: Flash
# accepts reasoning but requires it to remain enabled (parent live canary).
TEXT_MODEL_CAPABILITIES: dict[str, frozenset[str]] = {
    "minimax/minimax-m3": frozenset(
        {"structured_outputs", "response_format", "reasoning", "disable_reasoning", "seed"}
    ),
    "minimax/minimax-m2.7": frozenset(
        {"response_format", "reasoning", "disable_reasoning", "seed"}
    ),
    # MiniMax's Flash catalog entry supports response_format and reasoning but
    # does not advertise structured_outputs or seed. Reasoning is mandatory:
    # reasoning.enabled=false is rejected with HTTP 400, so omit the override.
    "minimax/minimax-m3.1-flash": frozenset({"response_format", "reasoning"}),
    # Refuseless catalog. A live probe of both entries accepted a strict
    # json_schema response format, a json_object response format, and a
    # sampling seed. No reasoning override is declared, so none is ever sent.
    "deepseek-v4.1-flash-fast": frozenset(
        {"structured_outputs", "response_format", "seed"}
    ),
    "minimax-m3.1-flash": frozenset(
        {"structured_outputs", "response_format", "seed"}
    ),
}

# The cloud vision boundary remains M3-only, independent of TEXT capability
# declarations.
VISION_MODEL = "minimax/minimax-m3"


def text_model_supports(model: str, capability: str) -> bool:
    """Return whether text requests may use the capability under this policy."""

    return capability in TEXT_MODEL_CAPABILITIES.get(model, frozenset())



class Settings(BaseSettings):
    # Database
    database_url: str
    database_ssl_root_cert: str = ""
    database_pool_size: int = 10
    database_max_overflow: int = 10
    database_pool_timeout_seconds: float = 30.0
    database_pool_recycle_seconds: int = 1800
    database_statement_timeout_ms: int = 30_000
    database_idle_transaction_timeout_ms: int = 60_000
    # app.enforce_tenant_rls runs as the post-upgrade Helm hook and must take
    # ACCESS EXCLUSIVE on every tenant table. That lock conflicts with any
    # concurrent reader: the 2 GiB embeddings table (HNSW index) is scanned by
    # live semantic search whose AccessShareLock transactions routinely outlast a
    # fixed 5s wait, which failed the hook with LockNotAvailableError and left
    # the release Stalled (RetriesExceeded). Each table now waits under this
    # bounded, configurable lock_timeout and retries a bounded number of times,
    # so contention surfaces as a loud terminal failure instead of a
    # fixed-duration coin flip.
    database_rls_lock_timeout_ms: int = 10_000
    database_rls_lock_attempts: int = 5
    # Budget for enforcement, including SQL waits and retry backoff. Leave
    # headroom within the portable chart's 300-second Job deadline for init
    # containers and cleanup. Custom values must fit the deployment's deadline.
    database_rls_total_budget_seconds: int = 120

    # Redis — standard connection
    redis_url: str = "redis://localhost:6379"
    # Redis credentials. Kept out of REDIS_URL so the URL can live in a
    # ConfigMap while the password comes from a Secret. When set, these
    # override any credentials embedded in REDIS_URL and are also applied to
    # the Sentinel-discovered primary.
    redis_username: str = ""
    redis_password: str = ""
    # Redis Sentinel — when set, overrides redis_url for ARQ connections.
    # Format: comma-separated "host:port" entries, e.g. "valkey-sentinel:26379".
    redis_sentinel_hosts: str = ""
    redis_sentinel_master: str = "mymaster"

    # OpenAI (embeddings + transcription)
    openai_api_key: str
    embedding_provider: str = DEFAULT_EMBEDDING_PROVIDER
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    embedding_dimensions: int = EMBEDDING_DIMENSIONS
    embedding_profile_name: str = DEFAULT_EMBEDDING_PROFILE_NAME
    embedding_experimental_profiles_enabled: bool = False
    embedding_local_http_url: str = ""
    embedding_local_http_path: str = DEFAULT_LOCAL_HTTP_EMBEDDING_PATH
    embedding_local_http_api_key: str = ""
    embedding_local_http_timeout_seconds: float = 30.0
    embedding_local_http_normalize: bool = True
    embedding_local_http_truncate: bool = True
    whisper_model: str = "gpt-4o-transcribe-diarize"
    transcription_provider: str = "openai"
    llm_gateway_url: str = "http://llm-gateway.example:8080"
    llm_gateway_token: str = ""
    local_whisperx_model: str = "whisperx/base"
    assemblyai_api_key: str = ""
    assemblyai_base_url: str = "https://api.assemblyai.com"
    assemblyai_speech_model: str = "universal-2"
    assemblyai_poll_interval_seconds: float = 2.0
    transcription_max_duration_seconds: int = 1400
    transcription_max_chunk_seconds: int = 600
    transcription_max_upload_bytes: int = 25 * 1024 * 1024
    media_download_timeout_seconds: int = 1500
    # The download target is a shared volume, so one tenant's media must not be
    # able to consume every tenant's capacity. A live stream never ends on its
    # own, and only the duration ceiling stops one.
    media_max_download_bytes: int = 2 * 1024 * 1024 * 1024
    media_tenant_artifact_quota_bytes: int = 2 * 1024 * 1024 * 1024
    media_max_duration_seconds: int = 6 * 60 * 60
    media_allow_live_streams: bool = False
    media_ffmpeg_timeout_seconds: int = 300
    media_tenant_fair_per_tenant_inflight_limit: int = 1
    media_tenant_fair_dispatch_batch_size: int = 2
    media_tenant_fair_candidate_limit: int = 100
    transcription_request_timeout_seconds: int = 300
    # Read timeouts must cover a whole chunk, but a connect that long turns an
    # unreachable provider into a multi-hour hang instead of a fast retry, since
    # a dropped link blackholes the SYN rather than refusing it.
    transcription_connect_timeout_seconds: float = 10.0
    transcription_transient_retries: int = 2
    transcription_retry_backoff_seconds: float = 2.0
    # Ceiling on the exponential backoff. Without it, later retries sleep for
    # many minutes and a provider that recovers early is not noticed until the
    # whole delay elapses.
    transcription_retry_max_delay_seconds: float = 60.0
    transcription_max_parallel_chunks: int = 2
    # When a non-OpenAI provider fails terminally (unavailable, or transient
    # failures exhausted), retry the chunk on OpenAI instead of failing the job.
    # Disable to guarantee audio never leaves the configured provider.
    transcription_fallback_to_openai: bool = True
    # Text generation provider. "refuseless" (default) sends every text task to
    # the [OI]-compatible endpoint at LLM_BASE_URL with LLM_API_KEY. "openrouter"
    # keeps the historical OpenRouter route below, settings and all, for a
    # deployment that must stay where it is. The selector only chooses which
    # credentials and model catalog are used; it never merges the two.
    llm_provider: Literal["openrouter", "refuseless"] = DEFAULT_TEXT_PROVIDER
    llm_base_url: str = "https://api.refuseless.com/v1"
    llm_api_key: str = Field(default="", repr=False)
    llm_default_model: str = DEFAULT_REFUSELESS_TEXT_MODEL
    llm_fallback_models: str = "minimax-m3.1-flash"
    # OpenRouter (MiniMax-only generation). Only read when LLM_PROVIDER picks
    # it; a refuseless-only deployment does not need this key. M3 is the
    # calibrated primary for every text task; M2.7 is the bounded generic
    # fallback. Any other value is rejected at boot by
    # validate_minimax_generation_policy.
    openrouter_api_key: str = ""
    openrouter_default_model: str = "minimax/minimax-m3"
    openrouter_fallback_models: str = "minimax/minimax-m2.7"
    openrouter_vision_model: str = "minimax/minimax-m3"
    openrouter_vision_fallback_models: str = ""
    # Trusted operator settings only; never populated from an API request.
    # The default route is the dedicated [OI]-compatible vision endpoint. It
    # uses VISION_API_KEY, which falls back to LLM_API_KEY when unset, so one
    # deployed secret covers both text and vision. No gateway or OpenRouter
    # credential is ever inherited by this route.
    vision_provider: Literal["openrouter", "gateway", "custom"] = "custom"
    vision_base_url: str = "https://api.refuseless.com/v1"
    vision_model: str = "deepseek-v4.1-flash-fast"
    vision_api_key: str = Field(default="", repr=False)
    vision_timeout_seconds: float = Field(default=60.0, gt=0, le=300, allow_inf_nan=False)

    # Vision route. "custom" (default) uses only vision_base_url/vision_model/
    # vision_api_key. "openrouter" keeps the historical OpenRouter vision chain.
    # "gateway" sends image analysis to the self-hosted [OI]-compatible gateway
    # (LLM_GATEWAY_URL / LLM_GATEWAY_TOKEN) with a dedicated model. Neither the
    # gateway nor the custom route carries a cross-provider fallback, and
    # neither lets a missing credential fall through to a paid provider.

    vision_gateway_model: str = "qwen-vl"
    vision_gateway_timeout_seconds: float = 60.0
    vision_max_image_bytes: int = 20 * 1024 * 1024
    client_llm_allowed_models: str = ""
    tenant_llm_max_concurrent_requests: int = 2
    tenant_llm_daily_token_limit: int = 0
    # Relationship classification is a single fail-closed call: the calibrated
    # contract never borrows a generic model fallback. The model follows the
    # text provider: the refuseless default is deepseek-v4.1-flash-fast, and the
    # OpenRouter default stays minimax/minimax-m3. The frozen profile is bound
    # to the OpenRouter M3 canary; the refuseless default needs re-calibration
    # before its labels are compared with stored M3 results. Temperature and
    # seed stay unchanged so re-calibration starts from the same sampling
    # identity.
    relationship_classification_model: str = DEFAULT_REFUSELESS_TEXT_MODEL
    relationship_classification_temperature: float = 0.0
    relationship_classification_seed: int = 1083
    relationship_extraction_min_confidence: float = 0.7

    # API auth
    api_key: str
    api_key_ttl_days: int = 90
    expose_api_docs: bool = False
    # Server-side pepper for stored credential verifiers (API keys, OAuth
    # secrets, access and refresh tokens, extension tokens, pairing keys).
    # When set, verifiers are stored as HMAC-SHA256 under this value, so a
    # database read alone no longer yields a usable verifier. Leave blank to
    # keep the legacy unsalted SHA-256 format; existing rows upgrade to the
    # peppered format the next time the credential authenticates. Rotating the
    # pepper invalidates every stored credential, so treat it as a secret with
    # the same lifetime as the database.
    credential_pepper: str = ""
    # D-08: once the pepper has been live long enough for every active
    # credential to upgrade on use (see auth.is_legacy_secret_hash), set this
    # to an ISO-8601 timestamp. From that moment, a verifier still stored in
    # the legacy unpeppered format is rejected outright instead of accepted
    # and upgraded, closing the indefinite dual-accept window. Leave blank to
    # keep today's behavior (accept and upgrade forever).
    credential_legacy_hash_cutoff_at: str = ""
    cors_allowed_origins: str ="https://palace.sarvent.cloud,https://palaceoftruth.test,http://localhost:3000"
    trusted_hosts: str = "palace.sarvent.cloud,api.palace.sarvent.cloud,mcp.palace.sarvent.cloud,palaceoftruth.test,api.palaceoftruth.test,mcp.palaceoftruth.test,localhost,127.0.0.1,testserver"
    admin_allowed_hosts: str = "admin.palace.sarvent.cloud,admin.palaceoftruth.test,localhost,127.0.0.1,testserver"

    # Browser (SPA) sessions. The web app exchanges an API key for one of these
    # once and never stores the key; see app/browser_session.py. Both normal and
    # elevated sessions use the approved rolling 30-day trusted-browser period.
    browser_session_ttl_seconds: int = 2592000  # 30 days
    elevated_browser_session_ttl_seconds: int = 2592000
    browser_session_max_per_tenant: int = 20
    # Force the Secure cookie attribute on. Leave True in every deployment; it
    # is only relaxed automatically for a plain-HTTP localhost dev origin, which
    # would otherwise discard the cookie without an error.
    browser_session_cookie_secure: bool = True

    # Chunking
    chunk_size: int = 500
    chunk_overlap: int = 50
    search_limit: int = 10
    upload_artifact_dir: str = "/tmp/palaceoftruth/upload-artifacts"
    doc_extraction_per_tenant_concurrency: int = 1
    app_version: str = ""
    deployment_cluster: str = ""
    deployment_namespace: str = ""
    sar1083_relationship_canary_enabled: bool = False
    sar1083_relationship_canary_authorization_id: str = ""

    # Retrieval capture is an opt-in local artifact for ranking replay. The
    # default stores only query fingerprints, never raw query text.
    retrieval_capture_enabled: bool = False
    retrieval_capture_path: str = "/tmp/palaceoftruth/retrieval-capture.ndjson"
    retrieval_capture_query_mode: str = "fingerprint"
    retrieval_capture_allow_raw_queries: bool = False
    retrieval_capture_max_query_chars: int = 500
    retrieval_source_ranking_enabled: bool = True
    retrieval_selective_room_search_enabled: bool = True
    retrieval_relationship_expansion_enabled: bool = False
    retrieval_relationship_min_confidence: float = 0.7
    retrieval_relationship_fanout_limit: int = 3
    retrieval_relationship_hop_decay: float = 0.72
    retrieval_relationship_max_bonus: float = 0.05
    retrieval_hint_ranking_enabled: bool = False
    retrieval_hint_ranking_max_bonus: float = 0.06
    retrieval_hint_report_enabled: bool = False
    retrieval_hint_report_limit: int = 5
    retrieval_hint_rescue_enabled: bool = False
    retrieval_hint_rescue_min_score: float = 0.8
    retrieval_hint_rescue_limit: int = 3
    # Taxonomy placement defaults for a tenant with no tenant_taxonomy_settings
    # row. A tenant row overrides both values. See docs/taxonomy.md.
    taxonomy_placement_confidence_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    taxonomy_room_reuse_similarity_threshold: float = Field(default=0.82, ge=0.0, le=1.0)
    # A merged room can be reverted until this many days after the merge.
    # Unmerge refuses after the window closes; the merge record stays.
    palace_room_merge_retention_days: int = Field(default=7, ge=1)
    retrieval_second_stage_reranker_enabled: bool = False
    retrieval_second_stage_reranker_provider: str = ""
    retrieval_second_stage_reranker_candidate_limit: int = 20
    retrieval_second_stage_reranker_timeout_ms: int = 150
    retrieval_second_stage_reranker_max_bonus: float = 0.08
    # Separate, explicit acknowledgement that a reranker provider may send
    # candidate text off-box. The "lexical-overlap" provider is local and
    # ignores this; "jev" posts chunk text to TypeSafe. Enabling a reranker
    # must not quietly become egress of tenant memory content, so the two
    # decisions stay two switches.
    retrieval_second_stage_reranker_allow_external_content: bool = False
    palaceoftruth_delegated_agent_memory_read_policies: str = ""

    # Feed polling
    feed_poll_min_interval: int = 300   # floor for poll_interval (5 minutes)
    feed_max_failures: int = 5          # auto-disable threshold
    source_subscription_poll_min_interval: int = 900
    source_subscription_max_failures: int = 5
    source_subscription_manual_sync_cooldown_seconds: int = 300
    source_subscription_stale_queued_minutes: int = 60
    # Disabled until the later HTTP-provider slice is deployed.  The dispatcher
    # and lease semantics can therefore be validated without initiating traffic.
    source_resource_refresh_dispatch_enabled: bool = False
    source_resource_refresh_dispatch_batch_size: int = 20
    source_resource_refresh_lease_seconds: int = 900
    # Comma-separated exact DNS hosts. An empty value keeps dispatch fail-closed
    # even when the enable flag is accidentally set.
    source_resource_refresh_allowed_hosts: str = ""
    # Exact subset of allowed hosts that may resolve to private addresses.
    # Keep empty unless the watched source is operator-owned infrastructure.
    source_resource_refresh_trusted_private_hosts: str = ""

    # Social post capture
    facebook_oembed_access_token: str = ""
    facebook_graph_api_version: str = "v25.0"

    # Webpage scraping provider. Firecrawl is opt-in so existing local
    # trafilatura/Playwright scraping remains the default.
    webpage_scraper_provider: str = "local"
    firecrawl_base_url: str = "https://api.firecrawl.dev/v2"
    firecrawl_api_key: str = ""
    firecrawl_timeout_seconds: float = 60.0
    firecrawl_only_main_content: bool = True

    # TypeSafe System One (Jev). Typed, non-generative decisions used by the
    # second-stage retrieval reranker. Inert until an API key is present and a
    # caller opts in; see RETRIEVAL_SECOND_STAGE_RERANKER_PROVIDER=jev.
    typesafe_base_url: str = "https://api.typesafe.ai/v1"
    typesafe_api_key: str = ""
    typesafe_model: str = "jev-latest"
    typesafe_timeout_seconds: float = 2.0
    # Published limits are 1,200 requests/minute account-wide. One rerank
    # issues one request per candidate, so this gate is what keeps a burst of
    # searches from spending the whole minute's budget at once. Measured
    # against the live API at 20 candidates: 8 -> ~640ms median, 12 -> ~522ms,
    # 20 -> ~373ms. 12 trades a little latency for rate-limit headroom.
    typesafe_max_concurrency: int = 12

    # Palace sync
    palace_sync_allowed_roots: str = ""
    palace_sync_max_file_bytes: int = 250_000
    palace_repo_checkout_root: str = "/tmp/palaceoftruth/repo-checkouts"
    palace_default_s3_source_name: str = ""
    palace_default_s3_bucket: str = ""
    palace_default_s3_prefix: str = ""
    palace_default_s3_endpoint_url: str = ""
    # Comma-separated exact endpoint hosts permitted for custom S3 sources.
    # The host from palace_default_s3_endpoint_url is implicitly included.
    palace_sync_s3_allowed_endpoint_hosts: str = ""
    palace_default_s3_region: str = ""
    palace_default_s3_allowed_extensions: str = ".md"
    palace_default_s3_scan_interval_seconds: int = 900
    palace_default_s3_force_path_style: bool = False
    palace_sync_watcher_enabled: bool = False
    palace_sync_watcher_probe_seconds: int = 10
    github_pat: str = ""
    palaceoftruth_sync_source_credential_key: str = ""

    # Settings validation errors can be emitted during startup and captured by
    # container logs. Never include the raw input mapping because it may contain
    # API keys, database credentials, or other deployment secrets.
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @model_validator(mode="after")
    def validate_embedding_profile(self) -> "Settings":
        profile = resolve_embedding_profile(
            provider=self.embedding_provider,
            model=self.embedding_model,
            dimensions=self.embedding_dimensions,
            profile_name=self.embedding_profile_name,
            experimental_profiles_enabled=self.embedding_experimental_profiles_enabled,
        )
        self.embedding_provider = profile.provider
        self.embedding_model = profile.model
        self.embedding_dimensions = profile.dimensions
        self.embedding_profile_name = profile.profile_name
        if profile.provider == "local-http":
            parsed = urlparse(self.embedding_local_http_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("EMBEDDING_LOCAL_HTTP_URL must be an http(s) URL for local-http embeddings")
            if not self.embedding_local_http_path.startswith("/"):
                raise ValueError("EMBEDDING_LOCAL_HTTP_PATH must start with /")
            if self.embedding_local_http_timeout_seconds <= 0:
                raise ValueError("EMBEDDING_LOCAL_HTTP_TIMEOUT_SECONDS must be greater than 0")
            if profile.requires_api_key and not self.embedding_local_http_api_key.strip():
                raise ValueError(
                    f"EMBEDDING_LOCAL_HTTP_API_KEY is required for embedding profile {profile.profile_name!r}"
                )
        transcription_provider = self.transcription_provider.strip().lower()
        if transcription_provider not in {"openai", "assemblyai", "local_whisperx"}:
            raise ValueError("TRANSCRIPTION_PROVIDER must be one of: openai, assemblyai, local_whisperx")
        self.transcription_provider = transcription_provider
        if self.vision_provider == "gateway":
            gateway_model = self.vision_gateway_model.strip()
            if not gateway_model:
                raise ValueError("VISION_GATEWAY_MODEL must not be empty")
            if gateway_model.lower() in _DEPRECATED_VISION_GATEWAY_MODELS:
                raise ValueError(
                    f"VISION_GATEWAY_MODEL {gateway_model!r} is deprecated and no longer served; "
                    "use 'qwen-vl'"
                )
            self.vision_gateway_model = gateway_model
        if self.vision_gateway_timeout_seconds <= 0:
            raise ValueError("VISION_GATEWAY_TIMEOUT_SECONDS must be greater than 0")
        if self.vision_max_image_bytes <= 0:
            raise ValueError("VISION_MAX_IMAGE_BYTES must be greater than 0")
        if self.llm_gateway_url:
            parsed = urlparse(self.llm_gateway_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("LLM_GATEWAY_URL must be an http(s) URL")
        if self.assemblyai_base_url:
            parsed = urlparse(self.assemblyai_base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("ASSEMBLYAI_BASE_URL must be an http(s) URL")
        if self.assemblyai_poll_interval_seconds <= 0:
            raise ValueError("ASSEMBLYAI_POLL_INTERVAL_SECONDS must be greater than 0")
        if self.transcription_max_parallel_chunks < 1:
            raise ValueError("TRANSCRIPTION_MAX_PARALLEL_CHUNKS must be at least 1")
        if not 0 <= self.relationship_classification_temperature <= 2:
            raise ValueError("RELATIONSHIP_CLASSIFICATION_TEMPERATURE must be between 0 and 2")
        if self.relationship_classification_seed < 0:
            raise ValueError("RELATIONSHIP_CLASSIFICATION_SEED must be non-negative")
        if not 0 <= self.relationship_extraction_min_confidence <= 1:
            raise ValueError("RELATIONSHIP_EXTRACTION_MIN_CONFIDENCE must be between 0 and 1")
        webpage_scraper_provider = self.webpage_scraper_provider.strip().lower().replace("_", "-")
        if webpage_scraper_provider not in {"local", "firecrawl-cloud", "firecrawl-self-hosted"}:
            raise ValueError(
                "WEBPAGE_SCRAPER_PROVIDER must be one of: local, firecrawl-cloud, firecrawl-self-hosted"
            )
        self.webpage_scraper_provider = webpage_scraper_provider
        if webpage_scraper_provider.startswith("firecrawl"):
            parsed = urlparse(self.firecrawl_base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("FIRECRAWL_BASE_URL must be an http(s) URL")
            if self.firecrawl_timeout_seconds <= 0:
                raise ValueError("FIRECRAWL_TIMEOUT_SECONDS must be greater than 0")
            if webpage_scraper_provider == "firecrawl-cloud" and not self.firecrawl_api_key.strip():
                raise ValueError("FIRECRAWL_API_KEY is required when WEBPAGE_SCRAPER_PROVIDER=firecrawl-cloud")

        # Fail at boot rather than degrade silently at query time: a reranker
        # that is enabled but unusable would fall back on every single search
        # while still reporting itself as configured.
        reranker_provider = self.retrieval_second_stage_reranker_provider.strip().lower()
        if self.retrieval_second_stage_reranker_enabled and reranker_provider == "jev":
            if not self.typesafe_api_key.strip():
                raise ValueError(
                    "TYPESAFE_API_KEY is required when RETRIEVAL_SECOND_STAGE_RERANKER_PROVIDER=jev"
                )
            if not self.retrieval_second_stage_reranker_allow_external_content:
                raise ValueError(
                    "RETRIEVAL_SECOND_STAGE_RERANKER_ALLOW_EXTERNAL_CONTENT must be true to use "
                    "the jev reranker: it sends retrieved chunk text to the TypeSafe API"
                )
            parsed = urlparse(self.typesafe_base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("TYPESAFE_BASE_URL must be an http(s) URL")
            if self.typesafe_timeout_seconds <= 0:
                raise ValueError("TYPESAFE_TIMEOUT_SECONDS must be greater than 0")
            if self.typesafe_max_concurrency < 1:
                raise ValueError("TYPESAFE_MAX_CONCURRENCY must be at least 1")

        # B-03 / M-05: refuse to boot on a known-placeholder credential rather
        # than silently seeding it as a live secret. Checked after every other
        # field is resolved so a placeholder is reported the same way any
        # other misconfiguration is.
        if _is_placeholder_credential(self.api_key):
            raise ValueError(
                "API_KEY is still the .env.example placeholder value; set a real, unique secret"
            )
        if _is_placeholder_credential(self.openai_api_key):
            raise ValueError("OPENAI_API_KEY is still the .env.example placeholder value")
        if self.llm_provider == "openrouter" and _is_placeholder_credential(self.openrouter_api_key):
            raise ValueError("OPENROUTER_API_KEY is still the .env.example placeholder value")
        if _is_placeholder_credential(self.credential_pepper):
            raise ValueError("CREDENTIAL_PEPPER is still a known placeholder value")
        # F-06: only checked when set — redis_password defaults to "" for an
        # unauthenticated local Redis, which is not itself a placeholder.
        if self.redis_password and _is_placeholder_credential(self.redis_password):
            raise ValueError("REDIS_PASSWORD is still the .env.example placeholder value")
        # DATABASE_URL embeds DB_PASSWORD directly rather than as its own
        # field, so this checks the whole DSN for the shipped placeholder.
        if "change_me_secure_password" in self.database_url:
            raise ValueError("DATABASE_URL still contains the .env.example placeholder password")
        if self.database_pool_size < 1:
            raise ValueError("DATABASE_POOL_SIZE must be at least 1")
        if self.database_max_overflow < 0:
            raise ValueError("DATABASE_MAX_OVERFLOW must not be negative")
        if self.database_pool_timeout_seconds <= 0:
            raise ValueError("DATABASE_POOL_TIMEOUT_SECONDS must be greater than 0")
        if self.database_pool_recycle_seconds < 1:
            raise ValueError("DATABASE_POOL_RECYCLE_SECONDS must be at least 1")
        if self.database_statement_timeout_ms < 1:
            raise ValueError("DATABASE_STATEMENT_TIMEOUT_MS must be at least 1")
        if self.database_idle_transaction_timeout_ms < 1:
            raise ValueError("DATABASE_IDLE_TRANSACTION_TIMEOUT_MS must be at least 1")
        if self.database_rls_lock_timeout_ms < 1:
            raise ValueError("DATABASE_RLS_LOCK_TIMEOUT_MS must be at least 1")
        if self.database_rls_lock_attempts < 1:
            raise ValueError("DATABASE_RLS_LOCK_ATTEMPTS must be at least 1")
        if self.database_rls_total_budget_seconds < 1:
            raise ValueError("DATABASE_RLS_TOTAL_BUDGET_SECONDS must be at least 1")
        if self.doc_extraction_per_tenant_concurrency < 1:
            raise ValueError("DOC_EXTRACTION_PER_TENANT_CONCURRENCY must be at least 1")
        if self.tenant_llm_max_concurrent_requests < 1:
            raise ValueError("TENANT_LLM_MAX_CONCURRENT_REQUESTS must be at least 1")
        if self.tenant_llm_daily_token_limit < 0:
            raise ValueError("TENANT_LLM_DAILY_TOKEN_LIMIT must not be negative")
        if self.retrieval_capture_query_mode == "raw" and not self.retrieval_capture_allow_raw_queries:
            raise ValueError(
                "RETRIEVAL_CAPTURE_ALLOW_RAW_QUERIES must be true before "
                "RETRIEVAL_CAPTURE_QUERY_MODE=raw is accepted"
            )
        if self.deployment_cluster and not self.credential_pepper.strip():
            raise ValueError(
                "CREDENTIAL_PEPPER must be set when DEPLOYMENT_CLUSTER is configured; "
                "generate one and provide it as a real secret before deploying"
            )
        if self.deployment_cluster:
            # Parse with urllib rather than accepting asyncpg's opportunistic
            # TLS behavior. Cluster traffic must authenticate the server.
            sslmode = parse_qs(urlparse(self.database_url).query).get("sslmode", [""])[0]
            if sslmode != "verify-full":
                raise ValueError("DATABASE_URL must use sslmode=verify-full when DEPLOYMENT_CLUSTER is configured")
            if not self.database_ssl_root_cert.strip():
                raise ValueError("DATABASE_SSL_ROOT_CERT is required when DEPLOYMENT_CLUSTER is configured")
        # PALACEOFTRUTH_ADMIN_SECRET is read directly from the environment by
        # app.api.admin rather than modeled on Settings; check it here too so
        # every placeholder in .env.example is covered by one gate.
        if _is_placeholder_credential(os.environ.get("PALACEOFTRUTH_ADMIN_SECRET", "")):
            raise ValueError("PALACEOFTRUTH_ADMIN_SECRET is still the .env.example placeholder value")

        # A-05: the pepper is opt-in by construction — rows written before it
        # was configured keep authenticating against the legacy unsalted
        # digest (see auth.hash_secret) — so a deployment that never sets it
        # silently stores every credential verifier as plain SHA-256 forever.
        # Chart-driven deployments always populate DEPLOYMENT_CLUSTER; local
        # dev and the test suite never do, so this gate only applies to real
        # clusters and never breaks `docker compose up` or `pytest`.
        return self

    @field_validator("vision_provider", mode="before")
    @classmethod
    def normalize_vision_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"openrouter", "gateway", "custom"}:
            raise ValueError("VISION_PROVIDER must be one of: openrouter, gateway, custom")
        return normalized

    @field_validator("llm_provider", mode="before")
    @classmethod
    def normalize_llm_provider(cls, value: str) -> str:
        """Reject an unknown text provider at boot, with the accepted values."""

        normalized = str(value).strip().lower()
        if normalized not in TEXT_PROVIDERS:
            raise ValueError(
                "LLM_PROVIDER must be one of: " + ", ".join(sorted(TEXT_PROVIDERS))
            )
        return normalized

    @model_validator(mode="after")
    def validate_minimax_generation_policy(self) -> "Settings":
        """Refuse to boot with a generation model the active provider cannot serve.

        A single generation policy keeps chat, summarization, tagging,
        relationship classification, and cloud image analysis on the reviewed
        catalog for the selected text provider. The alternative — silently
        routing one of these paths to a model the configured endpoint does not
        serve— is exactly the hidden behavior this gate prevents. The dormant
        OpenRouter settings stay validated against the MiniMax-only catalog so
        selecting "openrouter" can never point at an unreviewed model.
        """
        # One deployed secret serves text and vision: VISION_API_KEY falls back
        # to LLM_API_KEY when a deployment sets only the provider key.
        if not self.vision_api_key.strip():
            self.vision_api_key = self.llm_api_key

        if self.llm_provider == "openrouter" and (
            self.relationship_classification_model == DEFAULT_REFUSELESS_TEXT_MODEL
        ):
            # Backward-compatible default handling: an OpenRouter deployment
            # that never set the classifier keeps the calibrated M3 model
            # instead of inheriting the refuseless default it cannot serve.
            self.relationship_classification_model = "minimax/minimax-m3"

        active_models = active_text_models(self.llm_provider)
        configured_models = (
            ("LLM_DEFAULT_MODEL", self.llm_default_model, REFUSELESS_TEXT_MODELS),
            ("LLM_FALLBACK_MODELS", self.llm_fallback_models, REFUSELESS_TEXT_MODELS),
            ("OPENROUTER_DEFAULT_MODEL", self.openrouter_default_model, SUPPORTED_TEXT_MODELS),
            ("OPENROUTER_FALLBACK_MODELS", self.openrouter_fallback_models, SUPPORTED_TEXT_MODELS),
            (
                "RELATIONSHIP_CLASSIFICATION_MODEL",
                self.relationship_classification_model,
                active_models,
            ),
            ("CLIENT_LLM_ALLOWED_MODELS", self.client_llm_allowed_models, active_models),
        )
        for field_name, raw_value, catalog in configured_models:
            for model in (entry.strip() for entry in raw_value.split(",")):
                if not model:
                    continue
                if model not in catalog:
                    raise ValueError(
                        f"{field_name} must be a supported model for "
                        f"LLM_PROVIDER={self.llm_provider} {sorted(catalog)}; got {model!r}"
                    )
        for field_name, value, catalog in (
            ("LLM_DEFAULT_MODEL", self.llm_default_model, REFUSELESS_TEXT_MODELS),
            ("OPENROUTER_DEFAULT_MODEL", self.openrouter_default_model, SUPPORTED_TEXT_MODELS),
            (
                "RELATIONSHIP_CLASSIFICATION_MODEL",
                self.relationship_classification_model,
                active_models,
            ),
        ):
            if value not in catalog:
                raise ValueError(f"{field_name} must be one supported model {sorted(catalog)}")
        if self.openrouter_vision_model != VISION_MODEL:
            raise ValueError("OPENROUTER_VISION_MODEL must be minimax/minimax-m3")
        if self.openrouter_vision_fallback_models.strip():
            raise ValueError("OPENROUTER_VISION_FALLBACK_MODELS must be empty; M2.7 is text only")
        if self.llm_base_url:
            try:
                parsed = urlparse(self.llm_base_url)
                llm_url_valid = (
                    parsed.scheme in {"http", "https"} and parsed.hostname
                    and parsed.username is None and parsed.password is None
                    and "?" not in self.llm_base_url and "#" not in self.llm_base_url
                    and not any(char.isspace() for char in self.llm_base_url)
                    and "\\" not in self.llm_base_url
                )
            except ValueError:
                llm_url_valid = False
            if not llm_url_valid:
                raise ValueError("LLM_BASE_URL must be an HTTP(S) base URL without userinfo/query/fragment")
        elif self.llm_provider == "refuseless":
            raise ValueError("LLM_BASE_URL is required when LLM_PROVIDER=refuseless")
        if self.vision_base_url:
            try:
                parsed = urlparse(self.vision_base_url)
                port = parsed.port
                valid = (
                    parsed.scheme in {"http", "https"} and parsed.hostname
                    and parsed.username is None and parsed.password is None
                    and "?" not in self.vision_base_url and "#" not in self.vision_base_url
                    and not any(char.isspace() for char in self.vision_base_url)
                    and "\\" not in self.vision_base_url
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("VISION_BASE_URL must be an HTTP(S) base URL without userinfo/query/fragment")
        if self.vision_provider == "custom" and (
            not self.vision_base_url or not self.vision_model.strip() or len(self.vision_model) > 200
        ):
            raise ValueError("custom vision requires VISION_BASE_URL and VISION_MODEL (1-200 characters)")
        return self

    def require_llm_credentials(self) -> None:
        """Fail closed when the text provider has no usable key.

        Called by the processes that call the model (API startup and the
        worker), not at import time. A migration job imports this module to
        reach the database and never calls the provider, so a credential it
        does not use must not stop it: Helm runs pre-upgrade hooks before it
        applies the ExternalSecret that carries the key, and an import-time
        check therefore failed the migration hook of an otherwise valid
        release.
        """
        if self.llm_provider == "refuseless" and not self.llm_api_key.strip():
            raise ValueError("LLM_API_KEY is required when LLM_PROVIDER=refuseless")
        if self.llm_provider == "refuseless" and _is_placeholder_credential(self.llm_api_key):
            raise ValueError("LLM_API_KEY is still the .env.example placeholder value")


settings = Settings()


def make_redis_settings():  # type: ignore[return]
    """Return an ARQ-compatible RedisSettings for the configured Redis backend.

    When REDIS_SENTINEL_HOSTS is set, returns sentinel-aware settings that
    let ARQ (and the underlying redis-py client) automatically discover and
    reconnect to the current primary after a sentinel failover.
    """
    from arq.connections import RedisSettings

    if settings.redis_sentinel_hosts:
        sentinels: list[tuple[str, int]] = []
        for raw_host in settings.redis_sentinel_hosts.split(","):
            entry = raw_host.strip()
            if not entry:
                continue
            host, _, port_str = entry.partition(":")
            sentinels.append((host, int(port_str) if port_str else 26379))
        if not sentinels:
            raise ValueError("REDIS_SENTINEL_HOSTS must include at least one host")
        # redis-py applies these connection kwargs to the discovered primary.
        # Sentinel itself is not password-protected (see chart comments), so
        # the same credentials are not needed for sentinel discovery.
        return RedisSettings(
            host=sentinels,
            sentinel=True,
            sentinel_master=settings.redis_sentinel_master,
            username=settings.redis_username or None,
            password=settings.redis_password or None,
        )
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    if settings.redis_username:
        redis_settings.username = settings.redis_username
    if settings.redis_password:
        redis_settings.password = settings.redis_password
    return redis_settings
