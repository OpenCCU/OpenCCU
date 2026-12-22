#!/usr/bin/env python3
"""Check the text of a release and the summary of the update dialog made by
scripts/release-notes.py."""
import contextlib
import importlib.util
import io
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "release_notes", ROOT / "scripts/release-notes.py")
rn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rn)

EN = """<!-- how to write it, e.g.
1. **an example** (#1)
-->
## ⭐ Highlights

1. **Sort programs:** Moved with
   the mouse. (OpenCCU-Base#397)
2. **Fewer add-ons:** Built in. ([#414](https://github.com/OpenCCU/OpenCCU-Base/pull/414))

### ⚠️ Before you update

- Some add-ons are removed. (#4931) **Exception:** `HB-X`. (#4944)
"""
DE = """## ⭐ Highlights

1. **Programme sortieren:** Größe & "Ort" <b> per Maus. (OpenCCU-Base#397)
2. **Weniger Addons:** Eingebaut. (OpenCCU-Base#414)

### ⚠️ Vor dem Update beachten

- Einige Addons werden entfernt. (#4931) **Ausnahme:** `HB-X`. (#4944)
"""
CHANGELOG = """#### 🏠 CCU/homematicIP Service Changes

- bump openccu-base to 3.89.15 (#90, @jens-maus)
- fix a service of the WebUI (#80, @Copilot)

#### 🌐 WebUI Changes

- fix a service of the WebUI (#80, @Copilot)

#### 🖥️ Operating System Changes

- bump kernel-upstream from 6.18.40 to 6.18.44 (#79, @jens-maus)
- bump kernel-upstream from 6.18.38 to 6.18.40 (#70, @jens-maus)
- bump rpi to kernel 6.18.44 (#69, @jens-maus)

#### 🔄 Other Changes

- build(deps): bump kernel-upstream from 6.18.30 to 6.18.38 (#60, @x)
- No changes
"""
URL = "https://github.com/OpenCCU/OpenCCU-Base"
SECTIONS = f"""## Component changes

### ReGaHss

#### R1.00.0388.0288 (2026-12-19)

* fix events of the interfaces.
  (cf. [OpenCCU/OpenCCU#4932](https://github.com/OpenCCU/OpenCCU/issues/4932))
* add an option.

### webui

#### 3.89.15 (2026-12-21)

* sort programs ([#397]({URL}/pull/397), fixes [#36]({URL}/issues/36), @a).
* add a dialog ([#398]({URL}/pull/398), @b).
* fix a dialog ([#399]({URL}/pull/399), @b).
"""
VALUES = {"VERSION": "3.89.15.20261222", "PREVIOUS_TAG": "3.89.14.20261121"}


def components():
    return rn.components_of(rn.load_base_changes(), SECTIONS, "3.89.15")


