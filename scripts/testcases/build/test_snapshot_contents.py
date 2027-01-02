#!/usr/bin/env python3
"""Check the list of the pull requests contained in a snapshot.

scripts/snapshot-contents.py is run on two small git repositories with a
release, a published snapshot and the commits of the next snapshot.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/snapshot-contents.py"
BASE_MK = "buildroot-external/package/openccu-base/openccu-base.mk"
VERSION = "1.2.3.20260103-abcdef0"


class SnapshotContentsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.openccu = Path(tmp.name, "openccu")
        self.base = Path(tmp.name, "base")
        for repo in (self.openccu, self.base):
            self.git(tmp.name, "init", "-q", str(repo))

        self.pin(self.commit(self.base, "webui: released (#1)"))
        self.commit(self.openccu, "release bump [1.2.3.20260101]")
        self.git(self.openccu, "tag", "1.2.3.20260101")
        self.pin(self.commit(self.base, "webui: earlier (#2)"))
        self.commit(self.openccu, "bump openccu-base to 1.2.3-1 (#10)")
        built = self.commit(self.openccu, "fix: earlier (#11)")
        # merged while the snapshot was built
        self.commit(self.openccu, "fix: during the build (#12)")
        self.previous = f"1.2.3.20260102-{built[:7]}"
        self.commit(self.openccu, f"snapshot bump [{self.previous}]")
        self.pin(self.commit(self.base, "rfd: new (#3)"))
        self.commit(self.openccu, "bump openccu-base to 1.2.3-2 (#13)")
        self.commit(self.base, "rfd: not in the snapshot (#4)")

    @staticmethod
    def git(repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
             "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, repo, subject):
        self.git(repo, "commit", "-q", "--allow-empty", "-m", subject)
        return self.git(repo, "rev-parse", "HEAD")

    def pin(self, commit):
        path = self.openccu / BASE_MK
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"OPENCCU_BASE_VERSION = {commit}\n", encoding="utf-8")
        self.git(self.openccu, "add", BASE_MK)

    def run_script(self):
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(self.openccu), str(self.base), "HEAD", VERSION],
            check=False, capture_output=True, text=True)

    def sections(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        head, new, earlier = result.stdout.split("\n## ")
        self.assertIn(f"# Snapshot {VERSION}\n", head)
        return new, earlier

    def test_changes_are_split_at_the_previous_snapshot(self):
        new, earlier = self.sections()
        self.assertTrue(new.startswith(f"New since snapshot {self.previous}\n"))
        self.assertIn("(https://github.com/OpenCCU/OpenCCU/pull/12) fix: during the build", new)
        self.assertIn("(https://github.com/OpenCCU/OpenCCU-Base/pull/3) rfd: new", new)
        self.assertNotIn("earlier", new)
        self.assertIn("since release 1.2.3.20260101\n", earlier)
        self.assertIn("(https://github.com/OpenCCU/OpenCCU/pull/11) fix: earlier", earlier)
        self.assertIn("(https://github.com/OpenCCU/OpenCCU-Base/pull/2) webui: earlier", earlier)
        self.assertEqual(earlier.count("\n- "), 2)

    def test_only_contained_changes_are_listed(self):
        text = "".join(self.sections())
        for subject in ("released", "not in the snapshot", "bump"):
            self.assertNotIn(subject, text)

    def test_release_after_the_previous_snapshot(self):
        self.commit(self.openccu, "release bump [1.2.3.20260103]")
        self.git(self.openccu, "tag", "1.2.3.20260103")
        self.commit(self.openccu, "fix: after the release (#14)")
        new, earlier = self.sections()
        self.assertIn("fix: after the release", new)
        self.assertEqual(earlier.count("- no changes"), 2)

    def test_subjects_are_escaped(self):
        commit = self.commit(self.openccu, "fix <b>a_b</b> [x](y) `c` &amp; for @user")
        new, _ = self.sections()
        self.assertIn(f"- [{commit[:7]}](https://github.com/OpenCCU/OpenCCU/commit/{commit[:7]}) "
                      "fix \\<b\\>a\\_b\\</b\\> \\[x\\](y) \\`c\\` \\&amp; for @\u200buser", new)

    def test_missing_pin_is_an_error(self):
        (self.openccu / BASE_MK).write_text("\n", encoding="utf-8")
        self.git(self.openccu, "add", BASE_MK)
        self.commit(self.openccu, "remove the pin")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
