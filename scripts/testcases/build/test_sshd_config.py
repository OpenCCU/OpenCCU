#!/usr/bin/env python3
"""Check the sshd_config of the system and of the recovery system.

Current SSH clients have to be able to log in with a password: some only
offer the encrypt-then-mac variants of the MACs, and some only try
keyboard-interactive if the server offers it, which can never succeed as
OpenSSH is built without PAM.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
CONFIGS = {
    "system": ROOT / "buildroot-external/overlay/base/etc/ssh/sshd_config",
    "recovery": (ROOT / "buildroot-external/package/recovery-system/external/"
                 "overlay/base/etc/ssh/sshd_config"),
}
MACS = ["hmac-sha2-256-etm@openssh.com", "hmac-sha2-512-etm@openssh.com",
        "hmac-sha2-256", "hmac-sha2-512"]


def settings(path):
    """The settings of a sshd_config: sshd uses the first value of each."""
    result = {}
    for line in path.read_text().splitlines():
        words = line.split(None, 1)
        if len(words) == 2 and not words[0].startswith("#"):
            result.setdefault(words[0].lower(), words[1].strip())
    return result


def sshd_settings(path):
    """The settings as sshd -T prints them, None if sshd cannot be run."""
    sshd = shutil.which("sshd", path="/usr/sbin:/usr/local/sbin:/sbin")
    keygen = shutil.which("ssh-keygen")
    if sshd is None or keygen is None:
        return None
    with tempfile.TemporaryDirectory(prefix="sshd-config-") as temp:
        key = Path(temp) / "key"
        subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", key],
                       check=True)
        # (e.g. the privilege separation directory may be missing)
        for config in ("/dev/null", path):
            result = subprocess.run([sshd, "-T", "-f", config, "-h", key],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                if config == path:
                    raise AssertionError(f"{path}: {result.stderr}")
                return None
    return {key.lower(): value for key, _, value in
            (line.partition(" ") for line in result.stdout.splitlines())}


class SshdConfigTest(unittest.TestCase):
    def check(self, name, values):
        self.assertEqual(values["macs"].split(","), MACS, name)
        self.assertEqual(values["kbdinteractiveauthentication"], "no", name)
        # the password login has to stay possible
        self.assertEqual(values.get("passwordauthentication", "yes"), "yes",
                         name)
        self.assertEqual(values["permitemptypasswords"], "no", name)

    def test_settings(self):
        for name, path in CONFIGS.items():
            self.check(name, settings(path))

    def test_settings_read_by_sshd(self):
        for name, path in CONFIGS.items():
            values = sshd_settings(path)
            if values is None:
                self.skipTest("sshd cannot be run")
            self.check(name, values)

    def test_same_settings_in_both_systems(self):
        system = settings(CONFIGS["system"])
        # only the system includes the file of the user
        self.assertEqual(system.pop("include"),
                         "/usr/local/etc/ssh/sshd_config")
        self.assertEqual(system, settings(CONFIGS["recovery"]))


if __name__ == "__main__":
    unittest.main()
