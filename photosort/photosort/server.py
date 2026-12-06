"""Local review page: http://127.0.0.1:8765 . Runs only on this computer; nothing is uploaded."""
from __future__ import annotations

import io
import json
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .db import Catalog

WEB = Path(__file__).parent / "web"


def _final(r):
    rating = r["user_rating"] if r["user_rating"] is not None else r["rating"]
    reject = r["user_reject"] if r["user_reject"] is not None else r["reject"]
    return (rating or 0), int(bool(reject))


def status_of(r) -> str:
    rating, reject = _final(r)
    if r["analysis_error"]:
        return "error"
    if reject:
        return "reject"
    if r["dup_of"]:
        return "dup"
    if r["burst_id"] and not r["burst_best"]:
        return "alt"
    if rating >= 4:
        return "best"
    if rating >= 2:
        return "good"
    return "ok"


def shot_json(r) -> dict:
    rating, reject = _final(r)
    return {
        "id": r["id"], "thumb": "/" + r["thumb"] if r["thumb"] else None,
        "name": Path(r["primary_path"]).name, "dir": r["dir"],
        "raw": bool(r["has_raw"]), "jpeg": bool(r["has_jpeg"]),
        "taken": r["taken_at"], "camera": r["camera"], "lens": r["lens"],
        "iso": r["iso"], "shutter": r["shutter"], "aperture": r["aperture"], "focal": r["focal"],
        "rating": rating, "reject": reject, "status": status_of(r),
        "auto_rating": r["rating"], "user": r["user_rating"] is not None or r["user_reject"] is not None,
        "existing_rating": r["existing_rating"],
        "reasons": json.loads(r["reasons"] or "[]"), "tags": json.loads(r["tags"] or "[]"),
        "score": r["score"], "aesthetic": r["aesthetic"], "sharp": r["sharp"],
        "faces": r["face_count"], "burst": r["burst_id"], "burst_size": r["burst_size"],
        "burst_best": bool(r["burst_best"]), "dup_of": r["dup_of"], "event": r["event_id"],
        "error": r["analysis_error"],
    }


FILTERS = {
    "all": "1=1",
    "best": "status='best'", "good": "status='good'", "ok": "status='ok'",
    "alt": "status='alt'", "reject": "status='reject'", "dup": "status='dup'",
    "error": "status='error'",
}


