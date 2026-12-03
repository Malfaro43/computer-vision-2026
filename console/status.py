"""Background status of both robots, from the status probe a submodule declares.

The probe is a normal script (drone-robot's ``comm_check.py --json``) run as a child
process, so the checks exist once, in the robots' repo, and the console only shows
them. A robot a script is using is skipped (its lock is taken), and the probe tells the
script to leave it out with the manifest's ``skip`` flag.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Optional

from .catalog import RequestError, build_command
from .jobs import RobotLocks

PROBE_TIMEOUT = 60.0
OWNER = "status"


class StatusMonitor:
    def __init__(self, catalog, netconfig, locks: RobotLocks, interval: float = 20.0,
                 auto: bool = True, run=subprocess.run) -> None:
        self.catalog = catalog
        self.netconfig = netconfig
        self.locks = locks
        self.interval = interval
        self.auto = auto
        self._run = run
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest: dict = {"state": "never"}
        self._checking = False

    @property
    def available(self) -> bool:
        return self.catalog.status_probe is not None and self.netconfig.available

    def latest(self) -> dict:
        with self._lock:
            return dict(self._latest, checking=self._checking, auto=self.auto,
                        interval=self.interval, available=self.available)

    def start(self) -> "StatusMonitor":
        threading.Thread(target=self._loop, name="status", daemon=True).start()
        return self

    def close(self) -> None:
        self._stop.set()
        self._wake.set()

    def refresh(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        first = True
        while not self._stop.is_set():
            if first or self.auto or self._wake.is_set():
                self._wake.clear()
                self.check()
            first = False
            self._wake.wait(self.interval)

    def check(self) -> dict:
        """Run the probe once (skipping busy robots) and store the result."""
        probe = self.catalog.status_probe
        if not self.available:
            with self._lock:
                self._latest = {"state": "unavailable",
                                "error": "no submodule declares a status probe and network"}
            return self.latest()
        free, skipped = [], []
        for robot in probe.uses:
            (skipped if self.locks.try_acquire([robot], OWNER) else free).append(robot)
        try:
            if not free:
                with self._lock:
                    self._latest = dict(self._latest, skipped=skipped,
                                        note="both robots are in use by running scripts")
                return self.latest()
            extra = tuple(t for r in skipped for t in [probe.repo.status_skip.get(r)] if t)
            with self._lock:
                self._checking = True
            result = self._probe(probe, extra)
            result["skipped"] = skipped
            with self._lock:
                self._latest = result
        finally:
            self.locks.release(OWNER)
            with self._lock:
                self._checking = False
        return self.latest()

    def _probe(self, probe, extra: tuple) -> dict:
        selection = self.netconfig.selection
        base = {"checked_at": time.time(),
                "selection": selection.public() if selection else None}
        try:
            command = build_command(probe, {}, selection, extra)
            done = self._run([str(a) for a in command.argv], cwd=str(command.cwd),
                             capture_output=True, text=True, timeout=PROBE_TIMEOUT)
        except RequestError as exc:
            return dict(base, state="error", error=str(exc))
        except subprocess.TimeoutExpired:
            return dict(base, state="error", error=f"the status check took over "
                                                     f"{PROBE_TIMEOUT:.0f} s")
        except OSError as exc:
            return dict(base, state="error", error=f"couldn't run the status check: {exc}")
        report = parse_report(done.stdout)
        if report is None:
            tail = (done.stderr or done.stdout or "").strip().splitlines()[-3:]
            return dict(base, state="error", error="the status check printed no report"
                        + (": " + " | ".join(tail) if tail else ""))
        return dict(base, state="ok" if report.get("ok") else "problems", report=report)


def parse_report(stdout: str) -> Optional[dict]:
    """The last line of ``stdout`` that is a JSON object, or None."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None
