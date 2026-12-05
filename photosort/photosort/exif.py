"""Thin wrapper around a long-running `exiftool -stay_open` process.

exiftool is the only tool that reads every Sony ARW variant reliably and can write XMP
sidecars the way Lightroom expects. Keeping one process open avoids the ~150 ms Perl
start-up per file, which matters with tens of thousands of photos.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from typing import Sequence

SENTINEL = "{ready}"


class ExifToolError(RuntimeError):
    pass


def exiftool_path() -> str:
    path = shutil.which("exiftool")
    if not path:
        raise ExifToolError(
            "exiftool is not installed. On a Mac run:  brew install exiftool")
    return path


class ExifTool:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [exiftool_path(), "-stay_open", "True", "-@", "-", "-common_args",
             "-charset", "filename=utf8"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._lock = threading.Lock()
        # drain stderr so the pipe never fills up and blocks exiftool
        self._errors: list[str] = []
        self._t = threading.Thread(target=self._drain, daemon=True)
        self._t.start()

    def _drain(self) -> None:
        assert self.proc.stderr
        for line in iter(self.proc.stderr.readline, b""):
            self._errors.append(line.decode("utf-8", "replace").rstrip())
            if len(self._errors) > 200:
                del self._errors[:100]

    def execute(self, *args: str) -> bytes:
        with self._lock:
            assert self.proc.stdin and self.proc.stdout
            payload = "\n".join(args) + "\n-execute\n"
            self.proc.stdin.write(payload.encode("utf-8"))
            self.proc.stdin.flush()
            out = bytearray()
            marker = (SENTINEL + "\n").encode()
            fd = self.proc.stdout.fileno()
            while not out.endswith(marker) and not out.endswith(marker.replace(b"\n", b"\r\n")):
                chunk = os.read(fd, 65536)
                if not chunk:
                    raise ExifToolError("exiftool exited unexpectedly: " + " | ".join(self._errors[-5:]))
                out += chunk
            return bytes(out[: out.rfind(SENTINEL.encode())])

    def metadata(self, paths: Sequence[str]) -> list[dict]:
        if not paths:
            return []
        tags = ["-DateTimeOriginal", "-SubSecTimeOriginal", "-SubSecDateTimeOriginal",
                "-CreateDate", "-Model", "-SerialNumber", "-InternalSerialNumber",
                "-LensModel", "-LensID", "-ISO#", "-ExposureTime#", "-FNumber#",
                "-FocalLength#", "-ImageWidth#", "-ImageHeight#", "-Orientation#", "-GPSLatitude#",
                "-GPSLongitude#", "-Rating#", "-SequenceNumber", "-ReleaseMode"]
        raw = self.execute("-json", "-api", "LargeFileSupport=1", *tags, *paths)
        try:
            return json.loads(raw.decode("utf-8", "replace") or "[]")
        except json.JSONDecodeError:
            # one bad file can break the batch's JSON; retry one by one
            if len(paths) == 1:
                return [{"SourceFile": paths[0]}]
            out: list[dict] = []
            for p in paths:
                out.extend(self.metadata([p]))
            return out

    def preview(self, path: str) -> bytes | None:
        """Largest embedded JPEG in a RAW file (Sony ARW: JpgFromRaw / PreviewImage)."""
        for tag in ("-JpgFromRaw", "-PreviewImage", "-OtherImage", "-ThumbnailImage"):
            data = self.execute("-b", tag, path)
            if data and data[:2] == b"\xff\xd8":
                return data
        return None

    def write(self, args: Sequence[str]) -> str:
        return self.execute(*args).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            if self.proc.poll() is None and self.proc.stdin:
                self.proc.stdin.write(b"-stay_open\nFalse\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()

    def __enter__(self) -> "ExifTool":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
