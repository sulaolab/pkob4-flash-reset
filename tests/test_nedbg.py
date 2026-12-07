"""nedbg (nEDBG / Curiosity Nano through pymcuprog) without a board: DFP parsing, HEX preparation
(FSIGN), argument handling and every failure path of flash / reset against a fake pymcuprog Backend.

run:  python -m unittest discover -s tests -v
(pymcuprog is not needed; the two tests that compare with the real pymcuprog / DFP skip without them)
"""
import contextlib
import glob
import io
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from intelhex import IntelHex  # noqa: E402

from nedbg import cli, hexprep, parts  # noqa: E402

PIC = """<edc:PIC edc:name="dsPIC33CK256MC005">
  <edc:Programming edc:erasepagesize="1024" edc:haschecksum="false" edc:memtech="ee" edc:pagesize="1024">
  <edc:ProgrammingRowSize edc:nzsize="1024" edc:progop="rowerase" edc:sizeunits="words"/>
  <edc:ProgrammingRowSize edc:nzsize="128" edc:progop="pgm" edc:sizeunits="words"/>
  </edc:Programming>
  <edc:DeviceIDSector edc:beginaddr="0xff0000" edc:endaddr="0xff0002" edc:mask="0xffff0000" edc:value="0xa2720000"/>
  <edc:WORMHoleSector edc:beginaddr="0x2bf00" edc:endaddr="0x2c000" edc:regionid="cfgmem"/>
  <edc:DCRDef edc:_addr="0x2bf14" edc:cname="FSIGN" edc:desc="FSIGN" edc:factorydefault="0xff7fff" edc:impl="0xffffff"/>
</edc:PIC>
"""
PIC_PATH = os.path.join("packs", "dsPIC33CK-MC_DFP", "1.11.412", "edc", "DSPIC33CK256MC005.PIC")
PART = parts.validate(parts.parse_pic(PIC, "dspic33ck256mc005", PIC_PATH, "scripts"))
SERIAL = "MC020162801RYN000270"
FSIGN_HEX = 0x2BF14 * 2


def write_hex(path, words):
    """words: {pc: 24-bit value} -> dsPIC HEX (4 bytes per word, phantom 0x00)."""
    ih = IntelHex()
    for pc, v in words.items():
        hexprep._put(ih, pc * 2, v)
    ih.write_hex_file(path)


class Rec:
    """A fake pymcuprog: the Backend records every call in `ops`; knobs say what goes wrong.

    real_flags=True makes the Backend keep connected_to_tool / session_active / programmer the way
    pymcuprog's does (and a pyedbglib-like transport whose handle can stay open); without it the
    Backend has no such attributes and the tool's own bookkeeping is used."""

    def __init__(self):
        self.ops = []
        self.tools = [SERIAL]
        self.dev_id = 0xA272
        self.verify = True
        self.fsign_back = 0xFF7FFF
        self.release_fails = False
        self.erase_fails = False
        self.erase_raises = None        # an exception instance raised by erase (e.g. KeyboardInterrupt())
        self.real_flags = False
        self.connect_fails = False      # True: fails after the HID handle was opened (real_flags)
        self.start_fails = None         # "early" (no device model yet) / "late" (device model built)
        self.fsign_read_fails = False
        self.write_fails = False
        self.stop_fails = False         # programmer.stop() of a partly started session
        self.end_fails = False
        self.disconnect_fails = False
        self.written = None
        self.backup = None
        self.hang = None                # an op name that never comes back until `unhang` is set
        self.unhang = threading.Event()
        self.slow = {}                  # op name -> seconds it takes (real time)
        rec = self

        def stall(op):
            if op in rec.slow:
                threading.Event().wait(rec.slow[op])
            if rec.hang == op:
                rec.unhang.wait(5)
                raise RuntimeError(f"{op}: unblocked by the test")

        class Tool:
            def __init__(self, sn):
                self.serial_number, self.product_string = sn, "nEDBG CMSIS-DAP"

        class Transport:  # pyedbglib's hid transport: disconnect() is a no-op unless connected
            connected = False

            def disconnect(self):
                if self.connected:
                    rec.ops.append(("close usb",))
                self.connected = False

        class Programmer:
            device_model = None

            def stop(self):
                rec.ops.append(("programmer stop",))
                if rec.stop_fails:
                    raise RuntimeError("stop: no response")

        class Backend:
            def __init__(self):
                if rec.real_flags:
                    self.connected_to_tool = self.session_active = False
                    self.programmer = None
                    self.transport = Transport()

            @staticmethod
            def get_available_hid_tools(serial_substr, tool_name):
                stall("enumerate")
                return [Tool(s) for s in rec.tools]

            def connect_to_tool(self, conn):
                rec.ops.append(("connect", conn.serialnumber))
                if rec.real_flags:
                    self.transport.connected = True
                if rec.connect_fails:
                    raise RuntimeError("housekeeping start failed")
                if rec.real_flags:
                    self.connected_to_tool = True

            def start_session(self, cfg):
                rec.ops.append(("start", cfg.device, cfg.packpath))
                if rec.real_flags:  # pymcuprog builds the device model, and keeps it after the session
                    self.programmer = Programmer()
                    if rec.start_fails != "early":
                        self.programmer.device_model = object()
                if rec.start_fails:
                    raise RuntimeError("start: target does not answer")
                if rec.real_flags:
                    self.session_active = True

            def read_device_id(self):
                rec.ops.append(("devid",))
                return bytearray(rec.dev_id.to_bytes(2, "little"))

            def erase(self):
                rec.ops.append(("erase",))
                stall("erase")
                if rec.erase_raises is not None:
                    raise rec.erase_raises
                if rec.erase_fails:
                    raise RuntimeError("erase timeout")

            def write_hex_to_target(self, path):
                rec.ops.append(("write",))
                stall("write")
                if rec.write_fails:
                    raise RuntimeError("write: timeout")
                ih = IntelHex()
                ih.fromfile(path, format="hex")
                rec.written = ih

            def verify_hex(self, path):
                rec.ops.append(("verify",))
                return rec.verify

            def read_memory(self, name, offset=0, numbytes=0):
                rec.ops.append(("read", name, offset, numbytes))
                stall("read" if numbytes else "backup")
                if numbytes and rec.fsign_read_fails:
                    raise RuntimeError("read: no response")
                data = bytearray([0xFF] * (numbytes or 32))
                if numbytes:
                    o = FSIGN_HEX - offset
                    data[o:o + 4] = bytes([*rec.fsign_back.to_bytes(3, "little"), 0])
                return [mock.Mock(data=data)]

            def hold_in_reset(self):
                rec.ops.append(("hold",))

            def release_from_reset(self):
                rec.ops.append(("release",))
                stall("release")
                if rec.release_fails:
                    raise RuntimeError("release: tool gone")
                if rec.real_flags:  # pymcuprog ends the session after a release
                    self.end_session()

            def end_session(self):
                if rec.real_flags and not self.session_active:
                    return  # pymcuprog: a no-op without a session
                rec.ops.append(("end",))
                if rec.real_flags:
                    self.session_active = False  # lowered first, as pymcuprog does
                if rec.end_fails:
                    raise RuntimeError("end session: no response")
                if rec.real_flags:
                    self.programmer.stop()  # device_model.stop(); the model itself stays

            def disconnect_from_tool(self):
                if rec.real_flags and not self.connected_to_tool:
                    return
                rec.ops.append(("disconnect",))
                stall("disconnect")
                if rec.disconnect_fails:  # pymcuprog: the housekeeping end fails, the handle stays open
                    raise RuntimeError("housekeeping end failed")
                if rec.real_flags:
                    self.connected_to_tool = False
                    self.transport.connected = False  # pymcuprog closes the handle itself here

        class SessionConfig:
            def __init__(self, device):
                self.device, self.packpath = device, None

        class Conn:
            def __init__(self, serialnumber=None, tool_name=None):
                self.serialnumber, self.tool_name = serialnumber, tool_name

        def write_memories_to_hex(path, segments):
            rec.ops.append(("backup", path))
            rec.backup = path

        self.mods = (Backend, SessionConfig, Conn, write_memories_to_hex)

    def names(self):
        return [o[0] for o in self.ops]


class CliCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.hex = os.path.join(self.tmp, "app.hex")
        write_hex(self.hex, {0x0: 0x040200, 0x2: 0x000000, 0x200: 0x123456})
        self.rec = Rec()
        for target, kw in ((cli, dict(_load=lambda: self.rec.mods, _versions=lambda: dict(cli.TESTED))),
                           (parts, dict(find=mock.Mock(return_value=PART),
                                        install_device_info=mock.Mock(return_value="built from x (DFP y)"))),
                           (cli.time, dict(sleep=lambda s: None))):
            p = mock.patch.multiple(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def flash(self, *extra):
        return self.run_cli("flash", "--serial", SERIAL, "--device", "dsPIC33CK256MC005", "--hex", self.hex, *extra)


class Flash(CliCase):
    def test_flash_writes_the_image_with_factory_fsign_and_checks_it(self):
        rc, out, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "erase", "write", "verify", "read",
                                            "end", "disconnect"])
        self.assertEqual(self.rec.ops[1], ("start", "dspic33ck256mc005", "scripts"))
        self.assertEqual(self.rec.ops[6], ("read", "flash", FSIGN_HEX & ~0xF, 16))
        self.assertEqual(hexprep._word(self.rec.written, FSIGN_HEX), (True, 0xFF7FFF))
        self.assertEqual(hexprep._word(self.rec.written, FSIGN_HEX + 4), (True, 0xFFFFFF))
        self.assertEqual(hexprep._word(self.rec.written, 0x400), (True, 0x123456))
        self.assertIn("verify PASS", out)
        self.assertIn("FSIGN FF7FFF (factory)", out)
        parts.install_device_info.assert_called_once_with(PART)
        self.assertIn("[flash_nedbg] pymcuprog 3.19.4.61, pyedbglib 2.24.2.18; DFP dsPIC33CK-MC_DFP 1.11.412; "
                      "device info: built from x (DFP y)", out)
        self.assertEqual(err, "")  # tested versions: no warning

    def test_the_original_hex_is_not_changed(self):
        with open(self.hex, "rb") as fh:
            before = fh.read()
        self.assertEqual(self.flash()[0], 0)
        with open(self.hex, "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(hexprep._word(self.rec.written, FSIGN_HEX), (True, 0xFF7FFF))  # only the copy has it

    def test_the_same_flow_with_pymcuprogs_own_session_flags(self):
        self.rec.real_flags = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "erase", "write", "verify", "read",
                                            "end", "programmer stop", "disconnect"])
        self.rec.ops.clear()
        self.assertEqual(self.flash("--reset-after-flash")[0], 0)
        self.assertEqual(self.rec.names()[7:], ["hold", "release", "end", "programmer stop", "disconnect"])

    def test_device_info_that_disagrees_with_the_dfp_is_3_before_any_session(self):
        with mock.patch.object(parts, "install_device_info", side_effect=LookupError("differs from the DFP")):
            rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("differs from the DFP", err)
        self.assertEqual(self.rec.ops, [])

    def test_reset_after_flash_releases_the_target(self):
        rc, out, _ = self.flash("--reset-after-flash")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names()[7:], ["hold", "release", "disconnect"])  # release ended the session
        self.assertIn("reset released", out)

    def test_backup_before_reads_the_flash_first(self):
        out_hex = os.path.join(self.tmp, "before.hex")
        rc, _, _ = self.flash("--backup-before", out_hex)
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names()[3:6], ["read", "backup", "erase"])
        self.assertEqual(self.rec.ops[3], ("read", "flash", 0, 0))
        self.assertEqual(self.rec.backup, out_hex)

    def test_device_id_mismatch_writes_nothing(self):
        self.rec.dev_id = 0x9912
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("Device ID 0x9912", err)
        self.assertNotIn("erase", self.rec.names())
        self.assertNotIn("write", self.rec.names())
        self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])  # the old image runs on
        self.assertIn(cli.FLASH_STATE["untouched"], err)
        self.assertIn("reset pulse sent after the error (this does not mean the firmware starts)", err)

    def test_verify_failure_is_3(self):
        self.rec.verify = False
        rc, _, err = self.flash("--reset-after-flash")
        self.assertEqual(rc, 3)
        self.assertIn("verify FAILED", err)
        self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])
        self.assertIn("NOT verified -- the old firmware is gone", err)

    def test_fsign_read_back_not_factory_is_3(self):
        self.rec.fsign_back = 0xFFFFFF
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("FSIGN read back FFFFFF", err)
        self.assertIn(cli.FLASH_STATE["fsign_bad"], err)

    def test_a_pymcuprog_error_is_3(self):
        self.rec.erase_fails = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("RuntimeError: erase timeout", err)
        # the cleanup worked, but that does not bring the old firmware back: both are said, apart
        self.assertIn("reset pulse sent after the error", err)
        # an erase that did not finish: erased in part, in whole or not at all -- not claimed either way
        self.assertIn(cli.FLASH_STATE["erasing"], err)
        self.assertNotIn("flash: ERASED", err)
        self.assertTrue(err.index("erase timeout") < err.index("cleanup:") < err.index("flash: UNKNOWN"))

    def test_a_write_error_after_the_erase_says_the_old_firmware_is_gone(self):
        self.rec.write_fails = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("RuntimeError: write: timeout", err)
        self.assertIn(cli.FLASH_STATE["erased"], err)

    def test_fsign_read_back_failure_is_not_a_bad_fsign(self):
        self.rec.fsign_read_fails = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("FSIGN read-back FAILED (RuntimeError: read: no response)", err)
        self.assertIn(cli.FLASH_STATE["verified"], err)
        self.assertNotIn("not the factory", err)

    def test_an_interrupt_still_cleans_up_and_is_5(self):
        self.rec.erase_raises = KeyboardInterrupt()
        rc, _, err = self.flash()
        self.assertEqual(rc, 5)
        self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])
        self.assertIn(cli.FLASH_STATE["erasing"], err)

    def test_release_failure_after_a_good_write_is_6(self):
        self.rec.release_fails = True
        rc, _, err = self.flash("--reset-after-flash")
        self.assertEqual(rc, 6)
        self.assertIn("held in reset", err)
        self.assertEqual(self.rec.names()[-2:], ["end", "disconnect"])  # still taken down
        self.assertIn(cli.FLASH_STATE["good"], err)
        self.assertEqual(err.count(cli.HELD), 1)

    def test_release_failure_while_handling_an_error_is_6_and_quotes_the_error(self):
        self.rec.verify = False
        self.rec.release_fails = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 6)
        self.assertTrue(err.startswith("verify FAILED"), err)
        self.assertIn("the reset pulse after the error failed too (RuntimeError: release: tool gone)", err)
        self.assertEqual(self.rec.names()[-2:], ["end", "disconnect"])


