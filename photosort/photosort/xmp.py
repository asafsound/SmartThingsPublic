"""Write decisions to Lightroom-readable XMP sidecars (DSC01234.ARW -> DSC01234.xmp).

* Original photo files are never modified.
* A sidecar that Lightroom already wrote is edited in place with exiftool, so develop
  settings in it are kept. A backup copy is taken first and every change is logged, so
  `photosort undo-xmp` can put everything back.
* JPEG-only and DNG shots keep XMP inside the file itself; touching originals is opt-in
  (`--jpeg embed`).
"""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
import time
from pathlib import Path
from xml.sax.saxutils import escape

from .db import Catalog
from .exif import ExifTool

PREFIX = "PhotoSort"
LABEL_REJECT = "Red"

MINIMAL = """<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="photosort">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:dc="http://purl.org/dc/elements/1.1/"
    xmlns:lr="http://ns.adobe.com/lightroom/1.0/"
   xmp:Rating="{rating}"{label}>{keywords}
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>
"""


def keywords_for(row, topic_labels: dict[str, str]) -> list[str]:
    """Hierarchical keywords, e.g. 'PhotoSort|נושא|שקיעה וזריחה'."""
    kws = []
    rating = row["user_rating"] if row["user_rating"] is not None else row["rating"]
    reject = row["user_reject"] if row["user_reject"] is not None else row["reject"]
    reasons = json.loads(row["reasons"] or "[]")
    if reject:
        kws.append(f"{PREFIX}|לסינון")
        for r in reasons:
            if r in ("מטושטשת", "שרופה (לבנה)", "כמעט שחורה"):
                kws.append(f"{PREFIX}|לסינון|{r}")
    elif rating and rating >= 4:
        kws.append(f"{PREFIX}|נבחרות")
    if row["burst_id"] and not row["burst_best"]:
        kws.append(f"{PREFIX}|רצף|חלופות")
    if row["burst_id"] and row["burst_best"]:
        kws.append(f"{PREFIX}|רצף|הנבחרת ברצף")
    if row["dup_of"]:
        kws.append(f"{PREFIX}|כפולות")
    for t in json.loads(row["tags"] or "[]"):
        if t in topic_labels:
            kws.append(f"{PREFIX}|נושא|{topic_labels[t]}")
    return kws


def _flat(kws: list[str]) -> list[str]:
    leaves = []
    for k in kws:
        leaf = k.split("|")[-1]
        if leaf not in leaves:
            leaves.append(leaf)
    return leaves


def _kw_xml(kws: list[str]) -> str:
    if not kws:
        return ""
    subj = "\n".join(f"     <rdf:li>{escape(k)}</rdf:li>" for k in _flat(kws))
    hier = "\n".join(f"     <rdf:li>{escape(k)}</rdf:li>" for k in kws)
    return ("\n   <dc:subject>\n    <rdf:Bag>\n" + subj + "\n    </rdf:Bag>\n   </dc:subject>"
            "\n   <lr:hierarchicalSubject>\n    <rdf:Bag>\n" + hier +
            "\n    </rdf:Bag>\n   </lr:hierarchicalSubject>")


def _sidecar_for(row) -> Path:
    d = Path(row["dir"])
    for name in (row["stem"] + ".xmp", row["stem"] + ".XMP"):
        if (d / name).exists():
            return d / name
    return d / (row["stem"] + ".xmp")


