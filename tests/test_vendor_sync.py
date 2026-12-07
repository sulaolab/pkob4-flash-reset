"""vendor_sync.py: the vendored copy's .gitattributes must carry the LF/CRLF rules the shims need.

run:  python -m unittest discover -s tests -v
"""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import vendor_sync  # noqa: E402

RULES = ["flash_pkob4 text eol=lf", "reset_pkob4 text eol=lf", "read_udid_pkob4 text eol=lf", "*.cmd text eol=crlf",
         "flash_nedbg text eol=lf", "reset_nedbg text eol=lf"]
CMD = RULES[3]
LF_RULES = [r for r in RULES if r != CMD]  # the LF shims


class GitAttributes(unittest.TestCase):
    """The in-file evaluator (what is used when git cannot be asked): forced here so the result does not
    depend on whether the temp directory happens to sit inside some repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = os.path.join(tmp.name, "buildtools", "_flash_reset_tools")
        self.ga = os.path.join(self.dest, ".gitattributes")
        p = mock.patch.object(vendor_sync, "attrs_from_git", return_value=None)
        p.start()
        self.addCleanup(p.stop)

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
        # An unrelated file that already says `* eol=crlf` does give the .cmd files CRLF, so only the
        # LF shims are reported there; an empty file lacks all the rules.
        for what, data, lacking in (("empty", b"", RULES),
                                    ("unrelated", b"* text=auto eol=crlf\n*.png binary\n", LF_RULES)):
            with self.subTest(what):
                self.put(data)
                rc, out = self.run_sync("--check")
                self.assertEqual(rc, 1)
                self.assertIn("DIFFERS  .gitattributes", out)
                for r in RULES:
                    self.assertEqual(r in out, r in lacking, r)

    def test_check_reports_only_the_rules_that_are_lacking(self):
        self.put(b"flash_pkob4 text eol=lf\nreset_pkob4 text eol=lf\n*.cmd text eol=crlf\n"
                 b"flash_nedbg text eol=lf\nreset_nedbg text eol=lf\n")
        rc, out = self.run_sync("--check")
        self.assertEqual(rc, 1)
        self.assertIn("missing or overridden: read_udid_pkob4 text eol=lf;", out)
        self.assertNotIn("flash_pkob4", out)

    def test_check_accepts_the_rules_in_any_order_spacing_and_with_extras(self):
        self.put(b"# mine\n*.cmd   eol=crlf  text\n\nread_udid_pkob4 eol=lf text\n"
                 b"reset_pkob4\ttext\teol=lf\nflash_pkob4 text eol=lf -diff\n*.hex binary\n"
                 b"reset_nedbg text eol=lf\nflash_nedbg eol=lf text\n")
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

    def test_a_later_broad_glob_overrides_the_rules_and_fails_the_check(self):  # review round 3, P2
        self.put(("\n".join(RULES) + "\n* text eol=crlf\n").encode())
        rc, out = self.run_sync("--check")
        self.assertEqual(rc, 1)
        for r in LF_RULES:  # the LF shims now come out CRLF
            self.assertIn(r, out)
        self.assertNotIn(CMD, out)  # *.cmd is CRLF either way

    def test_an_earlier_broad_glob_is_overridden_by_the_specific_rules(self):
        self.put(("* text eol=crlf\n" + "\n".join(RULES) + "\n").encode())
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_other_ways_to_defeat_a_rule_are_caught(self):
        for what, extra in (("glob unsetting text", "flash_* -text"),
                            ("binary macro on .cmd", "*.cmd binary"),
                            ("negated back to unspecified", "reset_pkob4 !eol"),
                            ("wrong eol on the .cmd files", "*.cmd eol=lf")):
            with self.subTest(what):
                self.put(("\n".join(RULES) + "\n" + extra + "\n").encode())
                self.assertEqual(self.run_sync("--check")[0], 1)

    def test_copy_repairs_a_broad_glob_override_by_appending_after_it(self):
        self.put(("\n".join(RULES) + "\n* text eol=crlf\n").encode())
        rc, out = self.run_sync()
        self.assertEqual(rc, 0)
        self.assertIn("updated  .gitattributes", out)
        self.assertEqual(self.run_sync("--check")[0], 0)
        self.assertEqual(self.run_sync()[1], "")  # and it is stable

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


class RuntimeFiles(unittest.TestCase):
    """Every module the tool imports must be vendored: a vendored copy without one fails at run time
    (ImportError on the first CK flash), not at --check, unless RUNTIME lists it."""

    def test_runtime_lists_every_package_module_and_the_cli(self):
        for pkg in ("pkob4", "nedbg"):
            mods = sorted(f"{pkg}/" + f for f in os.listdir(os.path.join(ROOT, pkg)) if f.endswith(".py"))
            self.assertEqual(sorted(r for r in vendor_sync.RUNTIME if r.startswith(f"{pkg}/")), mods)
        self.assertIn("pkob4/ops_ck.py", vendor_sync.RUNTIME)
        self.assertEqual(len(vendor_sync.RUNTIME), 25)
        shims = sorted(r for r in vendor_sync.RUNTIME if "." not in r or r.endswith(".cmd"))
        self.assertEqual(sorted(vendor_sync.SHIM_EOL), shims)  # every shim has its line-ending rule
        for r in vendor_sync.RUNTIME:
            self.assertTrue(os.path.isfile(os.path.join(ROOT, r)), r)

    def test_check_reports_a_runtime_file_missing_from_the_copy(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(vendor_sync, "attrs_from_git", return_value=None):
            dest = os.path.join(tmp, "buildtools", "_flash_reset_tools")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(vendor_sync.main([dest]), 0)
                self.assertEqual(vendor_sync.main([dest, "--check"]), 0)
            os.unlink(os.path.join(dest, "pkob4", "ops_ck.py"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = vendor_sync.main([dest, "--check"])
            self.assertEqual(rc, 1)
            self.assertIn("MISSING  pkob4/ops_ck.py", out.getvalue())


@unittest.skipUnless(shutil.which("git"), "git not installed")
class GitAttributesViaGit(unittest.TestCase):
    """The same questions answered by `git check-attr` itself (the authority): inside a real work tree
    the parent .gitattributes, .git/info/attributes and last-match-wins are all git's own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.dest = os.path.join(self.root, "buildtools", "_flash_reset_tools")
        self.ga = os.path.join(self.dest, ".gitattributes")

    def run_sync(self, *flags):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = vendor_sync.main([self.dest, *flags])
        return rc, out.getvalue()

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", newline="") as fh:
            fh.write(text)

    def test_git_is_the_judge_inside_a_work_tree(self):
        os.makedirs(self.dest)
        self.assertIsNotNone(vendor_sync.attrs_from_git(self.dest))
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_a_later_broad_glob_fails_the_check_and_copy_repairs_it(self):  # review round 3, P2
        self.assertEqual(self.run_sync()[0], 0)
        with open(self.ga, "a", newline="") as fh:
            fh.write("* text eol=crlf\n")
        rc, out = self.run_sync("--check")
        self.assertEqual(rc, 1)
        self.assertIn("judged by git", out)
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.run_sync("--check")[0], 0)

    def test_the_deeper_file_beats_a_parent_gitattributes(self):
        self.write(os.path.join(self.root, ".gitattributes"), "* eol=crlf\n")
        self.assertEqual(self.run_sync()[0], 0)
        self.assertEqual(self.run_sync("--check")[0], 0)  # the in-file evaluator alone could not know the parent

    def test_a_parent_rule_alone_is_enough_when_it_really_applies(self):
        self.write(os.path.join(self.root, ".gitattributes"), "* eol=lf\n*.cmd eol=crlf\n")
        self.write(self.ga, "# the repo's own\n*.png binary\n")
        self.assertEqual(self.run_sync()[0], 0)  # copies the files ...
        self.assertEqual(self.run_sync("--check")[0], 0)  # ... and needs to add nothing
        with open(self.ga) as fh:
            self.assertNotIn("flash_pkob4", fh.read())

    def test_info_attributes_outranks_the_file_and_is_reported_after_the_update(self):
        self.write(os.path.join(self.root, ".git", "info", "attributes"), "flash_pkob4 eol=crlf\n")
        rc, out = self.run_sync()
        self.assertEqual(rc, 1)
        self.assertIn("still overridden after the update", out)
        self.assertIn("flash_pkob4", out)


if __name__ == "__main__":
    unittest.main()