class Cleanup(CliCase):
    """P1-1 (review of 3c97890): every cleanup step runs, a cleanup failure never hides the error."""

    def setUp(self):
        super().setUp()
        self.rec.real_flags = True

    def test_start_session_failure_still_disconnects(self):
        self.rec.start_fails = "early"
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("start session failed: RuntimeError: start: target does not answer", err)
        self.assertEqual(self.rec.names(), ["connect", "start", "disconnect"])  # no pulse: no session
        self.assertIn(cli.FLASH_STATE["untouched"], err)

    def test_a_session_that_started_is_stopped_once(self):
        """pymcuprog keeps the device model after end_session / release: no second stop() (re-review)."""
        reset = ("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        for what, argv, dev_id, want_rc in (("flash", (), 0xA272, 0),
                                            ("flash --reset-after-flash", ("--reset-after-flash",), 0xA272, 0),
                                            ("reset", None, 0xA272, 0),
                                            ("a release after an error", (), 0x1234, 3)):
            with self.subTest(what):
                self.rec.ops.clear()
                self.rec.dev_id = dev_id
                rc = (self.run_cli(*reset) if argv is None else self.flash(*argv))[0]
                self.assertEqual(rc, want_rc)
                self.assertEqual(self.rec.names().count("programmer stop"), 1, self.rec.names())
                self.assertEqual(self.rec.names().count("end"), 1)
                self.assertEqual(self.rec.names()[-3:], ["end", "programmer stop", "disconnect"])

    def test_a_partly_started_session_is_stopped(self):
        self.rec.start_fails = "late"
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertEqual(self.rec.names(), ["connect", "start", "programmer stop", "disconnect"])

    def test_a_failed_stop_of_a_partly_started_session_is_6_and_quotes_the_error(self):
        self.rec.start_fails, self.rec.stop_fails = "late", True
        rc, _, err = self.flash()
        self.assertEqual(rc, 6)
        self.assertTrue(err.startswith("start session failed"), err)
        self.assertIn("cleanup: stop the partly started session failed (RuntimeError: stop: no response)", err)
        self.assertIn(cli.HELD, err)
        self.assertEqual(self.rec.names()[-1], "disconnect")

    def test_end_session_failure_after_a_good_flash_is_6(self):
        self.rec.end_fails = True
        rc, out, err = self.flash()
        self.assertEqual(rc, 6)
        self.assertIn("verify PASS", out)
        self.assertTrue(err.startswith(f"the operation succeeded ({cli.FLASH_STATE['good']})"), err)
        self.assertIn("cleanup: end session failed (RuntimeError: end session: no response)", err)
        self.assertIn(cli.HELD, err)
        self.assertEqual(self.rec.names()[-2:], ["end", "disconnect"])  # disconnect still tried

    def test_disconnect_failure_after_a_good_flash_warns_and_closes_the_handle(self):
        self.rec.disconnect_fails = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 0)
        self.assertIn("warning: cleanup: disconnect failed (RuntimeError: housekeeping end failed)", err)
        self.assertEqual(self.rec.names()[-2:], ["disconnect", "close usb"])

    def test_disconnect_failure_after_an_error_keeps_the_error(self):
        self.rec.verify, self.rec.disconnect_fails = False, True
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertTrue(err.startswith("verify FAILED"), err)
        self.assertIn("cleanup: disconnect failed", err)

    def test_an_error_and_a_failed_pulse_and_a_failed_end(self):
        self.rec.verify = False
        self.rec.release_fails, self.rec.end_fails = True, True
        rc, _, err = self.flash()
        self.assertEqual(rc, 6)
        self.assertTrue(err.startswith("verify FAILED"), err)
        self.assertIn("the reset pulse after the error failed too", err)
        self.assertIn("cleanup: end session failed", err)
        self.assertEqual(err.count(cli.HELD), 1)
        self.assertIn("NOT verified", err)
        self.assertEqual(self.rec.names()[-3:], ["release", "end", "disconnect"])

    def test_a_connect_failure_with_the_handle_open_closes_it(self):
        self.rec.connect_fails = True
        rc, _, err = self.flash()
        self.assertEqual(rc, 2)
        self.assertIn("could not open nEDBG", err)
        self.assertEqual(self.rec.names(), ["connect", "close usb"])

    def test_reset_end_session_failure_after_a_failed_release(self):
        self.rec.release_fails, self.rec.end_fails = True, True
        rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        self.assertEqual(rc, 6)
        self.assertTrue(err.startswith("reset / release failed"), err)
        self.assertIn("cleanup: end session failed", err)
        self.assertEqual(self.rec.names()[-2:], ["end", "disconnect"])

    def test_an_error_log_line_that_cannot_be_written_does_not_skip_the_cleanup(self):
        # GPT re-review of b8f4fc9: the "error: ...; cleaning up" line is the only print on the error path
        # before the reset pulse; a closed stdout / broken pipe there must not skip the pulse or the cleanup
        import builtins
        for exc in (BrokenPipeError(32, "Broken pipe"), ValueError("I/O operation on closed file")):
            with self.subTest(type(exc).__name__):
                self.rec = Rec()
                self.rec.verify = False

                def fake_print(*args, **kw):
                    if "cleaning up" in " ".join(map(str, args)):
                        raise exc
                    builtins.print(*args, **kw)

                with mock.patch.object(cli, "print", fake_print, create=True):
                    rc, out, err = self.flash()
                self.assertEqual(rc, 3, err)
                self.assertNotIn("cleaning up", out)
                self.assertEqual(self.rec.names()[-4:], ["verify", "hold", "release", "disconnect"])
                self.assertTrue(err.startswith("verify FAILED"), err)
                self.assertIn("cleanup: reset pulse sent after the error", err)
                self.assertIn("flash: ERASED and rewritten but NOT verified", err)


