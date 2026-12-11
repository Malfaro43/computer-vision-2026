"""What the console can run, read from each submodule's ``robot-console.json``.

The umbrella repo knows no scripts itself. Every submodule listed in ``.gitmodules``
may ship a manifest that says which of its scripts the console offers, their options,
which robots they talk to (``uses``) and which they physically move (``moves``). This
module loads those manifests, checks a run request against them and turns it into the
exact command line, so the web page never builds commands itself.

Manifest (all keys optional except ``scripts[].id`` / ``title`` and ``run`` or ``command``)::

    {
      "title": "Drone + laptop bridge",
      "python": ".venv/bin/python",                 # interpreter for "run" scripts
      "setup": "how to create that interpreter",
      "network": {"module": "pkg/network.py"},      # robot addresses (one repo)
      "status": {"run": [...], "network_args": [...], "uses": [...],
                 "skip": {"dog": "--no-dog"}},      # JSON status probe (see status.py)
      "remote": {"dog": {"user": "pi", "root": "~/checkout",
                         "host_key_alias": "xgo-dog"}},   # SSH trust by name, not IP
      "scripts": [{
        "id": "comm-check", "title": "...", "group": "Checks", "description": "...",
        "run": ["scripts/comm_check.py"],           # local: argv after the interpreter
        "remote": "dog", "command": "cd {root} && ...", "tty": false,   # or over SSH
        "network_args": ["net", "drone", "pi"],     # pass the console's network choice
        "uses": ["drone"], "moves": ["drone"],
        "interactive": false, "long_running": false, "link": "http://127.0.0.1:{port}/",
        "more": false,                              # listed under "More" (tools, diagnostics)
        "hidden": false,                            # not listed (e.g. started by a camera)
        "args": [{"name": "rounds", "type": "int", "default": 5, "label": "Rounds",
                  "flag": "--rounds" (default "--<name>"; null = positional),
                  "required": false, "choices": [...]}]
      }]
    }
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

MANIFEST = "robot-console.json"
ROBOTS = ("dog", "drone")
NETWORK_FLAGS = {"net": "--net", "drone": "--drone", "pi": "--pi"}
ARG_TYPES = ("int", "float", "str", "bool", "choice")
SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]


class ManifestError(ValueError):
    """A manifest that can't be used as written."""


class RequestError(ValueError):
    """A run request that doesn't fit the script's declared options."""


def fill(template: str, values: dict) -> str:
    """Replace ``{name}`` placeholders that ``values`` knows; leave everything else."""
    return re.sub(r"\{([A-Za-z_][\w-]*)\}",
                  lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0),
                  template)


@dataclass(frozen=True)
class Arg:
    name: str
    type: str = "str"
    label: str = ""
    flag: Optional[str] = None
    default: Any = None
    required: bool = False
    choices: tuple = ()

    @classmethod
    def from_manifest(cls, raw: dict, where: str) -> "Arg":
        if "name" not in raw:
            raise ManifestError(f"{where}: an arg has no name")
        kind = raw.get("type", "str")
        if kind not in ARG_TYPES:
            raise ManifestError(f"{where}: arg {raw['name']!r} has unknown type {kind!r}")
        if kind == "choice" and not raw.get("choices"):
            raise ManifestError(f"{where}: choice arg {raw['name']!r} lists no choices")
        flag = raw["flag"] if "flag" in raw else "--" + raw["name"]
        return cls(name=raw["name"], type=kind, label=raw.get("label", raw["name"]), flag=flag,
                   default=raw.get("default"), required=bool(raw.get("required")),
                   choices=tuple(raw.get("choices", ())))

    def parse(self, raw: Any) -> Any:
        """Form value -> typed value (None = not given)."""
        if self.type == "bool":
            return raw in (True, "true", "on", "1", 1)
        if raw is None or (isinstance(raw, str) and raw.strip() == ""):
            if self.required:
                raise RequestError(f"{self.label} is required")
            return None
        try:
            if self.type == "int":
                return int(str(raw).strip())
            if self.type == "float":
                return float(str(raw).strip())
        except ValueError:
            raise RequestError(f"{self.label} must be a {self.type}") from None
        value = str(raw).strip()
        if self.type == "choice" and value not in self.choices:
            raise RequestError(f"{self.label} must be one of {', '.join(self.choices)}")
        return value

    def argv(self, value: Any) -> list[str]:
        if self.type == "bool":
            return [self.flag] if value and self.flag else []
        if value is None:
            return []
        text = format(value, "g") if isinstance(value, float) else str(value)
        return [self.flag, text] if self.flag else [text]

    def public(self) -> dict:
        return {"name": self.name, "type": self.type, "label": self.label,
                "default": self.default, "required": self.required,
                "choices": list(self.choices)}


