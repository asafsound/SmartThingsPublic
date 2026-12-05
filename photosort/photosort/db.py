"""SQLite catalog. Every stage stores its results here so a multi-day run can stop and resume."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY,
    path        TEXT UNIQUE NOT NULL,
    dir         TEXT NOT NULL,
    stem        TEXT NOT NULL,
    ext         TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- raw | jpeg | heif
    size        INTEGER NOT NULL,
    mtime       REAL NOT NULL,
    shot_id     INTEGER,
    quick_hash  TEXT,                   -- size + head/tail sample, for exact-duplicate detection
    missing     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS files_shot ON files(shot_id);
CREATE INDEX IF NOT EXISTS files_dirstem ON files(dir, stem);

-- A shot = one exposure: an ARW, its JPEG twin and its XMP sidecar share one row.
CREATE TABLE IF NOT EXISTS shots (
    id              INTEGER PRIMARY KEY,
    dir             TEXT NOT NULL,
    stem            TEXT NOT NULL,
    primary_path    TEXT NOT NULL,      -- RAW if present, else JPEG/HEIF
    has_raw         INTEGER NOT NULL DEFAULT 0,
    has_jpeg        INTEGER NOT NULL DEFAULT 0,
    -- metadata
    taken_at        TEXT,               -- ISO local time incl. sub-seconds
    taken_ts        REAL,               -- seconds, naive local, for ordering
    camera          TEXT,
    serial          TEXT,
    lens            TEXT,
    iso             REAL,
    shutter         REAL,
    aperture        REAL,
    focal           REAL,
    width           INTEGER,
    height          INTEGER,
    orientation     INTEGER,
    gps_lat         REAL,
    gps_lon         REAL,
    existing_rating INTEGER,            -- rating already in the camera file / sidecar
    meta_done       INTEGER NOT NULL DEFAULT 0,
    -- preview + classic analysis
    thumb           TEXT,               -- relative path of review thumbnail in the cache
    analysis_done   INTEGER NOT NULL DEFAULT 0,
    analysis_error  TEXT,
    sharp           REAL,               -- log10 Laplacian variance, best region
    sharp_global    REAL,
    face_count      INTEGER,
    face_sharp      REAL,
    eyes_missing    INTEGER,            -- frontal faces where no open eye was found
    exposure_mean   REAL,
    clip_hi         REAL,               -- fraction of blown highlights
    clip_lo         REAL,               -- fraction of crushed shadows
    dhash           TEXT,               -- 64-bit perceptual hash, hex
    -- AI
    ai_done         INTEGER NOT NULL DEFAULT 0,
    aesthetic       REAL,               -- LAION aesthetic predictor, roughly 1..10
    tags            TEXT,               -- JSON list of topic keys
    embedding       BLOB,               -- float16 CLIP embedding (normalised)
    -- grouping / decisions
    burst_id        INTEGER,
    burst_size      INTEGER,
    burst_best      INTEGER,
    dup_of          INTEGER,            -- shot id this one duplicates (exact copy elsewhere)
    event_id        INTEGER,
    score           REAL,
    rating          INTEGER,            -- 0..5 decided by photosort
    reject          INTEGER NOT NULL DEFAULT 0,
    reasons         TEXT,               -- JSON list of human readable reasons
    user_rating     INTEGER,            -- override from the review page
    user_reject     INTEGER,
    xmp_written     INTEGER NOT NULL DEFAULT 0,
    UNIQUE(dir, stem)
);
CREATE INDEX IF NOT EXISTS shots_time ON shots(taken_ts);

CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


class Catalog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=60)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # -- helpers -----------------------------------------------------------------
    def q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()):
        row = self.conn.execute(sql, tuple(params)).fetchone()
        return row

    def x(self, sql: str, params: Iterable[Any] = ()):
        return self.conn.execute(sql, tuple(params))

    def update_shot(self, shot_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE shots SET {cols} WHERE id=?", (*fields.values(), shot_id))

    def commit(self) -> None:
        self.conn.commit()

    def get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT v FROM kv WHERE k=?", (key,))
        return json.loads(row["v"]) if row else default

    def set(self, key: str, value: Any) -> None:
        self.x("INSERT INTO kv(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
               (key, json.dumps(value)))
        self.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()
