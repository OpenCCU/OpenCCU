#!/usr/bin/env python3
"""Check the CGNAT detection of checkPortForwarding.sh.

Behind a carrier-grade NAT (CGNAT, incl. the AFTR of a DS-Lite connection)
the public IPv4 belongs to a NAT gateway of the provider. A router port
forwarding can not expose the CCU there, so the external nmap scan (check
3/3) is skipped instead of scanning a third party system.

The real script is run under BusyBox ash with fake curl, traceroute, nmap
and logger tools.
"""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "buildroot-external/overlay/base-openccu/bin/checkPortForwarding.sh"
# the target shell is BusyBox ash
BUSYBOX = shutil.which("busybox")
SHELL = ["busybox", "sh"] if BUSYBOX else ["sh"]
AWK = "busybox awk" if BUSYBOX else "awk"

FAKE_CURL = textwrap.dedent("""\
    #!/bin/sh
    # fake curl: public IPv4 lookups answer with $FAKEDIR/publicip
    echo "curl $*" >>"$FAKEDIR/calls"
    case "$*" in
      *ifconfig.me*) cat "$FAKEDIR/publicip" 2>/dev/null ;;
      *) exit 7 ;;
    esac
    """)

FAKE_TRACEROUTE = textwrap.dedent("""\
    #!/bin/sh
    # fake traceroute: prints $FAKEDIR/hops in BusyBox format
    echo "traceroute $*" >>"$FAKEDIR/calls"
    for last; do :; done
    echo "traceroute to $last ($last), 4 hops max, 38 byte packets" >&2
    cat "$FAKEDIR/hops" 2>/dev/null
    """)

FAKE_NMAP = textwrap.dedent("""\
    #!/bin/sh
    echo "nmap $*" >>"$FAKEDIR/calls"
    """)

FAKE_LOGGER = textwrap.dedent("""\
    #!/bin/sh
    # fake logger: logs the message (last argument)
    for last; do :; done
    echo "$last" >>"$FAKEDIR/syslog"
    """)


def function_source(name):
    """Source of the shell function <name>() of checkPortForwarding.sh."""
    text = SCRIPT.read_text()
    match = re.search(r"^" + name + r"\(\) \{\n.*?^\}\n", text, re.S | re.M)
    if match is None:
        raise AssertionError(f"{name}() not found")
    return match.group(0)


class CheckPortForwardingTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="checkportfwd-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "config").mkdir()
        self.fakes = {}
        for name, source in (("curl", FAKE_CURL), ("traceroute", FAKE_TRACEROUTE),
                             ("nmap", FAKE_NMAP), ("logger", FAKE_LOGGER)):
            fake = self.dir / name
            fake.write_text(source)
            fake.chmod(0o755)
            self.fakes[name] = fake

    def lines(self, name):
        path = self.dir / name
        return path.read_text().splitlines() if path.exists() else []

    def patch(self, text, nmap=True, traceroute=True):
        missing = str(self.dir / "missing")
        for path, repl in (
                ("/usr/bin/curl", str(self.fakes["curl"])),
                ("/usr/bin/traceroute", str(self.fakes["traceroute"]) if traceroute else missing),
                ("/usr/bin/nmap", str(self.fakes["nmap"]) if nmap else missing),
                ("/usr/bin/logger", str(self.fakes["logger"])),
                ("/usr/bin/awk", AWK),
                ("/bin/triggerAlarm.tcl", "true"),
                ("/usr/sbin/iptables", missing),
                ("/usr/sbin/ip6tables", missing),
                ("/usr/local/HMLGW", missing),
                ("/etc/config/", str(self.dir / "config") + "/")):
            text = text.replace(path, repl)
        return text

    def run_sh(self, script):
        env = dict(os.environ, FAKEDIR=str(self.dir))
        return subprocess.run([*SHELL, "-c", script], env=env,
                              capture_output=True, text=True, check=False)

    # isCGNAT

    def is_cgnat(self, address):
        script = function_source("isCGNAT") + f'isCGNAT "{address}"\n'
        result = self.run_sh(script)
        self.assertEqual(result.stderr, "")
        return result.returncode == 0

    def test_cgnat_shared_address_space(self):
        for address in ("100.64.0.0", "100.64.0.1", "100.100.1.2", "100.127.255.255"):
            self.assertTrue(self.is_cgnat(address), address)
        for address in ("100.63.255.255", "100.128.0.0", "99.64.0.1", "101.64.0.1"):
            self.assertFalse(self.is_cgnat(address), address)

    def test_ds_lite_range(self):
        for address in ("192.0.0.0", "192.0.0.1", "192.0.0.2", "192.0.0.7"):
            self.assertTrue(self.is_cgnat(address), address)
        for address in ("192.0.0.8", "192.0.1.1", "192.1.0.1", "192.168.0.1"):
            self.assertFalse(self.is_cgnat(address), address)

    def test_no_cgnat_for_other_values(self):
        for address in ("", "*", "100", "100.64", "100.64.0", "100.64.1.2.3",
                        "10.0.0.1", "172.16.0.1", "8.8.8.8", "100.64.0.x",
                        " 100.64.0.1", "1000.64.0.1"):
            self.assertFalse(self.is_cgnat(address), repr(address))

    # behindCGNAT

    def behind_cgnat(self, public_ip, hops=None, traceroute=True):
        if hops is not None:
            (self.dir / "hops").write_text(hops)
        script = self.patch("QUIET=1\n" + function_source("progress")
                            + function_source("isCGNAT")
                            + function_source("behindCGNAT"), traceroute=traceroute)
        script += (f'if behindCGNAT "{public_ip}"; then echo "yes ${{CGNAT_REASON}}";'
                   ' else echo "no ${CGNAT_REASON}"; fi\n')
        result = self.run_sh(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_public_ip_is_cgnat_address(self):
        self.assertEqual(self.behind_cgnat("100.70.1.2"), "yes public IPv4 100.70.1.2")
        # no traceroute needed in that case
        self.assertEqual(self.lines("calls"), [])

    def test_own_public_ip(self):
        # with a public IPv4 of its own the router answers itself at hop 1
        self.assertEqual(self.behind_cgnat(
            "203.0.113.5", " 1  203.0.113.5  0.512 ms\n"), "no")
        self.assertEqual(self.lines("calls"),
                         ["traceroute -n -m 4 -q 1 -w 2 203.0.113.5"])

    def test_cgnat_hop(self):
        self.assertEqual(self.behind_cgnat(
            "198.51.100.7",
            " 1  192.168.178.1  0.512 ms\n"
            " 2  100.64.0.1  9.104 ms\n"
            " 3  198.51.100.1  10.2 ms\n"), "yes hop 2: 100.64.0.1")

    def test_ds_lite_hop(self):
        self.assertEqual(self.behind_cgnat(
            "198.51.100.7",
            " 1  192.168.178.1  0.512 ms\n"
            " 2  192.0.0.1  12.3 ms\n"), "yes hop 2: 192.0.0.1")

    def test_cgnat_hop_after_timeouts(self):
        self.assertEqual(self.behind_cgnat(
            "198.51.100.7",
            " 1  172.30.32.1  0.1 ms\n"
            " 2  *\n"
            " 3  100.127.0.9  11.0 ms\n"), "yes hop 3: 100.127.0.9")

    def test_private_hops_are_no_cgnat(self):
        # e.g. a second router at home or a provider using RFC 1918 addresses
        self.assertEqual(self.behind_cgnat(
            "198.51.100.7",
            " 1  192.168.178.1  0.512 ms\n"
            " 2  10.10.0.1  9.0 ms\n"
            " 3  *\n"
            " 4  *\n"), "no")

    def test_no_traceroute(self):
        self.assertEqual(self.behind_cgnat("198.51.100.7", traceroute=False), "no")

    # whole script, check 3/3

    def run_script(self, public_ip, hops="", nmap=True):
        (self.dir / "publicip").write_text(public_ip + "\n")
        (self.dir / "hops").write_text(hops)
        result = self.run_sh(self.patch(SCRIPT.read_text(), nmap=nmap))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = [c.split()[0] for c in self.lines("calls") if not c.startswith("curl")]
        return calls, self.lines("syslog")

    def test_scan_skipped_behind_cgnat(self):
        calls, syslog = self.run_script(
            "198.51.100.7", " 1  192.168.178.1  0.5 ms\n 2  100.64.0.1  9.1 ms\n")
        self.assertEqual(calls, ["traceroute"])
        self.assertIn("carrier-grade NAT (CGNAT) detected (hop 2: 100.64.0.1)"
                      " - external port scan skipped", syslog)

    def test_scan_runs_with_own_public_ip(self):
        calls, syslog = self.run_script("203.0.113.5", " 1  203.0.113.5  0.5 ms\n")
        self.assertEqual(calls, ["traceroute", "nmap"])
        self.assertFalse(any("CGNAT" in line for line in syslog), syslog)

    def test_no_traceroute_without_nmap(self):
        calls, syslog = self.run_script(
            "198.51.100.7", " 1  192.168.178.1  0.5 ms\n 2  100.64.0.1  9.1 ms\n",
            nmap=False)
        self.assertEqual(calls, [])
        self.assertIn("nmap not available - external port scan skipped", syslog)


if __name__ == "__main__":
    unittest.main()
