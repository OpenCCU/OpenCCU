#!/bin/sh
# shellcheck shell=dash
#
# Applies open pull requests of OpenCCU-Base to a running OpenCCU test system.
# https://raw.githubusercontent.com/OpenCCU/OpenCCU/master/scripts/apply-base-pr.sh
#
# Copyright (c) 2026 Jens Maus <mail@jens-maus.de>
# Apache 2.0 License applies
#
# Usage (as root on the OpenCCU system):
# wget -qO /tmp/apply-base-pr.sh https://raw.githubusercontent.com/OpenCCU/OpenCCU/master/scripts/apply-base-pr.sh
# sh /tmp/apply-base-pr.sh 479
#
# The script downloads the OpenCCU-Base sources the running system was built
# from, applies the changes of the pull requests to them, generates the
# affected files (webui.js, style.css, ...) from both source trees the way the
# openccu-base package does and installs the files that differ. The replaced
# files are saved in the root filesystem: "--revert" restores them and a
# firmware update removes them together with the applied changes.
#
# It runs under BusyBox ash with the tools of an OpenCCU system (curl, tar,
# tclsh, node). Keep its path mapping and its generators in line with
# buildroot-external/package/openccu-base/openccu-base.mk and stage_assets.sh;
# scripts/testcases/build/test_apply_base_pr.py compares both.
#

set -u
export LC_ALL=C

SCRIPT_VERSION="1.0"
SCRIPT_NAME="apply-base-pr.sh"

# The following variables only exist for the test suite, which runs the
# script against a directory tree and local files instead of a real system.
ROOT=${APPLY_BASE_PR_ROOT:-}
GITHUB_URL=${APPLY_BASE_PR_GITHUB_URL:-https://github.com}
RAW_URL=${APPLY_BASE_PR_RAW_URL:-https://raw.githubusercontent.com}
API_URL=${APPLY_BASE_PR_API_URL:-https://api.github.com}
CODELOAD_URL=${APPLY_BASE_PR_CODELOAD_URL:-https://codeload.github.com}
PLATFORM=${APPLY_BASE_PR_PLATFORM:-}

BASE_REPO="OpenCCU/OpenCCU-Base"
OS_REPO="OpenCCU/OpenCCU"
BASE_MK="buildroot-external/package/openccu-base/openccu-base.mk"
# a file which every published snapshot changes
SNAPSHOT_FILE="home-assistant-addon-dev/config.yaml"
STATE_DIR="${ROOT}/usr/share/apply-base-pr"
# directory of the kept source archives (--keep) in the directory for
# temporary files
CACHE_NAME="apply-base-pr-cache"
TCLSH=${TCLSH:-tclsh}
NODE=${NODE:-node}

TAB=$(printf '\t')

COMMAND="apply"
BASE_REF=""
WORK_PARENT=""
DRY_RUN=0
SHOW_DIFF=0
ASSUME_YES=0
FORCE=0
PARTIAL=0
RESTART=1
KEEP=0
PRUNE_CACHE=0
VERBOSE=0
PRS=""
# the generators (webui, tcl) which wait for the confirmation, see generator_code
DEFERRED=""

WORK=""
ARCHIVE=""
ARCHIVE_PREFIX=""
# the download of the sources which is not complete yet, see fetch_base
PART=""
REMOUNTED=0
LOCK=""
GUARD=""

################################################################################
# output and cleanup

msg() {
  printf '%s\n' "$*"
}

info() {
  printf '==> %s\n' "$*"
}

detail() {
  if [ "${VERBOSE}" -eq 1 ]; then
    printf '    %s\n' "$*"
  fi
}

warn() {
  printf 'WARNING: %s\n' "$*" >&2
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

cleanup() {
  if [ "${REMOUNTED}" -eq 1 ]; then
    sync
    if ! mount -o remount,ro "${ROOT}/" 2>/dev/null; then
      warn "the root filesystem could not be remounted read-only, please reboot"
    fi
    REMOUNTED=0
  fi
  if [ -n "${WORK}" ] && [ -d "${WORK}" ]; then
    rm -rf "${WORK}"
  fi
  if [ -n "${PART}" ]; then
    # with --keep it is not in the working directory
    rm -f "${PART}"
    PART=""
  fi
  if [ -n "${LOCK}" ]; then
    rm -f "${LOCK}/pid"
    rmdir "${LOCK}" 2>/dev/null
    LOCK=""
  fi
  release_guard
}

# release_guard: removes the guard of acquire_lock, if this run created it
release_guard() {
  if [ -n "${GUARD}" ]; then
    rmdir "${GUARD}" 2>/dev/null
    GUARD=""
  fi
}

# acquire_lock: only one run at a time may change the system and the saved
# state. The lock is released by cleanup().
acquire_lock() {
  local dir lock pid

  # kept in memory on an OpenCCU system, so a reboot removes a stale lock
  for dir in "${ROOT}/var/run" "${ROOT}/tmp" ""; do
    [ -n "${dir}" ] && [ -d "${dir}" ] && break
  done
  [ -n "${dir}" ] || return 0
  lock="${dir}/${SCRIPT_NAME%.sh}.lock"

  # Only one run at a time takes the lock or looks at the one of another
  # run, until its process id is in the lock. Otherwise a run which takes
  # over the lock of a killed run could remove the lock another run just
  # created.
  # A run which is stopped removes its guard (see cleanup). No signal may
  # stop it between the two commands which create the guard and note it.
  trap '' INT TERM HUP
  if mkdir "${lock}.guard" 2>/dev/null; then
    GUARD="${lock}.guard"
  fi
  trap 'exit 130' INT
  trap 'exit 143' TERM HUP
  [ -n "${GUARD}" ] ||
    die "another run of this script is taking the lock ${lock}
       (remove ${lock}.guard if no other run is active)"
  if ! mkdir "${lock}" 2>/dev/null; then
    pid=$(cat "${lock}/pid" 2>/dev/null)
    case "${pid}" in
      '' | *[!0-9]*)
        die "another run of this script holds the lock ${lock}
       (remove that directory if no other run is active)"
        ;;
    esac
    if kill -0 "${pid}" 2>/dev/null; then
      die "another run of this script is active (process ${pid}, lock ${lock})"
    fi
    # left behind by a run which was killed
    rm -f "${lock}/pid"
    rmdir "${lock}" 2>/dev/null
    if ! mkdir "${lock}" 2>/dev/null; then
      die "cannot create the lock ${lock}"
    fi
  fi
  echo "$$" >"${lock}/pid"
  LOCK="${lock}"
  release_guard
}

usage() {
  cat <<EOF
${SCRIPT_NAME} ${SCRIPT_VERSION} - apply OpenCCU-Base pull requests to a test system

Usage: ${SCRIPT_NAME} [options] <pull request> [<pull request> ...]
       ${SCRIPT_NAME} --status
       ${SCRIPT_NAME} --revert

Applies the changes of the given pull requests of ${BASE_REPO} to the
running system. The pull requests of an earlier run are reverted first, so
the system always holds exactly the pull requests of the last run.

Options:
  -n, --dry-run     only show the files which would be changed
  -d, --diff        show the changes of the installed files as a diff
  -y, --yes         do not ask for confirmation
  -f, --force       also replace files which differ from the expected original
  -p, --partial     apply pull requests with changes that cannot be applied
                    (compiled programs, device descriptions) without them
      --no-restart  do not restart the services which use the changed files
  -k, --keep        keep the downloaded source archive for the next run
      --prune-cache remove the kept source archives of other OpenCCU-Base
                    versions than the one of this system
      --base <ref>  OpenCCU-Base commit or tag the system was built from
                    (default: read from the system)
      --workdir <dir>
                    directory for temporary files (default: /usr/local/tmp)
  -v, --verbose     list every file of the pull requests
  -h, --help        show this help
  -V, --version     show the version of this script

Use it on test systems only: the code of a pull request is not reviewed and
runs with root permissions. None of it runs for --dry-run or before the
confirmation. If a pull request changes code which creates files of the
system, these files are created and compared after the confirmation, or
right away with --yes.
EOF
}

################################################################################
# helpers

have() {
  command -v "$1" >/dev/null 2>&1
}

require_tools() {
  local tool
  for tool in "$@"; do
    have "${tool}" || die "required program not found: ${tool}"
  done
}

# fetch <url> <output file> [api]
fetch() {
  if [ "${3:-}" = "api" ] && [ -n "${GITHUB_TOKEN:-}" ]; then
    curl -fsSL --retry 2 -H "Authorization: Bearer ${GITHUB_TOKEN}" -o "$2" "$1"
  else
    curl -fsSL --retry 2 -o "$2" "$1"
  fi
}

urlencode_path() {
  printf '%s' "$1" | sed -e 's/%/%25/g' -e 's/ /%20/g' -e 's/#/%23/g' -e 's/?/%3F/g'
}

file_mode() {
  stat -c '%a' "$1"
}

file_size_kb() {
  local bytes
  bytes=$(stat -c '%s' "$1" 2>/dev/null || echo 0)
  echo $(((bytes + 1023) / 1024))
}

reverse_lines() {
  awk '{ line[NR] = $0 } END { for (i = NR; i > 0; i--) print line[i] }' "$1"
}

system_value() {
  sed -n "s/^$1=//p" "${ROOT}/VERSION" 2>/dev/null | head -n 1
}

platform() {
  if [ -z "${PLATFORM}" ]; then
    case "$(uname -m)" in
      aarch64) PLATFORM="aarch64-linux-gnu" ;;
      arm*) PLATFORM="arm-linux-gnueabihf" ;;
      x86_64) PLATFORM="x86_64-linux-gnu" ;;
      i?86) PLATFORM="i686-linux-gnu" ;;
      *) PLATFORM="unknown" ;;
    esac
  fi
  echo "${PLATFORM}"
}

################################################################################
# mapping of the OpenCCU-Base source tree to the installed system
#
# classify <source path> sets
#   CLS_KIND    static       installed as CLS_TARGET (relative to /)
#               source       input of a generated file only
#               skip         not part of the installed system
#               unsupported  cannot be applied by this script (CLS_NOTE)
#   CLS_GEN     generated files the path is an input of ("webui", "tcl" or "")

