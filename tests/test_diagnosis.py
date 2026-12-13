"""Diagnosis E2E (Windows): fake larp.exe exits 0xE06D7363, launcher must
surface a diagnosis in state and clear-cache must work."""
import ctypes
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
sys.path.insert(0, str(REPO))
import cnf_core as core  # noqa: E402

CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"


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


@unittest.skipUnless(sys.platform.startswith("win") and os.path.isfile(CSC),
                     "Windows + framework csc.exe required")
class TestDiagnosis(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cnf-diag-test-")
        cls.larp = Path(cls.tmp) / "Larp"
        game = Path(cls.tmp) / "Game"
        (cls.larp / "bin").mkdir(parents=True)
        (cls.larp / "cache" / "shaders").mkdir(parents=True)
        (cls.larp / "cache" / "shaders" / "blob.bin").write_text("stale shader cache")
        game.mkdir(parents=True)
        (game / "game_scarlett_master.exe").write_text("")
        fake_cs = Path(cls.tmp) / "FakeLarp.cs"
        fake_cs.write_text(
            "using System;\nclass P { static int Main() { Console.WriteLine(\"fake game starting\"); "
            "return unchecked((int)0xE06D7363); } }\n")
        subprocess.run([CSC, "/target:exe", f"/out:{cls.larp / 'bin' / 'larp.exe'}", str(fake_cs)],
                       check=True, capture_output=True, text=True)
        cls.settings = Path(cls.tmp) / "launcher.json"
        cls.settings.write_text(json.dumps(
            {"larp_dir": str(cls.larp), "game_dir": str(game), "discord_client_id": ""}))
        cls.proc = subprocess.Popen(
            [sys.executable, "-I", "serve.py", "--no-window", "--port", "0",
             "--stay", "--settings", str(cls.settings)],
            cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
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
        subprocess.run(["taskkill.exe", "/PID", str(cls.proc.pid), "/T", "/F"], capture_output=True)
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"X-CNF-Token": self.tok}
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8"))

    def test_unit_mappings(self):
        self.assertIsNone(core.diagnose_exit(0))
        self.assertEqual(core.diagnose_exit(3765269347)["hex"], "0xE06D7363")
        self.assertIn("vc-redist", core.diagnose_exit(0xC0000135)["actions"])
        self.assertIn("0xE06D7363", core.exit_code_note(3765269347))

    def test_crash_surfaces_diagnosis_and_clear_cache(self):
        resp = self.call("/api/play", {})
        self.assertEqual(resp["message"], "")
        diag = None
        deadline = time.time() + 25
        while time.time() < deadline:
            state = self.call("/api/state")
            if not state["job"]["running"] and state["job"].get("diagnosis"):
                diag = state["job"]["diagnosis"]
                break
            time.sleep(0.5)
        self.assertTrue(diag, "no diagnosis in state after crash")
        self.assertEqual(diag["hex"], "0xE06D7363")
        self.assertIn("clear-cache", diag["actions"])
        self.assertIn("driver", diag["actions"])
        self.assertTrue(diag.get("driver_url"), diag)
        self.assertTrue(any("0xE06D7363" in line for line in state["log"]), state["log"][-5:])

        resp = self.call("/api/clear-cache", {})
        self.assertIn("deleted", resp["message"].lower())
        self.assertFalse((self.larp / "cache" / "shaders" / "blob.bin").exists())
        resp2 = self.call("/api/clear-cache", {})
        self.assertIn("no shader cache", resp2["message"].lower())


if __name__ == "__main__":
    unittest.main()