class HighlightsTest(unittest.TestCase):
    def test_references_become_links(self):
        found = rn.parse_highlights(EN)
        self.assertEqual(found["highlights"][0],
                         "**Sort programs:** Moved with the mouse. "
                         f"([#397]({URL}/issues/397))")
        self.assertEqual(found["highlights"][1],
                         f"**Fewer add-ons:** Built in. ([#414]({URL}/pull/414))")
        self.assertEqual(found["fixes"], [])

    def test_release_page(self):
        text = rn.render_highlights(rn.parse_highlights(EN))
        self.assertTrue(text.startswith("## ⭐ Highlights\n\n1. **Sort"))
        self.assertIn("\n2. **Fewer", text)
        self.assertIn("\n### ⚠️ Before you update\n\n- Some", text)
        self.assertNotIn("Important fixes", text)
        self.assertRegex(rn.render_highlights("none"), r"^<!--.*-->\n\n$")
        self.assertIn("XXXXX", rn.render_highlights(None))

    def test_states(self):
        self.assertIsNone(rn.parse_highlights("<!-- x -->\n## ⭐ Highlights\n"))
        self.assertEqual(rn.parse_highlights("<!-- x -->\nNone\n"), "none")
        for text in ("## Other\n", "text\n", "## ⭐ Highlights\n\ntext\n"):
            self.assertRaises(ValueError, rn.parse_highlights, text)

    def problems(self, en, de):
        return rn.check_highlights({"en": rn.parse_highlights(en),
                                    "de": rn.parse_highlights(de)})

    def test_check(self):
        self.assertEqual(self.problems(EN, DE), [])
        self.assertEqual(self.problems("none", "none"), [])
        self.assertIn("differ", self.problems(EN, "none")[0])
        self.assertIn("no pull request",
                      self.problems(EN, DE.replace(" (OpenCCU-Base#414)", ""))[0])
        for other in ("OpenCCU-Base#415", "#414"):
            self.assertIn("different issues", self.problems(
                EN, DE.replace("OpenCCU-Base#414", other))[0])
        # links to a comment name the issue or pull request as well
        comment = f"[#%d]({URL}/pull/%d#issuecomment-1)"
        self.assertEqual(self.problems(
            EN, DE.replace("OpenCCU-Base#414", comment % (414, 414))), [])
        self.assertIn("different issues", self.problems(
            EN.replace(f"{URL}/pull/414", f"{URL}/pull/414#issuecomment-2"),
            DE.replace("OpenCCU-Base#414", comment % (415, 415)))[0])
        # the case of the repository does not matter
        self.assertEqual(self.problems(EN, DE.replace(
            "OpenCCU-Base#414",
            f"[#414]({URL.replace('OpenCCU', 'openccu')}/pull/414)")), [])
        # neither a discussion nor a commit is an issue or pull request
        for other in ("discussions/414", "commit/414"):
            self.assertIn("no pull request", self.problems(
                EN.replace(f"{URL}/pull/414", f"{URL}/{other}"), DE)[0])
        self.assertIn("different number of items",
                      self.problems(EN, DE.split("### ")[0])[0])
        many = "## ⭐ Highlights\n" + "- item (#1)\n" * 11
        self.assertIn("11 highlights", self.problems(many, many)[0])

    def test_files_are_valid(self):
        found = {lang: rn.read_highlights(lang) for lang in rn.LANGUAGES}
        self.assertEqual(rn.check_highlights(found), [])

    def test_highlights_of_the_previous_release(self):
        written = rn.parse_highlights(EN)
        self.assertEqual(rn.current_highlights("en", EN), written)
        self.assertEqual(rn.current_highlights("en", EN, "none"), written)
        # unchanged since the release, also with other instructions
        self.assertIsNone(rn.current_highlights("en", EN, EN))
        self.assertIsNone(rn.current_highlights("en", "<!-- x -->\n" + EN, EN))
        # two small releases in a row
        with contextlib.redirect_stderr(io.StringIO()) as output:
            self.assertEqual(rn.current_highlights("en", "none", "none"), "none")
        self.assertIn("::warning::", output.getvalue())
        # only one language was written
        self.assertIn("de: not written yet", rn.check_highlights({
            "en": written, "de": rn.current_highlights("de", DE, DE)})[0])
        with self.assertRaisesRegex(ValueError, "next.en.md: unknown heading"):
            rn.current_highlights("en", "## Other\n")

    def test_released_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def git(*args):
                subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x",
                                "-c", "commit.gpgsign=false",
                                "-c", "tag.gpgsign=false", *args],
                               cwd=tmp, check=True, capture_output=True)

            git("init", "-q")
            git("commit", "-q", "--allow-empty", "-m", "x")
            git("tag", "1.0")
            path = tmp / ".github/release-highlights/next.de.md"
            path.parent.mkdir(parents=True)
            path.write_text(DE, "utf-8")
            git("add", "-A")
            git("commit", "-q", "-m", "x")
            git("tag", "1.1")
            with mock.patch.multiple(rn, ROOT=tmp, HIGHLIGHTS=path.parent):
                self.assertEqual(rn.released_text("de", "1.0"), "")
                self.assertEqual(rn.released_text("de", "1.1"), DE)
                self.assertEqual(rn.read_highlights("de", "1.0"),
                                 rn.parse_highlights(DE))
                self.assertIsNone(rn.read_highlights("de", "1.1"))
                self.assertRaises(subprocess.CalledProcessError,
                                  rn.released_text, "de", "1.2")