@dataclass
class Repo:
    name: str                       # submodule folder
    path: Path
    title: str
    python: Optional[Path] = None
    setup: str = ""
    network_module: Optional[Path] = None
    remote: dict = field(default_factory=dict)
    status: Optional["Script"] = None
    status_skip: dict = field(default_factory=dict)
    scripts: list = field(default_factory=list)
    cameras: list = field(default_factory=list)
    problem: str = ""               # why the repo's scripts can't run, if anything


@dataclass
class Script:
    repo: Repo
    id: str
    title: str
    group: str = "Other"
    description: str = ""
    run: tuple = ()
    remote: Optional[str] = None
    command: str = ""
    tty: bool = False
    args: tuple = ()
    network_args: tuple = ()
    uses: tuple = ()
    moves: tuple = ()
    interactive: bool = False
    long_running: bool = False
    link: str = ""
    more: bool = False       # listed under "More" (diagnostics, developer tools)
    hidden: bool = False     # not listed; started from elsewhere (e.g. a camera)

    @property
    def key(self) -> str:
        return f"{self.repo.name}/{self.id}"

    def problem(self) -> str:
        """Why this script can't run right now ('' = it can)."""
        if self.remote:
            if self.remote not in self.repo.remote:
                return f"no remote settings for {self.remote!r} in {self.repo.name}/{MANIFEST}"
            return ""
        if self.repo.problem:
            return self.repo.problem
        first = self.run[0] if self.run else ""
        if first.endswith(".py") and not (self.repo.path / first).exists():
            return f"{self.repo.name}/{first} isn't in this checkout"
        return ""

    def public(self) -> dict:
        return {"key": self.key, "repo": self.repo.name, "repo_title": self.repo.title,
                "id": self.id, "title": self.title, "group": self.group,
                "description": self.description, "uses": list(self.uses),
                "moves": list(self.moves), "interactive": self.interactive,
                "long_running": self.long_running, "remote": self.remote,
                "more": self.more, "hidden": self.hidden,
                "args": [a.public() for a in self.args], "problem": self.problem()}


@dataclass
class Command:
    argv: list
    cwd: Path
    script: Script
    values: dict
    link: str = ""

    @property
    def text(self) -> str:
        """The command line as shown in the page: paths relative to the umbrella repo."""
        root = str(self.script.repo.path.parent) + "/"
        return shlex.join(str(a) for a in self.argv).replace(root, "")


def _script(repo: Repo, raw: dict, where: str) -> Script:
    for key in ("id", "title"):
        if not raw.get(key):
            raise ManifestError(f"{where}: a script has no {key}")
    where = f"{where} script {raw['id']!r}"
    if bool(raw.get("run")) == bool(raw.get("command")):
        raise ManifestError(f"{where}: needs exactly one of run (local) or command (remote)")
    if raw.get("command") and not raw.get("remote"):
        raise ManifestError(f"{where}: a command needs remote (which robot to SSH into)")
    for key in ("uses", "moves"):
        bad = set(raw.get(key, ())) - set(ROBOTS)
        if bad:
            raise ManifestError(f"{where}: unknown robot(s) in {key}: {sorted(bad)}")
    bad = set(raw.get("network_args", ())) - set(NETWORK_FLAGS)
    if bad:
        raise ManifestError(f"{where}: unknown network_args {sorted(bad)}")
    return Script(repo=repo, id=raw["id"], title=raw["title"], group=raw.get("group", "Other"),
                  description=raw.get("description", ""), run=tuple(raw.get("run", ())),
                  remote=raw.get("remote"), command=raw.get("command", ""),
                  tty=bool(raw.get("tty")),
                  args=tuple(Arg.from_manifest(a, where) for a in raw.get("args", ())),
                  network_args=tuple(raw.get("network_args", ())),
                  uses=tuple(raw.get("uses", ())), moves=tuple(raw.get("moves", ())),
                  interactive=bool(raw.get("interactive")),
                  long_running=bool(raw.get("long_running")), link=raw.get("link", ""),
                  more=bool(raw.get("more")), hidden=bool(raw.get("hidden")))


