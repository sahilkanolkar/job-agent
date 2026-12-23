"""Application tracker. Data lives in the private career-data repo, never here."""
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

CAREER_DATA = Path.home() / "Documents" / "Projects" / "career-data"
DB_PATH = CAREER_DATA / "applications" / "tracker.db"

STATUSES = (
    "new", "triaged_out", "scored", "shortlisted", "approved",
    "applied", "interviewing", "offer", "rejected", "withdrawn", "closed",
)

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS postings (
    id          INTEGER PRIMARY KEY,
    company     TEXT NOT NULL,
    title       TEXT NOT NULL,
    location    TEXT,
    url         TEXT,
    url_key     TEXT UNIQUE,
    source      TEXT NOT NULL,
    gmail_id    TEXT,
    status      TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ({", ".join(repr(s) for s in STATUSES)})),
    fit_score   REAL,
    notes       TEXT,
    first_seen  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    posting_id  INTEGER NOT NULL REFERENCES postings(id),
    at          TEXT NOT NULL,
    from_status TEXT,
    to_status   TEXT NOT NULL,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS processed_emails (
    gmail_id       TEXT PRIMARY KEY,
    processed_at   TEXT NOT NULL,
    postings_found INTEGER NOT NULL
);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def add_posting(conn, company, title, source, url=None, url_key=None,
                location=None, gmail_id=None, status="new", notes=None):
    """Insert a posting. Returns its id, or None if url_key already exists."""
    ts = now()
    cur = conn.execute(
        """INSERT OR IGNORE INTO postings
           (company, title, location, url, url_key, source, gmail_id,
            status, notes, first_seen, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (company, title, location, url, url_key, source, gmail_id,
         status, notes, ts, ts),
    )
    if cur.rowcount == 0:
        return None
    conn.execute(
        "INSERT INTO events (posting_id, at, to_status, note) VALUES (?, ?, ?, ?)",
        (cur.lastrowid, ts, status, "created"),
    )
    conn.commit()
    return cur.lastrowid


def set_status(conn, posting_id, status, note=None):
    if status not in STATUSES:
        raise ValueError(f"Unknown status: {status}")
    row = conn.execute("SELECT status FROM postings WHERE id = ?", (posting_id,)).fetchone()
    if row is None:
        raise ValueError(f"No posting with id {posting_id}")
    ts = now()
    conn.execute("UPDATE postings SET status = ?, updated_at = ? WHERE id = ?",
                 (status, ts, posting_id))
    conn.execute(
        "INSERT INTO events (posting_id, at, from_status, to_status, note) VALUES (?, ?, ?, ?, ?)",
        (posting_id, ts, row["status"], status, note),
    )
    conn.commit()


def summary(conn):
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM postings GROUP BY status ORDER BY n DESC"
    ).fetchall()
    return {r["status"]: r["n"] for r in rows}


if __name__ == "__main__":
    conn = connect()
    if len(sys.argv) > 1 and sys.argv[1] == "seed-openai":
        pid = add_posting(
            conn, company="OpenAI",
            title="Program Manager, Critical Harm Operations",
            location="Toronto (remote, Ontario)",
            url="https://openai.com/careers/program-manager-critical-harm-operations-toronto-ontario-remote/",
            url_key="openai:program-manager-critical-harm-operations-toronto",
            source="manual", status="applied",
            notes="Applied 2026-12-22 with Sahil_Kanolkar_PM_OpenAI_2026.docx",
        )
        print("Seeded OpenAI application" if pid else "OpenAI application already recorded")
    print("Tracker:", DB_PATH)
    print("Postings by status:", summary(conn) or "none yet")
