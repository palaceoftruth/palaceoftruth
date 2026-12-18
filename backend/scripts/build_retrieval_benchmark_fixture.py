#!/usr/bin/env python3
"""Build the retrieval benchmark fixture.

The fixture is a static JSON file under backend/tests/fixtures. This builder is
the record of how the content was produced: 45 topics, four notes per topic
(decision, runbook, incident review, writer note) and one superseded older
decision for 20 topics. 45 * 4 + 20 = 200 items.

Queries are generated per category from the topics:
  exact_title       the decision note's own title
  paraphrase        a question in different words about the same topic
  temporal          a dated question for the decision note of that month
  cross_writer      expects the decision note and the note written by another agent
  stale_superseded  expects the current decision note, forbids the superseded one
"""
from __future__ import annotations

import json
from pathlib import Path

# (slug, subject, fact, month)  -- 45 topics
TOPICS = [
    ("ingress-certificate-rotation", "ingress certificate rotation", "Rotate the ingress certificate 30 days before expiry, not 7", "March 2026"),
    ("longhorn-replica-rebuild", "Longhorn volume replica rebuild", "Rebuild one replica at a time and wait for health before the next", "April 2026"),
    ("cnpg-backup-retention", "CNPG backup retention window", "Keep 14 daily backups and 8 weekly backups in the offsite bucket", "March 2026"),
    ("valkey-failover-drill", "Valkey sentinel failover drill", "Run the failover drill each quarter on the third Tuesday", "May 2026"),
    ("runner-pool-sizing", "GitHub Actions runner pool sizing", "Cap the trusted amd64 pool at two concurrent runners", "April 2026"),
    ("terraform-state-lock", "Terraform state lock recovery", "Break a stale state lock only after confirming no apply is running", "February 2026"),
    ("dns-wildcard-lab", "DNS wildcard record for the lab", "Point the wildcard at Traefik and keep the apex on the external DNS", "March 2026"),
    ("nfs-export-permissions", "NFS export permissions for media", "Export media read-only to the render host and read-write to nothing", "January 2026"),
    ("minio-bucket-lifecycle", "MinIO bucket lifecycle policy", "Expire temporary uploads after 30 days and logs after 90 days", "April 2026"),
    ("postgres-pool-limits", "Postgres connection pool limits", "Keep the Palace pool at 10 connections per replica", "February 2026"),
    ("flux-reconcile-interval", "Flux reconcile interval", "Poll main every five minutes for the k3s lab apps", "March 2026"),
    ("kyverno-signature-policy", "Kyverno image signature policy", "Require a cosign signature on every Palace image", "January 2026"),
    ("traefik-rate-limits", "Traefik rate limit rules", "Limit public API routes to 120 requests per minute per address", "May 2026"),
    ("runner-ephemeral-storage", "runner pod ephemeral storage", "Request 10Gi of ephemeral storage for image build runners", "April 2026"),
    ("cluster-node-drain", "cluster autoscaler node drain", "Drain one node at a time with a 10 minute grace window", "February 2026"),
    ("stripe-invoice-numbering", "Stripe invoice numbering", "Start invoice numbers at 1000 and never reuse a number", "January 2026"),
    ("quarterly-estimated-tax", "quarterly estimated tax payment", "Pay the safe harbor amount each quarter by the 15th", "April 2026"),
    ("vendor-contract-renewal", "vendor contract renewal notice", "Send renewal notice 60 days before the contract ends", "March 2026"),
    ("bank-reconciliation-cadence", "bank reconciliation cadence", "Reconcile the operating account every Friday afternoon", "February 2026"),
    ("expense-receipt-retention", "expense receipt retention", "Keep receipts for seven years in the bookkeeping folder", "January 2026"),
    ("health-premium-payment", "health insurance premium payment", "Pay the premium on the first business day of the month", "May 2026"),
    ("roth-contribution-deadline", "Roth IRA contribution deadline", "Contribute before the tax filing deadline in April", "April 2026"),
    ("vehicle-registration-renewal", "vehicle registration renewal", "Renew registration 45 days before the sticker expires", "March 2026"),
    ("home-insurance-deductible", "home insurance deductible", "Keep the deductible at 2500 dollars and review it each year", "February 2026"),
    ("client-retainer-invoicing", "client retainer invoicing", "Invoice the retainer on the first day of each month", "January 2026"),
    ("palace-room-merge-rules", "Palace room merge rules", "Merge near duplicate rooms by redirect and never delete items", "March 2026"),
    ("taxonomy-term-aliases", "Palace taxonomy term aliases", "Resolve an alias to the canonical term before filtering", "April 2026"),
    ("search-candidate-depth", "search candidate depth", "Fetch four times the display limit as candidates", "February 2026"),
    ("embedding-profile-migration", "embedding profile migration", "Store a new profile in its own vector table and never rewrite the old one", "May 2026"),
    ("mcp-oauth-scope-grant", "MCP OAuth scope grant", "Grant the smallest scope and record who approved it", "March 2026"),
    ("plugin-release-versioning", "Hermes plugin release versioning", "Publish a new immutable patch version for every payload change", "January 2026"),
    ("brief-length-limit", "Morning Shepherd brief length", "Keep the daily brief under 600 words", "April 2026"),
    ("video-caption-style", "video captions style", "Bold the call to action in the caption and keep it on screen", "February 2026"),
    ("blog-canonical-url", "blog post canonical URL", "Point the canonical URL at the primary domain with no query string", "May 2026"),
    ("email-double-opt-in", "email list double opt-in", "Require a confirmed click before adding an address to the list", "March 2026"),
    ("newsletter-send-day", "newsletter send day", "Send the newsletter on Tuesday morning at 9 Eastern", "January 2026"),
    ("hiring-trial-rubric", "hiring trial task rubric", "Score the trial task on correctness, clarity and speed", "April 2026"),
    ("standup-meeting-time", "standup meeting time", "Hold the daily standup at 9:30 Eastern and cap it at 15 minutes", "February 2026"),
    ("notes-folder-naming", "notes folder naming", "Name folders with a lower-case slug and no spaces", "May 2026"),
    ("reading-list-pruning", "reading list pruning", "Remove unread items older than 90 days from the reading list", "March 2026"),
    ("travel-booking-policy", "travel booking policy", "Book flights at least 14 days ahead and use the economy fare", "January 2026"),
    ("conference-travel-budget", "conference travel budget", "Cap conference travel at 1200 dollars per trip", "April 2026"),
    ("shared-account-passwords", "password rotation for shared accounts", "Rotate shared account passwords every 90 days in the vault", "February 2026"),
    ("vpn-split-tunnel", "VPN split tunnel hosts", "Route only the lab subnets through the tunnel", "May 2026"),
    ("laptop-backup-location", "laptop backup location", "Back up the laptop to the encrypted drive each Friday", "March 2026"),
    ("domain-registrar-renewal", "domain registrar renewal", "Enable auto renew and review contacts each January", "January 2026"),
]

