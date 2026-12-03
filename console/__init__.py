"""Robot console: a local web page to check and drive the dog and the drone.

Start it with ``./robot-console`` (or ``python3 -m console``) from the umbrella repo.

How it fits together:
    catalog.py    reads each submodule's ``robot-console.json``: its scripts, their
                  options, which robots they use and move. The umbrella knows no scripts.
    netconfig.py  network layouts and addresses, loaded from the robots' own network
                  module (drone-robot's ``tello_xgo_bridge/network.py``).
    status.py     background status from the status probe a submodule declares
                  (drone-robot's ``comm_check.py --json``).
    jobs.py       runs scripts as child processes: output, input, stop, one program
                  per robot at a time.
    server.py     JSON API + the page in ``static/`` (127.0.0.1 only).

Standard library only; Python 3.9+.
"""
