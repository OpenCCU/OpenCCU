#!/bin/sh
# checkLink.sh <interface> - check the link of a network interface for monit
#
# monit logs an error each time a check fails. Without a link, e.g. if only
# wlan0 is used, this would be one line per monit cycle (13 seconds). A lost
# link is therefore reported immediately only once. After that the script
# waits for the link and reports a missing one only once per hour. In the
# meantime monit keeps the last result and does not run dependent checks.
#
# Exit codes:
#   0 = link available
#   1 = no link or no such interface

CARRIER="/sys/class/net/${1:?interface missing}/carrier"
LOST="/var/run/checkLink-${1}.lost"

# reading fails if the interface is down
hasLink() {
  [ "$(cat "${CARRIER}" 2>/dev/null)" = "1" ]
}

if [ -e "${LOST}" ]; then
  # keep the total below the timeout set in monitrc
  i=0
  while [ "${i}" -lt 720 ] && ! hasLink; do
    sleep 5
    i=$((i + 1))
  done
fi

if hasLink; then
  rm -f "${LOST}"
  exit 0
fi

touch "${LOST}"
echo "no link"
exit 1
