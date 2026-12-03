"""Which network layout and robot addresses the console uses.

The layouts and the address rules come from the robots' own code: the submodule whose
manifest declares ``"network": {"module": ...}`` (drone-robot's
``tello_xgo_bridge/network.py``). That module is loaded straight from the file, so the
console and every script agree on addresses with nothing copied here. The choice made
in the page (layout plus optional address overrides) is saved to ``.console/state.json``
in the umbrella repo (git-ignored) and passed to every script as ``--net/--drone/--pi``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from .catalog import NETWORK_FLAGS


@dataclass(frozen=True)
class Selection:
    layout: str
    drone_override: str = ""
    pi_override: str = ""
    drone: str = ""          # resolved by the robots' network module
    pi_url: str = ""

    @property
    def dog_host(self) -> str:
        return urlsplit(self.pi_url).hostname or ""

    def host_for(self, robot: str) -> str:
        return {"dog": self.dog_host, "drone": self.drone}.get(robot, "")

    def flags(self, wanted) -> list:
        """``--net`` always; ``--drone`` / ``--pi`` only when overridden in the page."""
        out = []
        for name in wanted:
            value = {"net": self.layout, "drone": self.drone_override,
                     "pi": self.pi_override}[name]
            if value:
                out += [NETWORK_FLAGS[name], value]
        return out

    def template_values(self) -> dict:
        return {"pi_url": self.pi_url, "dog_host": self.dog_host, "drone": self.drone,
                "layout": self.layout}

    def public(self) -> dict:
        return dict(asdict(self), dog_host=self.dog_host)


def load_module(path: Path):
    name = "robot_console_network"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module          # dataclasses look their module up here
    spec.loader.exec_module(module)
    for name in ("LAYOUTS", "DEFAULT_LAYOUT", "resolve"):
        if not hasattr(module, name):
            raise ImportError(f"{path} has no {name}")
    return module


class NetworkConfig:
    def __init__(self, module_path: Optional[Path], state_path: Path) -> None:
        self.module = load_module(module_path) if module_path else None
        self.state_path = state_path
        self._lock = threading.Lock()
        self._selection: Optional[Selection] = None
        if self.module:
            saved = self._read_state()
            try:
                self._selection = self._resolve(saved.get("layout"), saved.get("drone", ""),
                                                saved.get("pi", ""))
            except ValueError:          # saved layout no longer exists
                self._selection = self._resolve(None, "", "")

    @property
    def available(self) -> bool:
        return self.module is not None

    @property
    def selection(self) -> Optional[Selection]:
        with self._lock:
            return self._selection

    def layouts(self) -> dict:
        if not self.module:
            return {}
        labels = getattr(self.module, "LABELS", {})
        return {name: {"drone": n.drone, "pi_url": n.pi_url, "label": labels.get(name, name)}
                for name, n in self.module.LAYOUTS.items()}

    def _resolve(self, layout, drone, pi) -> Selection:
        layout = layout or self.module.DEFAULT_LAYOUT
        net = self.module.resolve(layout, drone or None, pi or None)   # ValueError if unknown
        return Selection(layout=layout, drone_override=(drone or "").strip(),
                         pi_override=(pi or "").strip(), drone=net.drone, pi_url=net.pi_url)

    def update(self, layout: str, drone: str = "", pi: str = "") -> Selection:
        if not self.module:
            raise ValueError("no submodule declares a network module")
        selection = self._resolve(layout, drone, pi)
        with self._lock:
            self._selection = selection
        self._write_state({"layout": selection.layout, "drone": selection.drone_override,
                           "pi": selection.pi_override})
        return selection

    def public(self) -> dict:
        sel = self.selection
        return {"available": self.available, "layouts": self.layouts(),
                "default": self.module.DEFAULT_LAYOUT if self.module else None,
                "selection": sel.public() if sel else None}

    def _read_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text()).get("network", {})
        except (OSError, ValueError, AttributeError):
            return {}

    def _write_state(self, network: dict) -> None:
        try:
            state = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            state = {}
        state["network"] = network
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state, indent=1) + "\n")
