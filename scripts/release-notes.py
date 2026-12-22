#!/usr/bin/env python3
"""Create the text of a release and the summary shown by the update dialog.

Usage: scripts/release-notes.py <command> [options]

  check       check the highlights files of the coming release
  notes       print the text of the release (GitHub release page)
  dialog      write the summary of the update dialog of the WebUI, one HTML
              fragment per language, included in release/updatepkg/*/EULA.*
  refresh     print an edited release text with its missing highlights added
  checksums   enter the checksums of the built files into a release text
  candidates  print a list of possible highlights (Markdown)
  archive     store the highlights of a release and start new ones

The highlights are written by hand, in English for the release page and in
English and German for the update dialog:

  .github/release-highlights/next.<lang>.md       of the coming release
  .github/release-highlights/<version>.<lang>.md  of a former release
  .github/release-highlights/template.<lang>.md   empty file to start with

A file which only holds the word "none" belongs to a release without
highlights. The list of all changes below the highlights is made of the pull
requests of OpenCCU (release-changelog-builder-action) and the changelogs of
the OpenCCU-Base components (scripts/openccu-base-changes.py):

- every area and every component is collapsed and shows its number of changes,
- an entry ends with "(#<number>, @<author>)", its links have no repository,
- a pull request with several labels is listed in the first category only,
- of several updates of the same package only the newest is listed.
"""

import argparse
import html
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
HIGHLIGHTS = ROOT / ".github/release-highlights"
TEMPLATE = ROOT / ".github/release-template.md"
GITHUB = "https://github.com"
LANGUAGES = ("en", "de")
MAX_HIGHLIGHTS = 10

# the sections of a highlights file: key, symbol of the heading
SECTIONS = (("highlights", "⭐"), ("fixes", "🛠"), ("before", "⚠"))
TITLES = {"highlights": "## ⭐ Highlights",
          "fixes": "### 🛠️ Important fixes",
          "before": "### ⚠️ Before you update"}
# the update dialog starts with what matters right before the installation
DIALOG_ORDER = ("before", "highlights", "fixes")
DIALOG_TEXTS = {
    "en": {"highlights": "⭐ Highlights",
           "fixes": "🛠️ Important fixes",
           "before": "⚠️ Before you update",
           "changes": "Changes in this version",
           "base": "OpenCCU-Base: changes in {}",
           "details": "All changes in detail:",
           "page": "release page on GitHub"},
    "de": {"highlights": "⭐ Highlights",
           "fixes": "🛠️ Wichtige Korrekturen",
           "before": "⚠️ Vor dem Update beachten",
           "changes": "Änderungen in dieser Version",
           "base": "OpenCCU-Base: Änderungen in {}",
           "details": "Alle Änderungen im Detail:",
           "page": "Release-Seite auf GitHub"}}
PLACEHOLDER = f"{TITLES['highlights']}\n\nXXXXX\n"

BASE_AREA = "🧩 OpenCCU-Base"
# the ReGaHss changelog of the releases up to 3.89.15 names no authors
DEFAULT_AUTHORS = {"ReGaHss": "jens-maus"}

COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
ITEM_RE = re.compile(r"(?:[-*]|\d+\.)\s+(.*)")
LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]*)\)")
# "[OpenCCU-Base#1](https://github.com/...)", shown as "#1"
LONG_LABEL_RE = re.compile(
    r"\[(?:[\w.-]+/)?[\w.-]+(#\d+)\](?=\(https://github\.com/)")
# "#1" and "OpenCCU-Base#1" outside of links in the highlights files
SHORT_REF_RE = re.compile(r"(?<![\w/\[&#-])(OpenCCU(?:-Base)?)?#(\d+)\b")
NUMBER_LINK_RE = re.compile(r"\[#\d+\]\((https://github\.com/[^)\s]*)\)")
# "owner/repo", number: an issue address may stand for a pull request
REFERENCE_RE = re.compile(
    r"\]\(https://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)"
    r"(?:[/?#][^)\s]*)?\)")
