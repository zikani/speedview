import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from speedview.models.settings import Settings
from speedview.update.updater import (
    ArchiveFormatError,
    ArchiveQuotaError,
    ChecksumMismatchError,
    DownloadSizeExceededError,
    SignatureVerificationError,
    UnsafeAssetPathError,
    UntrustedOriginError,
    UpdateChecker,
    _validate_asset_filename,
    _verify_ed25519_signature,
    parse_sha256_manifest,
)


def _generate_signing_pair():
    priv = Ed25519PrivateKey.generate()
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return priv, pub_pem


def _sign_manifest(priv_key, assets_dict):
    lines = [
        f"{hashlib.sha256(data).hexdigest()}  {name}\n"
        for name, data in assets_dict.items()
    ]
    manifest_bytes = "".join(lines).encode("utf-8")
    sig_b64 = base64.b64encode(priv_key.sign(manifest_bytes)).decode("ascii")
    return manifest_bytes, sig_b64.encode("ascii")


class TestUpdaterSecurity(unittest.TestCase):
    def test_rejects_malicious_asset_names(self):
        bad_names = [
            "",
            ".",
            "..",
            "../evil.zip",
            "../../etc/passwd",
            "/tmp/evil.zip",
            "C:\\evil.zip",
            "dir/SpeedView-linux-x64.zip",
            "dir\\SpeedView-linux-x64.zip",
            "evil\x00.zip",
            "SpeedView-linux-x64.txt",
        ]
        for bad in bad_names:
            with self.assertRaises(UnsafeAssetPathError, msg=f"Should reject asset name {bad!r}"):
                _validate_asset_filename(bad)

        self.assertEqual(
            _validate_asset_filename("SpeedView-linux-x64.zip"),
            "SpeedView-linux-x64.zip",
        )

    def test_rejects_http_and_untrusted_origins_and_redirects(self):
        checker = UpdateChecker()
        with self.assertRaises(UntrustedOriginError):
            checker._validate_url("http://github.com/zikani/speedview/releases/latest")
        with self.assertRaises(UntrustedOriginError):
            checker._validate_url("https://evil.example.com/SpeedView-linux-x64.zip")

        class FakeResp:
            def __init__(self, status_code, location=None):
                self.status_code = status_code
                self.is_redirect = status_code in (301, 302, 303, 307, 308)
                self.headers = {"Location": location} if location else {}

            def close(self):
                pass

        with patch(
            "speedview.update.updater.requests.get",
            return_value=FakeResp(302, "https://attacker.example/payload.zip"),
        ):
            with self.assertRaises(UntrustedOriginError):
                checker._safe_get(
                    "https://github.com/zikani/speedview/releases/download/v1.0.9/SpeedView-linux-x64.zip"
                )

    def test_rejects_missing_or_invalid_signature_and_tampered_checksum(self):
        priv, pub_pem = _generate_signing_pair()
        good_zip = self._build_sample_zip({"SpeedView-linux-x64": b"VALID_BIN"})
        manifest_bytes, sig_bytes = _sign_manifest(priv, {"SpeedView-linux-x64.zip": good_zip})

        # Missing signature manifest -> must fail closed during artifact verification
        settings = Settings(auto_load=False)
        checker = UpdateChecker(
            settings=settings,
            allow_insecure_http=True,
            trusted_hosts=("127.0.0.1",),
            trusted_public_key_pem=pub_pem,
        )
        checker.latest_version = "9.9.9"
        checker.download_url = "http://127.0.0.1:9999/SpeedView-linux-x64.zip"
        checker.asset_name = "SpeedView-linux-x64.zip"
        checker.manifest_url = None
        checker.signature_url = None
        with tempfile.TemporaryDirectory() as tmpdir:
            zip_path = os.path.join(tmpdir, "pkg.zip")
            with open(zip_path, "wb") as f:
                f.write(good_zip)
            good_sha = hashlib.sha256(good_zip).hexdigest()

            with self.assertRaises(SignatureVerificationError):
                checker._verify_downloaded_artifact(zip_path, good_sha, "SpeedView-linux-x64.zip")

            # Tampered signature bytes -> must reject before trusting manifest
            with self.assertRaises(SignatureVerificationError):
                _verify_ed25519_signature(pub_pem, manifest_bytes, b"AAAA" + sig_bytes[4:])

            # Valid signature parses manifest accurately, mismatched SHA-256 fails ChecksumMismatchError
            _verify_ed25519_signature(pub_pem, manifest_bytes, sig_bytes)
            parsed = parse_sha256_manifest(manifest_bytes)
            self.assertEqual(parsed["SpeedView-linux-x64.zip"], good_sha)

            tampered_sha = hashlib.sha256(good_zip + b"TAMPER").hexdigest()
            checker.manifest_url = "http://127.0.0.1:9999/SpeedView-checksums.sha256"
            checker.signature_url = "http://127.0.0.1:9999/SpeedView-checksums.sha256.sig"
            with patch.object(
                checker,
                "_download_small_trusted_bytes",
                side_effect=[manifest_bytes, sig_bytes],
            ):
                with self.assertRaises(ChecksumMismatchError):
                    checker._verify_downloaded_artifact(zip_path, tampered_sha, "SpeedView-linux-x64.zip")

    def test_archive_quotas_traversal_duplicate_symlink_and_truncated(self):
        checker = UpdateChecker()
        archive_errors = (ArchiveQuotaError, ArchiveFormatError, UnsafeAssetPathError)
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "out")
            os.makedirs(dest, exist_ok=True)

            # 1. ZipSlip path traversal
            z_trav = os.path.join(tmpdir, "trav.zip")
            with zipfile.ZipFile(z_trav, "w") as zf:
                zf.writestr("../escape.txt", b"pwn")
            with self.assertRaises(archive_errors):
                checker._safe_extract_zip(z_trav, dest)

            # 2. Duplicate entry
            z_dup = os.path.join(tmpdir, "dup.zip")
            with zipfile.ZipFile(z_dup, "w") as zf:
                zf.writestr("a.txt", b"1")
                zf.writestr("a.txt", b"2")
            with self.assertRaises(archive_errors):
                checker._safe_extract_zip(z_dup, dest)

            # 3. Symlink entry (Unix external_attr 0o120777 << 16)
            z_sym = os.path.join(tmpdir, "sym.zip")
            with zipfile.ZipFile(z_sym, "w") as zf:
                zi = zipfile.ZipInfo("link")
                zi.create_system = 3
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, "/etc/passwd")
            with self.assertRaises(archive_errors):
                checker._safe_extract_zip(z_sym, dest)

            # 4. Compression ratio bomb (e.g. > 50x compressed size)
            z_bomb = os.path.join(tmpdir, "bomb.zip")
            with zipfile.ZipFile(z_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
            with self.assertRaises(ArchiveQuotaError):
                checker._safe_extract_zip(z_bomb, dest)

            # 5. Excessive entry count quota
            z_many = os.path.join(tmpdir, "many.zip")
            with zipfile.ZipFile(z_many, "w") as zf:
                for i in range(10):
                    zf.writestr(f"f_{i}.txt", b"x")
            with self.assertRaises(ArchiveQuotaError):
                checker._safe_extract_zip(z_many, dest, max_entries=5)

            # 6. Truncated/corrupt zip
            z_bad = os.path.join(tmpdir, "bad.zip")
            with open(z_bad, "wb") as f:
                f.write(b"PK\x03\x04truncated")
            with self.assertRaises(ArchiveFormatError):
                checker._safe_extract_zip(z_bad, dest)

    def test_download_size_limit_enforced_without_content_length(self):
        priv, pub_pem = _generate_signing_pair()
        big_payload = b"A" * 4096

        class BigHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(big_payload)

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), BigHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            settings = Settings(auto_load=False)
            checker = UpdateChecker(
                settings=settings,
                allow_insecure_http=True,
                trusted_hosts=("127.0.0.1",),
                trusted_public_key_pem=pub_pem,
                max_download_bytes=1024,
            )
            checker.latest_version = "9.9.9"
            checker.download_url = f"http://127.0.0.1:{port}/SpeedView-linux-x64.zip"
            checker.asset_name = "SpeedView-linux-x64.zip"
            with self.assertRaises(DownloadSizeExceededError):
                checker.download_update()
            self.assertIsNone(checker.staged_dir)
        finally:
            server.shutdown()
            server.server_close()

    def test_multi_release_caching_and_offline_changelog(self):
        with tempfile.TemporaryDirectory() as td:
            cache_file = os.path.join(td, "releases_cache.json")
            settings = Settings(auto_load=False)
            checker = UpdateChecker(
                settings=settings,
                releases_cache_file=cache_file,
                allow_insecure_http=True,
                trusted_hosts=("127.0.0.1",),
            )
            sample_releases = [
                {
                    "tag_name": "v2.1.0",
                    "published_at": "2026-10-01T00:00:00Z",
                    "name": "SpeedView 2.1.0",
                    "body": "- Added signed manifests\n- Hardened IPC",
                    "html_url": "https://github.com/zikani/speedview/releases/tag/v2.1.0",
                    "assets": [],
                },
                {
                    "tag_name": "v1.0.9",
                    "published_at": "2026-06-01T00:00:00Z",
                    "name": "SpeedView 1.0.9",
                    "body": "- Previous stable build",
                    "html_url": "https://github.com/zikani/speedview/releases/tag/v1.0.9",
                    "assets": [],
                },
            ]

            class MockListResp:
                status_code = 200
                is_redirect = False
                url = "https://api.github.com/repos/zikani/speedview/releases?per_page=30"

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                def raise_for_status(self):
                    pass

                def json(self):
                    return sample_releases

            with patch.object(checker, "_safe_get", return_value=MockListResp()):
                releases = checker.fetch_all_releases(force=True)

            self.assertGreaterEqual(len(releases), 2)
            self.assertTrue(os.path.isfile(cache_file))

            # New checker reads offline cache seamlessly
            offline_checker = UpdateChecker(settings=settings, releases_cache_file=cache_file)
            md = offline_checker.get_all_changelogs_markdown()
            self.assertIn("v2.1.0", md)
            self.assertIn("Added signed manifests", md)

    @staticmethod
    def _build_sample_zip(files):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "sample.zip")
            with zipfile.ZipFile(p, "w") as zf:
                for k, v in files.items():
                    zf.writestr(k, v)
            with open(p, "rb") as f:
                return f.read()

    def test_signed_release_download_cooldown_and_zip_replace(self):
        priv, pub_pem = _generate_signing_pair()
        zip_payload = self._build_sample_zip({"SpeedView-linux-x64": b"NEW_BINARY_V99"})
        manifest_bytes, sig_bytes = _sign_manifest(priv, {"SpeedView-linux-x64.zip": zip_payload})

        class ReleaseHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/release":
                    body = json.dumps({
                        "tag_name": "v9.9.9",
                        "body": "Signed release notes",
                        "html_url": "https://github.com/zikani/speedview/releases/tag/v9.9.9",
                        "assets": [
                            {
                                "name": "SpeedView-linux-x64.zip",
                                "browser_download_url": f"http://127.0.0.1:{port}/SpeedView-linux-x64.zip",
                            },
                            {
                                "name": "SpeedView-checksums.sha256",
                                "browser_download_url": f"http://127.0.0.1:{port}/SpeedView-checksums.sha256",
                            },
                            {
                                "name": "SpeedView-checksums.sha256.sig",
                                "browser_download_url": f"http://127.0.0.1:{port}/SpeedView-checksums.sha256.sig",
                            },
                        ],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/SpeedView-linux-x64.zip":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(zip_payload)))
                    self.end_headers()
                    self.wfile.write(zip_payload)
                elif self.path == "/SpeedView-checksums.sha256":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(manifest_bytes)))
                    self.end_headers()
                    self.wfile.write(manifest_bytes)
                elif self.path == "/SpeedView-checksums.sha256.sig":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(sig_bytes)))
                    self.end_headers()
                    self.wfile.write(sig_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), ReleaseHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as workdir:
                settings = Settings(auto_load=False)
                settings.update_url = f"http://127.0.0.1:{port}/release"
                settings.last_update_check = time.time() - 60

                with patch.object(settings, "save"):
                    checker = UpdateChecker(
                        settings=settings,
                        allow_insecure_http=True,
                        trusted_hosts=("127.0.0.1", "github.com"),
                        trusted_public_key_pem=pub_pem,
                    )
                    self.assertFalse(checker.should_check_for_updates(force=False))
                    self.assertTrue(checker.should_check_for_updates(force=True))

                    settings.last_update_check = 0.0
                    with patch("speedview.update.updater.platform.system", return_value="Linux"):
                        self.assertTrue(checker.check_for_updates(force=False))
                    self.assertEqual(checker.latest_version, "9.9.9")
                    self.assertFalse(checker.check_for_updates(force=False))

                    progress_seen = []
                    staged = checker.download_update(progress_callback=progress_seen.append)
                    self.assertIsNotNone(staged)
                    self.assertTrue(os.path.exists(staged))
                    self.assertTrue(staged.startswith(os.path.realpath(checker.staged_dir)))
                    self.assertIn(100.0, progress_seen)

                    target_bin = os.path.join(workdir, "SpeedView-linux-x64")
                    with open(target_bin, "wb") as f:
                        f.write(b"OLD_BINARY_V1")

                    self.assertTrue(
                        checker.install_update(
                            staged,
                            target_path=target_bin,
                            restart=False,
                            launch_script=True,
                            wait_pid=0,
                        )
                    )
                    if checker.last_helper_process is not None:
                        checker.last_helper_process.wait(timeout=5)
                    with open(target_bin, "rb") as f:
                        self.assertEqual(f.read(), b"NEW_BINARY_V99")
                    self.assertFalse(os.path.exists(checker.staged_dir))
        finally:
            server.shutdown()
            server.server_close()

    def test_sv04_key_rotation_rejects_old_key_and_non_ed25519_key(self):
        old_priv, _old_pub = _generate_signing_pair()
        new_priv, new_pub = _generate_signing_pair()
        payload = self._build_sample_zip({"SpeedView-linux-x64": b"NEW_BIN"})
        old_manifest, old_sig = _sign_manifest(old_priv, {"SpeedView-linux-x64.zip": payload})
        new_manifest, new_sig = _sign_manifest(new_priv, {"SpeedView-linux-x64.zip": payload})

        checker = UpdateChecker(
            allow_insecure_http=True,
            trusted_hosts=("127.0.0.1",),
            trusted_public_key_pem=new_pub,
        )
        checker.latest_version = "2.0.0"
        checker.manifest_url = "http://127.0.0.1:9999/SpeedView-checksums.sha256"
        checker.signature_url = "http://127.0.0.1:9999/SpeedView-checksums.sha256.sig"
        with tempfile.TemporaryDirectory() as td:
            pkg = os.path.join(td, "SpeedView-linux-x64.zip")
            with open(pkg, "wb") as f:
                f.write(payload)
            sha = hashlib.sha256(payload).hexdigest()

            # Old key signature must be rejected once pinned key rotated to new_pub
            with patch.object(checker, "_download_small_trusted_bytes", side_effect=[old_manifest, old_sig]):
                with self.assertRaises(SignatureVerificationError):
                    checker._verify_downloaded_artifact(pkg, sha, "SpeedView-linux-x64.zip")

            # New key signature must verify cleanly
            with patch.object(checker, "_download_small_trusted_bytes", side_effect=[new_manifest, new_sig]):
                checker._verify_downloaded_artifact(pkg, sha, "SpeedView-linux-x64.zip")

        with self.assertRaises(SignatureVerificationError):
            _verify_ed25519_signature("-----BEGIN PUBLIC KEY-----\nINVALID\n-----END PUBLIC KEY-----", b"m", new_sig)

    def test_sv04_redirect_loop_limit_and_multi_hop_untrusted_rejection(self):
        from speedview.update.updater import UpdateSecurityError

        checker = UpdateChecker()

        class _RedirectResp:
            def __init__(self, status_code, location=None):
                self.status_code = status_code
                self.headers = {"Location": location} if location is not None else {}

            def close(self):
                pass

        # 1. Self-loop redirect A -> B -> A must raise UpdateSecurityError
        seq_loop = [
            _RedirectResp(302, "https://objects.githubusercontent.com/hop1.zip"),
            _RedirectResp(302, "https://github.com/zikani/speedview/releases/download/v1.1/app.zip"),
        ]
        with patch("speedview.update.updater.requests.get", side_effect=seq_loop):
            with self.assertRaises(UpdateSecurityError):
                checker._safe_get("https://github.com/zikani/speedview/releases/download/v1.1/app.zip")

        # 2. Multi-hop trusted -> trusted -> untrusted rejected cleanly
        seq_untrusted = [
            _RedirectResp(302, "https://objects.githubusercontent.com/hop1.zip"),
            _RedirectResp(307, "https://attacker.evil.example/app.zip"),
        ]
        with patch("speedview.update.updater.requests.get", side_effect=seq_untrusted):
            with self.assertRaises(UntrustedOriginError):
                checker._safe_get("https://github.com/zikani/speedview/releases/download/v1.1/app.zip")

        # 3. Exceeding max_redirects across distinct trusted hops rejected cleanly
        seq_many = [
            _RedirectResp(302, f"https://objects.githubusercontent.com/hop{i}.zip")
            for i in range(1, 5)
        ]
        with patch("speedview.update.updater.requests.get", side_effect=seq_many):
            with self.assertRaises(UntrustedOriginError):
                checker._safe_get(
                    "https://github.com/zikani/speedview/releases/download/v1.1/app.zip",
                    max_redirects=2,
                )

    def test_sv04_adversarial_archive_traversal_variants_and_total_uncompressed_quota(self):
        checker = UpdateChecker()
        archive_errors = (ArchiveQuotaError, ArchiveFormatError, UnsafeAssetPathError)
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = os.path.join(tmpdir, "out")
            os.makedirs(dest, exist_ok=True)

            bad_entries = [
                ("dir/../../escape.txt", b"x"),
                ("dir\\..\\evil.txt", b"x"),
                ("/etc/passwd", b"x"),
                ("C:evil.exe", b"x"),
            ]
            for idx, (entry_name, content) in enumerate(bad_entries):
                zpath = os.path.join(tmpdir, f"adv_{idx}.zip")
                with zipfile.ZipFile(zpath, "w") as zf:
                    zf.writestr(entry_name, content)
                with self.assertRaises(archive_errors, msg=f"Should reject {entry_name!r}"):
                    checker._safe_extract_zip(zpath, dest)

            # Encrypted entry flagged as ArchiveFormatError
            z_enc = os.path.join(tmpdir, "enc.zip")
            with zipfile.ZipFile(z_enc, "w") as zf:
                zf.writestr("secret.bin", b"abc")
            orig_infolist = zipfile.ZipFile.infolist

            def _enc_infolist(zf_self):
                infos = orig_infolist(zf_self)
                for info in infos:
                    info.flag_bits |= 0x1
                return infos

            with patch.object(zipfile.ZipFile, "infolist", new=_enc_infolist):
                with self.assertRaises(ArchiveFormatError):
                    checker._safe_extract_zip(z_enc, dest)

            # Cumulative uncompressed quota enforcement across small entries
            z_total = os.path.join(tmpdir, "total.zip")
            with zipfile.ZipFile(z_total, "w") as zf:
                for i in range(5):
                    zf.writestr(f"part_{i}.bin", b"X" * 300)
            with self.assertRaises(ArchiveQuotaError):
                checker._safe_extract_zip(
                    z_total,
                    dest,
                    max_entries=20,
                    max_entry_bytes=500,
                    max_uncompressed_bytes=1000,
                )


if __name__ == "__main__":
    unittest.main()
