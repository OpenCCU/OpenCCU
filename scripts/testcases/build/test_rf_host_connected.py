#!/usr/bin/env python3
"""Containers on a host which connects the HB-RF-ETH itself.

In such a setup the host loads the kernel modules and connects the board, the
container only uses the devices (OpenCCU/OpenCCU#4754). The tests run the
relevant parts of the init and check scripts with simulated devices and
commands, and cover the setups which must not change as well.
"""
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "buildroot-external/overlay"
S47 = OVERLAY / "base/etc/init.d/S47InitRFHardware"
S60 = OVERLAY / "RFD/etc/init.d/S60multimacd"
STALE = OVERLAY / "base-openccu/bin/checkStaleDevice.sh"

# the shell of the image is BusyBox ash; the init scripts need [[ ]], so fall
# back to bash where it is missing
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["bash"]

# commands which would touch the system only record their calls
FAKES = """
rmmod() { echo "rmmod $*" >>"$CALLS"; }
modprobe() { echo "modprobe $*" >>"$CALLS"; }
modinfo() { [ -n "$LOADABLE" ]; }
sleep() { :; }
start_stop_daemon() { :; }
"""


def posix_names(script):
    """BusyBox ash does not allow "-" in a function name: rename the call to
    match the fake."""
    return script.replace("start-stop-daemon", "start_stop_daemon")


def part(source, begin, end):
    """The text of source from begin up to (without) end."""
    first = source.index(begin)
    return source[first:source.index(end, first)]


