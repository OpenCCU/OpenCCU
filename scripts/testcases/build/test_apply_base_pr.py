#!/usr/bin/env python3
"""Test scripts/apply-base-pr.sh against a directory tree and local files.

Usage: python3 test_apply_base_pr.py [OPENCCU_BASE_SOURCE STAGED_ROOTFS]

Without arguments the script is run against a small stand-in for the
OpenCCU-Base repository: its sources, its pull requests and the files of the
"installed system" are generated here, the script reads them through file://
URLs. With BusyBox installed the script runs under its ash and tools, as it
does on an OpenCCU system.

With the two arguments the generators of the script are also compared with
the files stage_assets.sh generated from the same OpenCCU-Base sources.
"""

import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import pty
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts/apply-base-pr.sh"
REPO = "OpenCCU/OpenCCU-Base"
SYSTEM_VERSION = "9.87.6.20260101"
BUSYBOX_TOOLS = (
    "awk cat chmod cmp cp cut date df diff dirname find grep head id mkdir "
    "mktemp mv rm rmdir sed sort stat sync tail tr").split()
BASE_SOURCE = None
STAGED_ROOTFS = None

# Stand-ins for the generators of OpenCCU-Base with the same interface: they
# run in their directory and concatenate the ISO-8859-1 files named in a list.
# Like the real ones, those of the WebUI write UTF-8, which the build (and
# the script) converts back.
CONCAT_TCL = """set fd [open %(list)s r]
set names [read $fd]
close $fd
regsub -all -line -- {\\s*#.*} $names {} names
set out [open %(output)s w]
fconfigure $out -translation lf -encoding %(encoding)s
foreach name $names {
  set fd [open $name r]
  fconfigure $fd -translation lf -encoding iso8859-1
  puts -nonewline $out [read $fd]
  close $fd
}
close $out
"""


def script_environment(directory):
    """The environment for the script, without the settings of the user."""
    # curl reads the first .curlrc it finds; the one of the user may forbid
    # the file:// URLs of the tests
    home = Path(directory) / "curl-home"
    home.mkdir(exist_ok=True)
    (home / ".curlrc").touch()
    env = dict(os.environ)
    env["CURL_HOME"] = str(home)
    return env


