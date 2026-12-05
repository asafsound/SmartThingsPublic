"""Copy (or move) shots into a tidy folder tree. Plans first; nothing happens without --apply.

If the photos are already in a Lightroom catalog, do NOT move them with this command
(Lightroom would lose track of them). Use the XMP ratings/keywords and Lightroom smart
collections instead, or use this command in copy mode to export a "best of" folder.
"""
from __future__ import annotations

import csv
import json
import shutil
import time
from datetime import datetime
from pathlib import Path

from .db import Catalog


def _final(row):
    rating = row["user_rating"] if row["user_rating"] is not None else row["rating"]
    reject = row["user_reject"] if row["user_reject"] is not None else row["reject"]
    return rating or 0, bool(reject)


def plan(cat: Catalog, dest: Path, scheme: str = "date", min_rating: int = 0,
         include_rejects: bool = False, include_alternates: bool = True,
         include_duplicates: bool = False) -> list[tuple[str, str]]:
    from .ai import TOPICS
    labels = {k: v[0] for k, v in TOPICS.items()}
    dest = Path(dest).expanduser()
    moves: list[tuple[str, str]] = []
    for row in cat.q("SELECT * FROM shots WHERE analysis_done=1 ORDER BY taken_ts"):
        rating, reject = _final(row)
        if reject and not include_rejects:
            continue
        if rating < min_rating:
            continue
        if row["dup_of"] and not include_duplicates:
            continue
        if row["burst_id"] and not row["burst_best"] and not include_alternates:
            continue
        dt = datetime.fromisoformat(row["taken_at"][:19]) if row["taken_at"] else None
        if scheme == "date":
            sub = Path(dt.strftime("%Y")) / dt.strftime("%Y-%m-%d") if dt else Path("ללא תאריך")
        elif scheme == "event":
            first = cat.one("SELECT min(taken_at) AS t FROM shots WHERE event_id=?",
                            (row["event_id"],))
            d0 = (first["t"] or "")[:10] or "ללא תאריך"
            sub = Path(d0[:4]) / f"{d0} אירוע {row['event_id']}"
        elif scheme == "topic":
            tags = json.loads(row["tags"] or "[]")
            sub = Path(labels.get(tags[0], "אחר") if tags else "אחר")
        elif scheme == "rating":
            sub = Path("לסינון" if reject else f"{rating} כוכבים")
        else:
            raise ValueError(f"unknown scheme {scheme}")
        files = [f["path"] for f in cat.q("SELECT path FROM files WHERE shot_id=? AND missing=0",
                                          (row["id"],))]
        for name in (row["stem"] + ".xmp", row["stem"] + ".XMP"):
            side = Path(row["dir"]) / name
            if side.exists():
                files.append(str(side))
                break
        for f in files:
            moves.append((f, str(dest / sub / Path(f).name)))
    return moves


def apply(moves: list[tuple[str, str]], move: bool, log_dir: Path) -> dict:
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"organize-{int(time.time())}.csv"
    done = skipped = 0
    with open(log_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["action", "src", "dst"])
        for src, dst in moves:
            d = Path(dst)
            if d.exists():
                skipped += 1  # never overwrite
                continue
            d.parent.mkdir(parents=True, exist_ok=True)
            if move:
                shutil.move(src, dst)
            else:
                shutil.copy2(src, dst)
            w.writerow(["move" if move else "copy", src, dst])
            done += 1
    return {"done": done, "skipped_existing": skipped, "log": str(log_path)}


def undo(log_path: Path) -> dict:
    n = 0
    rows = list(csv.DictReader(open(log_path, encoding="utf-8")))
    for r in reversed(rows):
        if r["action"] == "move" and Path(r["dst"]).exists() and not Path(r["src"]).exists():
            Path(r["src"]).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(r["dst"], r["src"])
            n += 1
        elif r["action"] == "copy" and Path(r["dst"]).exists():
            Path(r["dst"]).unlink()
            n += 1
    return {"undone": n}
