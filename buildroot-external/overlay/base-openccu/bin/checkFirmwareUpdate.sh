#!/bin/sh
# shellcheck shell=dash disable=SC2169,SC3010,SC3015 source=/dev/null
#
# firmware update check script v1.5
# Copyright (c) 2022-2026 Jens Maus <mail@jens-maus.de>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# This script allows to perform an online check for a new firmware version
# available and allow also to perform the update to the new firmware.
#
# Usage:
#   checkFirmwareUpdate.sh [-a] [-r] [-b] [-s] [-f] [-n] [-h] <TARGET_VERSION>
#
# Options:
#   -a: apply firmware update
#   -r: reboot immediately after applying firmware update
#   -b: create backup (*.sbk) in standard path before updating
#   -s: use nightly snapshot
#   -f: force update even if version is equal
#   -n: ignore cached release information and always query online
#   -h: help page
#   TARGET_VERSION: update to a specific version (3.XX.YY.YYYYMMDD)
#
# Exit codes:
#   0: no update available
#   1: update available
#   2: update applied
#   3: update immediately applied
#  >3: error
#
# Notes:
#   As this script is regularly called by external engines (e.g. via
#   system.Exec() in ReGa scripts) which are blocked until the script
#   terminates, all network accesses are time limited and the release
#   information queried from the GitHub API is cached in CACHE_DIR for
#   CACHE_TTL seconds. Expired cache entries are revalidated using a
#   conditional request (ETag) so that unchanged release information does
#   not have to be downloaded again. Concurrent online queries are
#   serialized and concurrent firmware downloads are refused.
#

# Stop on error
set -e

# soure /VERSION
[[ -r /VERSION ]] && . /VERSION

# parse arguments
OPTIND=1 # Reset in case getopts has been used previously in the shell.
APPLY=0
BACKUP=0
SNAPSHOT=0
REBOOT=0
FORCE=0
NOCACHE=0

while getopts "arbsfnh" opt; do
  case "$opt" in
    a) APPLY=1 ;;
    r) REBOOT=1 ;;
    b) BACKUP=1 ;;
    s) SNAPSHOT=1 ;;
    f) FORCE=1 ;;
    n) NOCACHE=1 ;;
    h)
      echo "$0 [-a] [-r] [-b] [-s] [-f] [-n] [-h] <TARGET_VERSION>"
      echo
      echo "Usage:"
      echo "  -a: apply firmware update"
      echo "  -r: reboot immediately after applying firmware update"
      echo "  -b: create backup (*.sbk) in standard path before updating"
      echo "  -s: use nightly snapshot"
      echo "  -f: force update even if version is equal"
      echo "  -n: ignore cached release information and always query online"
      echo "  -h: help page"
      echo "  TARGET_VERSION: update to a specific version (3.XX.YY.YYYYMMDD)"
      exit 4
    ;;
    *) exit 4 ;;
  esac
done
shift $((OPTIND-1))
[ "${1:-}" = "--" ] && shift
TARGET_VERSION="$*"

# public URLs
LATEST_URL="https://api.github.com/repos/openccu/openccu/releases/latest"
SNAPSHOT_URL="https://api.github.com/repos/openccu/openccu/releases/tags/snapshots"
TARGET_URL="https://api.github.com/repos/openccu/openccu/releases/tags/${TARGET_VERSION}"

# network timeouts/limits (seconds)
CURL_CONNECT_TIMEOUT=10   # max. time for name resolution + connection setup
CURL_MAX_TIME=30          # max. total time of a GitHub API request
WGET_TIMEOUT=30           # dns/connect/read (idle) timeout of firmware downloads
WGET_TRIES=3              # max. number of firmware download attempts

# cache/lock settings
CACHE_DIR=/var/cache/checkFirmwareUpdate
CACHE_TTL=3600            # seconds cached release information is used as is
LOCK_DIR=/var/lock
LOCK_TIMEOUT=$((CURL_MAX_TIME + 5))

# make sure temporary files are removed under all circumstances
RELEASES_TMP=""
HEADERS_TMP=""
# shellcheck disable=SC2329 # invoked via trap
cleanup() {
  if [[ -n "${RELEASES_TMP}" ]]; then
    rm -f "${RELEASES_TMP}" || true
  fi
  if [[ -n "${HEADERS_TMP}" ]]; then
    rm -f "${HEADERS_TMP}" || true
  fi
}
trap cleanup EXIT
trap 'exit 4' HUP INT TERM

