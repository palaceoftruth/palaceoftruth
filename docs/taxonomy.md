# Taxonomy

Palace labels every item in three layers. The model may propose; the vocabulary
decides.

The taxonomy ships dark. No tenant has a `tenant_taxonomy_settings` row after an
upgrade, so the tagger keeps writing free tags until an operator enables the
tenant. See [Enable a tenant](#enable-a-tenant).

## The three layers

| Layer | Content | Writer |
|---|---|---|
| Placement | wing and room | the placement rule (`_decide_placement`) |
| Topic | canonical topic tags | the constrained tagger and the vocabulary import |
| Provenance | scope, source, trust, status tags | deterministic code, never a model |

Provenance tags (`scope-*`, `agent-*`, `nist-*`, `source-*`, `status-*` and the
other operational tags in `app/services/palace.py`) are excluded from the
subject-tag signal. They are written by Palace code and stamped, so they never
need the vocabulary.

## Vocabulary

Three tables, added by migration `076_taxonomy_catalog` (later amended by
`077_taxonomy_shadow_mode` and `079_tag_term_placement`):

- **`tag_terms`** — one row per tenant, kind and term key. `term_key` is the
  exact string stored in `items.tags`; `label` is the display form. A rename
  changes `label`, never a stored tag. `status` is `active`, `deprecated` or
  `merged`. `merged_into_id` points at the survivor and is set only for
  `merged` terms. `wing_name` and `room_name` hold the catalog placement pair
  for a term, both or neither.
- **`tag_aliases`** — a non-canonical spelling that resolves to one term. One
  alias resolves to one term per tenant.
- **`tenant_taxonomy_settings`** — the per-tenant switch and thresholds.
  `enabled` defaults to `false`. `shadow_mode` records the constrained set
  beside the free tags without changing what is stored. The defaults are
  `placement_confidence_threshold = 0.6`,
  `room_reuse_similarity_threshold = 0.82`, and `inbox_room_stable_key =
  'general:inbox'`.

Term keys are normalized to lowercase, trimmed and whitespace-collapsed. They
are not slugified: the key must equal the tag string, and real tags include
spaces and punctuation such as `10-delta put`.

### Status, alias and merge rules

- **Active** terms are offered to the tagger and resolve from filters.
- **Deprecated** terms stay resolvable and keep their tag on items. They are
  not offered to the tagger.
- **Merged** terms keep `merged_into_id` as the replaced-by record. The merged
  key still resolves to the survivor, so an item tagged before the merge keeps
  working and filters for the old key reach the survivor's items.
- An alias resolves to its term everywhere: the tagger constraint, placement
  catalog lookups, and search filters.
- **Terms are deprecated and merged, never deleted.** The vocabulary API has no
  delete route. A key that appears on an old item must always resolve.

### Vocabulary API

Routes live under `/api/v1/taxonomy`:

- `GET /terms` — list terms with their aliases and merged-into key. Any
  principal with the read capability may call it, so an agent can read the list
  before it tags.
- `POST /terms` — create a term.
- `PATCH /terms/{term_id}` — change `label` or `status`.
- `POST /terms/{term_id}/merge` with `{"target_id": "<uuid>"}` — merge a term
  into another. The target becomes the survivor.
- `POST /terms/{term_id}/aliases` with `{"alias_key": "..."}` — add an alias.
- `POST /terms/import/preview` with `{"terms": [...]}` — plan an import and
  return a `plan_id`. Nothing is written.
- `POST /terms/import/commit` with `{"plan_id": "...", "terms": [...]}` —
  apply a previewed import in one transaction. A stale or unquoted plan is
  refused with 409.

An import term carries `term_key`, optional `label`, optional `kind`
(`tag`/`category`), optional `aliases`, and the optional catalog pair `wing`
and `room` (give both or neither).

Every write route requires a human session. `require_human_author` runs before
the capability check, so an agent with a write grant receives
`403 taxonomy_human_author_only`. An agent may read the list and propose terms;
only a human may change it.

## Tagging with the vocabulary

`app/services/tag_vocabulary.py` is the read side at generation time:

- `load_vocabulary` returns the tenant's active terms, labels and aliases when
  `enabled` is true and the vocabulary has terms. A tenant with no row, or a
  row with `enabled = false`, keeps free tags.
- `constrain` maps the model's answers onto the list. Terms outside the
  vocabulary do not enter `items.tags`; they are recorded for review.
- `taxonomy_record` writes the outcome to `items.metadata.taxonomy`: `mode`
  (`shadow` or `canonical`), `confidence`, `abstained`, `mapped`, `unmapped`,
  and, in shadow mode, the `shadow` diff between the free and the constrained
  set.
- In **shadow mode**, the free tags stay on the item and the constrained set is
  recorded beside them, so ranking does not change. With shadow off, the
  constrained set is what remains on the item.

The vocabulary read fails open: a catalog read that cannot complete logs a
warning and returns the pre-taxonomy behaviour (free tags) instead of failing
the item.

## Placement

`_decide_placement` scores one placement. A title never decides a room: the old
first-three-title-words fallback is gone.

Precedence, highest confidence first:

1. **Explicit placement** — `metadata.palace.wing` and/or `room` (`POST /items`,
   `PATCH /items/{id}`, or the MCP remember `placement` object). Confidence
   1.0, reason `explicit`. An explicit placement wins at any threshold.
2. **NIST publication** — a NIST publication item. Confidence 0.95, reason
   `nist`.
3. **Sync path** — the folder path under the sync root. Confidence 0.9, reason
   `sync-path`. A dated folder (`2026`, `2026-12`, `2026-12-11`) collapses into
   the wing's `Daily` room (reason `sync-path-daily`), so daily artifacts do not
   create one room per day.
4. **Catalog term** — the first canonical tag or category that carries a
   `wing_name`/`room_name` pair on its `tag_terms` row. Confidence 0.85,
   reason `catalog`.
5. **Agent provenance** — an `agent-<writer>` tag for a known writer lands in
   `AI & Agents / <Writer>`. Confidence 0.8, reason `provenance-agent`.
6. **Inbox** — nothing else matched. Confidence 0.0, reason `no-catalog-match`
   (or `inbox` when no catalog was loaded).

When a decision scores below the tenant's confidence threshold it lands in
**General / Inbox** (stable key `general:inbox`), with the score kept and the
reason prefixed `below-threshold:`. An Inbox item keeps its tags. A miss costs
recall on one item. It does not create a room nobody will find again.

Rooms are reused before they are created: a room in the same wing whose slug is
within the tenant's reuse similarity is the target, and a `room-reuse` event
records both slugs and the ratio. Inbox is never a reuse target. Canon pages
are not routed at all.

Routing writes `confidence` and `placement_reason` onto `room_memberships`.
When the tenant's `shadow_mode` is true, routing records a placement proposal
in `placement_proposals` instead and moves nothing. `GET
/api/v1/taxonomy/placement-proposals` returns the proposal count, pairs,
reasons, the latest update time and the shadow switch.

## Retrieval

- **Tag filters** resolve through the vocabulary. A filter for an alias or a
  merged key reaches the items that carry the canonical key. With
  `tags_mode="any"` each requested key contributes its canonical key too; with
  `tags_mode="all"` only canonical keys are compared.
- **Canonical scoring** adds a 0.02 bonus when a candidate's tag is both an
  authority tag and a canonical vocabulary term. A canonical topic term alone
  earns no bonus: every item is about something.
- **Room and wing filters** are hard constraints. They accept a name, a slug or
  the stable key (`wing:room`) and are available on the search API and on the
  MCP search tool (`room`, `wing`).
- **MCP**: `list_taxonomy` returns the tenant's vocabulary; memory writes
  accept `placement: {"wing": "...", "room": "..."}`.

## Eval gate

`backend/scripts/palace_eval.py` scores the fixture
`backend/tests/fixtures/palace_eval_fixture.json` with the shipped placement
helpers. Every query must declare `expected_wing` and `expected_room`; a query
without both fails the run. The report prints flat, palace and routing
accuracy, the delta, tag coverage, and new rooms per 100 items.

```bash
cd backend
uv run --frozen --python 3.12 python scripts/palace_eval.py
```

The thresholds live in `backend/tests/fixtures/palace_eval_baseline.json`, with
a short reason for each number. Palace, routing and tag coverage are floors;
new rooms per 100 items is a ceiling. The script exits 1 on a regression and 0
on a clean run. CI runs the same command as the `Run Palace placement eval
gate` step in the `backend-fast` lane, so a regression fails the build.

To gate a changed fixture, point at it explicitly:

```bash
uv run --frozen --python 3.12 python scripts/palace_eval.py --fixture path/to/fixture.json --baseline path/to/baseline.json
```

## Operator command: the backfill

The vocabulary backfill is an operator command, not a migration. The Helm
migration Job has a 300 second deadline; a full corpus takes hours.

Run it from a repository checkout with the backend environment installed:

```bash
cd backend && uv sync --frozen && cd ..
export DATABASE_URL="postgresql+asyncpg://palace:***@localhost:5432/palaceoftruth"
backend/.venv/bin/python scripts/backfill_taxonomy.py run --tenant-id default --mode both --limit 500
```

That is a dry run. It reports the candidate count, the measured input tokens,
the cost, the remaining candidates, the ETA, and the terms the model produced
that the vocabulary does not carry. It writes none of them into `items.tags`;
unmapped terms go to the review file (default
`out/taxonomy_unmapped_review.csv`).

Write the changes, then resume the same run until it drains:

```bash
backend/.venv/bin/python scripts/backfill_taxonomy.py run --tenant-id default --mode both --limit 500 --write
backend/.venv/bin/python scripts/backfill_taxonomy.py resume --tenant-id default --run-id <uuid> --write
backend/.venv/bin/python scripts/backfill_taxonomy.py status --tenant-id default --run-id <uuid>
backend/.venv/bin/python scripts/backfill_taxonomy.py pause  --tenant-id default --run-id <uuid>
```

- `--mode tags` writes tags only, `--mode placement` writes room memberships
  only, `--mode both` does both.
- `--write` is required to persist anything. Without it every run is a dry run.
- The run row in `taxonomy_backfill_runs` is the resume point. A crashed or
  paused run continues from its cursor. A lease stops two operators running at
  once; the second owner gets `LeaseHeld`.
- Tags are additive: an existing tag is never removed or replaced. Only
  canonical terms are added, and every written set carries the `tag-scheme:v2`
  stamp so a migrated item is separable from an old one.
- Exit codes: `0` success, `1` the run finished with failures, `2` the run
  could not start.

## Enable a tenant

The switch is the tenant's `tenant_taxonomy_settings` row, read at request
time. A tenant with no row keeps free tags. To turn the vocabulary on for a
tenant, as a database operator:

```sql
INSERT INTO tenant_taxonomy_settings
  (tenant_id, enabled, shadow_mode, placement_confidence_threshold,
   room_reuse_similarity_threshold, inbox_room_stable_key)
VALUES ('default', true, true, 0.6, 0.82, 'general:inbox')
ON CONFLICT (tenant_id) DO UPDATE SET
  enabled = EXCLUDED.enabled,
  shadow_mode = EXCLUDED.shadow_mode,
  placement_confidence_threshold = EXCLUDED.placement_confidence_threshold,
  room_reuse_similarity_threshold = EXCLUDED.room_reuse_similarity_threshold,
  inbox_room_stable_key = EXCLUDED.inbox_room_stable_key;
```

Start with `shadow_mode = true` to compare the constrained set with the free
tags before it decides what is stored. Set `shadow_mode = false` when the
comparison is clean.

Placement thresholds for a tenant without a row come from the chart defaults
`config.taxonomyPlacementConfidenceThreshold` (0.6) and
`config.taxonomyRoomReuseSimilarityThreshold` (0.82), mapped to the
`TAXONOMY_PLACEMENT_CONFIDENCE_THRESHOLD` and
`TAXONOMY_ROOM_REUSE_SIMILARITY_THRESHOLD` environment variables. A tenant with
a row uses the row's values.

## Upgrade path

What changes for an existing install:

- The migrations are additive: `076`, `077`, `078`, `079` and `080` add
  `tag_terms`, `tag_aliases`, `tenant_taxonomy_settings`,
  `taxonomy_backfill_runs`, `placement_proposals`, `tag_terms.wing_name` and
  `room_name`, `tenant_taxonomy_settings.shadow_mode`, and
  `room_memberships.placement_reason`. No existing row is rewritten and
  `items.tags` keeps its shape.
- After the upgrade the tagger behaves as before: no tenant has a settings row,
  so the vocabulary is dark.
- Placement follows the decision rule in this document as soon as the new code
  runs. There is no title fallback any more. Low-confidence items land in
  General / Inbox instead of a new room.
- The backfill is an operator command. The migration Job only runs `alembic
  upgrade head`; it never calls the model and never rewrites tags.
- A chart rollback does not undo data. `helm rollback` reverts the manifests,
  not the database: the migration Job does not run a downgrade, the new tables
  stay, and anything the backfill wrote stays. The backend checks the Alembic
  head at startup and refuses to run if it is not the revision the image
  expects, so a rollback works only to a chart whose backend expects the
  current head. Roll forward again to leave that state.

A self-hoster upgrade, end to end:

```bash
# 1. Upgrade the release (the pre-upgrade migration Job runs alembic upgrade head).
helm upgrade palace-sarvent ./chart --namespace palace-sarvent --reuse-values

# 2. Confirm the migration Job finished.
kubectl -n palace-sarvent get jobs --selector app.kubernetes.io/component=migration
kubectl -n palace-sarvent logs job/palace-sarvent-migration

# 3. Dry run the backfill and read the report.
cd /path/to/palaceoftruth
backend/.venv/bin/python scripts/backfill_taxonomy.py run --tenant-id default --mode both --limit 500
```

If you need to go back, `helm rollback palace-sarvent -n palace-sarvent` reverts
the release to the previous revision. The data stays.

## Deprecation policy

Terms are deprecated and merged, never deleted.

- To retire a term, set `status` to `deprecated`. It keeps resolving; the
  tagger stops offering it.
- To fold a term into another, merge it. The merged term keeps the replaced-by
  record (`merged_into_id`) and its key still resolves to the survivor.
- A merged or deprecated term is never removed from `tag_terms`, because items
  and filters may carry its key for as long as the corpus lives.
- The vocabulary API has no delete route, by design.
