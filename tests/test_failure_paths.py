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

from pkob4 import cli, gen4, ops  # noqa: E402
from pkob4.gen4 import Gen4Error, ReleaseError  # noqa: E402

NAMES = ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
         "EraseChip", "EraseProgmemRange", "WriteProgmem", "WriteProgmemWords")
SCR = {k: k.encode() for k in NAMES}
DEV = {0xA77C: {"name": "DSPIC33AK512MPS512", "code": [(0x800000, 0x880000)], "config": [(0x7F3000, 0x7F3800)]}}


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


def patched(identical=("dsPIC33AK512MPS512",)):
    return [mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, list(identical), "fake")),
            mock.patch.object(ops.packs, "load_devices", return_value=DEV)]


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

    def test_leave_error_does_not_mask_the_original_exception(self):
        pk = FakePk(fail={"ExitTMOD": usb.core.USBError("gone")})
        with self.assertRaisesRegex(ValueError, "original"):
            with ops.Target(pk):
                raise ValueError("original")

    def test_held_in_reset_when_release_false(self):
        pk = FakePk()
        with ops.Target(pk, release=False):
            pass
        self.assertEqual(pk.calls[-1], "ExitTMOD")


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

    def test_missing_hex_is_2(self):  # review P2-3 (old exit 2)
        self.assertEqual(self.run_cli(cli.flash_main, ["--serial", "S", "--hex", "/no/such.hex"])[0], 2)

    def test_reset_device_mismatch_is_checked_and_fails(self):  # review P2-2
        rc, out, _ = self.run_cli(cli.reset_main, ["--serial", "S", "--device", "33AK1024MPS614", "--retry", "0"],
                                  FakePk())
        self.assertEqual(rc, 3)
        self.assertIn("device mismatch", out)

    def test_reset_device_match_is_ok_and_releases(self):
        pk = FakePk()
        self.assertEqual(self.run_cli(cli.reset_main, ["--serial", "S", "--device", "33AK512MPS512"], pk)[0], 0)
        self.assertEqual(pk.calls[-1], "ReleaseMCLR")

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
