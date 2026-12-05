"""Stage 1: find every photo under the given folders and pair RAW + JPEG twins into shots.
Stage 2: read camera metadata for each shot with exiftool."""
from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from . import HEIF_EXTS, IMAGE_EXTS, JPEG_EXTS, RAW_EXTS
from .db import Catalog
from .exif import ExifTool

SKIP_DIR_SUFFIXES = (".lrdata", ".lrcat-data", ".photoslibrary", ".photosort")
SKIP_DIR_NAMES = {"@eaDir", ".Trashes", ".Spotlight-V100", ".fseventsd", "$RECYCLE.BIN",
                  "System Volume Information", "Lightroom Settings"}

Progress = Callable[[str, int, int], None]


def _kind(ext: str) -> str | None:
    if ext in RAW_EXTS:
        return "raw"
    if ext in JPEG_EXTS:
        return "jpeg"
    if ext in HEIF_EXTS:
        return "heif"
    return None


def iter_images(roots: Iterable[Path]) -> Iterable[Path]:
    for root in roots:
        root = Path(root).expanduser()
        if root.is_file():
            if root.suffix.lower() in IMAGE_EXTS:
                yield root
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames
                           if not d.startswith(".") and d not in SKIP_DIR_NAMES
                           and not d.lower().endswith(SKIP_DIR_SUFFIXES)]
            for name in filenames:
                if name.startswith("._") or name.startswith("."):
                    continue  # macOS resource forks on exFAT cards/drives
                if Path(name).suffix.lower() in IMAGE_EXTS:
                    yield Path(dirpath) / name


def quick_hash(path: Path, size: int, sample: int = 65536) -> str:
    """Hash of size + first/last 64 KB. Enough to spot byte-identical copies cheaply."""
    h = hashlib.blake2b(digest_size=16)
    h.update(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(sample))
        if size > 2 * sample:
            f.seek(-sample, os.SEEK_END)
            h.update(f.read(sample))
    return h.hexdigest()


def scan(cat: Catalog, roots: list[Path], progress: Progress | None = None) -> dict:
    roots = [Path(r).expanduser().resolve() for r in roots]
    seen: set[str] = set()
    added = changed = 0
    n = 0
    for path in iter_images(roots):
        n += 1
        try:
            st = path.stat()
        except OSError:
            continue
        p = str(path)
        seen.add(p)
        ext = path.suffix.lower()
        row = cat.one("SELECT id, size, mtime FROM files WHERE path=?", (p,))
        if row and row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 1e-3:
            cat.x("UPDATE files SET missing=0 WHERE id=?", (row["id"],))
        else:
            try:
                qh = quick_hash(path, st.st_size)
            except OSError:
                continue
            if row:
                cat.x("UPDATE files SET size=?, mtime=?, quick_hash=?, missing=0 WHERE id=?",
                      (st.st_size, st.st_mtime, qh, row["id"]))
                changed += 1
            else:
                cat.x("INSERT INTO files(path, dir, stem, ext, kind, size, mtime, quick_hash)"
                      " VALUES(?,?,?,?,?,?,?,?)",
                      (p, str(path.parent), path.stem, ext, _kind(ext), st.st_size,
                       st.st_mtime, qh))
                added += 1
        if n % 500 == 0:
            cat.commit()
            if progress:
                progress("scan", n, 0)
    cat.commit()

    # mark files under these roots that disappeared (e.g. deleted, or a drive was renamed)
    missing = 0
    for row in cat.q("SELECT id, path FROM files WHERE missing=0"):
        if row["path"] not in seen and any(row["path"].startswith(str(r) + os.sep) or
                                           row["path"] == str(r) for r in roots):
            cat.x("UPDATE files SET missing=1 WHERE id=?", (row["id"],))
            missing += 1
    cat.commit()
    _pair(cat)
    return {"found": n, "added": added, "changed": changed, "missing": missing}


