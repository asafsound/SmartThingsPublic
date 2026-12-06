"""Stage 5: group bursts / duplicates / events, score every shot and decide star ratings."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import numpy as np

from .db import Catalog


@dataclass
class Settings:
    burst_gap: float = 2.0          # seconds between frames of one burst
    series_gap: float = 45.0        # near-identical frames this close also count as one moment
    burst_hamming: int = 20         # dHash distance for "same scene" inside a burst gap
    series_hamming: int = 10        # stricter similarity for the longer series gap
    burst_cosine: float = 0.90      # CLIP similarity (used when AI ran)
    series_cosine: float = 0.95
    event_gap_hours: float = 4.0
    blur_reject: float = 1.1        # log10 below the library median sharpness -> reject
    blur_soft: float = 0.6          # -> penalty only
    # how many frames of one burst / series to keep (the rest become "alternates")
    burst_keep_max: int = 3         # at most this many keepers per burst (1 = only the single best)
    burst_keep_every: int = 6       # one keeper per this many frames: 2-6 frames -> 1, 7-12 -> 2, 13+ -> 3
    burst_keep_margin: float = 0.12 # an extra keeper must score within this of the burst's best frame
    keep_same_hamming: int = 10     # keepers must differ: dHash distance above this...
    keep_same_cosine: float = 0.975 # ...and CLIP similarity below this (when AI ran)
    stars: list = field(default_factory=lambda: [0.03, 0.09, 0.20, 0.30])  # 5,4,3,2 star shares


def _ham(a: str | None, b: str | None) -> int:
    if not a or not b:
        return 64
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _cos(a: bytes | None, b: bytes | None) -> float | None:
    if not a or not b:
        return None
    va = np.frombuffer(a, dtype=np.float16).astype(np.float32)
    vb = np.frombuffer(b, dtype=np.float16).astype(np.float32)
    return float(va @ vb)


def _pct_rank(values: dict[int, float]) -> dict[int, float]:
    if not values:
        return {}
    ids = list(values)
    arr = np.array([values[i] for i in ids])
    order = arr.argsort().argsort()
    n = max(1, len(ids) - 1)
    return {i: float(order[k]) / n for k, i in enumerate(ids)}


def keep_quota(n: int, s: Settings) -> int:
    """How many keepers a burst of n frames may have."""
    if n <= 1:
        return n
    return max(1, min(s.burst_keep_max, -(-n // max(1, s.burst_keep_every))))


def _same_moment(a, b, s: Settings) -> bool:
    if _ham(a["dhash"], b["dhash"]) <= s.keep_same_hamming:
        return True
    cos = _cos(a["embedding"], b["embedding"])
    return cos is not None and cos >= s.keep_same_cosine


def pick_keepers(members: list[int], by_id: dict, decisions: dict, s: Settings) -> list[int]:
    """Best-first greedy pick: the top frame, then frames close in score that look different."""
    scored = [m for m in members if decisions[m]["score"] is not None]
    cand = [m for m in scored if not decisions[m]["reject"]] or scored
    if not cand:
        return []
    cand.sort(key=lambda m: decisions[m]["score"], reverse=True)
    picks = [cand[0]]
    quota = keep_quota(len(members), s)
    floor = decisions[cand[0]]["score"] - s.burst_keep_margin
    for m in cand[1:]:
        if len(picks) >= quota or decisions[m]["score"] < floor:
            break
        if decisions[m]["reject"]:
            continue
        if not any(_same_moment(by_id[m], by_id[p], s) for p in picks):
            picks.append(m)
    return picks


def group(cat: Catalog, s: Settings) -> dict:
    rows = cat.q("SELECT id, camera, serial, taken_ts, dhash, embedding, analysis_error"
                 " FROM shots WHERE analysis_done=1 AND taken_ts IS NOT NULL"
                 " ORDER BY coalesce(serial, camera, ''), taken_ts, id")
    cat.x("UPDATE shots SET burst_id=NULL, burst_size=NULL, burst_best=NULL, dup_of=NULL,"
          " event_id=NULL")

    # -- exact duplicates: byte-identical primary file in two places -------------------
    dup_of: dict[int, int] = {}
    seen: dict[str, int] = {}
    for r in cat.q("SELECT s.id, f.quick_hash FROM shots s JOIN files f ON f.path=s.primary_path"
                   " WHERE f.missing=0 ORDER BY s.has_raw DESC, s.has_jpeg DESC, s.id"):
        if r["quick_hash"] in seen:
            dup_of[r["id"]] = seen[r["quick_hash"]]
        else:
            seen[r["quick_hash"]] = r["id"]
    # same exposure imported twice (same body, same sub-second time, same file name);
    # keep the copy that has the RAW
    same: dict[tuple, list] = {}
    for r in cat.q("SELECT id, taken_at, coalesce(serial, camera, '') body, lower(stem) st, has_raw"
                   " FROM shots WHERE taken_at IS NOT NULL"):
        if r["id"] not in dup_of:
            same.setdefault((r["taken_at"], r["body"], r["st"]), []).append(r)
    for group_rows in same.values():
        if len(group_rows) > 1:
            group_rows.sort(key=lambda r: (-r["has_raw"], r["id"]))
            for r in group_rows[1:]:
                dup_of[r["id"]] = group_rows[0]["id"]
    for sid, orig in dup_of.items():
        cat.update_shot(sid, dup_of=orig)
    dups = len(dup_of)

    # -- bursts / series of the same moment (per camera body, duplicates left out) -------
    bursts: list[list] = []
    prev = None
    for r in rows:
        if r["id"] in dup_of:
            continue
        same_body = prev is not None and (prev["serial"] or prev["camera"]) == (r["serial"] or r["camera"])
        joined = False
        if same_body and not r["analysis_error"] and not prev["analysis_error"]:
            gap = r["taken_ts"] - prev["taken_ts"]
            ham = _ham(prev["dhash"], r["dhash"])
            cos = _cos(prev["embedding"], r["embedding"])
            if gap <= s.burst_gap and (ham <= s.burst_hamming or (cos or 0) >= s.burst_cosine):
                joined = True
            elif gap <= s.series_gap and (ham <= s.series_hamming or (cos or 0) >= s.series_cosine):
                joined = True
        if joined:
            bursts[-1].append(r["id"])
        else:
            bursts.append([r["id"]])
        prev = r
    nb = 0
    for b in bursts:
        if len(b) > 1:
            nb += 1
            cat.x(f"UPDATE shots SET burst_id=?, burst_size=? WHERE id IN ({','.join('?' * len(b))})",
                  (b[0], len(b), *b))

    # -- events: split the timeline where nothing was shot for N hours ------------------
    ev = 0
    last = None
    for r in cat.q("SELECT id, taken_ts FROM shots WHERE taken_ts IS NOT NULL ORDER BY taken_ts"):
        if last is None or r["taken_ts"] - last > s.event_gap_hours * 3600:
            ev += 1
        cat.update_shot(r["id"], event_id=ev)
        last = r["taken_ts"]
    cat.commit()
    return {"bursts": nb, "duplicates": dups, "events": ev}


def rate(cat: Catalog, s: Settings) -> dict:
    rows = cat.q("SELECT * FROM shots WHERE analysis_done=1")
    ok = [r for r in rows if not r["analysis_error"] and r["sharp"] is not None]
    if not ok:
        return {"rated": 0}
    med = float(np.median([r["sharp"] for r in ok]))

    def eff_sharp(r) -> float:
        # in a portrait the face is what must be sharp
        if r["face_sharp"] is not None and r["face_count"]:
            return min(r["sharp"], r["face_sharp"] + 0.15)
        return r["sharp"]

    sharp_pct = _pct_rank({r["id"]: eff_sharp(r) for r in ok})
    ai = {r["id"]: r["aesthetic"] for r in ok if r["aesthetic"] is not None}
    aest_pct = _pct_rank(ai)
    use_ai = len(ai) >= max(1, int(0.8 * len(ok)))

    eyes_ok_bursts = {r["burst_id"] for r in ok
                      if r["burst_id"] and r["face_count"] and not r["eyes_missing"]}

    decisions = {}
    for r in rows:
        reasons: list[str] = []
        reject = False
        if r["analysis_error"]:
            decisions[r["id"]] = dict(score=None, reject=0, reasons=["לא נקרא: " + r["analysis_error"][:80]])
            continue
        es = eff_sharp(r)
        tech = 0.6 * sharp_pct[r["id"]]
        if es < med - s.blur_reject:
            reject = True
            reasons.append("מטושטשת")
        elif es < med - s.blur_soft:
            tech -= 0.15
            reasons.append("רכה / פוקוס חלש")
        if r["face_count"] and r["face_sharp"] is not None and r["face_sharp"] < r["sharp"] - 0.5:
            tech -= 0.1
            reasons.append("הפוקוס לא על הפנים")
        expo = 0.25
        if r["clip_hi"] > 0.30 or r["exposure_mean"] > 0.95:
            reject = True
            reasons.append("שרופה (לבנה)")
        elif r["exposure_mean"] < 0.04 and r["clip_lo"] > 0.6:
            reject = True
            reasons.append("כמעט שחורה")
        else:
            if r["clip_hi"] > 0.06:
                expo -= 0.12
                reasons.append("אזורים שרופים")
            if r["clip_lo"] > 0.30:
                expo -= 0.08
                reasons.append("צללים חשוכים")
        tech += expo
        if r["eyes_missing"] and r["burst_id"] in eyes_ok_bursts:
            # another frame of this moment shows the same faces with open eyes
            tech -= 0.12
            reasons.append("ייתכן עיניים עצומות")
        tech += 0.15 if r["face_count"] else 0.10
        tech = max(0.0, min(1.0, tech))
        score = 0.45 * tech + 0.55 * aest_pct.get(r["id"], 0.5) if use_ai else tech
        if r["dup_of"]:
            reasons.append("כפולה של קובץ אחר")
        decisions[r["id"]] = dict(score=score, reject=int(reject), reasons=reasons)

    # keepers of each burst / series: the best frame, plus a few more for long bursts when
    # they are nearly as good and actually different (another pose / moment, not the next frame)
    by_id = {r["id"]: r for r in rows}
    by_burst: dict[int, list[int]] = {}
    for r in rows:
        if r["burst_id"]:
            by_burst.setdefault(r["burst_id"], []).append(r["id"])
    best_ids = set()
    for bid, members in by_burst.items():
        picks = pick_keepers(members, by_id, decisions, s)
        best_ids.update(picks)
        for m in members:
            cat.update_shot(m, burst_best=int(m in picks))
            if m not in picks:
                other = "נבחרה אחרת" if len(picks) == 1 else f"נבחרו {len(picks)} אחרות"
                decisions[m]["reasons"].append(f"רצף של {len(members)} – {other}")
            elif len(picks) > 1:
                decisions[m]["reasons"].append(f"רצף של {len(members)} – אחת מ-{len(picks)} הנבחרות")

    # stars by rank among the "keepers"
    keepers = [r["id"] for r in rows
               if decisions[r["id"]]["score"] is not None and not decisions[r["id"]]["reject"]
               and not r["dup_of"] and (not r["burst_id"] or r["id"] in best_ids)]
    keepers.sort(key=lambda i: decisions[i]["score"], reverse=True)
    n = len(keepers)
    cuts, acc = [], 0.0
    for share in s.stars:
        acc += share
        cuts.append(int(round(acc * n)))
    stars = {}
    for rank, sid in enumerate(keepers):
        st = 1
        for k, c in enumerate(cuts):
            if rank < c:
                st = 5 - k
                break
        stars[sid] = st
    counts = {i: 0 for i in range(-1, 6)}
    for r in rows:
        d = decisions[r["id"]]
        rating = -1 if d["reject"] else stars.get(r["id"], 0)
        counts[rating] = counts.get(rating, 0) + 1
        cat.update_shot(r["id"], score=d["score"], reject=d["reject"],
                        rating=max(rating, 0), reasons=json.dumps(d["reasons"], ensure_ascii=False))
    cat.commit()
    return {"rated": len(rows), "used_ai": use_ai, "median_sharp": round(med, 3),
            "stars": {k: v for k, v in counts.items() if v}}