def write_xmp(cat: Catalog, cache_dir: Path, overwrite_ratings: bool = False,
              jpeg_mode: str = "skip", dry_run: bool = False, only_changed: bool = True) -> dict:
    from .ai import TOPICS
    labels = {k: v[0] for k, v in TOPICS.items()}
    cache_dir = Path(cache_dir)
    backup_dir = cache_dir / "xmp-backup"
    log_path = cache_dir / "xmp-log.csv"
    rows = cat.q("SELECT * FROM shots WHERE analysis_done=1 AND rating IS NOT NULL"
                 + (" AND xmp_written=0" if only_changed else ""))
    stats = {"created": 0, "updated": 0, "skipped_jpeg": 0, "kept_user_rating": 0, "errors": 0}
    et = None if dry_run else ExifTool()
    new_log = not log_path.exists()
    logf = None if dry_run else open(log_path, "a", newline="", encoding="utf-8")
    log = csv.writer(logf) if logf else None
    if log and new_log:
        log.writerow(["time", "action", "path", "backup"])
    try:
        for row in rows:
            rating = row["user_rating"] if row["user_rating"] is not None else row["rating"]
            reject = row["user_reject"] if row["user_reject"] is not None else row["reject"]
            if row["existing_rating"] and row["existing_rating"] > 0 and not overwrite_ratings \
                    and row["user_rating"] is None:
                rating = None  # photographer already rated it: keep theirs, only add keywords
                stats["kept_user_rating"] += 1
            kws = keywords_for(row, labels)
            raw_sidecar = row["has_raw"] and not row["primary_path"].lower().endswith(".dng")
            if not raw_sidecar:
                if jpeg_mode != "embed":
                    stats["skipped_jpeg"] += 1
                    continue
                target = Path(row["primary_path"])
                exists = True
            else:
                target = _sidecar_for(row)
                exists = target.exists()
            if dry_run:
                stats["updated" if exists else "created"] += 1
                continue
            try:
                if not exists:
                    label = f'\n   xmp:Label="{LABEL_REJECT}"' if reject else ""
                    target.write_text(MINIMAL.format(rating=rating or 0, label=label,
                                                     keywords=_kw_xml(kws)), encoding="utf-8")
                    log.writerow([time.time(), "created", str(target), ""])
                    stats["created"] += 1
                else:
                    bk = backup_dir / (hashlib.sha1(str(target).encode()).hexdigest()[:16]
                                       + "_" + target.name)
                    bk.parent.mkdir(parents=True, exist_ok=True)
                    if not bk.exists():
                        shutil.copy2(target, bk)
                    _edit_existing(et, target, rating, reject, kws,
                                   keep_original=(not raw_sidecar))
                    log.writerow([time.time(), "modified", str(target), str(bk)])
                    stats["updated"] += 1
                cat.update_shot(row["id"], xmp_written=1)
            except Exception as e:
                stats["errors"] += 1
                cat.update_shot(row["id"], analysis_error=f"xmp: {e}")
            if (stats["created"] + stats["updated"]) % 200 == 0:
                cat.commit()
        cat.commit()
    finally:
        if et:
            et.close()
        if logf:
            logf.close()
    return stats


def _edit_existing(et: ExifTool, target: Path, rating, reject, kws: list[str],
                   keep_original: bool) -> None:
    md = json.loads(et.execute("-json", "-XMP-dc:Subject", "-XMP-lr:HierarchicalSubject",
                               "-XMP-xmp:Label", str(target)).decode("utf-8") or "[{}]")[0]

    def as_list(v):
        if v is None:
            return []
        return v if isinstance(v, list) else [v]

    leaves_ours = set(_flat(kws)) | {"לסינון", "נבחרות", "חלופות", "הנבחרת ברצף", "כפולות"}
    hier_old = [str(h) for h in as_list(md.get("HierarchicalSubject"))
                if not str(h).startswith(PREFIX + "|")]
    old_ours_leaves = {str(h).split("|")[-1] for h in as_list(md.get("HierarchicalSubject"))
                       if str(h).startswith(PREFIX + "|")}
    subj_old = [str(s) for s in as_list(md.get("Subject"))
                if str(s) not in old_ours_leaves and str(s) not in leaves_ours]
    args = [] if keep_original else ["-overwrite_original"]
    if rating is not None:
        args.append(f"-XMP-xmp:Rating={rating}")
    if reject:
        args.append(f"-XMP-xmp:Label={LABEL_REJECT}")
    elif md.get("Label") == LABEL_REJECT:
        args.append("-XMP-xmp:Label=")
    args.append("-XMP-dc:Subject=")
    args += [f"-XMP-dc:Subject={s}" for s in subj_old + _flat(kws)]
    args.append("-XMP-lr:HierarchicalSubject=")
    args += [f"-XMP-lr:HierarchicalSubject={h}" for h in hier_old + kws]
    args.append(str(target))
    out = et.write(args)
    if "1 image files updated" not in out and "1 files updated" not in out \
            and "unchanged" not in out:
        raise RuntimeError(out.strip()[:200] or "exiftool did not update the file")


def undo_xmp(cache_dir: Path, cat: Catalog | None = None) -> dict:
    log_path = Path(cache_dir) / "xmp-log.csv"
    if not log_path.exists():
        return {"removed": 0, "restored": 0}
    removed = restored = 0
    rows = list(csv.DictReader(open(log_path, encoding="utf-8")))
    done: set[str] = set()
    for r in reversed(rows):
        p = Path(r["path"])
        if r["path"] in done:
            continue
        first = next(x for x in rows if x["path"] == r["path"])  # earliest action wins
        if first["action"] == "created":
            if p.exists():
                p.unlink()
                removed += 1
        elif first["backup"] and Path(first["backup"]).exists():
            shutil.copy2(first["backup"], p)
            restored += 1
        done.add(r["path"])
    log_path.rename(log_path.with_suffix(f".undone-{int(time.time())}.csv"))
    if cat:
        cat.x("UPDATE shots SET xmp_written=0")
        cat.commit()
    return {"removed": removed, "restored": restored}
