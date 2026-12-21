#!/usr/bin/env python3
"""Check the HmIP multicast route of the OCI container.

In the container /etc/network/interfaces only brings up eth0, so IFACE is
always eth0. With several networks (e.g. a macvlan for the HAP/DRAP and a
bridge or overlay network for a reverse proxy) the network of the HAP/DRAP
need not be eth0, and a multicast route on eth0 left the HAP/DRAP without
answers (OpenCCU/OpenCCU#4088). The route has to follow the default route,
which the kernel used before there was a route of its own and whose source
IP the CCU reports as its own.

The real setup_multicast_route() of eQ3StartNetwork is run with a fake ip.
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
SCRIPT = ROOT / ("buildroot-external/overlay/base-openccu_oci/etc/network/"
                 "if-up.d/eQ3StartNetwork")
# the target shell is BusyBox ash
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["sh"]

FAKE_IP = textwrap.dedent("""\
    #!/bin/sh
    # fake ip: answers from files in $FAKEDIR, logs route changes
    case "$*" in
      "-4 route show 224.0.0.0/24") cat "$FAKEDIR/mcroute" 2>/dev/null ;;
      "-4 route get 1")
        [ -r "$FAKEDIR/routeget" ] || { echo "RTNETLINK answers: Network is unreachable" >&2; exit 2; }
        cat "$FAKEDIR/routeget" ;;
      "route add "*) echo "$*" >>"$FAKEDIR/log" ;;
      *) echo "unexpected: $*" >>"$FAKEDIR/log"; exit 1 ;;
    esac
    """)


def function_source():
    """setup_multicast_route() of eQ3StartNetwork."""
    text = SCRIPT.read_text()
    match = re.search(r"^setup_multicast_route\(\) \{\n.*?^\}\n", text, re.S | re.M)
    if match is None:
        raise AssertionError("setup_multicast_route() not found")
    return match.group(0)


class OciMulticastRouteTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="oci-mcroute-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.fake = self.dir / "ip"
        self.fake.write_text(FAKE_IP)
        self.fake.chmod(0o755)

    def run_function(self, routeget=None, mcroute=None, iface="eth0"):
        if routeget is not None:
            (self.dir / "routeget").write_text(routeget)
        if mcroute is not None:
            (self.dir / "mcroute").write_text(mcroute)
        source = function_source().replace("/sbin/ip", str(self.fake))
        script = source + "setup_multicast_route\n"
        env = dict(os.environ, FAKEDIR=str(self.dir), IFACE=iface)
        result = subprocess.run([*SHELL, "-c", script], env=env,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.dir / "log"
        return log.read_text().splitlines() if log.exists() else []

    def test_single_network(self):
        log = self.run_function(
            "1.0.0.0 via 172.17.0.1 dev eth0  src 172.17.0.2 \n")
        self.assertEqual(log, ["route add 224.0.0.0/24 dev eth0 scope link"])

    def test_macvlan_on_another_interface(self):
        # the setup of #4088: eth0 overlay network, eth2 macvlan with the
        # default route
        log = self.run_function(
            "1.0.0.0 via 192.168.222.1 dev eth2  src 192.168.222.11 \n")
        self.assertEqual(log, ["route add 224.0.0.0/24 dev eth2 scope link"])

    def test_iproute2_output(self):
        log = self.run_function(
            "1.0.0.0 via 192.168.222.1 dev eth1 src 192.168.222.11 uid 0 \n"
            "    cache \n")
        self.assertEqual(log, ["route add 224.0.0.0/24 dev eth1 scope link"])

    def test_link_route(self):
        log = self.run_function("1.0.0.0 dev eth3 scope link  src 10.0.0.5 \n")
        self.assertEqual(log, ["route add 224.0.0.0/24 dev eth3 scope link"])

    def test_no_default_route(self):
        log = self.run_function(iface="eth0")
        self.assertEqual(log, ["route add 224.0.0.0/24 dev eth0 scope link"])

    def test_existing_route_is_kept(self):
        # e.g. set up by the Home Assistant app for its macvlan
        log = self.run_function(
            "1.0.0.0 via 172.17.0.1 dev eth0  src 172.17.0.2 \n",
            mcroute="224.0.0.0/24 dev eth1 scope link \n")
        self.assertEqual(log, [])

    def test_called_after_the_ip_is_known(self):
        text = SCRIPT.read_text()
        body = text[text.index("setup_multicast_route() {"):]
        body = body[body.index("\n}\n"):]
        calls = [m.start() for m in re.finditer(r"^\s*setup_multicast_route$", body, re.M)]
        self.assertEqual(len(calls), 1)
        self.assertLess(body.index("IP=$(/sbin/ip -4 route get 1"), calls[0])
        self.assertNotRegex(text, r'route add 224\.0\.0\.0/24 dev "\$\{IFACE\}"')


if __name__ == "__main__":
    unittest.main()
