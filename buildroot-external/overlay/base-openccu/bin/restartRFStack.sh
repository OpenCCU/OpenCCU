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
#  - stops HMIPServer and rfd, restarts multimacd (which waits until the new
#    /dev/mmd_* devices are ready) and starts rfd and HMIPServer again,
#  - and resumes monitoring.
# Only the daemons running when it starts are restarted. Without multimacd
# (rfd and HMIPServer use the radio module directly) only rfd and HMIPServer
# are restarted, which also closes the stale connection of the HB-RF-ETH.
#
# Usage: restartRFStack.sh [<reason>]
#

MONIT=/usr/bin/monit
INITD=/etc/init.d
RUNDIR=/var/run
LOCKDIR=/var/run/restartRFStack.lock
# seconds to wait for monit to unmonitor a service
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
}

monitor() {
  ${MONIT} monitor "${1}" >/dev/null 2>&1
}

# only one restart at a time: monit repeats the check while the session of
# the HB-RF-ETH is still flagged as lost
if ! mkdir "${LOCKDIR}" 2>/dev/null; then
  lockpid=$(cat "${LOCKDIR}/pid" 2>/dev/null)
  if [ -n "${lockpid}" ] && kill -0 "${lockpid}" 2>/dev/null; then
    exit 0
  fi
  # a lock left behind by a restart that did not finish
  rm -rf "${LOCKDIR}"
  mkdir "${LOCKDIR}" 2>/dev/null || exit 0
fi
echo $$ >"${LOCKDIR}/pid"
trap 'rm -rf "${LOCKDIR}"' EXIT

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
  ${MONIT} unmonitor "${service}" >/dev/null 2>&1
done
for service in ${SERVICES}; do
  wait_unmonitored "${service}"
done

[ ${HMIPSERVER} -eq 1 ] && "${INITD}/S62HMServer" stop
[ ${RFD} -eq 1 ] && "${INITD}/S61rfd" stop
[ ${MULTIMACD} -eq 1 ] && "${INITD}/S60multimacd" restart
[ ${RFD} -eq 1 ] && "${INITD}/S61rfd" start
[ ${HMIPSERVER} -eq 1 ] && "${INITD}/S62HMServer" start

# monitoring a check also monitors the services it depends on, but not the
# other way round: resume the stale device checks explicitly
if [ ${MULTIMACD} -eq 1 ]; then
  monitor multimacd
fi
if [ ${RFD} -eq 1 ]; then
  monitor rfd
  monitor rfdDevice
fi
if [ ${HMIPSERVER} -eq 1 ]; then
  monitor HMIPServer
  monitor HMIPServerDevice
fi

log "RF stack restarted (${REASON})"
exit 0
