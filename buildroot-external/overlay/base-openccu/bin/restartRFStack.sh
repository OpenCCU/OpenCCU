#!/bin/sh
# shellcheck shell=dash
#
# Restarts the RF stack - multimacd, rfd and HMIPServer - in one go and in
# the right order (cf. https://github.com/OpenCCU/OpenCCU/issues/4774).
#
# It is called by monit if the HB-RF-ETH had to start a new session (e.g.
# after a restart of the gateway) while the radio module was in use, as the
# state of the radio module is unknown then. Restarting only multimacd left
# rfd and HMIPServer with the removed /dev/mmd_* devices until the
# rfdDevice/HMIPServerDevice checks restarted them two or more monit cycles
# later. In that window radio commands failed, rfd set UNREACH for the
# devices it tried to reach and, as the restarted rfd does not know the old
# UNREACH state, the service messages were never cleared.
#
# The script
#  - stops monit from monitoring the daemons, so that monit does not restart
#    them in between,
#  - stops HMIPServer and rfd, restarts multimacd, waits until the new
#    /dev/mmd_* devices exist (S61rfd would otherwise disable the RF interface
#    in rfd.conf) and starts rfd and HMIPServer again; if the devices do not
#    appear after a second multimacd restart, rfd and HMIPServer stay stopped
#    and a WatchDog alarm asks for a reboot,
#  - with an HB-RF-ETH, restarts multimacd only while the board is connected
#    and only takes it as restarted if it has the radio module open: started
#    without the board it keeps running without the module, and the returning
#    board does not flag that as a lost session,
#  - and resumes monitoring, also if it is ended early (e.g. by a signal).
# Only the daemons running when it starts are restarted. Without multimacd
# (rfd and HMIPServer use the radio module directly) only rfd and HMIPServer
# are restarted, which also closes the stale connection of the HB-RF-ETH.
#
# Usage: restartRFStack.sh [<reason>]
#

MONIT=/usr/bin/monit
TRIGGERALARM=/bin/triggerAlarm.tcl
INITD=/etc/init.d
RUNDIR=/var/run
DEVDIR=/dev
PROCDIR=/proc
HMMODE=/var/hm_mode
ETHDIR=/sys/class/hb-rf-eth/hb-rf-eth
LOCK=/var/run/restartRFStack.lock
INITLOCK=/var/run/restartRFStack.init.lock
# set while the HB-RF-ETH was away during a restart of multimacd
OUTAGE=/var/run/restartRFStack.outage
WATCHER=""
# flock of util-linux (BusyBox's applet lacks -o)
FLOCK=flock
# seconds to wait for monit to unmonitor a service and for the devices of
# multimacd to appear
TIMEOUT=60
# seconds between the log lines while waiting for an HB-RF-ETH
BOARD_LOG=600

REASON=${1:-requested}

log() {
  logger -t restartRFStack -p user.info "$*"
}

# returns 0 if the process of the pidfile is running
is_running() {
  local pid
  [ -r "${1}" ] || return 1
  pid=$(cat "${1}" 2>/dev/null)
  [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null
}

# wait until monit no longer monitors a service, as monit handles an
# unmonitor request asynchronously in its next cycle
wait_unmonitored() {
  local i=0
  while [ ${i} -lt ${TIMEOUT} ]; do
    if ${MONIT} status "${1}" 2>/dev/null | grep -q "monitoring status[[:space:]]*Not monitored"; then
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  log "monit did not stop monitoring ${1} within ${TIMEOUT}s"
  return 1
}

# returns 0 if the devices of multimacd exist
devices_present() {
  [ -c "${DEVDIR}/mmd_bidcos" ] && [ -c "${DEVDIR}/mmd_hmip" ]
}

# wait until the devices of multimacd exist
wait_devices() {
  local i=0
  while [ ${i} -lt ${TIMEOUT} ]; do
    if devices_present; then
      return 0
    fi
    sleep 1
    i=$((i + 1))
  done
  return 1
}

# returns 0 if the radio module is connected through an HB-RF-ETH
eth_used() {
  grep -qs "DEVTYPE=.HB-RF-ETH@" "${HMMODE}"
}

# returns 1 while an HB-RF-ETH in use is not connected
board_connected() {
  ! eth_used || [ "$(cat "${ETHDIR}/is_connected" 2>/dev/null)" != "0" ]
}

# waits without a limit: giving up would leave rfd and HMIPServer stopped for
# good, as a later restart only restarts running daemons. A board that stays
# away is reported by the monit check hb_rf_eth-Check ("no connection"), and
# the wait is logged again every ${BOARD_LOG} seconds
wait_board() {
  local i=0
  board_connected && return 0
  log "waiting for the HB-RF-ETH to connect again (${REASON})"
  while ! board_connected; do
    sleep 1
    i=$((i + 1))
    if [ $((i % BOARD_LOG)) -eq 0 ]; then
      log "HB-RF-ETH still not connected after ${i}s, restart of the RF stack waits (${REASON})"
    fi
  done
}

# returns 0 if multimacd has the radio module of an HB-RF-ETH open
module_open() {
  eth_used || return 0
  local fd
  for fd in "${PROCDIR}/$(cat "${RUNDIR}/multimacd.pid" 2>/dev/null)/fd/"*; do
    case "$(readlink "${fd}")" in
      *raw-uart*) return 0 ;;
    esac
  done
  return 1
}

