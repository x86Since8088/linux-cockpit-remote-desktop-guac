#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""Every selkies/edy_rdp_*.py module imported by an installed program must be in install.sh LIBS (1.22.1: a missing
module broke every application session on the deployed host while the in-tree tests passed)."""
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROGRAMS = {"edy_rdp_selkies_broker"}          # installed as programs, not as libraries


class InstallLibs(unittest.TestCase):
    def test_every_imported_module_is_installed(self):
        sh = open(os.path.join(ROOT, "install.sh"), encoding="utf-8").read()
        m = re.search(r"^LIBS=\((.*?)\)", sh, re.S | re.M)
        self.assertTrue(m, "LIBS=( ... ) not found in install.sh")
        libs = set(re.findall(r"selkies/(edy_rdp_[a-z0-9_]+)\.py:", m.group(1)))
        sel = os.path.join(ROOT, "selkies")
        mods = {f[:-3] for f in os.listdir(sel) if f.startswith("edy_rdp_") and f.endswith(".py")} - PROGRAMS
        imported = set()
        for f in os.listdir(sel):
            if f.startswith("test_") or not (f.endswith(".py") or f.endswith(".sh")):
                continue
            src = open(os.path.join(sel, f), encoding="utf-8", errors="replace").read()
            imported |= set(re.findall(r"^\s*(?:import|from)\s+(edy_rdp_[a-z0-9_]+)", src, re.M))
        missing = sorted((imported & mods) - libs)
        self.assertEqual(missing, [], "imported by an installed program but not in install.sh LIBS: %s" % missing)
        self.assertEqual(sorted(mods - libs), [], "selkies/edy_rdp_*.py not in LIBS (add it, or list it in PROGRAMS)")


if __name__ == "__main__":
    sys.exit(unittest.main())