classify() {
  local path="$1"

  CLS_KIND="skip"
  CLS_TARGET=""
  CLS_GEN=""
  CLS_NOTE=""

  case "${path}" in
    */CHANGELOG.md | CHANGELOG.md | *.md | tests/* | docs/* | .github/* | scripts/* | licenses/* | .*)
      ;;
    CMakeLists.txt | */CMakeLists.txt | CMakePresets.json | cmake/* | Makefile | */Makefile | *.cmake)
      CLS_KIND="unsupported"
      CLS_NOTE="build system"
      ;;
    build-tools/*)
      CLS_KIND="unsupported"
      CLS_NOTE="build tool"
      ;;
    src/webui/www_source/*)
      CLS_KIND="source"
      CLS_GEN="webui"
      ;;
    src/webui/rega/www/*)
      CLS_KIND="static"
      CLS_TARGET="www/rega/${path#src/webui/rega/www/}"
      ;;
    src/webui/www/*)
      # the lists of www_source name some of these files as well
      CLS_KIND="static"
      CLS_TARGET="www/${path#src/webui/www/}"
      CLS_GEN="webui"
      ;;
    src/webui/*)
      # rega/bin (bin/ holds the installed copies), scripts, documentation
      ;;
    src/tcl_homematic/*)
      CLS_KIND="source"
      CLS_GEN="tcl"
      ;;
    src/devicetypes/st_values.js)
      CLS_KIND="static"
      CLS_TARGET="www/config/st_values.js"
      CLS_GEN="webui"
      ;;
    src/devicetypes/st_values.cgi)
      CLS_KIND="static"
      CLS_TARGET="www/config/st_values.cgi"
      ;;
    src/devicetypes/replaceMap/rfReplaceMap.xml)
      CLS_KIND="static"
      CLS_TARGET="firmware/rftypes/replaceMap/rfReplaceMap.xml"
      ;;
    src/devicetypes/rftypes/* | src/devicetypes/hs485types/*)
      CLS_KIND="unsupported"
      CLS_NOTE="device description"
      ;;
    src/devicetypes/* | src/ReGaHss/* | src/hmipserver/*)
      ;;
    src/*)
      CLS_KIND="unsupported"
      CLS_NOTE="compiled component ${path#src/}"
      CLS_NOTE="${CLS_NOTE%%/*}"
      ;;
    bin/hm_autoconf | bin/hm_deldev | bin/hm_startup)
      CLS_KIND="static"
      CLS_TARGET="${path}"
      ;;
    bin/*/ReGaHss)
      if [ "${path}" = "bin/$(platform)/ReGaHss" ]; then
        CLS_KIND="static"
        CLS_TARGET="bin/ReGaHss"
      fi
      ;;
    opt/HMServer/* | opt/HmIP/*)
      CLS_KIND="static"
      CLS_TARGET="${path}"
      ;;
    etc/config_templates/crypttool.cfg | etc/config_templates/crRFD.conf | etc/config_templates/log4j2.xml)
      CLS_KIND="static"
      CLS_TARGET="${path}"
      ;;
    firmware/rftypes/* | firmware/hs485types/*)
      # device descriptions generated at release time, the build generates
      # them from src/devicetypes
      ;;
    firmware/*)
      CLS_KIND="static"
      CLS_TARGET="${path}"
      ;;
    *)
      # bin/<platform>, lib/<platform>, www, usr: built copies in the
      # repository, the image is built from src/
      ;;
  esac
}

# the inputs of the generators; the files the lists of www_source name
# outside of it are added by webui_list_inputs
GEN_WEBUI_INPUTS="src/webui/www_source src/webui/www/config/stringtable_de.txt src/devicetypes/st_values.js"
GEN_TCL_INPUTS="src/tcl_homematic"
# the files the generators create, below the root of the system
GEN_WEBUI_OUTPUTS="www/webui/webui.js www/webui/style.css www/config/devdescr/DEVDB.tcl"
GEN_TCL_OUTPUTS="usr/lib/tcl8.6/homematic/homematic.tcl usr/lib/tcl8.6/homematic/pkgIndex.tcl"

# The generators run some files of the sources as code: their own scripts,
# the device descriptions they load with "source", and two lists. Tcl runs an
# entry of resources.txt which begins with "|" as a command when the generator
# opens it, and the entries of files.txt are the arguments of a command line.
# All other files are only read.
#
# A pull request which adds, changes or removes one of these files brings code
# which runs while the files to install are generated. That code is not run
# without the consent of the user: not for --dry-run and not before the
# confirmation (see stage_pull_requests and stage_deferred). Keep this list in
# line with the generators of OpenCCU-Base.
#
# generator_code <source tree> <webui|tcl>: lists these files of a source tree
generator_code() {
  (
    cd "$1" || exit 1
    case "$2" in
      webui)
        if [ -d src/webui/www_source ]; then
          find src/webui/www_source ! -type d -name '*.tcl'
        fi
        echo "src/webui/www_source/resources.txt"
        ;;
      tcl)
        echo "src/tcl_homematic/create_homematic_tcl.tcl"
        echo "src/tcl_homematic/stripcomments.tcl"
        echo "src/tcl_homematic/files.txt"
        ;;
    esac
  )
}

################################################################################
# generators, the counterpart of the asset targets of OpenCCU-Base
# (src/webui/www_source/CMakeLists.txt, src/tcl_homematic/CMakeLists.txt)

# stand-in for utf82ansi.py: reads a file as UTF-8 and writes it as
# ISO-8859-1, dropping everything which is not part of that character set
to_latin1() {
  "${NODE}" -e '
    const fs = require("fs");
    const text = new TextDecoder("utf-8").decode(fs.readFileSync(process.argv[1]));
    let out = "";
    for (const ch of text) {
      if (ch.codePointAt(0) <= 0xff) {
        out += ch;
      }
    }
    fs.writeFileSync(process.argv[1], Buffer.from(out, "latin1"));
  ' "$1"
}

# generate_webui <source tree> <output root>
generate_webui() {
  local out="$2"
  mkdir -p "${out}/www/webui" "${out}/www/config/devdescr" || return 1
  (
    cd "$1/src/webui/www_source" || exit 1
    "${TCLSH}" ./create_webui_js.tcl >/dev/null || exit 1
    to_latin1 webui.js || exit 1
    cp webui.js "${out}/www/webui/webui.js" || exit 1
    "${TCLSH}" ./create_style_css.tcl >/dev/null || exit 1
    to_latin1 style.css || exit 1
    cp style.css "${out}/www/webui/style.css" || exit 1
    "${TCLSH}" ./create_devdb_tcl.tcl >/dev/null || exit 1
    to_latin1 DEVDB.tcl || exit 1
    cp DEVDB.tcl "${out}/www/config/devdescr/DEVDB.tcl" || exit 1
    rm -f webui.js style.css DEVDB.tcl webui_js.tmp style_css.tmp \
      DEVDB_tcl.tmp devdescr.js st_values.js resource.js
  ) || return 1
  chmod 644 "${out}/www/webui/webui.js" "${out}/www/webui/style.css" \
    "${out}/www/config/devdescr/DEVDB.tcl"
}

# generate_tcl <source tree> <output root>
generate_tcl() {
  local out="$2/usr/lib/tcl8.6/homematic"
  mkdir -p "${out}" || return 1
  (
    cd "$1/src/tcl_homematic" || exit 1
    "${TCLSH}" ./create_homematic_tcl.tcl || exit 1
    "${TCLSH}" ./stripcomments.tcl homematic.tcl >"${out}/homematic.tcl" || exit 1
    cp pkgIndex.tcl "${out}/pkgIndex.tcl" || exit 1
    rm -f homematic.tcl
  ) || return 1
  chmod 644 "${out}/homematic.tcl" "${out}/pkgIndex.tcl"
}

# The build replaces these placeholders in all files below /www.
replace_placeholders() {
  local dir="$1/www" version product file
  [ -d "${dir}" ] || return 0
  version=$(system_value VERSION)
  product=$(system_value PRODUCT)
  case "${version}${product}" in
    *[!A-Za-z0-9._+-]*) die "unexpected characters in ${ROOT}/VERSION" ;;
  esac
  grep -rl -e 'XXX-WEBUI-VERSION-XXX' -e 'XXX-PRODUCT-XXX' "${dir}" 2>/dev/null |
    while IFS= read -r file; do
      sed -i -e "s/XXX-WEBUI-VERSION-XXX/${version}/g" \
        -e "s/XXX-PRODUCT-XXX/${product}/g" "${file}" || exit 1
    done
}

################################################################################
# pull requests

# parse_diff <diff file> <output directory>
#
# Splits a git diff into one patch per file (<output directory>/NNNN.patch,
# only for files with text changes) and writes <output directory>/index with
# the tab separated fields: number, status (A added, D deleted, M modified,
# R renamed, C copied, Q unsupported file name), binary (0/1), new file
# mode or "-", old path, new path.
parse_diff() {
  awk -v out="$2" '
    function flush() {
      if (!insec) {
        return
      }
      if (quoted || new == "") {
        status = "Q"
        if (new == "") {
          new = "?"
        }
      }
      if (old == "") {
        old = new
      }
      printf "%04d\t%s\t%d\t%s\t%s\t%s\n", n, status, bin, (mode == "" ? "-" : mode), old, new >> (out "/index")
      if (blob != "") {
        printf "%04d\t%s\t%s\n", n, blob, newblob >> (out "/blobs")
      }
      if (pf != "") {
        close(pf)
      }
    }
    /^diff --git / {
      flush()
      insec = 1; inhunk = 0; n++
      status = "M"; bin = 0; mode = ""; old = ""; new = ""; quoted = 0; pf = ""; blob = ""; newblob = ""
      rest = substr($0, 12)
      if (index(rest, "\"")) {
        quoted = 1
      } else {
        half = (length(rest) - 1) / 2
        if (half == int(half) && substr(rest, 1, 2) == "a/" &&
            substr(rest, half + 2, 2) == "b/" &&
            substr(rest, 3, half - 2) == substr(rest, half + 4)) {
          old = substr(rest, 3, half - 2)
          new = old
        }
      }
      next
    }
    !insec { next }
    inhunk { print > pf; next }
    /^new file mode /     { status = "A"; mode = $4; next }
    /^deleted file mode / { status = "D"; next }
    /^new mode /          { mode = $3; next }
    /^rename from /       { status = "R"; old = substr($0, 13); next }
    /^rename to /         { new = substr($0, 11); next }
    /^copy from /         { status = "C"; old = substr($0, 11); next }
    /^copy to /           { new = substr($0, 9); next }
    /^index [0-9a-f]+\.\.[0-9a-f]+/ {
      blob = $2; sub(/\.\..*$/, "", blob)
      newblob = $2; sub(/^.*\.\./, "", newblob)
      next
    }
    /^Binary files /      { bin = 1; next }
    /^GIT binary patch/   { bin = 1; next }
    /^\+\+\+ / {
      if (new != "") {
        inhunk = 1
        pf = sprintf("%s/%04d.patch", out, n)
        mark = (new ~ / / ? "\t" : "")
        print "--- a/" new mark > pf
        print "+++ b/" new mark > pf
      }
      next
    }
    { next }
    END { flush() }
  ' "$1"
}

# blob_id <file>: the id git gives the content of the file
blob_id() {
  "${NODE}" -e '
    const fs = require("fs");
    const data = fs.readFileSync(process.argv[1]);
    const hash = require("crypto").createHash("sha1");
    hash.update("blob " + data.length + "\0");
    hash.update(data);
    console.log(hash.digest("hex"));
  ' "$1"
}

# check_binary <pull request> <sequence> <file> <name>: a binary file is
# replaced as a whole, so the file of this system has to be the one the pull
# request changes (a text file is checked by the lines of its changes)
check_binary() {
  local want have

  [ -f "${WORK}/pr-$1/blobs" ] || return 0
  want=$(awk -F '\t' -v seq="$2" '$1 == seq { print $2 }' "${WORK}/pr-$1/blobs")
  case "${want}" in
    '' | *[!0]*) ;;
    *) return 0 ;;
  esac
  [ -n "${want}" ] || return 0
  have=$(blob_id "$3") || die "cannot read $4"
  case "${have}" in
    "${want}"*) return 0 ;;
  esac
  die "pull request #$1 changes a binary file which differs in the sources of this system: $4
       (the pull request needs a rebase or this system is too old for it)"
}

# pr_number <argument>: accepts 479, #479 and the URL of a pull request
pr_number() {
  local number="$1"
  number=${number%/}
  number=${number%/files}
  number=${number%/commits}
  number=${number##*/}
  number=${number#\#}
  case "${number}" in
    '' | *[!0-9]*) return 1 ;;
  esac
  echo "${number}"
}

