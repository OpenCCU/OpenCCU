#!/bin/bash
# shellcheck source=/dev/null
#
# Updates the Raspberry Pi kernel (raspberrypi/linux) of the rpi3/rpi4/rpi5
# platforms together with a matching rpi-firmware (raspberrypi/firmware)
# in one step.
#
# Without arguments the newest stable_YYYYMMDD tag of raspberrypi/linux is
# used, but only if it is newer than the kernel currently in use (a kernel
# pinned to a commit is never downgraded). The firmware is then selected to
# match that kernel, because raspberrypi/firmware does not provide a
# 1.YYYYMMDD release tag for every stable_YYYYMMDD kernel tag:
#
#  1. a 1.YYYYMMDD firmware release tag built from exactly that kernel
#     commit (according to its extra/git_hash)
#  2. otherwise the newest firmware commit still built from exactly that
#     kernel commit
#  3. otherwise the newest firmware commit not newer than the kernel which
#     was built from a kernel of the same series (e.g. 6.18) that is not
#     newer than the selected kernel
#
# OpenCCU only uses the GPU boot files of rpi-firmware (bootcode.bin,
# start*.elf, fixup*.dat), the kernel, DTBs and overlays come from its own
# kernel build. Therefore the firmware does not have to be built from the
# identical kernel, but should not target a newer kernel. A firmware which
# is already newer than the selected one is kept.
#
# If the kernel is already current, the firmware is only switched to a
# 1.YYYYMMDD release tag built from exactly the current kernel (e.g. one
# published after the kernel update), so that a firmware selected by rule
# 2 or 3 is replaced by the official release once it is available.
#
# Usage: update-rpi.sh [<kernel-ref> [<firmware-commit>]]
#
#   kernel-ref       stable_YYYYMMDD tag or commit of raspberrypi/linux
#                    (default: newest stable_YYYYMMDD tag)
#   firmware-commit  commit SHA of raspberrypi/firmware
#                    (default: selected as described above)
#
set -e
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/utils/utils.sh"

RPI_OWNER="raspberrypi"
RPI_CONFIG="buildroot-external/configs/rpi4.config"
LINUX_HASH_FILE="buildroot-external/patches/linux/linux.hash"

# firmware builds (extra/git_hash changes) are queried in pages, up to a
# maximum number of pages
FIRMWARE_BUILDS_PER_PAGE=100
FIRMWARE_BUILDS_MAX_PAGES=10

# GET request to the GitHub REST API (path relative to api.github.com)
function rpi_github_api() {
  local path=${1}
  local token=${GH_TOKEN:-${GITHUB_TOKEN:-}}
  local auth=()

  if [[ -n "${token}" ]]; then
    auth=(--header "Authorization: Bearer ${token}")
  fi

  curl -fsSL --retry 3 \
    --header "Accept: application/vnd.github+json" \
    --header "User-Agent: OpenCCU-dependency-updater" \
    "${auth[@]}" "https://api.github.com/${path}"
}

# content of a file of a raspberrypi repository at a certain commit
function rpi_github_raw() {
  local repo=${1}
  local ref=${2}
  local path=${3}

  curl -fsSL --retry 3 "https://raw.githubusercontent.com/${RPI_OWNER}/${repo}/${ref}/${path}"
}

# tags of a raspberrypi repository matching a pattern, as "<tag> <commit>"
# lines (annotated tags are resolved to the commit they point to)
function rpi_github_tags() {
  local repo=${1}
  local pattern=${2}
  local refs

  refs=$(git ls-remote --tags "https://github.com/${RPI_OWNER}/${repo}.git") || return 1
  awk '{
        ref = $2
        sub("^refs/tags/", "", ref)
        if (ref ~ /\^\{\}$/) {
          sub(/\^\{\}$/, "", ref)
          peeled[ref] = $1
        } else {
          plain[ref] = $1
        }
      }
      END {
        for (ref in plain) {
          print ref, ((ref in peeled) ? peeled[ref] : plain[ref])
        }
      }' <<<"${refs}" \
    | grep -E "${pattern}" || true
}

