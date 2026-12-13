"""SaveWatcher: settled autosave -> one checkpoint snapshot; restore; pruning."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import cnf_core as core  # noqa: E402


class TestCheckpointWatcher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cnf-checkpoint-test-")
        # Linux data_dir() resolves under XDG/LARP_HOME, not <larp>/data: isolate both.
        self._env_patch = mock.patch.dict(os.environ, {
            "XDG_DATA_HOME": os.path.join(self.tmp, "xdg-data"), "LARP_HOME": ""})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        larp = Path(self.tmp) / "Larp"
        game = Path(self.tmp) / "Game"
        game.mkdir(parents=True)
        (game / "game_scarlett_master.exe").write_text("")
        self.settings = core.normalise({"larp_dir": str(larp), "game_dir": str(game)})
        self.container = Path(core.data_dir(self.settings)) / "7952987A"
        self.saves_root = self.container / "saves"
        (self.container / "storage" / "settings").mkdir(parents=True, exist_ok=True)
        (self.container / "storage" / "settings" / "settings.xml").write_text("<xml/>")
        self._write_version("v11", "save-one")
        self.events = []
        self.fired = threading.Event()

        def callback():
            self.events.append(core.snapshot_save(self.settings, kind="checkpoint"))
            self.fired.set()

        self.watcher = core.SaveWatcher(str(self.saves_root), callback,
                                        poll_interval=0.3, settle_polls=2)
        self.watcher.start()

    def tearDown(self):
        self.watcher.stop()

    def _write_version(self, ver, payload):
        folder = self.saves_root / "0009000000000001" / "guid-1" / "SARC0015~hash" / ver
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "0").write_text(payload)
        time.sleep(0.05)
        (folder / "1").write_text("meta:" + payload)
        (folder / "manifest").write_text("manifest:" + payload)
        return folder

    def test_baseline_then_autosave_then_restore(self):
        time.sleep(1.2)
        self.assertEqual(self.events, [], "baseline must not fire")
        folder12 = self._write_version("v12", "save-two")
        self.assertTrue(self.fired.wait(timeout=15), "watcher never fired for v12")
        time.sleep(1.2)
        self.assertEqual(len(self.events), 1, self.events)
        snap = Path(self.events[0])
        kept = snap / "saves" / "0009000000000001" / "guid-1" / "SARC0015~hash" / "v12" / "0"
        self.assertEqual(kept.read_text(), "save-two")
        listed = [s for s in core.list_snapshots(self.settings) if s["kind"] == "checkpoint"]
        self.assertEqual(len(listed), 1)
        # mutate the live save, restore the checkpoint over it
        (folder12 / "0").write_text("save-two-MUTATED")
        keep = core.restore_snapshot(self.settings, snap.name)
        self.assertEqual((folder12 / "0").read_text(), "save-two")
        self.assertTrue(os.path.basename(keep).startswith("pre-restore-"))

    def test_second_autosave_fires_again_and_stop_works(self):
        self._write_version("v12", "save-two")
        self.assertTrue(self.fired.wait(timeout=15))
        self.fired.clear()
        time.sleep(1.0)
        self.assertEqual(len(self.events), 1)
        self._write_version("v13", "save-three")
        self.assertTrue(self.fired.wait(timeout=15))
        self.assertEqual(len(self.events), 2)
        self.watcher.stop()
        self._write_version("v14", "save-four")
        time.sleep(2.0)
        self.assertEqual(len(self.events), 2, "watcher fired after stop")

    def test_checkpoint_pruning_keeps_newest_20(self):
        for _ in range(25):
            core.snapshot_save(self.settings, kind="checkpoint")
        cps = [s for s in core.list_snapshots(self.settings)
               if s["kind"] == "checkpoint" and not s["archived"]]
        self.assertEqual(len(cps), 20)


if __name__ == "__main__":
    unittest.main()
