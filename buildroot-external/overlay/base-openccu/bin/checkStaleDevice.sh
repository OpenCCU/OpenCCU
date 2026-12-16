#!/bin/sh
# shellcheck shell=dash
#
# Helper script to check if a daemon still holds a device node which was
# removed in the meantime (cf. https://github.com/OpenCCU/OpenCCU/issues/3968).
#
# rfd and HMIPServer talk to the RF module through the /dev/mmd_bidcos and
# /dev/mmd_hmip slave devices of the eq3_char_loop driver if multimacd is
# used. If multimacd is restarted (e.g. by monit after a crash) the driver
# (eq3_char_loop >= 1.6) hangs up all open slave connections and removes
# their device nodes, and the new multimacd creates new ones. Neither rfd nor
# HMIPServer re-open their device in that case, so they have to be restarted.
# Older versions of the driver keep the device nodes, but the open connections
# are dead as well: a daemon which was started before the running multimacd and
# holds such a device has to be restarted, too.
#
# Usage: checkStaleDevice.sh <pidfile> [<device pattern>]
#
# Without a device pattern /dev/mmd_* and /dev_host/mmd_* are checked, as in a
# docker/OCI container /dev/mmd_* are links to the devices in /dev_host and the
# kernel reports the latter for the open files. The script prints the stale
# device and returns 1 if the process of <pidfile> holds a removed device
# node matching the pattern and a new device node with the same name exists
# already, otherwise (also if the process does not run) it returns 0.
# As long as the new device node is missing (e.g. while multimacd is still
# starting), a restart would not help: S61rfd would even disable the RF
# interface in rfd.conf if /dev/mmd_bidcos is missing.
# It also returns 1 if the process is older than the running multimacd and
# holds a device node matching the pattern.
#

PIDFILE=${1}

if [ -z "${2}" ]; then
  /bin/sh "${0}" "${PIDFILE}" '/dev/mmd_*' || exit 1
  exec /bin/sh "${0}" "${PIDFILE}" '/dev_host/mmd_*'
fi
PATTERN=${2}

[ -r "${PIDFILE}" ] || exit 0
PID=$(cat "${PIDFILE}" 2>/dev/null)
{ [ -n "${PID}" ] && [ -d "/proc/${PID}/fd" ]; } || exit 0

# Nothing can be stale as long as no device node matching the pattern exists
# (e.g. if multimacd is not used), so skip scanning the fds in that case.
found=0
# expand the pattern as a glob, but do not split it at whitespace
IFS=''
# shellcheck disable=SC2086
for dev in ${PATTERN}; do
  if [ -c "${dev}" ]; then
    found=1
    break
  fi
done
[ ${found} -eq 1 ] || exit 0

# start time of a process in clock ticks since boot. The name in the second
# field may contain blanks, so count the fields behind its closing bracket.
started() {
  sed 's/^.*) //' "/proc/${1}/stat" 2>/dev/null | cut -d' ' -f20
}

# set to 1 if multimacd was (re)started after the process
outlived=0
MPID=$(cat /var/run/multimacd.pid 2>/dev/null)
if [ -n "${MPID}" ] && [ "$(cat "/proc/${MPID}/comm" 2>/dev/null)" = "multimacd" ]; then
  own=$(started "${PID}")
  other=$(started "${MPID}")
  if [ -n "${own}" ] && [ -n "${other}" ] && [ "${own}" -lt "${other}" ]; then
    outlived=1
  fi
fi

# List all fds with a single ls call, as forking a readlink for each fd caused
# a high CPU load for processes with thousands of open fds like HMIPServer, cf.
# https://github.com/OpenCCU/OpenCCU/issues/4546
# Unless multimacd is newer than the process, only removed files matter.
# The fd names are plain numbers, so parsing the ls output is safe here.
# shellcheck disable=SC2010
if [ ${outlived} -eq 1 ]; then
  fds=$(ls -ln "/proc/${PID}/fd/" 2>/dev/null | grep ' -> ')
else
  fds=$(ls -ln "/proc/${PID}/fd/" 2>/dev/null | grep ' (deleted)$')
fi
[ -n "${fds}" ] || exit 0

while IFS= read -r line; do
  target=${line#* -> }
  # shellcheck disable=SC2254
  case "${target}" in
    ${PATTERN}" (deleted)")
      dev=${target%" (deleted)"}
      if [ -c "${dev}" ]; then
        echo "${dev} held by PID ${PID} is stale"
        exit 1
      fi
    ;;
    ${PATTERN})
      if [ ${outlived} -eq 1 ]; then
        echo "${target} held by PID ${PID} was opened before multimacd restarted"
        exit 1
      fi
    ;;
  esac
done <<EOF
${fds}
EOF

exit 0
