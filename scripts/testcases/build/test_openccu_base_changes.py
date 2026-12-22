#!/usr/bin/env python3
"""Check the "OpenCCU-Base Changes" category of the release notes.

scripts/openccu-base-changes.py groups the new OpenCCU-Base changelog
entries by component under a heading linked to the changelog of the
component and keeps every pull request, issue and commit linked at the end
of an entry. The output of scripts/changelog-sections.py is given as text,
so no OpenCCU-Base checkout is needed.
"""
import importlib.util
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "openccu_base_changes", ROOT / "scripts/openccu-base-changes.py")
obc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(obc)

URL = "https://github.com/OpenCCU/OpenCCU-Base"
SECTIONS = f"""## Component changes

### ReGaHss

#### R1.00.0388.0269 (2026-11-11)

* fix the setters BreakOnRestart(value) of a rule destination leaving an
  extra value on the internal stack.
  (cf. [OpenCCU/OpenCCU#4722](https://github.com/OpenCCU/OpenCCU/issues/4722))

#### R1.00.0388.0268 (2026-11-02)

* add the option `-v` / `--version`.
  (cf. [OpenCCU/OpenCCU-Base#294]({URL}/pull/294))

### hmipserver

#### 3.89.14 (2026-11-21)

* update `HMIPServer.jar` to the build of 2026-11-19 from eQ-3. A client no
  longer leaks
  ([#399]({URL}/pull/399),
  [homematicip#18](https://github.com/homematicip/OpenCCU-Base/pull/18),
  fixes [#36]({URL}/issues/36), @cn-eq3).
* update `HMIPServer.jar` to the build of 2026-10-08 from eQ-3.
  ([8be251d]({URL}/commit/8be251dab67c05c3dd9a5daa48d89558ad709acc),
  @cn-eq3)

### rfd

#### 2.7.1 (2026-11-18)

* fix a request getting the answer of another one
  ([#282]({URL}/pull/282), @jens-maus).

#### 2.6.1 (2026-10-01)

* fix events getting lost under load ([#274]({URL}/pull/274), @hobbyquaker).

##### Migrated from OpenCCU patches

* patch 0001: something OpenCCU already had ([#1]({URL}/pull/1), @a).
"""


