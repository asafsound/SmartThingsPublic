"""photosort command line.

    photosort run /Volumes/Photos/Sony         # everything, resumable (Ctrl+C is safe)
    photosort review                           # local review page with the photo vortex
    photosort write-xmp                        # stars/labels/keywords -> Lightroom sidecars
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .db import Catalog

DEFAULT_HOME = Path(os.environ.get("PHOTOSORT_HOME", Path.home() / "PhotoSort"))


class Progress:
    def __init__(self) -> None:
        self.stage = None
        self.t0 = time.time()
        self.last = 0.0

    def __call__(self, stage: str, done: int, total: int) -> None:
        now = time.time()
        if stage != self.stage:
            if self.stage:
                sys.stdout.write("\n")
            self.stage, self.t0 = stage, now
        if now - self.last < 0.5 and done != total:
            return
        self.last = now
        if total:
            elapsed = now - self.t0
            msg = f"  {stage:<9} {done:>7}/{total:<7} {100 * done / total:5.1f}%"
            if elapsed > 2 and done:
                rate = done / elapsed
                msg += f"  {rate:6.1f}/s  ETA {_dur((total - done) / rate)}"
        else:
            msg = f"  {stage:<9} {done:>7} files"
        sys.stdout.write("\r" + msg + " " * 6)
        sys.stdout.flush()

    def end(self) -> None:
        if self.stage:
            sys.stdout.write("\n")
            self.stage = None


def _dur(s: float) -> str:
    s = int(s)
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 60}m{s % 60:02d}s"


def _paths(args) -> tuple[Path, Path]:
    home = Path(args.home).expanduser()
    return home / "catalog.db", home / "cache"


def _keep_awake() -> None:
    """On a Mac, stop the computer from sleeping while photosort works (multi-hour runs)."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _settings(args):
    from .decide import Settings
    s = Settings()
    if getattr(args, "burst_gap", None) is not None:
        s.burst_gap = args.burst_gap
    if getattr(args, "blur", None) is not None:
        s.blur_reject = args.blur
    if getattr(args, "event_gap", None) is not None:
        s.event_gap_hours = args.event_gap
    if getattr(args, "series_gap", None) is not None:
        s.series_gap = args.series_gap
    if getattr(args, "burst_keep", None) is not None:
        s.burst_keep_max = max(1, args.burst_keep)
    if getattr(args, "burst_every", None) is not None:
        s.burst_keep_every = max(1, args.burst_every)
    return s


def cmd_scan(args, cat: Catalog, cache: Path, prog: Progress) -> None:
    from .exif import ExifTool
    from .scan import read_metadata, scan
    if args.folders:
        roots = [str(Path(f).expanduser().resolve()) for f in args.folders]
        for r in roots:
            if not Path(r).exists():
                sys.exit(f"Folder not found: {r}  (is the drive connected?)")
        known = cat.get("roots", [])
        cat.set("roots", sorted(set(known) | set(roots)))
    else:
        roots = cat.get("roots", [])
        if not roots:
            sys.exit("Give at least one folder, e.g.  photosort run ~/Pictures/Sony")
        roots = [r for r in roots if Path(r).exists()]
    print(f"Scanning {len(roots)} folder(s)…")
    res = scan(cat, [Path(r) for r in roots], prog)
    prog.end()
    print(f"  found {res['found']} files · new {res['added']} · changed {res['changed']}"
          f" · gone {res['missing']}")
    with ExifTool() as et:
        read_metadata(cat, et, progress=prog)
    prog.end()


def cmd_analyze(args, cat, cache, prog) -> None:
    from .analyze import analyze
    print("Analysing sharpness, exposure, faces, similarity…")
    res = analyze(cat, cache, workers=args.workers, progress=prog, retry_errors=args.retry_errors)
    prog.end()
    print(f"  analysed {res['analysed']} · unreadable {res['errors']}")


def cmd_ai(args, cat, cache, prog) -> None:
    from .ai import ai_available, run_ai
    ok, why = ai_available()
    if not ok:
        print("  (AI stage skipped: install with  pip install -e '.[ai]'  — " + why + ")")
        return
    print("AI: aesthetic score + topics (first run downloads the model, ~900 MB)…")
    res = run_ai(cat, cache, progress=prog)
    prog.end()
    if res.get("scored"):
        print(f"  scored {res['scored']} on {res.get('device')}")


