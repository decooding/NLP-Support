"""Transactional ticket ledger. SQLite on one shared disk, optional PostgreSQL for replicas."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import weakref
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from support_dispatcher.domain.models import (
    ClassificationResult, ProcessingSource, Ticket, TicketCategory, TicketRecord,
    TicketStatsResponse, TicketStatus, TicketUpdate,
)
from support_dispatcher.privacy import mask_personal_data


class Conflict(Exception):
    """Stale edit, duplicate ID with different content or unresolved dispute."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


MEMORY_VERSION = "operator-memory-v1"


def _encode_record(record: TicketRecord) -> str:
    """Older previews share this ledger and require a numeric score and a known source."""
    if record.model_version != MEMORY_VERSION:
        return record.model_dump_json()
    data = record.model_dump(mode="json")
    for item in (data, data["original"]):
        if item is not None:
            item["confidence"] = 0.0
            if item["source"] == "memory":
                item["source"] = "operator"
    return json.dumps(data, ensure_ascii=False)


def _decode_record(raw: str) -> TicketRecord:
    record = TicketRecord.model_validate_json(raw)
    if record.model_version == MEMORY_VERSION:
        record.confidence = None
        if record.original:
            record.original.confidence = None
            if record.original.reason == "confirmed_memory":
                record.original.source = ProcessingSource.MEMORY
                if not record.feedback:
                    record.source = ProcessingSource.MEMORY
    return record