class App:
    def __init__(self, catalog_path: Path, cache_dir: Path):
        self.catalog_path = Path(catalog_path)
        self.cache_dir = Path(cache_dir)
        self.local = threading.local()

    @property
    def cat(self) -> Catalog:
        if not hasattr(self.local, "cat"):
            self.local.cat = Catalog(self.catalog_path)
        return self.local.cat

    def rows(self):
        return self.cat.q("SELECT * FROM shots WHERE analysis_done=1 ORDER BY taken_ts, id")

    def summary(self) -> dict:
        from .ai import TOPICS
        cat = self.cat
        files = cat.one("SELECT count(*) n, coalesce(sum(size),0) b, sum(kind='raw') r,"
                        " sum(kind='jpeg') j, sum(kind='heif') h FROM files WHERE missing=0")
        rows = self.rows()
        counts: dict[str, int] = {}
        topics: dict[str, int] = {}
        stars = {i: 0 for i in range(6)}
        reclaim = 0
        size_by_shot = {r["shot_id"]: r["b"] for r in cat.q(
            "SELECT shot_id, sum(size) b FROM files WHERE missing=0 GROUP BY shot_id")}
        for r in rows:
            st = status_of(r)
            counts[st] = counts.get(st, 0) + 1
            rating, reject = _final(r)
            if not reject:
                stars[rating] = stars.get(rating, 0) + 1
            if st in ("reject", "dup", "alt"):
                reclaim += size_by_shot.get(r["id"], 0)
            for t in json.loads(r["tags"] or "[]"):
                topics[t] = topics.get(t, 0) + 1
        years: dict[str, int] = {}
        for r in rows:
            if r["taken_at"]:
                years[r["taken_at"][:4]] = years.get(r["taken_at"][:4], 0) + 1
        total = cat.one("SELECT count(*) n, sum(has_raw and has_jpeg) pairs FROM shots")
        pending = cat.one("SELECT sum(meta_done=0) m, sum(analysis_done=0) a, sum(ai_done=0) ai"
                          " FROM shots")
        return {
            "files": files["n"], "bytes": files["b"], "raw_files": files["r"] or 0,
            "jpeg_files": files["j"] or 0, "heif_files": files["h"] or 0,
            "shots": total["n"], "pairs": total["pairs"] or 0, "analysed": len(rows),
            "status": counts, "stars": stars, "reclaim_bytes": reclaim,
            "bursts": cat.one("SELECT count(DISTINCT burst_id) n FROM shots WHERE burst_id IS NOT NULL")["n"],
            "events": cat.one("SELECT count(DISTINCT event_id) n FROM shots")["n"],
            "topics": sorted(([k, TOPICS[k][0], v] for k, v in topics.items() if k in TOPICS),
                             key=lambda x: -x[2]),
            "pending": {"metadata": pending["m"] or 0, "analysis": pending["a"] or 0,
                        "ai": pending["ai"] or 0},
            "years": sorted(years.items()),
            "ai": any(r["aesthetic"] is not None or r["tags"] for r in rows[:500]),
        }

    def shots(self, flt: str, offset: int, limit: int, sort: str) -> dict:
        items = [shot_json(r) for r in self.rows()]
        if flt.startswith("topic:"):
            t = flt.split(":", 1)[1]
            items = [i for i in items if t in i["tags"]]
        elif flt.startswith("stars:"):
            n = int(flt.split(":", 1)[1])
            items = [i for i in items if i["rating"] == n and not i["reject"]]
        elif flt.startswith("year:"):
            y = flt.split(":", 1)[1]
            items = [i for i in items if (i["taken"] or "").startswith(y)]
        elif flt.startswith("event:"):
            n = int(flt.split(":", 1)[1])
            items = [i for i in items if i["event"] == n]
        elif flt != "all":
            items = [i for i in items if i["status"] == flt]
        if sort == "score":
            items.sort(key=lambda i: -(i["score"] or -1))
        return {"total": len(items), "items": items[offset:offset + limit]}

    def burst(self, bid: int) -> list:
        return [shot_json(r) for r in self.cat.q(
            "SELECT * FROM shots WHERE burst_id=? ORDER BY taken_ts", (bid,))]

    def sample(self, n: int) -> list:
        rows = [r for r in self.rows() if r["thumb"]]
        if len(rows) > n:
            step = len(rows) / n
            rows = [rows[int(i * step)] for i in range(n)]
        return [{"id": r["id"], "thumb": "/" + r["thumb"], "status": status_of(r),
                 "tags": json.loads(r["tags"] or "[]")} for r in rows]

    def override(self, data: dict) -> dict:
        sid = int(data["id"])
        fields = {"xmp_written": 0}
        if "rating" in data:
            fields["user_rating"] = None if data["rating"] is None else max(0, min(5, int(data["rating"])))
        if "reject" in data:
            fields["user_reject"] = None if data["reject"] is None else int(bool(data["reject"]))
        if data.get("make_best") or data.get("keep") is True:
            # add this frame to its burst's keepers (other keepers stay)
            r = self.cat.one("SELECT burst_id, rating, user_rating FROM shots WHERE id=?", (sid,))
            if r and r["burst_id"]:
                fields["burst_best"] = 1
                fields["user_reject"] = 0
                cur = r["user_rating"] if r["user_rating"] is not None else r["rating"]
                if not cur and "rating" not in data:
                    k = self.cat.one("SELECT min(coalesce(user_rating, rating)) m FROM shots"
                                     " WHERE burst_id=? AND burst_best=1 AND id<>?", (r["burst_id"], sid))
                    fields["user_rating"] = max(1, (k and k["m"]) or 1)
        elif data.get("keep") is False:
            # drop this frame back to an alternate of its burst
            r = self.cat.one("SELECT burst_id FROM shots WHERE id=?", (sid,))
            if r and r["burst_id"]:
                fields["burst_best"] = 0
                fields.setdefault("user_rating", 0)
        self.cat.update_shot(sid, **fields)
        self.cat.commit()
        return shot_json(self.cat.one("SELECT * FROM shots WHERE id=?", (sid,)))

    def preview(self, sid: int) -> bytes:
        out = self.cache_dir / "previews" / f"{sid % 256:02x}" / f"{sid}.jpg"
        if out.exists():
            return out.read_bytes()
        from .analyze import _resize_long, load_preview
        r = self.cat.one("SELECT * FROM shots WHERE id=?", (sid,))
        twin = None
        if r["has_raw"] and r["has_jpeg"]:
            f = self.cat.one("SELECT path FROM files WHERE shot_id=? AND kind='jpeg'", (sid,))
            twin = f["path"] if f else None
        im = _resize_long(load_preview(r["primary_path"], twin, None, r["orientation"]), 2000)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(buf.getvalue())
        return buf.getvalue()


def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str, cache: bool = False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _file(self, base: Path, rel: str):
            p = (base / rel).resolve()
            if not str(p).startswith(str(base.resolve())) or not p.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, p.read_bytes(), ctype, cache=rel.endswith(".jpg"))

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            path = unquote(u.path)
            try:
                if path in ("/", "/index.html"):
                    return self._file(WEB, "index.html")
                if path.startswith("/static/"):
                    return self._file(WEB, path[len("/static/"):])
                if path.startswith("/thumbs/"):
                    return self._file(app.cache_dir, path[1:])
                if path == "/api/summary":
                    return self._json(app.summary())
                if path == "/api/shots":
                    return self._json(app.shots(q.get("filter", "all"), int(q.get("offset", 0)),
                                                int(q.get("limit", 120)), q.get("sort", "time")))
                if path.startswith("/api/burst/"):
                    return self._json(app.burst(int(path.rsplit("/", 1)[1])))
                if path == "/api/sample":
                    return self._json(app.sample(int(q.get("n", 160))))
                if path.startswith("/api/preview/"):
                    return self._send(200, app.preview(int(path.rsplit("/", 1)[1])),
                                      "image/jpeg", cache=True)
                self._send(404, b"not found", "text/plain")
            except Exception as e:  # pragma: no cover - surfaced in the browser
                self._json({"error": str(e)}, 500)

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", 0))
                data = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/override":
                    return self._json(app.override(data))
                self._send(404, b"not found", "text/plain")
            except Exception as e:  # pragma: no cover
                self._json({"error": str(e)}, 500)

    return H


def serve(catalog_path: Path, cache_dir: Path, port: int = 8765, open_browser: bool = True):
    app = App(catalog_path, cache_dir)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    url = f"http://127.0.0.1:{port}/"
    print(f"Review page: {url}   (Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
