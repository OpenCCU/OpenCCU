#!/usr/bin/env python3
"""Exercise restartRFStack.sh with a simulated monit and simulated init scripts.

After a session reset of the HB-RF-ETH, monit has to restart multimacd, rfd and
HMIPServer in one go (OpenCCU/OpenCCU#4774): restarting only multimacd left rfd
and HMIPServer with the removed /dev/mmd_* devices until the stale device checks
restarted them, and rfd set UNREACH for the devices it failed to reach meanwhile.
"""
import contextlib
import fcntl
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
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

# the shell of the image is BusyBox ash; fall back to sh where it is missing
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["sh"]
# flock of util-linux, as in the image
FLOCK = shutil.which("flock") or "flock"

# init scripts: record their calls (and if they got the fd of a lock); a
# multimacd restart removes the /dev/mmd_* devices and creates new ones unless
# MMD_FAILS restarts are still to fail. They are run by flock, so the script
# is their grandparent: stopping HMIPServer sends SIGTERM (KILL_ON_STOP, or
# KILL_ON_MMD when restarting multimacd) or SIGKILL (KILL9_ON_STOP) to it.
# With ORPHAN_ON_MMD, the first multimacd restart kills the script, starts a
# second run ($RERUN) and goes on for a second as an orphaned init script.
FAKE_INIT = """#!/bin/sh
echo "$(basename "$0") $*" >>"$CALLS"
if [ -e "/proc/$$/fd/9" ]; then echo "fd9 $(basename "$0")" >>"$CALLS"; fi
if ls -l "/proc/$$/fd/" 2>/dev/null | grep -q 'init.lock'; then
  echo "initlock $(basename "$0")" >>"$CALLS"
fi
script=$(cut -d' ' -f4 "/proc/$PPID/stat")
case "$(basename "$0") $1" in
  "S60multimacd restart")
    if [ -f "$ETHDIR/is_connected" ]; then
      echo "board $(cat "$ETHDIR/is_connected")" >>"$CALLS"
    fi
    rm -f "$DEVDIR/mmd_bidcos" "$DEVDIR/mmd_hmip"
    n=$(cat "$STATE/mmd_restarts" 2>/dev/null || echo 0)
    n=$((n + 1))
    echo $n >"$STATE/mmd_restarts"
    if [ "$n" -gt "${MMD_FAILS:-0}" ]; then
      touch "$DEVDIR/mmd_bidcos" "$DEVDIR/mmd_hmip"
    fi
    # multimacd opens the radio module, unless OPEN_FAILS restarts are to fail
    rm -rf "$PROCDIR"/*/fd/3
    if [ "$n" -gt "${OPEN_FAILS:-0}" ] && [ -n "$MMDPID" ]; then
      mkdir -p "$PROCDIR/$MMDPID/fd"
      ln -s /dev/raw-uart "$PROCDIR/$MMDPID/fd/3"
    fi
    # a short outage of the board during the first BOARD_FLAPS restarts
    if [ "$n" -le "${BOARD_FLAPS:-0}" ]; then
      echo 0 >"$ETHDIR/is_connected"
      # reconnect only once the script has noticed the outage (at most 5 s)
      i=0
      while [ ! -e "$OUTAGE" ] && [ "$i" -lt 500 ]; do
        /bin/sleep 0.01
        i=$((i + 1))
      done
      echo 1 >"$ETHDIR/is_connected"
    fi
    if [ -n "$KILL_ON_MMD" ]; then kill -TERM "$script"; fi
    if [ -n "$ORPHAN_ON_MMD" ] && [ ! -e "$STATE/orphan" ]; then
      touch "$STATE/orphan"
      kill -KILL "$script"
      $RERUN &
      /bin/sleep 1
      echo "S60multimacd done" >>"$CALLS"
    fi
    ;;
  "S62HMServer stop")
    if [ -n "$KILL_ON_STOP" ] && [ -z "$KILL_ON_MMD" ]; then kill -TERM "$script"; fi
    if [ -n "$KILL9_ON_STOP" ]; then kill -KILL "$script"; fi
    ;;
esac
exit 0
"""


