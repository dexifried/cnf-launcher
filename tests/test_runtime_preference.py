import tempfile
from pathlib import Path
from unittest import TestCase,mock
import cnf_core as core
import serve

class RuntimePreferenceTests(TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=str(Path(tmp.name)/"launcher.json")
        self.platform=mock.patch.object(core,"WINDOWS",True)
        self.platform.start()
        self.addCleanup(self.platform.stop)
    def test_default_and_restart(self):
        self.assertEqual(core.selected_runtime(self.path),"cnf")
        first=serve.Launcher(settings_path=self.path,can_run=True)
        self.assertEqual(first.select_runtime("vodka"),"")
        second=serve.Launcher(settings_path=self.path,can_run=True)
        self.assertEqual(core.selected_runtime(second.settings_path),"vodka")
        self.assertEqual(second.select_runtime("cnf"),"")
        self.assertEqual(core.selected_runtime(first.settings_path),"cnf")
    def test_no_runtime_or_launcher_settings_mutated(self):
        path=Path(self.path)
        path.write_text('{"profile":"x"}')
        core._vodka_save_config({"folder":"","tag":"","console":"s","fps":"40","resolution":"1920x1080"},self.path)
        runner=Path(core.vodka_root(self.path))/"runner.json"
        before=(path.read_bytes(),runner.read_bytes())
        core.save_runtime_preference("vodka",self.path)
        self.assertEqual(before,(path.read_bytes(),runner.read_bytes()))
    def test_invalid_and_busy(self):
        app=serve.Launcher(settings_path=self.path,can_run=True)
        self.assertEqual(app.select_runtime("vodka"),"")
        self.assertIn("Choose",app.select_runtime("garbage"))
        with mock.patch.object(app,"running",return_value=True):
            self.assertIn("Stop",app.select_runtime("cnf"))
        self.assertEqual(core.selected_runtime(self.path),"vodka")
    def test_platform_and_corruption_fallback(self):
        core.save_runtime_preference("vodka",self.path)
        with mock.patch.object(core,"WINDOWS",False):
            self.assertEqual(core.selected_runtime(self.path),"cnf")
            with self.assertRaises(ValueError):
                core.save_runtime_preference("vodka",self.path)
        self.assertEqual(core.selected_runtime(self.path),"vodka")
        Path(core.runtime_preference_path(self.path)).write_text("bad json")
        self.assertEqual(core.selected_runtime(self.path),"cnf")
    def test_preview_does_not_save(self):
        app=serve.Launcher(settings_path=self.path,can_run=False)
        self.assertIn("Preview",app.select_runtime("vodka"))
        self.assertFalse(Path(core.runtime_preference_path(self.path)).exists())
