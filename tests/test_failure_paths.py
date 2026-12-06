"""Failure-path and exit-code tests with a fake PKOB4 -- no hardware, no USB.

run:  python -m unittest discover -s tests -v
"""
import contextlib
import io
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import usb.core  # noqa: E402
from intelhex import IntelHex  # noqa: E402

from pkob4 import cli, gen4, ops, packs  # noqa: E402
from pkob4.gen4 import Gen4Error, ReleaseError  # noqa: E402

NAMES = ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
         "EraseChip", "EraseProgmemRange", "WriteProgmem", "WriteProgmemWords")
SCR = {k: k.encode() for k in NAMES}
DEV = {0xA77C: {"name": "DSPIC33AK512MPS512", "code": [(0x800000, 0x880000)], "config": [(0x7F3000, 0x7F3800)]}}
# Same shape as the real DFP data (checked against the installed dsPIC33AK DFPs): a 4-byte reset sector,
# the 0x800004-0x801000 VECTOR sector (real image data lives there), code from 0x801000, overlapping code
# sectors on the AK1024 parts, config in adjacent pieces with gaps, and PART2 code at 0xC0xxxx.
REAL = {0xA77C: {"name": "DSPIC33AK512MPS512",
                 "code": [(0x801000, 0x880000), (0x801000, 0x900000), (0xC01000, 0xC80000),
                          (0x800000, 0x800004), (0xC00000, 0xC00004),
                          (0x800004, 0x801000), (0xC00004, 0xC01000)],
                 "config": [(0x7F3000, 0x7F3800), (0x7F3800, 0x7F4000), (0x7F4000, 0x7F40D0),
                            (0x7F40D0, 0x7F40D4), (0x7F4800, 0x7F48D0)]}}


class FakePk:
    """Stands in for gen4.Pkob4 (context manager + the methods ops/cli use)."""

    def __init__(self, fail=None, devid=0xA77C):
        self.fail, self.devid, self.calls = fail or {}, devid, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fw_info(self):
        return {"app": "000000", "serial": "FAKE"}

    def target_vdd_mv(self):
        return 3300

    def script(self, what, scr, params=b"", kind=0, data_len=0):
        self.calls.append(what)
        if what in self.fail:
            raise self.fail[what]
        if what == "GetDeviceID":
            return b"\0" * 24 + struct.pack("<I", self.devid)
        return b"\0" * 64

    # data-session scripts are recorded too, so a test can prove nothing was erased or written
    def upload(self, what, scr, params, n):
        self.calls.append(what)
        return b"\xFF" * n

    def download(self, what, scr, params, data):
        self.calls.append(what)


AK_TWO = ["dsPIC33AK512MPS512", "dsPIC33AK1024MPS614"]  # a --device that the tool pack supports but is not the chip


def patched(identical=("dsPIC33AK512MPS512",), dev=DEV):
    return [mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, list(identical), "fake")),
            mock.patch.object(ops.packs, "load_devices", return_value=dev)]


class Base(unittest.TestCase):
    def setUp(self):
        for p in patched():
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, fn, argv, pk=None):
        out, err = io.StringIO(), io.StringIO()
        ctx = [mock.patch.object(ops, "open_tool", return_value=pk)] if pk else []
        with contextlib.ExitStack() as st, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for c in ctx:
                st.enter_context(c)
            rc = fn(argv)
        return rc, out.getvalue(), err.getvalue()


