# Agent guide: computer-vision-2026 (umbrella repo)

This root is a parent repo that holds the two project submodules plus the robot console. Do project work inside the project folder and read that folder's own guide first.

- `xgo-robot/`: XGO Lite robot dog. Read `xgo-robot/AGENTS.md` and `xgo-robot/docs/PROGRESS.md` before touching hardware. Its remote is `ChampPhil/xgo_robot_kit_playing_fetch`. The robot's checkout is still `~/project/xgo_robot_kit_playing_fetch` on the Pi.
- `drone-robot/`: RoboMaster TT drone + the laptop bridge that drives both robots (`Malfaro43/drone-robot`). Read `drone-robot/AGENTS.md` first; `drone-robot/docs/HARDWARE_DAY.md` before any hardware session. Tests: `cd drone-robot && .venv/bin/python -m pytest`.
- `console/` + `./robot-console`: local web page that checks and drives both robots (see README). Standard library only, Python 3.9+. Tests: `python3 -m unittest discover -s console/tests -t .`

Robot console rules:

- **Keep robot knowledge in the submodules.** Scripts, options, cameras and which robots a script `uses`/`moves` belong in that submodule's `robot-console.json`; addresses in `drone-robot/tello_xgo_bridge/network.py`; status checks in `drone-robot/scripts/comm_check.py --json`. Don't hard-code any of them in `console/`.
- **Mark every script that moves a robot with `moves`.** That's what makes the page ask for press-and-hold and the server refuse an unconfirmed start. Scripts must stop the robot on Ctrl+C (the console's Stop sends SIGINT first and never escalates by itself).
- The server listens on 127.0.0.1 only and checks Host/Origin; keep it that way, it can start flights.
- On macOS it must run from Apple Terminal (Local Network permission); `./robot-console` handles that.

Commit inside a submodule first, then `git add <folder>` in the parent to bump its pointer. Never `git add .` inside `xgo-robot/`: `xgo_starter.py` and `AGENTS.md` are untracked on purpose.