class TicketStorage:
    """All ticket mutations and feedback events are committed atomically."""

    def __init__(self, path: str = ":memory:") -> None:
        self._lock = RLock()
        self.pg = path.startswith(("postgres://", "postgresql://"))
        self.db: Any
        self._dsn = path if self.pg else ""
        self._last_use = time.monotonic()
        self._in_transaction = False
        if self.pg:
            self.db = self._connect_pg()
        else:
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(path, timeout=10, check_same_thread=False, isolation_level=None)
            self.db.execute("PRAGMA journal_mode=WAL")
        self._cleanup = weakref.finalize(self, self.db.close)
        statements = (
            """CREATE TABLE IF NOT EXISTS tickets (
                id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                status TEXT NOT NULL, category TEXT NOT NULL, record TEXT NOT NULL)""",
            "CREATE INDEX IF NOT EXISTS tickets_memory_idx ON tickets(fingerprint, status)",
            """CREATE TABLE IF NOT EXISTS feedback (
                ticket TEXT NOT NULL, revision INTEGER NOT NULL, event_id TEXT,
                payload TEXT NOT NULL, created TEXT NOT NULL,
                PRIMARY KEY(ticket, revision), UNIQUE(ticket, event_id))""",
            """CREATE TABLE IF NOT EXISTS claims (
                id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, owner TEXT NOT NULL,
                expires DOUBLE PRECISION NOT NULL)""",
        )
        if self.pg:
            # Concurrent cold starts must not race while creating the same tables.
            with self._transaction("nlp-support:bootstrap"):
                for statement in statements:
                    self.db.execute(statement)
        else:
            for statement in statements:
                self.db.execute(statement)

    def _connect_pg(self) -> Any:
        import psycopg

        return psycopg.connect(self._dsn, autocommit=True, connect_timeout=8,
                               prepare_threshold=None)

    @contextmanager
    def _session(self) -> Iterator[None]:
        """Check idle connections before use. Never replay a transaction."""
        with self._lock:
            if self.pg and self._cleanup.alive and not self._in_transaction:
                import psycopg

                if not self.db.closed and time.monotonic() - self._last_use > 15:
                    try:
                        self.db.execute("SELECT 1").fetchone()
                    except psycopg.OperationalError:
                        self.db.close()
                if self.db.closed:
                    fresh = self._connect_pg()
                    self._cleanup()
                    self.db = fresh
                    self._cleanup = weakref.finalize(self, fresh.close)
                self._last_use = time.monotonic()
            yield

    def check_postgres(self) -> bool:
        """Verify database connectivity and access to the schema without reading tickets."""
        import psycopg

        try:
            with self._session():
                row = self.db.execute(
                    "SELECT has_table_privilege('tickets', 'SELECT') AND "
                    "has_table_privilege('tickets', 'INSERT') AND "
                    "has_table_privilege('tickets', 'UPDATE') AND "
                    "has_table_privilege('tickets', 'DELETE') AND "
                    "has_table_privilege('feedback', 'DELETE') AND "
                    "has_table_privilege('feedback', 'INSERT') AND "
                    "has_table_privilege('feedback', 'SELECT') AND "
                    "has_table_privilege('claims', 'INSERT') AND "
                    "has_table_privilege('claims', 'SELECT') AND "
                    "has_table_privilege('claims', 'DELETE')"
                ).fetchone()
                return bool(row and row[0])
        except psycopg.Error:
            return False

    def _sql(self, sql: str, *params: Any) -> Any:
        return self.db.execute(sql.replace("?", "%s") if self.pg else sql, params)

    @contextmanager
    def _transaction(self, key: str) -> Iterator[None]:
        with self._session():
            self.db.execute("BEGIN" if self.pg else "BEGIN IMMEDIATE")
            self._in_transaction = True
            try:
                if self.pg:
                    self._sql("SELECT pg_advisory_xact_lock(hashtext(?))", key)
                yield
                self.db.execute("COMMIT")
            except BaseException:
                if not self.pg or not self.db.closed:
                    self.db.execute("ROLLBACK")
                raise
            finally:
                self._in_transaction = False

    def close(self) -> None:
        with self._lock:
            self._cleanup()

    @staticmethod
    def _redact(value: Any) -> Any:
        if isinstance(value, str):
            return mask_personal_data(value)
        if isinstance(value, dict):
            return {k: TicketStorage._redact(v) for k,v in value.items()}
        if isinstance(value, list):
            return [TicketStorage._redact(v) for v in value]
        return value

    def _put(self, record: TicketRecord, fingerprint: str) -> None:
        self._sql("""INSERT INTO tickets(id, fingerprint, status, category, record) VALUES(?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET status=excluded.status, category=excluded.category,
            record=excluded.record""", record.ticket_id, fingerprint, record.status.value,
                  record.category.value, _encode_record(record))

    def save(self, record: TicketRecord) -> TicketRecord:
        with self._transaction(record.ticket_id):
            existing = self.get(record.ticket_id)
            if existing:
                if existing.text != record.text:
                    raise Conflict("Ticket ID already has another text")
                return existing
            self._put(record, text_hash(record.text))
        return record

    def reserve(self, key: str, fingerprint: str, owner: str, ttl: float) -> TicketRecord | bool:
        """Claim without holding a database transaction during inference."""
        with self._transaction(key):
            row = self._sql("SELECT fingerprint,record FROM tickets WHERE id=?", key).fetchone()
            if row:
                if row[0] != fingerprint:
                    raise Conflict("Ticket ID already has another text")
                return _decode_record(row[1])
            self._sql("DELETE FROM claims WHERE id=? AND expires<=?", key, time.time())
            claim = self._sql("SELECT fingerprint FROM claims WHERE id=?", key).fetchone()
            if claim:
                if claim[0] != fingerprint:
                    raise Conflict("Ticket ID in use with different text")
                return False
            self._sql("INSERT INTO claims VALUES(?,?,?,?)", key, fingerprint, owner, time.time()+ttl)
            return True

    def release(self, key: str, owner: str) -> None:
        with self._session():
            self._sql("DELETE FROM claims WHERE id=? AND owner=?", key, owner)

    def finish(self, ticket: Ticket, result: ClassificationResult, owner: str) -> TicketRecord:
        stamp = now()
        record = TicketRecord(**result.model_dump(), text=mask_personal_data(ticket.text),
                              metadata=self._redact(ticket.metadata), original=result, created_at=stamp, updated_at=stamp)
        with self._transaction(ticket.ticket_id):
            row = self._sql("SELECT fingerprint FROM claims WHERE id=? AND owner=?",
                            ticket.ticket_id, owner).fetchone()
            if not row:
                raise Conflict("Request lease expired, retry the same ID")
            self._put(record, row[0])
            self.release(ticket.ticket_id, owner)
        return record

    def get(self, ticket_id: str) -> TicketRecord | None:
        with self._session():
            row = self._sql("SELECT record FROM tickets WHERE id=?", ticket_id).fetchone()
            return _decode_record(row[0]) if row else None

    def confirmed_category(self, fingerprint: str) -> TicketCategory | None:
        """Read current labels, never predictions, old revisions or redacted text.

        None means no evidence. OTHER forces manual review for ambiguous matches.
        """
        with self._session():
            rows = self._sql(
                """SELECT record FROM tickets WHERE fingerprint=?
                   AND status IN ('RESOLVED','CLOSED','PENDING_MANUAL_REVIEW')""",
                fingerprint,
            )
            category = None
            for (raw,) in rows:
                record = _decode_record(raw)
                if record.feedback in {"dispute", "uncertain"}:
                    return TicketCategory.OTHER
                if (record.feedback not in {"confirm", "correct", "adjudicate"}
                        or record.status not in {TicketStatus.RESOLVED, TicketStatus.CLOSED}
                        or not record.resolved_by):
                    continue
                if category is not None and category != record.category:
                    return TicketCategory.OTHER
                category = record.category
            return category

    def list(self, status: TicketStatus | None = None, category: TicketCategory | None = None,
             limit: int = 50, offset: int = 0) -> list[TicketRecord]:
        sql, args = "SELECT record FROM tickets WHERE 1=1", []
        if status:
            sql += " AND status=?"
            args.append(status.value)
        if category:
            sql += " AND category=?"
            args.append(category.value)
        with self._session():
            rows = self._sql(sql + " ORDER BY id LIMIT ? OFFSET ?", *args, limit, offset).fetchall()
            return [_decode_record(row[0]) for row in rows]

    def update(self, ticket_id: str, update: TicketUpdate) -> TicketRecord | None:
        with self._transaction(ticket_id):
            record = self.get(ticket_id)
            if not record:
                return None
            if update.operator_notes:
                update = update.model_copy(update={"operator_notes": mask_personal_data(update.operator_notes)})
            payload = update.model_dump_json(exclude_none=True)
            if update.event_id:
                old = self._sql("SELECT payload FROM feedback WHERE ticket=? AND event_id=?",
                                ticket_id, update.event_id).fetchone()
                if old:
                    if old[0] != payload:
                        raise Conflict("event_id reused with different payload")
                    return record
            if update.expected_revision is not None and update.expected_revision != record.revision:
                raise Conflict("Stale revision")
            action = update.feedback or ("correct" if update.category else None)
            operator = (update.resolved_by or "").strip()
            changes: dict[str, Any] = {}
            if action:
                if not operator:
                    raise Conflict("Operator ID required")
                if record.feedback in ("uncertain", "dispute"):
                    if action != "adjudicate" or record.resolved_by == operator:
                        raise Conflict("A second operator must adjudicate this ticket")
                elif action == "adjudicate":
                    raise Conflict("No disputed decision")
                if action in ("correct", "transfer", "adjudicate") and not update.category:
                    raise Conflict("Target category required")
                if action in ("uncertain", "dispute", "confirm") and update.category:
                    raise Conflict("This action cannot change the category")
                if action == "confirm" and record.feedback == "transfer":
                    raise Conflict("Use correct for a verified classification after a transfer")
                changes.update(feedback=action, resolved_by=operator)
                if action in ("uncertain", "dispute"):
                    changes["status"] = TicketStatus.PENDING_MANUAL_REVIEW
                else:
                    changes.update(category=update.category or record.category, draft_reply=None,
                                   source=ProcessingSource.OPERATOR, status=TicketStatus.RESOLVED)
            if update.status:
                if not action and record.feedback in {"uncertain","dispute"} and update.status != TicketStatus.PENDING_MANUAL_REVIEW:
                    raise Conflict("Second reviewer required")
                if action in ("uncertain", "dispute") and update.status != TicketStatus.PENDING_MANUAL_REVIEW:
                    raise Conflict("A disputed decision requires review")
                changes["status"] = update.status
            if update.operator_notes is not None:
                changes["operator_notes"] = mask_personal_data(update.operator_notes)
            if update.actual_queue:
                changes["actual_queue"] = update.actual_queue
            if not update.event_id and all(getattr(record, k) == v for k, v in changes.items()):
                return record
            changes.update(revision=record.revision+1, updated_at=now())
            changed = record.model_copy(update=changes)
            self._put(changed, "")
            self._sql("INSERT INTO feedback VALUES (?,?,?,?,?)", ticket_id, changed.revision,
                      update.event_id, payload, changed.updated_at)
            return changed

    def history(self, ticket_id: str) -> list[dict[str, Any]]:
        with self._session():
            rows = self._sql("SELECT revision,payload,created FROM feedback WHERE ticket=? ORDER BY revision",
                             ticket_id).fetchall()
            return [dict(revision=r, update=json.loads(p), at=t) for r, p, t in rows]

    def training_rows(self) -> list[dict[str, Any]]:
        """The current adjudicated state replaces all older labels, including withdrawn ones."""
        rows: list[dict[str, Any]] = []
        for record in self.list(limit=2147483647):
            if (record.feedback in {"correct", "confirm", "adjudicate"}
                    and record.status in {TicketStatus.RESOLVED, TicketStatus.CLOSED}):
                rows.append(dict(ticket_id=record.ticket_id, text=mask_personal_data(record.text),
                                 category=record.category.value, revision=record.revision,
                                 label_source="operator", at=record.updated_at))
        return rows

    def delete(self, ticket_id: str) -> bool:
        with self._transaction(ticket_id):
            self._sql("DELETE FROM feedback WHERE ticket=?", ticket_id)
            return bool(self._sql("DELETE FROM tickets WHERE id=?", ticket_id).rowcount)

    def count(self) -> int:
        with self._session():
            return int(self._sql("SELECT count(*) FROM tickets").fetchone()[0])

    def get_stats(self) -> TicketStatsResponse:
        records = self.list(limit=2147483647)
        return TicketStatsResponse(total_tickets=len(records),
            by_status=dict(Counter(r.status.value for r in records)),
            by_category=dict(Counter(r.category.value for r in records)),
            by_source=dict(Counter(r.source.value for r in records)))

    def clear(self) -> None:
        with self._transaction("all"):
            self._sql("DELETE FROM feedback")
            self._sql("DELETE FROM tickets")
