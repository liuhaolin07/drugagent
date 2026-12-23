"""SQLite run history with independent connections and parameterized queries.

Reconstructed for the preview branch from the existing schemas and regression
tests because the remote source package omitted this directory.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from drugagent.schemas import RunDetail, RunSummary


class RunHistoryStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("""CREATE TABLE IF NOT EXISTS preview_runs (
                run_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                search_text TEXT NOT NULL,
                payload TEXT NOT NULL
            )""")

    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def save_run(self, detail: RunDetail) -> None:
        search = " ".join([detail.topic, *detail.candidate_names,
                           detail.parent_name or ""]).casefold()
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """INSERT INTO preview_runs (run_id, created_at, search_text, payload)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(run_id) DO UPDATE SET
                   created_at=excluded.created_at, search_text=excluded.search_text,
                   payload=excluded.payload""",
                (detail.run_id, detail.created_at, search, detail.model_dump_json()),
            )

    def count(self) -> int:
        with closing(self._connect()) as connection:
            return int(connection.execute("SELECT COUNT(*) FROM preview_runs").fetchone()[0])

    def list_runs(self, limit: int = 50, query: str | None = None) -> list[RunSummary]:
        bounded = max(1, min(int(limit), 200))
        term = (query or "").strip().casefold()
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT payload FROM preview_runs
                   WHERE (? = '' OR instr(search_text, ?) > 0)
                   ORDER BY created_at DESC, run_id DESC LIMIT ?""",
                (term, term, bounded),
            ).fetchall()
        return [RunSummary.model_validate_json(row[0]) for row in rows]

    def get_run(self, run_id: str) -> RunDetail | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT payload FROM preview_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return RunDetail.model_validate_json(row[0]) if row else None

    def delete_run(self, run_id: str) -> bool:
        with closing(self._connect()) as connection, connection:
            result = connection.execute("DELETE FROM preview_runs WHERE run_id = ?", (run_id,))
            return result.rowcount > 0
