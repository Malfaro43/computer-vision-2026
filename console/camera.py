"""Relay robot cameras to the page, always showing the newest frame.

A robot serves MJPEG: an endless HTTP response of JPEG parts. Copying those bytes
straight through lets old frames pile up in network buffers whenever the page falls
behind, so the picture drifts further into the past. Instead, one background reader per
camera keeps only the latest frame, and each viewer is sent whatever is newest when it
is ready for more. One connection to the robot serves every open tab, and the reader
stops a few seconds after the last viewer leaves.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from typing import Iterator, Optional

BOUNDARY = b"frame"
IDLE_STOP_S = 5.0          # stop reading a camera this long after the last viewer leaves


def mjpeg_frames(stream, boundary: bytes) -> Iterator[bytes]:
    """JPEG payloads from a multipart MJPEG ``stream`` (with or without Content-Length)."""
    delimiter = b"--" + boundary
    while True:
        line = stream.readline()
        if not line:
            return
        if not line.strip() or line.strip().startswith(delimiter):
            continue                          # blank line or part delimiter
        headers = {}
        while line.strip():
            name, _, value = line.partition(b":")
            headers[name.strip().lower()] = value.strip()
            line = stream.readline()
            if not line:
                return
        length = headers.get(b"content-length")
        if length:
            data = stream.read(int(length))
            if len(data) < int(length):
                return
        else:                                 # no length: read up to the next delimiter
            parts = []
            while True:
                line = stream.readline()
                if not line:
                    return
                if line.strip().startswith(delimiter):
                    break
                parts.append(line)
            data = b"".join(parts).rstrip(b"\r\n")
        yield data


def boundary_of(content_type: str) -> bytes:
    for part in content_type.split(";"):
        key, _, value = part.strip().partition("=")
        if key.lower() == "boundary":
            return value.strip('"').encode()
    return BOUNDARY


class Feed:
    """The newest frame of one camera URL, read by a background thread."""

    def __init__(self, url: str, timeout: float) -> None:
        self.url = url
        self.timeout = timeout
        self._cv = threading.Condition()
        self._frame: Optional[bytes] = None
        self._seq = 0
        self._viewers = 0
        self._running = False
        self.error = ""

    def _read(self) -> None:
        try:
            with urllib.request.urlopen(self.url, timeout=self.timeout) as resp:
                boundary = boundary_of(resp.headers.get("Content-Type", ""))
                idle_since = None
                for frame in mjpeg_frames(resp, boundary):
                    with self._cv:
                        self._frame, self._seq = frame, self._seq + 1
                        self._cv.notify_all()
                        if self._viewers:
                            idle_since = None
                        elif idle_since is None:
                            idle_since = time.monotonic()
                        elif time.monotonic() - idle_since > IDLE_STOP_S:
                            break
                self.error = "the camera stopped sending"
        except (OSError, ValueError) as exc:
            self.error = str(getattr(exc, "reason", exc))
        finally:
            with self._cv:
                self._running = False
                self._frame = None
                self._cv.notify_all()

    def frames(self, timeout: float) -> Iterator[bytes]:
        """Newest frames for one viewer; ends when the camera stops or goes quiet."""
        with self._cv:
            self._viewers += 1
            if not self._running:
                self._running, self.error, self._frame = True, "", None
                threading.Thread(target=self._read, name="camera-feed", daemon=True).start()
            seen = self._seq
        try:
            while True:
                with self._cv:
                    if not self._cv.wait_for(lambda: self._seq != seen or not self._running,
                                             timeout):
                        return                # no new frame in time
                    if self._seq == seen:     # reader ended without a new frame
                        return
                    seen, frame = self._seq, self._frame
                if frame is not None:
                    yield frame               # skipped frames are simply never sent
        finally:
            with self._cv:
                self._viewers -= 1


class Feeds:
    """One ``Feed`` per camera URL."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self._feeds: dict = {}
        self._lock = threading.Lock()

    def get(self, url: str) -> Feed:
        with self._lock:
            feed = self._feeds.get(url)
            if feed is None:
                feed = self._feeds[url] = Feed(url, self.timeout)
            return feed


def part(frame: bytes) -> bytes:
    """One MJPEG part for the page."""
    return (b"--" + BOUNDARY + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
            + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
