"""Forgetting old records, so that the database does not grow for ever.

Every scan leaves a row (one every few seconds with synchronous directories), and jobs,
decisions and proposals stay after they are settled. What is older than ``[database]
history_days`` is deleted, a little at a time. Kept whatever their age: everything still open,
"keep it as it is" answers and rejected proposals (they stop the question from being asked
again), and the last job of a schedule.
"""

from __future__ import annotations

import sqlite3

from . import db
from .control import StopFn, check

CHUNK = 500
SCANS_KEPT = 1000            # per node, however recent they are

_JOBS = ("SELECT id FROM jobs WHERE status IN ('done', 'failed', 'cancelled') AND finished < ?"
         " AND id NOT IN (SELECT last_job_id FROM schedules WHERE last_job_id IS NOT NULL)"
         # A proposal that was not carried out still says so through its job.
         " AND NOT EXISTS (SELECT 1 FROM job_items i JOIN wanted w ON w.id = i.wanted_id"
         " WHERE i.job_id = jobs.id AND w.status = 'approved')")
_DECISIONS = ("SELECT id FROM decisions WHERE status IN ('resolved', 'obsolete') AND resolved < ?"
              " AND NOT EXISTS (SELECT 1 FROM decisions m WHERE m.parent_id = decisions.id)")
_WANTED = "SELECT id FROM wanted WHERE status = 'done' AND created < ?"


def prune(conn: sqlite3.Connection, days: int, stop: StopFn | None = None) -> int:
    """Delete the old records. Returns how many (0 days: keep everything)."""
    if days <= 0:
        return 0
    before = db.now() - days * 86400 * 1_000_000
    total = 0
    # The newest scan is never deleted: its number must not be given out again.
    newest = conn.execute("SELECT IFNULL(MAX(id), 0) FROM scans").fetchone()[0]
    for (node,) in conn.execute("SELECT id FROM nodes").fetchall():
        kept = conn.execute("SELECT id FROM scans WHERE node_id = ? ORDER BY id DESC"
                            " LIMIT 1 OFFSET ?", (node, SCANS_KEPT - 1)).fetchone()
        total += _delete(conn, "scans", "SELECT id FROM scans WHERE node_id = ? AND id < ?"
                         " AND status != 'running' AND (id < ? OR started < ?)",
                         (node, newest, kept[0] if kept else 0, before), stop)
    for table, query in (("jobs", _JOBS), ("decisions", _DECISIONS), ("wanted", _WANTED)):
        total += _delete(conn, table, query, (before,), stop)
    return total


def _delete(conn: sqlite3.Connection, table: str, query: str, args: tuple,
            stop: StopFn | None) -> int:
    ids = [r[0] for r in conn.execute(query, args)]
    for i in range(0, len(ids), CHUNK):
        check(stop)
        with db.transaction(conn, "deleting old records"):
            conn.executemany(f"DELETE FROM {table} WHERE id = ?",
                             [(x,) for x in ids[i:i + CHUNK]])
    return len(ids)