class OpenccuBaseChangesTest(unittest.TestCase):
    def render(self):
        body, versions = obc.groups(SECTIONS, {}, URL, "3.89.14")
        return obc.render(body, versions, URL, "3.89.14")

    def test_components_are_linked_headings_with_versions(self):
        text = self.render()
        self.assertTrue(text.startswith(obc.TITLE + "\n\n"))
        self.assertIn(
            f"##### [ReGaHss]({URL}/blob/3.89.14/src/ReGaHss/CHANGELOG.md) "
            "R1.00.0388.0268 – R1.00.0388.0269\n", text)
        self.assertIn(f"##### [rfd]({URL}/blob/3.89.14/src/rfd/CHANGELOG.md) "
                      "2.6.1 – 2.7.1\n", text)
        # the OpenCCU-Base release is not repeated for these components
        self.assertIn(f"##### [hmipserver]({URL}/blob/3.89.14/src/hmipserver/"
                      "CHANGELOG.md)\n", text)

    def test_entries_have_no_component_prefix(self):
        for line in self.render().splitlines():
            if line.startswith("- "):
                self.assertNotRegex(line, r"^- (ReGaHss|hmipserver|rfd): ")

    def test_cf_references_are_kept(self):
        text = self.render()
        self.assertIn("- fix the setters BreakOnRestart(value) of a rule destination "
                      "leaving an extra value on the internal stack "
                      f"[…]({URL}/blob/3.89.14/src/ReGaHss/CHANGELOG.md) "
                      "([OpenCCU#4722](https://github.com/OpenCCU/OpenCCU/issues/4722))",
                      text)
        self.assertIn(f"([OpenCCU-Base#294]({URL}/pull/294))", text)

    def test_all_pull_requests_issues_and_commits_are_kept(self):
        text = self.render()
        self.assertIn(
            f"([OpenCCU-Base#399]({URL}/pull/399), "
            "[homematicip/OpenCCU-Base#18](https://github.com/homematicip/OpenCCU-Base/pull/18), "
            f"[OpenCCU-Base#36]({URL}/issues/36), @cn-eq3)", text)
        self.assertIn(f"([8be251d]({URL}/commit/8be251dab67c05c3dd9a5daa48d89558ad709acc), "
                      "@cn-eq3)", text)

    def lines_of(self, changelog):
        # changelog-sections.py leaves out the empty lines within an entry
        lines = [line for line in changelog.splitlines() if line]
        markdown = "\n".join(["### ReGaHss", *lines]).replace("\n## ", "\n#### ")
        body, _ = obc.groups(markdown, {"ReGaHss": obc.entry_lines(changelog)},
                             URL, "new")
        return body["ReGaHss"]

    def test_ellipsis_links_to_the_changelog_lines(self):
        regahss = "https://github.com/OpenCCU/ReGaHss/pull"
        link = f"{URL}/blob/new/src/ReGaHss/CHANGELOG.md?plain=1"
        self.assertEqual(self.lines_of(f"""## R1 (2026-12-19)

* fix one: with
  - a list.

  ([#86]({regahss}/86))
* fix two.
* fix three. (cf. [#92]({regahss}/92),
  [OpenCCU/OpenCCU#5](https://github.com/OpenCCU/OpenCCU/issues/5))

* fix four. (cf. [OpenCCU/OpenCCU-Base#6]({URL}/pull/6))
* {"long " * 30}text. ([OpenCCU/OpenCCU-Base#7]({URL}/pull/7))
* log it (`a: b`). ([#93]({regahss}/93))
"""), [
            f"- fix one […]({link}#L3-L6)",
            f"- fix two […]({link}#L7-L7)",
            f"- fix three […]({link}#L8-L9) "
            "([OpenCCU#5](https://github.com/OpenCCU/OpenCCU/issues/5))",
            f"- fix four ([OpenCCU-Base#6]({URL}/pull/6))",
            f"- {'long ' * 24}[…]({link}#L12-L12) ([OpenCCU-Base#7]({URL}/pull/7))",
            f"- log it […]({link}#L13-L13)"])

    def test_discussions_are_kept(self):
        for url in ("https://github.com/orgs/OpenCCU/discussions/4932",
                    "https://github.com/OpenCCU/OpenCCU/discussions/4932"):
            self.assertEqual(
                obc.summarize(f"fix it. (cf. [OpenCCU/OpenCCU#4932]({url}))"),
                ("fix it", [("OpenCCU#4932", url)], []))

    def test_migrated_patches_are_left_out(self):
        self.assertNotIn("OpenCCU already had", self.render())

    def test_component_list_of_the_workflows(self):
        # .github/workflows/release*.yml read the components from the headings
        names = re.findall(r"^##### \[([A-Za-z0-9_.-]*)\]\(", self.render(), re.M)
        self.assertEqual(names, ["ReGaHss", "hmipserver", "rfd"])

    def test_limit_replaces_the_largest_components_by_a_changelog_link(self):
        body, versions = obc.groups(SECTIONS, {}, URL, "3.89.14")
        full = obc.render(body, versions, URL, "3.89.14")
        text = obc.fit(body, versions, URL, "3.89.11", "3.89.14", len(full) - 1)
        self.assertLessEqual(len(text), len(full) - 1)
        # hmipserver has the most text and is replaced first
        self.assertIn(f"- 2 changes, see the [changelog]({URL}/blob/3.89.14/src/"
                      "hmipserver/CHANGELOG.md)", text)
        self.assertIn("BreakOnRestart", text)
        self.assertEqual(obc.fit(body, versions, URL, "3.89.11", "3.89.14", 10), "")

    def test_limit_skips_replacements_that_are_not_shorter(self):
        # the ReGaHss entry has the most text but is shorter than its
        # replacement, the rfd entry is two characters longer than its own
        rfd = obc.changelog_line("rfd", 1, URL, "new")
        regahss = obc.changelog_line("ReGaHss", 1, URL, "new")
        body = {"ReGaHss": ["- " + "r" * (len(rfd) + 1)],
                "rfd": ["- " + "f" * len(rfd)]}
        self.assertGreater(len(body["ReGaHss"][0]), len(body["rfd"][0]))
        self.assertGreater(len(regahss), len(body["ReGaHss"][0]))
        full = obc.render(body, {}, URL, "new")
        text = obc.fit(body, {}, URL, "old", "new", len(full) - 2)
        self.assertIn(body["ReGaHss"][0], text)
        self.assertIn(rfd, text)
        self.assertNotIn("full commit log", text)


if __name__ == "__main__":
    unittest.main()