class ChangesTest(unittest.TestCase):
    def test_categories(self):
        self.assertEqual(rn.parse_categories(CHANGELOG), {
            "🏠 CCU/homematicIP Service":
                ["- fix a service of the WebUI (#80, @jens-maus)"],
            "🖥️ Operating System": [
                "- bump kernel-upstream from 6.18.30 to 6.18.44 (#79, @jens-maus)",
                "- bump rpi to kernel 6.18.44 (#69, @jens-maus)"]})

    def test_newest_update_by_time_of_the_merge(self):
        text = ("#### A Changes\n- bump foo from 1 to 2 (#20, @a) "
                "<!-- 2026-12-01T10:00:00.000Z -->\n#### B Changes\n"
                "- bump foo from 2 to 3 (#10, @a) <!-- 2026-12-02T10:00:00.000Z -->\n")
        self.assertEqual(rn.parse_categories(text),
                         {"B": ["- bump foo from 1 to 3 (#10, @a)"]})

    def test_components(self):
        found = components()
        self.assertEqual([c[0] for c in found], ["webui", "ReGaHss"])
        self.assertEqual(found[0][3][0], f"- sort programs ([#397]({URL}/pull/397), "
                                         f"[#36]({URL}/issues/36), @a)")
        self.assertEqual(found[1][3], [
            "- fix events of the interfaces ([#4932]"
            "(https://github.com/OpenCCU/OpenCCU/issues/4932), @jens-maus)",
            "- add an option (@jens-maus)"])

    def notes(self, limit=120000):
        return rn.render_notes(rn.TEMPLATE.read_text("utf-8"), VALUES,
                               rn.parse_highlights(EN),
                               rn.parse_categories(CHANGELOG), components(), limit)

    def test_release_text(self):
        text = self.notes()
        self.assertNotIn("${", text)
        order = [text.index(p) for p in (
            "## ⭐ Highlights", "### ⚠️", "## 🚧 All changes", "## 📝 Support",
            "## 📦 Download")]
        self.assertEqual(order, sorted(order))
        self.assertIn("compare/3.89.14.20261121...3.89.15.20261222", text)
        self.assertIn("<b>🧩 OpenCCU-Base</b> (5 changes)</summary>", text)
        self.assertIn("<b>ReGaHss</b> R1.00.0388.0288 (2 changes)</summary>", text)
        self.assertIn("Service</b> (1 change)</summary>", text)
        self.assertEqual(text.count("<details>"), text.count("</details>"))
        # Markdown in HTML needs an empty line in front of it
        self.assertNotRegex(text, r"</summary>\n[^\n]")

    def test_limit_leaves_out_the_longest_component(self):
        full = self.notes()
        text = self.notes(len(full.encode()) - 1)
        self.assertLess(len(text), len(full))
        self.assertIn(f"[changelog of webui]({URL}/blob/3.89.15/src/webui/"
                      "CHANGELOG.md)", text)
        self.assertNotIn("add a dialog", text)
        self.assertIn("<b>webui</b> (3 changes)", text)
        self.assertIn("add an option", text)


class DialogTest(unittest.TestCase):
    def dialog(self, language, highlights):
        return rn.render_dialog(language, VALUES["VERSION"], highlights,
                                rn.parse_categories(CHANGELOG), components())

    def test_highlights(self):
        text = self.dialog("de", rn.parse_highlights(DE))
        self.assertTrue(text.isascii())
        order = [text.index(p) for p in (
            "OpenCCU 3.89.15.20261222", "Vor dem Update", "Highlights",
            "Release-Seite auf GitHub")]
        self.assertEqual(order, sorted(order))
        self.assertIn("<b>Programme sortieren:</b> Gr&#246;&#223;e &amp; &quot;Ort&quot; "
                      "&lt;b&gt; per Maus.</li>", text)
        self.assertIn("entfernt. <b>Ausnahme:</b> <code>HB-X</code>.</li>", text)
        self.assertNotRegex(re.sub(r"&#\d+;", "", text), r"#\d")

    def test_links(self):
        self.assertEqual(rn.to_html('[a](https://x.org/"onclick=1) [b](javascript:x)'),
                         '<a href="https://x.org/&quot;onclick=1" '
                         'target="_blank">a</a> b')

    def test_without_highlights_lists_the_changes(self):
        for highlights in ("none", None):
            text = self.dialog("en", highlights)
            self.assertIn("Changes in this version", text)
            self.assertIn("OpenCCU-Base: changes in webui, ReGaHss</li>", text)
            self.assertIn("fix a service of the WebUI (#80, @jens-maus)</li>", text)
            self.assertNotIn("openccu-base to", text)

    def test_eula_files_start_with_the_summary(self):
        begin, end = ("<!-- OPENCCU_CHANGELOG_BEGIN -->",
                      "<!-- OPENCCU_CHANGELOG_END -->")
        files = list((ROOT / "release/updatepkg").glob("*/EULA.*"))
        self.assertTrue(files)
        for path in files:
            text = path.read_text("ascii")
            self.assertEqual((text.count(begin), text.count(end)), (1, 1), path)
            self.assertLess(text.index(begin), text.index("&#9749;"), path)
            if path.name.endswith("_nightly"):
                # the warning of an experimental version stays on top
                self.assertLess(text.index('color="red"'), text.index(begin))


