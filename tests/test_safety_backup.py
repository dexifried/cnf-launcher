from pathlib import Path
import unittest,json
from unittest import mock
import cnf_core as core
import serve
import test_vodka

class SafetyBackupTests(unittest.TestCase):
    setUp=test_vodka.VodkaTests.setUp
    def save(self,cfg=None,data=b"progress"):
        root=Path(core.data_dir(cfg or self.cfg))/"7952987A"
        for part in ("saves","storage"):
            (root/part).mkdir(parents=True,exist_ok=True)
            (root/part/"slot").write_bytes(data)
        return root
    def copy(self,reason="launch",cfg=None,runtime="cnf"):
        return core.safety_backup(cfg or self.cfg,self.conf,runtime,reason)
    def test_separate_verified_deduplication(self):
        root=self.save()
        first=Path(self.copy())
        self.assertTrue(first.is_relative_to(Path(core.safety_root(self.conf))))
        self.assertFalse(first.is_relative_to(self.cnf))
        self.assertEqual((first/"saves"/"slot").read_bytes(),b"progress")
        self.assertEqual((first/"storage"/"slot").read_bytes(),b"progress")
        self.assertEqual(self.copy("exit"),str(first))
        (first/"saves"/"slot").write_bytes(b"corrupt")
        self.assertNotEqual(self.copy(),str(first))
        self.assertEqual((root/"saves"/"slot").read_bytes(),b"progress")
    def test_no_empty_copies(self):
        self.assertEqual(self.copy(),"")
        self.assertFalse(Path(core.safety_root(self.conf)).exists())
    def test_retention_and_protected(self):
        self.save()
        protected=Path(self.copy("transfer"))
        self.assertTrue(json.loads((protected/"backup.json").read_text())["protected"])
        for i in range(22):
            self.save(data=str(i).encode())
            self.copy("checkpoint")
        parent=protected.parent
        records=[json.loads(p.read_text()) for p in parent.glob("*/backup.json")]
        self.assertEqual(len([x for x in records if not x["protected"]]),20)
        self.assertTrue(protected.exists())
        self.assertEqual((protected/"saves"/"slot").read_bytes(),b"progress")
    def test_runtime_and_profile_isolation(self):
        self.save()
        cnf=self.copy()
        vod=core.vodka_data_settings(self.cfg,self.conf)
        self.save(vod,b"vodka")
        vodka=self.copy(cfg=vod,runtime="vodka")
        other=core.add_profile(self.cfg,"Other")
        self.save(other,b"other")
        second=self.copy(cfg=other)
        self.assertEqual(len({cnf,vodka,second}),3)
        self.assertEqual((Path(vodka)/"saves"/"slot").read_bytes(),b"vodka")
    def test_failed_copy_preserves_previous(self):
        self.save()
        old=Path(self.copy())
        self.save(data=b"new")
        with mock.patch.object(core,"_sync_copy_plain",side_effect=OSError("disk full")):
            with self.assertRaises(OSError):self.copy()
        self.assertEqual((old/"saves"/"slot").read_bytes(),b"progress")
        self.assertEqual(len(list(old.parent.iterdir())),1)
    def test_disabled_optional_checkpoints_still_backup(self):
        self.save()
        app=serve.Launcher(settings_path=self.conf,can_run=True)
        with mock.patch.object(serve.core,"snapshot_save") as extra:
            app._checkpoint_saved({**self.cfg,"checkpoint_backups":False},"cnf")
        extra.assert_not_called()
        self.assertTrue(list(Path(core.safety_root(self.conf)).glob("cnf/default/*/backup.json")))
    def test_backup_failure_blocks_cnf_launch(self):
        app=serve.Launcher(settings_path=self.conf,can_run=True)
        with mock.patch.object(serve.core,"play_command",return_value=(["fake"],{},".")),mock.patch.object(serve.core,"safety_backup",side_effect=OSError("disk full")),mock.patch.object(app,"start") as start:
            result=app.play()
        self.assertIn("disk full",result)
        start.assert_not_called()
    def test_exit_uses_captured_profile(self):
        self.save()
        app=serve.Launcher(settings_path=self.conf,can_run=True)
        process=mock.Mock()
        process.stdout=[]
        process.wait.return_value=0
        process.poll.return_value=0
        app.process=process
        app.kind="play"
        app._save_finishing=True
        self.assertTrue(app.running())
        with mock.patch.object(serve,"_focus_launcher_window"),mock.patch.object(app,"refresh_presence"),mock.patch.object(serve.core,"safety_backup") as backup:
            app._follow(process,"play",None,self.cfg)
        backup.assert_called_once_with(self.cfg,self.conf,"cnf","exit")
        self.assertFalse(app.running())
