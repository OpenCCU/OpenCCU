#!/usr/bin/env python3
"""Check that monit runs the internet check itself.

The check used to be run by hss_led while monit only looked for the status
file, so that both waiting times added up (OpenCCU/OpenCCU#3164). While the
check is switched off, monit runs nothing at all.
"""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "buildroot-external/overlay"
MONITRCS = [OVERLAY / variant / "etc/monitrc"
            for variant in ("base-openccu", "base-openccu_lxc", "base-openccu_oci")]
SCRIPT = OVERLAY / "base/bin/checkInternet"


def internet_block(text):
    """The lines of the 'check program internetCheck' block without comments."""
    match = re.search(r"^check program internetCheck .*?(?=^check |\Z)", text, re.S | re.M)
    return [line.strip() for line in match.group(0).splitlines()
            if line.strip() and not line.lstrip().startswith("#")] if match else []


class MonitInternetTest(unittest.TestCase):
    def test_monit_runs_the_check(self):
        for monitrc in MONITRCS:
            with self.subTest(monitrc=str(monitrc.relative_to(ROOT))):
                block = internet_block(monitrc.read_text())
                self.assertEqual(block[:1], ['check program internetCheck with path "/bin/checkInternet"'])
                # not with every monit cycle (13 seconds)
                self.assertIn('every "* * * * *"', block)
                self.assertIn("if status != 0 for 5 cycles then", block)

    def test_switched_off_check_is_not_run(self):
        for monitrc in MONITRCS:
            with self.subTest(monitrc=str(monitrc.relative_to(ROOT))):
                text = monitrc.read_text()
                self.assertIn("depends on internetCheckEnabled", internet_block(text))
                # tested by monit itself, without a program
                self.assertIn('\ncheck file internetCheckEnabled with path "/etc/config/internetCheckDisabled"\n'
                              "    group system\n"
                              "    if exist then unmonitor\n", text)


class CheckInternetTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.status = self.tmp / "status/hasInternet"
        self.status.parent.mkdir()
        self.disabled = self.tmp / "internetCheckDisabled"
        self.script = self.tmp / "checkInternet"
        # "timeout" stands for all three ways to test the connection
        self.script.write_text(SCRIPT.read_text()
                               .replace("/etc/config", str(self.tmp))
                               .replace("/var/status", str(self.status.parent))
                               .replace("/usr/bin/timeout", f"{self.tmp}/timeout"))
        timeout = self.tmp / "timeout"
        timeout.write_text(f"#!/bin/sh\necho \"$2\" >>{self.tmp}/tests\n[ -n \"$ONLINE\" ]\n")
        timeout.chmod(0o755)

    def check(self, online):
        """Run the script, return its exit code and the number of tests."""
        (self.tmp / "tests").write_text("")
        env = {"PATH": os.environ["PATH"], "ONLINE": "1" if online else ""}
        result = subprocess.run(["busybox", "sh", str(self.script)], env=env, capture_output=True,
                                text=True, timeout=20, check=False)
        self.assertEqual(result.stderr, "")
        return result.returncode, len((self.tmp / "tests").read_text().splitlines())

    def test_status_file_follows_the_connection(self):
        self.assertEqual(self.check(online=True), (0, 1))
        self.assertTrue(self.status.exists())
        self.assertEqual(self.check(online=False), (1, 3))
        self.assertFalse(self.status.exists())

    def test_switched_off_check_always_succeeds(self):
        self.disabled.touch()
        self.assertEqual(self.check(online=False), (0, 0))
        self.assertTrue(self.status.exists())


if __name__ == "__main__":
    unittest.main()
