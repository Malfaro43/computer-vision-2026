"""Run scripts as child processes the page can watch, answer and stop.

- Output (stdout and stderr together) is kept per run and read by offset, so the page
  polls for whatever is new. Raw chunks, not lines, so prompts without a newline show up.
- Every run is also written to a log file (``.console/logs/``), which outlives the console.
- Text typed in the page goes to the script's stdin (its ``input()`` prompts).
- Stop escalates one step per press: Ctrl+C (SIGINT; the scripts land the drone / stop
  the dog on it), then SIGTERM, then SIGKILL. Nothing escalates by itself: a drone that
  is landing must be left to finish. Over ``ssh -tt`` the first step sends a real Ctrl+C
  through the remote terminal, so the program on the Pi gets it too.
- ``RobotLocks``: one program at a time per robot (the drone's SDK allows one
  controller, and two programs walking the dog would fight). The status probe takes the
  same locks, so it never talks to a robot a script is using.
"""

from __future__ import annotations

import codecs
import itertools
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

MAX_OUTPUT = 500_000       # characters kept in memory per run (older output is dropped)
KEEP_JOBS = 40
STOP_STEPS = ("ctrl-c", "terminate", "kill")
LOG_NAME = re.compile(r"^[\w.-]+\.log$")


class Busy(RuntimeError):
    pass


class RobotLocks:
    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._owner: dict = {}

    def try_acquire(self, robots, owner: str) -> list:
        """Take every robot in ``robots`` or none; returns the busy ones ([] = taken)."""
        with self._cv:
            busy = [r for r in robots if r in self._owner]
            if not busy:
                for r in robots:
                    self._owner[r] = owner
            return busy

    def acquire(self, robots, owner: str, timeout: float) -> list:
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                busy = [r for r in robots if r in self._owner]
                if not busy:
                    for r in robots:
                        self._owner[r] = owner
                    return []
                left = deadline - time.monotonic()
                if left <= 0:
                    return busy
                self._cv.wait(left)

    def release(self, owner: str) -> None:
        with self._cv:
            for r in [r for r, o in self._owner.items() if o == owner]:
                del self._owner[r]
            self._cv.notify_all()

    def owners(self) -> dict:
        with self._cv:
            return dict(self._owner)


