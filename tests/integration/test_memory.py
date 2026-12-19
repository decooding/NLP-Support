from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from support_dispatcher.api.app import create_app
from support_dispatcher.core.config import Settings
from support_dispatcher.system2.client import GeminiClassificationResponse

TEXT = "В служебной записке не сформировался файл с решением"


def send(c, key, text=TEXT, path="/classify"):
    return c.post(path, json={"ticket_id": key, "text": text}).raise_for_status().json()


def mark(c, key, feedback, **kw):
    body = {"resolved_by": "op1", "feedback": feedback, **kw}
    return c.patch("/tickets/" + key, json=body).raise_for_status().json()


def test_existing_feedback_across_instances_and_retries(tmp_path):
    cfg = Settings(DATABASE_PATH=str(tmp_path / "db.sqlite"), SYSTEM2_MODE="mock")
    with TestClient(create_app(cfg)) as c:
        model = AsyncMock(return_value=GeminiClassificationResponse(
            category="SED", confidence=.95, reasoning="СЭД", draft_reply="Не переносить"))
        c.app.state.pipeline.system2.classify = model
        first = send(c, "a")
        assert first["system1"]["confidence"] == .72 and first["source"] == "system2"
        assert send(c, "b")["source"] == "system2"
        mark(c, "a", "confirm")
        assert send(c, "a")["duplicate"]
        assert model.await_count == 2
    with TestClient(create_app(cfg)) as c, TestClient(create_app(cfg)) as other:
        pipe = c.app.state.pipeline
        pipe.system1.classify = AsyncMock(side_effect=AssertionError)
        pipe.system2.classify = AsyncMock(side_effect=AssertionError)
        result = send(c, "new", "  " + TEXT.replace(" ", "  \n"))
        assert result["source"] == "memory" and result["reason"] == "confirmed_memory"
        assert result["category"] == "SED" and result["status"] == "ROUTED"
        assert not result["duplicate"] and result["ticket_id"] == "new"
        assert all(result[k] is None for k in ("system1", "system2", "confidence",
                                               "draft_reply", "reasoning"))
        c.post("/tickets/new/ack", json={"actual_queue": "sed", "event_id": "ack"}).raise_for_status()
        assert send(c, "new")["source"] == "memory"
        assert len(pipe.router.dispatched_history) == 1
        assert len(pipe.storage.training_rows()) == 1
        assert c.post("/classify", json={"ticket_id": "new", "text": "other"}).status_code == 409
        mark(other, "a", "correct", category="DKA")
        assert send(c, "c", path="/tickets")["category"] == "DKA"
        assert c.get("/tickets/new").json()["original"] == result
        pipe.system1.classify.assert_not_awaited()
        pipe.system2.classify.assert_not_awaited()
        other.delete("/tickets/a").raise_for_status()
        assert send(other, "after-delete")["source"] == "system2"


@pytest.mark.parametrize("action", ["uncertain", "dispute"])
def test_conflicts_withdrawals_and_review(action):
    with TestClient(create_app(Settings())) as c:
        send(c, "first")
        mark(c, "first", "correct", category="SED")
        send(c, "second")
        mark(c, "second", "correct", category="DKA")
        conflict = send(c, "conflict")
        assert conflict["reason"] == "memory_review"
        assert conflict["status"] == "PENDING_MANUAL_REVIEW"
        mark(c, "second", action)
        assert send(c, "disputed")["source"] == "manual"
        mark(c, "second", "adjudicate", category="SED", resolved_by="op2")
        assert send(c, "agreed")["source"] == "memory"
        mark(c, "second", "transfer", category="DKA")
        assert send(c, "no-transfer")["category"] == "SED"
        mark(c, "first", "correct", category="OTHER")
        assert send(c, "other")["status"] == "PENDING_MANUAL_REVIEW"
        mark(c, "first", "transfer", category="SED")
        assert send(c, "withdrawn")["source"] == "system2"


def test_shadow_and_no_collision_after_masking():
    with TestClient(create_app(Settings(SHADOW_ONLY=True))) as c:
        text = TEXT + " ИИН 123456789012"
        send(c, "a", text)
        mark(c, "a", "correct", category="SED")
        assert send(c, "b", TEXT + " ИИН 123456789013")["system1"]
        assert send(c, "c", TEXT + " другой текст")["system1"]
        result = send(c, "d", text)
        assert result["reason"] == "shadow_confirmed_memory"
        assert result["status"] == "PENDING_MANUAL_REVIEW"
        assert not c.app.state.pipeline.router.dispatched_history
