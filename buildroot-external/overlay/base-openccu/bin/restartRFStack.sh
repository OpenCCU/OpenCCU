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
LOCK=/var/run/restartRFStack.lock
# seconds to wait for monit to unmonitor a service and for the devices of
# multimacd to appear
TIMEOUT=60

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

monitor() {
  ${MONIT} monitor "${1}" >/dev/null 2>&1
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
  # ended early: never leave the RF stack without the monit watchdog, but do
  # not let monit start rfd and HMIPServer while multimacd lacks its devices
  if [ "${MULTIMACD_RESTARTED}" -eq 1 ] && ! devices_present; then
    case " ${UNMONITORED} " in
      *" rfd "*|*" HMIPServer "*) without_devices ;;
    esac
  fi
  for service in ${UNMONITORED}; do
    resume "${service}"
  done
  rm -f "${LOCK}"
}

# returns 0 if the pid a lock symlink points to is a running process
lock_alive() {
  local pid
  pid=$(readlink "${1}" 2>/dev/null)
  [ -n "${pid}" ] && kill -0 "${pid}" 2>/dev/null
}

# Only one restart at a time: monit repeats the check while the session of
# the HB-RF-ETH is still flagged as lost. The lock is a symlink to the pid of
# its owner, so the lock and its owner are created in one atomic step. A lock
# left behind by a restart that did not finish is taken over under a second
# lock, so that two runs finding the same stale lock cannot both remove it and
# one of them the lock the other one just took.
acquire_lock() {
  local owner rc
  ln -s "$$" "${LOCK}" 2>/dev/null && return 0
  lock_alive "${LOCK}" && return 1
  owner=$(readlink "${LOCK}" 2>/dev/null)
  if ! ln -s "$$" "${LOCK}.takeover" 2>/dev/null; then
    # another run takes it over; remove a takeover lock left behind, the next
    # run of the check takes over then
    lock_alive "${LOCK}.takeover" || rm -f "${LOCK}.takeover"
    return 1
  fi
  # remove the stale lock only if no other run took it over in the meantime
  if [ "$(readlink "${LOCK}" 2>/dev/null)" = "${owner}" ]; then
    rm -f "${LOCK}"
  fi
  ln -s "$$" "${LOCK}" 2>/dev/null
  rc=$?
  rm -f "${LOCK}.takeover"
  return ${rc}
}

acquire_lock || exit 0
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

[ ${HMIPSERVER} -eq 1 ] && "${INITD}/S62HMServer" stop
[ ${RFD} -eq 1 ] && "${INITD}/S61rfd" stop
if [ ${MULTIMACD} -eq 1 ]; then
  MULTIMACD_RESTARTED=1
  "${INITD}/S60multimacd" restart
  # S60multimacd gives up after a while; try once more
  if ! wait_devices; then
    log "/dev/mmd_bidcos or /dev/mmd_hmip missing after restarting multimacd, retrying"
    "${INITD}/S60multimacd" restart
    if ! wait_devices; then
      without_devices
      exit 1
    fi
  fi
fi
[ ${RFD} -eq 1 ] && "${INITD}/S61rfd" start
[ ${HMIPSERVER} -eq 1 ] && "${INITD}/S62HMServer" start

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