class Job:
    def __init__(self, job_id: str, command, on_exit: Callable[["Job"], None],
                 log_path: Optional[Path] = None) -> None:
        self.id = job_id
        self.command = command
        self.script = command.script
        self._on_exit = on_exit
        self._lock = threading.Lock()
        self._chunks: list = []
        self._size = 0
        self._dropped = 0
        self.started = time.time()
        self.ended: Optional[float] = None
        self.returncode: Optional[int] = None
        self.stop_step = 0
        self.proc: Optional[subprocess.Popen] = None
        self.log_path = log_path
        self._log = None

    # -- lifecycle ------------------------------------------------------------------
    def start(self) -> None:
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log = open(self.log_path, "w", encoding="utf-8")
            self._log.write(f"# {self.script.title}\n"
                            f"# started {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        kwargs: dict = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True        # Ctrl+C reaches the whole group
        else:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        self._append(f"$ {self.command.text}\n")
        try:
            self.proc = subprocess.Popen(
                [str(a) for a in self.command.argv], cwd=str(self.command.cwd),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=env, **kwargs)
        except OSError as exc:
            self._append(f"Could not start: {exc}\n")
            self._finish(127)
            return
        threading.Thread(target=self._pump, name=f"job-{self.id}", daemon=True).start()

    def _pump(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        fd = self.proc.stdout.fileno()
        while True:
            try:
                data = os.read(fd, 4096)
            except OSError:
                data = b""
            if not data:
                break
            self._append(decoder.decode(data))
        self._append(decoder.decode(b"", final=True))
        code = self.proc.wait()
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass
        self._finish(code)

    def _finish(self, code: int) -> None:
        with self._lock:
            self.returncode = code
            self.ended = time.time()
        self._append(f"\n[exited with code {code}]\n")
        with self._lock:
            if self._log:
                self._log.close()
                self._log = None
        self._on_exit(self)

    # -- output ---------------------------------------------------------------------
    def _append(self, text: str) -> None:
        if not text:
            return
        text = text.replace("\r\n", "\n")
        with self._lock:
            self._chunks.append(text)
            self._size += len(text)
            while self._size > MAX_OUTPUT and len(self._chunks) > 1:
                old = self._chunks.pop(0)
                self._size -= len(old)
                self._dropped += len(old)
            if self._log:
                self._log.write(text)
                self._log.flush()

    def read(self, offset: int = 0) -> tuple:
        """(text after ``offset``, next offset). Output that was dropped is skipped."""
        with self._lock:
            whole = "".join(self._chunks)
            start = max(offset - self._dropped, 0)
            return whole[start:], self._dropped + len(whole)

    # -- control --------------------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.proc is not None and self.returncode is None

    def send(self, text: str) -> None:
        if not self.running:
            raise RuntimeError("this run has finished")
        line = text if text.endswith("\n") else text + "\n"
        self._append(line if text.strip() else "\n")
        try:
            self.proc.stdin.write(line.encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            raise RuntimeError("the script isn't reading input any more") from None

    def stop(self) -> str:
        """One step of stop escalation; returns the step taken."""
        if not self.running:
            return "finished"
        step = STOP_STEPS[min(self.stop_step, len(STOP_STEPS) - 1)]
        self.stop_step += 1
        self._append(f"\n[stop: {step}]\n")
        try:
            if step == "ctrl-c" and self.script.tty:
                self.proc.stdin.write(b"\x03")        # through the remote terminal
                self.proc.stdin.flush()
            elif os.name == "posix":
                sig = {"ctrl-c": signal.SIGINT, "terminate": signal.SIGTERM,
                       "kill": signal.SIGKILL}[step]
                os.killpg(self.proc.pid, sig)
            elif step == "ctrl-c":
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                self.proc.kill() if step == "kill" else self.proc.terminate()
        except (OSError, ValueError):
            pass
        return step

    def public(self) -> dict:
        return {"id": self.id, "key": self.script.key, "title": self.script.title,
                "command": self.command.text, "link": self.command.link,
                "uses": list(self.script.uses), "moves": list(self.script.moves),
                "interactive": self.script.interactive, "running": self.running,
                "started": self.started, "ended": self.ended, "returncode": self.returncode,
                "stop_step": self.stop_step,
                "log": self.log_path.name if self.log_path else None}


class JobManager:
    def __init__(self, locks: RobotLocks, log_dir: Optional[Path] = None,
                 lock_wait: float = 20.0) -> None:
        self.locks = locks
        self.log_dir = log_dir
        self.lock_wait = lock_wait
        self._jobs: dict = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def start(self, command) -> Job:
        job_id = str(next(self._ids))
        owner = f"job:{job_id}"
        uses = list(command.script.uses)
        # A status probe holds robots for a few seconds: wait for it, not for a script.
        busy = self.locks.acquire(uses, owner, self.lock_wait) if uses else []
        if busy:
            holders = {self.locks.owners().get(r) for r in busy}
            names = [self._jobs[h[4:]].script.title for h in holders
                     if h and h.startswith("job:") and h[4:] in self._jobs]
            raise Busy(f"The {' and '.join(busy)} {'is' if len(busy) == 1 else 'are'} busy"
                       + (f" with {', '.join(names)}" if names else "") + ". Stop that first.")
        log_path = None
        if self.log_dir:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            log_path = self.log_dir / f"{stamp}-{command.script.repo.name}-{command.script.id}-{job_id}.log"
        job = Job(job_id, command, on_exit=lambda j: self.locks.release(f"job:{j.id}"),
                  log_path=log_path)
        with self._lock:
            self._jobs[job_id] = job
            for old in list(self._jobs)[:-KEEP_JOBS]:
                if not self._jobs[old].running:
                    del self._jobs[old]
        job.start()
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def all(self) -> list:
        with self._lock:
            return list(self._jobs.values())

    def running_for(self, key: str) -> Optional[Job]:
        return next((j for j in self.all() if j.running and j.script.key == key), None)

    def stop_all(self) -> int:
        stopped = 0
        for job in self.all():
            if job.running:
                job.stop()
                stopped += 1
        return stopped

    def wait_all(self, timeout: float, say=print) -> list:
        """Wait for running scripts to finish (after Ctrl+C they land / stop the dog and
        clean up). Keeps reading their output meanwhile, so a script's last prints don't
        fail on a closed pipe and cut its cleanup short. Returns the ones still running."""
        deadline = time.monotonic() + timeout
        waiting = [j for j in self.all() if j.running]
        if waiting:
            say("Waiting for " + ", ".join(j.script.title for j in waiting) + " to finish ...")
        while waiting and time.monotonic() < deadline:
            time.sleep(0.2)
            waiting = [j for j in waiting if j.running]
        return waiting

    # -- logs on disk -----------------------------------------------------------------
    def logs(self, limit: int = 200) -> list:
        if not self.log_dir or not self.log_dir.is_dir():
            return []
        out = []
        for path in sorted(self.log_dir.glob("*.log"), reverse=True)[:limit]:
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    title = fh.readline()[2:].strip()
                size = path.stat().st_size
                with open(path, "rb") as fh:
                    fh.seek(max(0, size - 200))
                    tail = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            m = re.search(r"\[exited with code (-?\d+)\]\s*$", tail)
            out.append({"name": path.name, "title": title, "size": size,
                        "modified": path.stat().st_mtime,
                        "returncode": int(m.group(1)) if m else None})
        return out

    def read_log(self, name: str, max_chars: int = 1_000_000) -> str:
        if not self.log_dir or not LOG_NAME.match(name):
            raise FileNotFoundError(name)
        text = (self.log_dir / name).read_text(encoding="utf-8", errors="replace")
        return text[-max_chars:]