class TargetEntry(Base):
    def test_failure_after_icsp_entry_still_leaves_icsp(self):  # review P1-1
        pk = FakePk(fail={"GetDeviceID": Gen4Error("boom")})
        with self.assertRaises(Gen4Error):
            ops.Target(pk).__enter__()
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])

    def test_unsupported_device_leaves_icsp(self):
        for p in patched(identical=("dsPIC33AK1024MPS614",)):
            p.start()
            self.addCleanup(p.stop)
        pk = FakePk()
        with self.assertRaisesRegex(Gen4Error, "not supported"):
            ops.Target(pk).__enter__()
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])

    def test_exit_failure_is_recorded_and_release_still_attempted(self):
        pk = FakePk(fail={"ExitTMOD": usb.core.USBError("gone")})
        t = ops.Target(pk)
        with t:
            pass
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])
        self.assertIsInstance(t.leave_error, ReleaseError)

    def test_failed_leave_while_handling_an_error_is_a_release_error_that_quotes_it(self):
        # review round 3, P1-3: the target may be held in reset, which outranks the original error and
        # must not look like an ordinary (retryable) failure -- but what went wrong first stays visible.
        pk = FakePk(fail={"ExitTMOD": usb.core.USBError("gone")})
        with self.assertRaises(ReleaseError) as cm:
            with ops.Target(pk):
                raise ValueError("original")
        self.assertIsInstance(cm.exception.__cause__, ValueError)
        self.assertIn("ValueError: original", str(cm.exception))
        self.assertIn("stuck in reset", str(cm.exception))

    def test_a_clean_leave_keeps_the_original_exception_unchanged(self):
        pk = FakePk()
        with self.assertRaisesRegex(ValueError, "^original$"):
            with ops.Target(pk):
                raise ValueError("original")

    def test_keyboard_interrupt_is_never_converted(self):
        pk = FakePk(fail={"ExitTMOD": usb.core.USBError("gone")})
        with self.assertRaises(KeyboardInterrupt):
            with ops.Target(pk):
                raise KeyboardInterrupt
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])  # still left ICSP

    def test_held_in_reset_when_release_false(self):
        pk = FakePk()
        with ops.Target(pk, release=False):
            pass
        self.assertEqual(pk.calls[-1], "ExitTMOD")

    def test_lost_enter_tmod_reply_still_leaves_icsp(self):  # review round 2, P1-1
        # The PKOB4 may have executed EnterTMOD_LV (MCLR low) although the USB reply never arrived.
        pk = FakePk(fail={"EnterTMOD_LV": usb.core.USBTimeoutError("no reply")})
        t = ops.Target(pk)
        with self.assertRaises(usb.core.USBTimeoutError):
            t.__enter__()
        self.assertEqual(pk.calls[-3:], ["EnterTMOD_LV", "ExitTMOD", "ReleaseMCLR"])
        self.assertFalse(t.in_tmod)

    def test_lost_enter_tmod_reply_with_dead_usb_is_a_release_error_that_quotes_the_timeout(self):
        pk = FakePk(fail={"EnterTMOD_LV": usb.core.USBTimeoutError("no reply"),
                          "ExitTMOD": usb.core.USBError("gone"), "ReleaseMCLR": usb.core.USBError("gone")})
        t = ops.Target(pk)
        with self.assertRaises(ReleaseError) as cm:  # review round 3, P1-3: not an ordinary failure
            t.__enter__()
        self.assertEqual(pk.calls[-3:], ["EnterTMOD_LV", "ExitTMOD", "ReleaseMCLR"])  # both still tried
        self.assertIsInstance(cm.exception.__cause__, usb.core.USBTimeoutError)  # original error kept
        self.assertIn("no reply", str(cm.exception))
        self.assertIsInstance(t.leave_error, ReleaseError)

    def test_failure_before_enter_tmod_does_not_touch_icsp(self):
        pk = FakePk(fail={"SetSpeedFromDevice": Gen4Error("boom")})
        with self.assertRaises(Gen4Error):
            ops.Target(pk).__enter__()
        self.assertNotIn("ExitTMOD", pk.calls)
        self.assertNotIn("ReleaseMCLR", pk.calls)


