export type GovernanceVerificationState = "unverified" | "verified" | "stale" | "rejected";
export type GovernanceRiskClass = "low" | "moderate" | "high" | "critical";
export type GovernanceCurrentnessState = "unassigned" | "current" | "expired" | "superseded";

export interface ItemGovernance {
  owner_subject: string | null;
  reviewer_subject: string | null;
  verification_state: GovernanceVerificationState | null;
  verified_at: string | null;
  verified_by_subject: string | null;
  verification_deadline: string | null;
  risk_class: GovernanceRiskClass | null;
  supersession_reason: string | null;
  superseded_by_item_id: string | null;
  superseded_at: string | null;
}

export interface Item {
  id: string;
  title: string;
  source_type: string;
  source_url: string | null;
  summary: string | null;
  tags: string[];
  categories: string[];
  status: string;
  raw_content: string | null;
  created_at: string;
  deleted_at?: string | null;
  metadata?: Record<string, unknown>;
  metadata_?: Record<string, unknown>;
  governance?: ItemGovernance | null;
}

export interface ItemListResponse {
  items: Item[];
  total: number;
  page: number;
  per_page: number;
}

export type WebSaveCaptureKind = "webpage" | "social_post" | "media" | "selection_note" | "image";

export interface WebSaveItemSummary {
  id: string;
  title: string;
  source_type: string;
  status: string;
  summary: string | null;
  tags: string[];
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface WebSave {
  id: string;
  item_id: string;
  original_url: string;
  normalized_url: string;
  source_title: string | null;
  source_domain: string | null;
  capture_kind: WebSaveCaptureKind;
  user_tags: string[];
  saved_at: string;
  archived_at: string | null;
  extension_version: string | null;
  metadata: Record<string, unknown>;
  item: WebSaveItemSummary;
}

export interface WebSaveListResponse {
  web_saves: WebSave[];
  total: number;
  page: number;
  per_page: number;
}

export interface JobStatus {
  id?: string;
  job_id: string;
  status: string;
  progress: number;
  error: string | null;
  error_message?: string | null;
  item_id: string | null;
  duplicate_of: string | null;
  recent_progress_events?: JobProgressEvent[];
}

export interface SearchResult {
  item_id: string;
  title: string;
  source_type: string;
  source_url?: string | null;
  score: number;
  summary: string | null;
  chunk_text: string;
  tags?: string[];
  system_tags?: string[];
  semantic_tags?: string[];
  artifact_citation?: ArtifactCitation | null;
  governance?: ItemGovernance | null;
  governance_currentness_state?: GovernanceCurrentnessState;
}

export interface SearchResponse {
  results: SearchResult[];
  total: number;
}

export type MemoryScopeType = "session" | "agent" | "workspace" | "tenant_shared";

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
}

export interface ChatSource {
  item_id: string;
  title: string;
  source_type?: string;
  source_url?: string | null;
  chunk_text: string;
  artifact_citation?: ArtifactCitation | null;
}

export interface ArtifactCitation {
  kind: string;
  thumbnail_url?: string | null;
  caption?: string | null;
  extracted_text?: string[];
  source_url?: string | null;
  source_label?: string | null;
  original_artifact_url?: string | null;
  original_artifact_label?: string | null;
  filename?: string | null;
  media_type?: string | null;
  dimensions?: { width?: number | null; height?: number | null } | null;
  model?: string | null;
  provider?: string | null;
  confidence?: number | null;
  byte_hash?: string | null;
}

export interface ChatResponse {
  response: string;
  sources: ChatSource[];
}

export interface ConversationSummary {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface ConversationMessage {
  id: string;
  conversation_id: string;
  role: "user" | "assistant";
  content: string;
  created_at: string;
}

export interface ConversationDetail extends ConversationSummary {
  messages: ConversationMessage[];
}

export interface GraphNode {
  id: string;
  title: string;
  source_type: string;
  summary?: string | null;
  tags?: string[];
}

export interface GraphEdge {
  source: string;
  target: string;
  relationship: string;
  confidence: number;
}

export interface GraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
  meta?: {
    orphaned_ready_items: number;
  };
}

export interface RelatedItem {
  item_id: string;
  title: string;
  source_type: string;
  relationship: string;
  confidence: number;
}

export interface RelatedItemsResponse {
  relationships: RelatedItem[];
}