MERGED_RE = re.compile(r"\s*<!--\s*(.*?)\s*-->$")
NUMBER_GROUP_RE = re.compile(
    r"\s*\(\[#\d+\]\([^)\s]*\)(?:,\s*\[#\d+\]\([^)\s]*\))*\)")
ENTRY_AUTHOR_RE = re.compile(r"[ (]@[\w-]+")
BUMP_RE = re.compile(r"- (?:build\(deps\): )?bump (?P<package>\S+)"
                     r"(?: from (?P<old>\S+))? to .*?\(#(?P<number>\d+), @")
BASE_BUMP = "- bump openccu-base to "


def load_base_changes():
    """Return scripts/openccu-base-changes.py as a module."""
    spec = importlib.util.spec_from_file_location(
        "openccu_base_changes", ROOT / "scripts/openccu-base-changes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- highlights ----------------------------------------------------------

def link_references(text):
    """Return text with "#1" and "OpenCCU-Base#1" as links named "#1".
    GitHub forwards the address of an issue to the pull request."""
    text = LONG_LABEL_RE.sub(r"[\1]", text)
    return SHORT_REF_RE.sub(
        lambda m: f"[#{m[2]}]({GITHUB}/OpenCCU/{m[1] or 'OpenCCU'}"
                  f"/issues/{m[2]})", text)


def parse_highlights(text):
    """Return {section: [item, ...]} of a highlights file, "none" for a
    release without highlights or None if nothing was written yet."""
    text = COMMENT_RE.sub("", text)
    if text.strip().lower() == "none":
        return "none"
    result = {key: [] for key, _ in SECTIONS}
    section = None
    for line in text.splitlines():
        item = ITEM_RE.fullmatch(line.strip()) if line[:1].strip() else None
        if line.startswith("#"):
            section = next((k for k, symbol in SECTIONS if symbol in line), None)
            if section is None:
                raise ValueError(f"unknown heading: {line}")
        elif not line.strip():
            continue
        elif section is None:
            raise ValueError(f"text in front of the first heading: {line}")
        elif item:
            result[section].append(item[1].strip())
        elif line[:1].isspace() and result[section]:
            result[section][-1] += " " + line.strip()
        else:
            raise ValueError(f"neither a list item nor its indented "
                             f"continuation: {line}")
    if not any(result.values()):
        return None
    return {k: [link_references(i) for i in v] for k, v in result.items()}


def read_highlights(language, version=None, directory=HIGHLIGHTS):
    """Return the parsed highlights of a version, which are those of the
    coming release unless they are archived already (repeated build)."""
    path = directory / f"{version}.{language}.md"
    if not version or not path.exists():
        path = directory / f"next.{language}.md"
    if not path.exists():
        return None
    try:
        return parse_highlights(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"{path.name}: {error}") from None


def references(item):
    """Return the issues and pull requests an item names, sorted. GitHub
    ignores the case of the repository."""
    return sorted((repo.lower(), number)
                  for repo, number in REFERENCE_RE.findall(item))


def check_highlights(found):
    """Return the problems of {language: parsed highlights}."""
    states = {lang: "none" if h == "none" else "empty" if h is None else "text"
              for lang, h in found.items()}
    if len(set(states.values())) > 1:
        return ["the languages differ: " +
                ", ".join(f"{lang}: {s}" for lang, s in states.items())]
    if "text" not in states.values():
        return []
    problems = []
    for lang, sections in found.items():
        count = len(sections["highlights"])
        if not 1 <= count <= MAX_HIGHLIGHTS:
            problems.append(f"{lang}: {count} highlights, expected 1 to "
                            f"{MAX_HIGHLIGHTS}")
        for items in sections.values():
            problems += [f"{lang}: no pull request or issue (#<number>): {i}"
                         for i in items
                         if not (NUMBER_LINK_RE.search(i) and references(i))]
    for key, _ in SECTIONS:
        counts = {lang: len(h[key]) for lang, h in found.items()}
        if len(set(counts.values())) > 1:
            problems.append(f"{TITLES[key].lstrip('# ')}: the languages have a "
                            "different number of items: " +
                            ", ".join(f"{k}: {v}" for k, v in counts.items()))
            continue
        for number, items in enumerate(zip(*(h[key] for h in found.values())), 1):
            if len({tuple(references(i)) for i in items}) > 1:
                problems.append(f"{TITLES[key].lstrip('# ')}, item {number}: "
                                "the languages name different issues or "
                                "pull requests")
    return problems


def render_highlights(highlights):
    """Return the highlights as Markdown for the release page."""
    if highlights == "none":
        return ""
    if highlights is None:
        return PLACEHOLDER + "\n"
    parts = []
    for key, _ in SECTIONS:
        if highlights[key]:
            parts += [TITLES[key], ""]
            parts += [f"{n}. {item}" if key == "highlights" else f"- {item}"
                      for n, item in enumerate(highlights[key], 1)]
            parts.append("")
    return "\n".join(parts) + "\n"


# --- list of all changes -------------------------------------------------

def parse_categories(changelog):
    """Return {category: [entry, ...]} of the changelog of the pull requests,
    without the updates of openccu-base, whose changes are listed on their
    own, and with every pull request only in its first category. An entry may
    end with the time of its merge as a comment, which is removed."""
    result = {}
    seen = set()
    merged = {}
    entries = None
    for line in changelog.replace("@Copilot", "@jens-maus").splitlines():
        if line.startswith("#"):
            title = re.sub(r" Changes$", "", line.lstrip("# ").strip())
            entries = result.setdefault(title, [])
        elif line.startswith("- ") and line.strip() != "- No changes":
            match = MERGED_RE.search(line)
            line = MERGED_RE.sub("", line).rstrip()
            merged[line] = match[1] if match else ""
            if entries is None:
                entries = result.setdefault("🔄 Other", [])
            if line not in seen and not line.startswith(BASE_BUMP):
                entries.append(line)
            seen.add(line)
    return keep_newest_bumps({k: v for k, v in result.items() if v}, merged)


def keep_newest_bumps(categories, merged):
    """Return the categories with only the newest update of every package,
    in all categories, by the time of the merge ({entry: time}) or else by
    the number. "from <old>" becomes the version of the oldest one."""
    bumps = {}
    for title, entries in categories.items():
        for entry in entries:
            match = BUMP_RE.match(entry)
            if match:
                bumps.setdefault(match["package"], []).append(
                    ((merged.get(entry, ""), int(match["number"])),
                     title, entry, match["old"]))
    replaced = {}
    for found in bumps.values():
        found.sort(key=lambda bump: bump[0])
        for _, title, entry, _ in found[:-1]:
            replaced[title, entry] = None
        _, title, entry, old = found[-1]
        if old and found[0][3]:
            replaced[title, entry] = entry.replace(
                f" from {old} ", f" from {found[0][3]} ", 1)
    result = {}
    for title, entries in categories.items():
        kept = [replaced.get((title, e), e) for e in entries]
        kept = [e for e in kept if e]
        if kept:
            result[title] = kept
    return result


def finish_base_entry(entry, component):
    """Return an OpenCCU-Base entry with short link names and an author."""
    entry = LONG_LABEL_RE.sub(r"[\1]", entry)
    author = DEFAULT_AUTHORS.get(component)
    if author and not ENTRY_AUTHOR_RE.search(entry):
        if re.search(r"\]\([^)]+\)\)$", entry):
            return f"{entry[:-1]}, @{author})"
        return f"{entry} (@{author})"
    return entry


def base_components(directory, old, new):
    """Return [(component, versions, changelog URL, entries), ...] of the
    OpenCCU-Base components changed between two of its revisions."""
    obc = load_base_changes()
    if not old or not new or old == new or \
            not (Path(directory) / obc.SCRIPT).is_file():
        return []
    markdown = subprocess.run([sys.executable, obc.SCRIPT, old, new],
                              cwd=directory, check=True, capture_output=True,
                              text=True, encoding="utf-8").stdout
    return components_of(obc, markdown, new)


def components_of(obc, markdown, new):
    """Return base_components() of the output of changelog-sections.py, the
    component with the most changes first."""
    body, versions = obc.groups(markdown)
    result = []
    for component, entries in body.items():
        heading = obc.heading(component, versions,
                              f"{GITHUB}/OpenCCU/OpenCCU-Base", new)
        match = re.fullmatch(r"##### \[[^\]]+\]\(([^)]+)\)(.*)", heading)
        result.append((component, match[2], match[1],
                       [finish_base_entry(e, component) for e in entries]))
    return sorted(result, key=lambda c: -len(c[3]))


def changes(count):
    """Return "1 change" or "<count> changes"."""
    return f"{count} change{'' if count == 1 else 's'}"


def details(title, count, lines, suffix=""):
    """Return the lines of a collapsed part of the text."""
    return ["<details>",
            f"<summary><b>{title}</b>{suffix} ({changes(count)})</summary>",
            "", *lines, "", "</details>", ""]


def render_changes(categories, components, compare_url, without_entries=()):
    """Return the list of all changes. The entries of the components in
    without_entries are left out, their changelog remains linked."""
    parts = ["## 🚧 All changes in detail",
             "<sub>Click on an area to see its individual changes, or see the "
             f"[full commit log]({compare_url}).</sub>", ""]
    if components:
        lines = ["<dl><dd>", ""]
        for component, versions, url, entries in components:
            text = [f"Detailed descriptions: [changelog of {component}]({url})"]
            if component not in without_entries:
                text += ["", *entries]
            lines += details(component, len(entries), text, versions)
        parts += details(BASE_AREA, sum(len(c[3]) for c in components),
                         lines + ["</dd></dl>"])
    for title, entries in categories.items():
        parts += details(title, len(entries), entries)
    return "\n".join(parts) + "\n"


def render_notes(template, values, highlights, categories, components, limit):
    """Return the text of the release within limit bytes, if possible: the
    entries of the components with the most text are left out until it fits."""
    compare = (f"{GITHUB}/OpenCCU/OpenCCU/compare/"
               f"{values['PREVIOUS_TAG']}...{values['VERSION']}")
    sizes = sorted(components, key=lambda c: -len("\n".join(c[3])))
    without = []
    while True:
        texts = {**values, "HIGHLIGHTS": render_highlights(highlights),
                 "CHANGES": render_changes(categories, components, compare,
                                           without)}
        text = re.sub(r"\$\{(\w+)\}", lambda m: texts.get(m[1], m[0]), template)
        if len(text.encode()) <= limit or len(without) == len(sizes):
            return text
        without.append(sizes[len(without)][0])


# --- update dialog -------------------------------------------------------

def to_html(text):
    """Return the inline Markdown of a highlight as HTML, without the numbers
    of the pull requests, in ASCII as required for the EULA files."""
    text = NUMBER_GROUP_RE.sub("", text)
    text = html.escape(text)
    text = LINK_RE.sub(
        lambda m: f'<a href="{m[2]}" target="_blank">{m[1]}</a>'
        if m[2].startswith("https://") else m[1], text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    return text


def render_dialog(language, version, highlights, categories, components):
    """Return the HTML fragment of the update dialog. The dialog belongs to
    the installed version, so the fragment brings its own styles."""
    texts = DIALOG_TEXTS[language]

    def heading(text):
        return ('<p style="font-size:14px;font-weight:bold;margin:10px 0 4px">'
                f"{text}</p>")

    def items(tag, entries):
        return [f'<{tag} style="margin:0;padding-left:26px">',
                *(f'<li style="margin-bottom:4px">{e}</li>' for e in entries),
                f"</{tag}>"]

    parts = ['<div style="font-weight:normal">',
             heading(f"OpenCCU {html.escape(version)}")]
    if isinstance(highlights, dict):
        for key in DIALOG_ORDER:
            if highlights[key]:
                parts.append(heading(texts[key]))
                parts += items("ol" if key == "highlights" else "ul",
                               [to_html(i) for i in highlights[key]])
    else:
        entries = [html.escape(e[2:]) for es in categories.values() for e in es]
        if components:
            entries.insert(0, texts["base"].format(
                ", ".join(html.escape(c[0]) for c in components)))
        if entries:
            parts.append(heading(texts["changes"]))
            parts += items("ul", entries)
    parts += [f'<p>{texts["details"]} <a href="{GITHUB}/OpenCCU/OpenCCU/'
              f'releases/tag/{html.escape(version)}" target="_blank">'
              f'{texts["page"]}</a></p>', "</div>", "<hr/>"]
    return "\n".join(parts).encode("ascii", "xmlcharrefreplace").decode() + "\n"


# --- release draft -------------------------------------------------------

def refresh(text, highlights, reset_checksums=False):
    """Return an edited release text, whose highlights are entered if they
    were still missing when it was created. With reset_checksums, its
    checksums become placeholders for those of another build."""
    text = text.replace("\r\n", "\n")
    if reset_checksums:
        text = re.sub(r"(\]\([^)\s]*/([^)\s/]+)\)[^\n]*?SHA256:\s*)[^\s<]+",
                      r"\g<1>XSHA\g<2>X", text)
    if highlights is not None:
        text = text.replace(PLACEHOLDER + "\n", render_highlights(highlights))
    return text


def enter_checksums(text, manifests):
    """Return (text, number of entered checksums). A checksum belongs to the
    file whose download is linked in front of it, so an older one is replaced as well."""
    count = 0
    for manifest in manifests:
        for line in manifest.splitlines():
            fields = line.split()
            if len(fields) != 3 or not re.fullmatch(r"[0-9a-f]{64}", fields[1]):
                continue
            name = re.escape(fields[2].lstrip("*").rsplit("/", 1)[-1])
            text, found = re.subn(
                rf"(\]\([^)\s]*/{name}\)[^\n]*?SHA256:\s*)[^\s<]+",
                rf"\g<1>{fields[1]}", text)
            count += found
    return text, count


def candidates(found):
    """Return the list of the issues and pull requests with the label
    "highlight" (items of the GitHub search), as Markdown."""
    def is_fix(item):
        labels = " ".join(label["name"] for label in item["labels"])
        return bool(re.search(r"\bbug", labels) or
                    re.match(r"(\w+: )?fix\b", item["title"], re.I))

    parts = ["## ⭐ Highlight candidates", ""]
    if not found:
        return "\n".join(parts + ["No issue or pull request closed since the "
                                  "previous release has the label `highlight`.",
                                  ""])
    for title, wanted in (("New", False), ("Fixed", True)):
        lines = [f"- {i['title']} ([{i['html_url'].split('/')[4]}#{i['number']}]"
                 f"({i['html_url']}))" for i in found if is_fix(i) == wanted]
        if lines:
            parts += [f"### {title}", "", *lines, ""]
    return "\n".join(parts)


def archive(version, built, directory=HIGHLIGHTS):
    """Store the highlights a release was built with ({language: text of
    next.<language>.md}) as those of version and start with empty files.
    Nothing is changed if version is archived already (repeated build), and
    the files of all languages are kept if one was edited since the build, as
    they have to match."""
    if any((directory / f"{version}.{lang}.md").exists() for lang in LANGUAGES):
        print(f"The highlights of {version} are archived already")
        return
    built = {lang: text for lang, text in built.items()
             if parse_highlights(text) is not None}
    for lang, text in built.items():
        (directory / f"{version}.{lang}.md").write_text(
            COMMENT_RE.sub("", text).strip() + "\n", encoding="utf-8")
    changed = [f"next.{lang}.md" for lang, text in built.items()
               if (directory / f"next.{lang}.md").read_text("utf-8") != text]
    if changed:
        print(f"::warning::{', '.join(changed)} changed during the build: the "
              "files of all languages are kept, remove the highlights of the "
              "release from them")
        return
    for lang in built:
        shutil.copyfile(directory / f"template.{lang}.md",
                        directory / f"next.{lang}.md")


def show_file(revision, path):
    """Return the text of a file of this repository at a revision."""
    return subprocess.run(
        ["git", "show", f"{revision}:{path.relative_to(ROOT)}"], cwd=ROOT,
        check=True, capture_output=True, encoding="utf-8").stdout


# --- commands ------------------------------------------------------------

def parse_arguments():
    """Return the arguments of the command line."""
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", maxsplit=1)[0])
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("check")
    command.add_argument("--version", help="check those of this version")
    command.add_argument("--required", action="store_true",
                         help="fail if no highlights were written yet")

    for name in ("notes", "dialog"):
        command = commands.add_parser(name)
        command.add_argument("--version", required=True)
        command.add_argument("--changelog", required=True, type=Path,
                             help="pull requests by category (Markdown)")
        command.add_argument("--base-dir", default="openccu-base")
        command.add_argument("--base-old", default="")
        command.add_argument("--base-new", default="")
        if name == "notes":
            command.add_argument("--previous-tag", required=True)
            command.add_argument("--limit", type=int, default=120000,
                                 help="GitHub limits a text to 125000")
        else:
            command.add_argument("--output-dir", required=True, type=Path)

    command = commands.add_parser("refresh")
    command.add_argument("--version", required=True)
    command.add_argument("--reset-checksums", action="store_true",
                         help="for a text taken from the draft of a test run")
    command.add_argument("text", type=Path)

    command = commands.add_parser("checksums")
    command.add_argument("text", type=Path)
    command.add_argument("manifests", type=Path, nargs="+")

    command = commands.add_parser("candidates")
    command.add_argument("items", type=Path, help="JSON list")

    command = commands.add_parser("archive")
    command.add_argument("version")
    command.add_argument("revision", help="commit the release was built from")
    return parser.parse_args()


def run_check(args):
    """Check the highlights files, see check_highlights()."""
    try:
        found = {lang: read_highlights(lang, args.version) for lang in LANGUAGES}
        problems = check_highlights(found)
    except ValueError as error:
        problems = [str(error)]
        found = {}
    if not problems and None in found.values():
        text = ("no highlights in .github/release-highlights/next.*.md yet "
                "(\"none\" for a release without highlights)")
        if args.required:
            problems.append(text)
        else:
            print(f"::warning::{text}")
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        sys.exit(1)
    print("The highlights files are valid.")


def main():
    """Run the given command."""
    sys.stdout.reconfigure(encoding="utf-8")
    args = parse_arguments()
    if args.command == "check":
        run_check(args)
    elif args.command in ("notes", "dialog"):
        categories = parse_categories(args.changelog.read_text(encoding="utf-8"))
        components = base_components(args.base_dir, args.base_old, args.base_new)
        if args.command == "notes":
            values = {"VERSION": args.version, "PREVIOUS_TAG": args.previous_tag}
            print(render_notes(TEMPLATE.read_text(encoding="utf-8"), values,
                               read_highlights("en", args.version), categories,
                               components, args.limit), end="")
            return
        args.output_dir.mkdir(parents=True, exist_ok=True)
        for lang in LANGUAGES:
            (args.output_dir / f"changelog-summary.{lang}.html").write_text(
                render_dialog(lang, args.version,
                              read_highlights(lang, args.version), categories,
                              components), encoding="ascii")
    elif args.command == "refresh":
        print(refresh(args.text.read_text(encoding="utf-8"),
                      read_highlights("en", args.version),
                      args.reset_checksums), end="")
    elif args.command == "checksums":
        text, count = enter_checksums(
            args.text.read_text(encoding="utf-8"),
            [m.read_text(encoding="utf-8") for m in args.manifests])
        args.text.write_text(text, encoding="utf-8")
        print(f"{count} checksums entered")
        for missing in re.findall(r"XSHA\S+?X(?=<)", text):
            print(f"::warning::no checksum for {missing}")
    elif args.command == "candidates":
        print(candidates(json.loads(args.items.read_text(encoding="utf-8"))))
    elif args.command == "archive":
        archive(args.version, {
            lang: show_file(args.revision, HIGHLIGHTS / f"next.{lang}.md")
            for lang in LANGUAGES})


if __name__ == "__main__":
    main()
