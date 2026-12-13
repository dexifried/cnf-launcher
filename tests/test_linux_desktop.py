"""Linux desktop integration: install-linux.sh into a fake HOME, then launch
exactly as the desktop entry would (Launch-CNF.sh, foreign cwd)."""
import json
import re
import stat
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


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux desktop entry test")
class TestLinuxDesktop(unittest.TestCase):
    def test_install_and_launch(self):
        tmp = Path(tempfile.mkdtemp(prefix="cnf-desktop-test-"))
        home = tmp / "home"
        home.mkdir()
        env = dict(__import__("os").environ, HOME=str(home))
        done = subprocess.run(["bash", str(REPO / "install-linux.sh")],
                              cwd="/tmp", env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        apps_file = home / ".local" / "share" / "applications" / "cnf-launcher.desktop"
        desk_file = home / "Desktop" / "cnf-launcher.desktop"
        for path in (apps_file, desk_file):
            self.assertTrue(path.is_file(), path)
            self.assertTrue(stat.S_IMODE(path.stat().st_mode) & 0o100, path)
        content = apps_file.read_text()
        self.assertIn("Name=CNF Launcher", content)
        self.assertIn(f'Exec="{REPO}/Launch-CNF.sh"', content)
        self.assertIn(f"Icon={REPO}/cnf-launcher.png", content)
        self.assertIn("Terminal=false", content)
        self.assertEqual(desk_file.read_text(), content)

        larp = tmp / "Larp"
        game = tmp / "Game"
        (larp / "bin").mkdir(parents=True)
        (larp / "bin" / "larp.exe").write_text("")
        game.mkdir(parents=True)
        (game / "game_scarlett_master.exe").write_text("")
        settings = tmp / "launcher.json"
        settings.write_text(json.dumps(
            {"larp_dir": str(larp), "game_dir": str(game), "discord_client_id": ""}))
        proc = subprocess.Popen(
            ["bash", str(REPO / "Launch-CNF.sh"), "--no-run", "--no-window",
             "--port", "0", "--stay", "--settings", str(settings)],
            cwd="/tmp", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            line = _readline(proc)
            m = re.search(r"127\.0\.0\.1:(\d+)", line or "")
            self.assertTrue(m, f"launcher did not report a port: {line!r}")
            base = f"http://127.0.0.1:{m.group(1)}"
            page = None
            for _ in range(60):
                if proc.poll() is not None:
                    self.fail(f"launcher exited early rc={proc.poll()}")
                try:
                    with urllib.request.urlopen(base + "/", timeout=3) as r:
                        page = r.read().decode("utf-8")
                    break
                except Exception:
                    time.sleep(0.5)
            self.assertTrue(page, "launcher did not come up via Launch-CNF.sh")
            tok = re.search(r'name="cnf-token" content="([^"]+)"', page).group(1)
            req = urllib.request.Request(base + "/api/state", headers={"X-CNF-Token": tok})
            with urllib.request.urlopen(req, timeout=10) as r:
                state = json.loads(r.read().decode("utf-8"))
            self.assertEqual(state["platform"], "linux")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