# if oci platform found we need to reuse the PRODUCT information instead
if [[ "${PLATFORM}" == "oci" ]]; then
  PLATFORM=$(echo "${PRODUCT}" | sed 's/openccu_//')
  EXTENSION="tgz"
elif [[ "${PLATFORM}" == "lxc" ]]; then
  PLATFORM=$(echo "${PRODUCT}" | sed 's/openccu_//')
  EXTENSION="tar.xz"
else
  EXTENSION="zip"
fi

# output currently installed version
echo "Installed version: ${VERSION} (${PLATFORM})"

# select the GitHub API request and the corresponding cache entry
if [[ -z "${TARGET_VERSION}" ]]; then
  if [[ ${SNAPSHOT} -ne 1 ]]; then
    REQUEST_URL=${LATEST_URL}
    CACHE_KEY="latest"
  else
    REQUEST_URL=${SNAPSHOT_URL}
    CACHE_KEY="snapshots"
  fi
else
  REQUEST_URL=${TARGET_URL}
  CACHE_KEY="tag-$(printf '%s' "${TARGET_VERSION}" | tr -c 'A-Za-z0-9._-' '_')"
fi

# prepare cache directory (caching is disabled if it is not usable)
CACHE_JSON=""
CACHE_ETAG=""
TMP_DIR=/tmp
# shellcheck disable=SC2174 # only the cache directory itself needs mode 0700
if mkdir -p -m 0700 "${CACHE_DIR}" 2>/dev/null && [[ -w "${CACHE_DIR}" ]]; then
  CACHE_JSON="${CACHE_DIR}/${CACHE_KEY}.json"
  CACHE_ETAG="${CACHE_DIR}/${CACHE_KEY}.etag"
  TMP_DIR="${CACHE_DIR}"
fi

# use the cached release information if it is younger than CACHE_TTL.
# When applying an update the cache is always revalidated online.
RELEASES_JSON=""
use_fresh_cache() {
  if [[ ${NOCACHE} -eq 1 ]] || [[ ${APPLY} -eq 1 ]] ||
     [[ -z "${CACHE_JSON}" ]] || [[ ! -s "${CACHE_JSON}" ]]; then
    return 1
  fi

  mtime=$(stat -c %Y "${CACHE_JSON}" 2>/dev/null) || return 1
  age=$(( $(date +%s) - mtime ))
  if [[ ${age} -ge 0 ]] && [[ ${age} -lt ${CACHE_TTL} ]]; then
    RELEASES_JSON="${CACHE_JSON}"
    return 0
  fi

  return 1
}

# serialize online queries so that concurrent callers wait (time limited)
# for a running query and then reuse its cached result instead of querying
# the GitHub API themselves.
HAVE_FLOCK=0
if command -v flock >/dev/null 2>&1 &&
   mkdir -p "${LOCK_DIR}" 2>/dev/null && [[ -w "${LOCK_DIR}" ]]; then
  HAVE_FLOCK=1
fi

