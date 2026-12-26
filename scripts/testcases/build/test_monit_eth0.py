#!/usr/bin/env python3
"""Check that monit resumes watching eth0 after the link was lost.

eth0 and possible user-defined services depend on eth0LinkCheck. When that
check disabled its own monitoring on a lost link, all of them stayed
unmonitored until the next reboot (OpenCCU/OpenCCU#3222).
"""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "buildroot-external/overlay/base-openccu"
MONITRC = OVERLAY / "etc/monitrc"
SCRIPT = OVERLAY / "bin/checkLink.sh"


def block(kind, name):
    """The lines of a 'check <kind> <name>' block without comments."""
    match = re.search(rf"^check {kind} {name} .*?(?=^check |\Z)", MONITRC.read_text(), re.S | re.M)
    return [line.strip() for line in match.group(0).splitlines()
            if line.strip() and not line.lstrip().startswith("#")] if match else []


class MonitEth0Test(unittest.TestCase):
    def test_eth0_depends_on_the_link_check(self):
        self.assertIn("depends on eth0LinkCheck", block("network", "eth0"))

    def test_lost_link_does_not_end_the_monitoring(self):
        rules = [line for line in block("program", "eth0LinkCheck") if line.startswith("if ")]
        # without a rule for the failure monit would not skip the dependent checks
        self.assertEqual(len(rules), 1, rules)
        self.assertRegex(rules[0], r"^if status != 0 for 1 cycles then ")
        self.assertNotIn("unmonitor", rules[0])

    def test_timeout_is_longer_than_the_script_waits(self):
        check = block("program", "eth0LinkCheck")[0]
        self.assertIn('"/bin/checkLink.sh eth0"', check)
        timeout = int(re.search(r"with timeout (\d+) seconds", check).group(1))
        script = SCRIPT.read_text()
        tries = int(re.search(r'"\$\{i\}" -lt (\d+)', script).group(1))
        pause = int(re.search(r"sleep (\d+)", script).group(1))
        self.assertGreater(timeout, tries * pause * 1.05)


class CheckLinkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "net/eth0").mkdir(parents=True)
        self.carrier = self.tmp / "net/eth0/carrier"
        self.sleeps = self.tmp / "sleeps"
        self.script = self.tmp / "checkLink.sh"
        self.script.write_text(SCRIPT.read_text()
                               .replace("/sys/class/net", str(self.tmp / "net"))
                               .replace("/var/run", str(self.tmp)))
        # "sleep" returns at once and brings the link back after LINK_AFTER calls
        sleep = self.tmp / "bin/sleep"
        sleep.parent.mkdir()
        sleep.write_text(f"""#!/bin/sh
echo "$1" >>{self.sleeps}
[ "$(wc -l <{self.sleeps})" != "${{LINK_AFTER}}" ] || echo 1 >{self.carrier}
""")
        sleep.chmod(0o755)

    def check(self, link_after=""):
        """Run the script, return its exit code and how often it has waited."""
        self.sleeps.write_text("")
        env = {"PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}", "LINK_AFTER": str(link_after)}
        result = subprocess.run(["sh", str(self.script), "eth0"], env=env, capture_output=True,
                                text=True, timeout=60, check=False)
        self.assertEqual(result.stderr, "")
        return result.returncode, len(self.sleeps.read_text().splitlines())

    def test_link(self):
        self.carrier.write_text("1\n")
        self.assertEqual(self.check(), (0, 0))
        self.assertEqual(self.check(), (0, 0))

    def test_lost_link_is_reported_at_once_and_then_waited_for(self):
        self.carrier.write_text("1\n")
        self.assertEqual(self.check(), (0, 0))
        self.carrier.write_text("0\n")
        self.assertEqual(self.check(), (1, 0))
        self.assertEqual(self.check(link_after=3), (0, 3))
        # the next loss is reported at once again
        self.carrier.write_text("0\n")
        self.assertEqual(self.check(), (1, 0))

    def test_missing_link_is_reported_again_after_the_wait(self):
        self.carrier.write_text("0\n")
        self.assertEqual(self.check(), (1, 0))
        self.assertEqual(self.check(), (1, 720))

    def test_missing_interface(self):
        self.assertEqual(self.check(), (1, 0))


if __name__ == "__main__":
    unittest.main()
