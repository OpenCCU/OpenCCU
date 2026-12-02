#!/usr/bin/env python3
"""Exercise restartRFStack.sh with a simulated monit and simulated init scripts.

After a session reset of the HB-RF-ETH, monit has to restart multimacd, rfd and
HMIPServer in one go (OpenCCU/OpenCCU#4774): restarting only multimacd left rfd
and HMIPServer with the removed /dev/mmd_* devices until the stale device checks
restarted them, and rfd set UNREACH for the devices it failed to reach meanwhile.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "buildroot-external/overlay"
SCRIPT = OVERLAY / "base-openccu/bin/restartRFStack.sh"
MONITRCS = [OVERLAY / variant / "etc/monitrc"
            for variant in ("base-openccu", "base-openccu_lxc", "base-openccu_oci")]

# monit: records its calls, reports a service as unmonitored from the second
# status query after an unmonitor request on (monit handles it in its next
# cycle), or never if NEVER_UNMONITOR is set
FAKE_MONIT = """#!/bin/sh
echo "monit $*" >>"$CALLS"
case "$1" in
  unmonitor) echo 0 >"$STATE/$2" ;;
  monitor)
    rm -f "$STATE/$2"
    if [ "$2" = "$MONITOR_FAILS" ]; then exit 1; fi
    ;;
  status)
    if [ -f "$STATE/$2" ] && [ -z "$NEVER_UNMONITOR" ]; then
      n=$(cat "$STATE/$2")
      if [ "$n" -ge 1 ]; then
        printf "Process '%s'\\n  monitoring status            Not monitored\\n" "$2"
        exit 0
      fi
      echo $((n + 1)) >"$STATE/$2"
    fi
    printf "Process '%s'\\n  monitoring status            Monitored\\n" "$2"
    ;;
esac
"""

DEAD_PID = 2 ** 22 + 1

# readlink: prints the target of the lock; with SWAP_LOCK_TO set, another run
# takes the lock right after the first read (the lock now points to that pid)
FAKE_READLINK = """#!/bin/sh
/usr/bin/readlink "$1" 2>/dev/null || exit 1
if [ -n "$SWAP_LOCK_TO" ] && [ ! -e "$STATE/swapped" ]; then
  touch "$STATE/swapped"
  rm -f "$1"
  ln -s "$SWAP_LOCK_TO" "$1"
fi
"""
# the shell of the image is BusyBox ash; fall back to sh where it is missing
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["sh"]

# init scripts: record their calls; a multimacd restart removes the
# /dev/mmd_* devices and creates new ones unless MMD_FAILS restarts are still
# to fail; stopping HMIPServer, or with KILL_ON_MMD restarting multimacd, sends
# SIGTERM to the script if KILL_ON_STOP is set
FAKE_INIT = """#!/bin/sh
echo "$(basename "$0") $*" >>"$CALLS"
case "$(basename "$0") $1" in
  "S60multimacd restart")
    rm -f "$DEVDIR/mmd_bidcos" "$DEVDIR/mmd_hmip"
    n=$(cat "$STATE/mmd_restarts" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo $n >"$STATE/mmd_restarts"
    if [ "$n" -gt "${MMD_FAILS:-0}" ]; then
      touch "$DEVDIR/mmd_bidcos" "$DEVDIR/mmd_hmip"
    fi
    if [ -n "$KILL_ON_MMD" ]; then kill -TERM "$PPID"; fi
    ;;
  "S62HMServer stop")
    if [ -n "$KILL_ON_STOP" ] && [ -z "$KILL_ON_MMD" ]; then kill -TERM "$PPID"; fi
    ;;