class Protect(CliCase):
    """P1-2: --backup-before may not name the --hex file; P2-2: untested pymcuprog refused for flash."""

    def assert_refused_untouched(self, rc, err):
        self.assertEqual(rc, 1, err)
        self.assertIn("is the --hex file itself", err)
        self.assertEqual(self.rec.ops, [])

    def test_backup_onto_the_hex_is_refused(self):
        with open(self.hex, "rb") as fh:
            before = fh.read()
        self.assert_refused_untouched(*self.flash("--backup-before", self.hex)[::2])
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        for what, hex_arg, out_arg in (("relative vs absolute", "app.hex", self.hex),
                                       ("absolute vs relative", self.hex, os.path.join(".", "sub", "..", "app.hex"))):
            with self.subTest(what):
                rc, _, err = self.run_cli("flash", "--serial", SERIAL, "--device", "dsPIC33CK256MC005",
                                          "--hex", hex_arg, "--backup-before", out_arg)
                self.assert_refused_untouched(rc, err)
        if os.name == "nt":
            with self.subTest("case"):
                self.assert_refused_untouched(*self.flash("--backup-before", self.hex.upper())[::2])
        with self.subTest("dry run too"):
            self.assert_refused_untouched(*self.flash("--dry-run", "--backup-before", self.hex)[::2])
        with open(self.hex, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_untested_versions_are_refused_for_flash_unless_allowed(self):
        off = {"pymcuprog": "3.20.0", "pyedbglib": "2.24.2.18"}
        with mock.patch.object(cli, "_versions", return_value=off):
            rc, _, err = self.flash()
            self.assertEqual(rc, 1)
            self.assertIn("untested pymcuprog 3.20.0 (tested 3.19.4.61): refused before USB", err)
            self.assertEqual(self.rec.ops, [])
            rc, out, err = self.flash("--allow-untested-pymcuprog")
            self.assertEqual(rc, 0, err)
            self.assertIn("warning: untested pymcuprog 3.20.0", err)
            self.assertIn("pymcuprog 3.20.0, pyedbglib 2.24.2.18", out)
            rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
            self.assertEqual(rc, 0)  # a reset only warns
            self.assertIn("warning: untested", err)

    def test_a_missing_package_is_2_but_a_dry_run_notes_it(self):
        with mock.patch.object(cli, "_versions", return_value={"pymcuprog": "3.19.4.61", "pyedbglib": None}):
            rc, _, err = self.flash()
            self.assertEqual(rc, 2)
            self.assertIn("pyedbglib not installed", err)
            with mock.patch.object(cli, "_load", side_effect=AssertionError("USB touched")):
                rc, out, _ = self.flash("--dry-run")
            self.assertEqual(rc, 0)
            self.assertIn("pyedbglib NOT INSTALLED", out)
        self.assertEqual(self.rec.ops, [])

    def test_unknown_serial_is_2_and_nothing_is_opened(self):
        self.rec.tools = ["MC0000000000000000OTHER"]
        rc, _, err = self.flash()
        self.assertEqual(rc, 2)
        self.assertIn("not connected", err)
        self.assertEqual(self.rec.ops, [])

    def test_a_serial_that_ends_another_connected_serial_is_refused(self):
        # pyedbglib connects to the tool whose serial ENDS with the string: two candidates -> neither
        self.rec.tools = [SERIAL, "XY" + SERIAL]
        rc, _, err = self.flash()
        self.assertEqual(rc, 1)
        self.assertIn("end of 2 connected serials", err)
        self.assertEqual(self.rec.ops, [])

    def test_a_serial_suffix_is_not_enough(self):
        rc, _, _ = self.run_cli("flash", "--serial", SERIAL[-6:], "--device", "dsPIC33CK256MC005", "--hex", self.hex)
        self.assertEqual(rc, 2)
        self.assertEqual(self.rec.ops, [])

    def test_missing_hex_is_2(self):
        rc, _, err = self.run_cli("flash", "--serial", SERIAL, "--device", "dsPIC33CK256MC005",
                                  "--hex", os.path.join(self.tmp, "nope.hex"))
        self.assertEqual(rc, 2)
        self.assertEqual(self.rec.ops, [])

    def test_a_hex_with_another_fsign_is_refused_before_usb(self):
        write_hex(self.hex, {0x0: 0x040200, 0x2BF14: 0xFFFFFF})
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("refused", err)
        self.assertEqual(self.rec.ops, [])

    def test_dry_run_sends_nothing(self):
        with mock.patch.object(cli, "_load", side_effect=AssertionError("USB touched")):
            rc, out, err = self.flash("--dry-run", "--reset-after-flash")
        self.assertEqual(rc, 0, err)
        self.assertIn("not in the HEX: factory value added", out)
        self.assertIn("+ reset", out)
        self.assertIn("Nothing sent", out)

    def test_list_prints_the_serials(self):
        self.rec.tools = [SERIAL, "MC0201628000000000002"]
        rc, out, _ = self.run_cli("flash", "--list")
        self.assertEqual(rc, 0)
        self.assertEqual([ln.split()[0] for ln in out.splitlines()], self.rec.tools)
        self.assertEqual(self.rec.ops, [])  # no session, no target contact, no reset
        self.rec.tools = []
        self.assertEqual(self.run_cli("reset", "--list")[0], 3)


class Arguments(CliCase):
    def test_bad_arguments_are_1_and_touch_nothing(self):
        for what, argv in (("abbreviation", ["flash", "--ser", SERIAL, "--device", "x", "--hex", "h"]),
                           ("unknown option", ["reset", "--serial", SERIAL, "--device", "x", "--force"]),
                           ("no --device", ["reset", "--serial", SERIAL]),
                           ("no --hex", ["flash", "--serial", SERIAL, "--device", "dsPIC33CK256MC005"]),
                           ("flash option on reset", ["reset", "--serial", SERIAL, "--device", "x", "--hex", "h"]),
                           ("no subcommand", []),
                           ("unknown subcommand", ["udid", "--serial", SERIAL])):
            with self.subTest(what):
                self.rec.ops.clear()
                self.assertEqual(self.run_cli(*argv)[0], 1)
                self.assertEqual(self.rec.ops, [])

    def test_pkob4_only_options_are_refused_by_name(self):
        for opt in (["--fast"], ["--debug"], ["--retry", "2"], ["--retry=2"], ["--probe"], ["--timeout", "9"]):
            with self.subTest(opt):
                rc, _, err = self.flash(*opt)
                self.assertEqual(rc, 1)
                self.assertIn("PKOB4-only", err)
                self.assertEqual(self.rec.ops, [])
        self.assertEqual(self.run_cli("reset", "--serial", SERIAL, "--device", "x", "--fast")[0], 1)

    def test_a_dfp_that_does_not_fit_is_3(self):
        with mock.patch.object(parts, "find", side_effect=LookupError("FSIGN not on a double-word boundary")):
            rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        self.assertEqual(rc, 3)
        self.assertIn("double-word", err)

    def test_unsupported_part_is_1(self):
        with mock.patch.object(parts, "find", side_effect=ValueError("--device x: not supported")):
            rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK64MC105")
        self.assertEqual(rc, 1)
        self.assertIn("not supported", err)

    def test_no_dfp_is_2(self):
        with mock.patch.object(parts, "find", side_effect=FileNotFoundError("dsPIC33CK-MC_DFP not found")):
            self.assertEqual(self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")[0], 2)

    def test_missing_pymcuprog_is_2_with_the_pip_hint(self):
        with mock.patch.object(cli, "_load", cli._pymcuprog), \
                mock.patch.dict(sys.modules, {"pymcuprog": None, "pymcuprog.backend": None}):
            rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        self.assertEqual(rc, 2)
        self.assertIn("requirements-nedbg.txt", err)


class Reset(CliCase):
    def test_reset_checks_the_device_then_pulses(self):
        rc, out, _ = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "hold", "release", "disconnect"])

    def test_reset_release_failure_is_6(self):
        self.rec.release_fails = True
        self.assertEqual(self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")[0], 6)

    def test_reset_of_another_part_is_3(self):
        self.rec.dev_id = 0x1234
        rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        self.assertEqual(rc, 3)
        self.assertIn("Device ID 0x1234", err)


class Watchdog(CliCase):
    """A USB step that does not come back ends the process (exit 6) after its limit (review D4)."""

    def setUp(self):
        super().setUp()
        self.exits = []
        self.stdout_at_exit = []  # what was logged (stdout, flushed) when the process would have ended

        def hard_exit(code, msg):  # the real one is os._exit: record, and let the blocked step go on
            self.exits.append((code, msg))
            self.stdout_at_exit.append(getattr(sys.stdout, "getvalue", lambda: "")())
            self.rec.unhang.set()

        for p in (mock.patch.object(cli, "_hard_exit", hard_exit),
                  mock.patch.dict(cli.STEP_LIMIT, {"short": 0.2, "long": 0.2})):
            p.start()
            self.addCleanup(p.stop)

    def fired(self, target=True):
        self.assertEqual(len(self.exits), 1, self.exits)
        code, msg = self.exits[0]
        self.assertEqual(code, cli.LEAVE_FAILED)
        self.assertIn("no cleanup was done", msg)
        if target:
            self.assertIn(cli.HELD, msg)
        else:
            self.assertNotIn(cli.HELD, msg)
            self.assertIn("the target was not contacted; replug the Curiosity Nano USB", msg)
        return msg

    def no_watchdog_left(self):
        self.assertFalse([t for t in threading.enumerate() if t.name == "nedbg-watchdog" and t.is_alive()])

    def test_an_erase_that_hangs_ends_the_process_with_6_and_says_the_flash_is_unknown(self):
        self.rec.hang = "erase"
        self.flash()
        msg = self.fired()
        self.assertIn("flash_nedbg: bulk erase did not finish within 0.2 s", msg)
        self.assertIn("flash: UNKNOWN", msg)
        self.no_watchdog_left()

    def test_a_backup_that_hangs_says_nothing_was_erased(self):
        self.rec.hang = "backup"
        self.flash("--backup-before", os.path.join(self.tmp, "b.hex"))
        msg = self.fired()
        self.assertIn("backup read did not finish", msg)
        self.assertIn("flash: not changed", msg)
        self.assertNotIn("erase", self.rec.names())

    def test_a_write_that_hangs_says_the_old_firmware_is_gone(self):
        self.rec.hang = "write"
        self.flash()
        msg = self.fired()
        self.assertIn("write did not finish", msg)
        self.assertIn("flash: ERASED", msg)

    def test_a_reset_release_that_hangs_is_6_without_a_flash_note(self):
        self.rec.hang = "release"
        self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        msg = self.fired()
        self.assertIn("reset_nedbg: reset / release did not finish", msg)
        self.assertNotIn("flash:", msg)
        self.no_watchdog_left()

    # GPT review of bfca809, P1: the USB enumeration (inside Session(), and --list) is watched too
    def test_a_usb_enumeration_that_hangs_is_6_before_any_target_contact(self):
        self.rec.hang = "enumerate"
        self.flash("--backup-before", os.path.join(self.tmp, "b.hex"))
        msg = self.fired(target=False)
        self.assertIn(f"flash_nedbg: USB enumeration (finding nEDBG {SERIAL}) did not finish within 0.2 s", msg)
        self.assertIn("flash: not changed", msg)
        self.assertEqual(self.rec.ops, [])
        self.no_watchdog_left()
        self.exits.clear()
        self.rec.unhang.clear()
        self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005")
        msg = self.fired(target=False)
        self.assertIn("reset_nedbg: USB enumeration (finding nEDBG", msg)
        self.assertNotIn("flash:", msg)
        self.assertEqual(self.rec.ops, [])

    def test_a_list_that_hangs_is_6(self):
        self.rec.hang = "enumerate"
        for tool in ("flash", "reset"):
            with self.subTest(tool):
                self.exits.clear()
                self.rec.unhang.clear()
                self.run_cli(tool, "--list")
                msg = self.fired(target=False)
                self.assertIn(f"{tool}_nedbg: USB enumeration (--list) did not finish within 0.2 s", msg)
                self.assertNotIn("flash:", msg)
                self.assertEqual(self.rec.ops, [])
                self.no_watchdog_left()

    def test_a_list_within_the_limit_still_prints_and_leaves_no_watchdog(self):
        rc, out, _ = self.run_cli("flash", "--list")
        self.assertEqual((rc, out.split()[0], self.exits), (0, SERIAL, []))
        self.no_watchdog_left()

    def test_a_dry_run_starts_no_watchdog_and_touches_no_usb(self):
        with mock.patch.object(cli, "_load", side_effect=AssertionError("USB touched")), \
                mock.patch.object(cli, "Watchdog", side_effect=AssertionError("watchdog started")):
            rc, _, err = self.flash("--dry-run", "--reset-after-flash")
            self.assertEqual(rc, 0, err)
            rc, _, err = self.run_cli("reset", "--serial", SERIAL, "--device", "dsPIC33CK256MC005", "--dry-run")
            self.assertEqual(rc, 0, err)

    # GPT review of bfca809, P2: an error being handled is not lost when its reset pulse / cleanup hangs
    def test_a_reset_pulse_that_hangs_after_an_error_keeps_the_error(self):
        self.rec.verify = False
        self.rec.hang = "release"
        self.flash()
        msg = self.fired()
        self.assertIn("reset pulse after the error did not finish", msg)
        self.assertIn("this was while handling the original error: verify FAILED", msg)
        self.assertIn("flash: ERASED and rewritten but NOT verified", msg)
        # already logged (flushed) before the hang, where the real os._exit would have cut it off
        self.assertIn("[flash_nedbg] error: verify FAILED; cleaning up", self.stdout_at_exit[0])
        self.no_watchdog_left()

    def test_a_cleanup_that_hangs_after_an_error_keeps_the_error(self):
        self.rec.write_fails = True
        self.rec.hang = "disconnect"
        self.flash()
        msg = self.fired()
        self.assertIn("cleanup (end session / disconnect) did not finish", msg)
        self.assertIn("this was while handling the original error: RuntimeError: write: timeout", msg)
        self.assertIn("flash: ERASED", msg)
        self.assertIn("[flash_nedbg] error: RuntimeError: write: timeout; cleaning up", self.stdout_at_exit[0])
        self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])  # pulse sent, then the hang

    def test_a_cleanup_that_hangs_after_success_quotes_no_error(self):
        self.rec.hang = "disconnect"
        self.flash()
        msg = self.fired()
        self.assertIn("cleanup (end session / disconnect) did not finish", msg)
        self.assertNotIn("original error", msg)
        self.assertIn("flash: new image written, verified, FSIGN factory", msg)
        self.assertNotIn("error:", self.stdout_at_exit[0])

    def test_steps_within_their_limit_never_fire_and_the_watchdog_stops(self):
        rc, _, err = self.flash("--reset-after-flash")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.exits, [])
        self.no_watchdog_left()

    def test_the_real_exit_ends_a_process_whose_main_thread_is_blocked(self):
        import subprocess
        code = ("import threading, nedbg.cli as c; c.STEP_LIMIT['short'] = 0.2; "
                "w = c.Watchdog('flash_nedbg', lambda: 'flash: not changed (nothing was erased)'); "
                "cm = w.step('connect / start session'); cm.__enter__(); threading.Event().wait(20); print('not ended')")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        p = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, cli.LEAVE_FAILED, p.stderr)
        self.assertNotIn("not ended", p.stdout)
        self.assertIn("connect / start session did not finish within 0.2 s", p.stderr)
        self.assertIn("flash: not changed", p.stderr)

    def test_a_write_is_held_to_the_long_limit_and_an_erase_to_the_short_one(self):
        cli.STEP_LIMIT.update(short=0.2, long=30)
        self.rec.slow = {"write": 0.5}
        rc, _, err = self.flash()
        self.assertEqual((rc, self.exits), (0, []), err)
        self.rec.slow = {"erase": 0.5}
        self.flash()
        self.assertIn("bulk erase did not finish within 0.2 s", self.fired())


