"""vendor_sync.py: the vendored copy's .gitattributes must carry the LF/CRLF rules the shims need.

run:  python -m unittest discover -s tests -v
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vendor_sync  # noqa: E402

RULES = ["flash_pkob4 text eol=lf", "reset_pkob4 text eol=lf", "read_udid_pkob4 text eol=lf", "*.cmd text eol=crlf"]


class GitAttributes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = os.path.join(tmp.name, "buildtools", "_flash_reset_tools")
        self.ga = os.path.join(self.dest, ".gitattributes")

    def run_sync(self, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = vendor_sync.main([self.dest, *flags])
        return rc, out.getvalue()

    def put(self, data: bytes):
        """Vendor the tool's files, then replace .gitattributes with `data`."""
        self.assertEqual(self.run_sync()[0], 0)
        with open(self.ga, "wb") as fh:
            fh.write(data)

    def read(self):
        with open(self.ga, "rb") as fh:
            return fh.read()

    def test_fresh_copy_creates_the_rules_and_checks_clean(self):
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.read().decode().splitlines()[1:], RULES)
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_check_fails_when_gitattributes_is_absent(self):
        self.put(b"")
        os.unlink(self.ga)
        rc, out = self.run_sync("--check")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING  .gitattributes", out)

    def test_check_fails_for_an_empty_or_unrelated_gitattributes(self):  # review round 2, P2-5
        for what, data in (("empty", b""), ("unrelated", b"* text=auto eol=crlf\n*.png binary\n")):
            with self.subTest(what):
                self.put(data)
                rc, out = self.run_sync("--check")
                self.assertEqual(rc, 1)
                self.assertIn("DIFFERS  .gitattributes", out)
                for r in RULES:  # every rule is reported as lacking
                    self.assertIn(r, out)

    def test_check_reports_only_the_rules_that_are_lacking(self):
        self.put(b"flash_pkob4 text eol=lf\nreset_pkob4 text eol=lf\n*.cmd text eol=crlf\n")
        rc, out = self.run_sync("--check")
        self.assertEqual(rc, 1)
        self.assertIn("lacks: read_udid_pkob4 text eol=lf", out)
        self.assertNotIn("flash_pkob4", out)

    def test_check_accepts_the_rules_in_any_order_spacing_and_with_extras(self):
        self.put(b"# mine\n*.cmd   eol=crlf  text\n\nread_udid_pkob4 eol=lf text\n"
                 b"reset_pkob4\ttext\teol=lf\nflash_pkob4 text eol=lf -diff\n*.hex binary\n")
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_a_later_conflicting_rule_for_the_same_file_fails_the_check(self):
        # git uses the LAST match: this CRLF override would break the bash shim
        self.put(("\n".join(RULES) + "\nflash_pkob4 text eol=crlf\n").encode())
        rc, out = self.run_sync("--check")
        self.assertEqual(rc, 1)
        self.assertIn("flash_pkob4 text eol=lf", out)

    def test_a_rule_that_is_only_commented_out_does_not_count(self):
        self.put(b"# flash_pkob4 text eol=lf\n" + "\n".join(RULES[1:]).encode() + b"\n")
        self.assertEqual(self.run_sync("--check")[0], 1)

    def test_copy_appends_missing_rules_and_keeps_the_repos_own(self):
        own = b"* text=auto eol=crlf\n*.png binary\n"
        self.put(own)
        rc, out = self.run_sync()
        self.assertEqual(rc, 0)
        self.assertIn("updated  .gitattributes", out)
        data = self.read()
        self.assertTrue(data.startswith(own))
        self.assertEqual(self.run_sync("--check")[0], 0)
        self.assertEqual(self.run_sync()[1], "")  # second copy: nothing to do
        self.assertEqual(self.read(), data)

    def test_copy_repairs_a_conflicting_rule_by_appending_the_correct_one(self):
        self.put(b"flash_pkob4 -text\n" + "\n".join(RULES[1:]).encode() + b"\n")
        self.assertEqual(self.run_sync("--check")[0], 1)
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_copy_terminates_a_final_line_without_newline(self):
        self.put(b"*.png binary")
        self.run_sync()
        self.assertTrue(self.read().startswith(b"*.png binary\n#"))
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_copy_keeps_a_crlf_files_line_endings(self):
        self.put(b"*.png binary\r\n")
        self.run_sync()
        data = self.read()
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))  # no bare LF anywhere
        self.assertEqual(self.run_sync("--check")[0], 0)


if __name__ == "__main__":
    unittest.main()
