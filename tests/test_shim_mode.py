"""The POSIX shell shims must be executable in git (mode 100755), or `./flash_pkob4 ...` fails on Linux /
macOS / Git Bash with "Permission denied" after a clone. Windows does not track the bit (core.filemode
is false), so a commit made there can silently drop it: this test catches that.

run:  python -m unittest discover -s tests -v
"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vendor_sync  # noqa: E402

SHIMS = sorted(n for n in vendor_sync.SHIM_EOL if not n.endswith(".cmd"))  # the .cmd wrappers need no x bit


def _index_modes():
    """{path: mode} of the shims in the git index; None (or empty) when ROOT is not a checkout of this repo."""
    try:
        r = subprocess.run(["git", "-C", ROOT, "ls-files", "-s", "--", *SHIMS],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    modes = {}
    for line in r.stdout.splitlines():
        meta, path = line.split("\t", 1)
        modes[path] = meta.split()[0]
    return modes


class ShimMode(unittest.TestCase):
    def test_every_shim_is_tracked_executable(self):
        modes = _index_modes()
        if not modes:  # not a git checkout, or a copy inside another repo that does not track the shims
            self.skipTest("shims not tracked by git here")
        self.assertEqual(sorted(modes), SHIMS, "a shim is missing from git")
        bad = {p: m for p, m in modes.items() if m != "100755"}
        self.assertEqual(bad, {}, "shim(s) not executable in git: run `git update-index --chmod=+x <file>`")


if __name__ == "__main__":
    unittest.main()
