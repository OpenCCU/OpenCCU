#!/usr/bin/env python3
"""Check that every Buildroot configuration selects its architecture."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
EXTERNAL = ROOT / "buildroot-external"
# Buildroot's default architecture changes between releases (2026.11 moved it
# from i386 to aarch64), so a CPU option alone is silently dropped when it
# does not belong to the default architecture.
ARCH = re.compile(r"^BR2_(aarch64|arm|i386|x86_64)=y$", re.M)
CONFIGS = [
    *sorted((EXTERNAL / "configs").glob("*.config")),
    *sorted((EXTERNAL / "package/multilib32/external/configs").glob("*.config")),
    *sorted((EXTERNAL / "package/recovery-system/external/configs").glob("*.config")),
]


class ExplicitArchitectureTest(unittest.TestCase):
    def test_configs_exist(self):
        self.assertTrue(CONFIGS)

    def test_every_config_selects_one_architecture(self):
        for config in CONFIGS:
            with self.subTest(config=str(config.relative_to(ROOT))):
                self.assertEqual(len(ARCH.findall(config.read_text())), 1)


if __name__ == "__main__":
    unittest.main()