def git(repo, *args, binary=False):
    # a caller like a git hook names its own repository in the environment
    env = {name: value for name, value in os.environ.items()
           if not name.startswith("GIT_")}
    # the settings of the user must not change the format of the diffs
    env.update({"GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    result = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
         "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
        cwd=repo, env=env, check=True, capture_output=True)
    return result.stdout if binary else result.stdout.decode().strip()


def write(path, data, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    path.chmod(mode)


def snapshot(root):
    """Content and mode of every file below root, without the saved state."""
    result = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative == "usr/share" or relative.startswith("usr/share/"):
            continue
        if path.is_symlink():
            result[relative] = ("link", os.readlink(path))
        elif path.is_file():
            result[relative] = (hashlib.sha256(path.read_bytes()).hexdigest(),
                                path.stat().st_mode & 0o777)
        elif not any(path.iterdir()):
            result[relative] = ("dir", None)
    return result


@unittest.skipUnless(all(shutil.which(tool)
                         for tool in ("tclsh", "node", "git", "curl", "jq")),
                     "needs tclsh, node, git, curl and jq")
class ApplyBasePrTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="apply-base-pr-test-")
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        self.repo = self.tmp / "repo"
        self.web = self.tmp / "web"
        self.root = self.tmp / "root"
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.shell = ["sh"]
        self.path = os.environ["PATH"]
        busybox = shutil.which("busybox")
        if busybox:
            tools = self.tmp / "busybox"
            tools.mkdir()
            for tool in BUSYBOX_TOOLS:
                (tools / tool).symlink_to(busybox)
            self.shell = [busybox, "ash"]
            self.path = f"{tools}{os.pathsep}{self.path}"
        self.create_repository()

    # ------------------------------------------------------------------
    # fixtures

    def create_repository(self):
        repo = self.repo
        source = repo / "src/webui/www_source"
        write(source / "jsfiles.txt",
              "# files of webui.js\none.js\ntwo.js\n../www/config/extra.js\n")
        write(source / "cssfiles.txt", "a.css\n")
        write(source / "devdb.txt", "devdb.tcl\n")
        write(source / "one.js", "var one = 1;\n")
        write(source / "two.js",
              "".join(f"// line {n}\n" for n in range(1, 31))
              + "}\n\n}\n\n}\nvar two = 2;\n}\n\n}\n")
        write(source / "a.css", b"body { content: '\xfc'; }\r\n")
        write(source / "devdb.tcl", "set DEVDB 1\n")
        for name, lst in (("webui_js", "jsfiles.txt"),
                          ("style_css", "cssfiles.txt"),
                          ("devdb_tcl", "devdb.txt")):
            output = name.replace("_js", ".js").replace("_css", ".css")
            output = "DEVDB.tcl" if name == "devdb_tcl" else output
            write(source / f"create_{name}.tcl",
                  CONCAT_TCL % {"list": lst, "output": output,
                                "encoding": "utf-8"})
        tcl = repo / "src/tcl_homematic"
        write(tcl / "files.txt", "a.tcl\n")
        write(tcl / "a.tcl", b"proc a {} { return 1 } ;# \xb0\n")
        write(tcl / "pkgIndex.tcl", "package ifneeded homematic 1.0 {}\n")
        write(tcl / "create_homematic_tcl.tcl",
              CONCAT_TCL % {"list": "files.txt", "output": "homematic.tcl",
                            "encoding": "iso8859-1"})
        write(tcl / "stripcomments.tcl",
              "set fd [open [lindex $argv 0] r]\n"
              "puts -nonewline [read $fd]\nclose $fd\n")
        www = repo / "src/webui/www"
        write(www / "config/extra.js", "var extra = 1;\n")
        write(www / "config/stringtable_de.txt", "A\tB\n")
        write(www / "config/page.cgi",
              b"#!/bin/tclsh\r\nputs \"Gr\xfc\xdfe XXX-WEBUI-VERSION-XXX\"\r\n"
              b"puts \"XXX-PRODUCT-XXX\"\r\n", 0o755)
        write(www / "config/old.cgi", "#!/bin/tclsh\nputs old\n", 0o755)
        write(www / "config/moved.js", "var moved = 1;\n")
        write(www / "noeol.txt", "first\nlast")
        write(repo / "src/webui/rega/www/pages/index.htm", "<html>1</html>\n")
        write(repo / "src/devicetypes/st_values.js", "var st = 1;\n")
        write(repo / "src/rfd/main.cpp", "int main() { return 0; }\n")
        write(repo / "src/webui/CHANGELOG.md", "# Changes\n")
        write(repo / "tests/test.js", "// test\n")
        write(repo / "bin/hm_startup", "!# startup\n", 0o755)
        write(repo / "opt/HMServer/HMServer.jar", b"PK\x00\x01base\xff")
        write(repo / "etc/config_templates/log4j2.xml", "<Configuration/>\n")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "base")
        self.base = git(repo, "rev-parse", "HEAD")
        self.pulls = {}

    def pull_request(self, number, changes, base=None, compare=True,
                     target=None):
        """Create a branch with the changes and publish it as pull request.

        The branch starts at base. target is the newest commit of the branch
        the pull request is made for, if that one has changed since.
        """
        repo = self.repo
        base = base or self.base
        target = target or base
        git(repo, "checkout", "-q", "-b", f"pr{number}", base)
        changes(repo)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"pull request {number}")
        head = git(repo, "rev-parse", "HEAD")
        diff = git(repo, "diff", "-M", f"{base}...{head}", binary=True)
        write(self.web / REPO / f"pull/{number}.diff", diff)
        write(self.web / "repos" / REPO / f"pulls/{number}",
              json.dumps({"title": f"change {number}\t\u001b[31m",
                          "user": {"login": "tester"}, "state": "open",
                          "merged": False, "head": {"sha": head},
                          "base": {"sha": target}}))
        if compare:
            write(self.web / "repos" / REPO / f"compare/{target}...{head}",
                  json.dumps({"merge_base_commit": {"sha": base}}))
            self.export(base, self.web / REPO / base)
        self.export(head, self.web / REPO / head)
        git(repo, "checkout", "-q", "main")
        self.pulls[number] = head
        return head

    def export(self, commit, directory):
        directory.mkdir(parents=True, exist_ok=True)
        archive = git(self.repo, "archive", commit, binary=True)
        subprocess.run(["tar", "-x", "-C", str(directory)], input=archive,
                       check=True)
        # the image is built from a checkout, the archive has other modes
        for path in directory.rglob("*"):
            if path.is_file():
                path.chmod(0o755 if path.stat().st_mode & 0o100 else 0o644)

    def publish_base(self, commit):
        archive = git(self.repo, "archive", f"--prefix=OpenCCU-Base-{commit}/",
                      commit, binary=True)
        packed = subprocess.run(["gzip", "-c"], input=archive, check=True,
                                capture_output=True).stdout
        write(self.web / REPO / "tar.gz" / commit, packed)

    def install(self, commit, root):
        """Build the files the image holds for a commit of the repository."""
        tree = self.tmp / f"tree-{commit}-{len(list(self.tmp.iterdir()))}"
        self.export(commit, tree)
        for source, target in (("src/webui/www", "www"),
                               ("src/webui/rega/www", "www/rega"),
                               ("opt", "opt")):
            if (tree / source).is_dir():
                shutil.copytree(tree / source, root / target,
                                dirs_exist_ok=True)
        for source, target in (("bin/hm_startup", "bin/hm_startup"),
                               ("etc/config_templates/log4j2.xml",
                                "etc/config_templates/log4j2.xml"),
                               ("src/devicetypes/st_values.js",
                                "www/config/st_values.js")):
            if (tree / source).is_file():
                (root / target).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(tree / source, root / target)
                if target == "bin/hm_startup":
                    # the build installs it as executable in any case
                    (root / target).chmod(0o755)
        self.run_script("--generate", str(tree), str(root), check=True)
        for path in (root / "www").rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                changed = (data.replace(b"XXX-WEBUI-VERSION-XXX",
                                        SYSTEM_VERSION.encode())
                           .replace(b"XXX-PRODUCT-XXX", b"testproduct"))
                if changed != data:
                    path.write_bytes(changed)
        write(root / "VERSION",
              f"VERSION={SYSTEM_VERSION}\nPRODUCT=testproduct\n"
              "PLATFORM=test\n")
        (root / "var/run").mkdir(parents=True, exist_ok=True)
        shutil.rmtree(tree)

    def system(self, commit=None):
        """Set up the installed system and the sources it was built from."""
        commit = commit or self.base
        self.publish_base(commit)
        self.install(commit, self.root)
        write(self.root / "etc/openccu-base-version", f"{commit}\n")
        return snapshot(self.root)

    def expected(self, commit):
        root = self.tmp / f"expected-{len(list(self.tmp.iterdir()))}"
        self.install(commit, root)
        write(root / "etc/openccu-base-version",
              (self.root / "etc/openccu-base-version").read_text())
        result = snapshot(root)
        shutil.rmtree(root)
        return result

    def run_script(self, *args, check=False, answer=None):
        """Run the script, with answer as the reply typed at a terminal."""
        env = script_environment(self.tmp)
        env.update({
            "PATH": self.path,
            "APPLY_BASE_PR_ROOT": str(self.root),
            "APPLY_BASE_PR_GITHUB_URL": f"file://{self.web}",
            "APPLY_BASE_PR_RAW_URL": f"file://{self.web}",
            "APPLY_BASE_PR_API_URL": f"file://{self.web}",
            "APPLY_BASE_PR_CODELOAD_URL": f"file://{self.web}",
            "APPLY_BASE_PR_PLATFORM": "x86_64-linux-gnu",
        })
        options = []
        if args and args[0] not in ("--generate", "--status"):
            options = ["--workdir", str(self.work)]
        stdin = subprocess.DEVNULL
        if answer is not None:
            terminal, stdin = pty.openpty()
            os.write(terminal, f"{answer}\n".encode())
        try:
            result = subprocess.run(
                [*self.shell, str(SCRIPT), *options, *args], env=env,
                capture_output=True, text=True, errors="replace",
                stdin=stdin)
        finally:
            if answer is not None:
                os.close(terminal)
                os.close(stdin)
        if check:
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
        self.assertEqual(list(self.work.iterdir()), [],
                         "temporary files were left behind")
        return result

    # ------------------------------------------------------------------
    # changes used by several tests

    @staticmethod
    def webui_changes(repo):
        source = repo / "src/webui/www_source"
        text = (source / "two.js").read_text()
        # the second change sits between repeated lines
        (source / "two.js").write_text(
            text.replace("// line 3\n", "// line three\n")
            .replace("var two = 2;", "var two = 22;"))
        with open(source / "a.css", "ab") as css:
            css.write(b"p { content: '\xe4'; }\r\n")
        www = repo / "src/webui/www"
        page = (www / "config/page.cgi").read_bytes()
        (www / "config/page.cgi").write_bytes(
            page.replace(b"Gr\xfc\xdfe", b"Sch\xf6ne Gr\xfc\xdfe"))
        (www / "config/old.cgi").unlink()
        (www / "config/sub").mkdir()
        (www / "config/moved.js").rename(www / "config/sub/renamed.js")
        # a file of www which jsfiles.txt names as well
        (www / "config/extra.js").write_text("var extra = 2;\n")
        write(www / "config/new dir/added.cgi",
              "#!/bin/tclsh\nputs XXX-WEBUI-VERSION-XXX\n", 0o755)
        (www / "noeol.txt").write_text("first\nmiddle\nlast")
        write(www / "img/new.png", b"\x89PNG\r\n\x1a\n\x00\x00binary\xff")
        (repo / "src/webui/CHANGELOG.md").write_text("# Changes\n\n- new\n")
        (repo / "tests/test.js").write_text("// changed test\n")

    @staticmethod
    def other_changes(repo):
        (repo / "src/webui/rega/www/pages/index.htm").write_text(
            "<html>2</html>\n")
        (repo / "src/tcl_homematic/a.tcl").write_bytes(
            b"proc a {} { return 2 } ;# \xb0\n")
        (repo / "bin/hm_startup").write_text("!# startup\n!# more\n")
        (repo / "opt/HMServer/HMServer.jar").write_bytes(b"PK\x00\x02pr\xfe")

    # ------------------------------------------------------------------
    # tests

    def test_apply_status_and_revert(self):
        original = self.system()
        head = self.pull_request(1, self.webui_changes)

        result = self.run_script("--yes", "1", check=True)
        self.assertEqual(snapshot(self.root), self.expected(head))
        self.assertIn("#1  change 1[31m (tester, " + head[:10], result.stdout)
        self.assertNotIn("\u001b", result.stdout)
        self.assertIn("add     /www/config/new dir/added.cgi", result.stdout)
        self.assertIn("delete  /www/config/old.cgi", result.stdout)
        self.assertIn("change  /www/webui/webui.js", result.stdout)
        self.assertIn("change  /www/config/extra.js", result.stdout)
        self.assertNotIn("CHANGELOG", result.stdout)
        webui = (self.root / "www/webui/webui.js").read_text()
        self.assertIn("// line three\n", webui)
        self.assertIn("var two = 22;\n", webui)
        self.assertIn("var extra = 2;\n", webui)
        self.assertEqual((self.root / "www/webui/style.css").read_bytes(),
                         b"body { content: '\xfc'; }\r\n"
                         b"p { content: '\xe4'; }\r\n")
        self.assertEqual(
            (self.root / "www/config/sub/renamed.js").read_text(),
            "var moved = 1;\n")
        self.assertFalse((self.root / "www/config/moved.js").exists())
        self.assertEqual((self.root / "www/img/new.png").read_bytes(),
                         b"\x89PNG\r\n\x1a\n\x00\x00binary\xff")
        added = self.root / "www/config/new dir/added.cgi"
        self.assertEqual(added.stat().st_mode & 0o777, 0o755)
        self.assertIn(SYSTEM_VERSION, added.read_text())
        self.assertEqual((self.root / "www/config/page.cgi").read_bytes(),
                         b"#!/bin/tclsh\r\nputs \"Sch\xf6ne Gr\xfc\xdfe "
                         + SYSTEM_VERSION.encode() + b"\"\r\n"
                         b"puts \"testproduct\"\r\n")
        self.assertEqual((self.root / "www/noeol.txt").read_bytes(),
                         b"first\nmiddle\nlast")

        status = self.run_script("--status", check=True)
        self.assertIn("#1  change 1", status.stdout)
        self.assertIn("delete  /www/config/old.cgi", status.stdout)

        self.run_script("--revert", check=True)
        self.assertEqual(snapshot(self.root), original)
        self.assertFalse((self.root / "usr/share/apply-base-pr").exists())
        self.assertFalse((self.root / "www/config/new dir").exists())
        self.assertIn("No pull requests",
                      self.run_script("--status", check=True).stdout)

    def test_dry_run_changes_nothing(self):
        original = self.system()
        self.pull_request(1, self.webui_changes)
        result = self.run_script("--dry-run", "--diff", "1", check=True)
        self.assertIn("change  /www/webui/webui.js", result.stdout)
        self.assertIn("+var two = 22;", result.stdout)
        self.assertIn("Dry run", result.stdout)
        self.assertEqual(snapshot(self.root), original)
        self.assertFalse((self.root / "usr/share/apply-base-pr").exists())

    def test_confirmation_is_required(self):
        original = self.system()
        self.pull_request(1, self.webui_changes)
        result = self.run_script("1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--yes", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    def test_next_run_replaces_the_pull_requests(self):
        original = self.system()
        first = self.pull_request(1, self.webui_changes)
        second = self.pull_request(2, self.other_changes)

        self.run_script("-y", "1", check=True)
        result = self.run_script("-y", f"https://github.com/{REPO}/pull/2",
                                 check=True)
        self.assertIn("earlier run", result.stdout)
        self.assertEqual(snapshot(self.root), self.expected(second))
        self.assertEqual(
            (self.root / "opt/HMServer/HMServer.jar").read_bytes(),
            b"PK\x00\x02pr\xfe")

        self.run_script("-y", "#1", "2", check=True)
        git(self.repo, "checkout", "-q", "-b", "both", first)
        git(self.repo, "merge", "-q", "-m", "both", second)
        both = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(snapshot(self.root), self.expected(both))

        self.run_script("--revert", check=True)
        self.assertEqual(snapshot(self.root), original)

    def test_pull_request_based_on_older_sources(self):
        head = self.pull_request(1, self.webui_changes)
        # the system is newer: lines were added above the changed ones
        source = self.repo / "src/webui/www_source"
        (source / "two.js").write_text(
            "// new first line\n// another one\n"
            + (source / "two.js").read_text())
        (self.repo / "src/webui/CHANGELOG.md").write_text("# Changes\n\n- x\n")
        git(self.repo, "commit", "-q", "-a", "-m", "newer base")
        newer = git(self.repo, "rev-parse", "HEAD")
        self.system(newer)

        self.run_script("-y", "1", check=True)
        git(self.repo, "checkout", "-q", "-b", "merged", newer)
        git(self.repo, "merge", "-q", "-m", "merged", "-X", "ours", head)
        merged = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(snapshot(self.root), self.expected(merged))

    def test_conflicting_pull_request_is_rejected(self):
        self.pull_request(1, self.webui_changes)
        source = self.repo / "src/webui/www_source"
        (source / "two.js").write_text(
            (source / "two.js").read_text().replace("var two = 2;",
                                                    "var two = 3;"))
        git(self.repo, "commit", "-q", "-a", "-m", "conflicting base")
        original = self.system(git(self.repo, "rev-parse", "HEAD"))

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("src/webui/www_source/two.js: hunk 2 of 2",
                      result.stderr)
        self.assertIn("needs a rebase", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    BLOCK = ("// block\nif (enabled) {\n  var x = 1;\n  var y = 2;\n"
             "  return x + y;\n}\n// end\n")

    def repeated_blocks(self):
        """Commit a file with two equal blocks, return the commit."""
        path = self.repo / "src/webui/www/config/blocks.js"
        write(path, self.BLOCK
              + "".join(f"// between {n}\n" for n in range(1, 21))
              + self.BLOCK)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "blocks")
        return path, git(self.repo, "rev-parse", "HEAD")

    @staticmethod
    def first_block_changes(repo):
        path = repo / "src/webui/www/config/blocks.js"
        path.write_text(path.read_text().replace("var y = 2;", "var y = 3;", 1))

    def test_change_is_not_moved_to_equal_lines(self):
        path, base = self.repeated_blocks()
        self.pull_request(1, self.first_block_changes, base)
        # the system changed the first block, the second one still has the
        # lines the pull request expects
        path.write_text(path.read_text().replace("var x = 1;", "var x = 10;", 1))
        git(self.repo, "commit", "-q", "-a", "-m", "changed first block")
        original = self.system(git(self.repo, "rev-parse", "HEAD"))

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("src/webui/www/config/blocks.js: hunk 1 of 1",
                      result.stderr)
        self.assertIn("needs a rebase", result.stderr)
        self.assertNotIn("could not compare", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    def test_change_follows_its_lines(self):
        path, base = self.repeated_blocks()
        # the system has a new first block with the same lines, the block
        # the pull request changes moved down
        path.write_text("// new\n" + self.BLOCK + "// old\n" + path.read_text())
        git(self.repo, "commit", "-q", "-a", "-m", "new first block")
        newer = git(self.repo, "rev-parse", "HEAD")
        # the branch of the pull request has that change as well, the pull
        # request was made before it
        self.pull_request(1, self.first_block_changes, base, target=newer)
        self.system(newer)

        result = self.run_script("-y", "1", check=True)
        self.assertNotIn("could not compare", result.stderr)
        self.assertEqual(
            (self.root / "www/config/blocks.js").read_text(),
            "// new\n" + self.BLOCK + "// old\n"
            + self.BLOCK.replace("var y = 2;", "var y = 3;")
            + "".join(f"// between {n}\n" for n in range(1, 21))
            + self.BLOCK)

    def test_original_file_is_not_available(self):
        head = self.pull_request(1, self.webui_changes, compare=False)
        source = self.repo / "src/webui/www_source"
        (source / "two.js").write_text(
            "// new first line\n" + (source / "two.js").read_text())
        git(self.repo, "commit", "-q", "-a", "-m", "newer base")
        newer = git(self.repo, "rev-parse", "HEAD")
        self.system(newer)

        result = self.run_script("-y", "1", check=True)
        self.assertIn("could not compare", result.stderr)
        self.assertIn("    src/webui/www_source/two.js\n", result.stderr)
        self.assertNotIn("a.css", result.stderr)
        git(self.repo, "checkout", "-q", "-b", "merged", newer)
        git(self.repo, "merge", "-q", "-m", "merged", head)
        merged = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(snapshot(self.root), self.expected(merged))

    def test_deleted_file_with_other_content_is_kept(self):
        self.pull_request(1, self.webui_changes)
        # the pull request deletes this file, the system has more lines
        with open(self.repo / "src/webui/www/config/old.cgi", "a") as cgi:
            cgi.write("puts newer\n")
        git(self.repo, "commit", "-q", "-a", "-m", "newer base")
        original = self.system(git(self.repo, "rev-parse", "HEAD"))

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("deletes a file which has other content", result.stderr)
        self.assertIn("src/webui/www/config/old.cgi", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    def code_changes(self, marker):
        """Changes with code the generators run, which creates marker."""
        def changes(repo):
            source = repo / "src/webui/www_source"
            with open(source / "create_webui_js.tcl", "a") as script:
                script.write(f"close [open {{{marker}}} w]\n")
            (source / "one.js").write_text("var one = 11;\n")
            (repo / "src/webui/rega/www/pages/index.htm").write_text(
                "<html>2</html>\n")
        return changes

    def test_code_of_a_pull_request_is_not_run_for_a_preview(self):
        original = self.system()
        marker = self.tmp / "marker"
        self.pull_request(1, self.code_changes(marker))

        def tcl_list(repo):
            with open(repo / "src/tcl_homematic/files.txt", "a") as names:
                names.write("pkgIndex.tcl\n")
        self.pull_request(2, tcl_list)

        result = self.run_script("--dry-run", "--diff", "1", "2", check=True)
        self.assertFalse(marker.exists())
        self.assertIn("change  /www/rega/pages/index.htm", result.stdout)
        self.assertNotIn("change  /www/webui/webui.js", result.stdout)
        self.assertIn("change code which creates files", result.stdout)
        for name in ("    src/webui/www_source/create_webui_js.tcl\n",
                     "    src/tcl_homematic/files.txt\n",
                     "    /www/webui/webui.js\n",
                     "    /usr/lib/tcl8.6/homematic/homematic.tcl\n"):
            self.assertIn(name, result.stdout)
        self.assertNotIn("one.js", result.stdout)
        self.assertEqual(snapshot(self.root), original)

        # the same without a terminal to confirm at, and with the answer no
        for answer in (None, "n"):
            result = self.run_script("1", answer=answer)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(marker.exists())
            self.assertEqual(snapshot(self.root), original)

    def test_code_of_a_pull_request_runs_after_the_confirmation(self):
        original = self.system()
        marker = self.tmp / "marker"
        head = self.pull_request(1, self.code_changes(marker))

        result = self.run_script("1", answer="y", check=True)
        self.assertTrue(marker.exists())
        self.assertIn("runs right after the confirmation", result.stdout)
        # listed once the code has run
        before, after = result.stdout.split("Apply the changes", 1)
        self.assertNotIn("change  /www/webui/webui.js", before)
        self.assertIn("change  /www/webui/webui.js", after)
        self.assertEqual(snapshot(self.root), self.expected(head))
        self.assertIn("var one = 11;",
                      (self.root / "www/webui/webui.js").read_text())

        self.run_script("--revert", check=True)
        self.assertEqual(snapshot(self.root), original)
        marker.unlink()

        result = self.run_script("--yes", "1", check=True)
        self.assertTrue(marker.exists())
        self.assertIn("It is run now, as requested (--yes)", result.stdout)
        self.assertIn("    src/webui/www_source/create_webui_js.tcl\n",
                      result.stdout)
        self.assertEqual(snapshot(self.root), self.expected(head))

    def test_download_which_is_not_the_file_of_the_pull_request(self):
        original = self.system()
        head = self.pull_request(1, self.other_changes)
        # as if the pull request was changed after its diff was read
        write(self.web / REPO / head / "opt/HMServer/HMServer.jar",
              b"PK\x00\x03newer\xfd")

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("opt/HMServer/HMServer.jar is not the file of pull "
                      "request #1", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    def test_rename_to_a_name_which_is_taken(self):
        original = self.system()

        def add(repo):
            write(repo / "src/webui/www/config/taken.js", "var taken = 1;\n")

        def rename(repo):
            www = repo / "src/webui/www/config"
            (www / "moved.js").rename(www / "taken.js")
        self.pull_request(1, add)
        self.pull_request(2, rename)

        result = self.run_script("-y", "1", "2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pull request #2 moves or copies a file to a name which "
                      "is taken: src/webui/www/config/taken.js", result.stderr)
        self.assertEqual(snapshot(self.root), original)
        self.run_script("-y", "2", check=True)
        self.assertEqual((self.root / "www/config/taken.js").read_text(),
                         "var moved = 1;\n")

    def test_programs_keep_the_mode_of_the_build(self):
        original = self.system()

        def changes(repo):
            (repo / "bin/hm_startup").chmod(0o644)
        self.pull_request(1, changes)

        result = self.run_script("-y", "1", check=True)
        self.assertIn("change no files", result.stdout)
        self.assertEqual(snapshot(self.root), original)

    def test_name_with_a_space_in_a_list(self):
        write(self.repo / "src/webui/www/config/with space.js",
              "var space = 1;\n")
        write(self.repo / "src/webui/www/config/other.js", "var other = 1;\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "name with a space")
        base = git(self.repo, "rev-parse", "HEAD")
        self.system(base)

        def changes(repo):
            with open(repo / "src/webui/www_source/jsfiles.txt", "a") as names:
                names.write("{../www/config/with space.js}\n")
                # another way to name a file next to the directory
                names.write("./../www/config/other.js\n")
        head = self.pull_request(1, changes, base)

        self.run_script("-y", "1", check=True)
        self.assertEqual(snapshot(self.root), self.expected(head))
        webui = (self.root / "www/webui/webui.js").read_text()
        self.assertIn("var space = 1;", webui)
        self.assertIn("var other = 1;", webui)

    def test_special_file_is_not_replaced(self):
        self.system()
        self.pull_request(1, self.webui_changes)
        special = self.root / "www/config/old.cgi"
        special.unlink()
        os.mkfifo(special)
        page = (self.root / "www/config/page.cgi").read_bytes()

        result = self.run_script("--force", "-y", "1")
        special_is_there = special.is_fifo()
        special.unlink()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("neither a file nor a link on this system: "
                      "/www/config/old.cgi", result.stderr)
        self.assertIn("cannot be forced", result.stderr)
        self.assertTrue(special_is_there)
        self.assertEqual((self.root / "www/config/page.cgi").read_bytes(),
                         page)
        self.assertFalse((self.root / "usr/share/apply-base-pr").exists())

    def test_system_changed_during_the_confirmation(self):
        changed = self.system()
        self.pull_request(1, self.webui_changes)
        page = self.root / "www/config/page.cgi"
        terminal, stdin = pty.openpty()
        env = script_environment(self.tmp)
        env.update({
            "PATH": self.path,
            "APPLY_BASE_PR_ROOT": str(self.root),
            "APPLY_BASE_PR_GITHUB_URL": f"file://{self.web}",
            "APPLY_BASE_PR_RAW_URL": f"file://{self.web}",
            "APPLY_BASE_PR_API_URL": f"file://{self.web}",
            "APPLY_BASE_PR_CODELOAD_URL": f"file://{self.web}",
            "APPLY_BASE_PR_PLATFORM": "x86_64-linux-gnu",
        })
        process = subprocess.Popen(
            [*self.shell, str(SCRIPT), "--workdir", str(self.work), "1"],
            env=env, stdin=stdin, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        try:
            shown = b""
            while b"Apply the changes" not in shown:
                data = os.read(process.stdout.fileno(), 4096)
                self.assertTrue(data, "the script ended without a question")
                shown += data
            # an addon changes a file while the script waits
            page.write_bytes(page.read_bytes() + b"puts addon\r\n")
            changed["www/config/page.cgi"] = (
                hashlib.sha256(page.read_bytes()).hexdigest(), 0o755)
            os.write(terminal, b"y\n")
            _, errors = process.communicate(timeout=120)
        finally:
            process.kill()
            process.wait()
            os.close(terminal)
            os.close(stdin)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("differs from the original of the OpenCCU-Base "
                      "sources: /www/config/page.cgi", errors.decode())
        self.assertEqual(snapshot(self.root), changed)
        self.assertFalse((self.root / "usr/share/apply-base-pr").exists())

    def test_changes_which_cannot_be_applied(self):
        def changes(repo):
            self.other_changes(repo)
            (repo / "src/rfd/main.cpp").write_text("int main() {}\n")
            write(repo / "src/devicetypes/rftypes/new.xml", "<device/>\n")
            write(repo / "src/hs485d/CMakeLists.txt", "project(x)\n")

        original = self.system()
        self.pull_request(1, changes)
        self.pull_request(2, self.other_changes)

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("src/rfd/main.cpp (compiled component rfd)",
                      result.stdout)
        self.assertIn("src/devicetypes/rftypes/new.xml (device description)",
                      result.stdout)
        self.assertIn("src/hs485d/CMakeLists.txt (build system)",
                      result.stdout)
        self.assertIn("--partial", result.stderr)
        self.assertEqual(snapshot(self.root), original)

        self.run_script("-y", "--partial", "1", check=True)
        self.assertEqual(snapshot(self.root), self.expected(self.pulls[2]))

    def test_changed_system_file_is_kept(self):
        self.system()
        head = self.pull_request(1, self.webui_changes)
        page = self.root / "www/config/page.cgi"
        page.write_bytes(page.read_bytes() + b"# changed by an addon\r\n")
        changed = snapshot(self.root)

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("differs from the original", result.stderr)
        self.assertIn("/www/config/page.cgi", result.stderr)
        self.assertEqual(snapshot(self.root), changed)

        self.run_script("-y", "--force", "1", check=True)
        self.assertEqual(snapshot(self.root), self.expected(head))
        self.run_script("--revert", check=True)
        self.assertEqual(snapshot(self.root), changed)

    def test_failed_installation_is_rolled_back(self):
        self.system()
        self.pull_request(1, self.webui_changes)
        # a file in place of the directory of a file to add makes the
        # installation fail after the first files were replaced
        (self.root / "www/img").write_text("x")
        original = snapshot(self.root)

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restoring the originals", result.stderr)
        self.assertEqual(snapshot(self.root), original)
        self.assertFalse((self.root / "usr/share/apply-base-pr").exists())

    def test_binary_file_which_differs_is_rejected(self):
        self.pull_request(1, self.other_changes)
        # the sources of the system hold another file than the pull request
        # replaces
        (self.repo / "opt/HMServer/HMServer.jar").write_bytes(b"PK\x00\x03new")
        git(self.repo, "commit", "-q", "-a", "-m", "newer base")
        original = self.system(git(self.repo, "rev-parse", "HEAD"))

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("binary file which differs", result.stderr)
        self.assertIn("opt/HMServer/HMServer.jar", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    def test_added_file_with_another_mode_is_not_skipped(self):
        def changes(repo):
            write(repo / "src/webui/www/config/tool.cgi",
                  "#!/bin/tclsh\nputs tool\n", 0o755)

        self.system()
        head = self.pull_request(1, changes)
        write(self.root / "www/config/tool.cgi", "#!/bin/tclsh\nputs tool\n")
        changed = snapshot(self.root)

        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exists although", result.stderr)
        self.assertEqual(snapshot(self.root), changed)

        self.run_script("-y", "--force", "1", check=True)
        self.assertEqual(snapshot(self.root), self.expected(head))
        self.run_script("--revert", check=True)
        self.assertEqual(snapshot(self.root), changed)

    def test_pull_request_without_files_replaces_the_earlier_run(self):
        def changes(repo):
            (repo / "src/webui/CHANGELOG.md").write_text("# Changes\n\n- x\n")

        original = self.system()
        self.pull_request(1, self.webui_changes)
        self.pull_request(2, changes)
        self.run_script("-y", "1", check=True)

        result = self.run_script("-n", "2", check=True)
        self.assertIn("earlier run", result.stdout)
        self.assertNotEqual(snapshot(self.root), original)

        result = self.run_script("-y", "2", check=True)
        self.assertIn("original files again", result.stdout)
        self.assertEqual(snapshot(self.root), original)
        self.assertIn("No pull requests",
                      self.run_script("--status", check=True).stdout)

    def test_only_one_run_at_a_time(self):
        self.system()
        head = self.pull_request(1, self.webui_changes)
        lock = self.root / "var/run/apply-base-pr.lock"

        # held by a running process
        write(lock / "pid", f"{os.getpid()}\n")
        locked = snapshot(self.root)
        for args in (("-y", "1"), ("--revert",)):
            result = self.run_script(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(str(lock), result.stderr)
            self.assertEqual(snapshot(self.root), locked)
        self.run_script("-n", "1", check=True)

        # left behind by a process which does not exist any more
        finished = subprocess.Popen(["true"])
        finished.wait()
        (lock / "pid").write_text(f"{finished.pid}\n")
        self.run_script("-y", "1", check=True)
        self.assertEqual(snapshot(self.root), self.expected(head))
        self.assertFalse(lock.exists())

        # another run is taking the lock at this moment
        guard = lock.with_name(lock.name + ".guard")
        guard.mkdir()
        applied = snapshot(self.root)
        result = self.run_script("--revert")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(str(guard), result.stderr)
        self.assertEqual(snapshot(self.root), applied)
        guard.rmdir()
        self.run_script("--revert", check=True)
        self.assertFalse(guard.exists())

    def test_template_of_hmserver(self):
        def changes(repo):
            (repo / "etc/config_templates/log4j2.xml").write_text(
                "<Configuration status=\"warn\"/>\n")

        original = self.system()
        head = self.pull_request(1, changes)
        result = self.run_script("-y", "1", check=True)
        self.assertIn("HMServer has to be restarted", result.stdout)
        self.assertEqual(snapshot(self.root), self.expected(head))
        result = self.run_script("--revert", check=True)
        self.assertIn("HMServer has to be restarted", result.stdout)
        self.assertEqual(snapshot(self.root), original)

    def test_failed_installation_after_an_earlier_run(self):
        def changes(repo):
            (repo / "etc/config_templates/log4j2.xml").write_text(
                "<Configuration status=\"warn\"/>\n")

        self.system()
        self.pull_request(1, self.webui_changes)
        self.pull_request(2, changes)
        (self.root / "www/img").write_text("x")
        original = snapshot(self.root)
        self.run_script("-y", "2", check=True)

        # the earlier run is reverted, its service has to follow
        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HMServer has to be restarted", result.stdout)
        self.assertIn("were not applied", result.stderr)
        self.assertEqual(snapshot(self.root), original)

    def test_directory_in_place_of_a_file_to_restore(self):
        original = self.system()
        self.pull_request(1, self.webui_changes)
        self.pull_request(2, self.other_changes)
        self.run_script("-y", "1", "2", check=True)
        (self.root / "www/config/old.cgi").mkdir()
        saved = self.root / "usr/share/apply-base-pr/backup/www/config/old.cgi"

        result = self.run_script("--revert")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("a directory is in the place", result.stderr)
        self.assertTrue(saved.is_file())
        # the other files are restored, their services have to use them
        self.assertIn("ReGaHss has to be restarted", result.stdout)
        self.assertIn("HMServer has to be restarted", result.stdout)
        self.assertEqual(list((self.root / "www/config/old.cgi").iterdir()),
                         [])

        (self.root / "www/config/old.cgi").rmdir()
        self.run_script("--revert", check=True)
        self.assertEqual(snapshot(self.root), original)

    def test_sources_of_the_system(self):
        self.system()
        head = self.pull_request(1, self.other_changes)
        expected = self.expected(head)
        del expected["etc/openccu-base-version"]
        (self.root / "etc/openccu-base-version").unlink()
        mk = "buildroot-external/package/openccu-base/openccu-base.mk"

        def published(*snapshots):
            """The commits of OpenCCU which published these snapshots."""
            write(self.web / "repos/OpenCCU/OpenCCU/commits", json.dumps(
                [{"sha": "0" * 40, "commit": {"message": message}}
                 for message in (
                     "snapshot bump [9.87.6.20260102-fffffff]",
                     *(f"snapshot bump [{name}]\n\nmore text"
                       for name in snapshots),
                     "snapshot bump [9.87.6.202601010-eeeeeee]",
                     "release bump [9.87.6.20251201]")]))

        def sources(revision, commit):
            write(self.web / "OpenCCU/OpenCCU" / revision / mk,
                  "OPENCCU_BASE_COMPAT_VERSION = 9.87.6\n"
                  f"OPENCCU_BASE_VERSION = {commit}\n")

        # without any information about the sources
        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--base", result.stderr)
        self.assertNotIn("curl", result.stderr)
        published()
        for revision in ("fffffff", "eeeeeee"):
            sources(revision, "f" * 40)
        result = self.run_script("-y", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("neither a release nor one of the last snapshots",
                      result.stderr)

        # The version of a snapshot names the day of its build. The commit
        # which publishes the snapshot names the commit it was built from.
        published(f"{SYSTEM_VERSION}-abc1234")
        sources("abc1234", self.base)
        self.run_script("-y", "1", check=True)
        self.assertEqual(snapshot(self.root), expected)
        self.run_script("--revert", check=True)

        # two snapshots of a day
        published(f"{SYSTEM_VERSION}-abc1234", f"{SYSTEM_VERSION}-def5678")
        result = self.run_script("-n", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"snapshot {SYSTEM_VERSION}-def5678", result.stderr)
        sources("def5678", self.base)
        result = self.run_script("-n", "1", check=True)
        self.assertIn("change  /www/rega/pages/index.htm", result.stdout)
        sources("def5678", "d" * 40)
        result = self.run_script("-n", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("built more than once", result.stderr)
        self.assertIn(self.base, result.stderr)
        self.assertIn("d" * 40, result.stderr)

        # a release is tagged with its version
        published()
        sources(SYSTEM_VERSION, self.base)
        result = self.run_script("-n", "1", check=True)
        self.assertIn("change  /www/rega/pages/index.htm", result.stdout)
        (self.web / "repos/OpenCCU/OpenCCU/commits").unlink()
        result = self.run_script("-n", "1", check=True)
        self.assertIn("change  /www/rega/pages/index.htm", result.stdout)

        # named on the command line
        version = self.root / "VERSION"
        version.write_text("VERSION=1.2.3\nPRODUCT=testproduct\n")
        result = self.run_script("-n", "--base", self.base, "1", check=True)
        self.assertIn("change  /www/rega/pages/index.htm", result.stdout)

    def test_keeps_the_downloaded_sources_on_request(self):
        self.system()
        self.pull_request(1, self.other_changes)
        cache = self.work / "apply-base-pr-cache"

        def run(*args):
            return subprocess.run(
                self.keeping_command(*args), env=self.keeping_environment(),
                capture_output=True, text=True, stdin=subprocess.DEVNULL)

        result = run("-n", "-k", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([path.name for path in cache.iterdir()],
                         [f"{self.base}.tar.gz"])
        # the next run does not download the sources again
        (self.web / REPO / "tar.gz" / self.base).unlink()
        result = run("-n", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Using the downloaded", result.stdout)
        shutil.rmtree(cache)

    def test_prunes_the_kept_sources_of_other_versions(self):
        self.system()
        self.pull_request(1, self.other_changes)
        cache = self.work / "apply-base-pr-cache"

        def run(*args):
            return subprocess.run(
                self.keeping_command(*args), env=self.keeping_environment(),
                capture_output=True, text=True, stdin=subprocess.DEVNULL)

        result = run("-n", "-k", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stale = cache / f"{'0' * 40}.tar.gz"
        stale.write_bytes(b"sources of another version")
        # a download of another run, which is not complete yet
        partial = cache / f"{self.base}.tar.gz.abc123"
        partial.write_bytes(b"part")
        # a file which the script does not keep
        foreign = cache / "backup.tar.gz"
        foreign.write_bytes(b"not kept by the script")

        # a dry run only names them
        result = run("-n", "--prune-cache", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Would remove the kept OpenCCU-Base sources {'0' * 40}",
                      result.stdout)
        self.assertTrue(stale.exists())

        result = run("-y", "--prune-cache", "1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Removed the kept OpenCCU-Base sources {'0' * 40}",
                      result.stdout)
        self.assertIn("Using the downloaded", result.stdout)
        self.assertEqual(sorted(path.name for path in cache.iterdir()),
                         sorted([f"{self.base}.tar.gz", partial.name,
                                 foreign.name]))
        shutil.rmtree(cache)

    def test_prunes_no_sources_behind_a_symbolic_link(self):
        self.system()
        self.pull_request(1, self.other_changes)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        archive = elsewhere / f"{'0' * 40}.tar.gz"
        archive.write_bytes(b"not kept by the script")
        cache = self.work / "apply-base-pr-cache"
        cache.symlink_to(elsewhere)

        result = subprocess.run(
            self.keeping_command("-y", "--prune-cache", "1"),
            env=self.keeping_environment(), capture_output=True, text=True,
            stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("is a symbolic link, the kept sources are not removed",
                      result.stdout + result.stderr)
        self.assertTrue(archive.exists())
        cache.unlink()

    def test_stopped_download_is_not_left_with_the_kept_sources(self):
        self.system()
        self.pull_request(1, self.other_changes)
        cache = self.work / "apply-base-pr-cache"
        # a download which does not come to an end
        archive = self.web / REPO / "tar.gz" / self.base
        archive.unlink()
        os.mkfifo(archive)

        process = subprocess.Popen(
            self.keeping_command("-n", "-k", "1"),
            env=self.keeping_environment(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        writer = None
        try:
            # The download waits until the archive is opened for writing,
            # which is possible as soon as the download reads it. Not
            # earlier: the script ignores signals while it creates the file.
            deadline = time.monotonic() + 60
            while writer is None:
                self.assertIsNone(process.poll(), "the script ended")
                self.assertLess(time.monotonic(), deadline,
                                "the download did not start")
                try:
                    writer = os.open(archive, os.O_WRONLY | os.O_NONBLOCK)
                except OSError as error:
                    if error.errno != errno.ENXIO:
                        raise
                    time.sleep(0.05)
            self.assertEqual(len(list(cache.iterdir())), 1)
            # like Ctrl-C: the script and the download it waits for
            os.killpg(process.pid, signal.SIGTERM)
            self.assertEqual(process.wait(timeout=60), 143)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            if writer is not None:
                os.close(writer)
        self.assertEqual(list(cache.iterdir()), [])
        shutil.rmtree(cache)
        self.assertEqual(list(self.work.iterdir()), [],
                         "temporary files were left behind")

    def keeping_command(self, *args):
        # not run_script: the kept sources stay in the working directory
        return [*self.shell, str(SCRIPT), "--workdir", str(self.work), *args]

    def keeping_environment(self):
        env = script_environment(self.tmp)
        env.update({"PATH": self.path, "APPLY_BASE_PR_ROOT": str(self.root)})
        env.update({f"APPLY_BASE_PR_{name}_URL": f"file://{self.web}"
                    for name in ("GITHUB", "RAW", "API", "CODELOAD")})
        return env


@unittest.skipUnless(shutil.which("tclsh") and shutil.which("node"),
                     "needs tclsh and node")
class GeneratorTest(unittest.TestCase):
    """The generators of the script against those of the image build."""

    def test_generated_files_equal_the_staged_assets(self):
        if BASE_SOURCE is None:
            self.skipTest("needs the OpenCCU-Base sources and their staged "
                          "assets as arguments")
        with tempfile.TemporaryDirectory(prefix="apply-base-pr-gen-") as tmp:
            # the generators write into the source tree: use a copy
            source = Path(tmp) / "source"
            for name in ("src/webui", "src/devicetypes", "src/tcl_homematic"):
                shutil.copytree(BASE_SOURCE / name, source / name,
                                symlinks=True)
            # the build leaves this generated file behind, the script does not
            (source / "src/webui/www_source/resource.js").unlink(
                missing_ok=True)
            before = snapshot(source)
            out = Path(tmp) / "out"
            shell = ([shutil.which("busybox"), "ash"]
                     if shutil.which("busybox") else ["sh"])
            result = subprocess.run(
                [*shell, str(SCRIPT), "--generate", str(source), str(out)],
                capture_output=True, text=True, env=script_environment(tmp))
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            self.assertEqual(snapshot(source), before,
                             "the generators left files in the sources")
            for generated, staged in (
                    ("www/webui/webui.js", "www/webui/webui.js"),
                    ("www/webui/style.css", "www/webui/style.css"),
                    ("www/config/devdescr/DEVDB.tcl",
                     "www/config/devdescr/DEVDB.tcl"),
                    ("usr/lib/tcl8.6/homematic/homematic.tcl",
                     "usr/lib/tcl8.2/homematic/homematic.tcl"),
                    ("usr/lib/tcl8.6/homematic/pkgIndex.tcl",
                     "usr/lib/tcl8.2/homematic/pkgIndex.tcl")):
                with self.subTest(file=generated):
                    self.assertEqual(
                        (out / generated).read_bytes(),
                        (STAGED_ROOTFS / staged).read_bytes())
                    # group and other bits depend on how the sources were
                    # unpacked
                    self.assertEqual(
                        (out / generated).stat().st_mode & 0o700,
                        (STAGED_ROOTFS / staged).stat().st_mode & 0o700)
            # the script installs every other file of these directories
            # unchanged from the sources, as the build does
            for directory, staged in (("src/webui/www", "www"),
                                      ("src/webui/rega/www", "www/rega")):
                for path in sorted((BASE_SOURCE / directory).rglob("*")):
                    if path.is_file():
                        name = path.relative_to(BASE_SOURCE / directory)
                        self.assertEqual(
                            path.read_bytes(),
                            (STAGED_ROOTFS / staged / name).read_bytes(),
                            f"{directory}/{name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?")
    parser.add_argument("rootfs", type=Path, nargs="?")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    if args.source and not args.rootfs:
        parser.error("the staged rootfs is missing")
    if args.source:
        # the comparison must not be skipped without anyone noticing
        missing = [tool for tool in ("tclsh", "node") if not shutil.which(tool)]
        if missing:
            parser.error("the comparison of the generated files needs "
                         + " and ".join(missing))
        BASE_SOURCE = args.source.resolve()
        STAGED_ROOTFS = args.rootfs.resolve()
    unittest.main(argv=[__file__], verbosity=2)