# fetch_pr <number>: downloads the diff and the description of a pull request
fetch_pr() {
  local pr="$1" dir="${WORK}/pr-$1" title author sha
  mkdir -p "${dir}"

  fetch "${GITHUB_URL}/${BASE_REPO}/pull/${pr}.diff" "${dir}/diff" ||
    die "cannot download pull request #${pr} of ${BASE_REPO}"
  [ -s "${dir}/diff" ] || die "pull request #${pr} contains no changes"
  parse_diff "${dir}/diff" "${dir}"
  [ -s "${dir}/index" ] || die "pull request #${pr}: no changes found in its diff"

  # the description is only used for the summary and to pin binary files
  # to the commit of the pull request
  echo "refs/pull/${pr}/head" >"${dir}/head"
  echo "head" >"${dir}/commit"
  title="(description not available)"
  author="?"
  if have jq && fetch "${API_URL}/repos/${BASE_REPO}/pulls/${pr}" "${dir}/json" api 2>/dev/null; then
    title=$(jq -r '.title // "?"' "${dir}/json" 2>/dev/null)
    author=$(jq -r '.user.login // "?"' "${dir}/json" 2>/dev/null)
    sha=$(jq -r '.head.sha // ""' "${dir}/json" 2>/dev/null)
    case "${sha}" in
      '' | *[!0-9a-f]*) ;;
      *)
        if [ "${#sha}" -eq 40 ]; then
          echo "${sha}" >"${dir}/head"
          echo "${sha}" | cut -c1-10 >"${dir}/commit"
        fi
        ;;
    esac
    jq -r 'if .merged then "merged" else (.state // "?") end' "${dir}/json" >"${dir}/state" 2>/dev/null
  fi
  # the texts are printed to the terminal: no control characters
  printf '%s' "${title}" | tr -d '\000-\037\177' >"${dir}/title"
  printf '%s' "${author}" | tr -d '\000-\037\177 ' >"${dir}/author"
}

# plan_pr <number>: decides for every file of the pull request what to do
#
# Appends to ${WORK}/plan (pull request, number, status, binary, mode, old
# path, new path), ${WORK}/members (source paths needed from the base),
# ${WORK}/static.map (source path, installed path), ${WORK}/unsupported.
plan_pr() {
  local pr="$1" dir="${WORK}/pr-$1"
  local seq status bin mode old new kind_old kind_new target_old gen relevant note

  while IFS="${TAB}" read -r seq status bin mode old new; do
    if [ "${status}" = "Q" ]; then
      printf '#%s\t%s\tfile name with special characters\n' "${pr}" "${new}" >>"${WORK}/unsupported"
      continue
    fi

    classify "${old}"
    kind_old="${CLS_KIND}"
    target_old="${CLS_TARGET}"
    gen="${CLS_GEN}"
    note="${CLS_NOTE}"
    classify "${new}"
    kind_new="${CLS_KIND}"
    gen="${gen} ${CLS_GEN}"
    [ -n "${CLS_NOTE}" ] && note="${CLS_NOTE}"

    if [ "${kind_old}" = "unsupported" ] || [ "${kind_new}" = "unsupported" ]; then
      printf '#%s\t%s\t%s\n' "${pr}" "${new}" "${note}" >>"${WORK}/unsupported"
      continue
    fi
    if [ "${mode}" = "120000" ] || [ "${mode}" = "160000" ]; then
      if [ "${kind_old}" != "skip" ] || [ "${kind_new}" != "skip" ]; then
        printf '#%s\t%s\tsymbolic link or submodule\n' "${pr}" "${new}" >>"${WORK}/unsupported"
      fi
      continue
    fi

    relevant=0
    if [ "${kind_old}" = "static" ]; then
      printf '%s\t%s\n' "${old}" "${target_old}" >>"${WORK}/static.map"
      relevant=1
    fi
    if [ "${kind_new}" = "static" ]; then
      printf '%s\t%s\n' "${new}" "${CLS_TARGET}" >>"${WORK}/static.map"
      relevant=1
    fi
    if [ "${kind_old}" = "source" ] || [ "${kind_new}" = "source" ]; then
      relevant=1
    fi
    case "${gen}" in
      *webui*) : >"${WORK}/need.webui" ;;
    esac
    case "${gen}" in
      *tcl*) : >"${WORK}/need.tcl" ;;
    esac

    if [ "${relevant}" -eq 0 ]; then
      detail "#${pr}: not installed: ${new}"
      continue
    fi
    detail "#${pr}: ${status} ${new}"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "${pr}" "${seq}" "${status}" "${bin}" "${mode}" "${old}" "${new}" >>"${WORK}/plan"
    if [ "${status}" != "A" ]; then
      printf '%s\n' "${old}" >>"${WORK}/members"
    fi
  done <"${dir}/index"
}

