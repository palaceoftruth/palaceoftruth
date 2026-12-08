"""The taxonomy write wall, plus the import plan contract.

Two independent proofs, because either one alone is a false green:

1. **Coverage.** Every mutating route on the taxonomy router carries the
   human-author gate, and the router exposes no delete route at all.
2. **Behaviour.** Each non-human principal is refused with
   ``403 taxonomy_human_author_only`` whatever grants it holds, and a human
   browser session is not refused.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import auth
from app.api import taxonomy as taxonomy_api
from app.database import get_db
from app.services import taxonomy

TERM_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")

WRITE_CALLS = (
    ("POST", "/api/v1/taxonomy/terms", {"term_key": "pricing", "label": "Pricing"}),
    ("PATCH", f"/api/v1/taxonomy/terms/{TERM_ID}", {"label": "Pricing v2"}),
    ("POST", f"/api/v1/taxonomy/terms/{TERM_ID}/merge", {"target_id": str(uuid.uuid4())}),
    ("POST", f"/api/v1/taxonomy/terms/{TERM_ID}/aliases", {"alias_key": "price"}),
    ("POST", "/api/v1/taxonomy/terms/import/preview", {"terms": [{"term_key": "pricing"}]}),
    (
        "POST",
        "/api/v1/taxonomy/terms/import/commit",
        {"plan_id": "x", "terms": [{"term_key": "pricing"}]},
    ),
)


def _app(*, auth_mode: str, scopes: list[str] | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(taxonomy_api.router, prefix="/api/v1")

    async def fake_verify_memory_auth(request: Request) -> str:
        auth._attach_auth_context(
            request,
            auth._context_from_scopes(
                tenant_id="tenant-a",
                auth_mode=auth_mode,
                subject_id="subject-1",
                token_hash_reference="hash-1",
                scopes=["read", "write"] if scopes is None else scopes,
                audit_metadata={"api_key_id": "key-1"},
            ),
        )
        return ""

    async def fake_db():
        yield object()

    app.dependency_overrides[auth.verify_memory_auth] = fake_verify_memory_auth
    app.dependency_overrides[get_db] = fake_db
    return app


def _client(*, auth_mode: str, scopes: list[str] | None = None) -> TestClient:
    # A human request reaches the handler, which touches the stubbed database.
    # That error is not the subject of this test, so it must not raise.
    return TestClient(
        _app(auth_mode=auth_mode, scopes=scopes),
        base_url="https://testserver",
        raise_server_exceptions=False,
    )


# --- 1. Coverage ------------------------------------------------------------


def _gate_carried(route) -> bool:
    for dependency in route.dependant.dependencies:
        call = dependency.call
        if getattr(call, "human_author_gate", False):
            return True
    return False


def test_every_mutating_taxonomy_route_carries_the_human_author_gate() -> None:
    routes = [route for route in taxonomy_api.router.routes if getattr(route, "methods", None)]
    mutating = [route for route in routes if route.methods & {"POST", "PUT", "PATCH", "DELETE"}]

    assert len(mutating) >= 6, f"expected the taxonomy write surface, found {len(mutating)}"
    missing = [route.path for route in mutating if not _gate_carried(route)]
    assert missing == [], f"taxonomy write routes without the human-author gate: {missing}"


def test_taxonomy_router_exposes_no_delete_route() -> None:
    """Nothing is deleted. A term is deprecated or merged instead."""
    paths = {
        route.path
        for route in taxonomy_api.router.routes
        if getattr(route, "methods", None) and "DELETE" in route.methods
    }
    assert paths == set()


# --- 2. Behaviour -----------------------------------------------------------


@pytest.mark.parametrize("auth_mode", ["api_key", "mcp_oauth", "agent", "anonymous"])
@pytest.mark.parametrize("method,path,body", WRITE_CALLS)
def test_non_human_principal_is_refused(method: str, path: str, body: dict, auth_mode: str) -> None:
    response = _client(auth_mode=auth_mode).request(method, path, json=body)
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "taxonomy_human_author_only"
    assert "human" in response.json()["detail"]["reason"].lower()


@pytest.mark.parametrize("method,path,body", WRITE_CALLS)
def test_human_browser_session_is_not_refused(method: str, path: str, body: dict) -> None:
    response = _client(auth_mode="browser_session").request(method, path, json=body)
    assert response.status_code != 403


def test_read_route_is_open_to_an_agent_with_read_scope() -> None:
    """Reading the vocabulary is how an agent tags correctly, so read stays open."""
    client = _client(auth_mode="api_key")
    response = client.get("/api/v1/taxonomy/terms")
    assert response.status_code != 403


def test_write_without_the_write_scope_is_refused() -> None:
    response = _client(auth_mode="browser_session", scopes=["read"]).post(
        "/api/v1/taxonomy/terms", json={"term_key": "pricing"}
    )
    assert response.status_code == 403


# --- 3. Import plan contract ------------------------------------------------


def _plan_id(terms: list[dict], tenant: str = "tenant-a") -> str:
    return taxonomy._canonical_payload(tenant, terms)


def test_plan_id_is_order_and_alias_order_independent() -> None:
    first = _plan_id(
        [
            {"term_key": "pricing", "label": "Pricing", "aliases": ["price", "cost"]},
            {"term_key": "0dte", "label": "0DTE"},
        ]
    )
    second = _plan_id(
        [
            {"term_key": " 0DTE ", "label": "0DTE", "aliases": []},
            {"term_key": "PRICING", "label": "Pricing", "aliases": ["cost", "price"]},
        ]
    )
    assert first == second


def test_plan_id_changes_with_content_and_tenant() -> None:
    base = [{"term_key": "pricing", "label": "Pricing"}]
    assert _plan_id(base) != _plan_id([{"term_key": "pricing", "label": "Pricing 2"}])
    assert _plan_id(base) != _plan_id(base, tenant="tenant-b")


def test_plan_id_is_bounded_and_hex() -> None:
    plan_id = _plan_id([{"term_key": "pricing"}])
    assert len(plan_id) == 32
    int(plan_id, 16)