def cmd_decide(args, cat, cache, prog) -> None:
    from .decide import group, rate
    s = _settings(args)
    g = group(cat, s)
    r = rate(cat, s)
    print(f"Grouping: {g['bursts']} bursts/series · {g['duplicates']} duplicates · {g['events']} events")
    stars = r.get("stars", {})
    if r.get("rated"):
        print("Ratings:  " + "  ".join(
            f"{'X' if k == -1 else str(k) + '★'}={v}" for k, v in sorted(stars.items(), reverse=True))
            + ("" if r.get("used_ai") else "   (technical only — AI stage not run)"))


def cmd_status(args, cat, cache, prog) -> None:
    from .server import App
    s = App(cat.path, cache).summary()
    gb = s["bytes"] / 1e9
    print(f"Catalog: {cat.path}")
    print(f"  folders:  {', '.join(cat.get('roots', [])) or '-'}")
    print(f"  files:    {s['files']}  ({gb:.1f} GB)  RAW {s['raw_files']} · JPEG {s['jpeg_files']}"
          f" · HEIF {s['heif_files']}")
    print(f"  shots:    {s['shots']}  (RAW+JPEG pairs: {s['pairs']})   analysed: {s['analysed']}")
    p = s["pending"]
    print(f"  pending:  metadata {p['metadata']} · analysis {p['analysis']} · ai {p['ai']}")
    st = s["status"]
    print("  decisions: " + " · ".join(f"{k} {v}" for k, v in sorted(st.items())))
    print(f"  space you could free (rejects + duplicates + burst alternates): "
          f"{s['reclaim_bytes'] / 1e9:.1f} GB")


def cmd_run(args, cat, cache, prog) -> None:
    _keep_awake()
    t0 = time.time()
    cmd_scan(args, cat, cache, prog)
    cmd_analyze(args, cat, cache, prog)
    if not args.no_ai:
        cmd_ai(args, cat, cache, prog)
    cmd_decide(args, cat, cache, prog)
    print(f"Done in {_dur(time.time() - t0)}.  Next:  photosort review")


def cmd_review(args, cat, cache, prog) -> None:
    from .server import serve
    cat.close()
    serve(_paths(args)[0], cache, port=args.port, open_browser=not args.no_browser)


def cmd_write_xmp(args, cat, cache, prog) -> None:
    from .xmp import write_xmp
    res = write_xmp(cat, cache, overwrite_ratings=args.overwrite_ratings, jpeg_mode=args.jpeg,
                    dry_run=args.dry_run, only_changed=not args.all)
    tag = "Would write" if args.dry_run else "Wrote"
    print(f"{tag}: {res['created']} new sidecars, {res['updated']} updated"
          f" · kept your existing Lightroom ratings on {res['kept_user_rating']}"
          f" · JPEG-only skipped {res['skipped_jpeg']} · errors {res['errors']}")
    if not args.dry_run and (res["created"] or res["updated"]):
        print("In Lightroom Classic: select the photos → Metadata → Read Metadata from Files.\n"
              "Then filter by stars, the red label (= suggested rejects) or keywords 'PhotoSort'.")


def cmd_undo_xmp(args, cat, cache, prog) -> None:
    from .xmp import undo_xmp
    res = undo_xmp(cache, cat)
    print(f"Removed {res['removed']} sidecars photosort created, restored {res['restored']} backups.")


def cmd_organize(args, cat, cache, prog) -> None:
    from .organize import apply, plan
    moves = plan(cat, Path(args.dest), scheme=args.by, min_rating=args.min_rating,
                 include_rejects=args.include_rejects, include_alternates=not args.skip_alternates,
                 include_duplicates=args.include_duplicates)
    verb = "move" if args.move else "copy"
    print(f"Plan: {verb} {len(moves)} files into {args.dest} (by {args.by})")
    for src, dst in moves[:15]:
        print(f"  {src}\n    -> {dst}")
    if len(moves) > 15:
        print(f"  … and {len(moves) - 15} more")
    if not args.apply:
        print("Nothing changed. Add --apply to do it.")
        return
    res = apply(moves, move=args.move, log_dir=cache / "organize-logs")
    print(f"{verb}: {res['done']} done · {res['skipped_existing']} skipped (already there)"
          f"\nUndo with:  photosort undo-organize '{res['log']}'")
    if args.move:
        print("Files moved: run  photosort scan " + str(args.dest) + "  to update the catalog.")


