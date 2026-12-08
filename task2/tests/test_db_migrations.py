from __future__ import annotations

import sqlite3
from pathlib import Path

from gvd_core.db import Database


def test_existing_sqlite_tool_results_gain_stable_order_column(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE tool_results (job_id TEXT NOT NULL, name TEXT NOT NULL, category TEXT, status TEXT NOT NULL,"
        " exit_code INTEGER, duration_s INTEGER, findings INTEGER, reason TEXT, outputs TEXT NOT NULL DEFAULT '[]',"
        " PRIMARY KEY (job_id, name))"
    )
    connection.execute("INSERT INTO tool_results (job_id, name, status) VALUES (?, ?, ?)", ("job", "gitleaks", "ok"))
    connection.commit()
    connection.close()

    db = Database(path)
    columns = {row["name"] for row in db._all("PRAGMA table_info(tool_results)")}
    position = db._one("SELECT position FROM tool_results WHERE job_id = ?", ("job",))
    db.close()

    assert "position" in columns
    assert position is not None and position["position"] == 1
