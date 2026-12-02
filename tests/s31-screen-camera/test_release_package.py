"""Source, byte-integrity and extracted-archive checks. Synthetic images never flash."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from s31_firmware_fixture import image,partitions

REPO=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(REPO/'tools/s31-screen-camera'))
spec=importlib.util.spec_from_file_location('s31_release',REPO/'scripts/build_s31_bench_package.py')
release=importlib.util.module_from_spec(spec);spec.loader.exec_module(release)

class ReleasePackage(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.repo=self.base/'repo';self.repo.mkdir()
        def git(*args):return subprocess.check_output(['git',*args],cwd=self.repo,stderr=subprocess.DEVNULL,text=True).strip()
        self.git=git;git('init','-q')
        (self.repo/'.gitignore').write_text('build/\nsdkconfig\nmanaged_components/\n')
        for path in ('tools/s31-screen-camera','hardware/s31-screen-camera'):(self.repo/path).mkdir(parents=True)
        for name in ('s31_bench.py','s31_gui.py','flash_prebuilt.py','s31_image_validation.py','requirements.txt'):
            shutil.copyfile(REPO/'tools/s31-screen-camera'/name,self.repo/'tools/s31-screen-camera'/name)
        self.project=self.repo/'hardware/s31-screen-camera'
        shutil.copyfile(REPO/'hardware/s31-screen-camera/dependencies.lock',self.project/'dependencies.lock')
        (self.project/'README.md').write_text('Synthetic software verification fixture. No hardware acceptance.')
        git('add','.');git('-c','user.name=SDK test','-c','user.email=sdk-test@example.invalid','commit','-qm','Fixture source')
        self.build=self.project/'build';self.build.mkdir()
        self.images={'0x2000':image(),'0x8000':partitions(),'0x10000':image(app=True)}
        for off,name in release.EXPECTED_FILES.items():
            p=self.build/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(self.images[off])
        idf=self.base/'idf';idf.mkdir();(idf/'LICENSE').write_text('Synthetic SDK notice fixture')
        component=self.project/'managed_components/component';component.mkdir(parents=True)
        (component/'LICENSE').write_text('Synthetic component notice fixture')
        (self.build/'project_description.json').write_text(json.dumps({'target':'esp32s31','project_version':release.FIRMWARE,
            'idf_path':str(idf),'build_component_paths':[str(component)]}))
        (self.build/'flasher_args.json').write_text(json.dumps({'flash_files':release.EXPECTED_FILES,
            'flash_settings':release.SETTINGS,'extra_esptool_args':{'chip':'esp32s31'}}))
        (self.project/'sdkconfig').write_text('Synthetic fixture, not a flashed board.')
        self.root=self.base/'package'
        self.root_patch=patch.object(release,'ROOT',self.repo);self.root_patch.start();self.addCleanup(self.root_patch.stop)

    def assemble(self):return release.assemble(self.build,self.root,'test-run-1')

    def test_real_git_identity_roundtrip_and_isolated_verify(self):
        index=self.assemble()
        self.assertEqual(index['source_commit'],self.git('rev-parse','HEAD'))
        self.assertEqual(index['source_tree'],self.git('rev-parse','HEAD^{tree}'))
        output=self.base/'bench.zip';release.archive(self.root,output)
        extracted=self.base/'extracted'
        with zipfile.ZipFile(output) as z:z.extractall(extracted)
        self.assertEqual(release.verify(extracted),index)
        result=subprocess.run([sys.executable,str(extracted/'tools/flash_prebuilt.py'),'verify','--package-dir',str(extracted)],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('physical acceptance remain unverified',result.stdout)
        self.assertFalse(any(p.name=='__pycache__' for p in extracted.rglob('*')))
        self.assertEqual(release.verify(extracted),index)

    def test_archive_is_byte_reproducible(self):
        self.assemble();a=self.base/'a.zip';b=self.base/'b.zip'
        release.archive(self.root,a);release.archive(self.root,b)
        self.assertEqual(hashlib.sha256(a.read_bytes()).digest(),hashlib.sha256(b.read_bytes()).digest())

    def test_container_ownership_uses_only_explicit_checkout_trust(self):
        with patch.dict(os.environ,{'GIT_TEST_ASSUME_DIFFERENT_OWNER':'1'}):
            index=self.assemble()
        self.assertEqual(release.verify(self.root),index)

    def test_dirty_source_rejected_before_package(self):
        (self.project/'README.md').write_text('Uncommitted change')
        with self.assertRaisesRegex(ValueError,'Commit the S31 source'):self.assemble()
        self.assertFalse(self.root.exists())

    def test_dependency_drift_rejected(self):
        original=release.regular_bytes
        def drift(root,name,limit):return b'different lock' if name=='dependencies.lock' else original(root,name,limit)
        with patch.object(release,'regular_bytes',side_effect=drift),self.assertRaisesRegex(ValueError,'dependency lock'):self.assemble()

    def test_modified_tool_or_extra_file_rejected(self):
        self.assemble();tool=self.root/'tools/s31_gui.py';old=tool.read_bytes();tool.write_bytes(old+b'\n# modified')
        with self.assertRaisesRegex(ValueError,'inventory'):release.verify(self.root)
        tool.write_bytes(old);(self.root/'unexpected.txt').write_text('Unreviewed content')
        with self.assertRaisesRegex(ValueError,'inventory'):release.verify(self.root)

    def test_missing_component_license_blocks_distribution(self):
        (self.project/'managed_components/component/LICENSE').unlink()
        with self.assertRaisesRegex(ValueError,'component notices'):self.assemble()

    def test_source_binding_cannot_be_resealed_only_in_index(self):
        self.assemble();p=self.root/release.INDEX;j=json.loads(p.read_text());j['source_commit']='b'*40;release.write_json(p,j)
        with self.assertRaisesRegex(ValueError,'binding'):release.verify(self.root)

    def test_symlink_and_unsafe_archive_paths_rejected(self):
        for path in ('../x','a/../../x','/x','a\\x','C:/x','a//b','a/./b','a\0b'):
            with self.subTest(path=path),self.assertRaises(ValueError):release.portable(path)
        if sys.platform=='win32':return
        self.assemble();(self.root/'link').symlink_to(self.root/'START-HERE.html')
        with self.assertRaisesRegex(ValueError,'Symlinks'):release.verify(self.root)

    def test_corrupted_image_fails_before_assembly(self):
        p=self.build/release.EXPECTED_FILES['0x10000'];raw=bytearray(p.read_bytes());raw[80]^=1;p.write_bytes(raw)
        with self.assertRaises(ValueError):self.assemble()

    def test_no_archive_overwrite_or_self_inclusion(self):
        self.assemble();output=self.base/'existing.zip';output.write_bytes(b'previous reviewed artifact')
        with self.assertRaises(FileExistsError):release.archive(self.root,output)
        with self.assertRaisesRegex(ValueError,'outside'):release.archive(self.root,self.root/'recursive.zip')

if __name__=='__main__':unittest.main()
