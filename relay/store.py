import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import psycopg

from relay.accountability import AuditedDecision
from relay.models import Decision, Drill

ROOT = Path(__file__).resolve().parents[1]


class Store:
    """Store the latest checkpoint and an append-only, ordered decision history."""

    def __init__(self, database_url: str = "", sqlite_path: Path | None = None):
        if database_url and not database_url.startswith(("postgresql://", "postgres://")):
            raise ValueError("DATABASE_URL must be a PostgreSQL connection URL.")
        self.database_url = database_url
        self.path = sqlite_path or ROOT / ".relay" / "drills.sqlite3"
        self.backend = "postgresql" if database_url else "sqlite"
        self.placeholder = "%s" if database_url else "?"

    @contextmanager
    def connection(self):
        if self.database_url:
            with psycopg.connect(self.database_url, connect_timeout=5, options="-c statement_timeout=5000") as db:
                yield db
            return
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            yield db

    def initialize(self) -> None:
        if not self.database_url:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        sequence = "BIGINT GENERATED ALWAYS AS IDENTITY" if self.database_url else "INTEGER"
        with self.connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS relay_drill (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, body TEXT NOT NULL)")
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS relay_decision (
                    sequence {sequence} PRIMARY KEY,
                    id TEXT NOT NULL UNIQUE,
                    drill_id TEXT NOT NULL REFERENCES relay_drill(id),
                    body TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS relay_decision_drill ON relay_decision (drill_id, sequence)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS relay_audited_decision (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    body TEXT NOT NULL
                )
            """)

    def save(self, drill: Drill, decision: Decision | None = None) -> None:
        p = self.placeholder
        with self.connection() as db:
            db.execute(f"""
                INSERT INTO relay_drill (id, created_at, body) VALUES ({p}, {p}, {p})
                ON CONFLICT (id) DO UPDATE SET body = excluded.body
            """, (drill.id, drill.created_at.isoformat(), drill.model_dump_json()))
            if decision is not None:
                db.execute(f"INSERT INTO relay_decision (id, drill_id, body) VALUES ({p}, {p}, {p})",
                           (decision.id, drill.id, decision.model_dump_json()))

    def get(self, drill_id: str) -> Drill | None:
        with self.connection() as db:
            row = db.execute(f"SELECT body FROM relay_drill WHERE id = {self.placeholder}", (drill_id,)).fetchone()
        return Drill.model_validate_json(row[0]) if row else None

    def list(self, limit: int) -> list[Drill]:
        with self.connection() as db:
            rows = db.execute(f"SELECT body FROM relay_drill ORDER BY created_at DESC LIMIT {self.placeholder}",
                              (limit,)).fetchall()
        return [Drill.model_validate_json(row[0]) for row in rows]

    def decisions(self, drill_id: str) -> list[Decision]:
        with self.connection() as db:
            rows = db.execute(f"SELECT body FROM relay_decision WHERE drill_id = {self.placeholder} ORDER BY sequence",
                              (drill_id,)).fetchall()
        return [Decision.model_validate_json(row[0]) for row in rows]

    def save_audit(self, record: AuditedDecision) -> None:
        p = self.placeholder
        with self.connection() as db:
            db.execute(f"INSERT INTO relay_audited_decision (id, created_at, body) VALUES ({p}, {p}, {p})",
                       (record.id, record.created_at.isoformat(), record.model_dump_json()))

    def get_audit(self, record_id: str) -> AuditedDecision | None:
        with self.connection() as db:
            row = db.execute(f"SELECT body FROM relay_audited_decision WHERE id = {self.placeholder}", (record_id,)).fetchone()
        return AuditedDecision.model_validate_json(row[0]) if row else None

    def list_audits(self, limit: int) -> list[AuditedDecision]:
        with self.connection() as db:
            rows = db.execute(f"SELECT body FROM relay_audited_decision ORDER BY created_at DESC LIMIT {self.placeholder}",
                              (limit,)).fetchall()
        return [AuditedDecision.model_validate_json(row[0]) for row in rows]

    def counterfactual_audits(self, record_id: str) -> list[AuditedDecision]:
        parent = "CAST(body AS JSONB)->>'replay_of'" if self.database_url else "json_extract(body, '$.replay_of')"
        with self.connection() as db:
            rows = db.execute(
                f"SELECT body FROM relay_audited_decision WHERE {parent} = {self.placeholder} ORDER BY created_at, id",
                (record_id,),
            ).fetchall()
        return [AuditedDecision.model_validate_json(row[0]) for row in rows]