class ImageValidation(unittest.TestCase):
    """review round 2, P1-3: a HEX outside the DFP memory map must be refused BEFORE any erase."""

    def setUp(self):
        for p in patched(dev=REAL):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def hexof(*segs):
        h = IntelHex()
        for addr, n in segs:
            h.puts(addr, b"\x5A" * n)
        return h

    def entered(self):
        pk = FakePk()
        t = ops.Target(pk)
        t.__enter__()
        return pk, t

    def test_real_layout_is_accepted_and_split_into_program_and_config(self):
        _, t = self.entered()
        prog, conf = t.classify(self.hexof(
            (0x800000, 0x6300),       # what a real image looks like: ONE segment over reset+vector+code
            (0x87FFF0, 0x10),         # ends exactly at a sector end
            (0x8FFFF0, 0x10),         # only inside the second (overlapping) AK1024-style sector
            (0xC00000, 0x1100),       # PART2: reset + vector + code, whatever the DFP declares
            (0x7F40CC, 8),            # spans two ADJACENT config pieces (0x7F40D0 boundary)
            (0x7F3000, 0x10)))
        self.assertEqual(prog, [(0x800000, 0x806300), (0x87FFF0, 0x880000), (0x8FFFF0, 0x900000),
                                (0xC00000, 0xC01100)])
        self.assertEqual(conf, [(0x7F3000, 0x7F3010), (0x7F40CC, 0x7F40D4)])

    def test_each_kind_of_stray_address_is_refused(self):
        _, t = self.entered()
        for what, seg in (("address 0", (0x000000, 4)),
                          ("below the config area", (0x7F2BE0, 16)),     # the UDID / OTP zone
                          ("straddles the code end", (0x8FFFFC, 8)),
                          ("between code and PART2", (0xA00000, 4)),
                          ("config gap", (0x7F40D4, 4)),
                          ("straddles the config end", (0x7F48CC, 8)),
                          ("beyond everything", (0xFFFFF0, 4))):
            with self.subTest(what):
                with self.assertRaisesRegex(Gen4Error, "nothing was erased or written"):
                    t.classify(self.hexof(seg))

    def test_bad_image_never_erases_or_writes_full_or_fast(self):
        for full in (True, False):
            for segs in (((0x000000, 0x1000),),                      # the reviewer's reproduction
                         ((0x801000, 0x100), (0x000000, 4))):         # one bad segment among good ones
                with self.subTest(full=full, segs=segs):
                    pk, t = self.entered()
                    before = len(pk.calls)
                    with self.assertRaisesRegex(Gen4Error, "outside"):
                        t.program(self.hexof(*segs), full=full, log=lambda s: None)
                    self.assertEqual(pk.calls[before:], [])  # no ReadProgmem, no Erase*, no Write*

    def test_empty_image_is_refused_before_any_erase_full_or_fast(self):  # review round 3, P1-1
        # (IntelHex() with no data records, e.g. a HEX that holds only the EOF record)
        for full in (True, False):
            with self.subTest(full=full):
                pk, t = self.entered()
                before = len(pk.calls)
                with self.assertRaisesRegex(Gen4Error, "no data: nothing was erased or written"):
                    t.program(IntelHex(), full=full, log=lambda s: None)
                self.assertEqual(pk.calls[before:], [])  # no EraseChip, no ReadProgmem, nothing

    def test_empty_image_classify_is_refused_too(self):
        _, t = self.entered()
        with self.assertRaisesRegex(Gen4Error, "no data"):
            t.classify(IntelHex())

    def test_unknown_device_cannot_classify(self):
        pk = FakePk(devid=0x1234)
        t = ops.Target(pk)
        t.__enter__()
        with self.assertRaisesRegex(Gen4Error, "not in the installed DFPs"):
            t.classify(self.hexof((0x801000, 4)))


