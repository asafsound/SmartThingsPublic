"""Stage 3: technical analysis of each shot, done on a ~1600 px preview.

For RAW-only shots we never decode the RAW itself: Sony ARW files embed a JPEG preview
(PreviewImage / JpgFromRaw) that is plenty for judging focus, exposure and similarity, and
reading it is ~50x faster than a full RAW decode. When a camera JPEG twin exists we use it.
"""
from __future__ import annotations

import atexit
import io
import multiprocessing as mp
import os
import shutil
import subprocess
import tempfile
import traceback
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from typing import Callable

import numpy as np
from PIL import Image, ImageOps

from .db import Catalog

WORK_SIZE = 1600     # long side used for measurements (keeps sharpness comparable)
THUMB_SIZE = 512     # review thumbnails, also reused by the AI stage
_ET = None           # one exiftool per worker process
_CASCADES = None

ORIENT_OPS = {
    2: [Image.Transpose.FLIP_LEFT_RIGHT], 3: [Image.Transpose.ROTATE_180],
    4: [Image.Transpose.FLIP_TOP_BOTTOM],
    5: [Image.Transpose.FLIP_LEFT_RIGHT, Image.Transpose.ROTATE_90],
    6: [Image.Transpose.ROTATE_270], 7: [Image.Transpose.FLIP_LEFT_RIGHT,
                                         Image.Transpose.ROTATE_270],
    8: [Image.Transpose.ROTATE_90],
}


def _exiftool():
    global _ET
    if _ET is None:
        from .exif import ExifTool
        _ET = ExifTool()
        atexit.register(_ET.close)
    return _ET


def _cascades():
    global _CASCADES
    if _CASCADES is None:
        import cv2
        try:
            base = cv2.data.haarcascades
            _CASCADES = (cv2.CascadeClassifier(base + "haarcascade_frontalface_default.xml"),
                         cv2.CascadeClassifier(base + "haarcascade_eye_tree_eyeglasses.xml"))
        except AttributeError:  # OpenCV builds without the classic detectors
            _CASCADES = (None, None)
    return _CASCADES


def _open_jpeg_bytes(data: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(data))
    im.draft("RGB", (WORK_SIZE * 2, WORK_SIZE * 2))  # fast DCT downscale while decoding
    return im


def load_preview(primary: str, jpeg_twin: str | None, kind: str, orientation: int | None
                 ) -> Image.Image:
    """Return an upright RGB preview with long side >= WORK_SIZE when available."""
    if jpeg_twin and Path(jpeg_twin).suffix.lower() in (".jpg", ".jpeg"):
        im = Image.open(jpeg_twin)
        im.draft("RGB", (WORK_SIZE * 2, WORK_SIZE * 2))
        return ImageOps.exif_transpose(im).convert("RGB")
    ext = Path(primary).suffix.lower()
    if ext in (".jpg", ".jpeg"):
        im = Image.open(primary)
        im.draft("RGB", (WORK_SIZE * 2, WORK_SIZE * 2))
        return ImageOps.exif_transpose(im).convert("RGB")
    if ext in (".hif", ".heif", ".heic"):
        return _load_heif(primary)
    # RAW: embedded preview
    data = None
    try:
        import rawpy  # optional, in-process and fast
        with rawpy.imread(primary) as raw:
            th = raw.extract_thumb()
            if th.format == rawpy.ThumbFormat.JPEG:
                data = bytes(th.data)
    except Exception:
        data = None
    if data is None:
        data = _exiftool().preview(primary)
    if data is None:
        raise RuntimeError("no embedded preview found in RAW file")
    im = _open_jpeg_bytes(data)
    # Embedded previews usually carry no orientation of their own: use the RAW's.
    try:
        own = im.getexif().get(0x0112)
    except Exception:
        own = None
    im = im.convert("RGB")
    for op in ORIENT_OPS.get(int(own or orientation or 1), []):
        im = im.transpose(op)
    return im


def _load_heif(path: str) -> Image.Image:
    try:
        import pillow_heif  # type: ignore
        pillow_heif.register_heif_opener()
        return ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    except ImportError:
        pass
    if shutil.which("sips"):  # macOS built-in converter
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "p.jpg")
            subprocess.run(["sips", "-s", "format", "jpeg", "-Z", str(WORK_SIZE * 2), path,
                            "--out", out], check=True, capture_output=True)
            return ImageOps.exif_transpose(Image.open(out)).convert("RGB")
    data = _exiftool().preview(path)
    if data:
        return _open_jpeg_bytes(data).convert("RGB")
    raise RuntimeError("cannot read HEIF: pip install pillow-heif")


def _resize_long(im: Image.Image, size: int) -> Image.Image:
    w, h = im.size
    s = size / max(w, h)
    if s >= 1:
        return im
    return im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.Resampling.LANCZOS)


def dhash(gray: np.ndarray) -> str:
    import cv2
    small = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    value = 0
    for b in bits:
        value = (value << 1) | int(b)
    return f"{value:016x}"


def lap_var(gray: np.ndarray) -> float:
    import cv2
    return float(cv2.Laplacian(gray, cv2.CV_32F, ksize=3).var())