# "<sha> <committer-date>" of a ref (tag, branch or commit)
function rpi_commit_info() {
  local repo=${1}
  local ref=${2}

  rpi_github_api "repos/${RPI_OWNER}/${repo}/commits/${ref}" \
    | jq -r '"\(.sha) \(.commit.committer.date)"'
}

# first parent of a commit
function rpi_commit_parent() {
  local repo=${1}
  local sha=${2}

  local parent

  parent=$(rpi_github_api "repos/${RPI_OWNER}/${repo}/commits/${sha}" | jq -r '.parents[0].sha // empty') || return 1
  [[ -n "${parent}" ]] || return 1
  echo "${parent}"
}

# newest firmware commit up to a date
function rpi_firmware_commit_until() {
  local until=${1}

  rpi_github_api "repos/${RPI_OWNER}/firmware/commits?sha=master&until=${until}&per_page=1" | jq -r '.[0].sha // empty'
}

# firmware commits which changed extra/git_hash (i.e. new kernel builds),
# newest first, optionally limited to a time range (one page of results)
function rpi_firmware_builds() {
  local since=${1}
  local until=${2}
  local page=${3:-1}
  local query="sha=master&path=extra/git_hash&per_page=${FIRMWARE_BUILDS_PER_PAGE}&page=${page}"

  if [[ -n "${since}" ]]; then
    query+="&since=${since}"
  fi
  if [[ -n "${until}" ]]; then
    query+="&until=${until}"
  fi

  rpi_github_api "repos/${RPI_OWNER}/firmware/commits?${query}" | jq -r '.[].sha'
}

# kernel commit a firmware commit was built from (extra/git_hash)
function rpi_firmware_kernel_commit() {
  local sha=${1}
  local git_hash

  git_hash=$(rpi_github_raw firmware "${sha}" extra/git_hash | tr -d '[:space:]') || return 1
  [[ -n "${git_hash}" ]] || return 1
  echo "${git_hash}"
}