class HbRfEthDisconnectTest(unittest.TestCase):
    """S47InitRFHardware: stop only disconnects what start connected."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="hb-rf-eth-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = self.root / "calls"
        self.config = self.root / "hb_rf_eth"
        self.marker = self.root / "hb_rf_eth.connected"
        self.connect = self.root / "sys/module/hb_rf_eth/parameters/connect"
        (self.root / "modules").write_text("")

    def load_driver(self, address=""):
        self.connect.parent.mkdir(parents=True)
        self.connect.write_text(address)

    def run_s47(self, function):
        source = S47.read_text()
        connect = part(source, "  HB_RF_ETH_ADDRESS=$(head -1", "  RF_DEVNODES=\n")
        stop = part(source, "\nstop() {", "\nrestart() {")
        script = f"{FAKES}\nconnect() {{\n{connect}\n}}\n{stop}\n{function}\n"
        for old, new in (("/etc/config/hb_rf_eth", self.config),
                         ("/var/run/hb_rf_eth.connected", self.marker),
                         ("/sys/module", self.root / "sys/module"),
                         ("/sys/class", self.root / "sys/class"),
                         ("/proc/modules", self.root / "modules"),
                         ("/var/hm_mode", self.root / "hm_mode")):
            script = script.replace(old, str(new))
        path = self.root / "s47.sh"
        path.write_text(posix_names(script))
        result = subprocess.run([*SHELL, str(path)], capture_output=True, text=True,
                                timeout=20, env=dict(os.environ, CALLS=str(self.calls)))
        self.assertEqual(result.returncode, 0, result.stderr)

    def unloaded(self):
        return self.calls.exists() and "rmmod hb-rf-eth" in self.calls.read_text()

    def test_own_connection_is_closed(self):
        """A system which connects the board itself still disconnects it."""
        self.config.write_text("192.0.2.10\n")
        self.load_driver()
        self.run_s47("connect")
        self.assertEqual(self.connect.read_text(), "192.0.2.10")
        self.run_s47("stop")
        self.assertEqual(self.connect.read_text(), "-\n")
        self.assertTrue(self.unloaded())
        self.assertFalse(self.marker.exists())

    def test_own_connection_is_closed_if_the_address_was_removed_meanwhile(self):
        self.config.write_text("192.0.2.10\n")
        self.load_driver()
        self.run_s47("connect")
        self.config.unlink()
        self.run_s47("stop")
        self.assertEqual(self.connect.read_text(), "-\n")
        self.assertTrue(self.unloaded())

    def test_rejected_connect_leaves_the_connection_to_its_owner(self):
        self.config.write_text("192.0.2.10\n")
        self.connect.mkdir(parents=True)  # every write to it fails
        self.run_s47("connect")
        self.assertFalse(self.marker.exists())

    def test_host_connection_is_kept_with_an_empty_config(self):
        """An empty file enables the monit checks without connecting here."""
        self.config.write_text("")
        self.load_driver("192.0.2.10")
        self.run_s47("connect")
        self.run_s47("stop")
        self.assertEqual(self.connect.read_text(), "192.0.2.10")
        self.assertFalse(self.unloaded())

    def test_host_connection_is_kept_without_config(self):
        self.load_driver("192.0.2.10")
        self.run_s47("connect")
        self.run_s47("stop")
        self.assertEqual(self.connect.read_text(), "192.0.2.10")
        self.assertFalse(self.unloaded())

    def test_without_hb_rf_eth_nothing_happens(self):
        self.run_s47("connect")
        self.run_s47("stop")
        self.assertFalse(self.connect.exists())
        self.assertFalse(self.calls.exists())


class Eq3CharLoopUnloadTest(unittest.TestCase):
    """S60multimacd: the module is only unloaded if it can be loaded again."""

    def stop(self, loadable):
        with tempfile.TemporaryDirectory(prefix="multimacd-") as temp:
            root = Path(temp)
            calls = root / "calls"
            pidfile = root / "multimacd.pid"
            pidfile.write_text("1\n")
            device = root / "eq3loop"
            device.write_text("")
            script = FAKES + part(S60.read_text(), "\nstop() {", "\nrestart() {")
            script = script.replace("-c /dev/eq3loop", f"-e {device}")
            path = root / "s60.sh"
            path.write_text(posix_names(f"PIDFILE={pidfile}\n{script}\nstop\n"))
            env = dict(os.environ, CALLS=str(calls), LOADABLE="1" if loadable else "")
            result = subprocess.run([*SHELL, str(path)], capture_output=True, text=True,
                                    timeout=20, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(pidfile.exists())
            return calls.read_text().splitlines() if calls.exists() else []

    def test_loadable_module_is_unloaded(self):
        self.assertEqual(self.stop(loadable=True), ["rmmod eq3_char_loop"])

    def test_module_which_cannot_be_loaded_again_is_kept(self):
        self.assertEqual(self.stop(loadable=False), [])


class Eq3CharLoopLoadTest(unittest.TestCase):
    """S60multimacd: the module is loaded if the device node cannot be opened."""

    def test_device_which_opens_on_the_last_try_is_accepted(self):
        with tempfile.TemporaryDirectory(prefix="multimacd-") as temp:
            root = Path(temp)
            device = root / "eq3loop"
            device.write_text("")
            # with STEPS=3 the fourth open is the one of the last loop pass
            fakes = FAKES + "n=0\nsed() { :; }\nhead() { n=$((n + 1)); [ $n -ge 4 ]; }\n"
            init = part(S60.read_text(), "\ninit() {", "\nwaitStartupComplete() {")
            init = init.replace("-c /dev/eq3loop", f"-e {device}")
            init = init.replace(">/var/etc/multimacd.conf", f">{root / 'multimacd.conf'}")
            path = root / "s60.sh"
            path.write_text(posix_names(f"STEPS=3\n{fakes}\n{init}\ninit\n"))
            result = subprocess.run([*SHELL, str(path)], capture_output=True, text=True,
                                    timeout=20, env=dict(os.environ, CALLS=str(root / "calls")))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def init(self, node, works):
        with tempfile.TemporaryDirectory(prefix="multimacd-") as temp:
            root = Path(temp)
            calls = root / "calls"
            device = root / "eq3loop"
            if node:
                device.write_text("")
            # head stands for opening the device, modprobe makes that work
            fakes = FAKES + f"""
