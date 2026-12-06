"""Private per-file journal. The report is an atomic projection of saved rows."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .reports import available_name, validate_report


@contextmanager
def open_jobs(data_path, *, create=False):
    path = Path(data_path).resolve(strict=True) / "ed2k-jobs.sqlite3"
    if path.is_symlink():
        raise ValueError("Invalid job database path")
    if create and not path.exists():
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
    if not path.exists():
        yield None
        return
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError("Invalid job database path")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if create:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY, path TEXT NOT NULL, batch INTEGER NOT NULL, started TEXT NOT NULL,
                    report TEXT NOT NULL UNIQUE, planned INTEGER NOT NULL DEFAULT 0,
                    finished INTEGER NOT NULL DEFAULT 0, published_through INTEGER NOT NULL DEFAULT 0,
                    report_stamp TEXT
                );
                CREATE TABLE IF NOT EXISTS items (
                    job INTEGER NOT NULL REFERENCES jobs(id),
                    number INTEGER NOT NULL, path TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending', stamp TEXT, link TEXT, prior_report TEXT,
                    PRIMARY KEY(job, number)
                );
                CREATE INDEX IF NOT EXISTS saved_file ON items(path, stamp) WHERE status = 'written';
            """)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'items'").fetchone():
            # v1.3.1 also stored device/inode/ctime. Dedup now intentionally
            # uses only full path + size + mtime, so retain the useful fields.
            for row in db.execute(
                "SELECT job, number, stamp FROM items WHERE stamp GLOB '*:*:*:*:*'"
            ):
                parts = row["stamp"].split(":")
                if len(parts) == 5 and all(part.isdigit() for part in parts):
                    db.execute("UPDATE items SET stamp = ? WHERE job = ? AND number = ?",
                               (f"{parts[2]}:{parts[3]}", row["job"], row["number"]))
            db.commit()
        yield db


def create_job(db, data_path, path, batch, started):
    reserved = {row[0] for row in db.execute("SELECT report FROM jobs")}
    filename = available_name(data_path, started, reserved)
    with db:
        return db.execute("INSERT INTO jobs(path, batch, started, report) VALUES (?, ?, ?, ?)",
                          (str(path), batch, started.isoformat(), filename)).lastrowid


def get_job(db, job):
    if db is not None:
        return db.execute("SELECT * FROM jobs WHERE id = ? AND finished = 0", (job,)).fetchone()
    return None


def report_in_use(db, filename):
    return db is not None and db.execute(
        """SELECT 1 FROM jobs j WHERE j.finished = 0 AND
           (j.report = ? OR EXISTS (SELECT 1 FROM items i WHERE i.job = j.id AND i.prior_report = ?))
           LIMIT 1""", (filename, filename)).fetchone() is not None


def unfinished(db):
    if db is None:
        return []
    return db.execute("""
        SELECT j.id, j.path, j.started, j.planned, COUNT(i.number) AS total,
               COUNT(CASE WHEN i.status = 'pending' THEN 1 END) AS remaining
        FROM (SELECT * FROM jobs WHERE finished = 0 ORDER BY id DESC LIMIT 8) j
        LEFT JOIN items i ON j.id = i.job GROUP BY j.id ORDER BY j.id DESC
    """).fetchall()


def plan_job(db, job, targets):
    with db:
        db.executemany("INSERT INTO items(job, number, path) VALUES (?, ?, ?)",
                       ((job, number, str(path)) for number, path in enumerate(targets, 1)))
        db.execute("UPDATE jobs SET planned = 1 WHERE id = ?", (job,))


def job_items(db, job):
    return db.execute("SELECT * FROM items WHERE job = ? ORDER BY number", (job,)).fetchall()


def record(db, job, number, status, *, stamp=None, link=None, prior_report=None):
    with db:
        db.execute("UPDATE items SET status = ?, stamp = ?, link = ?, prior_report = ? WHERE job = ? AND number = ?",
                   (status, stamp, link, prior_report, job, number))


def mark_published(db, job, number, stamp):
    with db:
        db.execute("UPDATE jobs SET published_through = MAX(published_through, ?), report_stamp = ? WHERE id = ?",
                   (number, stamp, job))


def finish(db, job):
    with db:
        db.execute("UPDATE jobs SET finished = 1 WHERE id = ?", (job,))


def existing_report(db, data_path, path, stamp):
    for row in db.execute("""
        SELECT j.report FROM items i JOIN jobs j ON j.id = i.job
        WHERE i.path = ? AND i.stamp = ? AND i.status = 'written' AND i.number <= j.published_through
        ORDER BY j.id DESC
    """, (str(path), stamp)):
        try:
            validate_report(data_path, row["report"])
            return row["report"]
        except (OSError, ValueError, RuntimeError):
            continue
    return None