class DraftTest(unittest.TestCase):
    def setUp(self):
        self.text = rn.render_notes(rn.TEMPLATE.read_text("utf-8"), VALUES, None,
                                    {}, [], 120000)

    def test_refresh_keeps_edits_and_adds_missing_highlights(self):
        edited = self.text.replace("**XXXXX** release", "**major** release")
        found = rn.parse_highlights(EN)
        for text in (edited, edited.replace("\n", "\r\n")):
            result = rn.refresh(text, found)
            self.assertIn("**major** release", result)
            self.assertIn("1. **Sort programs", result)
            self.assertNotIn(rn.PLACEHOLDER, result)
        self.assertEqual(rn.refresh(edited, None), edited)
        # a test run before those of the previous release ("none") are replaced
        without = rn.refresh(edited, "none")
        self.assertNotIn("⭐", without)
        self.assertEqual(rn.refresh(without, "none"), without)
        self.assertEqual(rn.refresh(without, found), rn.refresh(edited, found))
        # highlights which are there already are not touched
        own = rn.refresh(edited, found).replace("Sort programs", "My text")
        self.assertEqual(rn.refresh(own, found), own)

    def test_checksums(self):
        prefix = "OpenCCU-3.89.15.20261222"
        names = re.findall(r"\[(OpenCCU-3[^\]]*)\]\(", self.text)
        self.assertGreater(len(names), 10)

        def manifest(digit):
            return "".join(f"123 {digit * 64}  {n}\n" for n in names) + \
                f"9 {'f' * 64}  {prefix}-rpi5.img\n"
        text, count = rn.enter_checksums(self.text, [manifest("a")])
        self.assertEqual(count, len(names))
        self.assertEqual(text.count("a" * 64), len(names))
        self.assertNotIn("XSHA", text)
        self.assertEqual(rn.without_checksum(text, [manifest("a")]), [])
        self.assertEqual(rn.without_checksum(text, [manifest("b")]), names)
        self.assertEqual(rn.without_checksum(self.text, [manifest("a")]), names)
        # a repeated build replaces the former checksums
        text, count = rn.enter_checksums(text, [manifest("b")])
        self.assertEqual((count, text.count("b" * 64)), (len(names),) * 2)
        self.assertNotIn("a" * 64, text)
        # those of a test run are not kept
        text = rn.refresh(text, None, reset_checksums=True)
        self.assertNotIn("b" * 64, text)
        self.assertIn(f"SHA256: XSHA{prefix}-rpi5.zipX</sub>", text)
        self.assertEqual(rn.enter_checksums(text, [manifest("c")])[1], len(names))

    def test_candidates(self):
        def item(title, *labels):
            return {"title": title, "number": 1, "labels": [{"name": n} for n in labels],
                    "html_url": "https://github.com/OpenCCU/OpenCCU-Base/pull/1"}
        text = rn.candidates([item("webui: fix x"), item("add y", "highlight"),
                              item("z fails", ":bug: bug-report")])
        new, fixed = text.split("### Fixed")
        self.assertIn(f"- add y ([OpenCCU-Base#1]({URL}/pull/1))", new)
        self.assertIn("webui: fix x", fixed)
        self.assertIn("z fails", fixed)
        self.assertIn("No issue", rn.candidates([]))


if __name__ == "__main__":
    unittest.main()
