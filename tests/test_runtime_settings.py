from pathlib import Path
from unittest import mock
import unittest
import cnf_core as core
import serve
import test_vodka

class SharedSettingsTests(unittest.TestCase):
    setUp=test_vodka.VodkaTests.setUp
    configure=test_vodka.VodkaTests.configure
    def runtime_bytes(self):
        return {str(p):p.read_bytes() for p in self.cnf.iterdir() if p.is_file()}
    def test_shared_preferences_do_not_touch_cnf(self):
        self.configure()
        before=self.runtime_bytes()
        core.save_shared_settings(self.cfg,{"auto_backup":False,"discord_enabled":False},self.conf)
        self.assertEqual(before,self.runtime_bytes())
        self.assertFalse(core.load_settings(self.conf)["auto_backup"])
        self.assertEqual(core.vodka_config(self.conf)["fps"],"40")
    def test_shared_endpoint_rejects_runtime_keys(self):
        before=Path(self.conf).read_bytes()
        with self.assertRaises(ValueError):
            core.save_shared_settings(self.cfg,{"frame_rate":"30"},self.conf)
        self.assertEqual(before,Path(self.conf).read_bytes())
    def test_shared_game_folder_separate_from_vodka(self):
        self.configure()
        (self.vodka/core.EXPECTED_EXE).touch()
        with self.assertRaises(ValueError):
            core.save_shared_settings(self.cfg,{"game_dir":str(self.vodka)},self.conf)
        new=self.root/"OtherGame"
        new.mkdir()
        (new/core.EXPECTED_EXE).touch()
        before=self.runtime_bytes()
        core.save_shared_settings(self.cfg,{"game_dir":str(new)},self.conf)
        self.assertEqual(before,self.runtime_bytes())
        self.assertEqual(core.load_settings(self.conf)["game_dir"],str(new))
    def test_state_reports_vodka_command_and_saves(self):
        self.configure()
        app=serve.Launcher(settings_path=self.conf,can_run=False)
        state=app.vodka_state(self.cfg)
        self.assertTrue(state["ready"])
        self.assertEqual(Path(state["command"][0]),self.vodka/"vodka.exe")
        self.assertIsNone(state["current_save"])
        self.assertNotIn(str(self.cnf),state["data"])
    def test_shared_profile_creation_does_not_create_cnf_data(self):
        self.configure()
        app=serve.Launcher(settings_path=self.conf,can_run=False)
        before=self.runtime_bytes()
        self.assertEqual(app.create_profile("Vodka profile","vodka"),"")
        current=app.settings()
        self.assertFalse(Path(core.data_dir(current)).exists())
        self.assertTrue(Path(core.data_dir(core.vodka_data_settings(current,self.conf))).exists())
        self.assertEqual(before,self.runtime_bytes())
        self.assertIn("Vodka data",app.delete_profile(current["active_profile"]))
    def test_preview_and_busy_shared_guard(self):
        app=serve.Launcher(settings_path=self.conf,can_run=False)
        self.assertIn("Preview",app.shared_settings({"auto_backup":False}))
        app.can_run=True
        with mock.patch.object(app,"running",return_value=True):
            self.assertIn("Stop",app.shared_settings({"auto_backup":False}))
        self.assertTrue(core.load_settings(self.conf)["auto_backup"])