stop_watcher() {
  [ -n "${WATCHER}" ] || return 0
  kill "${WATCHER}" 2>/dev/null
  wait "${WATCHER}" 2>/dev/null
  WATCHER=""
}

# restart multimacd once and wait for its devices and the radio module. With an
# HB-RF-ETH, ${OUTAGE} is created if the board was away at any moment meanwhile:
# that can let the attempt fail although the board is back at its end
attempt_multimacd() {
  local rc=0
  rm -f "${OUTAGE}"
  if eth_used; then
    while kill -0 $$ 2>/dev/null; do
      board_connected || : >"${OUTAGE}"
      sleep 1
    done 9>&- &
    WATCHER=$!
  fi
  initd S60multimacd restart
  { wait_devices && module_open; } || rc=1
  stop_watcher
  board_connected || : >"${OUTAGE}"
  return ${rc}
}

# restart multimacd until it has its devices and the radio module. Gives up
# after two attempts with the board connected; an attempt during which the
# board went away does not count
restart_multimacd() {
  local tries=0
  while :; do
    wait_board
    attempt_multimacd && return 0
    [ -e "${OUTAGE}" ] || tries=$((tries + 1))
    [ ${tries} -ge 2 ] && return 1
    log "/dev/mmd_bidcos or /dev/mmd_hmip missing after restarting multimacd, retrying"
  done
}

monitor() {
  ${MONIT} monitor "${1}" >/dev/null 2>&1
}

# Run an init script without the fd of the lock, so that the daemons it
# starts do not hold the lock. flock holds the init lock while the init script
# runs, also if this script is killed in the meantime; with -o the init script
# (and the daemons it starts) do not get its fd either.
initd() {
  ${FLOCK} -o "${INITLOCK}" "${INITD}/${1}" "${2}" 9>&-
}

# resume monitoring of a daemon and of its stale device check
resume() {
  monitor "${1}" || return 1
  case "${1}" in
    rfd|HMIPServer) monitor "${1}Device" || return 1 ;;
  esac
  return 0
}

# the daemons not monitored by monit at the moment
UNMONITORED=""
# set to 1 once multimacd is restarted
MULTIMACD_RESTARTED=0

# Without the devices of multimacd, starting rfd would disable its RF
# interface in rfd.conf and nothing would start it again once the devices
# appear: leave rfd and HMIPServer stopped and unmonitored, keep monit
# watching multimacd and ask for a reboot, which sets up the RF stack again.
without_devices() {
  log "/dev/mmd_bidcos or /dev/mmd_hmip missing, rfd and HMIPServer not started (${REASON})"
  "${TRIGGERALARM}" "RF stack: radio module devices missing after restart (${REASON}), reboot required" "WatchDog: rf-stack-restart" true
  case " ${UNMONITORED} " in
    *" multimacd "*) UNMONITORED="multimacd" ;;
    *) UNMONITORED="" ;;
  esac
}

