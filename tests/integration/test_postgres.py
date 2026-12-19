"""Run with NLP_TEST_POSTGRES_URL set to a disposable PostgreSQL database."""

import os
import secrets
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from support_dispatcher.api.app import create_app
from support_dispatcher.core.config import Settings


def test_vercel_database_selection(monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setenv("SYSTEM2_MODE", "disabled")
    monkeypatch.delenv("NLP_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_PATH", raising=False)
    from api.index import vercel_settings

    assert vercel_settings().DATABASE_PATH == ":memory:"
    monkeypatch.setenv("NLP_DATABASE_URL", "postgresql://db.example/test")
    assert vercel_settings().DATABASE_PATH == "postgresql://db.example/test"
    assert vercel_settings().ENVIRONMENT == "production"
    monkeypatch.setenv("NLP_DATABASE_URL", "")
    with pytest.raises(ValueError, match="PostgreSQL URI"):
        vercel_settings()


@pytest.mark.skipif(not os.getenv("NLP_TEST_POSTGRES_URL"), reason="Requires isolated PostgreSQL")
def test_postgres_persistence_and_reconnect():
    settings = Settings(
        DATABASE_PATH=os.environ["NLP_TEST_POSTGRES_URL"],
        SYSTEM2_MODE="disabled", ENVIRONMENT="production",
        INTEGRATION_TOKEN=secrets.token_hex(), OPERATOR_TOKEN=secrets.token_hex(),
    )
    assert settings.DATABASE_PATH.startswith(("postgresql://", "postgres://"))
    integration = {"Authorization": f"Bearer {settings.INTEGRATION_TOKEN}"}
    operator = {"Authorization": f"Bearer {settings.OPERATOR_TOKEN}"}
    key = "SMOKE-" + uuid4().hex
    ticket = {"ticket_id": key, "text": "Ошибка 500 в модуле табельного учета " + key}
    path = "/tickets/" + key
    receipt = {"actual_queue": "demo", "event_id": "ack-1"}
    edit = {"feedback": "correct", "category": "DKA", "resolved_by": "test",
            "expected_revision": 1, "event_id": "fix-1"}
    with TestClient(create_app(settings)) as client:
        assert client.get("/ready").json() == {"status": "ready", "storage": "postgresql"}
        assert client.post("/classify", json=ticket).status_code == 401
        first = client.post("/classify", json=ticket, headers=integration).raise_for_status()
        assert not first.json()["duplicate"]
        client.post(path + "/ack", json=receipt, headers=integration).raise_for_status()
        for _ in range(2):
            response = client.patch(path, json=edit, headers=operator).raise_for_status()
            assert response.json()["revision"] == 2
    with TestClient(create_app(settings)) as client:
        client.app.state.ticket_storage.db.close()
        current = client.get(path, headers=operator).raise_for_status().json()
        assert (current["category"], current["revision"]) == ("DKA", 2)
        assert len(client.get(path + "/history", headers=operator).json()) == 2
        repeat = client.post("/classify", json=ticket, headers=integration).raise_for_status()
        assert repeat.json()["duplicate"] and repeat.json()["category"] == "DKA"
        fresh = dict(ticket, ticket_id=key + "-new")
        result = client.post("/classify", json=fresh, headers=integration).raise_for_status().json()
        assert result["source"] == "memory" and result["category"] == "DKA"
        assert result["confidence"] is None and not result["duplicate"]
        client.delete(path + "-new", headers=operator).raise_for_status()
        client.delete(path, headers=operator).raise_for_status()
        assert client.get(path, headers=operator).status_code == 404


def test_preview_roles_and_openapi():
    config = Settings(DATABASE_PATH=":memory:", SYSTEM2_MODE="disabled", ENVIRONMENT="production",
                      INTEGRATION_TOKEN=secrets.token_hex(), OPERATOR_TOKEN=secrets.token_hex())
    with TestClient(create_app(config)) as c:
        paths = c.get("/openapi.json").json()["paths"]
        for path, methods in paths.items():
            for verb, operation in methods.items():
                if path in ("/ready", "/health"):
                    assert not operation.get("security")
                else:
                    role = "IntegrationToken" if verb == "post" else "OperatorToken"
                    assert operation["security"] == [{role: []}]
        i = {"Authorization": f"Bearer {config.INTEGRATION_TOKEN}"}
        o = {"Authorization": f"Bearer {config.OPERATOR_TOKEN}"}
        sample = {"ticket_id": "DEMO", "text": "Ошибка 500"}
        assert c.get("/tickets", headers=i).status_code == 401
        assert c.post("/classify", json=sample, headers=o).status_code == 401
        assert c.post("/classify", json=sample, headers=i).status_code == 200
        assert c.get("/tickets/DEMO", headers=o).status_code == 200