# kernel version (e.g. 6.18.60) of a raspberrypi/linux commit
function rpi_kernel_version() {
  local sha=${1}
  local version

  version=$(rpi_github_raw linux "${sha}" Makefile \
    | awk -F' *= *' '
        /^VERSION *=/ { v = $2 }
        /^PATCHLEVEL *=/ { p = $2 }
        /^SUBLEVEL *=/ { s = $2 }
        END { if (v != "") print v "." p "." s }') || return 1
  [[ -n "${version}" ]] || return 1
  echo "${version}"
}

# read lines into an array (an empty string results in an empty array)
# shellcheck disable=SC2034 # the array is a nameref to the caller's array
function lines_to_array() {
  local -n array=${1}
  local lines=${2}

  array=()
  if [[ -n "${lines}" ]]; then
    mapfile -t array <<<"${lines}"
  fi
}

# kernel series of a version, e.g. 6.18 for 6.18.60
function kernel_series() {
  echo "${1%.*}"
}

# returns 0 if version a is greater than version b
function version_gt() {
  local a=${1}
  local b=${2}

  [[ "${a}" != "${b}" && "$(printf '%s\n%s\n' "${a}" "${b}" | sort -V | tail -n1)" == "${a}" ]]
}

# returns 0 if a firmware git_hash refers to a kernel commit
function git_hash_matches() {
  local git_hash=${1}
  local kernel_sha=${2}

  [[ ${#git_hash} -ge 7 && "${kernel_sha}" == "${git_hash}"* ]]
}

# shift an ISO 8601 date by a number of days
function date_shift() {
  local date=${1}
  local days=${2}

  date -u -d "${date} ${days} days" +%Y-%m-%dT%H:%M:%SZ
}

# latest point in time a firmware may be from to count as "not newer than
# the kernel": the end of the release day of a stable_YYYYMMDD tag or the
# commit date otherwise
function kernel_cutoff_date() {
  local ref=${1}
  local commit_date=${2}

  if [[ "${ref}" =~ ^stable_([0-9]{4})([0-9]{2})([0-9]{2})$ ]]; then
    echo "${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${BASH_REMATCH[3]}T23:59:59Z"
  else
    echo "${commit_date}"
  fi
}

# The select_firmware_* functions print nothing if no suitable firmware
# exists and return non-zero if a lookup fails.

# Find a 1.YYYYMMDD firmware release tag built from exactly the given
# kernel commit. Prints "<sha>|<tag>".
function select_firmware_release() {
  local kernel_sha=${1}
  local kernel_date=${2}
  local first tags tag sha day git_hash

  # a firmware release can not be (much) older than its kernel, but may be
  # published any time later
  first=$(date_shift "${kernel_date}" -7 | cut -c1-10 | tr -d '-')
  tags=$(rpi_github_tags firmware '^1\.[0-9]{8} ') || return 1

  while read -r tag sha; do
    day=${tag#1.}
    if [[ -z "${tag}" || "${day}" < "${first}" ]]; then
      continue
    fi
    git_hash=$(rpi_firmware_kernel_commit "${sha}") || return 1
    if git_hash_matches "${git_hash}" "${kernel_sha}"; then
      echo "${sha}|${tag}"
      return 0
    fi
  done < <(sort -r <<<"${tags}")
}

# Find the newest firmware commit built from exactly the given kernel
# commit. Prints the firmware commit SHA.
function select_firmware_exact_build() {
  local kernel_sha=${1}
  local kernel_date=${2}
  local since builds=() chunk page out i j git_hash head latest next parent

  # all kernel builds since the kernel commit (newest first)
  since=$(date_shift "${kernel_date}" -1)
  for ((page = 1; page <= FIRMWARE_BUILDS_MAX_PAGES; page++)); do
    out=$(rpi_firmware_builds "${since}" "" "${page}") || return 1
    lines_to_array chunk "${out}"
    builds+=("${chunk[@]}")
    if [[ ${#chunk[@]} -lt ${FIRMWARE_BUILDS_PER_PAGE} ]]; then
      break
    fi
  done

  # the build of the kernel follows the kernel commit shortly, so search
  # from the oldest build on
  for ((i = ${#builds[@]} - 1; i >= 0; i--)); do
    git_hash=$(rpi_firmware_kernel_commit "${builds[i]}") || return 1
    if ! git_hash_matches "${git_hash}" "${kernel_sha}"; then
      continue
    fi

    next=""
    if [[ ${i} -gt 0 ]]; then
      next=${builds[i - 1]}
    else
      # no newer kernel build yet, use the newest firmware commit unless a
      # newer kernel build arrived in the meantime
      head=$(resolve_latest_github_head_commit "${RPI_OWNER}" firmware) || return 1
      git_hash=$(rpi_firmware_kernel_commit "${head}") || return 1
      if git_hash_matches "${git_hash}" "${kernel_sha}"; then
        echo "${head}"
        return 0
      fi
      # determine the new kernel build following the matching one
      out=$(rpi_firmware_builds "${since}" "" 1) || return 1
      lines_to_array latest "${out}"
      for ((j = 1; j < ${#latest[@]}; j++)); do
        if [[ "${latest[j]}" == "${builds[i]}" ]]; then
          next=${latest[j - 1]}
          break
        fi
      done
    fi

    if [[ -n "${next}" ]]; then
      # last firmware commit before the next kernel build, if it is still
      # built from the kernel
      parent=$(rpi_commit_parent firmware "${next}") || return 1
      git_hash=$(rpi_firmware_kernel_commit "${parent}") || return 1
      if git_hash_matches "${git_hash}" "${kernel_sha}"; then
        echo "${parent}"
        return 0
      fi
    fi
    echo "${builds[i]}"
    return 0
  done
}

# Find the newest firmware commit up to the cutoff date built from a
# kernel of the same series which is not newer than the given version.
# Prints "<sha>|<kernel version the firmware was built from>".
function select_firmware_fallback() {
  local kernel_version=${1}
  local cutoff=${2}
  local builds page out build newer="" fw_kernel_sha fw_kernel_version sha

  # kernel builds up to the cutoff date, newest first, page by page
  for ((page = 1; page <= FIRMWARE_BUILDS_MAX_PAGES; page++)); do
    out=$(rpi_firmware_builds "" "${cutoff}" "${page}") || return 1
    lines_to_array builds "${out}"
    for build in "${builds[@]}"; do
      fw_kernel_sha=$(rpi_firmware_kernel_commit "${build}") || return 1
      fw_kernel_version=$(rpi_kernel_version "${fw_kernel_sha}") || return 1
      if [[ "$(kernel_series "${fw_kernel_version}")" != "$(kernel_series "${kernel_version}")" ]] \
        || version_gt "${fw_kernel_version}" "${kernel_version}"; then
        newer=${build}
        continue
      fi
      if [[ -z "${newer}" ]]; then
        sha=$(rpi_firmware_commit_until "${cutoff}") || return 1
      else
        # last firmware commit before the next (unsuitable) kernel build
        sha=$(rpi_commit_parent firmware "${newer}") || return 1
      fi
      [[ -n "${sha}" ]] || return 1
      echo "${sha}|${fw_kernel_version}"
      return 0
    done
    if [[ ${#builds[@]} -lt ${FIRMWARE_BUILDS_PER_PAGE} ]]; then
      break
    fi
  done
}

function firmware_lookup_failed() {
  echo "rpi-firmware: looking up the firmware matching the kernel failed, nothing was changed" >&2
  exit 1
}

function short_ref() {
  local ref=${1}

  if [[ "${ref}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "${ref:0:7}"
  else
    echo "${ref}"
  fi
}

function main() {
  local current_kernel_ref current_firmware
  local cur_kernel_sha cur_kernel_date cur_kernel_version
  local kernel_ref kernel_sha kernel_date kernel_version
  local kernel_update=false
  local fw_sha="" fw_label="" fw_note="" fw_date cur_fw_sha cur_fw_date result
  local generic_version label details previous_version version

  current_kernel_ref=$(sed -nE 's|^BR2_LINUX_KERNEL_CUSTOM_TARBALL_LOCATION="https://github.com/raspberrypi/linux/archive/([^"]+)\.tar\.gz"$|\1|p' "${RPI_CONFIG}" | head -n1)
  current_firmware=$(sed -nE 's|^BR2_PACKAGE_RPI_FIRMWARE_VERSION="([^"]+)"$|\1|p' "${RPI_CONFIG}" | head -n1)
  if [[ -z "${current_kernel_ref}" || -z "${current_firmware}" ]]; then
    echo "Unable to determine the current rpi kernel/firmware from ${RPI_CONFIG}" >&2
    exit 1
  fi

  kernel_ref=${1:-$(resolve_latest_github_stable_tag "${RPI_OWNER}" linux '^stable_[0-9]+$')}

  read -r cur_kernel_sha cur_kernel_date < <(rpi_commit_info linux "${current_kernel_ref}")
  read -r kernel_sha kernel_date < <(rpi_commit_info linux "${kernel_ref}")
  cur_kernel_version=$(rpi_kernel_version "${cur_kernel_sha}")
  kernel_version=$(rpi_kernel_version "${kernel_sha}")
  if [[ -z "${cur_kernel_sha}" || -z "${kernel_sha}" || -z "${cur_kernel_version}" || -z "${kernel_version}" ]]; then
    echo "Unable to resolve the rpi kernel commits/versions (${current_kernel_ref}, ${kernel_ref})" >&2
    exit 1
  fi

  if [[ "${kernel_sha}" == "${cur_kernel_sha}" ]]; then
    echo "rpi-kernel: ${current_kernel_ref} (${cur_kernel_version}) is already current"
  elif [[ -n "${1}" ]]; then
    kernel_update=true
  elif version_gt "${cur_kernel_version}" "${kernel_version}"; then
    echo "rpi-kernel: ${kernel_ref} (${kernel_version}) is older than the current kernel ${current_kernel_ref} (${cur_kernel_version}), skipping"
  elif [[ "${kernel_version}" == "${cur_kernel_version}" && ! "${kernel_date}" > "${cur_kernel_date}" ]]; then
    echo "rpi-kernel: ${kernel_ref} (${kernel_version}) is not newer than the current kernel ${current_kernel_ref}, skipping"
  else
    kernel_update=true
  fi

  if [[ "${kernel_update}" != "true" ]]; then
    # kernel unchanged: only switch to a firmware release tag built from
    # exactly the current kernel
    kernel_ref=${current_kernel_ref}
    kernel_sha=${cur_kernel_sha}
    kernel_date=${cur_kernel_date}
    kernel_version=${cur_kernel_version}
  fi

  # select the firmware (a failed lookup aborts before anything is changed,
  # only a successful search without result keeps the current firmware)
  if [[ -n "${2}" ]]; then
    fw_sha=${2}
    fw_label=$(short_ref "${fw_sha}")
    fw_note="manually selected"
  else
    result=$(select_firmware_release "${kernel_sha}" "${kernel_date}") || firmware_lookup_failed
    if [[ -n "${result}" ]]; then
      fw_sha=${result%%|*}
      fw_label=${result#*|}
      fw_note="release tag \`${fw_label}\`, built from kernel \`$(short_ref "${kernel_sha}")\` (${kernel_version})"
    elif [[ "${kernel_update}" == "true" ]]; then
      result=$(select_firmware_exact_build "${kernel_sha}" "${kernel_date}") || firmware_lookup_failed
      if [[ -n "${result}" ]]; then
        fw_sha=${result}
        fw_label=$(short_ref "${fw_sha}")
        fw_note="no release tag for this kernel, newest firmware commit built from kernel \`$(short_ref "${kernel_sha}")\` (${kernel_version})"
      else
        result=$(select_firmware_fallback "${kernel_version}" "$(kernel_cutoff_date "${kernel_ref}" "${kernel_date}")") || firmware_lookup_failed
        if [[ -n "${result}" ]]; then
          fw_sha=${result%%|*}
          fw_label=$(short_ref "${fw_sha}")
          fw_note="no firmware build of this kernel, newest firmware commit up to the kernel release built from kernel ${result#*|}"
        fi
      fi
    fi
  fi

  if [[ -n "${fw_sha}" && -z "${2}" ]]; then
    # never replace the firmware with an older one
    read -r cur_fw_sha cur_fw_date < <(rpi_commit_info firmware "${current_firmware}")
    read -r fw_sha fw_date < <(rpi_commit_info firmware "${fw_sha}")
    if [[ -z "${cur_fw_sha}" || -z "${fw_sha}" ]]; then
      echo "Unable to resolve the rpi-firmware commits (${current_firmware}, ${fw_label})" >&2
      exit 1
    fi
    if [[ "${fw_sha}" == "${cur_fw_sha}" ]]; then
      fw_note="unchanged, already the firmware matching this kernel"
      fw_sha=""
    elif [[ ! "${fw_date}" > "${cur_fw_date}" ]]; then
      echo "rpi-firmware: selected firmware ${fw_label} is older than the current firmware $(short_ref "${current_firmware}"), keeping it"
      fw_note="kept, the firmware matching this kernel (${fw_label}) is older than the current one"
      fw_sha=""
    fi
  elif [[ -z "${fw_sha}" && "${kernel_update}" == "true" ]]; then
    fw_note="kept, no suitable firmware found for this kernel"
  fi

  if [[ "${kernel_update}" != "true" && -z "${fw_sha}" ]]; then
    echo "rpi-firmware: $(short_ref "${current_firmware}") is already current"
    exit 0
  fi

  # update kernel and firmware
  if [[ "${kernel_update}" == "true" ]]; then
    "${SCRIPT_DIR}/update-rpi-kernel.sh" "${kernel_ref}"
  fi
  if [[ -n "${fw_sha}" ]]; then
    "${SCRIPT_DIR}/update-rpi-firmware.sh" "${fw_sha}"
  fi

  # report version, label and details for the dependency update workflow
  if [[ "${kernel_update}" == "true" ]]; then
    previous_version=$(short_ref "${current_kernel_ref}")
    version=$(short_ref "${kernel_ref}")
    label="kernel $(short_ref "${kernel_ref}") (${kernel_version})"
    if [[ -n "${fw_sha}" ]]; then
      label+=" and firmware ${fw_label}"
    fi
  else
    previous_version="firmware-$(short_ref "${current_firmware}")"
    version="firmware-$(short_ref "${fw_sha}")"
    label="firmware ${fw_label} (kernel $(short_ref "${kernel_ref}"))"
  fi
  report_update_versions "${previous_version}" "${version}"
  report_update_version_label "${label}"

  generic_version=$(sed -nE 's/^sha256 +[0-9a-f]+ +linux-([0-9.]+)\.tar\.xz$/\1/p' "${LINUX_HASH_FILE}" | sort -V | tail -n1)
  if [[ "${kernel_update}" == "true" ]]; then
    details="- Kernel.........: \`$(short_ref "${current_kernel_ref}")\` (${cur_kernel_version}) → \`$(short_ref "${kernel_ref}")\` (${kernel_version})"
    details+=$'\n'"- Kernel changes.: https://github.com/${RPI_OWNER}/linux/compare/$(short_ref "${current_kernel_ref}")...$(short_ref "${kernel_ref}")"
  else
    details="- Kernel.........: \`$(short_ref "${kernel_ref}")\` (${kernel_version}), unchanged"
  fi
  if [[ -n "${fw_sha}" ]]; then
    details+=$'\n'"- Firmware.......: \`$(short_ref "${current_firmware}")\` → \`$(short_ref "${fw_sha}")\`, ${fw_note}"
    details+=$'\n'"- Firmware changes: https://github.com/${RPI_OWNER}/firmware/compare/$(short_ref "${current_firmware}")...$(short_ref "${fw_sha}")"
  else
    details+=$'\n'"- Firmware.......: \`$(short_ref "${current_firmware}")\`, ${fw_note}"
  fi
  if [[ -n "${generic_version}" ]]; then
    details+=$'\n'"- Generic kernel.: ${generic_version} (other platforms)"
  fi
  if [[ "${kernel_update}" == "true" && "$(kernel_series "${kernel_version}")" != "$(kernel_series "${cur_kernel_version}")" ]]; then
    details+=$'\n\n'"> [!WARNING]"
    details+=$'\n'"> The kernel series changes from $(kernel_series "${cur_kernel_version}") to $(kernel_series "${kernel_version}")."
    details+=$'\n'"> This requires a manual review of the kernel configuration (\`board/rpi*/kernel.config\`), the board patches and the generic kernel version of the other platforms before merging."
  fi
  if [[ "${kernel_update}" == "true" && -z "${fw_sha}" && -z "${fw_label}" ]]; then
    details+=$'\n\n'"> [!NOTE]"
    details+=$'\n'"> No rpi-firmware matching this kernel was found, the firmware was not updated."
    details+=$'\n'"> Please select a suitable firmware commit manually (\`scripts/update-rpi-firmware.sh <commit>\`)."
  fi
  report_update_details "${details}"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