esac
exit 0
"""


class RFStackRestartTest(unittest.TestCase):
    def run_script(self, running, lock_pid=None, swap_lock_to=None, never_unmonitor=False,
                   mmd_fails=0,
                   kill_on_stop=False, kill_on_mmd=False, monitor_fails="",
                   returncode=0):
        """Run the real script; running lists the daemons with a live pid."""
        with tempfile.TemporaryDirectory(prefix="rf-stack-") as temp:
            root = Path(temp)
            calls = root / "calls"
            state = root / "state"
            state.mkdir()
            bindir = root / "bin"
            bindir.mkdir()
            initd = root / "init.d"
            initd.mkdir()
            rundir = root / "run"
            rundir.mkdir()
            lock = rundir / "restartRFStack.lock"
            devdir = root / "dev"
            devdir.mkdir()

            for name, text in (("monit", FAKE_MONIT),
                               ("logger", 'echo "logger $*" >>"$CALLS"\n'),
                               ("triggerAlarm.tcl", 'echo "triggerAlarm $*" >>"$CALLS"\n'),
                               ("readlink", FAKE_READLINK),
                               ("sleep", ":\n")):
                path = bindir / name
                path.write_text(text if text.startswith("#!") else "#!/bin/sh\n" + text)
                path.chmod(0o755)
            for name in ("S60multimacd", "S61rfd", "S62HMServer"):
                path = initd / name
                path.write_text(FAKE_INIT)
                path.chmod(0o755)

            # a live pid (this test) for running daemons, otherwise one above
            # the largest possible pid_max
            dead_pid = DEAD_PID
            for name in ("multimacd", "rfd", "HMIPServer"):
                pid = os.getpid() if name in running else dead_pid
                (rundir / f"{name}.pid").write_text(f"{pid}\n")

            if lock_pid is not None:
                lock.symlink_to(str(lock_pid))

            source = SCRIPT.read_text()
            for old, new in (("MONIT=/usr/bin/monit", f"MONIT={bindir / 'monit'}"),
                             ("TRIGGERALARM=/bin/triggerAlarm.tcl",
                              f"TRIGGERALARM={bindir / 'triggerAlarm.tcl'}"),
                             ("INITD=/etc/init.d", f"INITD={initd}"),
                             ("RUNDIR=/var/run", f"RUNDIR={rundir}"),
                             ("LOCK=/var/run/restartRFStack.lock", f"LOCK={lock}"),
                             ("DEVDIR=/dev", f"DEVDIR={devdir}"),
                             # the fake devices are plain files
                             ('[ -c "${DEVDIR}/', '[ -e "${DEVDIR}/'),
                             ("TIMEOUT=60", "TIMEOUT=3"),
                             # BusyBox ash may run its own applets before the
                             # PATH, so call the fakes by their path
                             ("  logger -t", f"  {bindir / 'logger'} -t"),
                             ("    sleep 1", f"    {bindir / 'sleep'} 1"),
                             ('readlink "${LOCK}"', f'{bindir / "readlink"} "${{LOCK}}"')):
                self.assertIn(old, source)
                source = source.replace(old, new)
            script = root / "restartRFStack.sh"
            script.write_text(source)

            env = dict(os.environ, CALLS=str(calls), STATE=str(state), DEVDIR=str(devdir),
                       MMD_FAILS=str(mmd_fails), PATH=f"{bindir}:{os.environ['PATH']}")
            if never_unmonitor:
                env["NEVER_UNMONITOR"] = "1"
            if kill_on_stop:
                env["KILL_ON_STOP"] = "1"
            env["MONITOR_FAILS"] = monitor_fails
            if kill_on_mmd:
                env["KILL_ON_MMD"] = "1"
            if swap_lock_to is not None:
                env["SWAP_LOCK_TO"] = str(swap_lock_to)
            result = subprocess.run([*SHELL, str(script), "HB-RF-ETH session reset"],
                                    capture_output=True, text=True, timeout=20, env=env)
            self.assertEqual(result.returncode, returncode, result.stderr)
            lines = calls.read_text().splitlines() if calls.exists() else []
            self.lock_owner = os.readlink(lock) if lock.is_symlink() else None
            return lines, lock.is_symlink()

    @staticmethod
    def actions(lines):
        """The calls that change something, without the status queries and logs."""
        return [line for line in lines
                if not line.startswith(("monit status", "logger"))]

    def test_restarts_whole_stack_in_order(self):
        """multimacd is restarted while rfd and HMIPServer are stopped."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"})
        self.assertEqual(self.actions(lines), [
            "monit unmonitor HMIPServer",
            "monit unmonitor rfd",
            "monit unmonitor multimacd",
            "S62HMServer stop",
            "S61rfd stop",
            "S60multimacd restart",
            "S61rfd start",
            "S62HMServer start",
            "monit monitor multimacd",
            "monit monitor rfd",
            "monit monitor rfdDevice",
            "monit monitor HMIPServer",
            "monit monitor HMIPServerDevice",
        ])
        self.assertFalse(locked)
        self.assertTrue(any("restarting the RF stack (HB-RF-ETH session reset)" in line
                            for line in lines))

    def test_waits_for_monit_before_stopping(self):
        """No daemon is stopped before monit has stopped monitoring all of them."""
        lines, _ = self.run_script({"multimacd", "rfd", "HMIPServer"})
        first_stop = lines.index("S62HMServer stop")
        for service in ("HMIPServer", "rfd", "multimacd"):
            with self.subTest(service=service):
                self.assertIn(f"monit status {service}", lines[:first_stop])
                self.assertEqual(
                    sum(1 for line in lines[:first_stop] if line == f"monit status {service}"), 2)

    def test_without_multimacd(self):
        """Without multimacd, rfd and HMIPServer are restarted directly."""
        lines, _ = self.run_script({"rfd", "HMIPServer"})
        actions = self.actions(lines)
        self.assertEqual(actions, [
            "monit unmonitor HMIPServer",
            "monit unmonitor rfd",
            "S62HMServer stop",
            "S61rfd stop",
            "S61rfd start",
            "S62HMServer start",
            "monit monitor rfd",
            "monit monitor rfdDevice",
            "monit monitor HMIPServer",
            "monit monitor HMIPServerDevice",
        ])
        self.assertFalse(any("multimacd" in line for line in actions))

    def test_daemons_not_running_stay_untouched(self):
        """A disabled rfd (e.g. HmIP only) is neither started nor monitored."""
        lines, _ = self.run_script({"multimacd", "HMIPServer"})
        self.assertFalse(any(re.search(r"\brfd", line) for line in self.actions(lines)))
        self.assertIn("S60multimacd restart", lines)
        self.assertIn("S62HMServer start", lines)

    def test_nothing_running(self):
        lines, locked = self.run_script(set())
        self.assertEqual(self.actions(lines), [])
        self.assertFalse(locked)

    def test_running_restart_is_not_repeated(self):
        """A second call while a restart runs does nothing and keeps its lock."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                        lock_pid=os.getpid())
        self.assertEqual(lines, [])
        self.assertTrue(locked)

    def test_stale_lock_is_removed_for_the_next_run(self):
        """A lock of a killed run is removed; the next run restarts the stack."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                        lock_pid=DEAD_PID)
        self.assertEqual(self.actions(lines), [])
        self.assertTrue(any("removed the lock left behind" in line for line in lines))
        self.assertFalse(locked)
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"})
        self.assertIn("S60multimacd restart", lines)

    def test_lock_taken_by_another_run_is_kept(self):
        """A stale lock another run replaced in the meantime is not removed."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                        lock_pid=DEAD_PID, swap_lock_to=os.getpid())
        self.assertEqual(lines, [])
        self.assertTrue(locked)
        self.assertEqual(self.lock_owner, str(os.getpid()))

    def test_gives_up_if_monit_keeps_monitoring(self):
        """No daemon is stopped while monit could still start it again."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                        never_unmonitor=True, returncode=1)
        actions = self.actions(lines)
        self.assertFalse(any(line.startswith("S6") for line in actions))
        self.assertTrue(any("did not stop monitoring" in line for line in lines))
        self.assertTrue(any("trying again with the next check" in line for line in lines))
        self.assertCountEqual(actions[3:], [
            "monit monitor HMIPServer",
            "monit monitor HMIPServerDevice",
            "monit monitor rfd",
            "monit monitor rfdDevice",
            "monit monitor multimacd",
        ])
        self.assertFalse(locked)

    def test_waits_for_the_devices_of_multimacd(self):
        """rfd is started only once the new /dev/mmd_* devices exist."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"}, mmd_fails=1)
        actions = self.actions(lines)
        self.assertEqual(actions[3:8], [
            "S62HMServer stop",
            "S61rfd stop",
            "S60multimacd restart",
            "S60multimacd restart",
            "S61rfd start",
        ])
        self.assertTrue(any("retrying" in line for line in lines))
        self.assertFalse(any("still missing" in line for line in lines))
        self.assertFalse(locked)

    def test_asks_for_a_reboot_if_the_devices_do_not_appear(self):
        """rfd is not started without its device, which would disable its interface."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"}, mmd_fails=5,
                                        returncode=1)
        actions = self.actions(lines)
        self.assertEqual(lines.count("S60multimacd restart"), 2)
        self.assertTrue(any("rfd and HMIPServer not started" in line for line in lines))
        self.assertNotIn("S61rfd start", actions)
        self.assertNotIn("S62HMServer start", actions)
        alarms = [line for line in actions if line.startswith("triggerAlarm")]
        self.assertEqual(len(alarms), 1)
        self.assertIn("reboot required", alarms[0])
        self.assertIn("WatchDog: rf-stack-restart", alarms[0])
        # only multimacd is watched by monit again
        monitored = [line for line in actions if line.startswith("monit monitor")]
        self.assertEqual(monitored, ["monit monitor multimacd"])
        self.assertFalse(locked)

    def test_monitoring_is_resumed_if_ended_early(self):
        """A signal in the middle of the restart does not leave monit off."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                        kill_on_stop=True, returncode=1)
        actions = self.actions(lines)
        stop = actions.index("S62HMServer stop")
        self.assertNotIn("S61rfd start", actions)
        self.assertCountEqual(actions[stop + 1:], [
            "monit monitor HMIPServer",
            "monit monitor HMIPServerDevice",
            "monit monitor rfd",
            "monit monitor rfdDevice",
            "monit monitor multimacd",
        ])
        self.assertFalse(locked)

    def test_reports_if_monitoring_is_not_resumed(self):
        """A failed monit monitor is tried once more and fails the script."""
        lines, locked = self.run_script({"multimacd"}, monitor_fails="multimacd",
                                        returncode=1)
        self.assertEqual(lines.count("monit monitor multimacd"), 2)
        self.assertTrue(any("did not resume monitoring of multimacd" in line
                            for line in lines))
        self.assertFalse(locked)

    def test_ended_early_without_devices_keeps_rfd_stopped(self):
        """A signal while multimacd lacks its devices does not let monit start rfd."""
        lines, locked = self.run_script({"multimacd", "rfd", "HMIPServer"}, mmd_fails=5,
                                        kill_on_mmd=True, returncode=1)
        actions = self.actions(lines)
        self.assertNotIn("S61rfd start", actions)
        monitored = [line for line in actions if line.startswith("monit monitor")]
        self.assertEqual(monitored, ["monit monitor multimacd"])
        self.assertEqual(len([line for line in actions if line.startswith("triggerAlarm")]), 1)
        self.assertFalse(locked)

    def test_ended_early_with_devices_resumes_everything(self):
        """A signal after multimacd created its devices resumes all monitoring."""
        lines, _ = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                   kill_on_mmd=True, returncode=1)
        actions = self.actions(lines)
        self.assertNotIn("S61rfd start", actions)
        self.assertFalse(any(line.startswith("triggerAlarm") for line in actions))
        self.assertCountEqual([line for line in actions if line.startswith("monit monitor")], [
            "monit monitor HMIPServer",
            "monit monitor HMIPServerDevice",
            "monit monitor rfd",
            "monit monitor rfdDevice",
            "monit monitor multimacd",
        ])

    def test_monitrc_uses_the_script(self):
        """All monitrc variants restart the whole stack after a session reset."""
        for monitrc in MONITRCS:
            with self.subTest(monitrc=str(monitrc.relative_to(ROOT))):
                text = monitrc.read_text()
                match = re.search(r"check program hb_rf_eth-Session .*?\n\n", text, re.S)
                self.assertIsNotNone(match)
                block = match.group(0)
                self.assertIn('exec "/bin/restartRFStack.sh \'HB-RF-ETH session reset\'"',
                              block)
                self.assertNotIn("monit restart multimacd", block)

    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))


if __name__ == "__main__":
    unittest.main()
