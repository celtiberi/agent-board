"""Regression tests for SQLite thread-local read_conn lifecycle and FD cleanup."""

from __future__ import annotations

import threading
from pathlib import Path

from agent_board.store.db import Database


def test_read_conn_reaps_exited_worker_threads(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    try:
        with db.write_tx() as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO items (id) VALUES (1)")

        # Spawn and join 40 short-lived worker threads (simulating anyio thread-pool churn).
        err: list[BaseException] = []

        def _worker() -> None:
            try:
                row = db.read_conn().execute("SELECT id FROM items").fetchone()
                assert row is not None and int(row["id"]) == 1
            except BaseException as exc:
                err.append(exc)

        for _ in range(40):
            t = threading.Thread(target=_worker)
            t.start()
            t.join()
            assert not err

        # Opening a connection from a fresh thread reaps all 40 exited threads' connections.
        t_final = threading.Thread(target=lambda: db.read_conn().execute("SELECT 1").fetchone())
        t_final.start()
        t_final.join()

        with db._read_conns_lock:
            assert len(db._read_conns) <= 2
    finally:
        db.close()