# apply_patches <job file> check|apply: applies patches to files. Every line
# of the job file holds a patch, the file to change, its name for messages and
# its name before the pull request, separated by tabs. Next to the patch
# "NNNN.patch" the file "blobs" names the content the pull request changes
# (its git blob id) and "NNNN.orig" may hold that content.
#
# BusyBox patch fails on hunks git applies (it cannot go back in a file after
# a partial match of repeated lines), so the hunks are applied here. The files
# are handled as bytes, which keeps their encoding and line endings.
#
# A hunk only says which lines it expects, and lines repeat. To change the
# place the pull request changes and no other, a hunk is applied
# - at the position it names, if the file is the one the pull request changes
# - otherwise where the lines of that file are found in the file of this
#   system, comparing both files as a whole ("NNNN.orig" is needed for that;
#   "check" prints the patches and old names of the files it is needed for)
# - at the nearest position where all its lines match, if that file is not
#   available or differs in more than 2000 lines: this can be another place
#   with the same lines, so it is reported
apply_patches() {
  "${NODE}" -e '
    const fs = require("fs");
    const crypto = require("crypto");

    function parse(patch) {
      const rows = patch.split("\n");
      const hunks = [];
      let i = 0;
      while (i < rows.length) {
        const head = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(rows[i++]);
        if (!head) {
          continue;
        }
        const hunk = {
          start: Number(head[1]),
          oldCount: head[2] === undefined ? 1 : Number(head[2]),
          newCount: head[4] === undefined ? 1 : Number(head[4]),
          oldLines: [], newLines: [], oldNoEol: false, newNoEol: false,
        };
        let last = "";
        const marker = () => {
          if (last !== "+") {
            hunk.oldNoEol = true;
          }
          if (last !== "-") {
            hunk.newNoEol = true;
          }
        };
        while (hunk.oldLines.length < hunk.oldCount || hunk.newLines.length < hunk.newCount) {
          const row = rows[i++];
          if (row === undefined) {
            throw new Error("incomplete patch");
          }
          const kind = row.charAt(0);
          if (kind === "\\") {
            marker();
            continue;
          }
          if (kind === " " || kind === "-") {
            hunk.oldLines.push(row.slice(1));
          }
          if (kind === " " || kind === "+") {
            hunk.newLines.push(row.slice(1));
          }
          if (kind !== " " && kind !== "-" && kind !== "+") {
            throw new Error("unexpected line in patch");
          }
          last = kind;
        }
        if (i < rows.length && rows[i].charAt(0) === "\\") {
          marker();
          i++;
        }
        hunks.push(hunk);
      }
      return hunks;
    }

    function blobId(data) {
      const hash = crypto.createHash("sha1");
      hash.update("blob " + data.length + "\0");
      hash.update(data);
      return hash.digest("hex");
    }

    // the blob id the pull request names for the file of a patch ("" if none)
    function expectedBlob(patchFile) {
      const match = /^(.*)\/(\d+)\.patch$/.exec(patchFile);
      if (!match || !fs.existsSync(match[1] + "/blobs")) {
        return "";
      }
      for (const row of fs.readFileSync(match[1] + "/blobs", "latin1").split("\n")) {
        const [seq, blob] = row.split("\t");
        if (seq === match[2] && /^[0-9a-f]+$/.test(blob) && !/^0+$/.test(blob)) {
          return blob;
        }
      }
      return "";
    }

    function splitLines(text) {
      const lines = text.split("\n");
      let noEol = true;
      if (lines[lines.length - 1] === "") {
        lines.pop();
        noEol = false;
      }
      return { lines, noEol };
    }

    // For every line of a: the index of the same line in b, or -1 if b does
    // not have it (shortest edit script, E. W. Myers 1986). Returns null if
    // the files differ too much to be compared.
    function align(a, b) {
      const map = new Array(a.length).fill(-1);
      let head = 0;
      while (head < a.length && head < b.length && a[head] === b[head]) {
        map[head] = head;
        head++;
      }
      let tail = 0;
      while (tail < a.length - head && tail < b.length - head &&
             a[a.length - 1 - tail] === b[b.length - 1 - tail]) {
        map[a.length - 1 - tail] = b.length - 1 - tail;
        tail++;
      }
      const n = a.length - head - tail;
      const m = b.length - head - tail;
      if (n === 0 || m === 0) {
        return map;
      }
      const limit = Math.min(n + m, 2000);
      const v = new Int32Array(2 * limit + 3);
      const trace = [];
      let found = -1;
      for (let d = 0; d <= limit && found < 0; d++) {
        for (let k = -d; k <= d; k += 2) {
          let x;
          if (k === -d || (k !== d && v[limit + k - 1] < v[limit + k + 1])) {
            x = v[limit + k + 1];
          } else {
            x = v[limit + k - 1] + 1;
          }
          let y = x - k;
          while (x < n && y < m && a[head + x] === b[head + y]) {
            x++;
            y++;
          }
          v[limit + k] = x;
          if (x >= n && y >= m) {
            found = d;
            break;
          }
        }
        trace.push(v.slice(limit - d, limit + d + 1));
      }
      if (found < 0) {
        return null;
      }
      let x = n;
      let y = m;
      for (let d = found; d >= 0; d--) {
        const k = x - y;
        let prevX = 0;
        let midX = 0;
        if (d > 0) {
          const prev = trace[d - 1];
          const at = (kk) => prev[kk + d - 1];
          if (k === -d || (k !== d && at(k - 1) < at(k + 1))) {
            prevX = at(k + 1);
            midX = prevX;
          } else {
            prevX = at(k - 1);
            midX = prevX + 1;
          }
        }
        while (x > midX) {
          x--;
          y--;
          map[head + x] = head + y;
        }
        if (d > 0) {
          const prevK = midX === prevX ? k + 1 : k - 1;
          x = prevX;
          y = prevX - prevK;
        }
      }
      return map;
    }

    function inspect(patchFile, file) {
      const want = expectedBlob(patchFile);
      const data = fs.readFileSync(file);
      const result = { want, same: want !== "" && blobId(data).startsWith(want), orig: null };
      const origFile = patchFile.replace(/\.patch$/, ".orig");
      if (!result.same && want !== "" && fs.existsSync(origFile)) {
        const orig = fs.readFileSync(origFile);
        if (blobId(orig).startsWith(want)) {
          result.orig = orig.toString("latin1");
        }
      }
      return result;
    }

    function apply(patchFile, file, name) {
      const hunks = parse(fs.readFileSync(patchFile, "latin1"));
      const state = inspect(patchFile, file);
      const { lines, noEol: fileNoEol } = splitLines(fs.readFileSync(file, "latin1"));
      let noEol = fileNoEol;
      let map = null;
      if (state.orig !== null) {
        map = align(splitLines(state.orig).lines, lines);
      }
      if (map === null && !state.same && state.want !== "") {
        unchecked.push(name);
      }
      const out = [];
      let pos = 0;
      let offset = 0;
      hunks.forEach((hunk, index) => {
        const size = hunk.oldLines.length;
        const named = size === 0 ? hunk.start : hunk.start - 1;
        const matches = (at) => {
          if (at < pos || at + size > lines.length) {
            return false;
          }
          for (let k = 0; k < size; k++) {
            if (lines[at + k] !== hunk.oldLines[k]) {
              return false;
            }
          }
          // the end of the file has to end the way the patch expects it
          if (size > 0 && at + size === lines.length) {
            return hunk.oldNoEol === noEol;
          }
          return !hunk.oldNoEol;
        };
        let at = -1;
        if (state.same) {
          at = matches(named) ? named : -1;
        } else if (map !== null) {
          // every line of the hunk has to be there, unchanged and in a row
          if (size === 0) {
            at = lines.length === 0 ? 0 : -1;
          } else if (named + size <= map.length && map[named] >= 0) {
            at = map[named];
            for (let k = 1; k < size; k++) {
              if (map[named + k] !== at + k) {
                at = -1;
                break;
              }
            }
            if (at >= 0 && !matches(at)) {
              at = -1;
            }
          }
        } else {
          const expected = named + offset;
          for (let distance = 0; distance <= lines.length && at < 0; distance++) {
            if (matches(expected - distance)) {
              at = expected - distance;
            } else if (matches(expected + distance)) {
              at = expected + distance;
            }
          }
        }
        if (at < 0) {
          throw new Error("hunk " + (index + 1) + " of " + hunks.length + " does not match");
        }
        for (let k = pos; k < at; k++) {
          out.push(lines[k]);
        }
        for (const line of hunk.newLines) {
          out.push(line);
        }
        pos = at + size;
        offset = at - named;
        if (pos === lines.length) {
          noEol = hunk.newNoEol;
        }
      });
      for (let k = pos; k < lines.length; k++) {
        out.push(lines[k]);
      }
      fs.writeFileSync(file, out.join("\n") + (out.length > 0 && !noEol ? "\n" : ""), "latin1");
    }

    const check = process.argv[2] === "check";
    const unchecked = [];
    let failed = false;
    for (const job of fs.readFileSync(process.argv[1], "latin1").split("\n")) {
      if (job === "") {
        continue;
      }
      const [patchFile, file, name, oldName] = job.split("\t");
      try {
        if (check) {
          const state = inspect(patchFile, file);
          if (!state.same && state.want !== "" && state.orig === null) {
            console.log(patchFile + "\t" + oldName);
          }
        } else {
          apply(patchFile, file, name);
        }
      } catch (error) {
        console.error("    " + name + ": " + error.message);
        failed = true;
      }
    }
    if (unchecked.length > 0) {
      console.error("WARNING: could not compare these files with the ones the pull request " +
                    "changes, their changes are applied where the changed lines are found:");
      for (const name of unchecked) {
        console.error("    " + name);
      }
    }
    process.exit(failed ? 1 : 0);
  ' "$1" "$2"
}

# check_download <pr> <number of the file> <file> <name>: the downloaded file
# of a pull request has to be the one its diff names. It is another one if the
# pull request was changed between the two downloads.
check_download() {
  local want have

  [ -f "${WORK}/pr-$1/blobs" ] || return 0
  want=$(awk -F '\t' -v seq="$2" '$1 == seq { print $3 }' "${WORK}/pr-$1/blobs")
  case "${want}" in
    '' | *[!0-9a-f]*) return 0 ;;
  esac
  have=$(blob_id "$3") || die "cannot read $4"
  case "${have}" in
    "${want}"*) return 0 ;;
  esac
  die "the download of $4 is not the file of pull request #$1
       (incomplete, or the pull request was changed meanwhile: please try again)"
}

# merge_base <number>: prints the commit the changes of the pull request
# refer to, which is the last one it has in common with its target branch
merge_base() {
  local dir="${WORK}/pr-$1" base head sha

  if [ -f "${dir}/merge-base" ]; then
    cat "${dir}/merge-base"
    return 0
  fi
  have jq && [ -s "${dir}/json" ] || return 1
  base=$(jq -r '.base.sha // ""' "${dir}/json" 2>/dev/null)
  head=$(cat "${dir}/head")
  case "${base}${head}" in
    '' | *[!0-9a-f]*) return 1 ;;
  esac
  [ "${#base}" -eq 40 ] && [ "${#head}" -eq 40 ] || return 1
  fetch "${API_URL}/repos/${BASE_REPO}/compare/${base}...${head}" "${dir}/compare" api 2>/dev/null ||
    return 1
  sha=$(jq -r '.merge_base_commit.sha // ""' "${dir}/compare" 2>/dev/null)
  rm -f "${dir}/compare"
  case "${sha}" in
    '' | *[!0-9a-f]*) return 1 ;;
  esac
  [ "${#sha}" -eq 40 ] || return 1
  echo "${sha}" >"${dir}/merge-base"
  echo "${sha}"
}

# fetch_originals <number> <list>: downloads the files the pull request
# changes as it found them, for the patches and file names of the list
# (apply_patches reports the files which could not be downloaded)
fetch_originals() {
  local base patchfile old orig

  base=$(merge_base "$1") || base=""
  while IFS="${TAB}" read -r patchfile old; do
    [ -n "${base}" ] || break
    orig="${patchfile%.patch}.orig"
    if ! fetch "${RAW_URL}/${BASE_REPO}/${base}/$(urlencode_path "${old}")" "${orig}" 2>/dev/null; then
      rm -f "${orig}"
    fi
  done <"$2"
}

# apply_pr_to_tree <number>: applies the planned changes to ${WORK}/pr
apply_pr_to_tree() {
  local want="$1" pr seq status bin mode old new patchfile head

  head=$(cat "${WORK}/pr-${want}/head")

  # All changes of a pull request refer to the same original files: move
  # and create the files first, then change them, then delete.
  : >"${WORK}/patch.jobs"
  while IFS="${TAB}" read -r pr seq status bin mode old new; do
    [ "${pr}" = "${want}" ] || continue
    patchfile="${WORK}/pr-${pr}/${seq}.patch"

    case "${status}" in
      A)
        [ ! -e "${WORK}/pr/${new}" ] ||
          die "pull request #${pr} adds a file the sources of this system already contain: ${new}"
        mkdir -p "$(dirname "${WORK}/pr/${new}")"
        : >"${WORK}/pr/${new}"
        chmod 644 "${WORK}/pr/${new}"
        ;;
      *)
        [ -f "${WORK}/pr/${old}" ] ||
          die "pull request #${pr} changes a file the sources of this system do not contain: ${old}
       (the pull request needs a rebase or this system is too old for it)"
        ;;
    esac
    case "${status}" in
      R | C)
        [ ! -e "${WORK}/pr/${new}" ] ||
          die "pull request #${pr} moves or copies a file to a name which is taken: ${new}"
        mkdir -p "$(dirname "${WORK}/pr/${new}")"
        if [ "${status}" = "R" ]; then
          mv "${WORK}/pr/${old}" "${WORK}/pr/${new}"
        else
          cp -p "${WORK}/pr/${old}" "${WORK}/pr/${new}"
        fi || die "cannot create ${new} of pull request #${pr}"
        ;;
    esac
    if [ "${bin}" -eq 0 ] && [ -f "${patchfile}" ]; then
      printf '%s\t%s\t%s\t%s\n' "${patchfile}" "${WORK}/pr/${new}" "${new}" "${old}" \
        >>"${WORK}/patch.jobs"
    fi
  done <"${WORK}/plan"

  # files which differ from the ones the pull request changes are compared
  # with those, to change the same place
  if [ -s "${WORK}/patch.jobs" ]; then
    apply_patches "${WORK}/patch.jobs" check >"${WORK}/patch.need" ||
      die "cannot read the changes of pull request #${want}"
    [ -s "${WORK}/patch.need" ] && fetch_originals "${want}" "${WORK}/patch.need"
  fi
  if [ -s "${WORK}/patch.jobs" ] && ! apply_patches "${WORK}/patch.jobs" apply; then
    die "pull request #${want} does not apply to the sources of this system
       (the pull request needs a rebase or this system is too old for it)"
  fi

  while IFS="${TAB}" read -r pr seq status bin mode old new; do
    [ "${pr}" = "${want}" ] || continue
    if [ "${status}" = "D" ]; then
      [ "${bin}" -eq 1 ] && check_binary "${pr}" "${seq}" "${WORK}/pr/${old}" "${old}"
      # the changes of the pull request removed its lines, others are left
      # if the file of this system has more than the one it deletes
      [ "${bin}" -eq 1 ] || [ ! -s "${WORK}/pr/${old}" ] ||
        die "pull request #${pr} deletes a file which has other content in the sources of this system: ${old}
       (the pull request needs a rebase or this system is too old for it)"
      rm -f "${WORK}/pr/${old}"
      continue
    fi
    if [ "${bin}" -eq 1 ]; then
      [ "${status}" != "A" ] && check_binary "${pr}" "${seq}" "${WORK}/pr/${new}" "${new}"
      fetch "${RAW_URL}/${BASE_REPO}/${head}/$(urlencode_path "${new}")" "${WORK}/binary" ||
        die "cannot download ${new} of pull request #${pr}"
      cat "${WORK}/binary" >"${WORK}/pr/${new}" ||
        die "cannot copy ${new} of pull request #${pr}"
      rm -f "${WORK}/binary"
      check_download "${pr}" "${seq}" "${WORK}/pr/${new}" "${new}"
    fi
    case "${mode}" in
      100755) chmod 755 "${WORK}/pr/${new}" ;;
      100644) chmod 644 "${WORK}/pr/${new}" ;;
    esac
  done <"${WORK}/plan"
}

