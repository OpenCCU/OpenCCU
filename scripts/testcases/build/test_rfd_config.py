#!/usr/bin/env python3
"""The configuration S61rfd creates for rfd.

A RF module connected via HB-RF-ETH can become unreachable while rfd runs. rfd
gets the file with the connection state of the board to notice that
(OpenCCU/OpenCCU#4869). The tests run init() of the init script with simulated
devices, and cover the setups which must not change as well.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
RFD = ROOT / "buildroot-external/overlay/RFD/etc"
S61 = RFD / "init.d/S61rfd"

# the shell of the image is BusyBox ash; the init script needs [[ ]], so fall
# back to bash where it is missing
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["bash"]


class ConnectionStateFileTest(unittest.TestCase):
    """The connection state of the HB-RF-ETH in /var/etc/rfd.conf."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rfd-config-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for path in ("config", "varetc", "sys"):
            (self.root / path).mkdir()
        self.state = self.root / "sys/is_connected"
        self.state.write_text("1\n")
        self.user_conf = self.root / "config/rfd.conf"
        self.entry = f"ConnectionStateFile = {self.state}"

    def init(self, devtype, dev="RPI-RF-MOD"):
        """Run init(); returns the lines of the configuration for rfd."""
        source = S61.read_text()
        functions = source[source.index("init() {"):source.index("\nwaitStartupComplete() {")]
        # a regular file takes the place of the character device
        functions = functions.replace("[[ -c /dev/mmd_bidcos ]]", "[[ -n 1 ]]")
        functions = functions.replace("/etc/config/", f"{self.root}/config/")
        functions = functions.replace("/var/etc/", f"{self.root}/varetc/")
        script = (f"CFG_TEMPLATE_DIR={RFD}/config_templates\n"
                  f"HB_RF_ETH_STATE={self.state}\n"
                  f"HM_HMRF_DEV={dev}\nHM_HMRF_DEVTYPE='{devtype}'\n"
                  f"{functions}\ninit\n")
        subprocess.run([*SHELL, "-c", script], check=True, timeout=30)
        return (self.root / "varetc/rfd.conf").read_text().splitlines()

    def test_module_behind_a_hb_rf_eth(self):
        lines = self.init("HB-RF-ETH@192.0.2.1")
        self.assertEqual(lines[lines.index("[Interface 0]") + 1], self.entry)
        self.assertEqual(lines.count(self.entry), 1)

    def test_configuration_of_the_user_is_not_changed(self):
        for _ in range(2):
            lines = self.init("HB-RF-ETH@192.0.2.1")
        self.assertEqual(lines.count(self.entry), 1)
        self.assertNotIn("ConnectionStateFile", self.user_conf.read_text())

    def test_only_the_local_module_gets_the_entry(self):
        shutil.copy(RFD / "config_templates/rfd.conf", self.user_conf)
        with self.user_conf.open("a") as conf:
            conf.write("\n[Interface 1]\nType = HMLGW2\nSerial Number = ABC0000001\n")
        lines = self.init("HB-RF-ETH@192.0.2.1")
        self.assertEqual(lines.count(self.entry), 1)
        self.assertLess(lines.index(self.entry), lines.index("[Interface 1]"))

    def test_own_setting_of_the_user_is_kept(self):
        shutil.copy(RFD / "config_templates/rfd.conf", self.user_conf)
        text = self.user_conf.read_text()
        self.user_conf.write_text(text.replace(
            "[Interface 0]\n", "[Interface 0]\nConnectionStateFile = /tmp/own\n"))
        lines = self.init("HB-RF-ETH@192.0.2.1")
        self.assertEqual([line for line in lines if "ConnectionStateFile" in line],
                         ["ConnectionStateFile = /tmp/own"])

    def test_setting_of_another_interface_does_not_count(self):
        section = "\n[Interface 1]\nType = CCU2\nConnectionStateFile = /tmp/own\n"
        template = (RFD / "config_templates/rfd.conf").read_text()
        for conf in (template + section, section + "\n" + template):
            with self.subTest(first=conf.index("[Interface 1]") < conf.index("[Interface 0]")):
                self.user_conf.write_text(conf)
                lines = self.init("HB-RF-ETH@192.0.2.1")
                self.assertEqual(lines[lines.index("[Interface 0]") + 1], self.entry)
                self.assertEqual(lines.count("ConnectionStateFile = /tmp/own"), 1)

    def test_module_connected_otherwise(self):
        for devtype in ("GPIO", "GPIO@fe201000.serial", "HB-RF-USB-2@usb-1.2", ""):
            with self.subTest(devtype=devtype):
                self.assertNotIn(self.entry, self.init(devtype))

    def test_without_the_driver(self):
        self.state.unlink()
        self.assertNotIn(self.entry, self.init("HB-RF-ETH@192.0.2.1"))

    def test_without_a_local_module(self):
        self.assertNotIn(self.entry, self.init("", dev=""))


if __name__ == "__main__":
    unittest.main()