class HexPrep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "a.hex")

    def prep(self, words):
        write_hex(self.path, words)
        return hexprep.prepare(self.path, PART)

    def test_a_build_hex_gets_the_factory_fsign(self):
        ih, how = self.prep({0x0: 0x040200})
        self.assertEqual(how, "added")
        self.assertEqual(hexprep._word(ih, FSIGN_HEX), (True, 0xFF7FFF))
        self.assertEqual(hexprep._word(ih, FSIGN_HEX + 4), (True, 0xFFFFFF))
        self.assertEqual(ih[FSIGN_HEX + 3], 0)

    def test_a_read_back_backup_is_kept(self):
        for what, words in (("next word blank", {0x2BF14: 0xFF7FFF, 0x2BF16: 0xFFFFFF}),
                            ("next word absent", {0x2BF14: 0xFF7FFF})):
            with self.subTest(what):
                ih, how = self.prep(words)
                self.assertEqual(how, "kept")
                self.assertEqual(hexprep._word(ih, FSIGN_HEX + 4), (True, 0xFFFFFF))

    def test_any_other_fsign_double_word_is_refused(self):
        for what, words in (("erased", {0x2BF14: 0xFFFFFF}),
                            ("other value", {0x2BF14: 0x7F7FFF}),
                            ("next word written", {0x2BF14: 0xFF7FFF, 0x2BF16: 0x000000}),
                            ("only the next word", {0x2BF16: 0xFFFFFF})):
            with self.subTest(what), self.assertRaisesRegex(ValueError, "refused"):
                self.prep(words)

    def test_data_outside_program_memory_is_refused(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            self.prep({0x0: 0, 0x2C000: 0})
        with self.assertRaisesRegex(ValueError, "outside"):
            self.prep({0x800000: 0})  # debug executive / config space of another kind

    def test_an_empty_hex_is_refused(self):
        IntelHex().write_hex_file(self.path)
        with self.assertRaisesRegex(ValueError, "no data"):
            hexprep.prepare(self.path, PART)

    def test_word_at(self):
        self.assertEqual(hexprep.word_at(bytes([0, 0, 0, 0, 0xFF, 0x7F, 0xFF, 0]), 4), 0xFF7FFF)


class Parts(unittest.TestCase):
    def test_parse_pic(self):
        self.assertEqual((PART.device_id, PART.flash_words, PART.fsign_pc, PART.fsign_factory),
                         (0xA272, 0x2C000, 0x2BF14, 0xFF7FFF))
        self.assertEqual(PART.fsign_hex, 0x57E28)
        self.assertEqual((PART.cfg_begin, PART.erase_page_words, PART.row_words), (0x2BF00, 1024, 128))
        self.assertEqual(PART.dfp, "dsPIC33CK-MC_DFP 1.11.412")
        with self.assertRaises(LookupError):
            parts.parse_pic(PIC.replace("FSIGN", "FOO"), "x")
        with self.assertRaises(LookupError):
            parts.parse_pic(PIC.replace('progop="pgm"', 'progop="x"'), "x")

    def test_validate_refuses_values_the_tool_cannot_handle(self):
        import dataclasses
        for what, change in (("FSIGN off a double-word", dict(fsign_pc=0x2BF16)),
                             ("FSIGN outside the config area", dict(fsign_pc=0x2BE00)),
                             ("config area outside flash", dict(cfg_begin=0x2C000)),
                             ("flash not whole erase pages", dict(flash_words=0x2C100)),
                             ("blank Device ID", dict(device_id=0xFFFF))):
            with self.subTest(what), self.assertRaises(LookupError):
                parts.validate(dataclasses.replace(PART, **change))

    def make_dfp(self, root, ver, pic=True, scripts=True, value="0xa2720000"):
        d = os.path.join(root, "dsPIC33CK-MC_DFP", ver)
        if pic:
            os.makedirs(os.path.join(d, "edc"))
            with open(os.path.join(d, "edc", "DSPIC33CK256MC005.PIC"), "w") as fh:
                fh.write(PIC.replace("0xa2720000", value))
        if scripts:
            s = os.path.join(d, "scripts", "dspic33ck256mc005")
            os.makedirs(s)
            open(os.path.join(s, "dspic33ck256mc005pds.py"), "w").close()
        return d

    def test_find_takes_the_newest_complete_dfp(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            self.make_dfp(a, "1.9.400", value="0xa2710000")
            self.make_dfp(a, "1.11.412")
            self.make_dfp(b, "1.12.1", scripts=False)  # newer, but no scripts: not usable
            self.make_dfp(b, "1.10.0", value="0xa2700000")
            p = parts.find("dsPIC33CK256MC005", roots=[a, b])
            self.assertEqual(p.device_id, 0xA272)
            self.assertIn("1.11.412", p.pic)
            self.assertTrue(p.scripts.endswith(os.path.join("scripts", "dspic33ck256mc005")))

    def test_find_errors(self):
        with self.assertRaisesRegex(ValueError, "not supported"):
            parts.find("dsPIC33CK64MC105", roots=[])
        with tempfile.TemporaryDirectory() as a:
            self.make_dfp(a, "1.0.0", pic=False)
            with self.assertRaises(FileNotFoundError):
                parts.find("dsPIC33CK256MC005", roots=[a])

    @unittest.skipUnless(glob.glob(os.path.join(parts.USER_PACKS, "dsPIC33CK-MC_DFP", "*", "edc",
                                                "DSPIC33CK256MC005.PIC")), "dsPIC33CK-MC_DFP not installed")
    def test_the_installed_dfp_gives_the_bench_values(self):
        p = parts.find("dsPIC33CK256MC005")
        self.assertEqual((p.device_id, p.flash_words, p.fsign_pc, p.fsign_factory),
                         (0xA272, 0x2C000, 0x2BF14, 0xFF7FFF))

    def test_device_info_matches_pymcuprogs_own_ck64mc105(self):
        """The constants + the DFP values reproduce the device info pymcuprog ships for a sibling part."""
        try:
            from pymcuprog.deviceinfo.devices import dspic33ck64mc105 as shipped
            from pymcuprog.deviceinfo.eraseflags import ChiperaseEffect
        except ImportError:
            self.skipTest("pymcuprog not installed")
        pics = glob.glob(os.path.join(parts.USER_PACKS, "dsPIC33CK-MC_DFP", "*", "edc", "DSPIC33CK64MC105.PIC"))
        if not pics:
            self.skipTest("dsPIC33CK-MC_DFP not installed")
        with open(sorted(pics, key=parts._ver)[-1], encoding="utf-8", errors="replace") as fh:
            p = parts.parse_pic(fh.read(), "dspic33ck64mc105")
        mine = parts.device_info(p, ChiperaseEffect)
        for k, v in mine.items():
            self.assertEqual(shipped.DEVICE_INFO.get(k), v, k)

    def test_install_device_info_builds_a_module_only_when_pymcuprog_has_none(self):
        try:
            import pymcuprog.deviceinfo.eraseflags  # noqa: F401
        except ImportError:
            self.skipTest("pymcuprog not installed")
        name = "pymcuprog.deviceinfo.devices.dspic33ck256mc005"
        with mock.patch.dict(sys.modules):
            sys.modules.pop(name, None)
            self.assertIn("built from", parts.install_device_info(PART))
            self.assertEqual(sys.modules[name].DEVICE_INFO["device_id"], 0xA272)
            self.assertIn("built from", parts.install_device_info(PART))  # second call: the same module

    def test_pymcuprogs_own_device_info_is_used_only_when_it_agrees_with_the_dfp(self):
        try:
            import pymcuprog.deviceinfo.eraseflags  # noqa: F401
        except ImportError:
            self.skipTest("pymcuprog not installed")
        import types
        from pymcuprog.deviceinfo.eraseflags import ChiperaseEffect
        name = "pymcuprog.deviceinfo.devices.dspic33ck256mc005"
        good = dict(parts.device_info(PART, ChiperaseEffect), marker="pymcuprog")
        own = types.ModuleType(name)
        own.DEVICE_INFO = dict(good)
        with mock.patch.dict(sys.modules, {name: own}):
            self.assertIn("pymcuprog's own", parts.install_device_info(PART))
            self.assertIs(sys.modules[name], own)  # never replaced
            other = {"device_id": 0xA273, "flash_size_words": 0x2B000, "flash_address_byte": 0x800000,
                     "flash_page_size_bytes": 4, "flash_write_size_bytes": 4, "flash_read_size_bytes": 8,
                     "flash_isolated_erase": False, "flash_chiperase_effect": ChiperaseEffect.NOT_ERASED,
                     "architecture": "PIC24", "interface": "jtag"}
            self.assertEqual(set(other), set(parts.DEPENDS))
            for key, value in other.items():
                with self.subTest(key):
                    own.DEVICE_INFO = dict(good, **{key: value})
                    with self.assertRaisesRegex(LookupError, f"differs .*{key}="):
                        parts.install_device_info(PART)
                    own.DEVICE_INFO = {k: v for k, v in good.items() if k != key}  # missing counts too
                    with self.assertRaisesRegex(LookupError, key):
                        parts.install_device_info(PART)
            self.assertIs(sys.modules[name], own)

    def test_validate_wants_the_bench_verified_values(self):
        import dataclasses
        self.assertEqual({k: getattr(PART, k) for k in parts.VERIFIED["dspic33ck256mc005"]},
                         parts.VERIFIED["dspic33ck256mc005"])
        # each change passes the structural checks, so only the VERIFIED comparison can refuse it
        for key, value in (("device_id", 0xA273), ("fsign_factory", 0xFF7FFE), ("row_words", 64),
                           ("fsign_pc", 0x2BF18), ("erase_page_words", 512), ("flash_words", 0x2B800),
                           ("cfg_begin", 0x2B700)):
            with self.subTest(key), self.assertRaisesRegex(LookupError, f"{key} .*bench-verified"):
                parts.validate(dataclasses.replace(PART, **{key: value}))
        with self.assertRaisesRegex(LookupError, "no bench-verified values"):
            parts.validate(dataclasses.replace(PART, name="dspic33ck512mp605"))


if __name__ == "__main__":
    unittest.main()
