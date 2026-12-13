from pathlib import Path
import unittest,struct,os,json
from unittest import mock
import cnf_core as core
import serve
import test_vodka

class SaveSyncTests(unittest.TestCase):
    def setUp(self):
        test_vodka.VodkaTests.setUp(self)
        (self.cnf/"BUILD.txt").write_text("LarpCity v1.3.1")
        cfg=test_vodka.VodkaTests.configure(self)
        core._vodka_save_config({**cfg,"tag":"v0.7.0"},self.conf)
        self.roots={k:Path(v) for k,v in core._sync_roots(self.cfg,self.conf).items()}
    def slot(self,runtime,data=b"progress",name="SARC0015",version="v1"):
        root=self.roots[runtime]/core._SYNC_USER/core._SYNC_TITLE/core._sync_slot_name(name)/version
        root.mkdir(parents=True,exist_ok=True)
        fields=[name,"Slot","save"]
        (root/"manifest").write_bytes(b"".join(struct.pack("<I",len(x.encode()))+x.encode() for x in fields))
        (root/"blobs").write_bytes(struct.pack("<I",1))
        (root/"0").write_bytes(data)
        return root
    def inspect(self):return core.sync_inspect(self.cfg,self.conf)
    def transfer(self,source):return core.sync_transfer(self.cfg,self.conf,source,self.inspect()["hashes"])
    def mode(self,mode):core.sync_set_mode(self.cfg,self.conf,mode)
    def test_default_independent(self):
        self.slot("cnf")
        self.assertEqual(core.sync_before_launch(self.cfg,self.conf,"vodka"),"")
        self.assertFalse(self.roots["vodka"].exists())
    def test_first_import_and_reverse(self):
        self.slot("cnf")
        self.mode("auto")
        self.assertEqual(self.inspect()["direction"],"cnf")
        core.sync_before_launch(self.cfg,self.conf,"vodka")
        self.assertEqual(self.inspect()["direction"],"same")
        self.slot("vodka",b"later",version="v2")
        self.assertEqual(self.inspect()["direction"],"vodka")
        core.sync_before_launch(self.cfg,self.conf,"cnf")
        self.assertEqual(self.inspect()["direction"],"same")
        self.assertEqual((self.roots["cnf"]/core._SYNC_USER/core._SYNC_TITLE/core._sync_slot_name("SARC0015")/"v2"/"0").read_bytes(),b"later")
        self.assertTrue(list(self.roots["cnf"].parent.glob("saves-backup-*")))
    def test_conflict_and_manual_resolution(self):
        self.slot("cnf",b"A");self.slot("vodka",b"B")
        self.mode("auto")
        self.assertEqual(self.inspect()["direction"],"conflict")
        with self.assertRaisesRegex(ValueError,"conflict"):core.sync_before_launch(self.cfg,self.conf,"cnf")
        self.transfer("vodka")
        self.assertEqual(self.inspect()["direction"],"same")
        self.slot("cnf",b"C",version="v2");self.slot("vodka",b"D",version="v2")
        self.assertEqual(self.inspect()["direction"],"conflict")
    def test_preserves_runtime_settings_storage_and_original(self):
        self.slot("cnf",b"A");old=self.slot("vodka",b"B")
        dest_settings=self.slot("vodka",b"own-settings",name="SettingsProfileSettings")
        self.slot("cnf",b"other-settings",name="SettingsProfileSettings")
        storage=self.roots["vodka"].parent/"storage"
        storage.mkdir();(storage/"config").write_bytes(b"own storage")
        source_before=(self.roots["cnf"]/core._SYNC_USER/core._SYNC_TITLE/core._sync_slot_name("SARC0015")/"v1"/"0").read_bytes()
        self.transfer("cnf")
        self.assertEqual((dest_settings/"0").read_bytes(),b"own-settings")
        self.assertEqual((storage/"config").read_bytes(),b"own storage")
        self.assertEqual((self.roots["cnf"]/core._SYNC_USER/core._SYNC_TITLE/core._sync_slot_name("SARC0015")/"v1"/"0").read_bytes(),source_before)
        backups=list(self.roots["vodka"].parent.glob("saves-backup-*"))
        self.assertEqual((backups[0]/old.relative_to(self.roots["vodka"])/"0").read_bytes(),b"B")
    def test_stale_preview_and_incomplete(self):
        self.slot("cnf")
        before=self.inspect()["hashes"]
        self.slot("cnf",b"new")
        with self.assertRaisesRegex(ValueError,"changed"):core.sync_transfer(self.cfg,self.conf,"cnf",before)
        (self.slot("cnf",version="v2")/"0").unlink()
        with self.assertRaisesRegex(ValueError,"Incomplete"):self.inspect()
        self.assertFalse(self.roots["vodka"].exists())
    def test_unknown_version_and_no_story(self):
        self.slot("cnf",name="Player")
        with self.assertRaisesRegex(ValueError,"no committed story"):self.transfer("cnf")
        (self.cnf/"BUILD.txt").write_text("LarpCity v1.4.0")
        with self.assertRaisesRegex(ValueError,"format-reviewed"):self.inspect()
    def test_profile_modes_isolated(self):
        self.mode("auto")
        p=core.add_profile(self.cfg,"Other")
        self.assertEqual(core.sync_record(p,self.conf)["mode"],"independent")
        self.assertNotEqual(core._sync_roots(p,self.conf),self.inspect()["roots"])
    def test_rollback_failed_install(self):
        self.slot("cnf",b"A");self.slot("vodka",b"B")
        before=self.inspect()["hashes"]
        real=os.replace
        def fail(src,dst):
            if str(src).endswith("\\saves") and ".cnf-sync-" in str(src) and Path(dst)==self.roots["vodka"]:
                raise OSError("fixture failure")
            return real(src,dst)
        with mock.patch.object(core.os,"replace",side_effect=fail):
            with self.assertRaises(OSError):self.transfer("cnf")
        self.assertEqual(self.inspect()["hashes"],before)
    def test_interrupted_journal_blocks(self):
        self.slot("cnf")
        (self.roots["cnf"].parent/".cnf-sync-journal.json").write_text("{}")
        with self.assertRaisesRegex(ValueError,"interrupted"):self.inspect()
    def test_server_busy_and_profile_guard(self):
        app=serve.Launcher(settings_path=self.conf,can_run=True)
        self.assertIn("Profile changed",app.save_sync_action({"action":"mode","mode":"auto","profile_id":"wrong"}))
        with mock.patch.object(app,"running",return_value=True):
            self.assertIn("Close",app.save_sync_action({"action":"mode","mode":"auto","profile_id":"default"}))
        self.assertEqual(core.sync_record(self.cfg,self.conf)["mode"],"independent")

    def test_recovery_blocks_even_independent_launch(self):
        self.slot("cnf")
        (self.roots["cnf"].parent/".cnf-sync-journal.json").write_text("{}")
        app=serve.Launcher(settings_path=self.conf,can_run=True)
        with self.assertRaisesRegex(ValueError,"Interrupted"):
            app._sync_for_launch(self.cfg,"cnf")
