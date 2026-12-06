import os
import shutil
import tempfile
import unittest
import zipfile

from speedview.models.settings import Settings
from speedview.update.updater import (
    ArchiveFormatError,
    ReleaseValidationError,
    SignatureVerificationError,
    UntrustedOriginError,
    UnsafeAssetPathError,
    UpdateChecker,
    UpdateInstallError,
    _extract_archive_extension,
    _safe_parse_version,
    parse_sha256_manifest,
    validate_update_url,
)


class TestUpdaterCoveragePaths(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.checker = UpdateChecker(
            settings=Settings(auto_load=False),
            releases_cache_file=os.path.join(self.temp_dir.name, "releases.json"),
            trusted_hosts=("github.com", "api.github.com"),
            require_signature=False,
        )

    def test_version_and_archive_helpers(self):
        self.assertEqual(str(_safe_parse_version("v2.4.1")), "2.4.1")
        self.assertEqual(str(_safe_parse_version("not-a-version")), "0.0.0")
        self.assertEqual(str(_safe_parse_version(None)), "0.0.0")
        self.assertEqual(_extract_archive_extension("SpeedView.TAR.GZ"), ".tar.gz")
        self.assertEqual(_extract_archive_extension("SpeedView.zip"), ".zip")
        with self.assertRaises(UnsafeAssetPathError):
            _extract_archive_extension("payload.rar")

    def test_url_validation_rejects_credentials_control_characters_and_untrusted_hosts(self):
        self.assertEqual(
            validate_update_url("https://github.com/zikani/speedview", trusted_hosts=("github.com",)),
            "https://github.com/zikani/speedview",
        )
        for url in (
            "",
            "http://github.com/zikani/speedview",
            "https://user:pass@github.com/file",
            "https://evil.example/file",
            "https://github.com/file\nInjected: yes",
            "https:///missing-host",
        ):
            with self.subTest(url=url), self.assertRaises(UntrustedOriginError):
                validate_update_url(url, trusted_hosts=("github.com",))

    def test_manifest_parser_accepts_comments_and_normalizes_hashes(self):
        digest = "A" * 64
        parsed = parse_sha256_manifest(
            f"# release checksums\n\n{digest}  SpeedView-linux-x64.zip\n".encode()
        )
        self.assertEqual(parsed, {"SpeedView-linux-x64.zip": "a" * 64})

        for payload in (b"", b"not a checksum", b"\xff"):
            with self.subTest(payload=payload), self.assertRaises(SignatureVerificationError):
                parse_sha256_manifest(payload)

    def test_release_normalization_validation_and_markdown(self):
        normalized = self.checker._normalize_github_release({
            "tag_name": "v2.3.0",
            "published_at": "2026-11-01T12:00:00Z",
            "name": "Network improvements",
            "body": "Release notes",
            "features": ["Per-app controls"],
            "changes": ["Fixed adapter detection"],
        })
        self.assertEqual(normalized["version"], "2.3.0")
        self.assertEqual(normalized["date"], "2026-11-01")
        self.assertIsNone(self.checker._normalize_github_release({"name": "missing tag"}))
        self.assertIsNone(self.checker._normalize_github_release("not an object"))

        valid = {"tag_name": "v2.3.0", "assets": []}
        self.assertIs(self.checker._validate_release_payload(valid), valid)
        for invalid in (
            [],
            {"tag_name": "../bad"},
            {"tag_name": "v2.3.0", "assets": "not a list"},
            {"tag_name": "v2.3.0", "assets": ["not an object"]},
            {"tag_name": "v2.3.0", "assets": [{"name": "payload.zip"}]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ReleaseValidationError):
                self.checker._validate_release_payload(invalid)

        markdown = self.checker.format_release_entry_markdown(normalized)
        self.assertIn("## v2.3.0 — Network improvements (2026-11-01)", markdown)
        self.assertIn("- Per-app controls", markdown)
        self.assertIn("- Fixed adapter detection", markdown)
        fallback = self.checker.format_release_entry_markdown({"version": "1.0.0"})
        self.assertIn("Maintenance and stability", fallback)

    def test_release_merge_and_version_filter(self):
        remote = [{
            "tag_name": "v9.0.0",
            "name": "Remote title",
            "body": "Remote notes",
            "published_at": "2026-12-01T00:00:00Z",
            "html_url": "https://github.com/zikani/speedview/releases/tag/v9.0.0",
        }]
        merged = self.checker._merge_releases(remote, include_builtin=False)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["version"], "9.0.0")
        self.assertIn("Remote title", self.checker.get_all_changelogs_markdown(
            since_version="8.0.0", include_builtin=False, releases=remote
        ))
        self.assertEqual(
            self.checker.get_all_changelogs_markdown(
                since_version="9.0.0", include_builtin=False, releases=remote
            ),
            "No release changelog entries available.",
        )

    def test_platform_asset_selection_and_signed_manifest_pairing(self):
        assets = [
            {"name": "SpeedView-linux-x64.zip", "browser_download_url": "https://github.com/download/linux.zip"},
            {"name": "SpeedView-windows-x64.zip", "browser_download_url": "https://github.com/download/windows.zip"},
            {"name": "SpeedView-checksums.sha256", "browser_download_url": "https://github.com/download/checksums"},
            {"name": "SpeedView-checksums.sha256.sig", "browser_download_url": "https://github.com/download/signature"},
            {"name": "../unsafe.zip", "browser_download_url": "https://github.com/download/unsafe"},
        ]
        url, name = self.checker._select_asset_for_platform(assets, system_name="Linux")
        self.assertEqual((url, name), ("https://github.com/download/linux.zip", "SpeedView-linux-x64.zip"))
        manifest, signature = self.checker._select_verification_assets(
            assets, selected_asset_name="SpeedView-linux-x64.zip", system_name="Linux"
        )
        self.assertEqual(manifest, "https://github.com/download/checksums")
        self.assertEqual(signature, "https://github.com/download/signature")
        self.assertEqual(self.checker._select_asset_for_platform([], system_name="Linux"), (None, None))

    def test_payload_layout_helpers_and_validation(self):
        root = self.temp_dir.name
        source = os.path.join(root, "source")
        os.makedirs(os.path.join(source, "speedview"))
        with open(os.path.join(source, "main.py"), "w", encoding="utf-8") as stream:
            stream.write("# entry point")
        self.assertTrue(self.checker._contains_source_entrypoint(source))
        self.assertFalse(self.checker._contains_source_entrypoint(os.path.join(root, "missing")))

        bundle = os.path.join(root, "bundle")
        os.makedirs(os.path.join(bundle, "_internal"))
        with open(os.path.join(bundle, "SpeedView"), "w", encoding="utf-8") as stream:
            stream.write("binary")
        self.assertTrue(self.checker._is_onedir_bundle(bundle))
        self.assertFalse(self.checker._is_onedir_bundle(source))

        executable = os.path.join(root, "SpeedView")
        with open(executable, "wb") as stream:
            stream.write(b"binary")
        self.checker._validate_payload_layout(executable, executable)
        self.checker._validate_payload_layout(source, executable, source_run=True)
        with self.assertRaises(UpdateInstallError):
            self.checker._validate_payload_layout(os.path.join(root, "missing"), executable)
        invalid_bundle = os.path.join(root, "invalid_bundle")
        os.makedirs(invalid_bundle)
        with self.assertRaises(UpdateInstallError):
            self.checker._validate_payload_layout(invalid_bundle, executable, source_run=False)

    def test_resolve_payload_directory_binary_and_zip(self):
        root = self.temp_dir.name
        directory = os.path.join(root, "payload")
        os.makedirs(directory)
        self.assertEqual(self.checker._resolve_payload(directory), (directory, "", True))

        binary = os.path.join(root, "SpeedView")
        with open(binary, "wb") as stream:
            stream.write(b"binary")
        resolved, cleanup_root, extracted = self.checker._resolve_payload(binary)
        self.assertEqual(resolved, binary)
        self.assertEqual(cleanup_root, "")
        self.assertFalse(extracted)

        archive = os.path.join(root, "payload.zip")
        with zipfile.ZipFile(archive, "w") as archive_file:
            archive_file.writestr("SpeedView", b"binary")
        extracted_dir, staged_root, was_extracted = self.checker._resolve_payload(archive)
        self.assertTrue(was_extracted)
        self.assertTrue(os.path.isfile(os.path.join(extracted_dir, "SpeedView")))
        self.assertTrue(os.path.isdir(staged_root))
        shutil.rmtree(staged_root, ignore_errors=True)

    def test_safe_zip_extraction_and_missing_archive(self):
        root = self.temp_dir.name
        archive = os.path.join(root, "safe.zip")
        with zipfile.ZipFile(archive, "w") as archive_file:
            archive_file.writestr("folder/", "")
            archive_file.writestr("folder/readme.txt", "safe payload")
        destination = os.path.join(root, "extracted")
        self.assertEqual(self.checker._safe_extract_zip(archive, destination), destination)
        with open(os.path.join(destination, "folder", "readme.txt"), encoding="utf-8") as stream:
            self.assertEqual(stream.read(), "safe payload")
        with self.assertRaises(ArchiveFormatError):
            self.checker._safe_extract_zip(os.path.join(root, "absent.zip"), destination)


if __name__ == "__main__":
    unittest.main()
