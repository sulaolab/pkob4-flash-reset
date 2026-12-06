"""dbg (prototype debugger) tests with a fake PKOB4 + debug executive -- no hardware, no USB.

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

from pkob4 import cli, dbg, ops  # noqa: E402
from pkob4.gen4 import Gen4Error  # noqa: E402

ICSP = ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
        "EraseChip", "EraseProgmemRange", "WriteProgmem", "WriteProgmemWords")
SCR = {k: k.encode() for k in ICSP}
DBG_SCR = {k: k.encode() for k in dbg.SCRIPTS}
DEV = {0xA77C: {"name": "DSPIC33AK512MPS512", "code": [(0x800000, 0x880000)], "config": [(0x7F3000, 0x7F3800)],
                "dfp": "fake"}}
DE = bytes(range(256)) * 5 + b"\x5a" * 0x40  # 0x540 bytes: 2 rows by WriteProgmem + 0x140 by WriteProgmemWords
FREEZE = b"FREEZE-LIST"


def value(v):
    return b"\x0d" + bytes(19) + struct.pack("<II", 4, v) + bytes(32)


class FakeDe:
    """A PKOB4 (as gen4.Pkob4 / ops use it) with a target that has a debug executive."""

    def __init__(self, zone=DE, attached=False, halted=True, fail=None, bad_write=False, ficd=0xFFFF7F5F, hit=True,
                 stray=None):
        self.zone, self.attached, self.halted, self.ficd = bytearray(zone), attached, halted, ficd
        self.fail, self.bad_write, self.hit, self.pc = fail or {}, bad_write, hit, 0x8005B4
        self.stray = stray  # a PC where the CPU halts on its own (not a breakpoint) after Run
        self.calls, self.params, self.serial = [], [], "FAKE"
        self.ram = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fw_info(self):
        return {"app": "000000", "serial": "FAKE"}

    def target_vdd_mv(self):
        return 3300

    def _hit(self, what, params=b""):
        self.calls.append(what)
        self.params.append((what, params))
        if what in self.fail:
            raise self.fail[what]

    def script(self, what, scr, params=b"", kind=0, data_len=0):
        self._hit(what, params)
        if what == "GetDeviceID":
            return bytes(24) + struct.pack("<I", 0xA77C)
        if what == "EnterDebugMode":
            self.attached, self.halted = True, True
        if what == "EraseTestmemRange":
            self.zone = bytearray(b"\xFF" * len(self.zone))
        if what in ("HoldMCLR",):
            self.attached = False
        de_cmd = what in dbg.SCRIPTS and what not in ("EnterDebugMode", "GetVersionDE", "EraseTestmemRange")
        if de_cmd and not self.attached:
            raise Gen4Error(f"{what}: script error 0xC04")
        if what == "Halt":
            self.halted = True
        if what == "Run":
            self.halted = False
            blk = self.ram.get(0x2E24, bytes(52))
            armed = [struct.unpack_from("<I", blk, 16 + 4 * i)[0] for i in range(5) if blk[0] >> i & 1]
            if self.stray is not None:      # e.g. a software trap, or a halt from another client
                self.halted, self.pc = True, self.stray
            elif armed and self.hit:        # the CPU reaches the first breakpoint at once
                self.halted, self.pc = True, armed[0]
        if what == "SingleStep":
            self.pc += 2
        if what == "GetHaltStatus":
            return value(dbg.HALTED if self.halted else dbg.RUNNING)
        if what == "GetVersionDE":
            return value(0x020206)
        if what == "GetPC":
            return value(self.pc)
        return b"\x0d" + bytes(63)

    def upload(self, what, scr, params, n):
        self._hit(what, params)
        addr = struct.unpack_from("<I", params)[0]
        if what == "ReadProgmem" and addr == 0x7F3010:
            return struct.pack("<I", self.ficd)
        if what == "ReadProgmem":
            out = bytearray(b"\xFF" * n)
            for i in range(n):
                if 0 <= addr + i - dbg.TEST_ZONE < len(self.zone):
                    out[i] = self.zone[addr + i - dbg.TEST_ZONE]
            return bytes(out)
        return bytes(self.ram.get(addr, bytes(n)))[:n].ljust(n, b"\0")

    def download(self, what, scr, params, data):
        self._hit(what, params)
        if what in ("WriteProgmem", "WriteProgmemWords"):
            addr = struct.unpack_from("<I", params)[0] - dbg.TEST_ZONE
            self.zone[addr:addr + len(data)] = b"\0" * len(data) if self.bad_write else data
        if what == "WriteRAM":
            self.ram[struct.unpack_from("<I", params)[0]] = data


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        for p in (mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, ["dsPIC33AK512MPS512"], "fake")),
                  mock.patch.object(ops.packs, "load_devices", return_value=DEV),
                  mock.patch.object(dbg, "load_scripts", return_value=(DBG_SCR, ["dsPIC33AK512MPS512"])),
                  mock.patch.object(dbg, "find_de", return_value=("RIDE_26_fake.hex", DE)),
                  mock.patch.object(dbg, "freeze_list", return_value=FREEZE),
                  mock.patch.object(dbg, "ficd_bkbug", return_value=(0x7F3010, 7)),
                  mock.patch.object(dbg.packs, "CACHE", self.tmp)):
            p.start()
            self.addCleanup(p.stop)

    def dbg(self, pk, *argv):
        self.opened = []

        def opener(serial, setup=True):
            self.opened.append((serial, setup))
            return pk
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ops, "open_tool", side_effect=opener), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["dbg", "--serial", "FAKE", "--backup-dir", self.tmp, *argv])
        return rc, out.getvalue() + err.getvalue()

    def attached(self, **kw):
        """A fake that an earlier `dbg attach` left in debug mode (session file written)."""
        pk = FakeDe(**kw)
        self.assertEqual(self.dbg(pk, "attach")[0], 0)
        pk.calls.clear()
        pk.params.clear()
        pk.attached, pk.halted = True, kw.get("halted", True)
        return pk


class Arguments(Base):
    def test_bad_action_or_number_is_1_and_touches_nothing(self):
        for argv in (["hlt"], ["peek"], ["peek", "x10"], ["poke", "0x4000"], ["peek", "0x4000", "0"],
                     ["peek", "0x4000", "257"], ["poke", "0x4000", "0x100000000"], []):
            with self.subTest(argv=argv):
                rc, _ = self.dbg(FakeDe(), *argv)
                self.assertEqual(rc, 1)
                self.assertEqual(self.opened, [])

    def test_abbreviated_or_unknown_option_is_1_and_touches_nothing(self):
        for bad in ("--ser", "--dry", "--backup", "--verbose", "--retry"):
            with self.subTest(option=bad):
                out = io.StringIO()
                with mock.patch.object(ops, "open_tool") as op, contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(out):
                    rc = cli.main(["dbg", bad, "X", "halt"])
                self.assertEqual(rc, 1)
                op.assert_not_called()

    def test_parse(self):
        self.assertEqual(cli._dbg_actions(["peek", "0x3188", "halt", "peek", "0x4000", "4", "poke", "16", "0x10"]),
                         [("peek", [0x3188, 1]), ("halt", []), ("peek", [0x4000, 4]), ("poke", [16, 16])])

    def test_dry_run_touches_nothing(self):
        rc, out = self.dbg(FakeDe(), "--dry-run", "attach", "run")
        self.assertEqual((rc, self.opened), (0, []))
        self.assertIn("attach run", out)


class Attach(Base):
    def test_de_present_follows_mdb_order_and_leaves_the_target_halted(self):
        pk = FakeDe()
        rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 0, out)
        icsp_end = pk.calls.index("ExitTMOD")
        self.assertEqual(pk.calls[icsp_end:icsp_end + 4], ["ExitTMOD", "EnterDebugMode", "GetVersionDE",
                                                           "WritePeripheralFreeze"])
        self.assertNotIn("ReleaseMCLR", pk.calls)  # MDB goes from ExitTMOD straight to EnterDebugMode
        for w in ("EraseTestmemRange", "WriteProgmem", "WriteProgmemWords", "EraseChip"):
            self.assertNotIn(w, pk.calls)
        self.assertEqual(self.opened, [("FAKE", True)])
        self.assertIn("DE version 020206", out)
        self.assertIn(("WritePeripheralFreeze", b""), pk.params)

    def test_de_missing_is_backed_up_then_written_as_mdb_does(self):
        pk = FakeDe(zone=b"\xFF" * len(DE))
        rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 0, out)
        self.assertEqual(bytes(pk.zone), DE)
        writes = [(w, p) for w, p in pk.params if w in ("EraseTestmemRange", "WriteProgmem", "WriteProgmemWords")]
        self.assertEqual(writes, [("EraseTestmemRange", struct.pack("<II", 0x7F0000, 0x540)),
                                  ("WriteProgmem", struct.pack("<II", 0x7F0000, 0x400)),
                                  ("WriteProgmemWords", struct.pack("<II", 0x7F0400, 0x140))])
        baks = [f for f in os.listdir(self.tmp) if f.startswith("testzone_0x7F0000_FAKE_")]
        self.assertEqual(len(baks), 1)
        with open(os.path.join(self.tmp, baks[0]), "rb") as fh:
            self.assertEqual(fh.read(), b"\xFF" * ops.PAGE)  # the page as it was before the erase
        self.assertLess(pk.calls.index("ReadProgmem"), pk.calls.index("EraseTestmemRange"))

    def test_de_verify_failure_releases_the_target_and_is_3(self):  # D-5
        pk = FakeDe(zone=b"\xFF" * len(DE), bad_write=True)
        rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 3)
        self.assertIn("DE verify failed", out)
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])
        self.assertNotIn("EnterDebugMode", pk.calls)

    def test_debug_entry_failure_pulses_reset_and_is_3(self):  # D-5
        pk = FakeDe(fail={"GetVersionDE": Gen4Error("GetVersionDE: status 0x07")})
        rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 3, out)
        self.assertEqual(pk.calls[-2:], ["HoldMCLR", "ReleaseMCLR"])

    def test_debug_entry_failure_with_failed_release_is_6_and_quotes_both(self):  # D-5
        pk = FakeDe(fail={"EnterDebugMode": Gen4Error("EnterDebugMode: status 0x07"),
                          "ReleaseMCLR": Gen4Error("ReleaseMCLR: status 0x07")})
        rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 6)
        self.assertIn("EnterDebugMode: status 0x07", out)
        self.assertIn("stuck in reset", out)

    def test_debugger_disabled_image_is_refused_before_anything_is_written(self):  # BKBUG=1: MDB's 0xC07
        pk = FakeDe(zone=bytes([0xFF]) * len(DE), ficd=0xFFFF7FDF)
        rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 3)
        self.assertIn("BKBUG=1", out)
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])  # the image runs again
        for w in ("EraseTestmemRange", "WriteProgmem", "WriteProgmemWords", "EnterDebugMode"):
            self.assertNotIn(w, pk.calls)
        self.assertEqual(os.listdir(self.tmp), [])  # no backup either: nothing was going to be written

    def test_unsupported_device_lets_the_old_image_run(self):
        with mock.patch.object(dbg, "load_scripts", return_value=(DBG_SCR, ["dsPIC33AK128MC106"])):
            pk = FakeDe()
            rc, out = self.dbg(pk, "attach")
        self.assertEqual(rc, 3)
        self.assertIn("debug scripts differ", out)
        self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])
        self.assertNotIn("ReadProgmem", pk.calls)


class Session(Base):
    def test_not_attached_is_3_without_icsp_or_tool_setup(self):
        pk = FakeDe()
        rc, out = self.dbg(pk, "status")
        self.assertEqual(rc, 3)
        self.assertIn("dbg attach", out)
        self.assertEqual(self.opened, [("FAKE", False)])
        self.assertNotIn("EnterTMOD_LV", pk.calls)

    def test_run_sends_mdb_set_up_then_freeze_then_run(self):
        pk = self.attached()
        rc, out = self.dbg(pk, "run")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.opened, [("FAKE", False)])
        seq = [(w, p) for w, p in pk.params if w != "GetHaltStatus"]
        self.assertEqual([w for w, _ in seq], ["WriteRAM"] * 3 + ["WritePeripheralFreeze", "GetPC", "Run"])
        self.assertEqual([struct.unpack_from("<I", p)[0] for w, p in seq[:3]], [0x2E10, 0x2E24, 0x2E6C])
        self.assertEqual(pk.ram[0x2E10], struct.pack("<I", 0x24C2))

    def test_halt_peek_poke_regs(self):
        pk = self.attached(halted=False)
        rc, out = self.dbg(pk, "halt", "poke", "0x4000", "0x12345678", "peek", "0x4000", "regs")
        self.assertEqual(rc, 0, out)
        self.assertIn("halted at PC 0x008005B4", out)
        self.assertIn("0x004000: 0x12345678", out)
        self.assertIn("W15 = ", out)
        self.assertIn(("ReadRAM", struct.pack("<II", dbg.REGS_ADDR, dbg.REGS_LEN)), pk.params)

    def test_memory_access_while_running_is_refused(self):
        for argv in (["peek", "0x3188"], ["poke", "0x4000", "1"], ["regs"], ["pc"]):
            with self.subTest(argv=argv):
                pk = self.attached(halted=False)
                rc, out = self.dbg(pk, *argv)
                self.assertEqual(rc, 3)
                self.assertIn("halt it first", out)
                self.assertFalse({"ReadRAM", "WriteRAM", "GetPC"} & set(pk.calls))

    def test_detach_leaves_the_target_running_and_never_resets_it(self):
        # With FICD.BKBUG=0 a reset parks the CPU at its reset vector: an MCLR pulse would stop the image.
        for halted in (True, False):
            with self.subTest(halted=halted):
                pk = self.attached(halted=halted)
                rc, out = self.dbg(pk, "detach")
                self.assertEqual(rc, 0, out)
                self.assertFalse(pk.halted)
                self.assertFalse({"HoldMCLR", "ReleaseMCLR", "EnterTMOD_LV"} & set(pk.calls))
                self.assertEqual("Run" in pk.calls, halted)
                self.assertEqual(self.opened, [("FAKE", False)])


# What the MPLAB X IDE v6.35 GUI wrote to 0x2E24 before Run with one user breakpoint at 0x812B40
# (JDWP capture 2026-12-06 14:18:58, ak-curio-164); that run halted on the breakpoint.
IDE_ONE_BP = bytes.fromhex("01000000000000000430303030000000402b8100000000000000000000000000"
                           "000000000c0c0000000000000000000000000000")


class Breakpoints(Base):
    def test_set_up_matches_mdb_without_and_the_ide_with_a_breakpoint(self):
        self.assertEqual(dbg.run_set_up()[1][1],
                         bytes(8) + bytes([0x30]) * 5 + bytes(23) + bytes([12, 12]) + bytes(14))  # MDB, no BP
        self.assertEqual(dbg.run_set_up((0x812B40,))[1][1], IDE_ONE_BP)
        self.assertEqual(dbg.run_set_up((0x812B40,))[0], (0x2E10, struct.pack("<I", 0x24C2)))  # not MDB's 0x2402
        two = dbg.run_set_up((0x812B40, 0x812AFC))[1][1]
        self.assertEqual((two[0], two[8:13], two[20:24]), (3, bytes([4, 4, 0x30, 0x30, 0x30]), bytes.fromhex("fc2a8100")))
        with self.assertRaises(ValueError):
            dbg.run_set_up(tuple(range(6)))

    def test_until_writes_the_breakpoint_runs_and_reports_the_hit(self):
        pk = self.attached()
        rc, out = self.dbg(pk, "until", "0x812b40")
        self.assertEqual(rc, 0, out)
        self.assertIn("breakpoint hit: halted at PC 0x00812B40", out)
        seq = [w for w, _ in pk.params if w != "GetHaltStatus"]
        self.assertEqual(seq, ["WriteRAM"] * 3 + ["WritePeripheralFreeze", "GetPC", "Run", "GetPC"])
        self.assertEqual(pk.ram[0x2E24], IDE_ONE_BP)
        self.assertEqual(self.opened, [("FAKE", False)])

    def test_the_next_run_clears_the_breakpoints(self):
        pk = self.attached()
        rc, out = self.dbg(pk, "until", "0x812b40", "run")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pk.ram[0x2E24], dbg.PRE_RUN[1][1])
        self.assertFalse(pk.halted)

    def test_until_without_a_hit_halts_the_target_and_is_3(self):
        pk = self.attached(hit=False)
        with mock.patch.object(dbg.time, "sleep"):
            rc, out = self.dbg(pk, "--timeout", "0.05", "until", "0x812b40")
        self.assertEqual(rc, 3)
        self.assertIn("no breakpoint hit within 0.05 s; halted at PC 0x008005B4", out)
        self.assertIn("Halt", pk.calls)
        self.assertTrue(pk.halted)

    def test_a_halt_away_from_every_breakpoint_is_unexpected_and_3(self):
        pk = self.attached(stray=0x81B80C)
        rc, out = self.dbg(pk, "until", "0x812b40", "0x812afc")
        self.assertEqual(rc, 3, out)
        self.assertIn("unexpected halt at PC 0x0081B80C: not one of the breakpoints (0x812B40, 0x812AFC)", out)
        self.assertNotIn("breakpoint hit", out)
        self.assertTrue(pk.halted)  # left where it stopped, for `pc` / `regs`
        self.assertTrue(issubclass(dbg.UnexpectedHalt, dbg.Gen4Error))

    def test_step_from_a_halt_prints_each_pc(self):
        pk = self.attached()
        rc, out = self.dbg(pk, "step", "3")
        self.assertEqual(rc, 0, out)
        self.assertEqual(pk.calls.count("SingleStep"), 3)
        for i, pc in enumerate((0x8005B6, 0x8005B8, 0x8005BA), 1):
            self.assertIn(f"step {i}: PC 0x{pc:08X}", out)
        self.assertIn("step 1: PC", self.dbg(self.attached(), "step")[1])

    def test_until_and_step_while_running_are_refused(self):
        for argv in (["until", "0x812b40"], ["step"]):
            with self.subTest(argv=argv):
                pk = self.attached(halted=False)
                rc, out = self.dbg(pk, *argv)
                self.assertEqual(rc, 3)
                self.assertIn("halt it first", out)
                self.assertFalse({"Run", "SingleStep", "WriteRAM"} & set(pk.calls))

    def test_bad_counts_are_1_and_touch_nothing(self):
        for argv in (["until"], ["until", "1", "2", "3", "4", "5", "6"], ["step", "0"], ["step", "1001"],
                     ["--timeout", "0", "until", "1"]):
            with self.subTest(argv=argv):
                pk = FakeDe()
                rc, _ = self.dbg(pk, *argv)
                self.assertEqual(rc, 1)
                self.assertEqual(pk.calls, [])

    def test_regs_names_sr_and_fcr(self):
        pk = self.attached()
        pk.ram[dbg.REGS_ADDR] = struct.pack("<58I", *range(58))
        rc, out = self.dbg(pk, "regs")
        self.assertEqual(rc, 0, out)
        self.assertIn("   SR = 0x00000010", out)
        self.assertIn("  FCR = 0x00000038", out)
        self.assertNotIn("+0x40", out)
        self.assertIn("+0x44 = 0x00000011", out)


class FlashDebug(Base):
    """flash --debug: FICD.BKBUG cleared in a copy of the HEX, then attach + run on the same connection."""

    def flash(self, pk, hexfile, *argv):
        self.programmed = []

        def program(t, h, full=True, log=print):
            self.programmed.append(h)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ops, "open_tool", return_value=pk), \
                mock.patch.object(ops.Target, "program", program), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["flash", "--serial", "FAKE", "--hex", hexfile, *argv])
        return rc, out.getvalue() + err.getvalue()

    def hexfile(self, ficd=0xFFFF7FDF):
        from intelhex import IntelHex
        h = IntelHex()
        h.puts(0x800000, bytes(range(16)))
        if ficd is not None:
            h.puts(0x7F3010, struct.pack("<I", ficd))
        path = os.path.join(self.tmp, "app.hex")
        h.write_hex_file(path)
        return path

    def test_bkbug_is_cleared_then_attached_and_left_running(self):
        path = self.hexfile()
        with open(path, "rb") as fh:
            before = fh.read()
        pk = FakeDe()
        rc, out = self.flash(pk, path, "--debug")
        self.assertEqual(rc, 0, out)
        (h,) = self.programmed
        self.assertEqual(struct.unpack("<I", bytes(h.tobinarray(start=0x7F3010, size=4)))[0], 0xFFFF7F5F)
        self.assertEqual(bytes(h.tobinarray(start=0x800000, size=16)), bytes(range(16)))
        self.assertIn("FICD 0x7F3010 0xFFFF7FDF -> 0xFFFF7F5F (BKBUG=0, bit 7)", out)
        self.assertIn("attached (DE 020206) and running", out)
        self.assertLess(pk.calls.index("EnterDebugMode"), pk.calls.index("Run"))
        self.assertFalse(pk.halted)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), before)  # the HEX file itself is not changed

    def test_hex_without_ficd_is_3_and_nothing_is_programmed(self):
        pk = FakeDe()
        rc, out = self.flash(pk, self.hexfile(ficd=None), "--debug")
        self.assertEqual(rc, 3, out)
        self.assertIn("no FICD word at 0x7F3010", out)
        self.assertEqual(self.programmed, [])
        self.assertNotIn("EnterDebugMode", pk.calls)

    def test_debug_preconditions_are_checked_before_any_erase_or_write(self):
        cases = {  # what is missing -> exit code, text
            "debug scripts": (mock.patch.object(dbg, "load_scripts", side_effect=FileNotFoundError("no scripts.xml")),
                              2, "no scripts.xml"),
            "device support": (mock.patch.object(dbg, "load_scripts", return_value=(DBG_SCR, ["dsPIC33AK128MC106"])),
                               3, "debug scripts differ"),
            "DE file": (mock.patch.object(dbg, "find_de", side_effect=FileNotFoundError("no RIDE_*.hex")), 2,
                        "no RIDE_*.hex"),
            "freeze list": (mock.patch.object(dbg, "freeze_list", side_effect=LookupError("no freeze bits")), 2,
                            "no freeze bits"),
            "FICD": (mock.patch.object(dbg, "ficd_bkbug", side_effect=LookupError("no FICD")), 2, "no FICD"),
        }
        for name, (patch, code, text) in cases.items():
            with self.subTest(missing=name), patch:
                pk = FakeDe()
                rc, out = self.flash(pk, self.hexfile(), "--debug", "--retry", "2")
                self.assertEqual(rc, code, out)
                self.assertIn(text, out)
                self.assertEqual(self.programmed, [])  # nothing erased or written
                self.assertEqual(pk.calls[-2:], ["ExitTMOD", "ReleaseMCLR"])  # the old image runs again
                self.assertNotIn("EnterDebugMode", pk.calls)

    def test_attach_failure_after_programming_is_7_and_not_reflashed(self):
        pk = FakeDe(fail={"EnterDebugMode": Gen4Error("EnterDebugMode: status 0x07")})
        rc, out = self.flash(pk, self.hexfile(), "--debug", "--retry", "2")
        self.assertEqual(rc, 7, out)
        self.assertEqual(len(self.programmed), 1)  # --retry 2 does not program the chip again
        self.assertNotIn("attempt 2", out)
        self.assertIn("programmed and verified (BKBUG=0), but debug attach/run failed", out)
        self.assertIn("EnterDebugMode: status 0x07", out)
        self.assertIn("exit=7", out)

    def test_run_failure_after_attach_is_7_too(self):
        pk = FakeDe(fail={"Run": Gen4Error("Run: status 0x07")})
        rc, out = self.flash(pk, self.hexfile(), "--debug", "--retry", "1")
        self.assertEqual((rc, len(self.programmed)), (7, 1), out)
        self.assertIn("Run: status 0x07", out)

    def test_attach_failure_that_leaves_the_target_in_reset_is_6(self):
        pk = FakeDe(fail={"EnterDebugMode": Gen4Error("EnterDebugMode: status 0x07"),
                          "ReleaseMCLR": Gen4Error("ReleaseMCLR: status 0x07")})
        rc, out = self.flash(pk, self.hexfile(), "--debug", "--retry", "2")
        self.assertEqual((rc, len(self.programmed)), (6, 1), out)
        self.assertIn("debug attach failed", out)

    def test_debug_with_reset_or_fast_is_1_and_touches_nothing(self):
        for extra in ("--reset-after-flash", "--fast"):
            with self.subTest(extra=extra):
                pk = FakeDe()
                rc, _ = self.flash(pk, self.hexfile(), "--debug", extra)
                self.assertEqual(rc, 1)
                self.assertEqual(pk.calls, [])

    def test_without_debug_the_hex_goes_out_unchanged(self):
        pk = FakeDe()
        rc, out = self.flash(pk, self.hexfile())
        self.assertEqual(rc, 0, out)
        ficd = struct.unpack("<I", bytes(self.programmed[0].tobinarray(start=0x7F3010, size=4)))[0]
        self.assertEqual(ficd, 0xFFFF7FDF)
        self.assertNotIn("EnterDebugMode", pk.calls)


class PackData(unittest.TestCase):
    PIC = """<edc:PIC edc:name="DSPIC33AK512MPS512">
  <edc:Freeze edc:addr="0x2E10">
    <edc:FreezeBit edc:freezeval="1" edc:pos="14"/>
  </edc:Freeze>
  <edc:SFRDef edc:cname="A" edc:_addr="0x800"><edc:SFRModeList/><edc:FreezeBit edc:freezeval="1" edc:name="A" edc:pos="14"/></edc:SFRDef>
  <edc:SFRDef edc:cname="B" edc:_addr="0x900"><edc:SFRModeList/></edc:SFRDef>
  <edc:SFRDef edc:cname="C" edc:_addr="0x2C8"><edc:FreezeBit edc:freezeval="1" edc:name="C" edc:pos="10"/></edc:SFRDef>
