"""End-to-end test on a small synthetic library (needs exiftool on PATH)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytest

from photosort.analyze import analyze
from photosort.db import Catalog
from photosort.decide import Settings, group, rate
from photosort.exif import ExifTool
from photosort.scan import read_metadata, scan
from photosort.xmp import undo_xmp, write_xmp

pytestmark = pytest.mark.skipif(shutil.which("exiftool") is None, reason="exiftool not installed")


def _scene(seed: int, w=1800, h=1200) -> np.ndarray:
    r = np.random.default_rng(seed)
    img = np.full((h, w, 3), r.uniform(60, 160), np.float32)
    for _ in range(50):
        col = tuple(float(x) for x in r.uniform(0, 255, 3))
        cv2.circle(img, (int(r.uniform(0, w)), int(r.uniform(0, h))), int(r.uniform(15, 200)), col, -1)
    for _ in range(30):
        cv2.line(img, (int(r.uniform(0, w)), int(r.uniform(0, h))),
                 (int(r.uniform(0, w)), int(r.uniform(0, h))),
                 tuple(float(x) for x in r.uniform(0, 255, 3)), int(r.uniform(2, 6)))
    return np.clip(img + r.normal(0, 10, (h, w, 1)), 0, 255)


def _save(img, path: Path, dt: str, sub: str = "00"):
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), img.astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 90])
    subprocess.run(["exiftool", "-q", "-overwrite_original", f"-DateTimeOriginal={dt}",
                    f"-SubSecTimeOriginal={sub}", "-Model=ILCE-7M3", "-SerialNumber=42",
                    str(path)], check=True)


@pytest.fixture(scope="module")
def library(tmp_path_factory):
    root = tmp_path_factory.mktemp("lib")
    d = root / "trip"
    for i in range(8):
        _save(_scene(10 + i), d / f"DSC0{1000 + i}.JPG", f"2024:05:01 {8 + i:02d}:00:00")
    base = _scene(99)
    for k, blur in enumerate([4, 0, 3]):  # burst: middle frame is the sharp one
        f = np.roll(base, k * 3, axis=1)
        if blur:
            f = cv2.GaussianBlur(f, (0, 0), blur)
        _save(f, d / f"DSC0{2000 + k}.JPG", "2024:05:01 20:00:00", sub=f"{k * 2}0")
    _save(cv2.GaussianBlur(_scene(55), (0, 0), 8), d / "DSC03000.JPG", "2024:05:02 10:00:00")
    _save(_scene(56) * 0.02, d / "DSC03001.JPG", "2024:05:02 11:00:00")
    (root / "backup").mkdir()
    shutil.copy2(d / "DSC01003.JPG", root / "backup" / "DSC01003.JPG")
    shutil.copy2(d / "DSC01004.JPG", d / "DSC01004.ARW")  # RAW+JPEG twin (JPEG is analysed)
    return root


@pytest.fixture(scope="module")
def catalog(library, tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    cat = Catalog(home / "catalog.db")
    scan(cat, [library])
    with ExifTool() as et:
        read_metadata(cat, et)
    res = analyze(cat, home / "cache", workers=2)
    assert res["errors"] == 0
    s = Settings()
    group(cat, s)
    rate(cat, s)
    yield cat, home / "cache"
    cat.close()


def _shot(cat, stem, dirpart=""):
    rows = [r for r in cat.q("SELECT * FROM shots WHERE stem=?", (stem,)) if dirpart in r["dir"]]
    assert rows, stem
    return rows[0]


def test_pairs_raw_and_jpeg(catalog):
    cat, _ = catalog
    r = _shot(cat, "DSC01004")
    assert r["has_raw"] and r["has_jpeg"]
    assert r["primary_path"].endswith(".ARW")
    assert cat.one("SELECT count(*) n FROM shots")["n"] == 14


def test_duplicate_found_and_kept_out_of_bursts(catalog):
    cat, _ = catalog
    dup = _shot(cat, "DSC01003", "backup")
    assert dup["dup_of"] == _shot(cat, "DSC01003", "trip")["id"]
    assert dup["burst_id"] is None


def test_burst_picks_sharpest(catalog):
    cat, _ = catalog
    frames = [_shot(cat, f"DSC0{2000 + k}") for k in range(3)]
    assert len({f["burst_id"] for f in frames}) == 1 and frames[0]["burst_size"] == 3
    assert [f["burst_best"] for f in frames] == [0, 1, 0]


def test_rejects_blurry_and_black(catalog):
    cat, _ = catalog
    assert _shot(cat, "DSC03000")["reject"] == 1
    black = _shot(cat, "DSC03001")
    assert black["reject"] == 1 and "כמעט שחורה" in json.loads(black["reasons"])
    assert all(_shot(cat, f"DSC0{1000 + i}")["reject"] == 0 for i in range(8))


def test_xmp_merge_and_undo(catalog, library):
    cat, cache = catalog
    side = library / "trip" / "DSC01004.xmp"
    side.write_text(
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
        'xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'crs:Exposure2012="+0.50"><dc:subject><rdf:Bag><rdf:li>Italy</rdf:li></rdf:Bag></dc:subject>'
        '</rdf:Description></rdf:RDF></x:xmpmeta>', encoding="utf-8")
    original = side.read_bytes()
    sid = _shot(cat, "DSC01004")["id"]
    cat.update_shot(sid, user_reject=1)
    cat.commit()
    res = write_xmp(cat, cache)
    assert res["updated"] == 1 and res["errors"] == 0
    out = subprocess.run(["exiftool", "-j", "-Label", "-Subject", "-Exposure2012", str(side)],
                         capture_output=True, text=True, check=True)
    md = json.loads(out.stdout)[0]
    assert md["Label"] == "Red"
    assert "Italy" in md["Subject"] and "לסינון" in md["Subject"]
    assert str(md["Exposure2012"]) in ("+0.50", "0.5", "+0.5")
    undo_xmp(cache, cat)
    assert side.read_bytes() == original