################################################################################
# sources of the running system

# base_of <OpenCCU revision>: prints the OpenCCU-Base revision which this
# revision of OpenCCU builds
base_of() {
  fetch "${RAW_URL}/${OS_REPO}/$1/${BASE_MK}" "${WORK}/openccu-base.mk" 2>/dev/null || return 1
  sed -n "s/^OPENCCU_BASE_VERSION[ ${TAB}]*=[ ${TAB}]*//p" "${WORK}/openccu-base.mk" | head -n 1 | tr -d ' \t\r'
}

# sets BASE_REF to the OpenCCU-Base commit or tag the system was built from
detect_base() {
  local version ref base found=""

  [ -n "${BASE_REF}" ] && return 0

  if [ -s "${ROOT}/etc/openccu-base-version" ]; then
    BASE_REF=$(head -n 1 "${ROOT}/etc/openccu-base-version" | tr -d ' \t\r')
  else
    version=$(system_value VERSION)
    [ -n "${version}" ] || die "no version found in ${ROOT}/VERSION, is this an OpenCCU system?"
    case "${version}" in
      *[!A-Za-z0-9._-]*) die "unexpected version in ${ROOT}/VERSION: ${version}" ;;
    esac

    # The version names the day of the build, not the commit
    # (3.89.14.20261215). A release is tagged with it. A snapshot is named
    # with its commit by the commit which publishes it:
    # "snapshot bump [3.89.14.20261215-77fefa5]"
    echo "${version}" >"${WORK}/os.refs"
    if fetch "${API_URL}/repos/${OS_REPO}/commits?path=${SNAPSHOT_FILE}&per_page=100" \
      "${WORK}/snapshots" api 2>/dev/null; then
      grep -o 'snapshot bump \[[^]"]*\]' "${WORK}/snapshots" |
        awk -v bump="snapshot bump [${version}-" '
          index($0, bump) == 1 {
            commit = substr($0, length(bump) + 1)
            sub(/\]$/, "", commit)
            if (commit ~ /^[0-9a-f]+$/) {
              print commit
            }
          }' | sort -u >>"${WORK}/os.refs"
    fi

    # more than one snapshot can be built on a day, or a snapshot and a
    # release: the sources are known if all of them build the same ones
    while IFS= read -r ref; do
      base=$(base_of "${ref}") || base=""
      case "${base}" in
        *[!A-Za-z0-9._/-]*) base="" ;;
      esac
      if [ -z "${base}" ]; then
        # not every version is a release, but a snapshot which is known
        # must not be left out: another one may build other sources
        [ "${ref}" = "${version}" ] && continue
        die "cannot find out which OpenCCU-Base version snapshot ${version}-${ref} was built from
       (please try again, or use --base <commit> to name it)"
      fi
      case " ${found} " in
        *" ${base} "*) ;;
        *) found="${found:+${found} }${base}" ;;
      esac
    done <"${WORK}/os.refs"
    case "${found}" in
      '') die "cannot find out which OpenCCU-Base version ${version} was built from:
       it is neither a release nor one of the last snapshots of ${OS_REPO}
       (use --base <commit> to name it)" ;;
      *' '*) die "version ${version} was built more than once, from different OpenCCU-Base
       versions: ${found}
       (use --base <commit> to name the one of this system)" ;;
    esac
    BASE_REF=${found}
  fi

  case "${BASE_REF}" in
    '' | *[!A-Za-z0-9._/-]*) die "cannot find out which OpenCCU-Base version this system was built from
       (use --base <commit> to name it)" ;;
  esac
}

# prune_cache <directory>: removes the kept source archives of other
# OpenCCU-Base versions than BASE_REF (--prune-cache). A dry run only names
# them: it does not take the lock, so another run may still read them.
# Only files named like the archives fetch_base keeps are removed, and none
# behind a symbolic link, which may lead to a directory of someone else.
prune_cache() {
  local cache="$1" file name commit

  if [ -L "${cache}" ]; then
    warn "${cache} is a symbolic link, the kept sources are not removed"
    return 0
  fi
  [ -d "${cache}" ] || return 0
  for file in "${cache}"/*.tar.gz; do
    [ -f "${file}" ] || continue
    [ -L "${file}" ] && continue
    name=${file##*/}
    commit=${name%.tar.gz}
    case "${commit}" in
      *[!0-9a-f]*) continue ;;
    esac
    [ "${#commit}" -eq 40 ] || continue
    [ "${commit}" = "${BASE_REF}" ] && continue
    if [ "${DRY_RUN}" -eq 1 ]; then
      info "Would remove the kept OpenCCU-Base sources ${commit}"
    elif rm -f "${file}"; then
      info "Removed the kept OpenCCU-Base sources ${commit}"
    else
      warn "cannot remove ${file}"
    fi
  done
}

# fetch_base: downloads the source archive, sets ARCHIVE and ARCHIVE_PREFIX
fetch_base() {
  local cache="${WORK_PARENT}/${CACHE_NAME}"

  # before the download, which may need the space
  [ "${PRUNE_CACHE}" -eq 1 ] && prune_cache "${cache}"

  ARCHIVE="${WORK}/base.tar.gz"
  case "${BASE_REF}" in
    *[!0-9a-f]*) ;;
    *)
      # only a commit names the same sources on every run
      if [ "${#BASE_REF}" -eq 40 ]; then
        if [ -s "${cache}/${BASE_REF}.tar.gz" ]; then
          ARCHIVE="${cache}/${BASE_REF}.tar.gz"
        elif [ "${KEEP}" -eq 1 ]; then
          mkdir -p "${cache}"
          ARCHIVE="${cache}/${BASE_REF}.tar.gz"
        fi
      fi
      ;;
  esac

  if [ -s "${ARCHIVE}" ]; then
    info "Using the downloaded OpenCCU-Base sources (${BASE_REF})"
  else
    info "Downloading the OpenCCU-Base sources (${BASE_REF})"
    # A file of its own: another run may download the same archive. A run
    # which is stopped removes it (see cleanup). No signal may stop it
    # between the two commands which create the file and note it.
    trap '' INT TERM HUP
    PART=$(mktemp "${ARCHIVE}.XXXXXX") || PART=""
    trap 'exit 130' INT
    trap 'exit 143' TERM HUP
    [ -n "${PART}" ] || die "cannot create a file next to ${ARCHIVE}"
    if ! fetch "${CODELOAD_URL}/${BASE_REPO}/tar.gz/${BASE_REF}" "${PART}"; then
      die "cannot download the OpenCCU-Base sources ${BASE_REF}"
    fi
    if ! tar -tzf "${PART}" >/dev/null 2>&1; then
      die "the downloaded OpenCCU-Base sources are damaged, please try again"
    fi
    if ! mv -f "${PART}" "${ARCHIVE}"; then
      die "cannot store the OpenCCU-Base sources as ${ARCHIVE}"
    fi
    PART=""
  fi

  if ! tar -tzf "${ARCHIVE}" >"${WORK}/archive.list" 2>/dev/null; then
    rm -f "${ARCHIVE}"
    die "the downloaded OpenCCU-Base sources are damaged, please try again"
  fi
  ARCHIVE_PREFIX=$(grep -m 1 '/' "${WORK}/archive.list" | sed 's|/.*||')
  [ -n "${ARCHIVE_PREFIX}" ] || die "unexpected content of the OpenCCU-Base source archive"
}

# extract_base <list of source paths> <directory>: extracts the files and
# directories of the list which the source archive contains
extract_base() {
  local member target="$2"

  # Files a pull request changes but the base does not contain are reported
  # when the pull request is applied. tar does not find a file again which
  # it extracted with its directory, so such files are not named.
  sort -u "$1" | awk '{
    for (i = 1; i <= n; i++) {
      if (index($0, kept[i] "/") == 1) {
        next
      }
    }
    kept[++n] = $0
    print
  }' | while IFS= read -r member; do
    if grep -q -x -F -e "${ARCHIVE_PREFIX}/${member}" -e "${ARCHIVE_PREFIX}/${member}/" "${WORK}/archive.list"; then
      printf '%s\n' "${ARCHIVE_PREFIX}/${member}"
    fi
  done >"${WORK}/extract.list"

  mkdir -p "${target}"
  [ -s "${WORK}/extract.list" ] || return 0
  mkdir -p "${WORK}/extract"
  # the members are passed as arguments: not every tar reads them from a file
  set --
  while IFS= read -r member; do
    set -- "$@" "${member}"
  done <"${WORK}/extract.list"
  tar -xzf "${ARCHIVE}" -C "${WORK}/extract" "$@" ||
    die "cannot extract the OpenCCU-Base sources"
  cp -a "${WORK}/extract/${ARCHIVE_PREFIX}/." "${target}/" ||
    die "cannot copy the OpenCCU-Base sources"
  rm -rf "${WORK}/extract"
}

