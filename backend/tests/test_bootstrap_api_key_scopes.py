from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.main import _seed_default_api_key
from app.mcp_scopes import BOOTSTRAP_API_KEY_SCOPES, DEFAULT_API_KEY_SCOPES


def test_bootstrap_grant_holds_admin_and_default_grant_does_not() -> None:
    assert "admin" in BOOTSTRAP_API_KEY_SCOPES
    assert "admin" not in DEFAULT_API_KEY_SCOPES
    assert set(DEFAULT_API_KEY_SCOPES) <= set(BOOTSTRAP_API_KEY_SCOPES)


class _Result:
    def __init__(self, row):
        self._row = row

    def mappings(self):
        return self

    def first(self):
        return self._row


class _FakeDb:
    def __init__(self, existing):
        self.existing = existing
        self.executed: list[tuple[str, dict]] = []
        self.commits = 0

    async def execute(self, statement, params):
        sql = str(statement)
        self.executed.append((sql, dict(params)))
        if sql.lstrip().upper().startswith("SELECT"):
            return _Result(self.existing)
        return _Result(None)

    async def commit(self) -> None:
        self.commits += 1


class _FakeSessionManager:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _install(monkeypatch, db) -> None:
    monkeypatch.setattr("app.main.settings.api_key", "a" * 64)
    monkeypatch.setattr("app.main.system_async_session", lambda: _FakeSessionManager(db))


@pytest.mark.asyncio
async def test_seed_inserts_bootstrap_scopes_when_key_is_absent(monkeypatch) -> None:
    db = _FakeDb(existing=None)
    _install(monkeypatch, db)

    await _seed_default_api_key()

    inserts = [(sql, params) for sql, params in db.executed if "INSERT INTO api_keys" in sql]
    assert len(inserts) == 1
    scopes = inserts[0][1]["scopes"]
    assert '"admin"' in scopes
    assert db.commits == 1


@pytest.mark.asyncio
async def test_seed_adds_admin_to_an_existing_key_without_it(monkeypatch) -> None:
    db = _FakeDb(existing={
        "id": "key-1",
        "scopes": '["read", "write"]',
        "revoked_at": None,
    })
    _install(monkeypatch, db)

    await _seed_default_api_key()

    updates = [(sql, params) for sql, params in db.executed if sql.startswith("UPDATE api_keys")]
    assert len(updates) == 1
    assert updates[0][1]["id"] == "key-1"
    assert '"admin"' in updates[0][1]["scopes"]
    assert '"read"' in updates[0][1]["scopes"]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_seed_leaves_a_key_that_already_holds_admin(monkeypatch) -> None:
    db = _FakeDb(existing={
        "id": "key-1",
        "scopes": '["read", "admin"]',
        "revoked_at": None,
    })
    _install(monkeypatch, db)

    await _seed_default_api_key()

    assert not [sql for sql, _ in db.executed if sql.startswith("UPDATE api_keys")]
    assert db.commits == 0


@pytest.mark.asyncio
async def test_seed_does_not_widen_a_revoked_key(monkeypatch) -> None:
    db = _FakeDb(existing={
        "id": "key-1",
        "scopes": '["read"]',
        "revoked_at": SimpleNamespace(isoformat=lambda: "2026-01-01"),
    })
    _install(monkeypatch, db)

    await _seed_default_api_key()

    assert not [sql for sql, _ in db.executed if sql.startswith("UPDATE api_keys")]
    assert db.commits == 0
