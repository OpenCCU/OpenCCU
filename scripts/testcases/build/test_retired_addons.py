#!/usr/bin/env python3
"""Addons whose functions are part of the firmware (/etc/retired_addons).

S55InitAddons removes such an addon before the addons are initialized and
install_addon refuses to install it (exit code 107) (OpenCCU/OpenCCU#4882).
The tests run both with the list of the overlay, whose paths are moved into a
temporary root.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "buildroot-external/overlay/base"
LIST = OVERLAY / "etc/retired_addons"
S55 = OVERLAY / "etc/init.d/S55InitAddons"
INSTALL = OVERLAY / "bin/install_addon"

# the shell of the image is BusyBox ash; the scripts need [[ ]], so fall back
# to bash where it is missing
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["bash"]

FAKES = """
logger() { echo "logger $*" >>"$CALLS"; }
"""

JP = "jp-hb-devices-addon"
PRINT = "programmedrucken"
TM = "hb-tm-devices-addon"
TM_JP = "hb-tm-jp-addon-reduced"


def part(source, begin, end):
    """The text of source from begin up to (without) end."""
    first = source.index(begin)
    return source[first:source.index(end, first)]


def entries():
    """The lines of the list without comments: name, marker, keep, paths."""
    result = {}
    for line in LIST.read_text().splitlines():
        fields = line.split()
        if fields and not fields[0].startswith("#"):
            result[fields[0]] = (fields[1], fields[2], fields[3:])
    return result


class RetiredAddonsListTest(unittest.TestCase):
    """The list itself."""

    def test_entries(self):
        found = entries()
        self.assertEqual(set(found), {JP, PRINT, TM, TM_JP})
        for name, (marker, keep, paths) in found.items():
            self.assertTrue(marker.startswith("/"), name)
            self.assertTrue(keep == "-" or re.fullmatch(r"[^/:]+:[^/:]+", keep), name)
            self.assertTrue(paths, name)
            for path in paths:
                self.assertTrue(path.startswith("/usr/local/"), path)
            self.assertIn("/usr/local/etc/config/rc.d/" + name, paths)

    def test_print_view_marker(self):
        """The print view of OpenCCU-Base#484 marks the addon hm-print."""
        self.assertEqual(entries()[PRINT][0], "/www/webui/js/common/print.js")

    def test_tm_addon_markers(self):
        """The addons of TomMajor are marked by a device description they also link."""
        self.assertEqual(entries()[TM][0], "/firmware/rftypes/hb-uni-sensor1.xml")
        self.assertEqual(entries()[TM_JP][0], "/firmware/rftypes/hb-dis-ep-42bw_e_v1_0.xml")
        # the script helper of the ePaper display is used by scripts of the user
        self.assertNotIn("/usr/local/addons/epaper42.tcl", entries()[TM_JP][2])


