"""Core logic units: settings normalise, checks localization, release
asset picking/selection, fail-closed digests, exit diagnosis, presence text."""
import collections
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
import serve as launcher_mod  # noqa: E402


class TestNormalise(unittest.TestCase):
    def test_discord_id_validation(self):
        good = core.normalise({"discord_client_id": " 123456789012345678 "})
        self.assertEqual(good["discord_client_id"], "123456789012345678")
        self.assertEqual(core.normalise({"discord_client_id": "nope"})["discord_client_id"], "")
        self.assertEqual(core.normalise({"discord_client_id": ""})["discord_client_id"], "")
        # garbage type falls back to the shipped default app id
        self.assertEqual(core.normalise({"discord_client_id": 12345})["discord_client_id"],
                         "1579510903324410060")

    def test_language_validation(self):
        self.assertEqual(core.normalise({"language": "es"})["language"], "es")
        self.assertEqual(core.normalise({"language": "fr"})["language"], "en")
        self.assertEqual(core.normalise({})["language"], "en")

    def test_checkpoint_default_on(self):
        self.assertTrue(core.normalise({})["checkpoint_backups"])
        self.assertFalse(core.normalise({"checkpoint_backups": False})["checkpoint_backups"])

    def test_stream_pair_derivation(self):
        s = core.normalise({"stream_budget": "2500"})
        self.assertFalse(s["stream_auto"])
        self.assertEqual(s["stream_mb"], 2500)
        s = core.normalise({})
        self.assertTrue(s["stream_auto"])


