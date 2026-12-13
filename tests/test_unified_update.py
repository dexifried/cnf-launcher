import itertools
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import cnf_core as core

class TestUnifiedUpstream(unittest.TestCase):
    def test_all_asset_permutations(self):
        for suffix in ("FULL","UPDATE"):
            names=[f"larp-v1.3.1-{x}-{suffix}.zip" for x in ("amd-windows-amd","arc-windows-arc","linux-linux","windows")]
            for order in itertools.permutations(names):
                release={"assets":[{"name":n} for n in order]}
                for vendor,expected in (("nvidia",names[3]),("amd",names[0]),("intel",names[1])):
                    with mock.patch.object(core,"WINDOWS",True):
                        self.assertEqual(core._pick_platform_asset(release,suffix,vendor)["name"],expected)
                with mock.patch.object(core,"WINDOWS",False):
                    self.assertEqual(core._pick_platform_asset(release,suffix,"amd")["name"],names[2])
                with mock.patch.object(core,"WINDOWS",True):
                    self.assertIsNone(core._pick_platform_asset(release,suffix,""))
    def test_wrong_vendor_refused(self):
        with mock.patch.object(core,"WINDOWS",True):
            self.assertIsNone(core._pick_platform_asset({"assets":[{"name":"larp-v1.3.1-arc-windows-arc-UPDATE.zip"}]},"update","nvidia"))
    def test_amd64_architecture(self):
        with mock.patch.object(core,"WINDOWS",True):
            self.assertIsNotNone(core._pick_platform_asset({"assets":[{"name":"larp-amd64-windows-UPDATE.zip"}]},"update","nvidia"))
    def test_version_maturity(self):
        for channel in ("","amd-","linux-","arc-"):
            self.assertTrue(core.version_newer("v1.3.1",f"v1.3.1-{channel}rc.4"))
            self.assertFalse(core.version_newer(f"v1.3.1-{channel}rc.4","v1.3.1"))
        self.assertTrue(core.version_newer("v1.2.3-amd.10","v1.2.3-amd.2"))
        self.assertFalse(core.version_newer("v1.2.3-amd.2","v1.2.3-amd.10"))
    def test_build_tag_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            for tag in ("v1.3.1-rc.4","v1.3.1-amd-rc.4","v1.3.1-arc-rc.4","v1.2.3-amd.10","v1.3.1"):
                (Path(d)/"BUILD.txt").write_text("LarpCity "+tag,encoding="utf-8")
                self.assertEqual(core.larp_version(d),tag)
    def test_stable_preferred_to_rc(self):
        def release(tag):
            return {"tag_name":tag,"assets":[{"name":f"larp-{tag}-windows-amd-UPDATE.zip","digest":"sha256:"+"a"*64}]}
        with mock.patch.object(core,"WINDOWS",True),mock.patch.object(core,"gpu_vendor",return_value="amd"),mock.patch.object(core,"_fetch_github",return_value=[release("v1.4.0-amd-rc.4"),release("v1.3.1-amd-rc.4"),release("v1.3.1")]):
            self.assertEqual(core._platform_release("update")[0]["tag_name"],"v1.3.1")
