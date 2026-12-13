"""Server API smoke: state shape, platform, checks, settings round-trip,
preview browse/linux-setup answers. Portable (any OS, no game launch)."""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _readline(proc, timeout=20):
    box = {}

    def rd():
        try:
            box["line"] = proc.stdout.readline()
        except Exception:
            box["line"] = ""

    t = threading.Thread(target=rd, daemon=True)
    t.start()
    t.join(timeout)
    return box.get("line", "")


class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cnf-api-test-")
        larp = Path(cls.tmp) / "Larp"
        game = Path(cls.tmp) / "Game"
        (larp / "bin").mkdir(parents=True)
        (larp / "data").mkdir(parents=True)
        (larp / "bin" / "larp.exe").write_text("")
        game.mkdir(parents=True)
        (game / "game_scarlett_master.exe").write_text("")
        # Linux play path needs linux/run.sh + a Proton + umu-run to produce a command;
        # stub all three (harmless on Windows, where they are ignored).
        (larp / "linux").mkdir(parents=True, exist_ok=True)
        (larp / "linux" / "run.sh").write_text("#!/bin/sh\nexit 0\n")
        cls.stubbin = Path(cls.tmp) / "stubbin"
        cls.stubbin.mkdir()
        umu = cls.stubbin / "umu-run"
        umu.write_text("#!/bin/sh\nexit 0\n")
        try:
            umu.chmod(0o755)
        except OSError:
            pass
        cls.proton = Path(cls.tmp) / "GE-Proton-stub"
        cls.proton.mkdir()
        (cls.proton / "proton").write_text("")
        (larp / "options.ini").write_text("frame_rate = 60\nstream_budget = default\n")
        (larp / "controls.ini").write_text("enabled = 0\n")
        cls.settings = Path(cls.tmp) / "launcher.json"
        cls.settings.write_text(json.dumps(
            {"larp_dir": str(larp), "game_dir": str(game), "discord_client_id": "",
             "proton_dir": str(cls.proton)}))
        env = dict(os.environ)
        env["PATH"] = str(cls.stubbin) + os.pathsep + env.get("PATH", "")
        cls.proc = subprocess.Popen(
            [sys.executable, "-I", "serve.py", "--no-run", "--no-window", "--port", "0",
             "--stay", "--settings", str(cls.settings)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
        line = _readline(cls.proc)
        m = re.search(r"127\.0\.0\.1:(\d+)", line or "")
        if not m:
            cls.proc.kill()
            raise RuntimeError(f"server did not report a port: {line!r}")
        cls.base = f"http://127.0.0.1:{m.group(1)}"
        page = None
        for _ in range(60):
            if cls.proc.poll() is not None:
                raise RuntimeError("server exited early")
            try:
                with urllib.request.urlopen(cls.base + "/", timeout=3) as r:
                    page = r.read().decode("utf-8")
                break
            except Exception:
                time.sleep(0.5)
        if not page:
            raise RuntimeError("server did not come up")
        cls.tok = re.search(r'name="cnf-token" content="([^"]+)"', page).group(1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        if cls.proc.stdout:
            cls.proc.stdout.close()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"X-CNF-Token": self.tok}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_state_shape_and_checks(self):
        state = self.call("/api/state")
        self.assertIn(state["platform"], ("windows", "linux"))
        self.assertTrue(all(c["state"] == "ok" for c in state["checks"]), state["checks"])
        self.assertTrue(state["command"], "expected a preview command")
        self.assertIn("linux", state)
        self.assertTrue(state["launcher_version"])
        self.assertEqual(state["self_update"]["current"], state["launcher_version"])
        self.assertIn(state["self_update"]["status"],
                      ("idle", "checking", "uptodate", "available", "error"))
        if sys.platform.startswith("win"):
            self.assertFalse(state["linux"]["install"])
        else:
            self.assertTrue(state["linux"]["install"])  # stub linux/run.sh present

    def test_language_roundtrip_localizes_checks(self):
        state = self.call("/api/state")
        new_settings = dict(state["settings"])
        new_settings["language"] = "es"
        resp = self.call("/api/settings", new_settings)
        self.assertEqual(resp["state"]["settings"]["language"], "es")
        titles = [c["title"] for c in resp["state"]["checks"]]
        self.assertIn("Carpeta del juego", titles)

    def test_profile_rename_roundtrip(self):
        resp = self.call("/api/profile-create", {"name": "Mia"})
        self.assertEqual(resp["message"], "")
        self.assertIn("mia", [p["id"] for p in resp["state"]["profiles"]])
        resp = self.call("/api/profile-rename", {"id": "mia", "name": "Mia Two"})
        self.assertEqual(resp["message"], "")
        names = {p["id"]: p["name"] for p in resp["state"]["profiles"]}
        self.assertEqual(names["mia"], "Mia Two")
        # duplicate name and empty name are refused with plain sentences
        resp = self.call("/api/profile-rename", {"id": "mia", "name": "Player 1"})
        self.assertIn("already exists", resp["message"])
        resp = self.call("/api/profile-rename", {"id": "mia", "name": "  "})
        self.assertIn("name first", resp["message"])
        # the default profile can be renamed (display name only, id unchanged)
        resp = self.call("/api/profile-rename", {"id": "default", "name": "Dad"})
        self.assertEqual(resp["message"], "")
        names = {p["id"]: p["name"] for p in resp["state"]["profiles"]}
        self.assertEqual(names["default"], "Dad")

    def test_browse_preview(self):
        resp = self.call("/api/browse", {"key": "larp_dir"})
        self.assertIn("Preview", resp["message"])

    def test_linux_setup_gate(self):
        resp = self.call("/api/linux-setup", {})
        if sys.platform.startswith("win"):
            self.assertIn("only for Linux", resp["message"])
        else:
            # fake install has run.sh but no setup.sh: refused (or preview on a fuller fixture)
            self.assertTrue("linux/run.sh" in resp["message"] or "linux/setup.sh" in resp["message"]
                            or "Preview" in resp["message"], resp["message"])


if __name__ == "__main__":
    unittest.main()
