#!/usr/bin/env python3
"""Check that a firmware update overwriting the bootfs keeps the user files.

The helper functions backup_bootfs_files and restore_bootfs_files of
fwinstall.sh are run against a plain directory instead of the bootfs, with a
fake mount that only records its calls. The flashing of the bootfs is
simulated by emptying that directory and putting the files of the new image
into it.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
FWINSTALL = (ROOT / "buildroot-external/package/recovery-system/external/"
             "overlay/base/bin/fwinstall.sh")


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class FwinstallBootfsPreserveTest(unittest.TestCase):
    SHELL = ["bash"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fwinstall-bootfs-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        # the functions of fwinstall.sh without its main body
        script = FWINSTALL.read_text().split("# main body starts here")[0]
        self.funcs = self.root / "fw-funcs.sh"
        self.funcs.write_text(script)
        self.bootfs = self.root / "bootfs"
        self.bootfs.mkdir()
        self.backup = self.root / "backup"
        self.backup.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.mount_log = self.root / "mount.log"
        self.mount_log.touch()
        # fake mount: records its arguments, fails if mount.fail exists
        mount = self.bin / "mount"
        mount.write_text(
            '#!/bin/sh\n'
            f'echo "$*" >>{self.mount_log}\n'
            f'[ ! -e {self.root / "mount.fail"} ]\n')
        mount.chmod(0o755)
        self.env = dict(os.environ,
                        PATH=str(self.bin) + ":" + os.environ["PATH"])

    def update(self, old, new, backup=None):
        """Run a bootfs update from the files `old` to the files `new`
        (name -> content) and return the result of the shell."""
        for name, content in old.items():
            (self.bootfs / name).write_text(content)
        new_dir = self.root / "new"
        new_dir.mkdir()
        for name, content in new.items():
            (new_dir / name).write_text(content)
        cmd = ('. "$0"\n'
               # BusyBox ash may run its own mount applet before the PATH,
               # so call the fake by its path from a function
               f'mount() {{ "{self.bin / "mount"}" "$@"; }}\n'
               'BOOTFS_MNT="$1"; BOOTFS_BACKUP_DIR="$2"\n'
               'backup_bootfs_files\n'
               # the new image replaces the whole bootfs
               'rm -rf "${BOOTFS_MNT}"; cp -r "$3" "${BOOTFS_MNT}"\n'
               'restore_bootfs_files\n'
               'echo "BACKUPS=[${BOOTFS_BACKUPS}]"\n')
        args = [cmd, str(self.funcs), str(self.bootfs),
                str(backup or self.backup), str(new_dir)]
        return subprocess.run(self.SHELL + ["-c"] + args, env=self.env,
                              capture_output=True, text=True)

    def files(self):
        return {p.name: p.read_text() for p in self.bootfs.iterdir()}

    def test_keeps_both_files_if_the_new_image_has_none(self):
        result = self.update(
            {"config.txt": "old\n", "extraconfig.txt": "dtparam=x\n",
             "bootEnv.txt": "gpio_button=GPIO3\n"},
            {"config.txt": "new\n"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.files(), {
            "config.txt": "new\n", "extraconfig.txt": "dtparam=x\n",
            "bootEnv.txt": "gpio_button=GPIO3\n"})
        self.assertIn("Restoring extraconfig.txt... OK", result.stdout)
        self.assertIn("Restoring bootEnv.txt... OK", result.stdout)
        self.assertEqual(list(self.backup.iterdir()), [])
        self.assertIn("BACKUPS=[]", result.stdout)
        # the bootfs is made writable for each file and read-only again
        self.assertEqual(self.mount_log.read_text().splitlines(), [
            f"-o remount,rw {self.bootfs}", f"-o remount,ro {self.bootfs}",
        ] * 2)

    def test_keeps_the_bootenv_shipped_with_the_new_image(self):
        result = self.update(
            {"extraconfig.txt": "dtparam=x\n",
             "bootEnv.txt": "overlays=rpi-rf-mod\ngpio_button=61\n"},
            {"bootEnv.txt": "overlays=rpi-rf-mod new\n"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.files(), {
            "extraconfig.txt": "dtparam=x\n",
            "bootEnv.txt": "overlays=rpi-rf-mod new\n"})
        self.assertIn("new bootfs ships its own bootEnv.txt, previous one "
                      "not restored", result.stdout)
        self.assertEqual(list(self.backup.iterdir()), [])

    def test_extraconfig_is_restored_even_if_the_new_image_has_one(self):
        result = self.update({"extraconfig.txt": "dtparam=x\n"},
                             {"extraconfig.txt": "\n"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.files(), {"extraconfig.txt": "dtparam=x\n"})

    def test_nothing_to_preserve(self):
        result = self.update({"config.txt": "old\n"}, {"config.txt": "new\n"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.files(), {"config.txt": "new\n"})
        self.assertIn("no extraconfig.txt found on bootfs", result.stdout)
        self.assertIn("no bootEnv.txt found on bootfs", result.stdout)
        self.assertEqual(self.mount_log.read_text(), "")

    def test_failed_restore_keeps_the_backup_and_bootfs_read_only(self):
        (self.root / "mount.fail").touch()
        result = self.update({"bootEnv.txt": "gpio_button=GPIO3\n"}, {})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARNING: restore of bootEnv.txt failed, backup "
                      f"remains at {self.backup}/bootEnv.txt.bak",
                      result.stdout)
        self.assertEqual((self.backup / "bootEnv.txt.bak").read_text(),
                         "gpio_button=GPIO3\n")
        self.assertEqual(self.files(), {})
        self.assertEqual(self.mount_log.read_text().splitlines(), [
            f"-o remount,rw {self.bootfs}", f"-o remount,ro {self.bootfs}"])

    def test_failed_backup_is_not_restored(self):
        # cp fails for a backup directory that does not exist, also as root
        result = self.update({"bootEnv.txt": "gpio_button=GPIO3\n"}, {},
                             backup=self.root / "missing")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARNING: backup of bootEnv.txt failed", result.stdout)
        self.assertEqual(self.files(), {})
        self.assertEqual(self.mount_log.read_text(), "")


@unittest.skipUnless(shutil.which("busybox"), "busybox is required")
class FwinstallBootfsPreserveAshTest(FwinstallBootfsPreserveTest):
    """The same with the ash of BusyBox, the shell of the recovery system."""
    SHELL = ["busybox", "sh"]


if __name__ == "__main__":
    unittest.main()
