"""HTTP API and static page for the robot console (standard library only).

Listens on 127.0.0.1 only. Because it can start flight scripts, every request must
carry this server's own Host, and POSTs must come from this page (Origin check), so a
web page elsewhere can't drive it (cross-site requests, DNS rebinding).

    GET  /api/catalog                 repos and scripts from the manifests
    GET  /api/state                   network choice, robot status, runs, locks, cameras
    GET  /api/cameras/<robot>/stream  a robot's camera, relayed (manifest cameras only)
    GET  /api/cameras/<robot>/readings  that robot's sensor values (JSON), relayed
    GET  /api/logs                    saved run logs, newest first
    GET  /api/logs/<name>             one log
    POST /api/stop-all                one stop step for every running script
    POST /api/network                 {"layout", "drone", "pi"}
    POST /api/status/check            run the status probe now
    POST /api/status/auto             {"on": bool}
    POST /api/preview                 {"script", "values"} -> the command line
    POST /api/jobs                    {"script", "values", "confirm_moves"} -> run
    GET  /api/jobs/<id>?offset=N      new output since N
    POST /api/jobs/<id>/input         {"text"}
    POST /api/jobs/<id>/stop          one stop step (Ctrl+C, then terminate, then kill)
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .camera import BOUNDARY, Feeds, part
from .catalog import RequestError, build_command
from .jobs import Busy

STATIC = Path(__file__).resolve().parent / "static"
MAX_BODY = 64_000
READINGS_TIMEOUT = 2.0     # seconds to wait for a robot's sensor values
READINGS_MAX = 256_000     # bytes
CAMERA_TIMEOUT = 8.0     # s to connect to a robot camera, and between its frames


class Console:
    """Everything the handlers need, in one place."""

    def __init__(self, catalog, netconfig, jobs, status) -> None:
        self.catalog = catalog
        self.netconfig = netconfig
        self.jobs = jobs
        self.status = status
        self.feeds = Feeds(CAMERA_TIMEOUT)

    def environment(self) -> dict:
        # Whether this terminal may reach the local network is judged from evidence by the
        # status check (ping answers, connections don't), not guessed from its name.
        return {"terminal": os.environ.get("TERM_PROGRAM", ""), "local_network_warning": ""}

    def cameras(self) -> list:
        sel = self.netconfig.selection
        out = []
        for cam in self.catalog.cameras:
            start = cam.start_script
            job = self.jobs.running_for(start.key) if start else None
            out.append(cam.public(sel, job))
        return out

    def state(self) -> dict:
        return {"network": self.netconfig.public(), "status": self.status.latest(),
                "jobs": [j.public() for j in self.jobs.all()],
                "busy": self.jobs.locks.owners(), "cameras": self.cameras(),
                "environment": self.environment()}

    def command(self, body: dict):
        script = self.catalog.scripts.get(body.get("script", ""))
        if script is None:
            raise RequestError(f"unknown script {body.get('script')!r}")
        values = body.get("values") or {}
        if not isinstance(values, dict):
            raise RequestError("values must be an object")
        return build_command(script, values, self.netconfig.selection)

    def run(self, body: dict):
        command = self.command(body)
        if command.script.moves and body.get("confirm_moves") is not True:
            raise RequestError(f"{command.script.title} moves the "
                               f"{' and '.join(command.script.moves)}: confirm the area is "
                               "clear first")
        return self.jobs.start(command)


class Handler(BaseHTTPRequestHandler):
    console: Console = None          # set by make_server
    server_version = "RobotConsole/1"

    def log_message(self, fmt, *args):  # keep the terminal for real problems
        pass

    # -- plumbing ---------------------------------------------------------------------
    def _send(self, status: int, payload, content_type="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str):
        self._send(status, {"ok": False, "error": message})

    def _own_host(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:          # same-origin fetches may omit it; Host was checked
            return True
        return urlsplit(origin).netloc == self.headers.get("Host", "")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise RequestError("request too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode() or "{}")
        except ValueError:
            raise RequestError("body must be JSON") from None
        if not isinstance(body, dict):
            raise RequestError("body must be a JSON object")
        return body

    # -- routes -----------------------------------------------------------------------
    def do_GET(self):
        if not self._own_host():
            return self._error(403, "wrong host")
        url = urlsplit(self.path)
        c = self.console
        if url.path == "/api/catalog":
            return self._send(200, c.catalog.public())
        if url.path == "/api/state":
            return self._send(200, c.state())
        if url.path == "/api/logs":
            return self._send(200, {"logs": c.jobs.logs()})
        m = re.fullmatch(r"/api/cameras/(\w+)/stream", url.path)
        if m:
            return self._camera(m.group(1))
        m = re.fullmatch(r"/api/cameras/(\w+)/readings", url.path)
        if m:
            return self._readings(m.group(1))
        m = re.fullmatch(r"/api/logs/([\w.-]+\.log)", url.path)
        if m:
            try:
                return self._send(200, {"name": m.group(1), "text": c.jobs.read_log(m.group(1))})
            except (OSError, FileNotFoundError):
                return self._error(404, "no such log")
        m = re.fullmatch(r"/api/jobs/(\d+)", url.path)
        if m:
            job = c.jobs.get(m.group(1))
            if job is None:
                return self._error(404, "no such run")
            offset = int((parse_qs(url.query).get("offset") or ["0"])[0] or 0)
            text, nxt = job.read(offset)
            return self._send(200, {"job": job.public(), "text": text, "offset": nxt})
        return self._static(url.path)

    def do_POST(self):
        if not self._own_host() or not self._same_origin():
            return self._error(403, "requests must come from the console page")
        url = urlsplit(self.path)
        c = self.console
        try:
            body = self._body()
            if url.path == "/api/network":
                sel = c.netconfig.update(str(body.get("layout") or ""),
                                         str(body.get("drone") or ""), str(body.get("pi") or ""))
                c.status.refresh()
                return self._send(200, {"ok": True, "selection": sel.public()})
            if url.path == "/api/status/check":
                c.status.refresh()
                return self._send(200, {"ok": True})
            if url.path == "/api/status/auto":
                c.status.auto = bool(body.get("on"))
                if c.status.auto:
                    c.status.refresh()
                return self._send(200, {"ok": True, "auto": c.status.auto})
            if url.path == "/api/preview":
                command = c.command(body)
                return self._send(200, {"ok": True, "command": command.text})
            if url.path == "/api/jobs":
                job = c.run(body)
                return self._send(200, {"ok": True, "job": job.public()})
            if url.path == "/api/stop-all":
                return self._send(200, {"ok": True, "stopped": c.jobs.stop_all()})
            m = re.fullmatch(r"/api/jobs/(\d+)/(input|stop)", url.path)
            if m:
                job = c.jobs.get(m.group(1))
                if job is None:
                    return self._error(404, "no such run")
                if m.group(2) == "stop":
                    return self._send(200, {"ok": True, "step": job.stop()})
                job.send(str(body.get("text", "")))
                return self._send(200, {"ok": True})
            return self._error(404, "not found")
        except (RequestError, ValueError) as exc:
            return self._error(400, str(exc))
        except Busy as exc:
            return self._error(409, str(exc))
        except RuntimeError as exc:
            return self._error(409, str(exc))

    def _camera(self, robot: str):
        """Relay a robot's MJPEG camera through this server.

        The browser only ever talks to 127.0.0.1; this process (started from a terminal
        with macOS's Local Network permission) fetches the robot's stream. Only cameras a
        manifest declares can be relayed.
        """
        cam = next((c for c in self.console.cameras() if c["robot"] == robot), None)
        if cam is None:
            return self._error(404, "no such camera")
        feed = self.console.feeds.get(cam["url"])
        frames = feed.frames(CAMERA_TIMEOUT)
        first = next(frames, None)
        if first is None:
            return self._error(502, f"camera not reachable: {feed.error or 'no picture'}")
        self.send_response(200)
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY.decode()}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(part(first))
            for frame in frames:            # newest frame each time; stale ones are dropped
                self.wfile.write(part(frame))
        except (OSError, ValueError):
            pass                            # the tab closed
        finally:
            frames.close()

    def _readings(self, robot: str):
        """Relay a robot's sensor JSON (the URL its manifest gives for this camera)."""
        cam = next((c for c in self.console.cameras() if c["robot"] == robot), None)
        if cam is None or not cam.get("readings"):
            return self._error(404, "no readings for this robot")
        try:
            with urllib.request.urlopen(cam["readings"]["url"], timeout=READINGS_TIMEOUT) as resp:
                data = json.loads(resp.read(READINGS_MAX).decode("utf-8", "replace"))
        except (OSError, ValueError) as exc:
            return self._error(502, f"no readings: {getattr(exc, 'reason', exc)}")
        if not isinstance(data, dict):
            return self._error(502, "no readings: not a JSON object")
        return self._send(200, data)

    def _static(self, path: str):
        name = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (STATIC / name).resolve()
        if STATIC not in target.parents or not target.is_file():
            return self._error(404, "not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        return self._send(200, target.read_bytes(), ctype)


def make_server(console: Console, port: int, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    handler = type("ConsoleHandler", (Handler,), {"console": console})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
