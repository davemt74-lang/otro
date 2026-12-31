"""R7 Windows base and offline dependency tests on disposable files only."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services import component_packages as components
from scripts import check_vision_dependencies as vision


class WindowsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "HomeServer"
        self.browser = self.root / "tools" / "browser"
        self.media = self.root / "tools" / "ffmpeg"
        (self.browser / "bin").mkdir(parents=True)
        self.media.mkdir(parents=True)
        (self.root / "HomeServer.exe").write_bytes(b"existing")
        (self.browser / "bin/chrome.exe").write_bytes(b"browser")
        (self.media / "ffmpeg.exe").write_bytes(b"media")
        (self.media / "ffprobe.exe").write_bytes(b"probe")
        self.chrome = dict(format="vp3.browser-runtime.v1", playwright="1.58.0",
                           executable="bin/chrome.exe", sha256=components.digest(self.browser / "bin/chrome.exe"))
        self.ffmpeg = dict(contract="vp3.homeserver.media-tools.v1", version="9.0.2",
                           ffmpeg_sha256=components.digest(self.media / "ffmpeg.exe"),
                           ffprobe_sha256=components.digest(self.media / "ffprobe.exe"))
        self.catalog = self.stage()

    def stage(self):
        (self.browser / "manifest.json").write_text(json.dumps(self.chrome))
        (self.media / "manifest.json").write_text(json.dumps(self.ffmpeg), encoding="utf-8-sig")
        return components.inventory(self.root, "2.4")

    def check(self, catalog):
        with patch.object(components, "_native_windows_x64", return_value=True):
            components.verify_core_base(self.root, catalog)

    def test_native_architecture(self):
        if sys.platform == "win32":
            import platform
            if platform.machine().lower() == "amd64" and sys.maxsize > 2**32:
                self.assertTrue(components._native_windows_x64())
        else:
            self.assertFalse(components._native_windows_x64())
        with patch.object(components, "_native_windows_x64", return_value=False):
            with self.assertRaisesRegex(ValueError, "Windows x64"):
                components.verify_core_base(self.root, self.catalog)

    def test_exact_components_and_extra_dll(self):
        self.check(self.catalog)
        extra = self.media / "undeclared.dll"
        extra.write_bytes(b"unreviewed")
        with self.assertRaisesRegex(ValueError, "complete HomeServer installer"):
            self.check(self.catalog)
        extra.unlink()
        (self.browser / "bin/chrome.exe").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "complete HomeServer installer"):
            self.check(self.catalog)
        self.assertEqual((self.root / "HomeServer.exe").read_bytes(), b"existing")

    def test_rehashed_inconsistent_runtime_manifests(self):
        for doc, key, value in [
            (self.chrome, "playwright", "1.58.1"), (self.chrome, "executable", "../chrome.exe"),
            (self.chrome, "sha256", "0" * 64), (self.ffmpeg, "version", "9.0.1"),
            (self.ffmpeg, "ffprobe_sha256", "0" * 64), (self.ffmpeg, "contract", "unknown"),
        ]:
            with self.subTest(key=key), patch.dict(doc, {key: value}):
                with self.assertRaisesRegex(ValueError, "complete HomeServer installer"):
                    self.check(self.stage())

    def test_controlled_apply_blocks_before_staging(self):
        with patch.dict(os.environ, HOMESERVER_DATA_DIR=str(self.root.parent / "data")):
            from app.services import device_rollout as api
            archive = self.root.parent / "update.zip"
            archive.write_bytes(b"fixture")
            approved = {"status": "approved", "package_sha256": components.digest(archive)}
            candidate = {"package_kind": "core_update", "components": self.catalog,
                         "current_schema_version":api.backups._supported_schema_version()}
            (self.media / "ffprobe.exe").unlink()
            with (patch.object(api, "get_package", return_value=approved),
                  patch.object(api, "os", name="nt") as host,
                  patch.object(sys, "frozen", True, create=True),
                  patch.object(sys, "executable", str(self.root / "HomeServer.exe")),
                  patch.object(api, "runtime_control_available", return_value=True),
                  patch.object(api, "_pending_update_path",return_value=self.root.parent/"pending-update.json"),
                  patch.object(api, "_package_archive_path", return_value=archive),
                  patch.object(api, "_validate_package", return_value=candidate),
                  patch.object(api, "_updates_root") as updates,
                  patch.object(components, "_native_windows_x64", return_value=True)):
                host.name = "nt"
                with self.assertRaisesRegex(api.RolloutError, "complete HomeServer installer"):
                    api.request_apply(1)
                updates.assert_not_called()


class DependencyGraph(unittest.TestCase):
    def setUp(self):
        self.data = vision.catalog()
        self.groups = self.data["groups"]
        self.options = self.data["options"]

    def test_versions_origins_and_option_coverage(self):
        self.assertEqual(self.groups["gnm"][0]["version"], "3.0.0")
        self.assertEqual(self.groups["gnm_body"][0]["version"], "4.0")
        self.assertEqual(self.groups["python"][0]["version"].split("+")[0], "3.12.16")
        self.assertEqual({f["version"] for f in self.groups["tasks"]}, {"0.10.14"})
        self.assertEqual(set(self.groups), {g for opt in self.options.values() for g in opt["groups"]})
        seen = set()
        for group, files in self.groups.items():
            for item in files:
                path = components.safe_path(item["path"]).casefold()
                self.assertNotIn(path, seen)
                seen.add(path)
                self.assertTrue(item["origin"].startswith("https://"))
                if not path.startswith("wheels/google_gnm-"):
                    self.assertGreater(item["bytes"], 0)
                    self.assertRegex(item["sha256"], "^[0-9a-f]{64}$")
                    self.assertTrue(item["license"])
        self.assertEqual([len(self.groups[n]) for n in ("base", "lite", "predict")], [128, 2, 19])
        for name in self.options:
            summary = vision.assess(self.data, name)
            self.assertFalse(summary["installation_enabled"])
            self.assertFalse(summary["staged_files_verified"])
            self.assertEqual(bool(summary["file_blockers"]), name not in {"pose", "face", "hands"})

    def test_motion_options_require_their_own_bundle_and_shared_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for group in ("tasks", "motion_notices", "face", "hand"):
                for item in self.groups[group]:
                    p = root / item["path"]
                    p.parent.mkdir(exist_ok=True)
                    payload = p.name.encode()
                    p.write_bytes(payload)
                    item.update(bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
            for option in ("face", "hands"):
                report = vision.assess(self.data, option, root)
                self.assertEqual(report["verified_files"], 9)
                self.assertTrue(report["staged_files_verified"])
                self.assertFalse(report["installation_enabled"])
            (root / "face_landmarker.task").write_bytes(b"hand_landmarker.task")
            self.assertFalse(vision.assess(self.data, "face", root)["staged_files_verified"])
            self.assertTrue(vision.assess(self.data, "hands", root)["staged_files_verified"])
            (root / "NOTICE-MOTION-R7.txt").unlink()
            for option in ("face", "hands"):
                self.assertIn("NOTICE-MOTION-R7.txt", vision.assess(self.data, option, root)["file_blockers"])

    def test_separate_mapping_and_likeness_inputs(self):
        self.assertTrue({"gnm_head", "gnm_openxr_head", "gnm_head_pca_to_openxr", "lite"}.issubset(
            self.options["expression"]["groups"]))
        for name in ("likeness", "refinement"):
            self.assertTrue({"gnm_head", "predict", "glr_head_large", "gmr_head"}.issubset(
                self.options[name]["groups"]))
            self.assertNotIn("glr_head_small", self.options[name]["groups"])
        for key in ("gnm_head_pca_to_openxr", "glr_head_large", "glr_head_small", "gmr_head"):
            self.assertEqual({Path(f["path"]).name for f in self.groups[key]}, {"metadata.json", "model.tflite"})
        self.assertNotIn("predict", self.options["body"]["groups"])
        self.assertNotIn("python", self.options["pose"]["groups"])

    def test_forged_lock_cannot_drop_a_dependency(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(vision, "CATALOG", Path(tmp)):
            (Path(tmp) / "desktop-r7.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "Unreviewed"):
                vision.catalog()

    def test_missing_changed_and_verified_local_payloads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for group in ("tasks", "pose"):
                for item in self.groups[group]:
                    p = root / item["path"]
                    p.parent.mkdir(exist_ok=True)
                    p.write_bytes(b"fixture")
                    item.update(bytes=7, sha256=hashlib.sha256(b"fixture").hexdigest())
            report = vision.assess(self.data, "pose", root)
            self.assertEqual(report["verified_files"], 8)
            self.assertTrue(report["staged_files_verified"])
            self.assertFalse(report["installation_enabled"])
            (root / "NOTICE.txt").unlink()
            (root / "pose_landmarker_lite.task").write_bytes(b"changed")
            bad = vision.assess(self.data, "pose", root)
            self.assertEqual(len(bad["file_blockers"]), 2)
            self.assertFalse(bad["staged_files_verified"])
            self.assertIn("SHA-256 mismatch", bad["file_blockers"].values())


if __name__ == "__main__":
    unittest.main(verbosity=2)