class TestChecks(unittest.TestCase):
    def _fake(self, root):
        larp = Path(root) / "Larp"
        game = Path(root) / "Game"
        (larp / "bin").mkdir(parents=True)
        (larp / "bin" / "larp.exe").write_text("")
        game.mkdir(parents=True)
        (game / "game_scarlett_master.exe").write_text("")
        return str(larp), str(game)

    def test_checks_en_and_es(self):
        with tempfile.TemporaryDirectory() as tmp:
            larp, game = self._fake(tmp)
            en = core.checks(core.normalise({"larp_dir": larp, "game_dir": game}))
            self.assertEqual([c["title"] for c in en],
                             ["Game folder", "CNF (larp)", "Saves and cache"])
            self.assertTrue(all(c["state"] == "ok" for c in en))
            es = core.checks(core.normalise({"larp_dir": larp, "game_dir": game, "language": "es"}))
            self.assertEqual([c["title"] for c in es],
                             ["Carpeta del juego", "CNF (larp)", "Partidas guardadas y caché"])
            self.assertTrue(es[0]["detail"].endswith("encontrado"))

    def test_checks_todo_es(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": tempfile.mkdtemp(), "LARP_HOME": ""}):
            s = core.normalise({"language": "es", "larp_dir": "/nonexistent-larp", "game_dir": ""})
            rows = core.checks(s)
        self.assertEqual(rows[0]["detail"], "Aún sin elegir")
        self.assertTrue(rows[2]["detail"].endswith("(se crea en el primer inicio)"))


def _release(tag, created, assets):
    return {"tag_name": tag, "created_at": created, "assets": assets}


def _asset(name, digest="sha256:" + "a" * 64):
    return {"name": name, "browser_download_url": "https://example.invalid/x.zip",
            "size": 1, "digest": digest}


class TestPicker(unittest.TestCase):
    def setUp(self):
        self._orig_windows = core.WINDOWS
        self.addCleanup(setattr, core, "WINDOWS", self._orig_windows)

    def test_windows_vendor_split(self):
        rel = {"assets": [_asset("larp-v-windows-UPDATE.zip"),
                          _asset("larp-v-windows-amd-UPDATE.zip")]}
        core.WINDOWS = True
        with mock.patch.object(core, "gpu_vendor", lambda: "nvidia"):
            self.assertEqual(core._pick_platform_asset(rel, "update")["name"],
                             "larp-v-windows-UPDATE.zip")
        with mock.patch.object(core, "gpu_vendor", lambda: "amd"):
            self.assertEqual(core._pick_platform_asset(rel, "update")["name"],
                             "larp-v-windows-amd-UPDATE.zip")

    def test_version_key_ordering(self):
        k = core._release_version_key
        newer_rev = k({"tag_name": "v1.2.3-amd.10", "created_at": "2026-01-01T00:00:00Z"})
        older_rev = k({"tag_name": "v1.2.3-amd.2", "created_at": "2026-12-01T00:00:00Z"})
        self.assertGreater(newer_rev, older_rev)
        newer_base = k({"tag_name": "v1.2.4-amd.1", "created_at": "2026-01-01T00:00:00Z"})
        older_base = k({"tag_name": "v1.2.3-amd.9", "created_at": "2026-12-01T00:00:00Z"})
        self.assertGreater(newer_base, older_base)

    def test_amd_scan_picks_highest_version_not_first(self):
        core.WINDOWS = True
        releases = [
            _release("v1.2.3", "2026-12-07T04:27:31Z", [_asset("larp-v1.2.3-windows-UPDATE.zip")]),
            _release("v1.2.3-amd.2", "2026-12-07T09:00:00Z",
                     [_asset("larp-v1.2.3-amd.2-windows-amd-UPDATE.zip")]),
            _release("v1.2.3-amd.10", "2026-12-07T08:00:00Z",
                     [_asset("larp-v1.2.3-amd.10-windows-amd-UPDATE.zip")]),
            _release("v1.2.4-amd.1", "2026-12-07T01:00:00Z",
                     [_asset("larp-v1.2.4-amd.1-windows-amd-UPDATE.zip")]),
        ]
        with mock.patch.object(core, "gpu_vendor", lambda: "amd"), \
                mock.patch.object(core, "_fetch_github", lambda url: releases):
            _rel, asset = core._platform_release("update")
            self.assertIn("v1.2.4-amd.1", asset["name"])

    def test_fail_closed_without_digest(self):
        core.WINDOWS = False
        releases = [_release("v9.9.9-linux.1", "2026-01-01T00:00:00Z",
                             [{"name": "larp-v9.9.9-linux.1-linux-UPDATE.zip",
                               "browser_download_url": "https://example.invalid/x.zip", "size": 1}])]
        with mock.patch.object(core, "_fetch_github", lambda url: releases):
            with self.assertRaises(ValueError):
                core.check_latest()
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                core.download_update({"asset_name": "x.zip", "url": "http://127.0.0.1:1/x.zip",
                                      "size": 1, "sha256": ""}, tmp, lambda line: None)

    def test_gpu_vendor_env_override(self):
        with mock.patch.dict(os.environ, {"CNF_GPU_VENDOR": "amd"}):
            self.assertEqual(core.gpu_vendor(), "amd")
        with mock.patch.dict(os.environ, {"CNF_GPU_VENDOR": "bogus"}):
            self.assertNotEqual(core.gpu_vendor(), "bogus")


class TestDiagnosis(unittest.TestCase):
    def test_known_codes(self):
        self.assertIsNone(core.diagnose_exit(0))
        d = core.diagnose_exit(3765269347)
        self.assertEqual(d["hex"], "0xE06D7363")
        self.assertIn("clear-cache", d["actions"])
        d = core.diagnose_exit(-2005270523)  # signed form of 0x887A0005
        self.assertEqual(d["hex"], "0x887A0005")
        self.assertIn("series-s", d["actions"])
        d = core.diagnose_exit(0xC0000135)
        self.assertIn("vc-redist", d["actions"])

    def test_unknown_code_generic(self):
        d = core.diagnose_exit(4242)
        self.assertEqual(d["hex"], "0x00001092")
        self.assertIn("clear-cache", d["actions"])

    def test_exit_code_note(self):
        self.assertIn("0xE06D7363", core.exit_code_note(3765269347))
        self.assertEqual(core.exit_code_note(0), "0x00000000")


class TestPresenceActivity(unittest.TestCase):
    def test_idle_and_playing(self):
        s = core.normalise({})
        idle = core.discord_activity(s)
        self.assertEqual(idle["details"], "In CNF Launcher")
        playing = core.discord_activity(s, playing=True, started_at=1700000000)
        self.assertEqual(playing["details"], "Playing GTA VI")
        self.assertEqual(playing["timestamps"], {"start": 1700000000})

    def test_spanish_and_truncation(self):
        s = core.normalise({"language": "es",
                            "profiles": [{"id": "default", "name": "x" * 200, "avatar": ""}]})
        act = core.discord_activity(s, playing=True, started_at=1)
        self.assertEqual(act["details"], "Jugando GTA VI")
        self.assertLessEqual(len(act["state"].encode("utf-8")), 128)


class TestSelfUpdate(unittest.TestCase):
    def _release(self, tag="v9.9.9"):
        return {"tag_name": tag, "assets": [
            _asset(f"cnf-launcher-{tag}.zip"),
            _asset(f"cnf-launcher-{tag}-bundled.zip")]}

    def test_asset_picking_by_shape(self):
        rel = self._release()
        self.assertTrue(core._self_update_asset(rel, True, True)["name"].endswith("-bundled.zip"))
        self.assertFalse(core._self_update_asset(rel, False, True)["name"].endswith("-bundled.zip"))
        self.assertFalse(core._self_update_asset(rel, True, False)["name"].endswith("-bundled.zip"))

    def test_check_available_and_current(self):
        with mock.patch.object(core, "_fetch_github", lambda url: self._release("v9.9.9")):
            info = core.check_self_update(bundled=True, windows=True)
            self.assertTrue(info["available"])
            self.assertTrue(info["asset_name"].endswith("-bundled.zip"))
            self.assertTrue(info["page_url"].endswith("/tag/v9.9.9"))
        current_tag = "v" + core.LAUNCHER_VERSION
        with mock.patch.object(core, "_fetch_github", lambda url: self._release(current_tag)):
            info = core.check_self_update(bundled=False, windows=True)
            self.assertFalse(info["available"])

    def test_fail_closed_without_digest(self):
        rel = {"tag_name": "v9.9.9", "assets": [
            {"name": "cnf-launcher-v9.9.9.zip",
             "browser_download_url": "https://example.invalid/x.zip", "size": 1}]}
        with mock.patch.object(core, "_fetch_github", lambda url: rel):
            with self.assertRaises(ValueError):
                core.check_self_update(bundled=False, windows=True)


class TestRenameProfile(unittest.TestCase):
    def setUp(self):
        self.settings = core.add_profile(core.normalise({}), "Mia")

    def test_rename_changes_name_keeps_id(self):
        out = core.rename_profile(self.settings, "mia", "Mia Two")
        by_id = {p["id"]: p["name"] for p in out["profiles"]}
        self.assertEqual(by_id["mia"], "Mia Two")
        # original untouched
        self.assertEqual({p["id"]: p["name"] for p in self.settings["profiles"]}["mia"], "Mia")

    def test_rename_default_allowed(self):
        out = core.rename_profile(self.settings, "default", "Dad")
        self.assertEqual(out["profiles"][0]["name"], "Dad")
        self.assertEqual(out["profiles"][0]["id"], "default")

    def test_rejects_empty_long_duplicate_unknown(self):
        with self.assertRaises(ValueError):
            core.rename_profile(self.settings, "mia", "  ")
        with self.assertRaises(ValueError):
            core.rename_profile(self.settings, "mia", "x" * 41)
        with self.assertRaises(ValueError):
            core.rename_profile(self.settings, "mia", "Player 1")
        with self.assertRaises(ValueError):
            core.rename_profile(self.settings, "ghost", "New Name")


class TestProfileIdValidation(unittest.TestCase):
    def test_traversal_ids_dropped_legit_kept(self):
        s = core.normalise({"profiles": [
            {"id": "../../victim", "name": "Evil", "avatar": ""},
            {"id": "mia-saves", "name": "Mia", "avatar": ""},
            {"id": "Bad Slug", "name": "Bad", "avatar": ""}]})
        ids = [p["id"] for p in s["profiles"]]
        self.assertEqual(ids, ["default", "mia-saves"])


class TestDeleteProfileGuard(unittest.TestCase):
    def _launcher(self, tmp, settings):
        launcher = object.__new__(launcher_mod.Launcher)
        launcher.settings_path = os.path.join(tmp, "launcher.json")
        launcher.lock = threading.RLock()
        launcher.process = None
        launcher.kind = ""
        launcher.job_state = "Ready"
        launcher.log = collections.deque(["ready"], maxlen=2000)
        launcher.listeners = []
        launcher.last_seen = time.monotonic()
        launcher.settings = lambda: settings  # bypass normalise: crafted ids reach the guard
        return launcher

    def test_traversal_id_refused_and_victim_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            larp = Path(tmp) / "Larp"
            victim = Path(tmp) / "victim"
            victim.mkdir(parents=True)
            (victim / "keep.txt").write_text("do not delete")
            settings = core.normalise({"larp_dir": str(larp), "game_dir": tmp})
            settings["profiles"] = settings["profiles"] + [
                {"id": "../../victim", "name": "Evil", "avatar": ""}]
            launcher = self._launcher(tmp, settings)
            msg = launcher.delete_profile("../../victim")
            self.assertTrue(msg.startswith("Refusing"), msg)
            self.assertTrue((victim / "keep.txt").exists())

    def test_legit_delete_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            larp = Path(tmp) / "Larp"
            folder = larp / "profiles" / "mia" / "data"
            folder.mkdir(parents=True)
            (folder / "save.txt").write_text("mia save")
            settings = core.normalise({"larp_dir": str(larp), "game_dir": tmp})
            settings["profiles"] = settings["profiles"] + [
                {"id": "mia", "name": "Mia", "avatar": ""}]
            launcher = self._launcher(tmp, settings)
            msg = launcher.delete_profile("mia")
            self.assertEqual(msg, "")
            self.assertFalse((larp / "profiles" / "mia").exists())


class TestPictureEnv(unittest.TestCase):
    def test_defaults_set_nothing(self):
        self.assertEqual(core.picture_env(core.normalise({})), {})

    def test_full_picture_env(self):
        s = core.normalise({"upscaler": "fsr", "upscaler_scale": "quality",
                            "frame_generation": "4x", "mfg_unlocker": True})
        self.assertEqual(core.picture_env(s), {
            "LARP_UPSCALER": "fsr", "LARP_UPSCALER_SCALE": "quality",
            "LARP_FRAME_GENERATION": "4x", "LARP_MFG_UNLOCKER": "1"})

    def test_bogus_values_fall_back(self):
        s = core.normalise({"upscaler": "metal", "frame_generation": "9x"})
        self.assertEqual(s["upscaler"], "")
        self.assertEqual(s["frame_generation"], "off")
        self.assertEqual(core.picture_env(s), {})

    def test_windows_play_command_includes_picture_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            larp = Path(tmp) / "Larp"
            game = Path(tmp) / "Game"
            (larp / "bin").mkdir(parents=True)
            (larp / "bin" / "larp.exe").write_text("")
            game.mkdir(parents=True)
            (game / "game_scarlett_master.exe").write_text("")
            s = core.normalise({"larp_dir": str(larp), "game_dir": str(game),
                                "upscaler": "dlss", "frame_generation": "2x"})
            with mock.patch.object(core, "WINDOWS", True):
                _argv, env, _cwd = core.play_command(s)
            self.assertEqual(env["LARP_UPSCALER"], "dlss")
            self.assertEqual(env["LARP_FRAME_GENERATION"], "2x")
            self.assertNotIn("LARP_UPSCALER_SCALE", env)
            self.assertNotIn("LARP_MFG_UNLOCKER", env)


class TestOptimizePlan(unittest.TestCase):
    def test_top_tier_nvidia(self):
        p = core.optimize_plan(16384, "nvidia")
        self.assertEqual((p["upscaler"], p["upscaler_scale"], p["frame_generation"], p["mfg_unlocker"]),
                         ("dlss", "quality", "4x", True))
        self.assertEqual(p["profile"], "x")

    def test_amd_tiers_use_fsr(self):
        p = core.optimize_plan(12000, "amd")
        self.assertEqual((p["upscaler"], p["upscaler_scale"], p["frame_generation"], p["mfg_unlocker"]),
                         ("fsr", "quality", "2x", False))
        p = core.optimize_plan(8192, "amd")
        self.assertEqual((p["upscaler"], p["upscaler_scale"], p["frame_generation"]),
                         ("fsr", "quality", "2x"))

    def test_small_and_intel_leave_picture_auto(self):
        p = core.optimize_plan(4096, "nvidia")
        self.assertEqual((p["upscaler"], p["frame_generation"]), ("", "off"))
        p = core.optimize_plan(16384, "intel")
        self.assertEqual((p["upscaler"], p["mfg_unlocker"]), ("", False))


class TestGpuInfoShape(unittest.TestCase):
    def test_focus_launcher_window_returns_bool(self):
        result = launcher_mod._focus_launcher_window()
        self.assertIsInstance(result, bool)

    def test_missing_dir_does_not_crash(self):
        info = core.gpu_info("/nonexistent-larp-dir-xyz")
        self.assertIn("vendor", info)
        self.assertIn("detected", info)


if __name__ == "__main__":
    unittest.main()