</edc:PIC>"""

    def test_freeze_list_is_every_freeze_bit_in_document_order_then_the_global_one(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "edc"))
        with open(os.path.join(d, "edc", "dsPIC33AK512MPS512.PIC"), "w", encoding="utf-8") as fh:
            fh.write(self.PIC)
        got = dbg.freeze_list({"name": "DSPIC33AK512MPS512", "dfp": d})
        want = struct.pack("<I", 3) + b"".join(struct.pack("<III", a, ~(1 << p) & 0xFFFFFFFF, 1 << p)
                                               for a, p in ((0x800, 14), (0x2C8, 10), (0x2E10, 14)))
        self.assertEqual(got, want)

    def test_find_de_takes_the_only_ride_file_at_the_test_zone(self):
        from intelhex import IntelHex
        d = tempfile.mkdtemp()
        for name, addr in (("RIDE_01_A_010102.hex", 0x0), ("RIDE_26_020206.hex", 0x7F0000), ("PK3DE_x.hex", 0x7F0000)):
            h = IntelHex()
            h.puts(addr, b"\x01\x02\x03\x04\x05")
            h.write_hex_file(os.path.join(d, name))
        with mock.patch.object(dbg.packs, "scripts_xml", return_value=os.path.join(d, "scripts.xml")):
            path, img = dbg.find_de()
            self.assertEqual(os.path.basename(path), "RIDE_26_020206.hex")
            self.assertEqual(img, b"\x01\x02\x03\x04\x05" + b"\xFF" * 11)  # padded to a quad-word
            h = IntelHex()
            h.puts(0x7F0000, b"\x09")
            h.write_hex_file(os.path.join(d, "RIDE_27_999999.hex"))
            with self.assertRaises(FileNotFoundError):
                dbg.find_de()  # two candidates: refuse rather than guess


if __name__ == "__main__":
    unittest.main()