class PulseReset(unittest.TestCase):
    """review round 3, P1-2: MCLR release is owed from the moment HoldMCLR is SENT."""

    def test_good_pulse(self):
        pk = FakePk()
        with mock.patch.object(ops.time, "sleep"):
            ops.pulse_reset(pk)
        self.assertEqual(pk.calls, ["HoldMCLR", "ReleaseMCLR"])

    def test_lost_hold_reply_still_releases_and_keeps_the_original_error(self):
        pk = FakePk(fail={"HoldMCLR": usb.core.USBTimeoutError("no reply")})
        with mock.patch.object(ops.time, "sleep"):
            with self.assertRaises(usb.core.USBTimeoutError):
                ops.pulse_reset(pk)
        self.assertEqual(pk.calls, ["HoldMCLR", "ReleaseMCLR"])

    def test_lost_hold_reply_and_failed_release_is_a_release_error_quoting_the_first(self):
        pk = FakePk(fail={"HoldMCLR": usb.core.USBTimeoutError("no reply"), "ReleaseMCLR": usb.core.USBError("gone")})
        with mock.patch.object(ops.time, "sleep"):
            with self.assertRaises(ReleaseError) as cm:
                ops.pulse_reset(pk)
        self.assertIsInstance(cm.exception.__cause__, usb.core.USBTimeoutError)
        self.assertIn("no reply", str(cm.exception))
        self.assertIn("stuck in reset", str(cm.exception))

    def test_interrupt_while_held_still_releases(self):
        pk = FakePk()
        with mock.patch.object(ops.time, "sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ops.pulse_reset(pk)
        self.assertEqual(pk.calls, ["HoldMCLR", "ReleaseMCLR"])

    def test_release_failure_after_a_good_hold_is_a_release_error(self):
        pk = FakePk(fail={"ReleaseMCLR": usb.core.USBError("gone")})
        with mock.patch.object(ops.time, "sleep"):
            with self.assertRaises(ReleaseError):
                ops.pulse_reset(pk)
        self.assertEqual(pk.calls, ["HoldMCLR", "ReleaseMCLR"])  # tried once, not twice


class DataSession(unittest.TestCase):
    def make(self):
        pk = gen4.Pkob4("X")
        pk.dev = mock.Mock()
        self.sent = []
        pk._w = lambda ep, d: self.sent.append((ep, bytes(d)))
        pk._r = lambda ep, n=512: bytes([0x0D]) + b"\0" * 511
        return pk

    def done_sent(self):
        return any(len(d) >= 4 and struct.unpack_from("<I", d)[0] == gen4.SCR_DONE for _, d in self.sent)

    def test_download_data_timeout_ends_the_session(self):  # review P1-2
        pk = self.make()
        pk.dev.write.side_effect = usb.core.USBTimeoutError("timeout")
        with self.assertRaises(usb.core.USBTimeoutError):
            pk.download("W", b"s", b"p", b"d" * 10)
        self.assertTrue(self.done_sent())

    def test_download_status_failure_ends_the_session(self):
        pk = self.make()
        pk.status = mock.Mock(side_effect=usb.core.USBTimeoutError("timeout"))
        with self.assertRaises(usb.core.USBTimeoutError):
            pk.download("W", b"s", b"p", b"d" * 10)
        self.assertTrue(self.done_sent())

    def test_upload_read_failure_ends_the_session(self):
        pk = self.make()
        calls = []

        def r(ep, n=512):
            calls.append(ep)
            if ep == gen4.EP_DATA_IN:
                raise usb.core.USBTimeoutError("timeout")
            return bytes([0x0D]) + b"\0" * 511
        pk._r = r
        with self.assertRaises(usb.core.USBTimeoutError):
            pk.upload("R", b"s", b"p", 16)
        self.assertTrue(self.done_sent())

    def test_abort_session_never_raises(self):
        pk = self.make()
        pk._w = mock.Mock(side_effect=usb.core.USBError("dead"))
        pk.abort_session()


class ExitCodes(Base):
    def tmp_hex(self):
        h = IntelHex()
        h.puts(0x800000, b"\x01\x02\x03\x04")
        f = tempfile.NamedTemporaryFile(suffix=".hex", delete=False)
        f.close()
        h.write_hex_file(f.name)
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_list_with_no_board_is_3(self):  # review P2-3 (old exit 3)
        with mock.patch("pkob4.gen4.list_serials", return_value=[]):
            self.assertEqual(self.run_cli(cli.reset_main, ["--list"])[0], 3)

    def test_probe_needs_serial(self):
        with mock.patch("pkob4.gen4.list_serials", return_value=["A", "B"]):
            self.assertEqual(self.run_cli(cli.reset_main, ["--list", "--probe"])[0], 1)

    def test_probe_unknown_serial_is_3(self):
        with mock.patch("pkob4.gen4.list_serials", return_value=["A"]):
            self.assertEqual(self.run_cli(cli.reset_main, ["--list", "--probe", "--serial", "ZZZ"])[0], 3)

    def test_probe_all_failing_is_3_and_one_ok_is_0(self):
        with mock.patch("pkob4.gen4.list_serials", return_value=["A", "B"]):
            with mock.patch.object(ops, "open_tool", side_effect=LookupError("nope")):
                self.assertEqual(self.run_cli(cli.reset_main, ["--list", "--probe", "--probe-all"])[0], 3)
            pks = {"A": FakePk(fail={"GetDeviceID": Gen4Error("x")}), "B": FakePk()}
            with mock.patch.object(ops, "open_tool", side_effect=lambda s: pks[s]):
                rc, out, _ = self.run_cli(cli.reset_main, ["--list", "--probe", "--probe-all"])
            self.assertEqual(rc, 0)
            self.assertIn("probe failed", out)
            self.assertIn("dsPIC33AK512MPS512   Device Id 0xa77c", out)  # name normalised to the scripts' spelling

    def probe(self, pks, argv_serial):
        with mock.patch("pkob4.gen4.list_serials", return_value=list(pks)):
            with mock.patch.object(ops, "open_tool", side_effect=lambda s: pks[s]):
                return self.run_cli(cli.reset_main, ["--list", "--probe", "--serial", argv_serial])

    def test_probe_release_failure_is_6(self):  # review round 2, P1-2
        rc, out, _ = self.probe({"A": FakePk(fail={"ReleaseMCLR": usb.core.USBError("gone")})}, "A")
        self.assertEqual(rc, 6)
        self.assertIn("stuck in reset", out)

    def test_probe_one_stuck_board_outranks_the_ones_that_read_fine(self):
        pks = {"A": FakePk(), "B": FakePk(fail={"ReleaseMCLR": usb.core.USBError("gone")}), "C": FakePk()}
        rc, out, _ = self.probe(pks, "A,B,C")
        self.assertEqual(rc, 6)
        self.assertEqual(out.count("Device Id 0xa77c"), 3)  # all three were still probed and reported

    def test_probe_clean_release_is_still_0(self):
        self.assertEqual(self.probe({"A": FakePk()}, "A")[0], 0)

    def test_probe_device_picks_the_family_and_a_refused_name_touches_no_board(self):
        def run(dev):
            with mock.patch("pkob4.gen4.list_serials", return_value=["A"]), \
                    mock.patch.object(ops, "open_tool") as op, \
                    mock.patch.object(ops, "make_target", side_effect=RuntimeError("stop")) as mt,                     mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, ["dsPIC33CK1024MP710"], "fake")):
                rc = self.run_cli(cli.reset_main, ["--list", "--probe", "--serial", "A", "--device", dev])[0]
            return rc, op, mt
        rc, op, mt = run("dsPIC33CK256MC005")
        self.assertEqual(rc, 1)
        op.assert_not_called()
        rc, op, mt = run("dsPIC33CK1024MP710")
        self.assertIs(mt.call_args.args[1], packs.CK)

    def test_flash_with_a_refused_device_is_1_before_the_tool_is_opened(self):
        with tempfile.NamedTemporaryFile("w", suffix=".hex", delete=False) as fh:
            fh.write(":00000001FF\n")
        try:
            for dev in ("dsPIC33CK64MC105", "dsPIC33CH512MP508"):
                with self.subTest(device=dev), mock.patch.object(ops, "open_tool") as op, \
                        mock.patch.object(cli, "_deps"):
                    rc, _, err = self.run_cli(cli.main, ["flash", "--serial", "S", "--hex", fh.name, "--device", dev])
                    self.assertEqual(rc, 1, err)
                    self.assertIn(dev, err)
                    op.assert_not_called()
        finally:
            os.unlink(fh.name)

    def test_negative_or_non_numeric_retry_is_1_for_every_tool(self):  # review round 2, P2-4
        hexf = self.tmp_hex()
        opened = []
        with mock.patch.object(ops, "open_tool", side_effect=lambda s: opened.append(s)):
            for tool, extra in (("reset", []), ("udid", []), ("flash", ["--hex", hexf])):
                for bad in ("-1", "-5", "abc", "1.5"):
                    with self.subTest(tool=tool, retry=bad):
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main([tool, "--serial", "S", "--retry", bad, *extra])
                        self.assertEqual(rc, 1)
                        self.assertIn("--retry", err.getvalue())
        self.assertEqual(opened, [])  # rejected during argument parsing: no PKOB4 was touched

    def test_removed_or_unknown_option_is_1_and_touches_nothing(self):
        # The Java options were accepted as no-ops until 2026-12-05. They are gone now, and an old
        # caller that still passes one must fail loudly, not reset or flash a board without asking.
        hexf = self.tmp_hex()
        opened = []
        with mock.patch.object(ops, "open_tool", side_effect=lambda s: opened.append(s)):
            for tool, extra in (("reset", []), ("udid", []), ("flash", ["--hex", hexf])):
                for bad in ("--clean-java", "--check-java", "--shutdown-boost", "--no-such-option"):
                    with self.subTest(tool=tool, option=bad):
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main([tool, "--serial", "S", bad, *extra])
                        self.assertEqual(rc, 1)
                        self.assertIn(bad, err.getvalue())
        self.assertEqual(opened, [])

    def test_abbreviated_option_is_1_and_touches_nothing(self):
        # argparse expands an unambiguous prefix by default (--verb -> --verbose). allow_abbrev=False
        # turns that off, so only an option spelt out in full is accepted.
        hexf = self.tmp_hex()
        opened = []
        cases = (("reset", [], ("--verb", "--dry", "--ser")),
                 ("udid", [], ("--verb", "--dev", "--ser")),
                 ("flash", ["--hex", hexf], ("--verb", "--fas", "--reset-after", "--backup")))
        with mock.patch.object(ops, "open_tool", side_effect=lambda s: opened.append(s)):
            for tool, extra, abbrevs in cases:
                for bad in abbrevs:
                    with self.subTest(tool=tool, option=bad):
                        argv = [tool, "--serial", "S", *extra, bad]
                        if bad in ("--ser", "--dev", "--backup"):
                            argv.append("X")  # these take a value; give one so only the spelling is wrong
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main(argv)
                        self.assertEqual(rc, 1)
                        self.assertIn(bad, err.getvalue())
        self.assertEqual(opened, [])

    def test_retry_zero_is_valid_and_runs_once(self):
        opened = []

        def opener(s):
            opened.append(s)
            raise Gen4Error("transient")
        with mock.patch.object(ops, "open_tool", side_effect=opener):
            rc = self.run_cli(cli.reset_main, ["--serial", "S", "--retry", "0"])[0]
        self.assertEqual((rc, len(opened)), (3, 1))

    def test_missing_hex_is_2(self):  # review P2-3 (old exit 2)
        self.assertEqual(self.run_cli(cli.flash_main, ["--serial", "S", "--hex", "/no/such.hex"])[0], 2)

    def test_flash_completes_when_stdout_is_a_closed_pipe(self):
        """12-01: `flash_pkob4 ... | Select-Object -First 2` closed the pipe, print() raised OSError(22)
        after the erase, and the run died before the write (chip left blank, restored from a backup)."""
        class Dead:
            def write(self, s):
                raise OSError(22, "Invalid argument")

            def flush(self):
                raise OSError(22, "Invalid argument")
        done = []

        def prog(self_, h, full=True, log=print):
            log("erase")  # the print that used to abort the flash between erase and write
            done.append("written")
        with mock.patch.object(ops.Target, "program", prog), mock.patch.object(ops, "open_tool", return_value=FakePk()), \
                mock.patch.object(sys, "stdout", Dead()), mock.patch.object(sys, "stderr", Dead()):
            rc = cli.main(["flash", "--serial", "S", "--hex", self.tmp_hex()])
        self.assertEqual((rc, done), (0, ["written"]))

    # --device policy (owner decision 2026-12-01): reset needs no device, flash/udid keep an opt-in guard.
    def test_reset_ignores_device_and_is_a_plain_mclr_pulse(self):
        for dev in ("33AK1024MPS614", "33AK512MPS512", "garbage"):
            with self.subTest(device=dev):
                pk = FakePk()
                rc, out, _ = self.run_cli(cli.reset_main, ["--serial", "S", "--device", dev, "--retry", "0"], pk)
                self.assertEqual(rc, 0)
                self.assertEqual(pk.calls, ["HoldMCLR", "ReleaseMCLR"])  # no ICSP entry, no Device ID read
                self.assertIn("is not checked", out)

    def test_reset_without_device_says_nothing_about_it(self):
        pk = FakePk()
        rc, out, _ = self.run_cli(cli.reset_main, ["--serial", "S"], pk)
        self.assertEqual((rc, pk.calls), (0, ["HoldMCLR", "ReleaseMCLR"]))
        self.assertNotIn("--device", out)

    def test_flash_auto_detects_when_device_is_omitted(self):
        with mock.patch.object(ops.Target, "program") as prog:
            rc, out, _ = self.run_cli(cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex()], FakePk())
        self.assertEqual((rc, prog.call_count), (0, 1))
        self.assertIn("dsPIC33AK512MPS512", out)
        self.assertIn("auto-detected from the Device ID", out)

    def test_flash_device_guard_match_in_either_spelling(self):
        for dev in ("dsPIC33AK512MPS512", "33AK512MPS512", "33ak512mps512"):
            with self.subTest(device=dev), mock.patch.object(ops.Target, "program") as prog:
                rc, out, _ = self.run_cli(cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex(), "--device", dev],
                                          FakePk())
                self.assertEqual((rc, prog.call_count), (0, 1))
                self.assertIn(f"matches --device {dev}", out)

    def test_flash_device_mismatch_refuses_before_the_chip_is_touched_and_lets_it_run(self):
        pk = FakePk()
        with mock.patch.object(ops.Target, "program") as prog, mock.patch.object(ops.Target, "backup") as bk,                 mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, AK_TWO, "fake")):
            rc, out, _ = self.run_cli(cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex(),
                                                       "--device", "33AK1024MPS614", "--backup-before", "x.hex"], pk)
        self.assertEqual(rc, 3)
        self.assertEqual((prog.call_count, bk.call_count), (0, 0))
        self.assertIn("device mismatch", out)
        self.assertIn("omit --device to auto-detect", out)
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])  # nothing was erased: the old image runs again

    def test_udid_device_guard_mismatch_is_3_and_match_is_ok(self):
        with mock.patch.object(ops.Target, "udid", return_value=(1, 2, 3, 4)),                 mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, AK_TWO, "fake")):
            rc, out, _ = self.run_cli(cli.udid_main, ["--serial", "S", "--device", "33AK1024MPS614", "--retry", "0"],
                                      FakePk())
            self.assertEqual(rc, 3)
            rc, out, _ = self.run_cli(cli.udid_main, ["--serial", "S", "--device", "33AK512MPS512"], FakePk())
            self.assertEqual(rc, 0)
            self.assertIn("UDID128=", out)

    def test_flash_with_an_empty_hex_fails_without_touching_the_board(self):  # review round 3, P1-1
        f = tempfile.NamedTemporaryFile(suffix=".hex", delete=False)
        f.write(b":00000001FF\n")  # a valid HEX that holds only the end-of-file record
        f.close()
        self.addCleanup(os.unlink, f.name)
        opened = []
        with mock.patch.object(ops, "open_tool", side_effect=lambda s: opened.append(s)):
            rc, out, _ = self.run_cli(cli.flash_main, ["--serial", "S", "--hex", f.name, "--retry", "2"])
        self.assertEqual(rc, 3)
        self.assertEqual(opened, [])  # no PKOB4 opened, so the target was not even reset
        self.assertIn("contains no data", out)

    def test_cleanup_failure_after_a_lost_enter_tmod_reply_is_6_and_not_retried(self):  # review round 3, P1-3
        dead = {"EnterTMOD_LV": usb.core.USBTimeoutError("no reply"),
                "ExitTMOD": usb.core.USBError("gone"), "ReleaseMCLR": usb.core.USBError("gone")}
        for fn, argv in ((cli.udid_main, ["--serial", "S"]),
                         (cli.udid_main, ["--serial", "S", "--verbose"]),
                         (cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex(), "--retry", "2"])):
            with self.subTest(fn=fn.__name__, argv=argv):
                pk = FakePk(fail=dead)
                rc, out, err = self.run_cli(fn, argv, pk)
                self.assertEqual(rc, 6)
                self.assertEqual(pk.calls.count("EnterTMOD_LV"), 1)  # NOT retried on a target that may be stuck
                self.assertIn("no reply", out + err)  # the original error is still reported
                self.assertIn("stuck in reset", out + err)

    def test_cleanup_ok_after_a_lost_enter_tmod_reply_is_an_ordinary_retryable_failure(self):
        pk = FakePk(fail={"EnterTMOD_LV": usb.core.USBTimeoutError("no reply")})
        rc, _, _ = self.run_cli(cli.udid_main, ["--serial", "S"], pk)  # default retry 1 -> 2 attempts
        self.assertEqual((rc, pk.calls.count("EnterTMOD_LV")), (3, 2))

    def test_flash_cleanup_failure_after_a_failed_program_is_6_and_not_retried(self):  # review round 3, P1-3
        pk = FakePk(fail={"ExitTMOD": usb.core.USBError("gone")})  # release=False (default): only ExitTMOD runs
        with mock.patch.object(ops.Target, "program", side_effect=Gen4Error("verify failed: 3 bytes differ")) as prog:
            rc, out, _ = self.run_cli(cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex(), "--retry", "2"], pk)
        self.assertEqual((rc, prog.call_count), (6, 1))
        self.assertIn("verify failed", out)

    def test_probe_enter_failure_with_failed_cleanup_counts_as_stuck(self):
        dead = {"EnterTMOD_LV": usb.core.USBTimeoutError("no reply"),
                "ExitTMOD": usb.core.USBError("gone"), "ReleaseMCLR": usb.core.USBError("gone")}
        rc, out, _ = self.probe({"A": FakePk(fail=dead), "B": FakePk()}, "A,B")
        self.assertEqual(rc, 6)
        self.assertIn("Device Id 0xa77c", out)  # B was still probed

    def test_reset_lost_hold_reply_with_ok_release_is_a_retryable_failure(self):  # review round 3, P1-2
        pk = FakePk(fail={"HoldMCLR": usb.core.USBTimeoutError("no reply")})
        with mock.patch.object(ops.time, "sleep"):
            rc, _, _ = self.run_cli(cli.reset_main, ["--serial", "S"], pk)  # default retry 1
        self.assertEqual(rc, 3)
        self.assertEqual(pk.calls, ["HoldMCLR", "ReleaseMCLR", "HoldMCLR", "ReleaseMCLR"])  # released after EACH

    def test_reset_lost_hold_reply_with_failed_release_is_6_and_not_retried(self):
        pk = FakePk(fail={"HoldMCLR": usb.core.USBTimeoutError("no reply"),
                          "ReleaseMCLR": usb.core.USBError("gone")})
        with mock.patch.object(ops.time, "sleep"):
            rc, out, _ = self.run_cli(cli.reset_main, ["--serial", "S"], pk)
        self.assertEqual(rc, 6)
        self.assertEqual(pk.calls.count("HoldMCLR"), 1)
        self.assertIn("no reply", out)

    def test_flash_release_failure_is_6_and_not_retried(self):  # review P2-1
        pk = FakePk(fail={"ReleaseMCLR": usb.core.USBError("gone")})
        with mock.patch.object(ops.Target, "program") as prog:
            rc, out, _ = self.run_cli(
                cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex(), "--reset-after-flash", "--retry", "2"], pk)
        self.assertEqual(rc, 6)
        self.assertEqual(prog.call_count, 1)  # the verified image is NOT written again
        self.assertIn("programmed and verified", out)

    def test_reset_release_failure_is_6(self):
        pk = FakePk(fail={"ReleaseMCLR": usb.core.USBError("gone")})
        with mock.patch.object(ops.time, "sleep"):
            self.assertEqual(self.run_cli(cli.reset_main, ["--serial", "S"], pk)[0], 6)

    def test_udid_release_failure_is_6_but_data_is_printed(self):
        pk = FakePk(fail={"ReleaseMCLR": usb.core.USBError("gone")})
        with mock.patch.object(ops.Target, "udid", return_value=(1, 2, 3, 4)):
            rc, out, err = self.run_cli(cli.udid_main, ["--serial", "S"], pk)
        self.assertEqual(rc, 6)
        self.assertIn("UDID128=00000004000000030000000200000001", out)
        self.assertIn("stuck in reset", err)

    def test_default_retry_counts(self):  # review P2-3: reset/udid 1, flash 0
        for fn, argv, expect in ((cli.reset_main, ["--serial", "S"], 2),
                                 (cli.udid_main, ["--serial", "S"], 2),
                                 (cli.flash_main, ["--serial", "S", "--hex", self.tmp_hex()], 1)):
            opened = []

            def opener(s, opened=opened):
                opened.append(s)
                raise Gen4Error("transient")
            with mock.patch.object(ops, "open_tool", side_effect=opener):
                rc, _, _ = self.run_cli(fn, argv)
            self.assertEqual((rc, len(opened)), (3, expect), fn.__name__)

    def test_not_found_is_2_and_not_retried(self):
        opened = []

        def opener(s):
            opened.append(s)
            raise LookupError("PKOB4 S not found")
        with mock.patch.object(ops, "open_tool", side_effect=opener):
            rc = self.run_cli(cli.reset_main, ["--serial", "S"])[0]
        self.assertEqual((rc, len(opened)), (2, 1))


if __name__ == "__main__":
    unittest.main()