export interface StatsResponse {
  total_items: number;
  ready_items: number;
  by_source_type: Record<string, number>;
  indexed_items: number;
  embedding_chunks: number;
  total_embeddings: number;
  orphaned_ready_items: number;
  active_jobs: number;
  feed_count?: number;
}

export interface Feed {
  id: string;
  url: string;
  name: string | null;
  auto_tags: string[];
  poll_interval: number;
  enabled: boolean;
  paused_reason: string | null;
  last_fetched_at: string | null;
  last_error: string | null;
  consecutive_failures: number;
  feed_metadata: {
    feed_title?: string;
    site_url?: string;
    description?: string;
  };
  item_count: number;
  deleted_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface FeedListResponse {
  feeds: Feed[];
  total: number;
}

export interface FeedItemsResponse {
  items: Item[];
  total: number;
}

export interface OPMLImportResponse {
  created: number;
  skipped: number;
  feeds: Feed[];
}

export type SourceSubscriptionStatus = "active" | "paused" | "deleted";
export type SourceSubscriptionEntryStatus = "discovered" | "queued" | "captured" | "skipped" | "failed";

export interface SourceSubscription {
  id: string;
  tenant_id: string;
  provider_type: "youtube_channel";
  source_url: string;
  external_id: string | null;
  external_url: string | null;
  display_name: string | null;
  status: SourceSubscriptionStatus;
  auto_tags: string[];
  poll_interval_seconds: number;
  capture_live_streams: boolean;
  cursor: Record<string, unknown>;
  provider_metadata: Record<string, unknown>;
  last_checked_at: string | null;
  last_discovered_at: string | null;
  last_error: string | null;
  consecutive_failures: number;
  paused_reason: string | null;
  deleted_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface SourceSubscriptionPreview {
  provider_type: "youtube_channel";
  source_url: string;
  external_id: string;
  external_url: string | null;
  display_name: string | null;
  provider_metadata: Record<string, unknown>;
  capture_live_streams: boolean;
  no_backfill: boolean;
  backfill_enabled: boolean;
  backfill_limit: number | null;
  backfill_published_after: string | null;
}

export interface SourceSubscriptionListResponse {
  subscriptions: SourceSubscription[];
  total: number;
}

export interface SourceSubscriptionEntry {
  id: string;
  tenant_id: string;
  subscription_id: string;
  provider_entry_id: string | null;
  source_url: string | null;
  title: string | null;
  published_at: string | null;
  discovered_at: string;
  status: SourceSubscriptionEntryStatus;
  skip_reason: string | null;
  error_message: string | null;
  item_id: string | null;
  job_id: string | null;
  queued_at: string | null;
  captured_at: string | null;
  skipped_at: string | null;
  failed_at: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
}

export interface SourceSubscriptionEntryListResponse {
  entries: SourceSubscriptionEntry[];
  total: number;
}

export interface PalaceStateBanner {
  kind: "redirected" | "conflict" | "fallback" | "stale" | "indexing";
  message: string;
  detail?: string | null;
}

export interface PalaceSectionFreshness {
  status: "fresh" | "stale" | "indexing" | "redirected";
  generation: number;
  target_generation: number;
  message: string;
}

export interface PalaceRoomSummary {
  id: string;
  wing_id: string;
  name: string;
  stable_key: string;
  state: "active" | "redirected" | "merged";
  item_count: number;
  summary: string | null;
  membership_status: PalaceSectionFreshness;
  snapshot_status: PalaceSectionFreshness;
  tunnel_status: PalaceSectionFreshness;
  redirect_room_id: string | null;
}

export interface PalaceWingSummary {
  id: string;
  slug: string;
  name: string;
  room_count: number;
  item_count: number;
  rooms: PalaceRoomSummary[];
}

export interface PalaceRunSummary {
  id: string;
  status: "queued" | "routing" | "snapshotting" | "tunneling" | "completed" | "failed";
  triggered_by: string;
  requested_generation: number;
  applied_generation: number;
  attempt: number;
  error_message?: string | null;
  started_at: string;
  completed_at?: string | null;
}

export interface PalaceSyncSource {
  id: string;
  name: string;
  root_path: string;
  source_kind: "folder" | "repo" | "s3";
  credential_type: "none" | "github_pat" | "deployment_github_pat" | "ssh_key";
  has_stored_credential: boolean;
  status: "active" | "disabled";
  disabled_at?: string | null;
  disabled_reason?: string | null;
  scan_interval_seconds: number;
  allowed_extensions?: string[];
  bucket?: string | null;
  prefix?: string | null;
  endpoint_url?: string | null;
  region?: string | null;
  force_path_style?: boolean;
  last_synced_at?: string | null;
  last_error?: string | null;
  target_kind?: "rooms" | "canon";
  canon_section_default?: string;
  canon_room_id?: string | null;
  canon_owns_pages?: boolean;
}

export interface CanonSyncBinding {
  id: string;
  name: string;
  root_path: string;
  source_kind: "folder" | "repo" | "s3";
  status: "active" | "disabled";
  scan_interval_seconds: number;
  canon_section_default: string;
  canon_room_id?: string | null;
  canon_owns_pages: boolean;
  last_synced_at?: string | null;
  last_error?: string | null;
  latest_run?: CanonSyncRun | null;
}

export interface CanonSyncWebhook {
  token: string;
  secret: string;
  path: string;
  registered: boolean;
  hint: string;
}

export interface CanonConflictPair {
  path: string;
  slug: string;
  commit_sha?: string | null;
  file_hash?: string | null;
  repo_text: string;
  page_text: string;
  page_status: string;
  missing: boolean;
  truncated: boolean;
}

export interface PalaceSyncRun {
  id: string;
  sync_source_id: string;
  sync_source_name: string;
  status: "queued" | "running" | "completed" | "failed";
  triggered_by: string;
  files_seen: number;
  files_changed: number;
  files_skipped: number;
  items_created: number;
  items_updated: number;
  items_failed: number;
  generation: number;
  error_message?: string | null;
  started_at: string;
  completed_at?: string | null;
}

export interface PalaceSyncSourceDeleteResponse {
  deleted: boolean;
  items_deactivated: number;
  sync_source_id?: string | null;
  sync_source_name?: string | null;
  status: "active" | "disabled";
}

export interface PalaceOverview {
  tenant_id: string;
  dirty_generation: number;
  indexed_generation: number;
  backlog_generation: number;
  active_palace_run?: PalaceRunSummary | null;
  latest_sync_runs: PalaceSyncRun[];
  state_banner?: PalaceStateBanner | null;
  wings: PalaceWingSummary[];
}

export interface PalaceRepresentativeItem {
  item_id: string;
  title: string;
  source_type: string;
  summary?: string | null;
  membership_source: "auto" | "pinned";
  pinned: boolean;
}

export interface PalaceTunnelSummary {
  room_id: string;
  room_name: string;
  strength: number;
  tunnel_type: string;
}

export interface PalaceMembershipDetail {
  item_id: string;
  title: string;
  source_type: string;
  summary?: string | null;
  membership_source: "auto" | "pinned";
  membership_kind: string;
  pinned: boolean;
}

export interface PalaceRoomDetail {
  room: PalaceRoomSummary;
  wing_name: string;
  banner?: PalaceStateBanner | null;
  representative_items: PalaceRepresentativeItem[];
  tunnels: PalaceTunnelSummary[];
  memberships: PalaceMembershipDetail[];
  redirect_target?: PalaceRoomSummary | null;
}

export interface PalaceTraceStep {
  title: string;
  detail: string;
}

export interface PalaceRankingTraceResult {
  rank: number;
  item_id?: string | null;
  source_type?: string | null;
  artifact_provenance_type?: string | null;
  artifact_provenance_label?: string | null;
  derived_artifact_keys?: string[];
  retrieved_scope_type?: string | null;
  retrieved_scope_key?: string | null;
  retrieved_scope_label?: string | null;
  base_score?: number | null;
  adjusted_score?: number | null;
  adjustments?: Record<string, number>;
}

export interface PalaceRankingTrace {
  route: string;
  query_intent?: string | null;
  candidate_count?: number | null;
  result_count: number;
  routing: Record<string, unknown>;
  results: PalaceRankingTraceResult[];
}

export interface PalaceRetrieveTrace {
  status_banner?: PalaceStateBanner | null;
  requested_scope_type: MemoryScopeType;
  requested_scope_key?: string | null;
  selected_wing?: string | null;
  candidate_rooms: string[];
  expanded_rooms: string[];
  fallback_used: boolean;
  completeness_warning?: string | null;
  steps: PalaceTraceStep[];
  ranking_traces: PalaceRankingTrace[];
}

export interface PalaceRetrieveResponse {
  routed_room_id?: string | null;
  redirected_from_room_id?: string | null;
  trace: PalaceRetrieveTrace;
  results: SearchResult[];
  total: number;
}

export interface PalaceMemoryJobScope {
  type: MemoryScopeType;
  key?: string | null;
}

export type PalaceSourceResourceFreshness = "current" | "due" | "stale" | "unreachable" | "gone" | "unknown";
export type PalaceSourceResourceStatus = "active" | "unreachable" | "gone" | "paused";
export type PalaceSourceRefreshPolicy = "manual" | "interval" | "adaptive";

export interface PalaceSourceResourceSummary {
  id: string;
  kind: "http";
  canonical_url: string;
  freshness: PalaceSourceResourceFreshness;
  status: PalaceSourceResourceStatus;
  refresh_policy: PalaceSourceRefreshPolicy;
  refresh_slo_seconds: number;
  last_http_status: number | null;
  has_etag: boolean;
  has_last_modified: boolean;
  consecutive_failures: number;
  robots_decision: string | null;
  robots_cached_at: string | null;
  published_at: string | null;
  captured_at: string | null;
  last_verified_at: string | null;
  content_changed_at: string | null;
  last_checked_at: string | null;
  last_success_at: string | null;
  next_due_at: string | null;
  backoff_until: string | null;
  current_source_record_id: string | null;
  last_successful_source_record_id: string | null;
}

export interface PalaceSourceResourceAliasSummary {
  id: string;
  signal: "submitted" | "final" | "canonical";
  decision: "accepted" | "rejected" | "conflict";
  normalized_url: string;
  final_url: string | null;
  canonical_signal_url: string | null;
  observed_at: string;
}

export interface PalaceSourceResourceDetail extends PalaceSourceResourceSummary {
  aliases: PalaceSourceResourceAliasSummary[];
  audit_events: PalaceSourceResourceAuditSummary[];
}

export interface PalaceSourceResourceAuditSummary {
  id: string;
  event_kind: string;
  previous_status: string | null;
  next_status: string | null;
  previous_refresh_policy: string | null;
  next_refresh_policy: string | null;
  recorded_at: string;
}

export interface PalaceSourceResourceListResponse {
  resources: PalaceSourceResourceSummary[];
  total: number;
}

export interface PalaceSourceResourceActionResponse {
  resource: PalaceSourceResourceSummary;
  action: "paused" | "resumed" | "refresh_requested" | "restored";
}

export interface PalaceMemoryJobSummary {
  job_id: string;
  title: string;
  status: string;
  scope: PalaceMemoryJobScope;
  accepted_as?: "canonical" | "legacy_artifact" | null;
  retriable: boolean;
  source?: string | null;
  error_message?: string | null;
  created_at: string;
  completed_at?: string | null;
  recent_progress_events: JobProgressEvent[];
}

export interface JobProgressEvent {
  phase: string;
  status: string;
  progress?: number | null;
  message?: string | null;
  metadata_?: Record<string, unknown> | null;
  created_at: string;
}

export interface PalaceMemoryHealthSummary {
  queued: number;
  processing: number;
  failed: number;
  retryable: number;
  recent_jobs: PalaceMemoryJobSummary[];
}

export interface PalaceWebhookJobSummary {
  job_id: string;
  title: string;
  job_type: string;
  status: string;
  terminal: boolean;
  error_message?: string | null;
  created_at: string;
  completed_at?: string | null;
}

export interface PalaceWebhookHealthSummary {
  configured: number;
  pending: number;
  terminal: number;
  failed_jobs: number;
  retryable_jobs: number;
  recent_jobs: PalaceWebhookJobSummary[];
}

export interface PalaceTemporalFactSummary {
  id: string;
  source_item_id: string;
  source_item_title: string;
  subject: string;
  predicate: string;
  object_text: string;
  confidence: number;
  status: "active" | "superseded";
  valid_from?: string | null;
  valid_to?: string | null;
  extracted_at: string;
  superseded_at?: string | null;
}

export interface PalaceFactRegistrySummary {
  active: number;
  superseded: number;
  distinct_sources: number;
  last_extracted_at?: string | null;
  recent_facts: PalaceTemporalFactSummary[];
}

export interface PalaceDiaryRollupStatus {
  title: string;
  scope_type: "session" | "agent" | "workspace";
  scope_key?: string | null;
  day: string;
  updated_at: string;
  source_count: number;
  stale: boolean;
}

export interface PalaceDiaryRollupSummary {
  fresh: number;
  stale: number;
  expected_through_day?: string | null;
  last_refreshed_at?: string | null;
  recent_rollups: PalaceDiaryRollupStatus[];
}

export interface PalaceWakeupBriefStatus {
  title: string;
  scope_type: "tenant" | "wing";
  scope_key?: string | null;
  generation: number;
  updated_at: string;
  room_count: number;
  diary_count: number;
  fact_count: number;
  stale: boolean;
}

export interface PalaceWakeupBriefSummary {
  fresh: number;
  stale: number;
  generated_for_day?: string | null;
  last_refreshed_at?: string | null;
  recent_briefs: PalaceWakeupBriefStatus[];
}

export interface PalaceSourceTrustWarning {
  state:
    | "source_backed"
    | "curated_memory"
    | "generated_unpromoted"
    | "stale_source"
    | "source_missing"
    | "policy_limited"
    | "unknown";
  warning: string;
  count: number;
}

export interface PalaceSourceTrustHealthSummary {
  status: "ready" | "empty" | "error";
  total_contexts: number;
  source_backed: number;
  generated_unpromoted: number;
  stale_missing: number;
  policy_limited: number;
  unknown: number;
  recent_warnings: PalaceSourceTrustWarning[];
  error_message?: string | null;
}

export interface PalaceArtifactSectionHealth {
  fresh: number;
  stale: number;
}

export interface PalaceRoomArtifactBlocker {
  room_id: string;
  room_name: string;
  room_stable_key: string;
  wing_name?: string | null;
  membership_generation: number;
  closet_generation: number;
  snapshot_generation: number;
  tunnel_generation: number;
}

export interface PalaceRoomArtifactHealthSummary {
  target_generation: number;
  active_rooms: number;
  blocked_rooms: number;
  blocked_room_samples: PalaceRoomArtifactBlocker[];
  closets: PalaceArtifactSectionHealth;
  snapshots: PalaceArtifactSectionHealth;
  tunnels: PalaceArtifactSectionHealth;
}

export interface PalaceConsolidationCandidate {
  room_id: string;
  room_name: string;
  room_stable_key: string;
  candidate_room_id: string;
  candidate_room_name: string;
  candidate_stable_key: string;
  wing_id: string;
  wing_name: string;
  score: number;
  reasons: string[];
  shared_tags: string[];
  shared_drawer_item_ids: string[];
}

export interface PalaceConsolidationSummary {
  candidate_count: number;
  candidates: PalaceConsolidationCandidate[];
  evaluated_rooms: number;
  total_rooms: number;
  truncated: boolean;
}

export type PalaceRoomComparisonClassification =
  | "likely_duplicate"
  | "related_but_separate"
  | "keep_separate"
  | "wing_placement_review"
  | "insufficient_evidence";
export type PalaceRoomComparisonSectionStatus = "fresh" | "stale";

export interface PalaceRoomComparisonIdentity {
  id: string;
  name: string;
  stable_key: string;
  slug: string;
  wing_id: string;
  wing_name: string;
  state: string;
  redirect_room_id: string | null;
  lineage_parent_room_id: string | null;
}

export interface PalaceRoomComparisonFreshness {
  membership_generation: number;
  closet_generation: number;
  snapshot_generation: number;
  tunnel_generation: number;
  membership_status: PalaceRoomComparisonSectionStatus;
  closet_status: PalaceRoomComparisonSectionStatus;
  snapshot_status: PalaceRoomComparisonSectionStatus;
  tunnel_status: PalaceRoomComparisonSectionStatus;
}

export interface PalaceRoomComparisonEvidence {
  logical_item_ids: string[];
  membership_item_ids: string[];
  membership_row_count: number;
  automatic_membership_count: number;
  pinned_membership_count: number;
  tags: string[];
  tunnel_count: number;
  freshness: PalaceRoomComparisonFreshness;
}

export interface PalaceRoomComparisonTunnel {
  source_room_id: string;
  target_room_id: string;
  tunnel_type: string;
  strength: number;
  activation_count: number;
  stability: number;
}

export interface PalaceSelectedRoomComparison {
  rooms: PalaceRoomComparisonIdentity[];
  evidence: PalaceRoomComparisonEvidence[];
  exact_name_match: boolean;
  normalized_name_match: boolean;
  shared_logical_item_ids: string[];
  shared_membership_item_ids: string[];
  shared_tags: string[];
  tunnels: PalaceRoomComparisonTunnel[];
  score: number;
  reasons: string[];
  cross_wing: boolean;
  classification: PalaceRoomComparisonClassification;
  warnings: string[];
  scan_bounds: PalaceConsolidationSummary;
  evidence_signature: string;
}

export interface PalaceRoomClusterReview extends PalaceConsolidationSummary {
  response_version: "room-cluster-review/v1";
  evidence_signature: string;
  generated_at: string;
  warnings: string[];
  selected_comparison: PalaceSelectedRoomComparison | null;
}

export interface PalaceWorkerQueueMetrics {
  key: string;
  label: string;
  queue_name: string;
  functions: string[];
  queued_depth: number;
  deferred_depth: number;
  oldest_queued_age_seconds?: number | null;
  worker_concurrency?: number | null;
  worker_queue_depth?: number | null;
  db_queued_depth?: number | null;
  db_processing_depth?: number | null;
  oldest_db_queued_age_seconds?: number | null;
  queued_tenant_count?: number | null;
  processing_tenant_count?: number | null;
  max_queued_per_tenant?: number | null;
  max_processing_per_tenant?: number | null;
  recent_completed: number;
  recent_failed: number;
  recent_timeout_count: number;
  recent_avg_latency_seconds?: number | null;
  unexpected_function_count: number;
  unexpected_functions: string[];
  tenant_pressure: Array<{
    rank: number;
    queued_depth: number;
    processing_depth: number;
    oldest_queued_age_seconds?: number | null;
    recent_failed: number;
    recent_timeout_count: number;
  }>;
  telemetry_error?: string | null;
}

export interface PalaceWorkerBackpressureSummary {
  generated_at: string;
  queues: PalaceWorkerQueueMetrics[];
}

export interface PalaceMcpActivityEvent {
  id: string;
  client_name: string;
  client_key: string;
  operation: string;
  required_scope?: string | null;
  status: string;
  latency_ms?: number | null;
  error_class?: string | null;
  params_summary: Record<string, unknown>;
  created_at: string;
}

export interface PalaceMcpActivitySummary {
  registered_clients: number;
  recent_success: number;
  recent_error: number;
  recent_denied: number;
  recent_events: PalaceMcpActivityEvent[];
}

export type McpOperationScope =
  | "read"
  | "write"
  | "memory:promote_shared"
  | "write:agent"
  | "write:workspace"
  | "write:session"
  | "admin"
  | "local_only"
  | "destructive_prohibited"
  | "capture:write"
  | "capture:job:read";

export interface McpOAuthScopeDefinition {
  value: McpOperationScope;
  label: string;
  description: string;
  category: string;
}

export interface McpOAuthClientSummary {
  id: string;
  tenant_id: string;
  client_key: string;
  display_name: string;
  allowed_scopes: McpOperationScope[];
  metadata: Record<string, unknown>;
  token_ttl_seconds: number;
  created_at?: string | null;
  last_seen_at?: string | null;
  request_count: number;
  success_count: number;
  denied_count: number;
  error_count: number;
  last_request_at?: string | null;
  revoked_at?: string | null;
}

export interface McpClientConfigSnippets {
  codex_stdio_toml: string;
  http_oauth_toml: string;
  oauth_token_command: string;
  legacy_api_key_toml: string;
  secret_handling_note: string;
}

export interface McpOAuthClientListResponse {
  tenant_id: string;
  clients: McpOAuthClientSummary[];
  config_snippets: McpClientConfigSnippets;
  scope_catalog: McpOAuthScopeDefinition[];
}

export interface McpOAuthClientRegisterResponse {
  tenant_id: string;
  client: McpOAuthClientSummary;
  client_secret: string;
  config_snippets?: McpClientConfigSnippets | null;
}

export interface BrowserExtensionPairingKey {
  pairing_key: string;
  tenant_id: string;
  purpose: "browser_extension_token";
  expires_at: string;
  expires_in: number;
}

export interface McpOAuthGrantSummary {
  id: string;
  client_id: string;
  client_key: string;
  client_name: string;
  resource: string;
  scopes: McpOperationScope[];
  agent_scope_keys: string[];
  workspace_scope_keys: string[];
  authorized_by: string;
  revoked_at?: string | null;
}

export interface McpOAuthGrantListResponse {
  tenant_id: string;
  grants: McpOAuthGrantSummary[];
}

export interface McpOAuthGrantRevokeResponse {
  tenant_id: string;
  grant: McpOAuthGrantSummary;
  revoked: boolean;
}

export type CandidateArtifactStatus =
  | "draft"
  | "needs_source"
  | "reviewable"
  | "promoted"
  | "proposed"
  | "approved"
  | "rejected"
  | "stale"
  | "deprecated"
  | "superseded";

export interface CandidateCurationArtifact {
  id: string;
  tenant_id: string;
  artifact_kind: string;
  target_runtime: string;
  target_surface: string;
  status: CandidateArtifactStatus;
  source_item_ids: string[];
  source_digests: Record<string, string>;
  source_resource_id: string | null;
  previous_source_record_id: string | null;
  current_source_record_id: string | null;
  affected_item_ids: string[];
  affected_claim_ids: string[];
  evidence_diff: {
    format?: string;
    diff?: string;
    truncated?: boolean;
    previous?: { source_record_id?: string; source_version?: string; content_hash?: string };
    current?: { source_record_id?: string; source_version?: string; content_hash?: string };
  };
  dedupe_key: string | null;
  candidate_body: string;
  privacy_review: Record<string, unknown>;
  eval_summary: Record<string, unknown>;
  approval: Record<string, unknown>;
  metadata: Record<string, unknown>;
  promotion_state: string;
  source_support_level: string;
  advisory_generated_context: boolean;
  promoted_source_backed: boolean;
  supersedes_artifact_id: string | null;
  superseded_by_artifact_id: string | null;
  deprecated_reason: string | null;
  created_at: string;
  updated_at: string;
  approved_at: string | null;
  deprecated_at: string | null;
}

export type ReviewInboxAction = "accept" | "reject" | "pin" | "defer" | "reopen";

export interface ReviewInboxItem {
  artifact: CandidateCurationArtifact;
  suggested_action: string;
  confidence: number | null;
  source_count: number;
  freshness: "fresh" | "stale" | "conflicting" | "needs_source";
  affected_scope: string;
  pinned: boolean;
  deferred: boolean;
  reversible_actions: string[];
}

export interface ReviewInboxSummary {
  total: number;
  needs_source: number;
  conflicting: number;
  stale: number;
  pinned: number;
  deferred: number;
}

export interface ReviewInboxResponse {
  items: ReviewInboxItem[];
  summary: ReviewInboxSummary;
}

export interface ReviewInboxActionResponse {
  action: ReviewInboxAction;
  artifacts: CandidateCurationArtifact[];
  updated: number;
}

export interface McpOAuthClientRevokeResponse {
  tenant_id: string;
  client: McpOAuthClientSummary;
  revoked: boolean;
}

export interface McpOAuthAuthorizationInteraction {
  client_name: string;
  tenant_id: string;
  resource: string;
  scopes: string[];
  agent_scope_keys: string[];
  workspace_scope_keys: string[];
  all_memory_scopes: boolean;
  expires_at: string;
}

export interface MemoryJobResponse {
  job_id: string;
  status: string;
  error_message?: string | null;
  duplicate_of?: string | null;
  completed_at?: string | null;
}

export interface PalaceControlTower {
  tenant_id: string;
  dirty_generation: number;
  indexed_generation: number;
  backlog_generation: number;
  active_palace_run?: PalaceRunSummary | null;
  room_artifacts: PalaceRoomArtifactHealthSummary;
  consolidation: PalaceConsolidationSummary;
  worker_backpressure?: PalaceWorkerBackpressureSummary | null;
  mcp_activity: PalaceMcpActivitySummary;
  memory_health: PalaceMemoryHealthSummary;
  webhook_health: PalaceWebhookHealthSummary;
  fact_registry: PalaceFactRegistrySummary;
  diary_rollups: PalaceDiaryRollupSummary;
  wakeup_briefs: PalaceWakeupBriefSummary;
  source_trust_health: PalaceSourceTrustHealthSummary;
  sync_sources: PalaceSyncSource[];
  sync_runs: PalaceSyncRun[];
  palace_runs: PalaceRunSummary[];
  build_elapsed_ms?: number | null;
  section_timings_ms: Record<string, number>;
}

// --- Canon ---------------------------------------------------------------
//
// Canon is human-authored and authoritative. It is not a snapshot: a snapshot is
// derived from captured items and can be regenerated, a canon page is written and
// can only be ratified or edited by a person. The two are never merged in the UI.

export type CanonSection =
  | "identity"
  | "rules"
  | "glossary"
  | "runbook"
  | "charter"
  | "faq"
  | "reference";

export type CanonStatus = "draft" | "published" | "archived";

export interface CanonPage {
  slug: string;
  title: string;
  summary: string;
  section: CanonSection;
  status: CanonStatus;
  room_id: string | null;
  parent_slug: string | null;
  priority: number;
  pinned_in_digest: boolean;
  char_count: number;
  /** Present on a detail or write response; omitted from a list. */
  body?: string | null;
  revision_count: number;
  created_by_subject: string | null;
  updated_by_subject: string | null;
  last_confirmed_generation: number;
  last_confirmed_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface CanonPageListResponse {
  pages: CanonPage[];
  total: number;
  limit: number;
  offset: number;
}

export interface CanonRevision {
  revision: number;
  summary: string;
  change_note: string | null;
  created_by_subject: string | null;
  created_at: string | null;
  body_md: string;
}

export interface CanonRevisionListResponse {
  slug: string;
  revisions: CanonRevision[];
  total: number;
}

export interface CanonWriteResponse {
  page: CanonPage;
  revision: number;
  embedded: boolean;
}

export interface CanonDigest {
  text: string;
  char_count: number;
  page_count: number;
  truncated: boolean;
  next: string | null;
}

export interface CanonSearchHit {
  slug: string;
  section: CanonSection;
  summary: string;
  snippet: string;
  score: number;
  truncated: boolean;
}

export interface CanonSearchResponse {
  query: string;
  hits: CanonSearchHit[];
  total: number;
}

// --- Canon folder import --------------------------------------------------
// Phase A returns a plan and a content-addressed plan_id. Phase B re-uploads the
// same folder with that id, so a commit can never apply a plan the operator did
// not see.

export type CanonImportAction = "create" | "update" | "skip-unchanged" | "conflict";

export interface CanonImportFile {
  path: string;
  slug: string;
  title: string;
  section: CanonSection;
  action: CanonImportAction;
  content_hash: string;
  existing_status: string | null;
  reason: string;
}

export interface CanonImportPlan {
  plan_id: string;
  files: CanonImportFile[];
  counts: Record<string, number>;
}

export interface CanonImportResult {
  slug: string;
  action: "created" | "updated" | "skipped" | "renamed";
  new_slug: string | null;
}

export interface CanonImportCommitResponse {
  results: CanonImportResult[];
  applied: number;
  skipped: number;
}

// --- Canon drift ----------------------------------------------------------
// Detection is the machine's half; ratification is the human's. A page can be
// drift-suspected (the room moved past what was confirmed) or stale (published
// and never ratified at all), and the two read differently on purpose.

export type CanonDriftState = "none" | "drift-suspected" | "stale";

export interface CanonDriftPage {
  slug: string;
  title: string;
  room_id: string;
  room_slug: string;
  state: CanonDriftState;
  confirmed_generation: number;
  current_generation: number;
  new_memberships: number;
  artifact_id: string | null;
  reason: string;
}

export interface CanonDriftList {
  pages: CanonDriftPage[];
  counts: Record<string, number>;
}

export interface CanonDriftDetectResponse {
  evaluated: number;
  created: number;
  deduplicated: number;
  counts: Record<string, number>;
}

/** One sync run, as the Canon route reads it. Counts are what the run did. */
export interface CanonSyncRun {
  id: string;
  sync_source_id: string;
  status: string;
  triggered_by: string;
  commit_sha: string | null;
  started_at: string;
  completed_at: string | null;
  files_seen: number;
  files_changed: number;
  files_skipped: number;
  pages_created: number;
  pages_updated: number;
  pages_archived: number;
  pages_conflicted: number;
  error_message: string | null;
}

/**
 * One path in a run. `action` is what the run took at the time, recorded then
 * and never recomputed, so a page a person later edits does not retroactively
 * read as "written by the repo".
 */
export interface CanonSyncFile {
  relative_path: string;
  page_slug: string | null;
  action: string | null;
  status: string;
  last_error: string | null;
}

export interface CanonSyncRunDetail extends CanonSyncRun {
  files: CanonSyncFile[];
}

export interface CanonSyncRunList {
  runs: CanonSyncRun[];
  limit: number;
}
