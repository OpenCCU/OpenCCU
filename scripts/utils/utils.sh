#!/bin/bash

set -e
set -o pipefail

function resolve_latest_github_stable_tag() {
  local owner=${1}
  local repo=${2}
  local tag_filter_pattern=${3:-'^[vV]?[0-9]+(\.[0-9]+)*$'}
  local tag

  tag=$(git ls-remote --tags --refs "https://github.com/${owner}/${repo}.git" \
    | awk -F/ '{ print $NF }' \
    | grep -E "${tag_filter_pattern}" \
    | grep -Eiv '(alpha|beta|rc|pre|preview)' \
    | sort -V \
    | tail -n1)

  if [[ -z "${tag}" ]]; then
    echo "Failed to resolve latest stable tag for ${owner}/${repo} (pattern: ${tag_filter_pattern})" >&2
    exit 1
  fi

  echo "${tag}"
}

function resolve_latest_github_stable_release_tag() {
  local owner=${1}
  local repo=${2}
  local tag_filter_pattern=${3:-'^[vV]?[0-9]+(\.[0-9]+)*$'}
  local tag

  tag=$(python3 - "${owner}" "${repo}" "${tag_filter_pattern}" <<'PY'
import re
import sys
import urllib.request
import urllib.error
import json
import os
import xml.etree.ElementTree as ET

owner, repo, tag_filter_pattern = sys.argv[1:]
api_url = f"https://api.github.com/repos/{owner}/{repo}/releases"
feed_url = f"https://github.com/{owner}/{repo}/releases.atom"
tag_regex = re.compile(tag_filter_pattern)
ns = {"atom": "http://www.w3.org/2005/Atom"}
headers = {
    "Accept": "application/vnd.github+json",
    "Accept-Language": "en-US,en;q=0.5",
    "User-Agent": "OpenCCU-dependency-updater",
}
api_headers = dict(headers)
token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
if token:
    api_headers["Authorization"] = f"Bearer {token}"

try:
    page = 1
    while True:
        request = urllib.request.Request(
            f"{api_url}?per_page=100&page={page}",
            headers=api_headers,
        )
        with urllib.request.urlopen(request) as response:
            releases = json.load(response)
        if not releases:
            break
        for release in releases:
            tag = release.get("tag_name", "")
            if release.get("draft") or release.get("prerelease"):
                continue
            if not tag_regex.fullmatch(tag):
                continue
            print(tag)
            sys.exit(0)
        page += 1
except (urllib.error.URLError, json.JSONDecodeError):
    print(f"GitHub API lookup failed for {owner}/{repo}, falling back to release pages", file=sys.stderr)

try:
    with urllib.request.urlopen(urllib.request.Request(feed_url, headers=headers)) as response:
        root = ET.fromstring(response.read())

    # Check only the first 100 Atom entries to mirror the API page size and avoid unbounded fallback requests.
    for entry in root.findall("atom:entry", ns)[:100]:
        link = entry.find("atom:link", ns)
        if link is None:
            continue

        release_url = link.attrib.get("href", "")
        tag = release_url.rsplit("/", 1)[-1]
        if not tag_regex.fullmatch(tag):
            continue

        with urllib.request.urlopen(urllib.request.Request(release_url, headers=headers)) as response:
            html = response.read().decode("utf-8", errors="ignore")
        # Best-effort fallback: the Atom feed omits prerelease/draft flags, so use the rendered release label.
        # This intentionally trades some fragility for a structured-data-free fallback when the API is unavailable.
        if ">Pre-release<" in html or ">Draft<" in html:
            continue

        print(tag)
        sys.exit(0)
except (urllib.error.URLError, ET.ParseError):
    print(f"GitHub release page fallback failed for {owner}/{repo}; no stable release could be resolved", file=sys.stderr)
PY
)

  if [[ -z "${tag}" ]]; then
    echo "Failed to resolve latest stable release tag for ${owner}/${repo} (pattern: ${tag_filter_pattern})" >&2
    exit 1
  fi

  echo "${tag}"
}

function strip_v_prefix() {
  local version=${1}
  echo "${version#v}"
}

function resolve_latest_github_head_commit() {
  local owner=${1}
  local repo=${2}
  local commit

  commit=$(git ls-remote "https://github.com/${owner}/${repo}.git" HEAD | awk '{ print $1 }')

  if [[ -z "${commit}" ]]; then
    echo "Failed to resolve latest HEAD commit for ${owner}/${repo}" >&2
    exit 1
  fi

  echo "${commit}"
}

