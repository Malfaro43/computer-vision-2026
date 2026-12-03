# computer-vision-2026

Umbrella repository for the 2026 computer-vision robotics projects. Each project is its own Git repository, linked here as a submodule.

| Folder | Repository | Project |
| --- | --- | --- |
| [`xgo-robot/`](xgo-robot) | [ChampPhil/xgo_robot_kit_playing_fetch](https://github.com/ChampPhil/xgo_robot_kit_playing_fetch) | XGO Lite robot dog: color-block detection, teleop, fetch/pickup |
| [`drone-robot/`](drone-robot) | [Malfaro43/drone-robot](https://github.com/Malfaro43/drone-robot) | RoboMaster TT drone: searches for a target pad and maps a safe route, which the XGO dog then walks (laptop bridge for both robots) |

The two projects work together: `drone-robot` drives both robots from the laptop through its `tello_xgo_bridge`, and the dog's side of that link (`POST /command` with a stop-if-silent watchdog) lives in `xgo-robot/scripts/xgo_robot/`. Start with [`drone-robot/README.md`](drone-robot/README.md); try it all in simulation with `drone-robot/scripts/run_mission.py --sim`.

## Robot console

A local web page for both robots: whether the laptop can reach the dog and the drone right now, every script either project offers (run it, answer its prompts, stop it), both cameras, and a log of every run.

```bash
./robot-console          # opens http://127.0.0.1:8777/
```

- **Run it from Apple Terminal on macOS.** The robots are local-network addresses, and only apps with the Local Network permission reach them. `./robot-console` reopens itself in Apple Terminal when started anywhere else.
- **Network:** pick *Travel router* or *Drone's own Wi-Fi* at the top; *Addresses* overrides an address that changed. Every script gets the choice as `--net/--drone/--pi`.
- **Moving a robot** (orange dot) needs press-and-hold on the start button. **Stop** sends Ctrl+C, which lands the drone or stops the dog; *Stop everything* does that for every running script.
- **One program per robot** at a time; the status check skips a robot a script is using.
- Logs and the network choice live in `.console/` (git-ignored). Python 3.9+, standard library only.

**How it connects to the projects.** The console knows no scripts or addresses itself:

| What | Comes from |
| --- | --- |
| Scripts, their options, which robots they use and move, cameras | each submodule's `robot-console.json` (found through `.gitmodules`) |
| Network layouts and addresses | `drone-robot/tello_xgo_bridge/network.py` |
| Robot status | `drone-robot/scripts/comm_check.py --json` |

To offer a new script, add an entry to that project's `robot-console.json` (the format is at the top of `console/catalog.py`). Tests: `python3 -m unittest discover -s console/tests -t .`

## Clone

```bash
git clone --recurse-submodules https://github.com/Malfaro43/computer-vision-2026.git
# already cloned without submodules:
git submodule update --init --recursive
```

## Working with submodules

Commit and push inside the project folder first, then record the new pointer in the parent:

```bash
cd xgo-robot && git commit -am "..." && git push && cd ..
git add xgo-robot && git commit -m "Bump xgo-robot" && git push
```

Pull the latest of every project: `git submodule update --remote --merge`.