def _pair(cat: Catalog) -> None:
    """Group files with the same folder + filename stem into one shot (ARW + JPG twins)."""
    groups: dict[tuple[str, str], list] = {}
    for row in cat.q("SELECT id, path, dir, stem, kind, shot_id FROM files WHERE missing=0"):
        groups.setdefault((row["dir"], row["stem"].lower()), []).append(row)
    for (d, stem_l), rows in groups.items():
        raws = [r for r in rows if r["kind"] == "raw"]
        jpgs = [r for r in rows if r["kind"] in ("jpeg", "heif")]
        primary = (raws or jpgs)[0]
        existing = cat.one("SELECT id FROM shots WHERE dir=? AND lower(stem)=?", (d, stem_l))
        if existing:
            sid = existing["id"]
            cat.x("UPDATE shots SET primary_path=?, has_raw=?, has_jpeg=?, stem=? WHERE id=?",
                  (primary["path"], int(bool(raws)), int(bool(jpgs)), primary["stem"], sid))
            # a twin appeared or the primary changed: refresh metadata/analysis later
            if any(r["shot_id"] is None for r in rows):
                cat.x("UPDATE shots SET meta_done=0, analysis_done=0, ai_done=0 WHERE id=?",
                      (sid,))
        else:
            sid = cat.x("INSERT INTO shots(dir, stem, primary_path, has_raw, has_jpeg)"
                        " VALUES(?,?,?,?,?)",
                        (d, primary["stem"], primary["path"], int(bool(raws)),
                         int(bool(jpgs)))).lastrowid
        cat.x(f"UPDATE files SET shot_id=? WHERE id IN ({','.join('?' * len(rows))})",
              (sid, *[r["id"] for r in rows]))
    # shots whose files all went missing
    cat.x("DELETE FROM shots WHERE id NOT IN (SELECT shot_id FROM files WHERE missing=0"
          " AND shot_id IS NOT NULL)")
    cat.commit()


def _parse_dt(value, subsec) -> tuple[str | None, float | None]:
    if not value or not isinstance(value, str):
        return None, None
    s = value.strip()[:19]
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    else:
        return None, None
    frac = 0.0
    if subsec not in (None, ""):
        digits = "".join(ch for ch in str(subsec) if ch.isdigit())
        if digits:
            frac = int(digits) / (10 ** len(digits))
    ts = (dt - datetime(1970, 1, 1)).total_seconds() + frac
    iso = dt.isoformat() + (f"{frac:.3f}"[1:] if frac else "")
    return iso, ts


def _num(v):
    if v in (None, "", "undef"):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        try:
            if isinstance(v, str) and "/" in v:
                a, b = v.split("/", 1)
                return float(a) / float(b)
        except (ValueError, ZeroDivisionError):
            pass
    return None


def read_metadata(cat: Catalog, et: ExifTool, batch: int = 40,
                  progress: Progress | None = None) -> int:
    todo = cat.q("SELECT id, primary_path FROM shots WHERE meta_done=0 ORDER BY id")
    done = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        by_path = {r["primary_path"]: r["id"] for r in chunk}
        for md in et.metadata(list(by_path)):
            sid = by_path.get(md.get("SourceFile"))
            if sid is None:
                continue
            dto = md.get("DateTimeOriginal") or md.get("CreateDate")
            iso, ts = _parse_dt(dto, md.get("SubSecTimeOriginal"))
            if ts is None:  # no EXIF date: fall back to the file's modification time
                st = os.stat(md["SourceFile"])
                dt = datetime.fromtimestamp(st.st_mtime)
                iso, ts = dt.isoformat(), (dt - datetime(1970, 1, 1)).total_seconds()
            rating = md.get("Rating")
            cat.update_shot(
                sid, taken_at=iso, taken_ts=ts,
                camera=md.get("Model"),
                serial=str(md.get("SerialNumber") or md.get("InternalSerialNumber") or "") or None,
                lens=md.get("LensModel") or md.get("LensID"),
                iso=_num(md.get("ISO")), shutter=_num(md.get("ExposureTime")),
                aperture=_num(md.get("FNumber")), focal=_num(md.get("FocalLength")),
                width=int(_num(md.get("ImageWidth")) or 0) or None,
                height=int(_num(md.get("ImageHeight")) or 0) or None,
                orientation=int(_num(md.get("Orientation")) or 1),
                gps_lat=_num(md.get("GPSLatitude")), gps_lon=_num(md.get("GPSLongitude")),
                existing_rating=int(rating) if _num(rating) is not None else None,
                meta_done=1)
            done += 1
        # files exiftool returned nothing for: mark done so we don't loop forever
        for r in chunk:
            cat.x("UPDATE shots SET meta_done=1 WHERE id=? AND meta_done=0", (r["id"],))
        cat.commit()
        if progress:
            progress("metadata", min(i + batch, len(todo)), len(todo))
    _sidecar_ratings(cat)
    return done


def _sidecar_ratings(cat: Catalog) -> None:
    """Respect ratings the photographer already gave in Lightroom (saved to .xmp sidecars)."""
    import re
    pat = re.compile(rb'xmp:Rating(?:="|>)(-?\d)')
    for row in cat.q("SELECT id, dir, stem FROM shots WHERE has_raw=1"):
        for name in (row["stem"] + ".xmp", row["stem"] + ".XMP"):
            p = Path(row["dir"]) / name
            if p.exists():
                try:
                    m = pat.search(p.read_bytes()[:200000])
                except OSError:
                    m = None
                if m:
                    cat.update_shot(row["id"], existing_rating=int(m.group(1)))
                break
    cat.commit()