function resolve_latest_github_head_commit_for_path() {
  local owner=${1}
  local repo=${2}
  local path=${3}
  local token=${GH_TOKEN:-${GITHUB_TOKEN:-}}
  local auth=()
  local commit

  # Unauthenticated API requests share a small hourly limit per IP address,
  # which hosted CI runners often exhaust.
  if [[ -n "${token}" ]]; then
    auth=(--header="Authorization: Bearer ${token}")
  fi

  commit=$(wget --quiet "${auth[@]}" -O - "https://api.github.com/repos/${owner}/${repo}/commits?path=${path}&per_page=1" \
    | grep '"sha"' \
    | sed -n -E '1s/.*"sha": "([^"]+)".*/\1/p')

  if [[ -z "${commit}" ]]; then
    echo "Failed to resolve latest commit for path ${path} in ${owner}/${repo}" >&2
    exit 1
  fi

  echo "${commit}"
}

function exit_if_version_unchanged() {
  local current_version=${1}
  local resolved_version=${2}
  local component_name=${3}

  if [[ -n "${current_version}" && "${current_version}" == "${resolved_version}" ]]; then
    echo "${component_name}: version ${resolved_version} is already current, skipping archive download and hash update"
    exit 0
  fi
}

# Report a human readable version label for the update (e.g. a firmware
# release date when the package itself is pinned to a commit SHA). Used by
# the dependency update workflow for the PR title and commit message instead
# of the plain package version. No-op outside of GitHub Actions.
function report_update_version_label() {
  local label=${1}

  if [[ -n "${GITHUB_OUTPUT}" && -n "${label}" ]]; then
    echo "version_label=${label}" >>"${GITHUB_OUTPUT}"
  fi
}

# Report the previous and new version of the update explicitly, e.g. when
# an update script changes more than one package or the version can not be
# read from the version file of the dependency update workflow. Used for the
# PR branch name and metadata instead of the version file. No-op outside of
# GitHub Actions.
function report_update_versions() {
  local previous_version=${1}
  local version=${2}

  if [[ -n "${GITHUB_OUTPUT}" && -n "${version}" ]]; then
    echo "previous_version=${previous_version}" >>"${GITHUB_OUTPUT}"
    echo "version=${version}" >>"${GITHUB_OUTPUT}"
  fi
}

# Report additional (markdown) details about the update which are appended
# to the PR body by the dependency update workflow. No-op outside of GitHub
# Actions.
function report_update_details() {
  local details=${1}
  local delimiter

  if [[ -n "${GITHUB_OUTPUT}" && -n "${details}" ]]; then
    delimiter="EOF_$(date +%s%N)"
    {
      echo "details<<${delimiter}"
      echo "${details}"
      echo "${delimiter}"
    } >>"${GITHUB_OUTPUT}"
  fi
}

# Describe a commit of a GitHub repository relative to its latest reachable
# tag (git describe), e.g. "3.89.11-60-gbe2b31c" for the 60th commit after
# tag 3.89.11, or just "3.89.11" if the commit itself is tagged. Only tags
# starting with the optional prefix are considered and the prefix is stripped
# from the result. Prints nothing if no matching tag is found.
function describe_github_commit() {
  local owner=${1}
  local repo=${2}
  local commit=${3}
  local tag_prefix=${4}
  local repo_dir
  local description=""

  repo_dir=$(mktemp -d)
  # treeless clone, only fetches commits and tags
  if git clone -q --bare --filter=tree:0 "https://github.com/${owner}/${repo}.git" "${repo_dir}" 2>/dev/null; then
    description=$(git -C "${repo_dir}" describe --tags --abbrev=7 --match "${tag_prefix}*" "${commit}" 2>/dev/null || true)
  fi
  rm -rf "${repo_dir}"

  echo "${description#"${tag_prefix}"}"
}

# Report version label and details of a commit pinned GitHub package to the
# dependency update workflow, using the upstream tags (see
# describe_github_commit) so that e.g. "bump foo to 1.2.3-4-gabcdef0" is used
# instead of a plain commit SHA. No-op for non-commit versions and outside of
# GitHub Actions.
function report_github_commit_update() {
  local owner=${1}
  local repo=${2}
  local current_commit=${3}
  local commit=${4}
  local tag_prefix=${5}
  local label current_label current_ref
  local details

  if [[ -z "${GITHUB_OUTPUT}" || ! "${commit}" =~ ^[0-9a-f]{40}$ ]]; then
    return 0
  fi

  label=$(describe_github_commit "${owner}" "${repo}" "${commit}" "${tag_prefix}")
  report_update_version_label "${label}"

  if [[ "${current_commit}" =~ ^[0-9a-f]{40}$ ]]; then
    current_ref=${current_commit:0:7}
    current_label=$(describe_github_commit "${owner}" "${repo}" "${current_commit}" "${tag_prefix}")
  else
    # currently pinned to a release tag
    current_ref=${current_commit}
    current_label=${current_commit#"${tag_prefix}"}
  fi

  details="- Changes........: https://github.com/${owner}/${repo}/compare/${current_ref}...${commit:0:7}"
  if [[ -n "${label}" ]]; then
    details+=$'\n'"- Version........: \`${current_label:-${current_ref}}\` → \`${label}\`"
  fi
  report_update_details "${details}"
}
