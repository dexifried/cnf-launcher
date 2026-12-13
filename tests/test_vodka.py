import tempfile
import unittest
from pathlib import Path
from unittest import mock
import zipfile
import cnf_core as core
import serve

class VodkaTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.conf=str(self.root/'config'/'launcher.json')
        self.cnf=self.root/'CNF'
        self.game=self.root/'Game'
        self.vodka=self.root/'Vodka'
        for folder in (self.cnf,self.game,self.vodka):
            folder.mkdir()
        (self.cnf/'bin').mkdir()
        (self.cnf/'bin'/'larp.exe').touch()
        (self.game/core.EXPECTED_EXE).touch()
        (self.vodka/'vodka.exe').touch()
        (self.vodka/'D3D12').mkdir()
        (self.vodka/'D3D12'/'D3D12Core.dll').touch()
        self.cfg=core.normalise({'larp_dir':str(self.cnf),'game_dir':str(self.game),'discord_enabled':False})
        core.save_settings(self.cfg,self.conf)
        self.addCleanup(setattr,core,'WINDOWS',core.WINDOWS)
        core.WINDOWS=True
    def configure(self):
        return core.vodka_configure({'folder':str(self.vodka),'console':'x','fps':'40','resolution':'2560x1440'},self.cfg,self.conf)
    def test_command_and_config_isolate_cnf(self):
        before=Path(self.conf).read_bytes()
        self.configure()
        before_dirs=set(self.root.rglob('*'))
        argv,env,cwd=core.vodka_command(self.cfg,self.conf)
        self.assertEqual(argv,[str(self.vodka/'vodka.exe'),'run',str(self.game/core.EXPECTED_EXE),'--execute','--console','series-x'])
        self.assertEqual(env['LARP_FRAME_RATE'],'40')
        self.assertEqual(env['LARP_RESOLUTION'],'2560x1440')
        self.assertNotIn(str(self.cnf),env['LARP_DATA_DIR'])
        self.assertNotIn(str(self.cnf),env['LARP_CACHE_DIR'])
        self.assertEqual(Path(self.conf).read_bytes(),before)
        self.assertEqual(set(self.root.rglob('*')),before_dirs)
    def test_save_isolation(self):
        self.configure()
        first=core.vodka_data_settings(self.cfg,self.conf)
        p=Path(core.data_dir(first))/'7952987A'
        for part in ('saves','storage'):
            (p/part).mkdir(parents=True)
            (p/part/'slot').write_bytes(b'vodka')
        other=core.add_profile(self.cfg,'Night')
        second=core.vodka_data_settings(other,self.conf)
        self.assertNotEqual(core.data_dir(first),core.data_dir(second))
        self.assertNotEqual(core.data_dir(first),core.data_dir(self.cfg))
        saved=Path(core.snapshot_save(first))
        self.assertEqual((saved/'saves'/'slot').read_bytes(),b'vodka')
        self.assertEqual(core.list_snapshots(self.cfg),[])
        self.assertEqual(core.list_snapshots(second),[])
    def test_refuse_overlapping_folder(self):
        (self.cnf/'vodka.exe').touch()
        with self.assertRaises(ValueError):
            core.vodka_configure({'folder':str(self.cnf)},self.cfg,self.conf)
    def test_platform_gate(self):
        core.WINDOWS=False
        with self.assertRaises(ValueError):
            self.configure()
    def test_verified_release_only(self):
        url='https://github.com/skuza-oss/vodka/releases/download/v0.7.0/vodka-win64.zip'
        asset={'name':'vodka-win64.zip','browser_download_url':url,'digest':'sha256:'+'a'*64,'size':100}
        release={'tag_name':'v0.7.0','assets':[asset]}
        with mock.patch.object(core,'_fetch_github',return_value=release):
            self.assertEqual(core.vodka_latest()['sha256'],'a'*64)
            asset['digest']=''
            with self.assertRaises(ValueError):core.vodka_latest()
    def make_zip(self,tag,entries):
        path=self.root/(tag+'.zip')
        with zipfile.ZipFile(path,'w') as z:
            for k,v in entries.items():z.writestr(k,v)
        return {'tag':tag,'sha256':core.sha256_of(str(path))},str(path)
    def test_versioned_install(self):
        self.configure()
        old=Path(self.conf).read_bytes()
        info,path=self.make_zip('v0.7.0',{'vodka.exe':b'fixture','vodka-launcher.exe':b'fixture','scripts/get-runtimes.ps1':b'fixture'})
        dest=Path(core.vodka_install_verified(info,path,self.cfg,self.conf))
        self.assertTrue((dest/'vodka.exe').is_file())
        self.assertEqual(core.vodka_config(self.conf)['tag'],'v0.7.0')
        self.assertEqual(Path(self.conf).read_bytes(),old)
        self.assertTrue((self.vodka/'vodka.exe').exists())
        with self.assertRaises(ValueError):core.vodka_install_verified(info,path,self.cfg,self.conf)
    def test_bad_zip_never_installs(self):
        for k in ('../escape','data/save','C:/escape','NUL.txt'):
            info,path=self.make_zip('v0.7.0',{'vodka.exe':b'fixture','vodka-launcher.exe':b'fixture',k:b'bad'})
            with self.assertRaises(ValueError):core.vodka_install_verified(info,path,self.cfg,self.conf)
        info,path=self.make_zip('v0.7.0',{'vodka.exe':b'fixture','vodka-launcher.exe':b'fixture'})
        info['sha256']='a'*64
        with self.assertRaises(ValueError):core.vodka_install_verified(info,path,self.cfg,self.conf)
        self.assertFalse((Path(core.vodka_root(self.conf))/'runtimes'/'v0.7.0').exists())
    def test_server_preview_and_busy_guard(self):
        self.configure()
        app=serve.Launcher(settings_path=self.conf,can_run=False)
        with mock.patch.object(core,'spawn',side_effect=AssertionError('No real game')),mock.patch.object(core,'snapshot_save',side_effect=AssertionError('No real backup')):
            self.assertIn('Preview',app.vodka_play())
            self.assertFalse(app._starting)
            with mock.patch.object(app,'running',return_value=True):
                self.assertIn('running',app.vodka_play())
    def test_missing_sdk(self):
        self.configure()
        (self.vodka/'D3D12'/'D3D12Core.dll').unlink()
        with self.assertRaisesRegex(ValueError,'Direct3D'):
            core.vodka_command(self.cfg,self.conf)

    def test_managed_dependency_command_verifies_original_script(self):
        import shutil
        info,path=self.make_zip('v0.7.0',{'vodka.exe':b'fixture','vodka-launcher.exe':b'fixture','scripts/get-runtimes.ps1':b'official fixture'})
        archive=Path(core.vodka_root(self.conf))/'downloads'/'v0.7.0'/'vodka-win64.zip'
        archive.parent.mkdir(parents=True)
        shutil.copyfile(path,archive)
        dest=Path(core.vodka_install_verified(info,str(archive),self.cfg,self.conf))
        argv,cwd=core.vodka_dependency_command(self.cfg,self.conf)
        self.assertEqual(cwd,str(dest))
        self.assertEqual(argv[-2:],['-Components','D3D12'])
        self.assertEqual(argv[argv.index('-ExecutionPolicy')+1],'RemoteSigned')
        (dest/'scripts'/'get-runtimes.ps1').write_bytes(b'tampered')
        with self.assertRaises(ValueError):
            core.vodka_dependency_command(self.cfg,self.conf)
    def test_unmanaged_dependency_script_is_not_run(self):
        self.configure()
        with self.assertRaises(ValueError):
            core.vodka_dependency_command(self.cfg,self.conf)