def submodule_paths(root: Path) -> list[str]:
    """Folders listed in ``.gitmodules``, in file order."""
    gitmodules = root / ".gitmodules"
    if not gitmodules.exists():
        return []
    return re.findall(r"^\s*path\s*=\s*(.+?)\s*$", gitmodules.read_text(), re.MULTILINE)


def load_repo(root: Path, name: str) -> Optional[Repo]:
    path = root / name
    manifest = path / MANIFEST
    if not manifest.exists():
        return None
    where = f"{name}/{MANIFEST}"
    try:
        raw = json.loads(manifest.read_text())
    except ValueError as exc:
        raise ManifestError(f"{where}: not valid JSON ({exc})") from None
    repo = Repo(name=name, path=path, title=raw.get("title", name), setup=raw.get("setup", ""),
                remote=raw.get("remote", {}))
    if raw.get("python"):
        repo.python = path / raw["python"]
        if not repo.python.exists():
            repo.problem = (f"{name} has no {raw['python']}; set it up with: "
                            f"{repo.setup or 'see its README'}")
    if raw.get("network", {}).get("module"):
        repo.network_module = path / raw["network"]["module"]
    repo.scripts = [_script(repo, s, where) for s in raw.get("scripts", ())]
    ids = [s.id for s in repo.scripts]
    if len(ids) != len(set(ids)):
        raise ManifestError(f"{where}: script ids must be unique")
    if raw.get("status"):
        repo.status = _script(repo, {"id": "_status", "title": "Status check",
                                     **raw["status"]}, where)
        repo.status_skip = raw["status"].get("skip", {})
    for cam in raw.get("cameras", ()):
        if cam.get("robot") not in ROBOTS or not cam.get("url"):
            raise ManifestError(f"{where}: a camera needs a robot ({'/'.join(ROBOTS)}) and a url")
        if cam.get("start") and cam["start"] not in ids:
            raise ManifestError(f"{where}: camera start script {cam['start']!r} isn't listed")
        repo.cameras.append(Camera(repo=repo, robot=cam["robot"],
                                   title=cam.get("title", f"{cam['robot'].title()} camera"),
                                   url=cam["url"], start=cam.get("start", ""),
                                   layout=cam.get("layout", ""), note=cam.get("note", ""),
                                   readings=_readings(cam.get("readings"), where)))
    return repo


READING_KEYS = {"label", "path", "unit", "keys", "list", "scale", "digits", "low", "high", "more"}


def _readings(raw, where: str) -> Optional[dict]:
    """A camera's live readings: a JSON URL (template) and which fields to show.

    Each field: ``label``, ``path`` (dots into the JSON), optional ``unit``, ``scale``,
    ``digits``, ``low``/``high`` (shown as a warning past them), ``keys`` (one value per
    key of an object, e.g. x/y/z), ``list`` ([name key, value key] of a list of objects)
    and ``more`` (only under "More").
    """
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw.get("url") or not isinstance(raw.get("fields"), list):
        raise ManifestError(f"{where}: camera readings need a url and a list of fields")
    for f in raw["fields"]:
        if not isinstance(f, dict) or not f.get("label") or not f.get("path"):
            raise ManifestError(f"{where}: every reading needs a label and a path")
        unknown = set(f) - READING_KEYS
        if unknown:
            raise ManifestError(f"{where}: reading {f['label']!r} has unknown keys "
                                f"{sorted(unknown)}")
    return {"url": raw["url"], "fields": raw["fields"]}