def measure(im: Image.Image) -> dict:
    """All classic metrics for one upright RGB image."""
    import cv2
    work = _resize_long(im, WORK_SIZE)
    rgb = np.asarray(work)
    gray8 = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    gray = gray8.astype(np.float32)
    # light denoise so sensor noise at high ISO isn't mistaken for detail
    gray_d = cv2.GaussianBlur(gray, (3, 3), 0)

    h, w = gray.shape
    g = 6
    tiles = []
    for i in range(g):
        for j in range(g):
            t = gray_d[i * h // g:(i + 1) * h // g, j * w // g:(j + 1) * w // g]
            if t.size:
                tiles.append(lap_var(t))
    tiles.sort()
    # second-best region ~ the subject; robust to one noisy/specular tile
    best_region = tiles[-2] if len(tiles) > 1 else tiles[-1]
    out = {
        "sharp": float(np.log10(best_region + 1.0)),
        "sharp_global": float(np.log10(lap_var(gray_d) + 1.0)),
        "exposure_mean": float(gray8.mean() / 255.0),
        "clip_hi": float((gray8 >= 250).mean()),
        "clip_lo": float((gray8 <= 4).mean()),
        "dhash": dhash(gray8),
    }

    # faces: sharpness on the face matters more than anywhere else in a portrait
    face_c, eye_c = _cascades()
    scale = 800 / max(w, h)
    small = cv2.resize(gray8, (round(w * scale), round(h * scale))) if scale < 1 else gray8
    sscale = small.shape[1] / w
    min_face = max(24, int(min(small.shape) * 0.06))
    faces = face_c.detectMultiScale(small, scaleFactor=1.15, minNeighbors=7,
                                    minSize=(min_face, min_face)) if face_c is not None else []
    ycrcb = cv2.cvtColor(rgb, cv2.COLOR_RGB2YCrCb) if len(faces) else None
    face_sharps, eyes_missing = [], 0
    for (x, y, fw, fh) in faces if len(faces) else []:
        X, Y, FW, FH = (int(v / sscale) for v in (x, y, fw, fh))
        crop = gray_d[Y:Y + FH, X:X + FW]
        if crop.size == 0:
            continue
        # The classic detector "sees" faces in foliage and textures: keep a detection only
        # if a fair share of its centre has skin-like chroma (works across skin tones).
        c = ycrcb[Y + FH // 4:Y + 3 * FH // 4, X + FW // 4:X + 3 * FW // 4]
        cr, cb = c[..., 1], c[..., 2]
        skin = ((cr >= 135) & (cr <= 180) & (cb >= 80) & (cb <= 130)).mean() if c.size else 0
        if skin < 0.35:
            continue
        face_sharps.append((FW * FH, float(np.log10(lap_var(crop) + 1.0))))
        if FH >= 140:
            upper = gray8[Y:Y + FH // 2 + FH // 10, X:X + FW]
            eyes = eye_c.detectMultiScale(upper, scaleFactor=1.1, minNeighbors=5,
                                          minSize=(max(12, FW // 10), max(12, FW // 10)))
            if len(eyes) == 0:
                eyes_missing += 1
    out["face_count"] = len(face_sharps)
    out["face_sharp"] = max(face_sharps)[1] if face_sharps else None
    out["eyes_missing"] = eyes_missing
    return out


def _work(task: tuple) -> dict:
    sid, primary, twin, kind, orientation, thumb_path = task
    try:
        im = load_preview(primary, twin, kind, orientation)
        res = measure(im)
        th = _resize_long(im, THUMB_SIZE)
        Path(thumb_path).parent.mkdir(parents=True, exist_ok=True)
        th.save(thumb_path, "JPEG", quality=82, optimize=True)
        res["id"] = sid
        return res
    except Exception as e:  # keep going; one corrupt file must not stop a multi-day run
        return {"id": sid, "error": f"{type(e).__name__}: {e}",
                "trace": traceback.format_exc(limit=3)}


def analyze(cat: Catalog, cache_dir: Path, workers: int | None = None,
            progress: Callable[[str, int, int], None] | None = None,
            retry_errors: bool = False) -> dict:
    cache_dir = Path(cache_dir)
    where = "analysis_done=0" + ("" if not retry_errors else " OR analysis_error IS NOT NULL")
    rows = cat.q(f"SELECT id, primary_path, has_jpeg, has_raw, orientation FROM shots"
                 f" WHERE meta_done=1 AND ({where}) ORDER BY taken_ts")
    tasks = []
    for r in rows:
        twin = None
        if r["has_raw"] and r["has_jpeg"]:
            f = cat.one("SELECT path FROM files WHERE shot_id=? AND kind='jpeg' AND missing=0",
                        (r["id"],))
            twin = f["path"] if f else None
        rel = f"thumbs/{r['id'] % 256:02x}/{r['id']}.jpg"
        tasks.append((r["id"], r["primary_path"], twin, None, r["orientation"],
                      str(cache_dir / rel)))
    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    ok = err = 0
    if not tasks:
        return {"analysed": 0, "errors": 0}
    # 'spawn' (the macOS default) everywhere: rawpy/OpenMP can deadlock in forked workers
    with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("spawn")) as pool:
        # submit in windows so memory stays flat with 100k+ files
        window = workers * 8
        it = iter(tasks)
        pending = {}
        for t in it:
            pending[pool.submit(_work, t)] = t
            if len(pending) >= window:
                break
        while pending:
            done, _ = wait(list(pending), return_when=FIRST_COMPLETED)
            for fut in done:
                t = pending.pop(fut)
                res = fut.result()
                sid = res.pop("id")
                res.pop("trace", None)
                if "error" in res:
                    cat.update_shot(sid, analysis_done=1, analysis_error=res["error"])
                    err += 1
                else:
                    rel = os.path.relpath(t[5], cache_dir)
                    cat.update_shot(sid, analysis_done=1, analysis_error=None, thumb=rel, **res)
                    ok += 1
                nxt = next(it, None)
                if nxt is not None:
                    pending[pool.submit(_work, nxt)] = nxt
                if (ok + err) % 50 == 0:
                    cat.commit()
                    if progress:
                        progress("analyse", ok + err, len(tasks))
    cat.commit()
    if progress:
        progress("analyse", ok + err, len(tasks))
    return {"analysed": ok, "errors": err}
