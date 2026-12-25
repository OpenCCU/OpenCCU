#!/usr/bin/env python3
"""Check the versions checkAddonUpdates.sh takes from the update URLs.

The script asks the update script of every addon for the version it offers
and writes the answers to /tmp/addon_updates.json, which the start page of
the WebUI compares with the installed versions. An answer that is no
version, like the 404 page of the web server for a missing update script,
must not end up there: the start page showed its HTML as new version.

The real script is run under BusyBox ash with the real curl against a
local web server.
"""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import threading
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "buildroot-external/overlay/base-openccu/bin/checkAddonUpdates.sh"
# the target shell is BusyBox ash
SHELL = ["busybox", "sh"] if shutil.which("busybox") else ["sh"]
CURL = shutil.which("curl")

# error page of lighttpd
NOT_FOUND = textwrap.dedent("""\
    <!DOCTYPE html>
    <html lang="en">
     <head>
      <meta charset="utf-8" />
      <title>404 Not Found</title>
     </head>
     <body>
      <h1>404 Not Found</h1>
     </body>
    </html>
    """)


class Handler(BaseHTTPRequestHandler):
    """Answers /addons/<name>/update-check.cgi with server.answers[<name>].

    An answer is (status, body) or (status, body, announced length of the
    body): with a length beyond the body the answer ends too early.
    """

    def do_GET(self):  # pylint: disable=invalid-name
        parts = self.path.split("/")
        name = parts[2] if len(parts) > 2 else ""
        status, body, *length = self.server.answers.get(name, (404, NOT_FOUND))
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(length[0] if length else len(data)))
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        pass


@unittest.skipUnless(CURL, "curl is needed")
class CheckAddonUpdatesTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="checkaddonupdates-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "rc.d").mkdir()
        (self.dir / "tmp").mkdir()
        self.jsonfile = self.dir / "tmp/addon_updates.json"

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.answers = {}
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def addon(self, name, version="1.0.0", answer=None, update=True):
        """Installs the addon <name>; <answer> is the answer of its update URL."""
        script = self.dir / "rc.d" / name
        lines = ["#!/bin/sh", '[ "$1" = "info" ] || exit 0',
                 f'echo "Info: <b>{name}</b>"',
                 f'echo "Name: {name}"',
                 f'echo "Version: {version}"',
                 'echo "Operations: uninstall"']
        if update:
            lines.append(f'echo "Update: /addons/{name}/update-check.cgi"')
        script.write_text("\n".join(lines) + "\n")
        script.chmod(0o755)
        if answer is not None:
            self.server.answers[name] = answer

    def run_script(self, port=None):
        text = SCRIPT.read_text()
        for path, repl in (
                ("/usr/local/HMLGW", str(self.dir / "HMLGW")),
                ("/etc/config/rc.d", str(self.dir / "rc.d")),
                ("/tmp/addon_updates.json", str(self.jsonfile)),
                ("/usr/bin/curl", CURL),
                ("http://localhost", f"http://127.0.0.1:{port or self.port}")):
            self.assertIn(path, text)
            text = text.replace(path, repl)
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        result = subprocess.run([*SHELL, "-c", text], env=env,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # CCU.getAddonVersions puts the lines of the file into its answer
        versions = json.loads(self.jsonfile.read_text().replace("\n", ""))
        return {v["name"]: v["webversion"] for v in versions}, result.stdout

    def test_version(self):
        self.addon("current", "1.2.3", (200, "1.2.3\n"))
        self.addon("outdated", "1.2.3", (200, "1.2.4\n"))
        self.addon("upper", "1.0.0", (200, "  V2.0-Beta1 \r\n"))
        self.addon("unknown", "1.0.0", (200, "n/a"))
        # quotes around the version are removed, as before
        self.addon("quoted", "1.0.1", (200, '"1.0.1"\n'))
        self.addon("noupdate", update=False)
        versions, output = self.run_script()
        self.assertEqual(versions, {"current": "1.2.3", "outdated": "1.2.4",
                                    "upper": "v2.0-beta1", "unknown": "n/a",
                                    "quoted": "1.0.1"})
        self.assertEqual(sorted(output.splitlines()),
                         ["Update available for outdated (1.2.3 / 1.2.4)",
                          "Update available for upper (1.0.0 / v2.0-beta1)"])

    def test_missing_update_script(self):
        # the web server answers with its error page
        self.addon("batterie", "1.0.0", (404, NOT_FOUND))
        self.addon("good", "1.2.3", (200, "1.2.4"))
        versions, output = self.run_script()
        self.assertEqual(versions, {"batterie": "", "good": "1.2.4"})
        self.assertEqual(output, "Update available for good (1.2.3 / 1.2.4)\n")

    def test_failing_update_script(self):
        for status in (401, 403, 500, 503):
            with self.subTest(status=status):
                self.addon("failing", "1.0.0", (status, "1.0.1"))
                versions, output = self.run_script()
                self.assertEqual(versions, {"failing": ""})
                self.assertEqual(output, "")

    def test_incomplete_answer(self):
        # the connection ends before the announced end of the answer
        self.addon("partial", "1.0.0", (200, "1.2", 5))
        self.addon("good", "1.2.3", (200, "1.2.4"))
        versions, output = self.run_script()
        self.assertEqual(versions, {"partial": "", "good": "1.2.4"})
        self.assertEqual(output, "Update available for good (1.2.3 / 1.2.4)\n")

    def test_answer_without_version(self):
        for body in (NOT_FOUND,                          # page instead of a version
                     "<b>1.0.1</b>",
                     'version \\"1.0.1\\"',              # would break the JSON list
                     "1.0.1\\\\",
                     "1." + "0" * 80):                   # no version is that long
            with self.subTest(body=body):
                self.addon("odd", "1.0.0", (200, body))
                versions, output = self.run_script()
                self.assertEqual(versions, {"odd": ""})
                self.assertEqual(output, "")

    def test_no_web_server(self):
        self.addon("good", "1.2.3", (200, "1.2.4"))
        closed = HTTPServer(("127.0.0.1", 0), Handler)
        port = closed.server_address[1]
        closed.server_close()
        versions, output = self.run_script(port=port)
        self.assertEqual(versions, {"good": ""})
        self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