@dataclass
class Camera:
    """A live picture a robot serves (MJPEG), and the script that turns it on."""
    repo: Repo
    robot: str
    title: str
    url: str                 # template: network values + the start script's option values
    start: str = ""          # script id in the same repo
    layout: str = ""         # network layout the camera needs ('' = any)
    note: str = ""
    readings: Optional[dict] = None   # {"url": template, "fields": [...]}: live sensor values

    @property
    def start_script(self) -> Optional[Script]:
        return next((s for s in self.repo.scripts if s.id == self.start), None)

    def public(self, net, running_job=None) -> dict:
        script = self.start_script
        values = {a.name: a.default for a in (script.args if script else ()) if a.default is not None}
        if running_job is not None:
            values.update({k: v for k, v in running_job.command.values.items() if v is not None})
        places = dict(net.template_values() if net else {}, **values)
        layout_ok = not self.layout or (net is not None and net.layout == self.layout)
        return {"robot": self.robot, "title": self.title, "url": fill(self.url, places),
                # what the page loads: relayed by the console (see server.Handler._camera)
                "stream": f"/api/cameras/{self.robot}/stream",
                "start": script.key if script else None,
                "start_title": script.title if script else "",
                "start_moves": list(script.moves) if script else [],
                "running_job": running_job.id if running_job is not None else None,
                "layout": self.layout, "layout_ok": layout_ok, "note": self.note,
                # sensor values (relayed like the picture), and how to show them
                "readings": None if not self.readings else {
                    "url": fill(self.readings["url"], places),
                    "api": f"/api/cameras/{self.robot}/readings",
                    "fields": self.readings["fields"]}}


@dataclass
class Catalog:
    root: Path
    repos: list
    problems: list = field(default_factory=list)   # manifests that failed to load

    @classmethod
    def load(cls, root: Path) -> "Catalog":
        root = Path(root).resolve()          # scripts run with cwd = their repo
        repos, problems = [], []
        for name in submodule_paths(root):
            try:
                repo = load_repo(root, name)
            except ManifestError as exc:
                problems.append(str(exc))
                continue
            if repo is not None:
                repos.append(repo)
        # The repo with the status probe (the one that drives both robots) lists first.
        repos.sort(key=lambda r: r.status is None)
        return cls(root=root, repos=repos, problems=problems)

    @property
    def scripts(self) -> dict:
        return {s.key: s for r in self.repos for s in r.scripts}

    @property
    def network_module(self) -> Optional[Path]:
        return next((r.network_module for r in self.repos if r.network_module), None)

    @property
    def status_probe(self) -> Optional[Script]:
        return next((r.status for r in self.repos if r.status), None)

    @property
    def cameras(self) -> list:
        return sorted((c for r in self.repos for c in r.cameras),
                      key=lambda c: ROBOTS.index(c.robot))

    def public(self) -> dict:
        return {"repos": [{"name": r.name, "title": r.title, "problem": r.problem}
                          for r in self.repos],
                "scripts": [s.public() for s in self.scripts.values()],
                "problems": self.problems}


def parse_values(script: Script, raw: dict) -> dict:
    unknown = set(raw) - {a.name for a in script.args}
    if unknown:
        raise RequestError(f"unknown option(s): {', '.join(sorted(unknown))}")
    return {a.name: a.parse(raw.get(a.name, a.default)) for a in script.args}


def build_command(script: Script, raw_values: dict, net, extra: tuple = ()) -> Command:
    """The command line for one run.

    :param net: The console's network choice (``netconfig.Selection``); may be None when
        no repo declares a network module.
    :param extra: Additional argv appended for local scripts (e.g. status skip flags).
    """
    problem = script.problem()
    if problem:
        raise RequestError(problem)
    values = parse_values(script, raw_values)
    arg_argv = [t for a in script.args for t in a.argv(values[a.name])]
    places = dict(net.template_values() if net else {}, **{k: v for k, v in values.items()
                                                           if v is not None})
    if script.remote:
        settings = script.repo.remote[script.remote]
        host = net.host_for(script.remote) if net else None
        if not host:
            raise RequestError(f"no address for the {script.remote}: pick a network layout")
        remote_cmd = fill(script.command, dict(places, **settings))
        if arg_argv:
            remote_cmd += " " + shlex.join(arg_argv)
        # A fixed name for the robot's SSH host key, so trust survives the router handing
        # out a new address (the key is the same machine whatever its IP).
        alias = (["-o", f"HostKeyAlias={settings['host_key_alias']}"]
                 if settings.get("host_key_alias") else [])
        argv = ["ssh", *SSH_OPTIONS, *alias, *(["-tt"] if script.tty else []),
                f"{settings.get('user', 'pi')}@{host}", remote_cmd]
    else:
        argv = [str(script.repo.python) if script.repo.python else "python3", *script.run,
                *arg_argv, *(net.flags(script.network_args) if net else []), *extra]
    link = fill(script.link, places) if script.link else ""
    return Command(argv=argv, cwd=script.repo.path, script=script, values=values, link=link)