class RFStackRestartTest(unittest.TestCase):
    def run_script(self, running, hold_lock=False, kill9_on_stop=False, never_unmonitor=False,
                   mmd_fails=0,
                   kill_on_stop=False, kill_on_mmd=False, orphan_on_mmd=False,
                   monitor_fails="", returncode=0, eth=None, open_fails=0,
                   board_back=False, board_flaps=0,
                   board_back_after="waiting for the HB-RF-ETH"):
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

            source = SCRIPT.read_text()
            for old, new in (("MONIT=/usr/bin/monit", f"MONIT={bindir / 'monit'}"),
                             ("TRIGGERALARM=/bin/triggerAlarm.tcl",
                              f"TRIGGERALARM={bindir / 'triggerAlarm.tcl'}"),
                             ("INITD=/etc/init.d", f"INITD={initd}"),
                             ("RUNDIR=/var/run", f"RUNDIR={rundir}"),
                             ("LOCK=/var/run/restartRFStack.lock", f"LOCK={lock}"),
                             ("INITLOCK=/var/run/restartRFStack.init.lock",
                              f"INITLOCK={rundir / 'restartRFStack.init.lock'}"),
                             ("FLOCK=flock", f"FLOCK={FLOCK}"),
                             ("OUTAGE=/var/run/restartRFStack.outage",
                              f"OUTAGE={rundir / 'restartRFStack.outage'}"),
                             ("DEVDIR=/dev", f"DEVDIR={devdir}"),
                             # the fake devices are plain files
                             ('[ -c "${DEVDIR}/', '[ -e "${DEVDIR}/'),
                             ("TIMEOUT=60", "TIMEOUT=3"),
                             ("BOARD_LOG=600", "BOARD_LOG=3"),
                             # BusyBox ash may run its own applets before the
                             # PATH, so call the fakes by their path
                             ("  logger -t", f"  {bindir / 'logger'} -t"),
                             ("    sleep 1", f"    {bindir / 'sleep'} 1")):
                self.assertIn(old, source)
                source = source.replace(old, new)
            # eth: None without an HB-RF-ETH, otherwise is_connected at start
            procdir = root / "proc"
            procdir.mkdir()
            hmmode = root / "hm_mode"
            ethdir = root / "eth"
            ethdir.mkdir()
            if eth is not None:
                hmmode.write_text("HM_HMRF_DEVTYPE='HB-RF-ETH@192.0.2.1'\n")
                (ethdir / "is_connected").write_text(f"{eth}\n")
            for old, new in (("PROCDIR=/proc", f"PROCDIR={procdir}"),
                             ("HMMODE=/var/hm_mode", f"HMMODE={hmmode}"),
                             ("ETHDIR=/sys/class/hb-rf-eth/hb-rf-eth", f"ETHDIR={ethdir}")):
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
            env["PROCDIR"] = str(procdir)
            env["OPEN_FAILS"] = str(open_fails)
            env["ETHDIR"] = str(ethdir)
            env["BOARD_FLAPS"] = str(board_flaps)
            env["OUTAGE"] = str(rundir / "restartRFStack.outage")
            env["MMDPID"] = str(os.getpid()) if "multimacd" in running else ""
            if kill_on_mmd:
                env["KILL_ON_MMD"] = "1"
            if kill9_on_stop:
                env["KILL9_ON_STOP"] = "1"
            if orphan_on_mmd:
                env["ORPHAN_ON_MMD"] = "1"
                env["RERUN"] = " ".join([*SHELL, str(script), "second-run"])
            with contextlib.ExitStack() as stack:
                if hold_lock:
                    held = stack.enter_context(open(lock, "w"))
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if board_back:
                    done = threading.Event()

                    def reconnect():
                        # once the script logged board_back_after
                        while not (calls.exists() and
                                   board_back_after in calls.read_text()):
                            if done.wait(0.01):
                                return
                        (ethdir / "is_connected").write_text("1\n")

                    thread = threading.Thread(target=reconnect)
                    thread.start()
                    stack.callback(thread.join)
                    stack.callback(done.set)
                result = subprocess.run([*SHELL, str(script), "HB-RF-ETH session reset"],
                                        capture_output=True, text=True, timeout=20, env=env)
            self.assertEqual(result.returncode, returncode, result.stderr)
            lines = calls.read_text().splitlines() if calls.exists() else []
            self.script = script
            self.env = env
            return lines, self.lock_held(lock)

    def test_waits_for_the_board_before_restarting_multimacd(self):
        lines, _ = self.run_script(("multimacd", "rfd", "HMIPServer"), eth=0,
                                   board_back=True)
        waiting = [i for i, l in enumerate(lines) if "waiting for the HB-RF-ETH" in l]
        self.assertEqual(len(waiting), 1)
        self.assertLess(waiting[0], lines.index("S60multimacd restart"))
        # the restart only happened once the board was back
        self.assertEqual([l for l in lines if l.startswith("board ")], ["board 1"])
        self.assertIn("S61rfd start", lines)

    def test_logs_while_it_waits_for_the_board(self):
        """A board that stays away is waited for without a limit, logged again and again."""
        lines, _ = self.run_script(("multimacd", "rfd", "HMIPServer"), eth=0,
                                   board_back=True, board_back_after="after 6s")
        still = [l for l in lines if "HB-RF-ETH still not connected" in l]
        self.assertTrue(any("after 3s" in l for l in still), lines)
        self.assertTrue(any("after 6s" in l for l in still), lines)
        # only one "waiting for the HB-RF-ETH" line (counted by the test above)
        self.assertEqual(len([l for l in lines if "waiting for the HB-RF-ETH" in l]), 1)
        # no alarm of its own: hb_rf_eth-Check reports the missing connection,
        # and the stack is restarted once the board is back
        self.assertFalse(any(l.startswith("triggerAlarm") for l in lines))
        self.assertIn("S60multimacd restart", lines)
        self.assertIn("S61rfd start", lines)

    def test_monitrc_enables_the_checks_for_a_board_of_the_host(self):
        """The HB-RF-ETH checks run with /etc/config/hb_rf_eth or a board in hm_mode."""
        for monitrc in MONITRCS:
            with self.subTest(monitrc=str(monitrc.relative_to(ROOT))):
                match = re.search(r'check program hb_rf_eth-CheckEnabled with path "(.*)"\n',
                                  monitrc.read_text())
                self.assertIsNotNone(match)
                command = match.group(1)
                self.assertTrue(command.startswith("/bin/sh -c '") and command.endswith("'"))
                inner = command[len("/bin/sh -c '"):-1]
                with tempfile.TemporaryDirectory(prefix="rf-monitrc-") as temp:
                    root = Path(temp)
                    config = root / "hb_rf_eth"
                    hmmode = root / "hm_mode"
                    script = (inner.replace("/etc/config/hb_rf_eth", str(config))
                              .replace("/var/hm_mode", str(hmmode)))
                    self.assertNotEqual(script, inner)

                    def enabled():
                        return subprocess.run([*SHELL, "-c", script]).returncode == 0

                    self.assertFalse(enabled())
                    hmmode.write_text("HM_HMRF_DEVTYPE='RPI-RF-MOD'\n")
                    self.assertFalse(enabled())
                    hmmode.write_text("HM_HMRF_DEVTYPE='HB-RF-ETH@192.0.2.1'\n")
                    self.assertTrue(enabled())
                    hmmode.unlink()
                    config.write_text("")
                    self.assertTrue(enabled())

    def test_restarts_again_if_multimacd_has_no_radio_module(self):
        lines, _ = self.run_script(("multimacd", "rfd", "HMIPServer"), eth=1, open_fails=1)
        self.assertEqual(lines.count("S60multimacd restart"), 2)
        self.assertIn("S61rfd start", lines)

    def test_gives_up_if_multimacd_never_gets_the_radio_module(self):
        lines, _ = self.run_script(("multimacd", "rfd", "HMIPServer"), eth=1, open_fails=9,
                                   returncode=1)
        self.assertEqual(lines.count("S60multimacd restart"), 2)
        self.assertNotIn("S61rfd start", lines)
        self.assertTrue(any(l.startswith("triggerAlarm") for l in lines))

    def test_an_attempt_with_a_short_outage_does_not_count(self):
        lines, _ = self.run_script(("multimacd", "rfd", "HMIPServer"), eth=1, open_fails=2,
                                   board_flaps=2)
        self.assertEqual(lines.count("S60multimacd restart"), 3)
        self.assertIn("S61rfd start", lines)

    @staticmethod
    def lock_held(lock):
        """True if a process still holds the lock of the script."""
        if not lock.exists():
            return False
        with open(lock, "w") as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False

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
        """A second call while a restart runs (holding the lock) does nothing."""
        lines, held = self.run_script({"multimacd", "rfd", "HMIPServer"}, hold_lock=True)
        self.assertEqual(lines, [])
        self.assertFalse(held)

    def test_lock_is_released_if_killed(self):
        """A run killed with SIGKILL leaves no lock behind for the next run."""
        lines, held = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                      kill9_on_stop=True, returncode=-9)
        self.assertNotIn("S60multimacd restart", lines)
        self.assertFalse(held)
        lines, held = self.run_script({"multimacd", "rfd", "HMIPServer"})
        self.assertIn("S60multimacd restart", lines)

    def test_waits_for_an_orphaned_init_script(self):
        """A run waits until the init script of a killed run has finished."""
        lines, held = self.run_script({"multimacd", "rfd", "HMIPServer"},
                                      orphan_on_mmd=True, returncode=-9)
        done = lines.index("S60multimacd done")
        unmonitors = [i for i, line in enumerate(lines)
                      if line == "monit unmonitor HMIPServer"]
        self.assertEqual(len(unmonitors), 2)
        self.assertLess(done, unmonitors[1])
        self.assertTrue(lines[-1].endswith("RF stack restarted (second-run)"))
        self.assertFalse(held)

    def test_init_scripts_do_not_inherit_the_lock(self):
        """The daemons started by the init scripts must not keep the lock."""
        lines, held = self.run_script({"multimacd", "rfd", "HMIPServer"})
        self.assertIn("S62HMServer start", lines)
        self.assertFalse(any(line.startswith(("fd9", "initlock")) for line in lines))
        self.assertFalse(held)

    def test_image_has_flock(self):
        """The image provides flock (/usr/bin/flock of util-linux) for the lock."""
        config = (ROOT / "buildroot-external/Buildroot.config").read_text()
        self.assertIn("\nBR2_PACKAGE_UTIL_LINUX_BINARIES=y\n", config)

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