if ! use_fresh_cache; then
  if [[ ${HAVE_FLOCK} -eq 1 ]] && command exec 8>"${LOCK_DIR}/checkFirmwareUpdate.lock"; then
    if ! flock -w "${LOCK_TIMEOUT}" 8; then
      echo "ERROR: timeout waiting for a concurrently running online update check."
      exit 4
    fi
  fi

  # another instance might have refreshed the cache in the meantime
  if ! use_fresh_cache; then

    # download releases json (temporary files are created within the cache
    # directory so that they can be atomically moved into the cache)
    if ! RELEASES_TMP=$(mktemp "${TMP_DIR}/.releases.XXXXXX") ||
       ! HEADERS_TMP=$(mktemp "${TMP_DIR}/.headers.XXXXXX"); then
      echo "ERROR: could not create temporary files in '${TMP_DIR}'."
      exit 4
    fi

    set -- -L --silent \
           --connect-timeout "${CURL_CONNECT_TIMEOUT}" --max-time "${CURL_MAX_TIME}" \
           -H "Accept: application/vnd.github+json" \
           -D "${HEADERS_TMP}" -o "${RELEASES_TMP}" -w '%{http_code}'

    # perform a conditional request if we have cached release information
    if [[ -n "${CACHE_JSON}" ]] && [[ -s "${CACHE_JSON}" ]] && [[ -s "${CACHE_ETAG}" ]]; then
      set -- "$@" -H "If-None-Match: $(head -n 1 "${CACHE_ETAG}")"
    fi

    CURL_RET=0
    HTTP_CODE=$(/usr/bin/curl "$@" "${REQUEST_URL}") || CURL_RET=$?
    if [[ ${CURL_RET} -ne 0 ]]; then
      case "${CURL_RET}" in
        6)  CURL_ERR="could not resolve host" ;;
        7)  CURL_ERR="could not connect to host" ;;
        28) CURL_ERR="operation timed out" ;;
        *)  CURL_ERR="curl error ${CURL_RET}" ;;
      esac
      echo "ERROR: online update check failed (${CURL_ERR})."
      exit 4
    fi

    case "${HTTP_CODE}" in
      304)
        # cached release information is still up to date
        if [[ -n "${CACHE_JSON}" ]] && [[ -s "${CACHE_JSON}" ]]; then
          touch "${CACHE_JSON}" 2>/dev/null || true
          RELEASES_JSON="${CACHE_JSON}"
        fi
      ;;
      200)
        # only cache valid release information (no error responses)
        if [[ -n "${CACHE_JSON}" ]] &&
           /usr/bin/jq -e '.assets | type == "array"' "${RELEASES_TMP}" >/dev/null 2>&1 &&
           mv -f "${RELEASES_TMP}" "${CACHE_JSON}"; then
          RELEASES_TMP=""
          ETAG=$(sed -n 's/^[Ee][Tt][Aa][Gg]:[[:space:]]*//p' "${HEADERS_TMP}" | tr -d '\r' | tail -n 1)
          if [[ -n "${ETAG}" ]]; then
            printf '%s\n' "${ETAG}" >"${CACHE_ETAG}" || rm -f "${CACHE_ETAG}"
          else
            rm -f "${CACHE_ETAG}"
          fi
          RELEASES_JSON="${CACHE_JSON}"
        else
          RELEASES_JSON="${RELEASES_TMP}"
        fi
      ;;
      *)
        # GitHub API error (e.g. rate limit exceeded, tag not found)
        RELEASES_JSON="${RELEASES_TMP}"
      ;;
    esac
  fi
fi