def cmd_undo_organize(args, cat, cache, prog) -> None:
    from .organize import undo
    print(undo(Path(args.log)))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="photosort", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--home", default=str(DEFAULT_HOME),
                    help=f"where the catalog and thumbnails live (default {DEFAULT_HOME})")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def decide_opts(p):
        p.add_argument("--burst-gap", type=float, help="seconds between burst frames (default 2)")
        p.add_argument("--blur", type=float,
                       help="how far below typical sharpness counts as blurry (default 1.1; lower = stricter)")
        p.add_argument("--event-gap", type=float, help="hours without photos that split events (default 4)")
        p.add_argument("--series-gap", type=float,
                       help="seconds within which near-identical frames still count as one moment (default 45)")
        p.add_argument("--burst-keep", type=int,
                       help="most frames to keep from one burst (default 3; 1 = only the single best)")
        p.add_argument("--burst-every", type=int,
                       help="one keeper per this many frames of a burst (default 6; lower = keep more)")

    p = sub.add_parser("run", help="scan + analyse + AI + decide (resumable)")
    p.add_argument("folders", nargs="*")
    p.add_argument("--no-ai", action="store_true", help="skip the aesthetic/topic model")
    p.add_argument("--workers", type=int)
    p.add_argument("--retry-errors", action="store_true")
    decide_opts(p)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("scan", help="find photos and read metadata")
    p.add_argument("folders", nargs="*")
    p.set_defaults(fn=cmd_scan)

    p = sub.add_parser("analyze", help="sharpness / exposure / faces / similarity")
    p.add_argument("--workers", type=int)
    p.add_argument("--retry-errors", action="store_true")
    p.set_defaults(fn=cmd_analyze)

    sub.add_parser("ai", help="aesthetic score + topic tags").set_defaults(fn=cmd_ai)

    p = sub.add_parser("decide", help="bursts, duplicates, events, star ratings")
    decide_opts(p)
    p.set_defaults(fn=cmd_decide)

    sub.add_parser("status", help="what is in the catalog").set_defaults(fn=cmd_status)

    p = sub.add_parser("review", help="open the local review page")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    p.set_defaults(fn=cmd_review)

    p = sub.add_parser("write-xmp", help="write ratings/labels/keywords to Lightroom XMP sidecars")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--overwrite-ratings", action="store_true",
                   help="also replace star ratings you already set in Lightroom")
    p.add_argument("--jpeg", choices=["skip", "embed"], default="skip",
                   help="JPEG-only shots: skip (default) or embed XMP into the JPEG (modifies it)")
    p.add_argument("--all", action="store_true", help="rewrite every shot, not just changed ones")
    p.set_defaults(fn=cmd_write_xmp)

    sub.add_parser("undo-xmp", help="remove/restore every sidecar photosort wrote").set_defaults(fn=cmd_undo_xmp)

    p = sub.add_parser("organize", help="copy/move shots into folders (plan first)")
    p.add_argument("dest")
    p.add_argument("--by", choices=["date", "event", "topic", "rating"], default="date")
    p.add_argument("--min-rating", type=int, default=0)
    p.add_argument("--include-rejects", action="store_true")
    p.add_argument("--include-duplicates", action="store_true")
    p.add_argument("--skip-alternates", action="store_true")
    p.add_argument("--move", action="store_true", help="move instead of copy (not for Lightroom-managed photos)")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(fn=cmd_organize)

    p = sub.add_parser("undo-organize", help="undo an organize run from its log")
    p.add_argument("log")
    p.set_defaults(fn=cmd_undo_organize)

    args = ap.parse_args(argv)
    catalog, cache = _paths(args)
    cache.mkdir(parents=True, exist_ok=True)
    cat = Catalog(catalog)
    prog = Progress()
    try:
        args.fn(args, cat, cache, prog)
    except KeyboardInterrupt:
        prog.end()
        print("\nStopped. Progress is saved — run the same command again to continue.")
    finally:
        try:
            cat.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
