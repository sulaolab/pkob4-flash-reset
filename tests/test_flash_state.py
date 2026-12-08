"""What `flash` says the flash holds when programming fails -- no hardware (owner decision 2026-12-08, "案a":
stop and say so, no automatic restore).

Target.flash_state follows program(): untouched -> erasing -> erased -> written -> (CK: verified) -> good,
and flash_main prints ops.flash_state_text() before the error whenever backup or program() raises.

run:  python -m unittest discover -s tests -v
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from intelhex import IntelHex  # noqa: E402

import test_ck  # noqa: E402
import test_fbtseq as ak  # noqa: E402
from pkob4 import cli, ops, packs  # noqa: E402
from pkob4.gen4 import Gen4Error  # noqa: E402


class FailingAk(ak.FakeChip):
    """The AK fake, failing the first time one script / transfer named `at` runs."""

    def __init__(self, at, **kw):
        super().__init__(**kw)
        self.at = at

    def _maybe(self, what):
        if what == self.at:
            self.at = None
            raise Gen4Error(f"fake: {what} failed")

    def script(self, what, scr, params=b"", kind=0, data_len=0):
        self._maybe(what)
        return super().script(what, scr, params, kind, data_len)

    def download(self, what, scr, params, data):
        self._maybe(what)
        return super().download(what, scr, params, data)


class SilentWriteAk(ak.FakeChip):
    """Program-memory writes are acknowledged but not stored: verify FAILs."""

    def download(self, what, scr, params, data):
        if what == "WriteProgmem":
            self.calls.append((what, None))
            return
        return super().download(what, scr, params, data)


class AkFlashState(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ops.packs, "load_scripts", return_value=(ak.SCR, ["dsPIC33AK512MPS512"], "fake")),
                  mock.patch.object(ops.packs, "load_devices", return_value=ak.DEV)):
            p.start()
            self.addCleanup(p.stop)

    def state_after(self, chip, full=True):
        with ops.Target(chip) as t:
            try:
                t.program(ak.image(), full=full, log=lambda *_: None)
            except Gen4Error:
                pass
        return t

    def test_a_good_flash_ends_good(self):
        self.assertEqual(self.state_after(ak.FakeChip()).flash_state, "good")

    def test_erase_failure_is_unknown(self):
        t = self.state_after(FailingAk("EraseChip"))
        self.assertEqual(t.flash_state, "erasing")
        self.assertIn("UNKNOWN", ops.flash_state_text(t))

    def test_write_failure_after_the_erase_is_erased_not_written(self):
        t = self.state_after(FailingAk("WriteProgmem"))
        self.assertEqual(t.flash_state, "erased")
        text = ops.flash_state_text(t)
        self.assertIn("ERASED and NOT (fully) written", text)
        self.assertIn("the chip's flash", text)
        self.assertIn("Flash again", text)

    def test_config_word_write_failure_is_erased_too(self):  # the case this change was made for
        t = self.state_after(FailingAk("WriteProgmemWords"))
        self.assertEqual(t.flash_state, "erased")

    def test_verify_failure_is_written_not_verified(self):
        t = self.state_after(SilentWriteAk())
        self.assertEqual(t.flash_state, "written")
        self.assertIn("NOT verified", ops.flash_state_text(t))

    def test_fast_refusal_before_the_erase_is_untouched(self):
        chip = ak.FakeChip()  # config words on the chip differ from the HEX: --fast refuses
        t = self.state_after(chip, full=False)
        self.assertEqual(t.flash_state, "untouched")
        self.assertNotIn("EraseProgmemRange", [c[0] for c in chip.calls])
        self.assertEqual(ops.flash_state_text(t, backup="b.hex"), "flash: not changed (nothing was erased or written)")

    def test_fast_write_failure_names_the_pages_and_the_backup(self):
        chip = FailingAk("WriteProgmem")
        chip.mem[0x7F3010] = b"\xDF\x7F\xFF\xFF" + b"\xFF" * 12
        t = self.state_after(chip, full=False)
        self.assertEqual(t.flash_state, "erased")
        text = ops.flash_state_text(t, backup="before.hex")
        self.assertIn("the pages the HEX touches", text)
        self.assertIn("before.hex", text)


class CkFlashState(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ops.packs, "load_scripts",
                                    return_value=(test_ck.SCR, ["dsPIC33CK1024MP710"], "fake")),
                  mock.patch.object(ops.packs, "load_devices", return_value=test_ck.DEV)):
            p.start()
            self.addCleanup(p.stop)

    def state_after(self, chip):
        with ops.make_target(chip, packs.CK) as t:
            try:
                t.program(test_ck.image(), full=True, log=lambda *_: None)
            except Gen4Error:
                pass
        return t

    def test_a_good_flash_ends_good(self):
        self.assertEqual(self.state_after(test_ck.FakeCk()).flash_state, "good")

    def test_write_failure_after_erasechip_is_erased(self):
        chip = test_ck.FakeCk()

        def download(what, scr, params, data):
            raise Gen4Error("fake: WriteProgmem failed")
        chip.download = download
        t = self.state_after(chip)
        self.assertEqual(t.flash_state, "erased")
        self.assertNotIn(0x1000, chip.mem)  # the old image really is gone

    def test_fsign_lost_after_a_good_verify_is_verified(self):
        chip = test_ck.FakeCk()
        real = chip.download

        def download(what, scr, params, data):
            real(what, scr, params, data)
            chip.mem[test_ck.FSIGN] = 0x000000  # FSIGN damaged by the write
        chip.download = download
        t = self.state_after(chip)
        self.assertEqual(t.flash_state, "verified")
        self.assertIn("FSIGN", ops.flash_state_text(t))


class FlashCliReportsTheState(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ops.packs, "load_scripts", return_value=(ak.SCR, ["dsPIC33AK512MPS512"], "fake")),
                  mock.patch.object(ops.packs, "load_devices", return_value=ak.DEV)):
            p.start()
            self.addCleanup(p.stop)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, ignore_errors=True))
        self.hex = os.path.join(self.dir, "a.hex")
        ak.image().write_hex_file(self.hex)

    def run_flash(self, chip, extra=()):
        out = io.StringIO()
        with mock.patch.object(ops, "open_tool", return_value=contextlib.nullcontext(chip)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.flash_main(["--serial", "S", "--hex", self.hex, *extra])
        return rc, out.getvalue()

    def test_failure_after_the_erase_prints_erased_before_the_error(self):
        rc, out = self.run_flash(FailingAk("WriteProgmemWords"))
        self.assertEqual(rc, 3)
        state = out.index("[flash] flash: ERASED and NOT (fully) written")
        self.assertLess(state, out.index("[flash] failed: Gen4Error: fake: WriteProgmemWords failed"))

    def test_backup_file_is_named_once_it_was_written(self):
        backup = os.path.join(self.dir, "before.hex")
        with mock.patch.object(ops.Target, "backup", return_value=16):
            rc, out = self.run_flash(FailingAk("WriteProgmem"), ["--backup-before", backup])
        self.assertEqual(rc, 3)
        self.assertIn("flash that to go back", out)
        self.assertIn(backup, out.split("[flash] flash: ERASED")[1])

    def test_failed_backup_says_nothing_changed(self):
        with mock.patch.object(ops.Target, "backup", side_effect=Gen4Error("fake: read failed")):
            rc, out = self.run_flash(ak.FakeChip(), ["--backup-before", os.path.join(self.dir, "b.hex")])
        self.assertEqual(rc, 3)
        self.assertIn("[flash] flash: not changed (nothing was erased or written)", out)

    def test_a_good_flash_prints_no_state_line(self):
        rc, out = self.run_flash(ak.FakeChip())
        self.assertEqual(rc, 0)
        self.assertNotIn("[flash] flash:", out)


if __name__ == "__main__":
    unittest.main()