# webui_list_inputs <source tree>: the files outside of www_source which
# its lists of JavaScript, CSS and resource files name (../www/...)
webui_list_inputs() {
  # the names as the generators read them: the entries of a Tcl list in
  # jsfiles.txt and cssfiles.txt, the last word of a line in resources.txt
  cat >"${WORK}/lists.tcl" <<'EOF'
fconfigure stdout -translation lf -encoding iso8859-1
proc content {name} {
  set fd [open $name r]
  fconfigure $fd -encoding iso8859-1
  set text [read $fd]
  close $fd
  regsub -all -line -- {\s*#.*} $text {} text
  return $text
}
foreach name {jsfiles.txt cssfiles.txt} {
  if {![file exists $name]} {
    continue
  }
  foreach entry [content $name] {
    puts $entry
  }
}
if {[file exists resources.txt]} {
  foreach line [split [content resources.txt] "\r\n"] {
    if {[regexp {\s*(\S+)\s*:\s*(\S+)\s*=\s*(\S+)} $line dummy varname type entry]} {
      puts $entry
    }
  }
}
EOF
  (cd "$1/src/webui/www_source" 2>/dev/null && "${TCLSH}" "${WORK}/lists.tcl" 2>/dev/null) |
    awk '
    !/^\// {
      # relative to www_source, as the generators open them
      n = split("src/webui/www_source/" $0, part, "/")
      depth = 0
      outside = 0
      for (i = 1; i <= n; i++) {
        if (part[i] == "..") {
          if (depth > 0) {
            depth--
          } else {
            outside = 1
          }
        } else if (part[i] != "." && part[i] != "") {
          out[++depth] = part[i]
        }
      }
      path = out[1]
      for (i = 2; i <= depth; i++) {
        path = path "/" out[i]
      }
      # not the ones in www_source or outside of the sources
      if (!outside && depth > 0 && index(path "/", "src/webui/www_source/") != 1) {
        print path
      }
    }' | sort -u
}

# prepare_trees: ${WORK}/base with the sources of the system and ${WORK}/pr
# with the pull requests applied to them
prepare_trees() {
  local pr path

  extract_base "${WORK}/members" "${WORK}/base"
  if [ -e "${WORK}/need.webui" ]; then
    webui_list_inputs "${WORK}/base" >"${WORK}/members.lists"
    extract_base "${WORK}/members.lists" "${WORK}/base"
  fi
  cp -a "${WORK}/base" "${WORK}/pr" || die "cannot copy the OpenCCU-Base sources"

  info "Applying the pull requests to the sources"
  for pr in "$@"; do
    apply_pr_to_tree "${pr}"
  done

  # files a pull request adds to the lists; a file of the base which is
  # missing here was removed by a pull request
  if [ -e "${WORK}/need.webui" ]; then
    webui_list_inputs "${WORK}/pr" | while IFS= read -r path; do
      if [ ! -e "${WORK}/pr/${path}" ] && [ ! -e "${WORK}/base/${path}" ]; then
        printf '%s\n' "${path}"
      fi
    done >"${WORK}/members.lists"
    extract_base "${WORK}/members.lists" "${WORK}/pr"
  fi

  if [ "${KEEP}" -eq 0 ] && [ "${ARCHIVE}" = "${WORK}/base.tar.gz" ]; then
    rm -f "${ARCHIVE}"
  fi
}

################################################################################
# difference between the original and the patched files

# pull_request_code <webui|tcl>: prints the files generator_code lists which
# the pull requests add, change or remove
pull_request_code() {
  local path

  {
    generator_code "${WORK}/base" "$1"
    generator_code "${WORK}/pr" "$1"
  } | sort -u | while IFS= read -r path; do
    if [ ! -e "${WORK}/base/${path}" ] && [ ! -e "${WORK}/pr/${path}" ]; then
      continue
    fi
    cmp -s "${WORK}/base/${path}" "${WORK}/pr/${path}" || printf '%s\n' "${path}"
  done
}

# generate_group <source tree> <output root> <webui|tcl>
generate_group() {
  case "$3" in
    webui) generate_webui "$1" "$2" || die "cannot generate the WebUI files from ${1##*/}" ;;
    tcl) generate_tcl "$1" "$2" || die "cannot generate the Homematic Tcl package from ${1##*/}" ;;
  esac
}

# generated_files <webui|tcl>: prints the files the generator creates
generated_files() {
  # shellcheck disable=SC2086
  case "$1" in
    webui) printf '%s\n' ${GEN_WEBUI_OUTPUTS} ;;
    tcl) printf '%s\n' ${GEN_TCL_OUTPUTS} ;;
  esac
}

# stage_tree <source tree> <output root> [<generators to leave out>]: the
# files of the source tree as the build installs them, limited to the files
# the pull requests concern. In place of the files of a generator which is
# left out, the ones generated from the sources of the system are staged, so
# they do not count as changed until stage_deferred replaces them.
stage_tree() {
  local src target group path

  mkdir -p "$2"
  if [ -s "${WORK}/static.map" ]; then
    sort -u "${WORK}/static.map" >"${WORK}/static.sorted"
    while IFS="${TAB}" read -r src target; do
      if [ -f "$1/${src}" ]; then
        mkdir -p "$(dirname "$2/${target}")"
        cp "$1/${src}" "$2/${target}" || die "cannot copy ${src}"
        # the modes of a git checkout, whatever the source archive holds;
        # the build installs these programs as executable in any case
        case "${target}" in
          bin/hm_autoconf | bin/hm_deldev | bin/hm_startup | bin/ReGaHss)
            chmod 755 "$2/${target}"
            ;;
          *)
            if [ -x "$1/${src}" ]; then
              chmod 755 "$2/${target}"
            else
              chmod 644 "$2/${target}"
            fi
            ;;
        esac
      fi
    done <"${WORK}/static.sorted"
  fi
  for group in webui tcl; do
    [ -e "${WORK}/need.${group}" ] || continue
    case " ${3:-} " in
      *" ${group} "*)
        generated_files "${group}" | while IFS= read -r path; do
          [ -f "${WORK}/stage-base/${path}" ] || continue
          mkdir -p "$(dirname "$2/${path}")"
          cp -p "${WORK}/stage-base/${path}" "$2/${path}" || exit 1
        done || die "cannot copy the generated files"
        ;;
      *)
        generate_group "$1" "$2" "${group}"
        ;;
    esac
  done
  replace_placeholders "$2" || die "cannot set the version of the WebUI files"
}

# stage_deferred: generates the files stage_pull_requests left out, with the
# code of the pull requests. Only called with the consent of the user.
stage_deferred() {
  local group

  for group in ${DEFERRED}; do
    generate_group "${WORK}/pr" "${WORK}/stage-pr" "${group}"
  done
  replace_placeholders "${WORK}/stage-pr" || die "cannot set the version of the WebUI files"
  DEFERRED=""
  compute_delta
  verify_system
}

# compute_delta: writes ${WORK}/delta with the action (M modify, A add,
# D delete) and the path of every installed file the pull requests change
compute_delta() {
  local path

  : >"${WORK}/delta"
  {
    (cd "${WORK}/stage-base" && find . -type f)
    (cd "${WORK}/stage-pr" && find . -type f)
  } | sed 's|^\./||' | sort -u >"${WORK}/delta.paths"

  while IFS= read -r path; do
    if [ ! -f "${WORK}/stage-pr/${path}" ]; then
      printf 'D\t%s\n' "${path}" >>"${WORK}/delta"
    elif [ ! -f "${WORK}/stage-base/${path}" ]; then
      printf 'A\t%s\n' "${path}" >>"${WORK}/delta"
    elif ! cmp -s "${WORK}/stage-base/${path}" "${WORK}/stage-pr/${path}" ||
      [ "$(file_mode "${WORK}/stage-base/${path}")" != "$(file_mode "${WORK}/stage-pr/${path}")" ]; then
      printf 'M\t%s\n' "${path}" >>"${WORK}/delta"
    fi
  done <"${WORK}/delta.paths"
}

# original_of <installed path>: sets ORIG to the file holding the content the
# path has without any applied pull request ("" if there is no such file).
# After an earlier run this is the saved original, not the installed file.
original_of() {
  ORIG="${ROOT}/$1"
  if [ -f "${STATE_DIR}/manifest" ]; then
    if [ -e "${STATE_DIR}/backup/$1" ] || [ -L "${STATE_DIR}/backup/$1" ]; then
      ORIG="${STATE_DIR}/backup/$1"
    elif grep -q -x -F "A${TAB}$1" "${STATE_DIR}/manifest"; then
      ORIG=""
    fi
  fi
  if [ -n "${ORIG}" ] && [ ! -e "${ORIG}" ] && [ ! -L "${ORIG}" ]; then
    ORIG=""
  fi
}

# check_system: compares the files of the system with the expected
# originals, drops changes the system already contains and returns 1 on a
# mismatch
check_system() {
  local action path result=0 special=0

  : >"${WORK}/delta.checked"
  while IFS="${TAB}" read -r action path; do
    original_of "${path}"
    # only files and links can be saved and restored
    if [ -n "${ORIG}" ] && [ ! -L "${ORIG}" ] && [ ! -f "${ORIG}" ]; then
      warn "neither a file nor a link on this system: /${path}"
      special=1
      continue
    fi
    case "${action}" in
      A)
        if [ -n "${ORIG}" ]; then
          if [ -f "${ORIG}" ] && [ ! -L "${ORIG}" ] && cmp -s "${WORK}/stage-pr/${path}" "${ORIG}" &&
            [ "$(file_mode "${WORK}/stage-pr/${path}")" = "$(file_mode "${ORIG}")" ]; then
            continue
          fi
          warn "exists although the pull request adds it: /${path}"
          result=1
          action="M"
        fi
        ;;
      *)
        if [ -z "${ORIG}" ]; then
          warn "missing on this system: /${path}"
          result=1
          [ "${action}" = "D" ] && continue
          action="A"
        elif [ -L "${ORIG}" ] || [ ! -f "${ORIG}" ]; then
          warn "not a regular file on this system: /${path}"
          result=1
        elif ! cmp -s "${WORK}/stage-base/${path}" "${ORIG}"; then
          warn "differs from the original of the OpenCCU-Base sources: /${path}"
          result=1
        fi
        ;;
    esac
    printf '%s\t%s\n' "${action}" "${path}" >>"${WORK}/delta.checked"
  done <"${WORK}/delta"
  mv "${WORK}/delta.checked" "${WORK}/delta"
  [ "${special}" -eq 0 ] || return 2
  return "${result}"
}

# show_delta: lists the tab separated actions and paths of its input
show_delta() {
  local action path

  while IFS="${TAB}" read -r action path; do
    case "${action}" in
      A) msg "    add     /${path}" ;;
      D) msg "    delete  /${path}" ;;
      *) msg "    change  /${path}" ;;
    esac
  done
}

show_diff() {
  local action path old new

  while IFS="${TAB}" read -r action path; do
    original_of "${path}"
    old="${ORIG:-/dev/null}"
    new="${WORK}/stage-pr/${path}"
    [ "${action}" = "D" ] && new="/dev/null"
    diff -u "${old}" "${new}" | sed -e "1s|^--- .*|--- a/${path}|" -e "2s|^+++ .*|+++ b/${path}|"
  done <"${WORK}/delta"
}

################################################################################
# changes of the running system

