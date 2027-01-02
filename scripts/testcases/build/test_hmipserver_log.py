#!/usr/bin/env python3
"""The log levels S62HMServer sets for the HmIP server.

The WebUI reads the progress of firmware transfers to devices from the log of
the HmIP server (OpenCCU/OpenCCU-Base#573). The loggers with these messages
keep their levels, all others get the one set in the WebUI. The tests run
init() of the init script with a configuration in a temporary directory.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[3]
ETC = ROOT / "buildroot-external/overlay/base/etc"
S62 = ETC / "init.d/S62HMServer"

# the shell of the image is BusyBox ash; the init script needs [[ ]], so fall
# back to bash where it is missing
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["bash"]

TRANSFER = "de.eq3.cbcs.server.core.otau"
HANDLER = f"{TRANSFER}.handler"


class LogLevelTest(unittest.TestCase):
    """The loggers in /var/etc/log4j2.xml."""

    def levels(self, syslog):
        """Run the log settings of init(); returns the level of each logger."""
        source = S62.read_text()
        start = source.index("  # create a log4j2.xml config file")
        end = source.index("  # if the userfs is located on a non-mmc device")
        with tempfile.TemporaryDirectory(prefix="hmipserver-log-") as temp:
            root = Path(temp)
            (root / "varetc").mkdir()
            shutil.copy(ETC / "config_templates/log4j2.xml", root)
            (root / "syslog").write_text(syslog)
            part = source[start:end]
            # relative paths: the ones of the checkout and of the temporary
            # directory may contain spaces
            part = part.replace("/var/etc/", "varetc/")
            part = part.replace("/etc/config/syslog", "./syslog")
            script = f"CFG_TEMPLATE_DIR=.\nLOGLEVEL_HMIP=error\n{part}"
            subprocess.run([*SHELL, "-c", script], cwd=root, check=True, timeout=30)
            loggers = ET.parse(root / "varetc/log4j2.xml").getroot().find("Loggers")
        return {logger.get("name", "root"): logger.get("level") for logger in loggers}

    def check(self, syslog, level, transfer, handler):
        levels = self.levels(syslog)
        self.assertEqual(levels.pop(TRANSFER), transfer)
        self.assertEqual(levels.pop(HANDLER), handler)
        self.assertEqual(levels, dict.fromkeys(["de.eq3", "org", "com", "root"], level))

    def test_transfer_loggers_keep_their_levels(self):
        for level in ("ERROR", "WARN", "INFO"):
            with self.subTest(level=level):
                self.check(f"LOGLEVEL_HMIP={level}\n", level.lower(), "info", "debug")

    def test_default_without_a_setting(self):
        self.check("", "error", "info", "debug")

    def test_more_detailed_levels_apply_to_all(self):
        for level in ("DEBUG", "TRACE"):
            with self.subTest(level=level):
                self.check(f"LOGLEVEL_HMIP={level}\n", level.lower(), level.lower(), level.lower())

    def test_with_an_external_syslog_server(self):
        self.check("LOGHOST=192.0.2.1\nLOGLEVEL_HMIP=ERROR\n", "error", "info", "debug")


if __name__ == "__main__":
    unittest.main()
