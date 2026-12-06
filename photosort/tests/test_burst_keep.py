"""Keeping several frames of a long burst: quota, score margin, look-alike filter, review overrides."""
from __future__ import annotations

import json

import numpy as np

from photosort.db import Catalog
from photosort.decide import Settings, keep_quota, pick_keepers, rate
from photosort.server import App


def _hash(bits: int) -> str:
    """A dHash whose distance from _hash(0) is `bits`."""
    return f"{(1 << bits) - 1:016x}"


def _members(specs):
    """specs: list of (score, dhash_bits, reject)."""
    by_id, decisions = {}, {}
    for i, (score, bits, reject) in enumerate(specs, start=1):
        by_id[i] = {"dhash": _hash(bits), "embedding": None}
        decisions[i] = {"score": score, "reject": reject, "reasons": []}
    return list(by_id), by_id, decisions


def test_quota_grows_with_burst_length():
    s = Settings()
    assert [keep_quota(n, s) for n in (1, 2, 6, 7, 12, 13, 40)] == [1, 1, 1, 2, 2, 3, 3]
    s.burst_keep_max = 1
    assert keep_quota(40, s) == 1
    s.burst_keep_max, s.burst_keep_every = 5, 4
    assert keep_quota(9, s) == 3


def test_short_burst_keeps_only_the_best():
    ids, by_id, dec = _members([(0.5, 0, 0), (0.9, 30, 0), (0.88, 50, 0)])
    assert pick_keepers(ids, by_id, dec, Settings()) == [2]


def test_long_burst_keeps_different_frames_close_in_score():
    # 14 frames -> quota 3. Frame 2 is best; frame 3 is nearly the same picture (skipped);
    # frames 5 and 9 look different and score close enough; frame 10 is too weak.
    specs = [(0.40, 0, 0)] * 14
    specs[1] = (0.90, 0, 0)
    specs[2] = (0.89, 4, 0)    # next frame, near-identical
    specs[4] = (0.85, 30, 0)
    specs[8] = (0.80, 50, 0)
    specs[9] = (0.70, 60, 0)   # different, but more than 0.12 below the best
    ids, by_id, dec = _members(specs)
    assert pick_keepers(ids, by_id, dec, Settings()) == [2, 5, 9]


def test_extra_keepers_never_rejected_and_margin_respected():
    specs = [(0.30, 0, 0)] * 13
    specs[0] = (0.90, 0, 0)
    specs[1] = (0.88, 40, 1)   # rejected: never an extra keeper
    specs[2] = (0.70, 40, 0)   # too far below
    ids, by_id, dec = _members(specs)
    assert pick_keepers(ids, by_id, dec, Settings()) == [1]


def test_clip_similarity_counts_as_same_moment():
    ids, by_id, dec = _members([(0.9, 0, 0), (0.88, 40, 0)] + [(0.1, 0, 0)] * 10)
    v = np.ones(8, np.float32) / np.sqrt(8)
    by_id[1]["embedding"] = by_id[2]["embedding"] = v.astype(np.float16).tobytes()
    assert pick_keepers(ids, by_id, dec, Settings()) == [1]


def _catalog(tmp_path, n=14):
    cat = Catalog(tmp_path / "catalog.db")
    for i in range(n):
        cat.x("INSERT INTO shots(dir, stem, primary_path, analysis_done, sharp, exposure_mean,"
              " clip_hi, clip_lo, face_count, dhash, burst_id, burst_size, taken_ts)"
              " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
              ("/x", f"F{i:02d}", f"/x/F{i:02d}.ARW", 1, 3.0 + (0.5 if i in (3, 8) else 0) + i * 0.001,
               0.5, 0.0, 0.0, 0, _hash(0 if i not in (3, 8) else 20 + i * 4), 1, n, 1000 + i * 0.1))
    cat.commit()
    return cat


def test_rate_marks_several_keepers_and_stars_them(tmp_path):
    cat = _catalog(tmp_path)
    rate(cat, Settings())
    rows = cat.q("SELECT stem, burst_best, rating, reasons FROM shots ORDER BY stem")
    kept = [r["stem"] for r in rows if r["burst_best"]]
    assert len(kept) >= 2 and {"F03", "F08"} <= set(kept)
    assert all(r["rating"] >= 1 for r in rows if r["burst_best"])
    assert all(r["rating"] == 0 for r in rows if not r["burst_best"])
    alt = next(r for r in rows if not r["burst_best"])
    assert any("נבחרו" in x for x in json.loads(alt["reasons"]))

    # --burst-keep 1 goes back to a single keeper
    s = Settings()
    s.burst_keep_max = 1
    rate(cat, s)
    assert cat.one("SELECT count(*) n FROM shots WHERE burst_best=1")["n"] == 1
    cat.close()


def test_review_keep_and_unkeep(tmp_path):
    cat = _catalog(tmp_path)
    rate(cat, Settings())
    keepers = [r["id"] for r in cat.q("SELECT id FROM shots WHERE burst_best=1")]
    alt = cat.one("SELECT id FROM shots WHERE burst_best=0")["id"]
    cat.close()

    app = App(tmp_path / "catalog.db", tmp_path)
    added = app.override({"id": alt, "keep": True})
    assert added["burst_best"] and added["rating"] >= 1 and added["status"] != "alt"
    # existing keepers stay keepers
    assert all(app.burst(1)[i]["burst_best"] for i in range(14) if app.burst(1)[i]["id"] in keepers)

    dropped = app.override({"id": alt, "keep": False})
    assert not dropped["burst_best"] and dropped["status"] == "alt" and dropped["rating"] == 0
    # the old make_best call still works and now adds instead of swapping
    again = app.override({"id": alt, "make_best": True})
    assert again["burst_best"]
    assert sum(m["burst_best"] for m in app.burst(1)) == len(keepers) + 1
