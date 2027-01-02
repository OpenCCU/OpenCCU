#!/usr/bin/env python3
"""Check the session level that lighttpd asks for the pages of HMServer.

HMServer serves its pages (/pages/jpages) to every request with a live
session, whatever the level of its user is (OpenCCU/OpenCCU-Base#550).
lighttpd therefore asks ReGaHss for the level of the user of the session
before it forwards such a request (mod_authn_rega,
auth.rega.session-level): the diagrams are offered to users by the WebUI, all
other pages to administrators. On the remote ports of HMServer, which are
meant for XML-RPC, the pages are refused.

The test checks the configuration and the helpers of the module that read
the session and the path of a request (compiled on their own).
"""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
CONF_D = ROOT / "buildroot-external/overlay/base/etc/lighttpd/conf.d"
WEBUI_CONF = CONF_D / "webui.conf"
REMOTEAPI_CONF = CONF_D / "webui_remoteapi.conf"
MODULES_CONF = ROOT / "buildroot-external/overlay/base/etc/lighttpd/modules.conf"
PATCH_DIR = ROOT / "buildroot-external/patches/lighttpd"
MODULE = PATCH_DIR / "0001-rega-auth/lighttpd/src/mod_authn_rega.c"
PATCH = PATCH_DIR / "0001-rega-auth.patch"

HMSERVER_PORT = 39292

HARNESS = r"""
#include <stdint.h>
#include <stdio.h>
#include <string.h>

typedef struct { char *ptr; uint32_t used; } buffer;
static uint32_t buffer_clen(const buffer *b) { return b->used ? b->used - 1 : 0; }
#define REGA_SESSION_ID_MAX 32

%(helpers)s

static buffer buf(char *s) { buffer b; b.ptr = s; b.used = (uint32_t)strlen(s) + 1; return b; }

int main(int argc, char **argv) {
    /* <mode> <text>: prints the id of the session, or 1/0 for a plain path */
    if (argc != 3) return 2;
    buffer b = buf(argv[2]);
    if (argv[1][0] == 'q') {
        char sid[REGA_SESSION_ID_MAX + 1];
        memset(sid, 0, sizeof(sid));
        if (mod_authn_rega_query_sid(&b, sid)) printf("%%s", sid); else printf("-");
    } else {
        printf("%%d", mod_authn_rega_plain_path(&b));
    }
    return 0;
}
"""


def level_table(text):
    """The entries of auth.rega.session-level as {prefix: level}."""
    match = re.search(r"^auth\.rega\.session-level\s*=\s*\((.*?)^\)", text, re.S | re.M)
    if not match:
        return None
    return {prefix: int(level)
            for prefix, level in re.findall(r'"([^"]+)"\s*=>\s*(\d+)', match.group(1))}


def needed_level(table, path):
    """The level of the longest prefix of the table the path starts with."""
    prefixes = [prefix for prefix in table if path.startswith(prefix)]
    return table[max(prefixes, key=len)] if prefixes else None


class SessionLevelConfigTest(unittest.TestCase):
    def test_pages_of_hmserver_need_a_session_level(self):
        text = WEBUI_CONF.read_text()
        table = level_table(text)
        self.assertIsNotNone(table, "auth.rega.session-level in webui.conf")

        # every path forwarded to HMServer is covered, by the same prefix
        forwarded = re.findall(r'"([^"]*)"\s*=>\s*\("localhost"\s*=>\s*\("host"\s*=>\s*"127\.0\.0\.1",\s*'
                               r'"port"\s*=>\s*%d\)' % HMSERVER_PORT, text)
        self.assertEqual(forwarded, ["/pages/jpages"])
        self.assertEqual(table.get("/pages/jpages"), 8)

        # administrators: everything but the diagrams, and what is not known
        for path in ("/pages/jpages/group/save", "/pages/jpages/group/list",
                     "/pages/jpages/system/StorageSettings/show",
                     "/pages/jpages/system/DeviceFirmware/addFirmware",
                     "/pages/jpages/system/Coupling/addGateway",
                     "/pages/jpages/system/EnergyPriceController/savePricePerKWh",
                     "/pages/jpages/devicefirmware", "/pages/jpages/unknown",
                     "/pages/jpages", "/pages/jpages/", "/pages/jpagesx",
                     "/pages/jpages/diagram", "/pages/jpages/diagramx/control"):
            self.assertEqual(needed_level(table, path), 8, path)
        # users: the diagrams, as the WebUI offers them
        for path in ("/pages/jpages/diagram/control", "/pages/jpages/diagram/control/show",
                     "/pages/jpages/diagram/settings/save",
                     "/pages/jpages/diagram/NewDiagramDialog.htm"):
            self.assertEqual(needed_level(table, path), 2, path)
        # nothing below a user, and only the pages of HMServer are in the table
        self.assertTrue(all(level >= 2 for level in table.values()), table)
        self.assertTrue(all(prefix.startswith("/pages/jpages") for prefix in table), table)

    def test_module_runs_before_the_proxy(self):
        modules = re.findall(r'"(mod_\w+)"', MODULES_CONF.read_text())
        self.assertIn("mod_authn_rega", modules)
        self.assertLess(modules.index("mod_authn_rega"), modules.index("mod_proxy"))

    def test_remote_ports_of_hmserver_refuse_the_pages(self):
        text = REMOTEAPI_CONF.read_text()
        blocks = re.findall(r'^else \$SERVER\["socket"\] == "([^"]+)" \{\n(.*?)^\}', text, re.S | re.M)
        hmserver = [(socket, body) for socket, body in blocks if '"port" => %d' % HMSERVER_PORT in body]
        self.assertEqual(sorted(socket for socket, _ in hmserver),
                         [":49292", ":9292", "[::]:49292", "[::]:9292"])
        for socket, body in hmserver:
            with self.subTest(socket=socket):
                self.assertRegex(body, r'\$HTTP\["url"\] =~ "\^/pages/jpages" \{\s*'
                                       r'url\.access-deny = \( "" \)\s*\}')


class SessionLevelModuleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = MODULE.read_text()
        match = re.search(r"/\* request helpers: begin.*?\*/\n(.*?)/\* request helpers: end \*/", source, re.S)
        if not match:
            raise AssertionError("request helpers not found in mod_authn_rega.c")
        cls.source = source
        cls.compiler = shutil.which("cc") or shutil.which("gcc")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.binary = None
        if cls.compiler:
            code = Path(cls.tmp.name) / "helpers.c"
            code.write_text(HARNESS % {"helpers": match.group(1)})
            cls.binary = str(Path(cls.tmp.name) / "helpers")
            subprocess.run([cls.compiler, "-std=c99", "-Wall", "-Wextra", "-Werror", "-o", cls.binary, str(code)],
                           check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_helper(self, mode, text):
        if not self.binary:
            self.skipTest("no C compiler")
        return subprocess.run([self.binary, mode, text], check=True, capture_output=True, text=True).stdout

    def test_patch_holds_the_module(self):
        # the generated patch is what the build applies
        added = "".join(line[1:] + "\n" for line in PATCH.read_text().splitlines()
                        if line.startswith("+") and not line.startswith("+++"))
        self.assertIn(self.source, added)

    def test_session_of_a_request(self):
        sid = "oIDzah08BR"
        for query in ("sid=@%s@" % sid, "sid=%%40%s%%40" % sid, "x=1&sid=@%s@" % sid,
                      "sid=@%s@&x=1" % sid, "a=b;sid=@%s@" % sid, "sid=@%s@&sidx=@other@" % sid,
                      "x=sid=@other@&sid=@%s@" % sid):
            self.assertEqual(self.run_helper("q", query), sid, query)
        for query in ("", "sid=", "sid", "sid=%s" % sid, "sid=@%s" % sid, "sid=%s@" % sid,
                      "sid=@@", "sid=@%s@x" % sid, "sid=x@%s@" % sid, "sid=@%s@ " % sid,
                      "sid=@%s@%%20" % sid, "sid=@%s@%%00" % sid, "sid=@a b@", "sid=@a%%41@",
                      "sid=@%s@&sid=@%s@" % (sid, sid), "sid=@%s@;sid=@other@" % sid,
                      "%%73id=@%s@" % sid, "s%%69d=@%s@" % sid, "sid=@other@&%%73%%69%%64=@%s@" % sid,
                      "SID=@%s@" % sid, "x=sid=@%s@" % sid, "sid=@" + "A" * 33 + "@",
                      "sid%%3d@%s@" % sid, "sid=@%s@=x" % sid):
            self.assertEqual(self.run_helper("q", query), "-", query)
        # the longest id that is taken
        self.assertEqual(self.run_helper("q", "sid=@" + "A" * 32 + "@"), "A" * 32)

    def test_plain_path_of_a_request(self):
        for target in ("/pages/jpages/group/save", "/pages/jpages/diagram/NewDiagramDialog.htm?sid=@x@",
                       "/pages/jpages/devicefirmware?a=/../b", "/pages/jpages/a_b-c.d"):
            self.assertEqual(self.run_helper("p", target), "1", target)
        for target in ("", "pages/jpages", "/pages/jpages/diagram/../group/save", "/pages/jpages/./group",
                       "/pages//jpages/group", "/pages/jpages/diagram/%2e%2e/group", "/pages/jpages/group%2fsave",
                       "/pages/jpages/.hidden", "/pages/jpages/a b", "/pages/jpages/a;b", "/pages/jpages/a\\b",
                       "/pages/jpages/\u00e4", "/pages/jpages/a+b", "/pages/jpages/a:b", "/pages/jpages/a*b"):
            self.assertEqual(self.run_helper("p", target), "0", target)


if __name__ == "__main__":
    unittest.main()
