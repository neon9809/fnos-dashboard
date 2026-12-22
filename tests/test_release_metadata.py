#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Release metadata consistency checks (version-agnostic for future releases)."""

import json
import os
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ReleaseMetadataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest_text = (ROOT / "manifest").read_text(encoding="utf-8")
        cls.lines = cls.manifest_text.splitlines()
        cls.kv = {}
        for line in cls.lines:
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                cls.kv[k.strip()] = v.strip()
        cls.ver = cls.kv.get("version", "")
        cls.app_version = (ROOT / "app/bin/dash_config.py").read_text(encoding="utf-8")
        cls.app_version = re.search(r'^APP_VERSION = "([^"]+)"', cls.app_version, re.M).group(1)

    def test_manifest_and_backend_version_match_semver(self):
        self.assertRegex(self.ver, r"^\d+\.\d+\.\d+$")
        self.assertEqual(self.kv.get("version"), self.app_version)

    def test_desc_and_changelog_are_single_line_and_synced(self):
        desc_lines = [l for l in self.lines if l.startswith("desc=")]
        chg_lines = [l for l in self.lines if l.startswith("changelog=")]
        self.assertEqual(len(desc_lines), 1)
        self.assertEqual(len(chg_lines), 1)
        self.assertTrue(self.kv["desc"])
        self.assertTrue(self.kv["changelog"].startswith(self.ver),
                        "manifest.changelog 必须以版本号开头（release workflow 硬校验）")

    def test_changelog_has_current_section_matching_release_extraction(self):
        sections = re.split(r"^## ", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), flags=re.M)
        notes = next((s.partition("\n")[2].strip() for s in sections[1:]
                      if s.split() and s.split()[0] == self.ver), "")
        self.assertTrue(notes, "CHANGELOG.md 缺少 ## %s 更新内容" % self.ver)

    def test_readme_current_version_and_wizard_license_tag_match(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("**[%s](CHANGELOG.md)**" % self.ver, readme)
        wizard = json.loads((ROOT / "wizard/install").read_text(encoding="utf-8"))
        help_texts = " ".join(item.get("helpText", "")
                               for step in wizard for item in step.get("items", []))
        self.assertIn("blob/v%s/LICENSE" % self.ver, help_texts)


if __name__ == "__main__":
    unittest.main(verbosity=2)
