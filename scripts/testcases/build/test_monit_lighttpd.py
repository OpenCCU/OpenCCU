#!/usr/bin/env python3
"""Check that monit tests lighttpd itself, not ReGaHss behind it.

lighttpd forwards "/" (and every path outside /config/, /webui/, /ise/, ...) to
ReGaHss, which answers 503 while it is starting or busy. A monit HTTP check of
"/" therefore restarted lighttpd again and again while ReGaHss was not ready
(OpenCCU/OpenCCU#4637). The check has to request a static file that lighttpd
serves itself.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
OVERLAY = ROOT / "buildroot-external/overlay"
MONITRCS = [OVERLAY / variant / "etc/monitrc"
            for variant in ("base-openccu", "base-openccu_lxc", "base-openccu_oci")]
WEBUI_CONF = OVERLAY / "base/etc/lighttpd/conf.d/webui.conf"


def lighttpd_block(text):
    """The 'check process lighttpd' block of a monitrc."""
    match = re.search(r"^check process lighttpd .*?(?=^check |\Z)", text, re.S | re.M)
    return match.group(0) if match else None


class MonitLighttpdTest(unittest.TestCase):
    def test_http_check_requests_a_static_file(self):
        for monitrc in MONITRCS:
            with self.subTest(monitrc=str(monitrc.relative_to(ROOT))):
                block = lighttpd_block(monitrc.read_text())
                self.assertIsNotNone(block)
                checks = [line.strip() for line in block.splitlines()
                          if re.search(r"\bprotocol https?\b", line)
                          and not line.lstrip().startswith("#")]
                http = [line for line in checks if "port 80 " in line]
                self.assertEqual(len(http), 1, checks)
                match = re.search(r'request "([^"]+)"', http[0])
                self.assertIsNotNone(match, http[0])
                self.assertTrue(match.group(1).startswith("/webui/"), http[0])
                self.assertTrue(http[0].endswith("then restart"), http[0])

    def test_webui_path_is_not_forwarded_to_regahss(self):
        """The requested path must be served by lighttpd, not by the proxy."""
        text = WEBUI_CONF.read_text()
        match = re.search(r'\$HTTP\["url"\] !~ "([^"]+)" \{\s*proxy\.server', text)
        self.assertIsNotNone(match, "proxy rule for ReGaHss not found")
        excluded = re.compile(match.group(1))
        self.assertTrue(excluded.search("/webui/site.webmanifest"))
        self.assertFalse(excluded.search("/"))


if __name__ == "__main__":
    unittest.main()