sed() {{ :; }}
head() {{ [ -n "$WORKS" ]; }}
modprobe() {{ echo "modprobe $*" >>"$CALLS"; WORKS=1; : >"{device}"; }}
"""
            init = part(S60.read_text(), "\ninit() {", "\nwaitStartupComplete() {")
            init = init.replace("-c /dev/eq3loop", f"-e {device}")
            init = init.replace(">/var/etc/multimacd.conf", f">{root / 'multimacd.conf'}")
            path = root / "s60.sh"
            path.write_text(posix_names(f"STEPS=3\n{fakes}\n{init}\ninit\n"))
            env = dict(os.environ, CALLS=str(calls), WORKS="1" if works else "")
            result = subprocess.run([*SHELL, str(path)], capture_output=True, text=True,
                                    timeout=20, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return calls.read_text().splitlines() if calls.exists() else []

    def test_working_device_is_left_alone(self):
        self.assertEqual(self.init(node=True, works=True), [])

    def test_missing_device_loads_the_module(self):
        self.assertEqual(self.init(node=False, works=False), ["modprobe eq3_char_loop"])

    def test_leftover_node_of_an_unloaded_module_loads_it_again(self):
        self.assertEqual(self.init(node=True, works=False), ["modprobe eq3_char_loop"])


class StaleDeviceTest(unittest.TestCase):
    """checkStaleDevice.sh, also with /dev/mmd_* being links to /dev_host."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="stale-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dev = self.root / "dev"
        self.dev_host = self.root / "dev_host"
        self.dev.mkdir()
        self.dev_host.mkdir()
        source = STALE.read_text()
        for old, new in (("/dev/mmd_", f"{self.dev}/mmd_"),
                         ("/dev_host/mmd_", f"{self.dev_host}/mmd_"),
                         ("/var/run/multimacd.pid", f"{self.root}/multimacd.pid"),
                         # the fake devices are plain files
                         ("[ -c ", "[ -e ")):
            source = source.replace(old, new)
        self.script = self.root / "checkStaleDevice.sh"
        self.script.write_text(source)

    def container_device(self):
        node = self.dev_host / "mmd_bidcos"
        node.write_text("")
        (self.dev / "mmd_bidcos").symlink_to(node)
        return node

    @contextlib.contextmanager
    def holder(self, path):
        """The pidfile of a process which holds path open."""
        with open(path) as handle:
            process = subprocess.Popen(["sleep", "30"], stdin=handle)
            try:
                pidfile = self.root / "rfd.pid"
                pidfile.write_text(f"{process.pid}\n")
                yield pidfile
            finally:
                process.kill()
                process.wait()

    @contextlib.contextmanager
    def multimacd(self, name="multimacd"):
        """A process with the name of multimacd, and its pidfile."""
        time.sleep(0.1)  # start times are counted in ticks of 10 ms
        process = subprocess.Popen(
            ["bash", "-c", f"echo {name} >/proc/$$/comm; echo up; read -r _"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline(), "up\n")
            (self.root / "multimacd.pid").write_text(f"{process.pid}\n")
            time.sleep(0.1)
            yield
        finally:
            process.communicate()

    def test_daemon_older_than_multimacd_is_stale(self):
        """eq3_char_loop < 1.6 keeps the nodes over a multimacd restart."""
        self.container_device()
        with self.holder(self.dev / "mmd_bidcos") as pidfile, self.multimacd():
            result = self.check(pidfile)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("before multimacd restarted", result.stdout)

    def test_daemon_younger_than_multimacd_is_current(self):
        self.container_device()
        with self.multimacd(), self.holder(self.dev / "mmd_bidcos") as pidfile:
            self.assertEqual(self.check(pidfile).returncode, 0)

    def test_older_daemon_without_a_radio_device_is_left_alone(self):
        self.container_device()
        other = self.root / "other"
        other.write_text("")
        with self.holder(other) as pidfile, self.multimacd():
            self.assertEqual(self.check(pidfile).returncode, 0)

    def test_pidfile_of_multimacd_taken_by_another_process(self):
        self.container_device()
        with self.holder(self.dev / "mmd_bidcos") as pidfile, self.multimacd("other"):
            self.assertEqual(self.check(pidfile).returncode, 0)

    def check(self, pidfile, *pattern):
        return subprocess.run([*SHELL, str(self.script), str(pidfile), *pattern],
                              capture_output=True, text=True, timeout=20)

    def test_stale_device_in_a_container(self):
        node = self.container_device()
        with self.holder(self.dev / "mmd_bidcos") as pidfile:
            node.unlink()
            node.write_text("")
            result = self.check(pidfile)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("is stale", result.stdout)

    def test_current_device_in_a_container(self):
        self.container_device()
        with self.holder(self.dev / "mmd_bidcos") as pidfile:
            self.assertEqual(self.check(pidfile).returncode, 0)

    def test_new_device_not_there_yet(self):
        node = self.container_device()
        with self.holder(self.dev / "mmd_bidcos") as pidfile:
            node.unlink()
            self.assertEqual(self.check(pidfile).returncode, 0)

    def test_stale_device_on_a_normal_system(self):
        node = self.dev / "mmd_bidcos"
        node.write_text("")
        with self.holder(node) as pidfile:
            node.unlink()
            node.write_text("")
            self.assertEqual(self.check(pidfile).returncode, 1)

    def test_given_pattern_is_the_only_one_checked(self):
        node = self.container_device()
        with self.holder(self.dev / "mmd_bidcos") as pidfile:
            node.unlink()
            node.write_text("")
            self.assertEqual(self.check(pidfile, f"{self.dev}/mmd_*").returncode, 0)

    def test_process_not_running(self):
        self.container_device()
        self.assertEqual(self.check(self.root / "missing.pid").returncode, 0)


if __name__ == "__main__":
    unittest.main()