make_writable() {
  local probe="${ROOT}/.apply-base-pr.$$"

  if (: >"${probe}") 2>/dev/null; then
    rm -f "${probe}"
    return 0
  fi
  mount -o remount,rw "${ROOT}/" 2>/dev/null ||
    die "the root filesystem is read-only and cannot be remounted"
  REMOUNTED=1
}

check_space() {
  local action path need=1024 avail ORIG

  while IFS="${TAB}" read -r action path; do
    [ "${action}" != "D" ] && need=$((need + $(file_size_kb "${WORK}/stage-pr/${path}")))
    # an earlier run is reverted first: its saved original is the file
    # which is saved again
    original_of "${path}"
    [ -n "${ORIG}" ] && need=$((need + $(file_size_kb "${ORIG}")))
  done <"${WORK}/delta"
  avail=$(df -k -P "${ROOT}/" 2>/dev/null | awk 'NR == 2 { print $4 }')
  case "${avail}" in
    '' | *[!0-9]*) return 0 ;;
  esac
  [ "${avail}" -ge "${need}" ] ||
    die "not enough free space in the root filesystem (${need} kB needed, ${avail} kB free)"
}

# install_file <new file> <installed path> <mode> <owner>
install_file() {
  local tmp="$2.apply-base-pr.$$"

  # mv would move the file into a directory of that name
  if [ -d "$2" ] && [ ! -L "$2" ]; then
    return 1
  fi
  if ! cp "$1" "${tmp}" || ! chmod "$3" "${tmp}"; then
    rm -f "${tmp}"
    return 1
  fi
  if [ "$(id -u)" -eq 0 ] && ! chown "$4" "${tmp}"; then
    rm -f "${tmp}"
    return 1
  fi
  if [ -L "$2" ]; then
    rm -f "$2" || return 1
  fi
  mv -f "${tmp}" "$2"
}

