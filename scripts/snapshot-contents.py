#!/usr/bin/env python3
"""Print the pull requests contained in a snapshot as markdown.

Usage: scripts/snapshot-contents.py <openccu-dir> <openccu-base-dir> <commit> <version>

<commit> is the OpenCCU commit the snapshot is built from, <version> the full
snapshot version. The changes are listed in two sections: those since the
previous snapshot, and those the previous snapshot already contained since the
last OpenCCU release. Each section has the commits of OpenCCU itself and those
of OpenCCU-Base between the revisions pinned in openccu-base.mk.
"""

import re
import subprocess
import sys

GITHUB_URL = "https://github.com/OpenCCU"
BASE_MK = "buildroot-external/package/openccu-base/openccu-base.mk"
RELEASE_TAG_GLOB = "[0-9]*.[0-9]*.[0-9]*.[0-9]*"
SHORT_HASH_LEN = 7

PIN_RE = re.compile(r"^OPENCCU_BASE_VERSION = ([0-9a-f]{40})$", re.MULTILINE)
# "snapshot bump [<version>-<hash>]", <hash> is the commit the snapshot was built from
SNAPSHOT_BUMP_RE = re.compile(r"^snapshot bump \[(.*-([0-9a-f]{7,}))\]$")
PR_RE = re.compile(r"^(.*) \(#(\d+)\)$")
# commits without any information for the reader
SKIP_RE = re.compile(r"^(snapshot bump \[|release bump \[|bump openccu-base to |release: \d)")
# commit subjects are free text, so the linter must not check them
LINT_COMMENT = "<!-- markdownlint-disable -->"
MARKDOWN_RE = re.compile(r"([\\`*_\[\]<>|#&~])")


def git(repo, *args):
    """Return the output of a git command run in repo."""
    return subprocess.run(["git", "-C", repo, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def base_pin(repo, rev):
    """Return the OpenCCU-Base commit pinned by the OpenCCU revision rev."""
    match = PIN_RE.search(git(repo, "show", f"{rev}:{BASE_MK}"))
    if not match:
        sys.exit(f"error: no OpenCCU-Base commit found in {BASE_MK} of {rev}")
    return match.group(1)


def previous_snapshot(repo, commit):
    """Return (version, commit) of the last snapshot published before commit."""
    subject = git(repo, "log", "-1", "--no-merges", "--grep=^snapshot bump \\[",
                  "--format=%s", commit)
    match = SNAPSHOT_BUMP_RE.match(subject)
    if not match:
        sys.exit(f"error: no previous snapshot found before {commit}")
    version, built = match.groups()
    return version, git(repo, "rev-parse", "--verify", f"{built}^{{commit}}")


def escape(text):
    """Escape a commit subject for markdown, without notifying @names."""
    return MARKDOWN_RE.sub(r"\\\1", text).replace("@", "@\u200b")


def changes(repo, name, old, new):
    """Return the markdown list of the commits of repo between old and new."""
    lines = []
    for entry in git(repo, "log", "--no-merges", "--format=%h %s",
                     f"--abbrev={SHORT_HASH_LEN}", f"{old}..{new}").splitlines():
        commit, _, subject = entry.partition(" ")
        if SKIP_RE.match(subject):
            continue
        match = PR_RE.match(subject)
        if match:
            title, number = match.groups()
            link = f"[#{number}]({GITHUB_URL}/{name}/pull/{number})"
        else:
            title = subject
            link = f"[{commit}]({GITHUB_URL}/{name}/commit/{commit})"
        lines.append(f"- {link} {escape(title)}")
    return lines or ["- no changes"]


def section(title, openccu, base, old, new):
    """Return the markdown lines of the changes between two OpenCCU commits."""
    pin_old, pin_new = base_pin(openccu, old), base_pin(openccu, new)
    return ["", f"## {title}", "",
            "### OpenCCU", "", *changes(openccu, "OpenCCU", old, new), "",
            "### OpenCCU-Base", "", *changes(base, "OpenCCU-Base", pin_old, pin_new)]


def main():
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    openccu, base, rev, version = sys.argv[1:]
    commit = git(openccu, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}")
    release = git(openccu, "describe", "--tags", "--abbrev=0",
                  f"--match={RELEASE_TAG_GLOB}", commit)
    previous_version, previous = previous_snapshot(openccu, commit)
    print("\n".join([
        LINT_COMMENT, "",
        f"# Snapshot {version}", "",
        f"OpenCCU-Base: {base_pin(openccu, commit)[:SHORT_HASH_LEN]}",
        *section(f"New since snapshot {previous_version}", openccu, base, previous, commit),
        *section(f"Already in earlier snapshots since release {release}",
                 openccu, base, release, previous)]))


if __name__ == "__main__":
    main()
