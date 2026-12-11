"""Console tests against a throwaway umbrella repo with one fake submodule. No robots.

    python3 -m unittest discover -s console/tests -t .
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from console.camera import boundary_of, mjpeg_frames, part
from console.catalog import Catalog, ManifestError, RequestError, build_command, load_repo
from console.jobs import Busy, JobManager, RobotLocks
from console.netconfig import NetworkConfig
from console.server import Console, make_server
from console.status import StatusMonitor, parse_report

UMBRELLA = Path(__file__).resolve().parents[2]
REAL_NETWORK = UMBRELLA / "drone-robot" / "tello_xgo_bridge" / "network.py"

SCRIPTS = {
    "echo.py": """
        import sys
        print("args", sys.argv[1:], flush=True)
        answer = input("Type yes: ")
        print("got", answer)
    """,
    "lander.py": """
        import time
        print("flying", flush=True)
        try:
            time.sleep(30)
        except KeyboardInterrupt:
            print("Ctrl+C: landing now", flush=True)
            raise SystemExit(130)
    """,
    "probe.py": """
        import json, sys
        args = sys.argv[1:]
        robots = {"laptop": {}, "dog": {}, "drone": {}}
        for r in ("dog", "drone"):
            if "--no-" + r not in args:
                robots[r] = {"checked": True, "reachable": True, "battery": 77}
        print("noise before the report")
        print(json.dumps({"ok": True, "robots": robots, "checks": [], "argv": args}))
    """,
}


def manifest(python: str) -> dict:
    return {
        "title": "Fake robot",
        "python": python,
        "network": {"module": str(REAL_NETWORK)},
        "status": {"run": ["probe.py"], "network_args": ["net", "drone", "pi"],
                   "uses": ["dog", "drone"], "skip": {"dog": "--no-dog", "drone": "--no-drone"}},
        "remote": {"dog": {"user": "pi", "root": "~/checkout", "host_key_alias": "xgo-dog"}},
        "cameras": [{"robot": "drone", "url": "http://127.0.0.1:{port}/stream", "start": "fly",
                     "layout": "direct"},
                    {"robot": "dog", "url": "{pi_url}/stream",
                     "readings": {"url": "{pi_url}/stats", "fields": [
                         {"label": "Battery", "path": "battery_percent", "unit": "%", "low": 20},
                         {"label": "Tilt", "path": "imu.rotation", "keys": ["roll", "pitch"]}]}}],
        "scripts": [
            {"id": "echo", "title": "Echo", "group": "Checks", "run": ["echo.py"],
             "network_args": ["net", "drone"], "uses": ["drone"],
             "args": [{"name": "rounds", "type": "int", "default": 2, "label": "Rounds"},
                      {"name": "led", "type": "bool", "label": "LED"},
                      {"name": "map", "flag": None, "type": "str", "default": "map.json",
                       "required": True, "label": "Map"},
                      {"name": "room", "type": "choice", "choices": ["box", "room"],
                       "label": "Room"}]},
            {"id": "fly", "title": "Fly", "run": ["lander.py"], "uses": ["drone"],
             "moves": ["drone"], "link": "http://127.0.0.1:{port}/",
             "args": [{"name": "port", "type": "int", "default": 8080, "label": "Port"}]},
            {"id": "gone", "title": "Gone", "run": ["missing.py"]},
            {"id": "health", "title": "Pi health", "remote": "dog",
             "command": "cd {root} && echo hi; echo '{not a placeholder}'",
             "args": [{"name": "name", "type": "str", "label": "Name"}]},
        ],
    }


class Umbrella:
    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="console-test-"))
        (self.root / ".gitmodules").write_text(
            '[submodule "fake"]\n\tpath = fake\n\turl = x\n'
            '[submodule "empty"]\n\tpath = empty\n\turl = y\n')
        repo = self.root / "fake"
        repo.mkdir()
        (self.root / "empty").mkdir()          # a submodule without a manifest
        for name, body in SCRIPTS.items():
            (repo / name).write_text(textwrap.dedent(body))
        (repo / "robot-console.json").write_text(json.dumps(manifest(sys.executable)))
        self.catalog = Catalog.load(self.root)
        self.net = NetworkConfig(self.catalog.network_module, self.root / ".console" / "state.json")

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def wait_for(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.u = Umbrella()
        self.scripts = self.u.catalog.scripts

    def tearDown(self):
        self.u.close()

    def test_discovers_manifests_from_gitmodules(self):
        self.assertEqual([r.name for r in self.u.catalog.repos], ["fake"])
        self.assertEqual(set(self.scripts), {"fake/echo", "fake/fly", "fake/gone", "fake/health"})
        self.assertEqual(self.u.catalog.problems, [])

    def test_missing_script_is_unavailable_not_fatal(self):
        self.assertIn("missing.py", self.scripts["fake/gone"].problem())
        with self.assertRaises(RequestError):
            build_command(self.scripts["fake/gone"], {}, self.u.net.selection)

    def test_command_line_from_values_and_network(self):
        cmd = build_command(self.scripts["fake/echo"], {"rounds": "3", "led": True},
                            self.u.net.selection)
        self.assertEqual(cmd.argv[1:], ["echo.py", "--rounds", "3", "--led", "map.json",
                                        "--net", "router"])
        self.u.net.update("direct", drone="192.168.10.7")
        cmd = build_command(self.scripts["fake/echo"], {"led": False, "room": "box"},
                            self.u.net.selection)
        self.assertEqual(cmd.argv[-6:], ["--room", "box", "--net", "direct", "--drone",
                                         "192.168.10.7"])
        self.assertNotIn(str(self.u.root), cmd.text)     # shown relative to the umbrella

    def test_bad_values_are_refused(self):
        echo = self.scripts["fake/echo"]
        for values in ({"rounds": "many"}, {"room": "kitchen"}, {"map": ""}, {"oops": 1}):
            with self.assertRaises(RequestError, msg=values):
                build_command(echo, values, self.u.net.selection)

    def test_remote_command_uses_the_layout_host_and_quotes_args(self):
        cmd = build_command(self.scripts["fake/health"], {"name": "a b; rm -rf /"},
                            self.u.net.selection)
        self.assertEqual(cmd.argv[:8], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                                        "-o", "HostKeyAlias=xgo-dog", "pi@192.168.8.228"])
        self.assertEqual(cmd.argv[8], "cd ~/checkout && echo hi; echo '{not a placeholder}' "
                                      "--name 'a b; rm -rf /'")

    def test_link_is_filled_from_values(self):
        cmd = build_command(self.scripts["fake/fly"], {"port": "9001"}, self.u.net.selection)
        self.assertEqual(cmd.link, "http://127.0.0.1:9001/")

    def test_cameras_from_manifests(self):
        drone, dog = None, None
        for cam in self.u.catalog.cameras:
            info = cam.public(self.u.net.selection)
            if cam.robot == "drone":
                drone = info
            else:
                dog = info
        self.assertEqual([c.robot for c in self.u.catalog.cameras], ["dog", "drone"])
        self.assertEqual(dog["url"], "http://192.168.8.228:8080/stream")
        self.assertEqual(drone["url"], "http://127.0.0.1:8080/stream")   # start script default
        self.assertEqual((drone["start"], drone["start_moves"]), ("fake/fly", ["drone"]))
        self.assertFalse(drone["layout_ok"])                             # needs "direct"
        self.u.net.update("direct")
        self.assertTrue(self.u.catalog.cameras[1].public(self.u.net.selection)["layout_ok"])

    def test_manifest_mistakes_are_reported(self):
        bad = manifest(sys.executable)
        bad["scripts"][0]["uses"] = ["cat"]
        (self.u.root / "fake" / "robot-console.json").write_text(json.dumps(bad))
        with self.assertRaises(ManifestError):
            load_repo(self.u.root, "fake")
        self.assertEqual(len(Catalog.load(self.u.root).problems), 1)


class NetworkTest(unittest.TestCase):
    def setUp(self):
        self.u = Umbrella()

    def tearDown(self):
        self.u.close()

    def test_layouts_come_from_the_robots_network_module(self):
        layouts = self.u.net.layouts()
        self.assertEqual(layouts["router"]["drone"], "192.168.8.189")
        self.assertEqual(self.u.net.selection.layout, "router")

    def test_choice_is_saved_and_reloaded(self):
        self.u.net.update("router", pi="192.168.8.240")
        again = NetworkConfig(self.u.catalog.network_module, self.u.net.state_path)
        self.assertEqual(again.selection.pi_url, "http://192.168.8.240:8080")
        self.assertEqual(again.selection.flags(["net", "drone", "pi"]),
                         ["--net", "router", "--pi", "192.168.8.240"])

    def test_unknown_layout_is_refused(self):
        with self.assertRaises(ValueError):
            self.u.net.update("school")


class JobsTest(unittest.TestCase):
    def setUp(self):
        self.u = Umbrella()
        self.jobs = JobManager(RobotLocks(), log_dir=self.u.root / 'logs', lock_wait=0.2)
        self.scripts = self.u.catalog.scripts

    def tearDown(self):
        self.jobs.stop_all()
        self.u.close()

    def text(self, job):
        return job.read(0)[0]

    def test_output_and_input(self):
        job = self.jobs.start(build_command(self.scripts["fake/echo"], {}, self.u.net.selection))
        self.assertTrue(wait_for(lambda: "Type yes: " in self.text(job)))   # prompt, no newline
        job.send("yes")
        self.assertTrue(wait_for(lambda: not job.running))
        self.assertIn("got yes", self.text(job))
        self.assertEqual(job.returncode, 0)
        _, offset = job.read(0)
        self.assertEqual(job.read(offset)[0], "")

    def test_stop_sends_ctrl_c_first(self):
        job = self.jobs.start(build_command(self.scripts["fake/fly"], {}, self.u.net.selection))
        self.assertTrue(wait_for(lambda: "flying" in self.text(job)))
        self.assertEqual(job.stop(), "ctrl-c")
        self.assertTrue(wait_for(lambda: not job.running))
        self.assertIn("landing now", self.text(job))
        self.assertEqual(job.returncode, 130)

    def test_every_run_is_logged(self):
        job = self.jobs.start(build_command(self.scripts["fake/echo"], {}, self.u.net.selection))
        self.assertTrue(wait_for(lambda: "Type yes" in self.text(job)))
        job.send("yes")
        self.assertTrue(wait_for(lambda: not job.running))
        (log,) = self.jobs.logs()
        self.assertEqual((log["title"], log["returncode"]), ("Echo", 0))
        text = self.jobs.read_log(log["name"])
        self.assertIn("got yes", text)
        self.assertIn("[exited with code 0]", text)
        with self.assertRaises(FileNotFoundError):
            self.jobs.read_log("../state.json")

    def test_shutdown_waits_for_cleanup_after_ctrl_c(self):
        job = self.jobs.start(build_command(self.scripts["fake/fly"], {}, self.u.net.selection))
        self.assertTrue(wait_for(lambda: "flying" in self.text(job)))
        self.jobs.stop_all()
        self.assertEqual(self.jobs.wait_all(10, say=lambda *_: None), [])
        self.assertIn("landing now", self.text(job))       # its last print still got through
        self.assertEqual(job.returncode, 130)

    def test_closing_the_window_shuts_down_like_ctrl_c(self):
        # SIGHUP (Terminal window closed) used to end the console at once, so the
        # Ctrl+C to running scripts never happened and a drone camera was left behind.
        import signal
        import socket
        import subprocess
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, "-m", "console", "--root", str(self.u.root), "--port", str(port),
             "--no-browser", "--no-auto"],
            cwd=str(Path(__file__).resolve().parents[2]), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, env=dict(os.environ, PYTHONUNBUFFERED="1"))
        try:
            ready = threading.Event()
            lines: list = []

            def read():
                for line in proc.stdout:
                    lines.append(line)
                    if line.startswith("Ctrl+C here"):
                        ready.set()

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            self.assertTrue(ready.wait(15), "".join(lines))
            proc.send_signal(signal.SIGHUP)
            proc.wait(timeout=15)
            reader.join(5)
            proc.stdout.close()
            out = "".join(lines)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("Stopping", out)

    def test_one_program_per_robot(self):
        fly = build_command(self.scripts["fake/fly"], {}, self.u.net.selection)
        first = self.jobs.start(fly)
        self.assertTrue(wait_for(lambda: "flying" in self.text(first)))
        with self.assertRaises(Busy):
            self.jobs.start(build_command(self.scripts["fake/echo"], {}, self.u.net.selection))
        first.stop()
        self.assertTrue(wait_for(lambda: not first.running))
        self.assertEqual(self.jobs.locks.owners(), {})       # released on exit


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.u = Umbrella()
        self.locks = RobotLocks()
        self.status = StatusMonitor(self.u.catalog, self.u.net, self.locks, auto=False)

    def tearDown(self):
        self.u.close()

    def test_probe_report_is_parsed(self):
        latest = self.status.check()
        self.assertEqual(latest["state"], "ok")
        self.assertEqual(latest["report"]["robots"]["drone"]["battery"], 77)
        self.assertEqual(latest["report"]["argv"], ["--net", "router"])
        self.assertEqual(self.locks.owners(), {})

    def test_busy_robot_is_skipped(self):
        self.locks.try_acquire(["drone"], "job:1")
        latest = self.status.check()
        self.assertEqual(latest["skipped"], ["drone"])
        self.assertIn("--no-drone", latest["report"]["argv"])
        self.assertEqual(self.locks.owners(), {"drone": "job:1"})

    def test_parse_report_takes_the_last_json_line(self):
        self.assertEqual(parse_report('hi\n{"ok": true}\n'), {"ok": True})
        self.assertIsNone(parse_report("no json here"))


class CameraTest(unittest.TestCase):
    def test_reads_frames_with_and_without_length(self):
        import io
        with_length = (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 4\r\n\r\nAAAA\r\n"
                       b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: 2\r\n\r\nBB\r\n")
        self.assertEqual(list(mjpeg_frames(io.BytesIO(with_length), b"frame")), [b"AAAA", b"BB"])
        without = b"--x\r\nContent-Type: image/jpeg\r\n\r\nCC\r\n--x\r\nContent-Type: image/jpeg\r\n\r\nDD\r\n--x\r\n"
        self.assertEqual(list(mjpeg_frames(io.BytesIO(without), b"x")), [b"CC", b"DD"])
        self.assertEqual(boundary_of('multipart/x-mixed-replace; boundary="abc"'), b"abc")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.u = Umbrella()
        locks = RobotLocks()
        status = StatusMonitor(self.u.catalog, self.u.net, locks, auto=False)
        self.console = Console(self.u.catalog, self.u.net, JobManager(locks, log_dir=self.u.root / 'logs', lock_wait=0.2), status)
        self.server = make_server(self.console, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.console.jobs.stop_all()
        self.server.shutdown()
        self.server.server_close()
        self.u.close()

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        hdrs.update(headers or {})
        conn.request(method, path, json.dumps(body) if body is not None else None, hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        try:
            return resp.status, json.loads(data)
        except ValueError:
            return resp.status, data

    def test_catalog_and_page(self):
        status, data = self.call("GET", "/api/catalog")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["scripts"]), 4)
        status, page = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Robot console", page)
        self.assertEqual(self.call("GET", "/../console/server.py")[0], 404)

    def test_moving_needs_confirmation(self):
        status, data = self.call("POST", "/api/jobs", {"script": "fake/fly", "values": {}})
        self.assertEqual(status, 400)
        self.assertIn("confirm", data["error"])
        status, data = self.call("POST", "/api/jobs",
                                 {"script": "fake/fly", "values": {}, "confirm_moves": True})
        self.assertEqual(status, 200)
        job_id = data["job"]["id"]
        self.assertEqual(self.call("POST", f"/api/jobs/{job_id}/stop")[1]["step"], "ctrl-c")

    def test_run_answer_and_read_output(self):
        _, data = self.call("POST", "/api/jobs", {"script": "fake/echo", "values": {}})
        job_id = data["job"]["id"]
        self.assertTrue(wait_for(lambda: "Type yes" in self.call(
            "GET", f"/api/jobs/{job_id}?offset=0")[1]["text"]))
        self.assertEqual(self.call("POST", f"/api/jobs/{job_id}/input", {"text": "yes"})[0], 200)
        self.assertTrue(wait_for(lambda: "got yes" in self.call(
            "GET", f"/api/jobs/{job_id}?offset=0")[1]["text"]))

    def test_logs_cameras_and_stop_all(self):
        _, data = self.call("POST", "/api/jobs",
                            {"script": "fake/fly", "values": {}, "confirm_moves": True})
        self.assertEqual(len(self.call("GET", "/api/state")[1]["cameras"]), 2)
        job_id = data["job"]["id"]
        self.assertTrue(wait_for(lambda: "flying" in self.call(
            "GET", f"/api/jobs/{job_id}")[1]["text"]))
        self.assertEqual(self.call("POST", "/api/stop-all")[1]["stopped"], 1)
        self.assertTrue(wait_for(lambda: not self.call(
            "GET", f"/api/jobs/{job_id}")[1]["job"]["running"]))
        logs = self.call("GET", "/api/logs")[1]["logs"]
        self.assertEqual(logs[0]["returncode"], 130)
        status, body = self.call("GET", f"/api/logs/{logs[0]['name']}")
        self.assertEqual(status, 200)
        self.assertIn("landing now", body["text"])

    def test_camera_is_relayed(self):
        frames = b"--frame\r\nContent-Type: image/jpeg\r\n\r\nJPEG1\r\n--frame\r\n"

        class Camera(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                self.wfile.write(frames)

        cam = ThreadingHTTPServer(("127.0.0.1", 0), Camera)
        threading.Thread(target=cam.serve_forever, daemon=True).start()
        try:
            self.u.net.update("router", pi=f"127.0.0.1:{cam.server_address[1]}")
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", "/api/cameras/dog/stream", headers={"Host": f"127.0.0.1:{self.port}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("multipart/x-mixed-replace", resp.getheader("Content-Type"))
            self.assertEqual(resp.read(), part(b"JPEG1"))   # re-sent as the newest frame
            conn.close()
        finally:
            cam.shutdown()
            cam.server_close()
        self.assertEqual(self.call("GET", "/api/cameras/cat/stream")[0], 404)
        self.assertEqual(self.call("GET", "/api/cameras/dog/stream")[0], 502)   # camera gone

    def test_readings_are_relayed(self):
        class Robot(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps({"ok": True, "battery_percent": 64,
                                   "imu": {"rotation": {"roll": 1.5, "pitch": -2}}}).encode()
                self.send_response(200 if self.path == "/stats" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        robot = ThreadingHTTPServer(("127.0.0.1", 0), Robot)
        threading.Thread(target=robot.serve_forever, daemon=True).start()
        try:
            self.u.net.update("router", pi=f"127.0.0.1:{robot.server_address[1]}")
            dog = next(c for c in self.call("GET", "/api/state")[1]["cameras"] if c["robot"] == "dog")
            self.assertEqual(dog["readings"]["api"], "/api/cameras/dog/readings")
            self.assertEqual(dog["readings"]["fields"][0]["label"], "Battery")
            status, data = self.call("GET", "/api/cameras/dog/readings")
            self.assertEqual(status, 200)
            self.assertEqual((data["battery_percent"], data["imu"]["rotation"]["pitch"]), (64, -2))
        finally:
            robot.shutdown()
            robot.server_close()
        self.assertEqual(self.call("GET", "/api/cameras/dog/readings")[0], 502)     # robot gone
        self.assertEqual(self.call("GET", "/api/cameras/drone/readings")[0], 404)   # none declared

    def test_bad_readings_are_refused(self):
        bad = manifest(sys.executable)
        bad["cameras"][1]["readings"]["fields"].append({"label": "Odd", "path": "x", "colour": "red"})
        (self.u.root / "fake" / "robot-console.json").write_text(json.dumps(bad))
        catalog = Catalog.load(self.u.root)
        self.assertTrue(any("unknown keys" in p for p in catalog.problems), catalog.problems)

    def test_other_sites_cannot_drive_it(self):
        self.assertEqual(self.call("GET", "/api/state", headers={"Host": "evil.example"})[0], 403)
        status, _ = self.call("POST", "/api/jobs", {"script": "fake/echo", "values": {}},
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_preview_and_network(self):
        status, data = self.call("POST", "/api/preview", {"script": "fake/echo", "values": {}})
        self.assertEqual(status, 200)
        self.assertIn("--net router", data["command"])
        status, data = self.call("POST", "/api/network", {"layout": "direct"})
        self.assertEqual(data["selection"]["drone"], "192.168.10.1")
        self.assertEqual(self.call("POST", "/api/network", {"layout": "nope"})[0], 400)


if __name__ == "__main__":
    unittest.main()
