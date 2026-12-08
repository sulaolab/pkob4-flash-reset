"""What `flash` says the flash holds when programming fails -- no hardware (owner decision 2026-12-08, "案a":
stop and say so, no automatic restore).

Target.flash_state follows program(): untouched -> erasing -> erased -> written -> (CK: verified) -> good,
and flash_main prints ops.flash_state_text() before the error whenever backup or program() raises.

run:  python -m unittest discover -s tests -v
"""
import contextlib
import hashlib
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
from pkob4 import cli, ops, ops_ck, packs  # noqa: E402
from pkob4.gen4 import Gen4Error  # noqa: E402


class FailingAk(ak.FakeChip):
    """The AK fake, failing the first time one script / transfer named `at` runs. `at` may be a list: each
    name fails once, in that order. always=True: `at` (a single name) fails every time."""

    def __init__(self, at, always=False, **kw):
        super().__init__(**kw)
        self.at, self.always = (list(at) if isinstance(at, (list, tuple)) else [at]), always

    def _maybe(self, what):
        if self.at and what == self.at[0]:
            if not self.always:
                self.at.pop(0)
            raise Gen4Error(f"fake: {what} failed")

    def script(self, what, scr, params=b"", kind=0, data_len=0):
        self._maybe(what)
        return super().script(what, scr, params, kind, data_len)

    def download(self, what, scr, params, data):
        self._maybe(what)
        return super().download(what, scr, params, data)

    def upload(self, what, scr, params, n):
        self._maybe(what)
        return super().upload(what, scr, params, n)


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
        self.assertEqual(ops.flash_state_text(t, backup="b.hex"),
                         "flash: not changed by this attempt (nothing was erased or written)")

    def test_fast_config_only_hex_erases_nothing_and_stays_untouched(self):  # review P2-1 (b)
        chip = ak.FakeChip()
        chip.mem[0x7F3010] = b"\xDF\x7F\xFF\xFF" + b"\xFF" * 12  # the config word already matches
        h = IntelHex()
        h.puts(0x7F3010, b"\xDF\x7F\xFF\xFF")
        with ops.Target(chip) as t, mock.patch.object(ops.Target, "verify", side_effect=Gen4Error("fake: read failed")):
            with self.assertRaises(Gen4Error):
                t.program(h, full=False, log=lambda *_: None)
        self.assertEqual(t.flash_state, "untouched")
        names = [c[0] for c in chip.calls]
        self.assertNotIn("EraseProgmemRange", names)
        self.assertNotIn("WriteProgmem", names)
        self.assertNotIn("WriteProgmemWords", names)
        self.assertIn("not changed by this attempt", ops.flash_state_text(t))

    def test_erased_wording_claims_no_more_than_was_seen(self):  # review P2-1 (a)
        text = ops.flash_state_text(self.state_after(FailingAk("WriteProgmem")))
        self.assertIn("cannot be relied on", text)
        self.assertNotIn("will not run", text)
        self.assertNotIn("is gone", text)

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

    def test_fast_config_only_hex_erases_nothing_and_stays_untouched(self):  # review P2-1 (b), CK
        chip = test_ck.FakeCk()
        self.state_after(chip)  # the chip's config now matches the image
        full = test_ck.image()
        h = IntelHex()
        for x in full.addresses():
            if x >= 0xAF800 * 2:  # the config page only: no program page
                h[x] = full[x]
        chip.calls.clear()
        with ops.make_target(chip, packs.CK) as t, \
                mock.patch.object(type(t), "verify", side_effect=Gen4Error("fake: read failed")):
            with self.assertRaises(Gen4Error):
                t.program(h, full=False, log=lambda *_: None)
        self.assertEqual(t.flash_state, "untouched")
        names = [c[0] for c in chip.calls]
        self.assertNotIn("EraseProgmemRange", names)
        self.assertNotIn("EraseChip", names)

    @staticmethod
    def config_only(full):
        h = IntelHex()
        for x in full.addresses():
            if x >= 0xAF800 * 2:  # the config page only: no program page
                h[x] = full[x]
        return h

    def test_fast_config_only_with_a_bad_final_fsign_stays_untouched(self):  # review P2-3
        chip = test_ck.FakeCk()
        self.state_after(chip)
        chip.calls.clear()
        real = ops_ck.CkTarget.read_words
        seen = {"verify": False}

        def verify(t, h):
            seen["verify"] = True
            return []

        def read_words(t, pc, n):  # FSIGN fine before the erase, wrong in the final read-back
            got = real(t, pc, n)
            return [0x000000] if seen["verify"] and pc == test_ck.FSIGN and n == 1 else got
        with mock.patch.object(ops_ck.CkTarget, "verify", verify), \
                mock.patch.object(ops_ck.CkTarget, "read_words", read_words), \
                ops.make_target(chip, packs.CK) as t:
            with self.assertRaises(Gen4Error) as cm:
                t.program(self.config_only(test_ck.image()), full=False, log=lambda *_: None)
        self.assertIn("will not boot", str(cm.exception))  # the diagnosis is kept, in the error
        self.assertEqual(t.flash_state, "untouched")
        self.assertFalse(t.flash_changed)
        names = [c[0] for c in chip.calls]
        self.assertNotIn("EraseProgmemRange", names)
        self.assertNotIn("EraseChip", names)
        text = ops.flash_state_text(t)
        self.assertIn("not changed by this attempt", text)
        self.assertNotIn("new image written", text)
        # The same through `flash --fast`: exit 3, the FSIGN error, no written-image line.
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        path = os.path.join(d, "cfg.hex")
        self.config_only(test_ck.image()).write_hex_file(path)
        seen["verify"] = False
        out = io.StringIO()
        with mock.patch.object(ops_ck.CkTarget, "verify", verify), \
                mock.patch.object(ops_ck.CkTarget, "read_words", read_words), \
                mock.patch.object(ops, "open_tool", return_value=contextlib.nullcontext(chip)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.flash_main(["--serial", "S", "--hex", path, "--fast", "--device", "dsPIC33CK1024MP710"])
        out = out.getvalue()
        self.assertEqual(rc, 3)
        self.assertIn("[flash] flash: not changed by this attempt (nothing was erased or written)", out)
        self.assertIn("the chip will not boot", out.split("[flash] failed:")[1])
        self.assertNotIn("new image written", out)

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
        self.assertIn("will not boot", ops.flash_state_text(t))  # this one is known: kept as it was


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

    def run_with_backup(self, chip, retry=0):
        """flash --backup-before with a fake Target.backup that saves what the chip's flash holds at the
        call. Returns rc, output, the backup path, one entry per backup read, and the file's SHA-256."""
        backup = os.path.join(self.dir, "before.hex")
        calls = []

        def fake_backup(t, path):
            data = repr(sorted(t.pk.mem.items())).encode()
            calls.append(data)
            with open(path, "wb") as f:
                f.write(data)
            return len(data)
        with mock.patch.object(ops.Target, "backup", fake_backup):
            rc, out = self.run_flash(chip, ["--backup-before", backup, "--retry", str(retry)])
        with open(backup, "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
        return rc, out, backup, calls, sha

    @staticmethod
    def sha_of(chip):
        return hashlib.sha256(repr(sorted(chip.mem.items())).encode()).hexdigest()

    def test_backup_file_is_named_once_it_was_written(self):  # retry 0: backup, then the write fails
        chip = FailingAk("WriteProgmem")
        before = self.sha_of(chip)
        rc, out, backup, calls, sha = self.run_with_backup(chip)
        self.assertEqual(rc, 3)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sha, before)
        self.assertIn(backup, out.split("[flash] flash: ERASED")[1])
        self.assertIn("manual, not checked by this tool", out)

    def test_retry_keeps_the_first_backup_when_every_attempt_fails(self):  # review P1-1
        chip = FailingAk("WriteProgmem", always=True)
        chip.mem[0x800100] = b"\xAA" * 16  # the old image: the erase removes it, the backup must keep it
        before = self.sha_of(chip)
        rc, out, backup, calls, sha = self.run_with_backup(chip, retry=1)
        self.assertEqual(rc, 3)
        self.assertEqual(len(calls), 1)  # attempt 2 did not read the erased flash over the backup
        self.assertEqual(sha, before)
        self.assertNotEqual(self.sha_of(chip), before)  # (the chip really was changed)
        self.assertIn(f"[flash] backup kept from the first attempt: {backup} (not read again)", out)
        second = out.split("[flash] attempt 2:")[1]
        self.assertIn("[flash] flash: ERASED and NOT (fully) written", second)
        self.assertIn(backup, second.split("[flash] flash: ERASED")[1])

    def test_retry_keeps_the_first_backup_when_attempt_2_succeeds(self):
        chip = FailingAk("WriteProgmem")
        before = self.sha_of(chip)
        rc, out, backup, calls, sha = self.run_with_backup(chip, retry=1)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sha, before)
        self.assertIn("[flash] backup kept from the first attempt", out)

    def test_failed_backup_says_nothing_changed(self):
        chip = ak.FakeChip()
        with mock.patch.object(ops.Target, "backup", side_effect=Gen4Error("fake: read failed")):
            rc, out = self.run_flash(chip, ["--backup-before", os.path.join(self.dir, "b.hex")])
        self.assertEqual(rc, 3)
        self.assertIn("[flash] flash: not changed by this attempt (nothing was erased or written)", out)
        self.assertNotIn("EraseChip", [c[0] for c in chip.calls])  # no erase after a failed backup
        self.assertNotIn("b.hex", out.split("[flash] flash:")[1])   # an unfinished backup is not offered

    def test_later_attempt_failing_before_its_erase_still_says_the_flash_was_changed(self):  # review P1-1
        chip = FailingAk(["WriteProgmem", "GetDeviceID"])  # attempt 1: after the erase; attempt 2: identify
        rc, out = self.run_flash(chip, ["--retry", "1"])
        self.assertEqual(rc, 3)
        second = out.split("[flash] attempt 2:")[1]
        self.assertIn("not changed by this attempt", second)
        self.assertIn("an earlier attempt of this command may have erased or written it", second)
        self.assertIn("Flash again", second)
        self.assertLess(second.index("[flash] flash:"), second.index("[flash] failed:"))

    def test_later_fast_attempt_refused_in_program_still_says_the_flash_was_changed(self):
        # attempt 1 (--fast) erases its page and fails the write; attempt 2 fails in program()'s config read,
        # before its own erase: its own state is "untouched", the line must still name attempt 1's change.
        chip = FailingAk(["WriteProgmem", "ReadProgmem"])
        chip.mem[0x7F3010] = b"\xDF\x7F\xFF\xFF" + b"\xFF" * 12
        rc, out = self.run_flash(chip, ["--fast", "--retry", "1"])
        self.assertEqual(rc, 3)
        second = out.split("[flash] attempt 2:")[1]
        self.assertIn("[flash] target", second)  # (it got as far as program())
        self.assertIn("not changed by this attempt (nothing was erased or written), but an earlier attempt", second)

    def run_flash_cleanup_fails(self, chip, extra=(), then=None):
        """flash where the first PKOB4 close (USB cleanup) after a good attempt raises; `then`: the names
        the chip fails afterwards (FailingAk.at), e.g. to make attempt 2 fail before its erase."""
        class Tool:
            n = 0

            def __enter__(self):
                return chip

            def __exit__(self, et, ev, tb):
                Tool.n += 1
                if et is None and Tool.n == 1:
                    if then:
                        chip.at = list(then)
                    raise Gen4Error("fake: release_interface failed")
        out = io.StringIO()
        with mock.patch.object(ops, "open_tool", side_effect=lambda *_: Tool()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = cli.flash_main(["--serial", "S", "--hex", self.hex, *extra])
        return rc, out.getvalue()

    def test_cleanup_failure_after_a_good_flash_says_it_is_verified(self):  # review P2-2
        rc, out = self.run_flash_cleanup_fails(FailingAk([]))
        self.assertEqual(rc, 3)
        line = out.index("[flash] flash: new image written and verified. The error came after programming")
        self.assertLess(line, out.index("[flash] failed: Gen4Error: fake: release_interface failed"))
        self.assertIn("whether the target runs is not known", out)

    def test_retry_after_a_cleanup_failure_says_the_flash_was_changed(self):  # review P2-2
        rc, out = self.run_flash_cleanup_fails(FailingAk([]), ["--retry", "1"], then=["GetDeviceID"])
        self.assertEqual(rc, 3)
        second = out.split("[flash] attempt 2:")[1]
        self.assertIn("not changed by this attempt (nothing was erased or written), but an earlier attempt of this "
                      "command may have erased or written it", second)

    def test_fast_config_only_good_then_cleanup_failure_counts_as_no_change(self):
        chip = FailingAk([])
        chip.mem[0x7F3010] = b"\xDF\x7F\xFF\xFF" + b"\xFF" * 12  # the config word already matches
        h = IntelHex()
        h.puts(0x7F3010, b"\xDF\x7F\xFF\xFF")
        h.write_hex_file(self.hex)
        rc, out = self.run_flash_cleanup_fails(chip, ["--fast", "--retry", "1"], then=["GetDeviceID"])
        self.assertEqual(rc, 3)
        first, second = out.split("[flash] attempt 2:")
        self.assertIn("not changed by this attempt (nothing needed erasing or writing; the HEX verified)", first)
        self.assertNotIn("written and verified", first)
        self.assertNotIn("earlier attempt", second)
        self.assertNotIn("[flash] flash:", second)

    def test_untouched_attempts_never_mention_an_earlier_change(self):
        chip = FailingAk(["GetDeviceID", "GetDeviceID"])
        rc, out = self.run_flash(chip, ["--retry", "1"])
        self.assertEqual(rc, 3)
        self.assertNotIn("earlier attempt", out)
        self.assertNotIn("[flash] flash:", out)  # stopped before the flash was even considered

    def test_a_good_flash_prints_no_state_line(self):
        rc, out = self.run_flash(ak.FakeChip())
        self.assertEqual(rc, 0)
        self.assertNotIn("[flash] flash:", out)


if __name__ == "__main__":
    unittest.main()
