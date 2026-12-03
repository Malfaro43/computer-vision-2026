"""Start the robot console: ``python3 -m console`` from the umbrella repo.

Prefer ``./robot-console``, which on macOS makes sure it runs from Apple Terminal (the
scripts it starts inherit that terminal's Local Network permission).
"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path

from .catalog import Catalog
from .jobs import JobManager, RobotLocks
from .netconfig import NetworkConfig
from .server import Console, make_server
from .status import StatusMonitor

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PORT = 8777   # not 8080: the dog's server and the drone camera page use that


def build(root: Path, interval: float, auto: bool = True) -> Console:
    catalog = Catalog.load(root)
    state_dir = root / ".console"            # git-ignored: network choice and run logs
    netconfig = NetworkConfig(catalog.network_module, state_dir / "state.json")
    locks = RobotLocks()
    status = StatusMonitor(catalog, netconfig, locks, interval=interval, auto=auto)
    return Console(catalog, netconfig, JobManager(locks, log_dir=state_dir / "logs"), status)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="robot-console", description=__doc__)
    p.add_argument("--port", type=int, default=DEFAULT_PORT,
                   help=f"page port (default {DEFAULT_PORT})")
    p.add_argument("--interval", type=float, default=20.0,
                   help="seconds between automatic status checks (default 20)")
    p.add_argument("--no-auto", action="store_true",
                   help="only check status when asked in the page")
    p.add_argument("--no-browser", action="store_true", help="don't open the page")
    p.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = p.parse_args(argv)

    console = build(args.root, args.interval, auto=not args.no_auto)
    for problem in console.catalog.problems:
        print(f"Manifest problem: {problem}", file=sys.stderr)
    for repo in console.catalog.repos:
        if repo.problem:
            print(f"{repo.name}: {repo.problem}", file=sys.stderr)
    try:
        server = make_server(console, args.port)
    except OSError as exc:
        print(f"Can't listen on 127.0.0.1:{args.port} ({exc}). Is the console already "
              f"running? Try --port.", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{args.port}/"
    scripts = len(console.catalog.scripts)
    print(f"Robot console: {url}  ({scripts} scripts from "
          f"{', '.join(r.name for r in console.catalog.repos) or 'no submodules'})")
    warn = console.environment()["local_network_warning"]
    if warn:
        print("WARNING: " + warn, file=sys.stderr)
    print("Ctrl+C here stops the console and sends Ctrl+C to anything still running.")
    console.status.start()
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping: Ctrl+C to running scripts ...")
    finally:
        console.jobs.stop_all()
        console.status.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