# shellcheck disable=SC2329,SC2317 # only called from the EXIT trap
cleanup() {
  local service
  stop_watcher
  # ended early: never leave the RF stack without the monit watchdog, but do
  # not let monit start rfd and HMIPServer while multimacd lacks its devices
  if [ "${MULTIMACD_RESTARTED}" -eq 1 ] && ! { devices_present && module_open; }; then
    case " ${UNMONITORED} " in
      *" rfd "*|*" HMIPServer "*) without_devices ;;
    esac
  fi
  for service in ${UNMONITORED}; do
    resume "${service}"
  done
}

# Only one restart at a time: monit repeats the check while the session of
# the HB-RF-ETH is still flagged as lost. The kernel holds the lock on fd 9
# and releases it when the script ends in any way, also on SIGKILL, so no
# lock is ever left behind. The daemons started by the init scripts must not
# inherit fd 9, as they would keep holding the lock (see initd()).
exec 9>"${LOCK}" || exit 0
${FLOCK} -n 9 || exit 0
# an init script started by a run that was killed may still be running: wait
# until it has finished before looking at the daemons
if ! ${FLOCK} -w "${TIMEOUT}" "${INITLOCK}" true 9>&-; then
  log "an init script of an earlier restart is still running, trying again with the next check"
  exit 0
fi
trap cleanup EXIT
# dash and BusyBox ash do not run the EXIT trap on a fatal signal
trap 'exit 1' HUP INT TERM

MULTIMACD=0
RFD=0
HMIPSERVER=0
is_running "${RUNDIR}/multimacd.pid" && MULTIMACD=1
is_running "${RUNDIR}/rfd.pid" && RFD=1
is_running "${RUNDIR}/HMIPServer.pid" && HMIPSERVER=1

if [ ${MULTIMACD} -eq 0 ] && [ ${RFD} -eq 0 ] && [ ${HMIPSERVER} -eq 0 ]; then
  log "nothing to restart (${REASON})"
  exit 0
fi

log "restarting the RF stack (${REASON}): multimacd=${MULTIMACD} rfd=${RFD} HMIPServer=${HMIPSERVER}"

# stop monit from restarting the daemons in between; unmonitoring rfd and
# HMIPServer also unmonitors their rfdDevice/HMIPServerDevice checks
SERVICES=""
[ ${HMIPSERVER} -eq 1 ] && SERVICES="${SERVICES} HMIPServer"
[ ${RFD} -eq 1 ] && SERVICES="${SERVICES} rfd"
[ ${MULTIMACD} -eq 1 ] && SERVICES="${SERVICES} multimacd"
for service in ${SERVICES}; do
  UNMONITORED="${UNMONITORED} ${service}"
  ${MONIT} unmonitor "${service}" >/dev/null 2>&1
done
# a daemon still monitored could be started again by monit before the new
# /dev/mmd_* devices exist: give up and leave it to the next run of the check
for service in ${SERVICES}; do
  if ! wait_unmonitored "${service}"; then
    log "RF stack not restarted (${REASON}), trying again with the next check"
    exit 1
  fi
done

[ ${HMIPSERVER} -eq 1 ] && initd S62HMServer stop
[ ${RFD} -eq 1 ] && initd S61rfd stop
if [ ${MULTIMACD} -eq 1 ]; then
  MULTIMACD_RESTARTED=1
  # S60multimacd gives up after a while; restart_multimacd tries again
  if ! restart_multimacd; then
    without_devices
    exit 1
  fi
fi
[ ${RFD} -eq 1 ] && initd S61rfd start
[ ${HMIPSERVER} -eq 1 ] && initd S62HMServer start

# monitoring a check also monitors the services it depends on, but not the
# other way round: resume the stale device checks explicitly
# keep the daemons monit refused to monitor again for one more try by the
# EXIT trap and report the failure
FAILED=""
for service in multimacd rfd HMIPServer; do
  case " ${UNMONITORED} " in
    *" ${service} "*) resume "${service}" || FAILED="${FAILED} ${service}" ;;
  esac
done
UNMONITORED=${FAILED}

if [ -n "${FAILED}" ]; then
  log "RF stack restarted (${REASON}), but monit did not resume monitoring of${FAILED}"
  exit 1
fi
log "RF stack restarted (${REASON})"
exit 0
