import os
import subprocess
import sys
import tempfile
import unittest
import zipfile

from speedview.update.updater import UpdateChecker


class TestUpdaterInstallation(unittest.TestCase):
    def test_onedir_upgrade_removes_stale_files_and_preserves_uninstaller_and_manifest(self):
        with tempfile.TemporaryDirectory() as workdir:
            zip_path = os.path.join(workdir, "SpeedView-windows-x64.zip")
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("SpeedView/SpeedView.exe", b"EXE_V2")
                zf.writestr("SpeedView/_internal/qt_core.dll", b"DLL_V2")

            install_dir = os.path.join(workdir, "Program Files", "SpeedView & Monitor")
            os.makedirs(os.path.join(install_dir, "_internal"), exist_ok=True)
            with open(os.path.join(install_dir, "SpeedView.exe"), "wb") as f:
                f.write(b"EXE_V1")
            with open(os.path.join(install_dir, "_internal", "qt_core.dll"), "wb") as f:
                f.write(b"DLL_V1")
            with open(os.path.join(install_dir, "_internal", "obsolete_v1.dll"), "wb") as f:
                f.write(b"STALE")
            with open(os.path.join(install_dir, "unins000.exe"), "wb") as f:
                f.write(b"KEEP_UNINS")
            with open(os.path.join(install_dir, ".speedview-manifest.json"), "wb") as f:
                f.write(b'{"app": "SpeedView"}')

            checker = UpdateChecker()
            staged = os.path.join(workdir, "staged", "SpeedView-windows-x64.zip")
            os.makedirs(os.path.dirname(staged), exist_ok=True)
            with open(zip_path, "rb") as src, open(staged, "wb") as dst:
                dst.write(src.read())

            self.assertTrue(
                checker.install_update(
                    staged,
                    target_path=os.path.join(install_dir, "SpeedView.exe"),
                    restart=False,
                    launch_script=True,
                    wait_pid=0,
                )
            )
            checker.last_helper_process.wait(timeout=5)
            self.assertEqual(checker.last_helper_process.returncode, 0)

            with open(os.path.join(install_dir, "SpeedView.exe"), "rb") as f:
                self.assertEqual(f.read(), b"EXE_V2")
            with open(os.path.join(install_dir, "_internal", "qt_core.dll"), "rb") as f:
                self.assertEqual(f.read(), b"DLL_V2")
            self.assertFalse(os.path.exists(os.path.join(install_dir, "_internal", "obsolete_v1.dll")))
            self.assertTrue(os.path.isfile(os.path.join(install_dir, "unins000.exe")))
            self.assertTrue(os.path.isfile(os.path.join(install_dir, ".speedview-manifest.json")))

    def test_aborts_when_running_pid_never_exits_and_preserves_original_install(self):
        with tempfile.TemporaryDirectory() as workdir:
            src_dir = os.path.join(workdir, "staged")
            os.makedirs(src_dir, exist_ok=True)
            with open(os.path.join(src_dir, "SpeedView"), "wb") as f:
                f.write(b"NEW_BIN")

            target_dir = os.path.join(workdir, "install")
            os.makedirs(target_dir, exist_ok=True)
            with open(os.path.join(target_dir, "SpeedView"), "wb") as f:
                f.write(b"ORIG_BIN")

            checker = UpdateChecker()
            diag_log = os.path.join(workdir, "updater.log")
            helper = os.path.join(workdir, "helper.py")
            checker._create_python_updater_script(
                payload_path=src_dir,
                staged_root=src_dir,
                target_path=target_dir,
                pid=os.getpid(),  # Still alive until timeout!
                restart=False,
                wait_timeout=0.3,
                diagnostic_log=diag_log,
                helper_path=helper,
            )

            proc = subprocess.run([sys.executable, helper], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            with open(os.path.join(target_dir, "SpeedView"), "rb") as f:
                self.assertEqual(f.read(), b"ORIG_BIN")
            self.assertTrue(os.path.exists(src_dir))
            self.assertTrue(os.path.exists(diag_log))

    def test_rejects_payload_missing_expected_binary(self):
        with tempfile.TemporaryDirectory() as workdir:
            bad_zip = os.path.join(workdir, "SpeedView-linux-x64.zip")
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("README.txt", b"Not a binary")

            target_dir = os.path.join(workdir, "install")
            os.makedirs(target_dir, exist_ok=True)
            target_bin = os.path.join(target_dir, "SpeedView-linux-x64")
            with open(target_bin, "wb") as f:
                f.write(b"ORIG")

            checker = UpdateChecker()
            result = checker.install_update(
                bad_zip,
                target_path=target_bin,
                restart=False,
                launch_script=False,
                wait_pid=0,
            )
            self.assertFalse(result)
            with open(target_bin, "rb") as f:
                self.assertEqual(f.read(), b"ORIG")

    def test_rollback_restores_backup_when_replacement_fails(self):
        with tempfile.TemporaryDirectory() as workdir:
            src_dir = os.path.join(workdir, "src_pkg")
            os.makedirs(src_dir, exist_ok=True)
            with open(os.path.join(src_dir, "SpeedView"), "wb") as f:
                f.write(b"V2_NEW")

            target_dir = os.path.join(workdir, "target_pkg")
            os.makedirs(target_dir, exist_ok=True)
            with open(os.path.join(target_dir, "SpeedView"), "wb") as f:
                f.write(b"V1_WORKING")

            # Add an unreadable/broken symlink or read-only dir failure inside src_dir copy simulation
            # by forcing shutil.copy2 failure mid-copy cleanly via wrapper script
            checker = UpdateChecker()
            diag_log = os.path.join(workdir, "updater.log")
            helper = os.path.join(workdir, "helper.py")
            checker._create_python_updater_script(
                payload_path=src_dir,
                staged_root=src_dir,
                target_path=target_dir,
                pid=0,
                restart=False,
                diagnostic_log=diag_log,
                helper_path=helper,
            )

            # Inject a copy failure on SpeedView inside helper execution using python -c sitecustomize/mock
            wrapper = (
                "import shutil, runpy\n"
                "def _fail_copy(*a, **kw):\n"
                "    raise PermissionError('simulated locked file')\n"
                "shutil.copy2 = _fail_copy\n"
                f"runpy.run_path({helper!r}, run_name='__main__')\n"
            )
            proc = subprocess.run([sys.executable, "-c", wrapper], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            # Backup rollback must restore original V1_WORKING cleanly
            with open(os.path.join(target_dir, "SpeedView"), "rb") as f:
                self.assertEqual(f.read(), b"V1_WORKING")
            self.assertTrue(os.path.exists(src_dir))
            self.assertTrue(os.path.exists(diag_log))

    def test_source_zipball_install_with_spaces_in_target(self):
        with tempfile.TemporaryDirectory() as workdir:
            zipball = os.path.join(workdir, "src.zip")
            with zipfile.ZipFile(zipball, "w") as zf:
                zf.writestr("zikani-speedview-deadbeef/main.py", b"print('v9.9.9')\n")
                zf.writestr("zikani-speedview-deadbeef/speedview/__init__.py", b"__version__ = '9.9.9'\n")

            target_dir = os.path.join(workdir, "SpeedView $Test App")
            os.makedirs(target_dir, exist_ok=True)
            checker = UpdateChecker()
            ok = checker.install_update(
                zipball,
                target_path=target_dir,
                restart=False,
                launch_script=True,
                wait_pid=0,
            )
            self.assertTrue(ok)
            checker.last_helper_process.wait(timeout=5)
            self.assertEqual(checker.last_helper_process.returncode, 0)
            self.assertTrue(os.path.isfile(os.path.join(target_dir, "main.py")))

    def test_sv04_double_failure_during_swap_and_rollback_preserves_diagnostics_and_staging(self):
        with tempfile.TemporaryDirectory() as workdir:
            src_dir = os.path.join(workdir, "src_pkg")
            os.makedirs(os.path.join(src_dir, "_internal"), exist_ok=True)
            with open(os.path.join(src_dir, "SpeedView"), "wb") as f:
                f.write(b"V2_NEW")
            with open(os.path.join(src_dir, "_internal", "dep.dll"), "wb") as f:
                f.write(b"DLL2")

            target_dir = os.path.join(workdir, "target_pkg")
            os.makedirs(os.path.join(target_dir, "_internal"), exist_ok=True)
            with open(os.path.join(target_dir, "SpeedView"), "wb") as f:
                f.write(b"V1_WORKING")
            with open(os.path.join(target_dir, "_internal", "dep.dll"), "wb") as f:
                f.write(b"DLL1")

            checker = UpdateChecker()
            diag_log = os.path.join(workdir, "updater.log")
            helper = os.path.join(workdir, "helper.py")
            checker._create_python_updater_script(
                payload_path=src_dir,
                staged_root=src_dir,
                target_path=target_dir,
                pid=0,
                restart=False,
                diagnostic_log=diag_log,
                helper_path=helper,
            )

            # Force move to fail ONLY on restoring backup after backup succeeded (double failure)
            wrapper = (
                "import shutil, runpy\n"
                "orig_move = shutil.move\n"
                "calls = {'n': 0}\n"
                "def _flaky_move(src, dst, *a, **kw):\n"
                "    calls['n'] += 1\n"
                "    if calls['n'] >= 2:\n"
                "        raise PermissionError('simulated swap + rollback move failure')\n"
                "    return orig_move(src, dst, *a, **kw)\n"
                "shutil.move = _flaky_move\n"
                f"runpy.run_path({helper!r}, run_name='__main__')\n"
            )
            proc = subprocess.run([sys.executable, "-c", wrapper], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            # Staging must NOT be deleted on failure so recovery artifacts remain intact
            self.assertTrue(os.path.exists(src_dir))
            self.assertTrue(os.path.isfile(diag_log))
            with open(diag_log, "r", encoding="utf-8") as df:
                log_text = df.read()
            self.assertIn("rolling back", log_text.lower())

    def test_sv04_wait_pid_race_proceeds_once_target_process_exits_before_deadline(self):
        with tempfile.TemporaryDirectory() as workdir:
            src_dir = os.path.join(workdir, "src_pkg")
            os.makedirs(src_dir, exist_ok=True)
            with open(os.path.join(src_dir, "SpeedView"), "wb") as f:
                f.write(b"V2_AFTER_EXIT")

            target_dir = os.path.join(workdir, "target_pkg")
            os.makedirs(target_dir, exist_ok=True)
            with open(os.path.join(target_dir, "SpeedView"), "wb") as f:
                f.write(b"V1_BEFORE_EXIT")

            short_lived = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.35)"])
            try:
                checker = UpdateChecker()
                diag_log = os.path.join(workdir, "updater.log")
                helper = os.path.join(workdir, "helper.py")
                checker._create_python_updater_script(
                    payload_path=src_dir,
                    staged_root=src_dir,
                    target_path=target_dir,
                    pid=short_lived.pid,
                    restart=False,
                    wait_timeout=5.0,
                    diagnostic_log=diag_log,
                    helper_path=helper,
                )
                # Poll helper alongside short_lived so zombie gets reaped cleanly
                helper_proc = subprocess.Popen([sys.executable, helper])
                short_lived.wait(timeout=3)
                helper_proc.wait(timeout=8)
                self.assertEqual(helper_proc.returncode, 0)
                with open(os.path.join(target_dir, "SpeedView"), "rb") as f:
                    self.assertEqual(f.read(), b"V2_AFTER_EXIT")
            finally:
                if short_lived.poll() is None:
                    short_lived.kill()
                    short_lived.wait(timeout=2)


if __name__ == "__main__":
    unittest.main()