# if we could download the json file get the available releases
ret=4
if [[ -n "${RELEASES_JSON}" ]] && [[ -s "${RELEASES_JSON}" ]]; then

  # parse json - use (.assets // []) to handle GitHub API error responses
  # gracefully (e.g. rate-limit exceeded, tag not found) which return a JSON
  # object without an "assets" field, making .assets[] fail with "null" error
  AVAILABLE_VERSIONS=$(/usr/bin/jq -r --arg suffix "${TARGET_VERSION}-${PLATFORM}.${EXTENSION}" '(.assets // [])[] | select(.browser_download_url | endswith($suffix)) | .browser_download_url' "${RELEASES_JSON}" 2>/dev/null) || AVAILABLE_VERSIONS=""

  # get LATEST
  LATEST_VERSION_URL=$(echo "${AVAILABLE_VERSIONS}" | head -1)
  LATEST_VERSION=$(echo "${LATEST_VERSION_URL##*/}" | cut -d- -f2)

  # check if not empty
  if [[ -z "${LATEST_VERSION}" ]]; then
    # check if GitHub API returned an error message (e.g. rate limit, not found)
    API_ERR=$(/usr/bin/jq -r '.message // empty' "${RELEASES_JSON}" 2>/dev/null) || API_ERR=""
    if [[ -n "${API_ERR}" ]]; then
      echo "ERROR: GitHub API error: ${API_ERR}"
    else
      echo "ERROR: online update check not working or target version (${TARGET_VERSION}) does not exist."
    fi
    exit ${ret}
  fi

  # online query finished, release lock for concurrent callers
  if [[ ${HAVE_FLOCK} -eq 1 ]]; then
    exec 8>&-
  fi

  if [[ -z "${TARGET_VERSION}" ]]; then
    echo -n "Latest version...: "
  else
    echo -n "Target version...: "
  fi

  if [[ ${SNAPSHOT} -ne 1 ]]; then
    echo "${LATEST_VERSION}"
  else
    echo "$(echo "${LATEST_VERSION_URL##*/}" | cut -d- -f2-3) [snapshot]"
  fi

  # check if we have latest or not
  echo
  if [[ "${VERSION}" != "${LATEST_VERSION}" ]]; then
    echo "Update available to ${LATEST_VERSION} (${PLATFORM})"

    ret=1 # update available
  else
    echo -n "You have the latest version installed"

    if [[ ${FORCE} -eq 1 ]]; then
      echo " (forced apply)"
      ret=1 # update available
    else
      echo
      ret=0 # no update
    fi
  fi

  # check if user wants to apply the update right away
  if [[ ${ret} -eq 1 ]]; then
    if [[ ${APPLY} -eq 1 ]]; then
      echo

      # only allow firmware updates for platforms supporting it
      if [[ "${PLATFORM}" =~ oci_\|lxc_ ]]; then
        echo "ERROR: platform '${PLATFORM}' does not support being updated using this script."
        exit 4 # error
      fi

      # refuse to run concurrently with another firmware update download
      if [[ ${HAVE_FLOCK} -eq 1 ]] && command exec 9>"${LOCK_DIR}/checkFirmwareUpdate.apply.lock"; then
        if ! flock -n 9; then
          echo "ERROR: another firmware update is already in progress."
          exit 4
        fi
      fi

      # create a explicit backup before applying firmware update
      if [[ ${BACKUP} -eq 1 ]]; then
        echo -n "0) Creating backup (*.sbk)... "
        # set default values
        BACKUPDIR=/media/usb0/backup
        # check for external default parameters
        [[ -f /etc/config/CronBackupPath ]] && BACKUPDIR=$(cat /etc/config/CronBackupPath)
        # check if backup directory exists
        if [[ -d "${BACKUPDIR}" ]]; then
          if ! /bin/createBackup.sh "${BACKUPDIR}"; then
            echo "ERROR: could not create backup in '${BACKUPDIR}'"
            exit 4
          fi
          echo "created backup in '${BACKUPDIR}', OK"
        else
          echo "ERROR: missing '${BACKUPDIR}' backup directory."
          exit 4
        fi
      fi

      echo "1) Downloading update files... "
      FILENAME="/usr/local/tmp/${LATEST_VERSION_URL##*/}"

      # clear previous runs
      rm -f "/usr/local/.firmwareUpdate"
      rm -f "${FILENAME}"
      rm -f "${FILENAME}.sha256"

      # perform downloads (time limited, a failed download removes
      # incomplete files so that it is reported as error below)
      if ! /usr/bin/wget -q --show-progress --timeout="${WGET_TIMEOUT}" --tries="${WGET_TRIES}" \
                         -P /usr/local/tmp "${LATEST_VERSION_URL}" "${LATEST_VERSION_URL}.sha256"; then
        rm -f "${FILENAME}" "${FILENAME}.sha256"
      fi

      # next step: check sha256 checksum
      if [[ -f "${FILENAME}" ]] && [[ -f "${FILENAME}.sha256" ]]; then
        echo -n "2) Performing SHA256 checksum check... "
        SHA256_DL=$(cut -d" " -f1 "${FILENAME}.sha256")
        SHA256_FN=$(/usr/bin/sha256sum "${FILENAME}" | cut -d" " -f1)

        # check if computed and downloaded sha256 matches
        if [[ "${SHA256_DL}" == "${SHA256_FN}" ]]; then
          echo "OK (${SHA256_DL})"

          # create symbolic link
          echo -n "3) Scheduling firmware update for next boot cycle... "
          /bin/ln -sfn "${FILENAME}" "/usr/local/.firmwareUpdate"
          if [[ -L /usr/local/.firmwareUpdate ]]; then
            touch /usr/local/.recoveryMode
            if [[ -f /usr/local/.recoveryMode ]]; then
              echo "OK"
              ret=2 # update applied

              # reboot if requested
              if [[ ${REBOOT} -eq 1 ]]; then
                echo -n "4) Rebooting immediately... "
                /sbin/reboot
                echo "OK"
                ret=3 # update applied immediately
              fi
            else
              echo "ERROR: could not schedule firmware update"
            fi
          else
            echo "ERROR: could not create symbolic link"
            ret=4 # error
          fi
        else
          echo "ERROR: checksum does not match (${SHA256_FN})"
          ret=4 # error
        fi
      else
        echo "ERROR: could not download update files."
        ret=4
      fi
    fi
  fi
else
  echo "ERROR: online update check not working (no data received)."
fi

exit ${ret}