class RetiredAddonsTest(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="retired-addons-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = self.root / "calls"
        self.list = self.root / "retired_addons"
        # the list with its absolute paths moved into the temporary root
        self.list.write_text(re.sub(r"(?<=\s)/", str(self.root) + "/", LIST.read_text()))

    def path(self, path):
        return self.root / path.lstrip("/")

    def create(self, path, text="x"):
        file = self.path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        return file

    def firmware(self, name):
        self.create(entries()[name][0])

    def install_jp(self, customized=False):
        self.create("/usr/local/etc/config/rc.d/" + JP)
        self.create("/usr/local/addons/" + JP + "/bin/patch.sh")
        self.create("/usr/local/addons/" + JP + "-new/update_script")
        www = self.path("/usr/local/etc/config/addons/www/" + JP)
        www.parent.mkdir(parents=True, exist_ok=True)
        www.symlink_to(self.path("/usr/local/addons/" + JP + "/www"))
        if customized:
            self.create("/usr/local/addons/" + JP + "/customized_firmware/HB-OWN.XML")

    def install_tm(self, customized=False):
        self.create("/usr/local/etc/config/rc.d/" + TM)
        self.create("/usr/local/addons/" + TM + "/firmware/rftypes/hb-uni-sensor1.xml")
        self.create("/usr/local/addons/" + TM + "/customized_firmware/readme.txt")
        www = self.path("/usr/local/etc/config/addons/www/" + TM)
        www.parent.mkdir(parents=True, exist_ok=True)
        www.symlink_to(self.path("/usr/local/addons/" + TM))
        if customized:
            self.create("/usr/local/addons/" + TM + "/customized_firmware/hb-uni-sensor2.xml")

    def install_tm_jp(self):
        self.create("/usr/local/etc/config/rc.d/" + TM_JP)
        self.create("/usr/local/addons/" + TM_JP + "/patchworker")
        self.create("/usr/local/addons/epaper42.tcl")
        www = self.path("/usr/local/etc/config/addons/www/" + TM_JP)
        www.parent.mkdir(parents=True, exist_ok=True)
        www.symlink_to(self.path("/usr/local/addons/" + TM_JP))

    def install_print(self):
        self.create("/usr/local/etc/config/rc.d/" + PRINT)
        self.create("/usr/local/etc/config/addons/www/print/functions.js")
        self.create("/usr/local/etc/config/addons/print/VERSION")

    def run_script(self, script, env=None):
        script = script.replace("/etc/retired_addons", str(self.list))
        path = self.root / "script.sh"
        path.write_text(script)
        return subprocess.run([*SHELL, str(path)], capture_output=True, text=True, timeout=20,
                              env=dict(os.environ, CALLS=str(self.calls), **(env or {})))

    def retire(self):
        function = part(S55.read_text(), "retireIntegratedAddons() {", "\nstart() {")
        result = self.run_script(FAKES + function + "\nretireIntegratedAddons\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def logged(self):
        return self.calls.read_text() if self.calls.exists() else ""

    def remaining(self):
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*")
                      if path.relative_to(self.root).parts[0] == "usr")

    def test_print_addon_is_removed(self):
        self.firmware(PRINT)
        self.install_print()
        self.assertEqual(self.retire(), PRINT + " removed (part of the firmware), ")
        self.assertEqual(self.remaining(), ["usr", "usr/local", "usr/local/etc", "usr/local/etc/config",
                                            "usr/local/etc/config/addons", "usr/local/etc/config/addons/www",
                                            "usr/local/etc/config/rc.d"])
        self.assertIn(PRINT + " removed: its functions are part of the firmware", self.logged())

    def test_print_addon_is_kept_without_the_print_view(self):
        self.install_print()
        self.assertEqual(self.retire(), "")
        self.assertTrue(self.path("/usr/local/etc/config/rc.d/" + PRINT).exists())
        self.assertEqual(self.logged(), "")

    def test_marker_linked_by_the_addon_keeps_it(self):
        self.install_print()
        marker = self.path(entries()[PRINT][0])
        marker.parent.mkdir(parents=True)
        marker.symlink_to(self.path("/usr/local/etc/config/addons/www/print/functions.js"))
        self.assertEqual(self.retire(), "")
        self.assertTrue(self.path("/usr/local/etc/config/rc.d/" + PRINT).exists())

    def test_nothing_to_do_without_the_addon(self):
        self.firmware(PRINT)
        self.firmware(JP)
        self.assertEqual(self.retire(), "")
        self.assertEqual(self.logged(), "")

    def test_jp_addon_is_removed(self):
        self.firmware(JP)
        self.install_jp()
        self.assertEqual(self.retire(), JP + " removed (part of the firmware), ")
        self.assertFalse(os.path.lexists(self.path("/usr/local/etc/config/addons/www/" + JP)))
        self.assertFalse(self.path("/usr/local/addons/" + JP).exists())
        self.assertFalse(self.path("/usr/local/addons/" + JP + "-new").exists())
        self.assertFalse(self.path("/usr/local/etc/config/rc.d/" + JP).exists())

    def test_jp_addon_keeps_customized_device_descriptions(self):
        self.firmware(JP)
        self.install_jp(customized=True)
        self.retire()
        self.assertEqual(sorted(p.name for p in self.path("/usr/local/addons/" + JP).iterdir()),
                         ["customized_firmware"])
        self.assertTrue(self.path("/usr/local/addons/" + JP + "/customized_firmware/HB-OWN.XML").exists())
        self.assertFalse(self.path("/usr/local/etc/config/rc.d/" + JP).exists())

    def test_tm_addon_is_removed(self):
        self.firmware(TM)
        self.install_tm()
        self.assertEqual(self.retire(), TM + " removed (part of the firmware), ")
        self.assertFalse(os.path.lexists(self.path("/usr/local/etc/config/addons/www/" + TM)))
        self.assertFalse(self.path("/usr/local/addons/" + TM).exists())
        self.assertFalse(self.path("/usr/local/etc/config/rc.d/" + TM).exists())

    def test_tm_addon_keeps_customized_device_descriptions(self):
        self.firmware(TM)
        self.install_tm(customized=True)
        self.retire()
        self.assertEqual(sorted(p.name for p in self.path("/usr/local/addons/" + TM).iterdir()),
                         ["customized_firmware"])
        self.assertTrue(self.path("/usr/local/addons/" + TM + "/customized_firmware/hb-uni-sensor2.xml").exists())
        self.assertFalse(self.path("/usr/local/etc/config/rc.d/" + TM).exists())

    def test_tm_addon_is_kept_with_its_own_device_description(self):
        """On a firmware without the device, the addon links the marker itself."""
        self.install_tm()
        marker = self.path(entries()[TM][0])
        marker.parent.mkdir(parents=True)
        marker.symlink_to(self.path("/usr/local/addons/" + TM + "/firmware/rftypes/hb-uni-sensor1.xml"))
        self.assertEqual(self.retire(), "")
        self.assertTrue(self.path("/usr/local/etc/config/rc.d/" + TM).exists())

    def test_tm_jp_addon_is_removed_but_keeps_the_script_helper(self):
        self.firmware(TM_JP)
        self.install_tm_jp()
        self.assertEqual(self.retire(), TM_JP + " removed (part of the firmware), ")
        self.assertFalse(os.path.lexists(self.path("/usr/local/etc/config/addons/www/" + TM_JP)))
        self.assertFalse(self.path("/usr/local/addons/" + TM_JP).exists())
        self.assertFalse(self.path("/usr/local/etc/config/rc.d/" + TM_JP).exists())
        self.assertTrue(self.path("/usr/local/addons/epaper42.tcl").exists())

    def test_both_addons_are_removed(self):
        self.firmware(JP)
        self.firmware(PRINT)
        self.install_jp()
        self.install_print()
        self.assertEqual(self.retire(), JP + " removed (part of the firmware), "
                         + PRINT + " removed (part of the firmware), ")

    def test_without_the_list_nothing_happens(self):
        self.firmware(PRINT)
        self.install_print()
        self.list.unlink()
        self.assertEqual(self.retire(), "")
        self.assertTrue(self.path("/usr/local/etc/config/rc.d/" + PRINT).exists())

    def install(self, name):
        """The check of install_addon for an archive with rc.d/<name>."""
        updatedir = self.root / "update"
        (updatedir / "rc.d").mkdir(parents=True)
        (updatedir / "rc.d" / name).write_text("x")
        check = part(INSTALL.read_text(), "# an addon whose functions are part of the firmware",
                     "# perform addon install")
        return self.run_script(check + "\nexit 0\n", {"UPDATEDIR": str(updatedir)}).returncode

    def test_install_is_refused(self):
        self.firmware(PRINT)
        self.firmware(JP)
        self.firmware(TM)
        self.firmware(TM_JP)
        self.assertEqual(self.install(PRINT), 107)
        self.assertEqual(self.install(JP), 107)
        self.assertEqual(self.install(TM), 107)
        self.assertEqual(self.install(TM_JP), 107)

    def test_install_without_the_firmware_functions(self):
        self.assertEqual(self.install(PRINT), 0)

    def test_install_of_another_addon(self):
        self.firmware(PRINT)
        self.assertEqual(self.install("cuxd"), 0)


if __name__ == "__main__":
    unittest.main()