# create_dirs <directory>: creates it and records the created directories
create_dirs() {
  local dir="$1" missing=""

  while [ ! -d "${ROOT}/${dir}" ]; do
    missing="${dir}
${missing}"
    case "${dir}" in
      */*) dir=${dir%/*} ;;
      *) break ;;
    esac
  done
  printf '%s' "${missing}" | while IFS= read -r dir; do
    mkdir "${ROOT}/${dir}" || exit 1
    chmod 755 "${ROOT}/${dir}"
    if ! printf 'X\t%s\n' "${dir}" >>"${STATE_DIR}/manifest"; then
      rmdir "${ROOT}/${dir}"
      exit 1
    fi
  done
}

# restore_system: puts back the files saved in the state directory
restore_system() {
  local action path result=0

  [ -f "${STATE_DIR}/manifest" ] || return 0
  reverse_lines "${STATE_DIR}/manifest" >"${WORK}/manifest.reverse" || return 1
  while IFS="${TAB}" read -r action path; do
    [ -n "${path}" ] || continue
    case "${action}" in
      A)
        rm -f "${ROOT}/${path}" || result=1
        ;;
      X)
        rmdir "${ROOT}/${path}" 2>/dev/null
        ;;
      M | D)
        if [ -d "${ROOT}/${path}" ] && [ ! -L "${ROOT}/${path}" ] &&
          { [ -L "${STATE_DIR}/backup/${path}" ] || [ -f "${STATE_DIR}/backup/${path}" ]; }; then
          # mv would move the original into the directory
          warn "a directory is in the place of the file to restore: /${path}"
          result=1
        elif [ -L "${STATE_DIR}/backup/${path}" ]; then
          rm -f "${ROOT}/${path}" && cp -a "${STATE_DIR}/backup/${path}" "${ROOT}/${path}" || result=1
        elif [ -f "${STATE_DIR}/backup/${path}" ]; then
          mkdir -p "$(dirname "${ROOT}/${path}")"
          cp -p "${STATE_DIR}/backup/${path}" "${ROOT}/${path}.apply-base-pr.$$" &&
            mv -f "${ROOT}/${path}.apply-base-pr.$$" "${ROOT}/${path}" || result=1
        fi
        ;;
    esac
  done <"${WORK}/manifest.reverse"
  if [ "${result}" -eq 0 ]; then
    rm -rf "${STATE_DIR}"
  fi
  return "${result}"
}

# apply_delta: saves the originals and installs the changed files
apply_delta() {
  local action path mode owner

  mkdir -p "${STATE_DIR}/backup" || return 1
  : >"${STATE_DIR}/manifest" || return 1
  {
    echo "VERSION=$(system_value VERSION)"
    echo "BASE=${BASE_REF}"
    echo "DATE=$(date '+%Y-%m-%d %H:%M:%S')"
  } >"${STATE_DIR}/info" || return 1
  cp "${WORK}/summary" "${STATE_DIR}/pulls" || return 1

  while IFS="${TAB}" read -r action path; do
    # the saved original and its manifest entry are written before the
    # file changes, so that an interrupted run can be reverted
    if [ "${action}" != "A" ] && { [ -e "${ROOT}/${path}" ] || [ -L "${ROOT}/${path}" ]; }; then
      mkdir -p "$(dirname "${STATE_DIR}/backup/${path}")" || return 1
      cp -a "${ROOT}/${path}" "${STATE_DIR}/backup/${path}" || return 1
    fi
    case "${action}" in
      A)
        create_dirs "$(dirname "${path}")" || return 1
        printf 'A\t%s\n' "${path}" >>"${STATE_DIR}/manifest" || return 1
        install_file "${WORK}/stage-pr/${path}" "${ROOT}/${path}" \
          "$(file_mode "${WORK}/stage-pr/${path}")" "0:0" || return 1
        ;;
      D)
        printf 'D\t%s\n' "${path}" >>"${STATE_DIR}/manifest" || return 1
        rm -f "${ROOT}/${path}" || return 1
        ;;
      *)
        printf 'M\t%s\n' "${path}" >>"${STATE_DIR}/manifest" || return 1
        mode=$(file_mode "${WORK}/stage-pr/${path}")
        owner="0:0"
        if [ -f "${ROOT}/${path}" ] && [ ! -L "${ROOT}/${path}" ]; then
          owner=$(stat -c '%u:%g' "${ROOT}/${path}")
          # keep the installed mode unless the pull request changes it
          if [ -f "${WORK}/stage-base/${path}" ] &&
            [ "${mode}" = "$(file_mode "${WORK}/stage-base/${path}")" ]; then
            mode=$(file_mode "${ROOT}/${path}")
          fi
        fi
        install_file "${WORK}/stage-pr/${path}" "${ROOT}/${path}" "${mode}" "${owner}" || return 1
        ;;
    esac
  done <"${WORK}/delta"
  sync
}

# restart_services <file with tab separated action and path>
restart_services() {
  local action path rega=0 hmserver=0

  while IFS="${TAB}" read -r action path; do
    case "${path}" in
      www/rega/* | bin/ReGaHss | bin/hm_*) rega=1 ;;
      # S62HMServer copies these templates to /var/etc when it starts
      opt/HMServer/* | etc/config_templates/log4j2.xml | etc/config_templates/crRFD.conf) hmserver=1 ;;
    esac
  done <"$1"

  # a test run against a directory tree has no services
  if [ "${RESTART}" -eq 0 ] || [ -n "${ROOT}" ]; then
    [ "${rega}" -eq 1 ] && msg "    ReGaHss has to be restarted to use the changes"
    [ "${hmserver}" -eq 1 ] && msg "    HMServer has to be restarted to use the changes"
    return 0
  fi
  if [ "${hmserver}" -eq 1 ] && [ -x /etc/init.d/S62HMServer ]; then
    info "Restarting HMServer"
    /etc/init.d/S62HMServer restart || warn "HMServer did not restart, please reboot"
  fi
  if [ "${rega}" -eq 1 ] && [ -x /etc/init.d/S70ReGaHss ]; then
    info "Restarting ReGaHss"
    /etc/init.d/S70ReGaHss restart || warn "ReGaHss did not restart, please reboot"
  fi
}

################################################################################
# commands

require_root() {
  if [ -z "${ROOT}" ] && [ "$(id -u)" -ne 0 ]; then
    die "this command has to be run as root"
  fi
}

cmd_status() {
  if [ ! -f "${STATE_DIR}/manifest" ]; then
    msg "No pull requests are applied to this system."
    return 0
  fi
  msg "Applied pull requests of ${BASE_REPO} ($(sed -n 's/^DATE=//p' "${STATE_DIR}/info")):"
  sed 's/^/    /' "${STATE_DIR}/pulls"
  msg "Changed files:"
  grep -v "^X${TAB}" "${STATE_DIR}/manifest" | show_delta
}

# revert_applied <message>: reverts the pull requests of an earlier run
revert_applied() {
  [ -f "${STATE_DIR}/manifest" ] || return 1
  info "$1"
  make_writable
  grep -v "^X${TAB}" "${STATE_DIR}/manifest" >"${WORK}/reverted"
  if ! restore_system; then
    # the files which were restored need their services as well
    restart_services "${WORK}/reverted"
    die "not all files could be restored, see ${STATE_DIR}"
  fi
  sync
  logger -t apply-base-pr "reverted the applied pull requests" 2>/dev/null
  return 0
}

cmd_revert() {
  require_root
  acquire_lock
  if ! revert_applied "Restoring the original files"; then
    msg "No pull requests are applied to this system."
    return 0
  fi
  restart_services "${WORK}/reverted"
  info "Done: the system holds its original files again"
  msg "    Reload the WebUI in your browser without its cache (Ctrl+F5)."
}

# verify_system: stops if the system does not hold the files which are to be
# replaced, unless --force was given
verify_system() {
  local result=0

  check_system || result=$?
  [ "${result}" -ne 0 ] || return 0
  if [ "${result}" -eq 2 ]; then
    [ "${DRY_RUN}" -eq 1 ] ||
      die "the pull requests replace something which is neither a file nor a link
       (see above), nothing was changed. This cannot be forced."
  elif [ "${FORCE}" -eq 1 ]; then
    warn "replacing these files as requested (--force)"
  elif [ "${DRY_RUN}" -eq 0 ]; then
    die "the system does not hold the expected files (changed by an addon or by hand?),
       nothing was changed. Use --force to replace them anyway."
  fi
}

# show_code: names the code of the pull requests which creates files
show_code() {
  local count

  count=$(grep -c . "${WORK}/code")
  head -n 10 "${WORK}/code" | sed 's/^/    /'
  [ "${count}" -le 10 ] || msg "    ... and $((count - 10)) more"
}

# stage_pull_requests <pull requests>: generates the files of the system
# without and with the pull requests and writes their differences to
# ${WORK}/delta
stage_pull_requests() {
  local arg group

  if [ -e "${WORK}/need.webui" ]; then
    require_tools "${TCLSH}"
    for arg in ${GEN_WEBUI_INPUTS}; do
      echo "${arg}" >>"${WORK}/members"
    done
  fi
  if [ -e "${WORK}/need.tcl" ]; then
    require_tools "${TCLSH}"
    for arg in ${GEN_TCL_INPUTS}; do
      echo "${arg}" >>"${WORK}/members"
    done
  fi

  detect_base
  fetch_base
  # shellcheck disable=SC2086
  prepare_trees $1

  # Code of the pull requests which the generators would run waits for the
  # consent of the user: --yes gives it, a dry run never does.
  : >"${WORK}/code"
  DEFERRED=""
  for group in webui tcl; do
    [ -e "${WORK}/need.${group}" ] || continue
    pull_request_code "${group}" >"${WORK}/code.${group}"
    [ -s "${WORK}/code.${group}" ] || continue
    cat "${WORK}/code.${group}" >>"${WORK}/code"
    if [ "${ASSUME_YES}" -eq 0 ] || [ "${DRY_RUN}" -eq 1 ]; then
      DEFERRED="${DEFERRED} ${group}"
    fi
  done
  DEFERRED=${DEFERRED# }
  if [ -s "${WORK}/code" ] && [ -z "${DEFERRED}" ]; then
    msg "The pull requests change code which creates files of this system."
    msg "It is run now, as requested (--yes):"
    show_code
  fi

  info "Generating the files to install"
  stage_tree "${WORK}/base" "${WORK}/stage-base"
  stage_tree "${WORK}/pr" "${WORK}/stage-pr" "${DEFERRED}"
  compute_delta

  # The files are compared with the originals of the system, which after an
  # earlier run are the files that run saved.
  verify_system
}

# show_changes <unsupported>: lists the files to install
show_changes() {
  local count group path

  count=$(grep -c . "${WORK}/delta")
  if [ "${count}" -gt 0 ]; then
    msg "Files to install (${count}):"
    show_delta <"${WORK}/delta"
    [ "${SHOW_DIFF}" -eq 1 ] && show_diff
  elif [ -z "${DEFERRED}" ]; then
    msg "The pull requests change no files of this system."
    [ "$1" -eq 1 ] && msg "    Some of their changes could not be applied (see above)."
  fi
  if [ -n "${DEFERRED}" ]; then
    msg "The pull requests change code which creates files of this system:"
    show_code
    msg "It only runs once the changes are confirmed. The files it creates are"
    msg "not compared yet and may change as well:"
    for group in ${DEFERRED}; do
      generated_files "${group}" | while IFS= read -r path; do
        msg "    /${path}"
      done
    done
  fi
}

cmd_apply() {
  local arg pr prs="" count unsupported=0

  [ -n "${PRS}" ] || {
    usage >&2
    exit 1
  }
  for arg in ${PRS}; do
    pr=$(pr_number "${arg}") || die "not a pull request number: ${arg}"
    case " ${prs} " in
      *" ${pr} "*) ;;
      *) prs="${prs} ${pr}" ;;
    esac
  done
  prs=${prs# }

  [ "${DRY_RUN}" -eq 1 ] || require_root
  [ -r "${ROOT}/VERSION" ] || die "${ROOT}/VERSION not found, is this an OpenCCU system?"
  require_tools curl tar awk sed cmp find sort stat "${NODE}"
  # held from here on: the saved state is read before it is changed
  [ "${DRY_RUN}" -eq 1 ] || acquire_lock

  info "Reading the pull requests of ${BASE_REPO}"
  : >"${WORK}/plan"
  : >"${WORK}/members"
  : >"${WORK}/static.map"
  : >"${WORK}/unsupported"
  : >"${WORK}/summary"
  for pr in ${prs}; do
    fetch_pr "${pr}"
    plan_pr "${pr}"
    printf '#%s  %s (%s, %s)\n' "${pr}" "$(cat "${WORK}/pr-${pr}/title")" \
      "$(cat "${WORK}/pr-${pr}/author")" "$(cat "${WORK}/pr-${pr}/commit")" >>"${WORK}/summary"
    sed 's/^/    /' "${WORK}/summary" | tail -n 1
    if [ -f "${WORK}/pr-${pr}/state" ] && [ "$(cat "${WORK}/pr-${pr}/state")" != "open" ]; then
      warn "pull request #${pr} is $(cat "${WORK}/pr-${pr}/state")"
    fi
  done

  if [ -s "${WORK}/unsupported" ]; then
    unsupported=1
    msg "The following changes cannot be applied to a running system:"
    awk -F '\t' '{ printf "    %s  %s (%s)\n", $1, $2, $3 }' "${WORK}/unsupported"
    [ "${PARTIAL}" -eq 1 ] ||
      die "nothing was changed, use --partial to apply the pull requests without these changes"
  fi
  # Pull requests without any file to install still replace the ones of an
  # earlier run.
  if [ ! -s "${WORK}/plan" ]; then
    : >"${WORK}/delta"
  else
    stage_pull_requests "${prs}"
  fi

  count=$(grep -c . "${WORK}/delta")
  show_changes "${unsupported}"
  if [ -f "${STATE_DIR}/manifest" ]; then
    msg "The pull requests of the earlier run are reverted first:"
    sed 's/^/    /' "${STATE_DIR}/pulls"
  fi

  if [ "${DRY_RUN}" -eq 1 ]; then
    msg "Dry run: nothing was changed."
    return 0
  fi
  if [ "${count}" -eq 0 ] && [ ! -f "${STATE_DIR}/manifest" ] && [ -z "${DEFERRED}" ]; then
    return 0
  fi

  if [ "${ASSUME_YES}" -eq 0 ]; then
    msg ""
    msg "The code of these pull requests is not reviewed and runs with root"
    msg "permissions. Apply it to test systems only."
    [ -z "${DEFERRED}" ] ||
      msg "The code named above runs right after the confirmation."
    [ -t 0 ] || die "no terminal to ask for confirmation, use --yes to apply the changes"
    printf 'Apply the changes to this system? [y/N] '
    read -r arg || arg=""
    case "${arg}" in
      y | Y | yes | YES | j | J) ;;
      *) die "aborted, nothing was changed" ;;
    esac
  fi

  if [ "${ASSUME_YES}" -eq 0 ] && [ -z "${DEFERRED}" ] && [ "${count}" -gt 0 ]; then
    # the system may have changed while the script waited for the answer
    verify_system
  fi
  if [ -n "${DEFERRED}" ]; then
    info "Generating the files which need the code of the pull requests"
    stage_deferred
    count=$(grep -c . "${WORK}/delta")
    show_changes "${unsupported}"
    if [ "${count}" -eq 0 ] && [ ! -f "${STATE_DIR}/manifest" ]; then
      return 0
    fi
  fi

  make_writable
  check_space
  revert_applied "Reverting the pull requests of the earlier run"
  if [ "${count}" -eq 0 ]; then
    restart_services "${WORK}/reverted"
    info "Done: the system holds its original files again"
    return 0
  fi
  info "Installing the files"
  if ! apply_delta; then
    warn "installing the files failed, restoring the originals"
    restore_system || die "not all files could be restored, see ${STATE_DIR}"
    if [ -f "${WORK}/reverted" ]; then
      # the files of the earlier run are gone, their services still use them
      restart_services "${WORK}/reverted"
      die "the pull requests were not applied, the system holds its original files again"
    fi
    die "nothing was changed"
  fi
  logger -t apply-base-pr "applied pull requests of ${BASE_REPO}: ${prs}" 2>/dev/null

  # the files reverted from an earlier run need their services as well
  if [ -f "${WORK}/reverted" ]; then
    cat "${WORK}/reverted" >>"${WORK}/delta"
  fi
  restart_services "${WORK}/delta"

  info "Done: applied pull request(s) ${prs}"
  [ "${unsupported}" -eq 1 ] && msg "    Some of their changes could not be applied (see above)."
  msg "    Reload the WebUI in your browser without its cache (Ctrl+F5)."
  msg "    Restore the original files with: ${SCRIPT_NAME} --revert"
}

# internal: generate the assets of a source tree (used by the test suite)
cmd_generate() {
  [ "$#" -eq 2 ] || die "usage: ${SCRIPT_NAME} --generate <OpenCCU-Base source> <output directory>"
  local src out
  require_tools "${TCLSH}" "${NODE}"
  src=$(cd "$1" && pwd) || die "directory not found: $1"
  mkdir -p "$2" || die "cannot create $2"
  out=$(cd "$2" && pwd)
  generate_webui "${src}" "${out}" || die "cannot generate the WebUI files"
  generate_tcl "${src}" "${out}" || die "cannot generate the Homematic Tcl package"
}

################################################################################
# main

while [ "$#" -gt 0 ]; do
  case "$1" in
    -n | --dry-run) DRY_RUN=1 ;;
    -d | --diff) SHOW_DIFF=1 ;;
    -y | --yes) ASSUME_YES=1 ;;
    -f | --force) FORCE=1 ;;
    -p | --partial) PARTIAL=1 ;;
    -k | --keep) KEEP=1 ;;
    --prune-cache) PRUNE_CACHE=1 ;;
    -v | --verbose) VERBOSE=1 ;;
    --no-restart) RESTART=0 ;;
    --base)
      [ "$#" -ge 2 ] || die "--base needs a commit or tag"
      BASE_REF="$2"
      shift
      ;;
    --workdir)
      [ "$#" -ge 2 ] || die "--workdir needs a directory"
      WORK_PARENT="$2"
      shift
      ;;
    --status) COMMAND="status" ;;
    --revert) COMMAND="revert" ;;
    --generate)
      shift
      cmd_generate "$@"
      exit 0
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    -V | --version)
      echo "${SCRIPT_NAME} ${SCRIPT_VERSION}"
      exit 0
      ;;
    -*) die "unknown option: $1 (see --help)" ;;
    *) PRS="${PRS} $1" ;;
  esac
  shift
done

if [ "${COMMAND}" = "status" ]; then
  cmd_status
  exit 0
fi

# /tmp is kept in memory on an OpenCCU system, the sources need disk space
if [ -z "${WORK_PARENT}" ]; then
  if [ -d /usr/local/tmp ] && [ -w /usr/local/tmp ]; then
    WORK_PARENT="/usr/local/tmp"
  else
    WORK_PARENT="${TMPDIR:-/tmp}"
  fi
fi
WORK_PARENT=$(cd "${WORK_PARENT}" 2>/dev/null && pwd) || die "directory not found: ${WORK_PARENT}"
WORK=$(mktemp -d "${WORK_PARENT}/apply-base-pr.XXXXXX") || die "cannot create a temporary directory in ${WORK_PARENT}"
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

case "${COMMAND}" in
  revert) cmd_revert ;;
  *) cmd_apply ;;
esac