WRITERS = ("agent-barbara", "agent-codex", "agent-mara", "agent-eve")


def _item(slug: str, kind: str, title: str, summary: str, body: str, tags: list[str], writer: str,
          effective: str, topic_index: int, superseded_by: str | None = None) -> dict:
    return {
        "id": f"{slug}-{kind}",
        "title": title,
        "summary": summary,
        "body": body,
        "tags": tags,
        "writer": writer,
        "effective_date": effective,
        "topic_index": topic_index,
        "superseded_by": superseded_by,
    }


def build() -> dict:
    items: list[dict] = []
    for index, (slug, subject, fact, month) in enumerate(TOPICS):
        day = f"{index % 27 + 1:02d}"
        effective = {
            "January 2026": "2026-01", "February 2026": "2026-02", "March 2026": "2026-03",
            "April 2026": "2026-04", "May 2026": "2026-05",
        }[month] + f"-{day}T00:00:00Z"
        writer = WRITERS[index % 2]
        other_writer = WRITERS[2 + index % 2]

        items.append(_item(
            slug, "decision",
            f"{subject.capitalize()} decision",
            f"Decision on {subject}: {fact}.",
            f"Decision: {fact}. Effective {month}. Applies to every environment.",
            ["decision", slug], writer, effective, index,
        ))
        items.append(_item(
            slug, "runbook",
            f"{subject.capitalize()} runbook",
            f"Steps for {subject}.",
            f"Runbook for {subject}. Check the current state, apply the change, verify it, record the result.",
            ["runbook", slug], writer, effective, index,
        ))
        items.append(_item(
            slug, "incident",
            f"{subject.capitalize()} incident review",
            f"What went wrong with {subject}.",
            f"Incident review for {subject}. The change failed once because the rollback step was skipped.",
            ["incident", slug], other_writer, effective, index,
        ))
        items.append(_item(
            slug, "note",
            f"{subject.capitalize()} writer note",
            f"Short note about {subject} from {other_writer}.",
            f"Note on {subject} written by {other_writer}: remember the {fact.lower()}.",
            ["note", slug], other_writer, effective, index,
        ))

    # Superseded older decisions for the first 20 topics.
    for index, (slug, subject, fact, month) in enumerate(TOPICS[:20]):
        items.append(_item(
            slug, "old",
            f"{subject.capitalize()} decision (superseded)",
            f"Older decision on {subject}.",
            f"Superseded decision: {fact} only in production. Replaced later.",
            ["decision", slug], WRITERS[0], "2025-06-01T00:00:00Z", index,
            superseded_by=f"{slug}-decision",
        ))

    queries: list[dict] = []

    for index, (slug, subject, fact, month) in enumerate(TOPICS[:12]):
        queries.append({
            "id": f"exact-{slug}",
            "query": f"{subject} decision",
            "category": "exact_title",
            "expected_item_ids": [f"{slug}-decision"],
            "k": 5,
        })

    for index, (slug, subject, fact, month) in enumerate(TOPICS[12:24]):
        queries.append({
            "id": f"paraphrase-{slug}",
            "query": f"what did we decide about {subject}",
            "category": "paraphrase",
            "expected_item_ids": [f"{slug}-decision"],
            "k": 5,
        })

    for index, (slug, subject, fact, month) in enumerate(TOPICS[24:34]):
        queries.append({
            "id": f"temporal-{slug}",
            "query": f"what changed about {subject} in {month}",
            "category": "temporal",
            "expected_item_ids": [f"{slug}-decision"],
            "k": 5,
        })

    for index, (slug, subject, fact, month) in enumerate(TOPICS[34:44]):
        queries.append({
            "id": f"cross-writer-{slug}",
            "query": f"{subject} decision and writer note",
            "category": "cross_writer",
            "expected_item_ids": [f"{slug}-decision", f"{slug}-note"],
            "k": 5,
        })

    for index, (slug, subject, fact, month) in enumerate(TOPICS[:20]):
        queries.append({
            "id": f"stale-{slug}",
            "query": f"{subject} decision",
            "category": "stale_superseded",
            "expected_item_ids": [f"{slug}-decision"],
            "forbidden_item_ids": [f"{slug}-old"],
            "k": 5,
        })

    return {
        "schema_version": 1,
        "description": "Retrieval benchmark fixture for the production Palace search path. "
                       "45 topics, 4 notes each, plus 20 superseded older decisions. 64 queries.",
        "items": items,
        "queries": queries,
    }


if __name__ == "__main__":
    payload = build()
    out = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "retrieval_benchmark_fixture.json"
    out.write_text(json.dumps(payload, indent=1) + "\n")
    print(f"wrote {out} items={len(payload['items'])} queries={len(payload['queries'])}")
