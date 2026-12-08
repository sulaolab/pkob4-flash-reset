"""nedbg on the dsPIC33AK512MPS506 (EV17P63A Curiosity Nano) without a board: the AK part of the DFP
(.PIC) reading, the HEX range and boot-mode check, pymcuprog's own device info check, the size checks of
every whole-memory read, the backup read-back, and the flash / reset flow against the fake pymcuprog
Backend of test_nedbg (extended with the config_words memory and whole-flash reads).

The dsPIC33CK tests in test_nedbg.py are not changed by the AK support; they run as they are.
run:  python -m unittest discover -s tests -v
"""
import collections
import dataclasses
import glob
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import test_nedbg as T  # noqa: E402  (the fake Backend and the CLI harness)
from intelhex import IntelHex  # noqa: E402

from nedbg import cli, hexprep, parts  # noqa: E402


def boot_dcr(name, addr):
    """The DCRDef of FBOOT / FBOOTBKUP as dsPIC33AK-MP_DFP 1.7.283 has it (descriptions left out)."""
    return (f'<edc:DCRDef edc:cname="{name}" edc:factorydefault="0xffffffff" edc:impl="0x7" edc:_addr="{addr}">\n'
            '  <edc:DCRModeList><edc:DCRMode edc:id="DS.0">\n'
            '  <edc:DCRFieldDef edc:cname="BTMODE" edc:mask="0x3" edc:nzwidth="0x2">\n'
            '  <edc:DCRFieldSemantic edc:cname="SINGLE" edc:when="(field &amp; 0x3) == 0x3"/>\n'
            '  <edc:DCRFieldSemantic edc:cname="DUAL" edc:when="(field &amp; 0x3) == 0x2"/>\n'
            '  <edc:DCRFieldSemantic edc:cname="DUALPROT" edc:when="(field &amp; 0x3) == 0x1"/>\n'
            '  </edc:DCRFieldDef>\n'
            '  <edc:DCRFieldDef edc:cname="PROG" edc:mask="0x1" edc:nzwidth="0x1">\n'
            '  <edc:DCRFieldSemantic edc:cname="ON" edc:when="(field &amp; 0x1) == 0x0"/>\n'
            '  </edc:DCRFieldDef>\n'
            '  </edc:DCRMode></edc:DCRModeList>\n'
            '  </edc:DCRDef>\n')


# Shortened from dsPIC33AK-MP_DFP 1.7.283 edc/DSPIC33AK512MPS506.PIC: the single-partition map, both
# dual-partition maps (whose second configuration area 0x7FB000 must not be taken) and the boot
# configuration sectors (FBOOT / FBOOTBKUP) that sit outside every subspace.
PIC_AK = """<edc:PIC edc:name="dsPIC33AK512MPS506">
  <edc:Programming edc:erasepagesize="1024" edc:haslvp2="true" edc:memtech="ee" edc:pagesize="1024">
  <edc:ProgrammingRowSize edc:addressablesize="4096" edc:nzsize="1024" edc:progop="rowerase" edc:sizeunits="words"/>
  <edc:ProgrammingRowSize edc:nzsize="128" edc:progop="pgm" edc:sizeunits="words"/>
  </edc:Programming>
  <edc:ProgramSpace>
  <edc:DeviceIDSector edc:beginaddr="0x7C2000" edc:endaddr="0x7C2004" edc:regionid="devid" edc:value="0x0A779"/>
  <edc:ProgramSubspace edc:beginaddr="0x800000" edc:endaddr="0x880000" edc:id="only" edc:partitionmode="single">
  <edc:ConfigFuseSector edc:beginaddr="0x7F3000" edc:endaddr="0x7F3800" edc:regionid="cfgmema1"></edc:ConfigFuseSector>
  <edc:ConfigFuseSector edc:beginaddr="0x7F3800" edc:endaddr="0x7F4000" edc:regionid="cfgmema1backup"></edc:ConfigFuseSector>
  <edc:ConfigFuseSector edc:beginaddr="0x7F4000" edc:endaddr="0x7F40D0" edc:regionid="cfgmemb"></edc:ConfigFuseSector>
  <edc:ConfigFuseSector edc:beginaddr="0x7F4800" edc:endaddr="0x7F48D0" edc:regionid="cfgmembbackup"></edc:ConfigFuseSector>
  <edc:CodeSector edc:beginaddr="0x801000" edc:endaddr="0x880000" edc:regionid="program"/>
  </edc:ProgramSubspace>
  <edc:ProgramSubspace edc:beginaddr="0x800000" edc:endaddr="0x840000" edc:id="first" edc:partitionmode="dual">
  <edc:ConfigFuseSector edc:beginaddr="0x7F3000" edc:endaddr="0x7F3800" edc:regionid="cfgmema1"></edc:ConfigFuseSector>
  <edc:CodeSector edc:beginaddr="0x801000" edc:endaddr="0x840000" edc:regionid="program"/>
  </edc:ProgramSubspace>
  <edc:ProgramSubspace edc:beginaddr="0xC00000" edc:endaddr="0xC40000" edc:id="second" edc:partitionmode="dual">
  <edc:ConfigFuseSector edc:beginaddr="0x7FB000" edc:endaddr="0x7FB800" edc:regionid="cfgmema2"></edc:ConfigFuseSector>
  <edc:ConfigFuseSector edc:beginaddr="0x7FB800" edc:endaddr="0x7FC000" edc:regionid="cfgmema2backup"></edc:ConfigFuseSector>
  <edc:CodeSector edc:beginaddr="0xC01000" edc:endaddr="0xC40000" edc:regionid="program"/>
  </edc:ProgramSubspace>
  <edc:ConfigFuseSector edc:beginaddr="0x7F40D0" edc:endaddr="0x7F40D4" edc:regionid="bootcfg">
""" + boot_dcr("FBOOT", "0x7F40D0") + """  </edc:ConfigFuseSector>
  <edc:ConfigFuseSector edc:beginaddr="0x7F48D0" edc:endaddr="0x7F48D4" edc:regionid="bootcfgbackup">
""" + boot_dcr("FBOOTBKUP", "0x7F48D0") + """  </edc:ConfigFuseSector>
  </edc:ProgramSpace>
</edc:PIC>
"""
PIC_AK_PATH = os.path.join("packs", "dsPIC33AK-MP_DFP", "1.7.283", "edc", "DSPIC33AK512MPS506.PIC")
AK = parts.validate(parts.parse_pic(PIC_AK, "dspic33ak512mps506", PIC_AK_PATH, "scripts_ak"))
CFG, CFG_SIZE = 0x7F3000, 0x2000
FLASH, FLASH_SIZE = 0x800000, 0x80000
FICD, FICDBKUP, FBOOT, FBOOTBKUP = 0x7F3010, 0x7F3810, 0x7F40D0, 0x7F48D0
# what an XC-DSC build for the EV17P63A carries: FICD / FICDBKUP (factory 0xFFFFFFDF), FBOOT / FBOOTBKUP
# (0xFFFFFFFF), and program flash from 0x800000
APP = {FICD: 0xFFFFFFDF, FICDBKUP: 0xFFFFFFDF, FBOOT: 0xFFFFFFFF, FBOOTBKUP: 0xFFFFFFFF,
       0x800000: 0x008005B4, 0x800004: 0x00800914, 0x801000: 0x12345678}
# FBOOT values that are not erased, with the fields the refusal names (BTMODE bits 1:0, PROG bit 2)
NOT_SINGLE = (("Dual Boot", 0xFFFFFFFA, "BTMODE 10 = Dual Boot, PROG 0 = programmed"),
              ("Protected Dual Boot", 0xFFFFFFF9, "BTMODE 01 = Protected Dual Boot, PROG 0 = programmed"),
              ("Reserved", 0xFFFFFFF8, "BTMODE 00 = Reserved, PROG 0 = programmed"))

# what pymcuprog's read_memory returns, one per memory read
Seg = collections.namedtuple("Seg", "data memory_info")


def meminfo(name):
    """The parts of pymcuprog 3.19.4.61's memory_info for the two dsPIC33AK memories the flow reads."""
    lo, size = {"flash": (FLASH, FLASH_SIZE), "config_words": (CFG, CFG_SIZE)}[name]
    return {"name": name, "address": lo, "size": size, "hexfile_address": lo, "hexfile_size": size}


def write_ak_hex(path, words):
    """words: {byte address: 32-bit value} -> dsPIC33AK HEX (4 bytes per word, no phantom byte)."""
    ih = IntelHex()
    for a, v in words.items():
        for i in range(4):
            ih[a + i] = (v >> (8 * i)) & 0xFF
    ih.write_hex_file(path)


class AkRec(T.Rec):
    """The fake pymcuprog of test_nedbg plus the AK's whole-memory reads. A config_words read returns what
    the write put there (blank elsewhere) with `cfg_extra` {byte address: value} on top; a flash read
    returns `flash_image` (blank by default). `cfg_after` {byte address: value} goes on top only once the
    write has run (the chip changed by the programming). Knobs (n counts the reads of one memory from 1):
      shape {(memory, n): how}  the n-th read (n=0: every read) comes back "empty", "short" (half),
                                "unaligned" (one byte short), "long" (4 bytes more), "two" (two segments),
                                "none" (no segment) or "address" (memory_info of another address)
      cfg_read_fails n          the n-th config_words read raises
      hang "config read <n>"    the n-th config_words read blocks until the watchdog fires
      backup_damage             "drop" / "flip": the fake HEX writer leaves out the last byte / changes one"""

    def __init__(self):
        super().__init__()
        self.dev_id = 0xA779
        self.cfg_extra = {}
        self.cfg_after = {}
        self.cfg_read_fails = None
        self.flash_image = None
        self.shape = {}
        self.reads = {}
        self.backup_damage = None
        self.segments = None
        rec = self
        Backend, SessionConfig, Conn, _ = self.mods

        class AkBackend(Backend):
            def read_memory(self, name, offset=0, numbytes=0):
                if numbytes or name not in ("flash", "config_words"):
                    return super().read_memory(name, offset, numbytes)
                rec.ops.append(("read", name, offset, numbytes))
                rec.reads[name] = n = rec.reads.get(name, 0) + 1
                if name == "config_words":
                    if rec.hang == f"config read {n}":
                        rec.unhang.wait(5)
                        raise RuntimeError("config read: unblocked by the test")
                    if rec.cfg_read_fails == n:
                        raise RuntimeError("read: no response")
                    data = bytearray([0xFF] * CFG_SIZE)
                    for a, b in (rec.written.todict().items() if rec.written is not None else ()):
                        if isinstance(a, int) and CFG <= a < CFG + CFG_SIZE:
                            data[a - CFG] = b
                    after = rec.cfg_after if rec.written is not None else {}
                    for a, v in {**rec.cfg_extra, **after}.items():
                        data[a - CFG:a - CFG + 4] = v.to_bytes(4, "little")
                else:
                    data = bytearray(rec.flash_image if rec.flash_image is not None else [0xFF] * FLASH_SIZE)
                info = meminfo(name)
                how = rec.shape.get((name, n), rec.shape.get((name, 0)))
                data = {"empty": bytearray(), "short": data[:len(data) // 2], "unaligned": data[:-1],
                        "long": data + bytearray(4)}.get(how, data)
                if how == "address":
                    info = dict(info, address=info["address"] + 0x1000)
                return {"two": [Seg(data, info)] * 2, "none": []}.get(how, [Seg(data, info)])

        def write_memories_to_hex(path, segments):
            """pymcuprog's write_memories_to_hex for these memories: each segment at its hexfile_address."""
            rec.ops.append(("backup", path))
            rec.backup, rec.segments = path, segments
            ih = IntelHex()
            for seg in segments:
                ih.frombytes(bytes(seg.data), offset=seg.memory_info["hexfile_address"])
            if rec.backup_damage == "drop":
                del ih[ih.maxaddr()]
            elif rec.backup_damage == "flip":
                ih[FLASH + 0x100] ^= 0x01
            ih.write_hex_file(path)

        self.mods = (AkBackend, SessionConfig, Conn, write_memories_to_hex)


class AkCase(T.CliCase):
    def setUp(self):
        super().setUp()
        self.rec = AkRec()
        parts.find.return_value = AK
        write_ak_hex(self.hex, APP)

    def flash(self, *extra):
        return self.run_cli("flash", "--serial", T.SERIAL, "--device", "dsPIC33AK512MPS506", "--hex", self.hex, *extra)

    def cfg_reads(self):
        return self.rec.ops.count(("read", "config_words", 0, 0))


class AkFlash(AkCase):
    def test_flash_writes_the_hex_as_it_is_and_reads_the_configuration_words_back(self):
        with open(self.hex, "rb") as fh:
            before = fh.read()
        rc, out, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "read", "erase", "write", "verify", "read",
                                            "end", "disconnect"])
        self.assertEqual(self.rec.ops[1], ("start", "dspic33ak512mps506", "scripts_ak"))
        self.assertEqual(self.rec.ops[3], ("read", "config_words", 0, 0))  # the boot-mode check
        self.assertEqual(self.rec.ops[7], ("read", "config_words", 0, 0))  # the read-back
        mine = IntelHex()
        mine.fromfile(self.hex, format="hex")
        self.assertEqual(self.rec.written.todict(), mine.todict())  # nothing added (no FSIGN on this part)
        with open(self.hex, "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertIn("FBOOT / FBOOTBKUP erased (Single Boot)", out)
        self.assertIn("verify PASS", out)
        self.assertIn("configuration read-back: 0x7F3010=FFFFFFDF, 0x7F3810=FFFFFFDF, 0x7F40D0=FFFFFFFF, "
                      "0x7F48D0=FFFFFFFF as written; every other word blank", out)
        self.assertNotIn("FSIGN", out)
        parts.install_device_info.assert_called_once_with(AK)
        self.assertEqual(err, "")

    def test_the_same_flow_with_pymcuprogs_own_session_flags(self):
        self.rec.real_flags = True
        rc, _, err = self.flash("--reset-after-flash")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "read", "erase", "write", "verify", "read",
                                            "hold", "release", "end", "programmer stop", "disconnect"])

    def test_reset_after_flash_releases_the_target(self):
        rc, out, _ = self.flash("--reset-after-flash")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names()[8:], ["hold", "release", "disconnect"])
        self.assertIn("reset released", out)

    def test_dry_run_sends_nothing_and_names_the_configuration_words(self):
        rc, out, _ = self.flash("--dry-run", "--reset-after-flash")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.ops, [])
        self.assertIn("configuration words in the HEX (written as they are): 0x7F3010=FFFFFFDF", out)
        self.assertIn("configuration read (Single Boot check) + erase + write + verify + configuration read-back "
                      "+ reset. Nothing sent.", out)
        self.assertIn("dsPIC33AK-MP_DFP 1.7.283", out)

    def test_verify_failure_is_3_and_reads_nothing_back(self):
        self.rec.verify = False
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("verify FAILED", err)
        self.assertIn(cli.FLASH_STATE["written"], err)
        self.assertEqual(self.cfg_reads(), 1)  # the boot-mode check only

    def test_a_configuration_word_not_as_written_is_3(self):
        self.rec.cfg_extra = {FICD: 0xFFFF7F5F}
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("0x7F3010 HEX FFFFFFDF read FFFF7F5F", err)
        self.assertIn(cli.FLASH_STATE["ak_cfg_bad"], err)
        self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])

    def test_a_failed_read_back_is_3_and_says_the_image_is_verified(self):
        self.rec.cfg_read_fails = 2
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("configuration read-back FAILED (RuntimeError: read: no response)", err)
        self.assertIn(cli.FLASH_STATE["ak_verified"], err)

    def test_a_word_outside_the_hex_that_is_not_blank_is_named_only(self):
        self.rec.cfg_extra = {CFG: 0xFFFFFFF0}
        rc, out, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertIn("not in the HEX and not blank: 0x7F3000=FFFFFFF0", out)
        self.assertIn("warning: configuration word(s) not in the HEX and not blank after the erase: "
                      "0x7F3000=FFFFFFF0", err)

    def test_device_id_of_another_part_writes_nothing(self):
        self.rec.dev_id = 0xA272
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("Device ID 0xA272 is not dspic33ak512mps506 (0xA779)", err)
        self.assertNotIn("erase", self.rec.names())
        self.assertIn(cli.FLASH_STATE["untouched"], err)

    def test_a_hex_outside_the_memory_map_is_refused_before_usb(self):
        write_ak_hex(self.hex, {0x800000: 0, 0x7FB010: 0xFFFFFFDF})  # dual-partition FICD of partition 2
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("outside dspic33ak512mps506", err)
        self.assertEqual(self.rec.ops, [])

    def test_reset_checks_the_device_then_pulses(self):
        rc, _, _ = self.run_cli("reset", "--serial", T.SERIAL, "--device", "dsPIC33AK512MPS506")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "hold", "release", "disconnect"])


class AkBootMode(AkCase):
    """FBOOT / FBOOTBKUP: only Single Boot (both absent or erased) is handled, in the HEX and on the target."""

    def test_a_hex_without_fboot_flashes(self):
        write_ak_hex(self.hex, {a: v for a, v in APP.items() if a not in (FBOOT, FBOOTBKUP)})
        rc, out, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertIn("configuration read-back: 0x7F3010=FFFFFFDF, 0x7F3810=FFFFFFDF as written", out)

    def test_a_hex_that_is_not_single_boot_is_refused_before_usb(self):
        cases = [(what, {**APP, FBOOT: v}, f"FBOOT 0x7F40D0 = 0x{v:08X} ({text})") for what, v, text in NOT_SINGLE]
        cases.append(("FBOOTBKUP alone", {**APP, FBOOTBKUP: 0xFFFFFFFA},
                      "FBOOTBKUP 0x7F48D0 = 0xFFFFFFFA (BTMODE 10 = Dual Boot"))
        for what, words, text in cases:
            with self.subTest(what):
                write_ak_hex(self.hex, words)
                rc, _, err = self.flash()
                self.assertEqual(rc, 3)
                self.assertIn(text, err)
                self.assertIn("refused before the target is touched", err)
                self.assertIn("Single Boot is set by erasing FBOOT (Flash Programming Specification, section 1.6)",
                              err)
                self.assertEqual(self.rec.ops, [])

    def test_a_target_that_is_not_in_single_boot_is_refused_before_the_erase(self):
        cases = [(what, FBOOT, v, text) for what, v, text in NOT_SINGLE]
        cases.append(("FBOOTBKUP alone", FBOOTBKUP, 0xFFFFFFFA, "BTMODE 10 = Dual Boot"))
        for what, ad, v, text in cases:
            with self.subTest(what):
                self.rec = AkRec()
                self.rec.cfg_extra = {ad: v}
                out_hex = os.path.join(self.tmp, "before.hex")
                rc, _, err = self.flash("--backup-before", out_hex)
                self.assertEqual(rc, 3)
                self.assertIn(f"the target is not in Single Boot mode: {'FBOOT' if ad == FBOOT else 'FBOOTBKUP'} "
                              f"0x{ad:06X} = 0x{v:08X} ({text}", err)
                self.assertIn("not supported (use drag-and-drop or MPLAB X)", err)
                self.assertIn(cli.FLASH_STATE["untouched"], err)
                self.assertEqual(self.cfg_reads(), 1)
                for op in ("erase", "write", "backup"):
                    self.assertNotIn(op, self.rec.names())
                self.assertNotIn(("read", "flash", 0, 0), self.rec.ops)  # no backup read either
                self.assertFalse(os.path.exists(out_hex))

    def test_a_target_left_not_in_single_boot_after_programming_is_3(self):
        # The HEX does not hold FBOOT / FBOOTBKUP, so the as-written check does not see them: the Single Boot
        # check of the read-back must, and it is exit 3, not a warning.
        no_boot = {a: v for a, v in APP.items() if a not in (FBOOT, FBOOTBKUP)}
        cases = [(what, FBOOT, v, text) for what, v, text in NOT_SINGLE]
        cases.append(("FBOOTBKUP alone", FBOOTBKUP, 0xFFFFFFFA, "BTMODE 10 = Dual Boot"))
        for what, ad, v, text in cases:
            with self.subTest(what):
                self.rec = AkRec()
                self.rec.cfg_after = {ad: v}
                write_ak_hex(self.hex, no_boot)
                rc, out, err = self.flash("--reset-after-flash")
                self.assertEqual(rc, 3)
                self.assertIn(f"after programming, the target is not in Single Boot mode: "
                              f"{'FBOOT' if ad == FBOOT else 'FBOOTBKUP'} 0x{ad:06X} = 0x{v:08X} ({text}", err)
                self.assertIn("Single Boot is set by erasing FBOOT", err)
                self.assertIn(cli.FLASH_STATE["ak_cfg_bad"], err)
                self.assertIn("FBOOT / FBOOTBKUP not erased = not Single Boot", err)
                self.assertNotIn("warning: configuration word(s) not in the HEX", err)
                self.assertNotIn("configuration read-back:", out)
                self.assertEqual(self.cfg_reads(), 2)  # the boot-mode check and the read-back
                self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])

    def test_a_hex_with_erased_fboot_read_back_otherwise_is_3(self):
        # FBOOT in the HEX (erased) but read back otherwise: the as-written check names it first.
        self.rec.cfg_after = {FBOOT: 0xFFFFFFFE}
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("0x7F40D0 HEX FFFFFFFF read FFFFFFFE", err)
        self.assertIn(cli.FLASH_STATE["ak_cfg_bad"], err)

    def test_fboot_erased_before_and_after_programming_flashes(self):
        write_ak_hex(self.hex, {a: v for a, v in APP.items() if a not in (FBOOT, FBOOTBKUP)})
        self.rec.cfg_after = {CFG: 0xFFFFFFF0}  # a word that is not a boot word stays a warning
        rc, out, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertIn("warning: configuration word(s) not in the HEX and not blank after the erase: "
                      "0x7F3000=FFFFFFF0", err)
        self.assertNotIn("Single Boot mode", err)


class AkReads(AkCase):
    """Every whole-memory read must be one segment of the memory's full size (pymcuprog does not check it)."""
    BAD = (("empty", "0 bytes of config_words read"), ("short", "4096 bytes of config_words read"),
           ("unaligned", "8191 bytes of config_words read"), ("long", "8196 bytes of config_words read"),
           ("two", "2 segments of config_words, not 1"), ("none", "0 segments of config_words, not 1"),
           ("address", "name / address / HEX address / size ('config_words', 8339456,"))

    def test_the_full_read_back_is_0x2000_bytes(self):
        rc, _, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.reads, {"config_words": 2})

    def test_a_read_before_the_erase_not_of_the_full_size_stops_before_the_erase(self):
        for how, text in self.BAD:
            with self.subTest(how):
                self.rec = AkRec()
                self.rec.shape = {("config_words", 1): how}
                rc, _, err = self.flash()
                self.assertEqual(rc, 3)
                self.assertIn("configuration read before the erase FAILED (ValueError: ", err)
                self.assertIn(text, err)
                self.assertIn(cli.FLASH_STATE["untouched"], err)
                self.assertNotIn("erase", self.rec.names())

    def test_a_read_back_not_of_the_full_size_is_3(self):
        for how, text in self.BAD:
            with self.subTest(how):
                self.rec = AkRec()
                self.rec.shape = {("config_words", 2): how}
                rc, _, err = self.flash()
                self.assertEqual(rc, 3)
                self.assertIn("configuration read-back FAILED (ValueError: ", err)
                self.assertIn(text, err)
                self.assertIn(cli.FLASH_STATE["ak_verified"], err)

    def test_a_hex_without_configuration_words_and_a_short_read_back_is_3(self):
        write_ak_hex(self.hex, {0x800000: 0x008005B4, 0x801000: 0x12345678})
        self.rec.shape = {("config_words", 2): "short"}
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("4096 bytes of config_words read (0x1000), not 0x2000 from 0x7F3000", err)


class AkBackup(AkCase):
    def setUp(self):
        super().setUp()
        self.out_hex = os.path.join(self.tmp, "before.hex")
        self.rec.flash_image = bytes((i * 7 + (i >> 8)) & 0xFF for i in range(FLASH_SIZE))
        self.rec.cfg_extra = {FICD: 0xFFFFFFDF, FICDBKUP: 0xFFFFFFDF, CFG: 0x12345678}

    def check_file(self):
        ih = IntelHex()
        ih.fromfile(self.out_hex, format="hex")
        self.assertEqual(sorted(ih.segments()), [(CFG, CFG + CFG_SIZE), (FLASH, FLASH + FLASH_SIZE)])
        self.assertEqual(bytes(ih.tobinarray(start=FLASH, size=FLASH_SIZE)), self.rec.flash_image)
        cfg = hexprep.ak_words(bytes(ih.tobinarray(start=CFG, size=CFG_SIZE)), CFG)
        self.assertEqual({a: v for a, v in cfg.items() if v != 0xFFFFFFFF}, self.rec.cfg_extra)
        _, words = hexprep.prepare(self.out_hex, AK)  # and it is a HEX this tool takes back for a restore
        self.assertEqual(len(words), CFG_SIZE // 4)

    def test_backup_before_reads_both_memories_and_checks_the_file_before_the_erase(self):
        rc, out, err = self.flash("--backup-before", self.out_hex)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.names()[3:7], ["read", "read", "backup", "erase"])
        self.assertEqual(self.rec.ops[3:5], [("read", "config_words", 0, 0), ("read", "flash", 0, 0)])
        self.assertEqual(self.rec.backup, self.out_hex)
        self.assertEqual([s.memory_info["name"] for s in self.rec.segments], ["flash", "config_words"])
        self.assertIn("backup (flash 0x800000-0x87FFFF + configuration words 0x7F3000-0x7F4FFF, 532480 bytes, "
                      "read back from the file and compared) -> " + self.out_hex, out)
        self.check_file()

    def test_pymcuprogs_own_hex_writer_round_trip(self):
        try:
            from pymcuprog.hexfileutils import write_memories_to_hex
        except ImportError:
            self.skipTest("pymcuprog not installed")
        rec = self.rec

        def real(path, segments):
            rec.ops.append(("backup", path))
            rec.segments = segments
            write_memories_to_hex(path, segments)

        rec.mods = rec.mods[:3] + (real,)
        rc, out, err = self.flash("--backup-before", self.out_hex)
        self.assertEqual(rc, 0, err)
        self.assertIn("532480 bytes, read back from the file and compared", out)
        self.check_file()

    def test_an_incomplete_flash_read_stops_before_the_file_and_the_erase(self):
        for how in ("empty", "short", "unaligned", "long", "two", "address"):
            with self.subTest(how):
                self.rec = AkRec()
                self.rec.shape = {("flash", 1): how}
                rc, _, err = self.flash("--backup-before", self.out_hex)
                self.assertEqual(rc, 3)
                self.assertIn("backup FAILED (ValueError: ", err)
                self.assertIn(f"do not use {self.out_hex}", err)
                self.assertIn(cli.FLASH_STATE["untouched"], err)
                for op in ("backup", "erase"):
                    self.assertNotIn(op, self.rec.names())

    def test_a_backup_file_that_does_not_read_back_stops_before_the_erase(self):
        for damage, text in (("drop", "holds 0x7F3000-0x7F4FFF, 0x800000-0x87FFFE, not"),
                             ("flip", "0x800000-0x87FFFF is not what was read from the chip")):
            with self.subTest(damage):
                self.rec.ops.clear()
                self.rec.backup_damage = damage
                rc, _, err = self.flash("--backup-before", self.out_hex)
                self.assertEqual(rc, 3)
                self.assertIn(text, err)
                self.assertIn(cli.FLASH_STATE["untouched"], err)
                self.assertIn("backup", self.rec.names())
                self.assertNotIn("erase", self.rec.names())


class AkWatchdog(AkCase):
    def setUp(self):
        super().setUp()
        self.exits = []

        def hard_exit(code, msg):
            self.exits.append((code, msg))
            self.rec.unhang.set()

        for p in (mock.patch.object(cli, "_hard_exit", hard_exit),
                  mock.patch.dict(cli.STEP_LIMIT, {"short": 0.2, "long": 0.2})):
            p.start()
            self.addCleanup(p.stop)

    def test_a_configuration_read_before_the_erase_that_hangs_is_6_and_says_nothing_was_erased(self):
        self.rec.hang = "config read 1"
        self.flash()
        self.assertEqual(len(self.exits), 1, self.exits)
        code, msg = self.exits[0]
        self.assertEqual(code, cli.LEAVE_FAILED)
        self.assertIn("configuration read (before the erase) did not finish within 0.2 s", msg)
        self.assertIn(cli.FLASH_STATE["untouched"], msg)

    def test_a_configuration_read_back_that_hangs_is_6_and_says_the_image_is_verified(self):
        self.rec.hang = "config read 2"
        self.flash()
        self.assertEqual(len(self.exits), 1, self.exits)
        code, msg = self.exits[0]
        self.assertEqual(code, cli.LEAVE_FAILED)
        self.assertIn("configuration read-back did not finish within 0.2 s", msg)
        self.assertIn(cli.FLASH_STATE["ak_verified"], msg)


class AkHexPrep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "a.hex")

    def prep(self, words):
        write_ak_hex(self.path, words)
        return hexprep.prepare(self.path, AK)

    def test_a_build_hex_is_taken_as_it_is(self):
        ih, cfg = self.prep(APP)
        self.assertEqual(cfg, {a: v for a, v in APP.items() if a < 0x800000})
        self.assertEqual(ih.todict(), {a + i: (v >> (8 * i)) & 0xFF for a, v in APP.items() for i in range(4)})

    def test_a_word_the_hex_writes_in_part_reads_ff_in_the_rest(self):
        ih = IntelHex()
        ih[FICD] = 0xDF
        ih.write_hex_file(self.path)
        self.assertEqual(hexprep.prepare(self.path, AK)[1], {FICD: 0xFFFFFFDF})

    def test_a_read_back_backup_is_accepted(self):
        words = {CFG + o: 0xFFFFFFFF for o in range(0, CFG_SIZE, 4)}
        words.update({FICD: 0xFFFFFFDF, FICDBKUP: 0xFFFFFFDF})
        words.update({0x800000 + o: 0xFFFFFFFF for o in range(0, 0x1000, 4)})
        _, cfg = self.prep(words)
        self.assertEqual(len(cfg), CFG_SIZE // 4)
        self.assertEqual({a: v for a, v in cfg.items() if v != 0xFFFFFFFF}, {FICD: 0xFFFFFFDF, FICDBKUP: 0xFFFFFFDF})

    def test_data_outside_the_flash_and_the_configuration_words_is_refused(self):
        for what, words in (("below the configuration words", {0x7F2FFC: 0}),
                            ("after the configuration words", {0x7F5000: 0}),
                            ("dual-partition configuration area", {0x7FB010: 0xFFFFFFDF}),
                            ("after the flash", {0x880000: 0}),
                            ("dual-partition second flash", {0xC01000: 0}),
                            ("address 0 (a dsPIC33CK HEX)", {0x0: 0x040200}),
                            ("across the end of the configuration words", {0x7F4FFC: 0, 0x7F5000: 0})):
            with self.subTest(what), self.assertRaisesRegex(ValueError, "outside"):
                self.prep(words)

    def test_fboot_absent_or_erased_is_taken(self):
        for what, words in (("erased", APP),
                            ("absent", {a: v for a, v in APP.items() if a not in (FBOOT, FBOOTBKUP)}),
                            ("FBOOT alone, erased", {FICD: 0xFFFFFFDF, FBOOT: 0xFFFFFFFF})):
            with self.subTest(what):
                self.assertEqual(self.prep(words)[1], {a: v for a, v in words.items() if a < 0x800000})
        ih = IntelHex()  # one byte of FBOOT in the HEX: the rest reads FF, so the word is erased
        ih[FBOOT] = 0xFF
        ih.write_hex_file(self.path)
        self.assertEqual(hexprep.prepare(self.path, AK)[1], {FBOOT: 0xFFFFFFFF})

    def test_fboot_or_fbootbkup_not_erased_is_refused(self):
        cases = [(what, FBOOT, v, text) for what, v, text in NOT_SINGLE]
        cases += [("Dual Boot, PROG not programmed", FBOOT, 0xFFFFFFFE, "BTMODE 10 = Dual Boot, PROG 1 = not programmed"),
                  ("Single Boot written (BTMODE 11, PROG 0)", FBOOT, 0xFFFFFFFB, "BTMODE 11 = Single Boot, PROG 0"),
                  ("unimplemented bits not 1", FBOOT, 0x7FFFFFFF, "BTMODE 11 = Single Boot, PROG 1 = not programmed, "
                                                                  "unimplemented bits not 1"),
                  ("FBOOTBKUP alone", FBOOTBKUP, 0xFFFFFFF9, "BTMODE 01 = Protected Dual Boot")]
        for what, ad, v, text in cases:
            with self.subTest(what), self.assertRaises(ValueError) as cm:
                self.prep({**APP, ad: v})
            self.assertIn(f"0x{ad:06X} = 0x{v:08X} ({text}", str(cm.exception))
            self.assertIn("Dual-partition images are not supported (the HEX is not changed)", str(cm.exception))
        ih = IntelHex()  # one byte of FBOOT written as 0xFA: the word is 0xFFFFFFFA with the FF padding
        ih[FBOOT] = 0xFA
        ih.write_hex_file(self.path)
        with self.assertRaisesRegex(ValueError, "FBOOT 0x7F40D0 = 0xFFFFFFFA \\(BTMODE 10 = Dual Boot"):
            hexprep.prepare(self.path, AK)

    def test_ak_word(self):
        self.assertEqual(hexprep.ak_word(bytes([0, 0, 0, 0, 0xDF, 0xFF, 0xFF, 0xFF]), 4), 0xFFFFFFDF)
        self.assertEqual(hexprep.ak_words(bytes([0xDF, 0xFF, 0xFF, 0xFF, 1, 2]), CFG), {CFG: 0xFFFFFFDF})

    def test_ak_check_backup(self):
        regions = [(FLASH, bytes(range(256)) * 4), (CFG, b"\xff" * 64)]
        ih = IntelHex()
        for lo, d in regions:
            ih.frombytes(d, offset=lo)
        ih.write_hex_file(self.path)
        self.assertEqual(hexprep.ak_check_backup(self.path, regions), 1024 + 64)
        for what, other, text in (("a region missing", regions + [(0x801000, b"\0" * 4)], "holds"),
                                  ("a region too many", regions[:1], "holds"),
                                  ("a byte differs", [(FLASH, b"\1" + regions[0][1][1:]), regions[1]],
                                   "is not what was read")):
            with self.subTest(what), self.assertRaisesRegex(ValueError, text):
                hexprep.ak_check_backup(self.path, other)


class AkParts(unittest.TestCase):
    def test_parse_pic_takes_the_single_partition_map(self):
        self.assertEqual((AK.family, AK.device_id, AK.flash_begin_byte, AK.flash_end_byte, AK.cfg_begin_byte,
                          AK.cfg_end_byte, AK.erase_page_words, AK.row_words),
                         ("ak", 0xA779, 0x800000, 0x880000, 0x7F3000, 0x7F48D4, 1024, 128))
        self.assertEqual((AK.fboot_byte, AK.fbootbkup_byte, AK.fboot_factory), (FBOOT, FBOOTBKUP, 0xFFFFFFFF))
        self.assertIsNone(AK.fsign_pc)
        self.assertEqual(AK.dfp, "dsPIC33AK-MP_DFP 1.7.283")
        self.assertEqual(parts.parse_pic(T.PIC, "dspic33ck256mc005").family, "ck")  # a CK part stays a CK part

    def test_parse_pic_needs_the_single_partition_map(self):
        for what, text in (("no single partition", PIC_AK.replace('partitionmode="single"', 'partitionmode="x"')),
                           ("no configuration sector", PIC_AK.replace("ConfigFuseSector", "OtherSector")),
                           ("no Device ID", PIC_AK.replace("DeviceIDSector", "OtherSector")),
                           ("no pgm row", PIC_AK.replace('progop="pgm"', 'progop="x"'))):
            with self.subTest(what), self.assertRaises(LookupError):
                parts.parse_pic(text, "dspic33ak512mps506")

    def test_parse_pic_needs_fboot_laid_out_as_the_tool_reads_it(self):
        bkup = 'edc:cname="FBOOTBKUP" edc:factorydefault="0xffffffff"'
        for what, text in (("no FBOOT", PIC_AK.replace('edc:cname="FBOOT"', 'edc:cname="FBOOTX"')),
                           ("no FBOOTBKUP", PIC_AK.replace('edc:cname="FBOOTBKUP"', 'edc:cname="FBOOTBKUPX"')),
                           ("BTMODE wider", PIC_AK.replace('"BTMODE" edc:mask="0x3"', '"BTMODE" edc:mask="0x7"')),
                           ("PROG renamed", PIC_AK.replace('cname="PROG"', 'cname="X"', 1)),
                           ("BTMODE values", PIC_AK.replace('edc:cname="DUAL" ', 'edc:cname="DUALX" ')),
                           ("a gap in the fields", PIC_AK.replace("<edc:DCRFieldDef edc:cname=\"PROG\"",
                                                                  "<edc:AdjustPoint edc:offset=\"1\"/>"
                                                                  "<edc:DCRFieldDef edc:cname=\"PROG\"", 1)),
                           ("another impl", PIC_AK.replace('edc:impl="0x7"', 'edc:impl="0xF"', 1)),
                           ("FBOOTBKUP factory differs", PIC_AK.replace(bkup, bkup.replace("0xffffffff", "0xfffffffe")))):
            with self.subTest(what), self.assertRaises(LookupError):
                parts.parse_pic(text, "dspic33ak512mps506")

    def test_validate_refuses_values_the_tool_cannot_handle(self):
        for what, change in (("blank Device ID", dict(device_id=0xFFFF)),
                             ("flash not whole erase pages", dict(flash_end_byte=0x880800)),
                             ("rows do not fill a page", dict(row_words=1000)),
                             ("configuration sectors past the config_words memory", dict(cfg_end_byte=0x7F5004)),
                             ("configuration sectors inside the flash", dict(cfg_begin_byte=0x7FF000,
                                                                             cfg_end_byte=0x7FF100)),
                             ("FBOOT past the config_words memory", dict(fboot_byte=0x7F5000)),
                             ("FBOOTBKUP not a word", dict(fbootbkup_byte=0x7F48D2))):
            with self.subTest(what), self.assertRaises(LookupError):
                parts.validate(dataclasses.replace(AK, **change))

    def test_validate_wants_the_checked_values(self):
        self.assertEqual({k: getattr(AK, k) for k in parts.VERIFIED["dspic33ak512mps506"]},
                         parts.VERIFIED["dspic33ak512mps506"])
        # each change passes the structural checks, so only the VERIFIED comparison can refuse it
        for key, value in (("device_id", 0xA77A), ("flash_begin_byte", 0x801000), ("flash_end_byte", 0x870000),
                           ("cfg_begin_byte", 0x7F3100), ("cfg_end_byte", 0x7F48D0), ("erase_page_words", 512),
                           ("row_words", 64), ("fboot_byte", 0x7F40D4), ("fbootbkup_byte", 0x7F48D4),
                           ("fboot_factory", 0xFFFFFFFE)):
            with self.subTest(key), self.assertRaisesRegex(LookupError, f"{key} .*checked value .*parts.VERIFIED"):
                parts.validate(dataclasses.replace(AK, **{key: value}))
        with self.assertRaisesRegex(LookupError, "no checked values"):
            parts.validate(dataclasses.replace(AK, name="dspic33ak256mps506"))

    def test_find_reads_the_ak_dfp(self):
        with tempfile.TemporaryDirectory() as root:
            d = os.path.join(root, "dsPIC33AK-MP_DFP", "1.7.283")
            os.makedirs(os.path.join(d, "edc"))
            with open(os.path.join(d, "edc", "DSPIC33AK512MPS506.PIC"), "w") as fh:
                fh.write(PIC_AK)
            s = os.path.join(d, "scripts", "dspic33ak512mps506")
            os.makedirs(s)
            open(os.path.join(s, "dspic33ak512mps506pds.py"), "w").close()
            p = parts.find("dsPIC33AK512MPS506", roots=[root])
        self.assertEqual((p.family, p.device_id, p.cfg_end_byte, p.fboot_byte), ("ak", 0xA779, 0x7F48D4, FBOOT))

    @unittest.skipUnless(glob.glob(os.path.join(parts.USER_PACKS, "dsPIC33AK-MP_DFP", "*", "edc",
                                                "DSPIC33AK512MPS506.PIC")), "dsPIC33AK-MP_DFP not installed")
    def test_the_installed_dfp_gives_the_checked_values(self):
        p = parts.find("dsPIC33AK512MPS506")  # FBOOT / FBOOTBKUP layout checked in the real .PIC too
        self.assertEqual({k: getattr(p, k) for k in parts.VERIFIED["dspic33ak512mps506"]},
                         parts.VERIFIED["dspic33ak512mps506"])

    def pymcuprog(self):
        try:
            from pymcuprog.deviceinfo.eraseflags import ChiperaseEffect
        except ImportError:
            self.skipTest("pymcuprog not installed")
        return ChiperaseEffect

    def test_pymcuprogs_shipped_device_info_passes_the_check(self):
        self.pymcuprog()
        try:
            from pymcuprog.deviceinfo.devices import dspic33ak512mps506  # noqa: F401
        except ImportError:
            self.skipTest("this pymcuprog has no dspic33ak512mps506")
        self.assertIn("pymcuprog's own", parts.install_device_info(AK))

    def test_pymcuprogs_memory_info_is_what_the_size_checks_expect(self):
        self.pymcuprog()
        from pymcuprog.deviceinfo.deviceinfo import DeviceMemoryInfo
        from pymcuprog.deviceinfo.devices import dspic33ak512mps506 as dev
        info = DeviceMemoryInfo(dev.DEVICE_INFO)
        for name in ("flash", "config_words"):
            with self.subTest(name):
                mine = meminfo(name)
                self.assertEqual({k: info.memory_info_by_name(name)[k] for k in mine}, mine)
                self.assertEqual(hexprep.ak_memory(AK, name), (mine["address"], mine["size"]))

    def test_pymcuprogs_device_info_must_agree_and_is_never_built(self):
        import types
        ce = self.pymcuprog()
        name = "pymcuprog.deviceinfo.devices.dspic33ak512mps506"
        good = dict(parts.device_info_ak(AK, ce), name="dspic33ak512mps506")
        own = types.ModuleType(name)
        with mock.patch.dict(sys.modules, {name: own}):
            own.DEVICE_INFO = dict(good)
            self.assertIn("pymcuprog's own", parts.install_device_info(AK))
            for key in parts.DEPENDS_AK:
                with self.subTest(key):
                    v = good[key]
                    own.DEVICE_INFO = dict(good, **{key: (not v) if isinstance(v, bool) else
                                                    ce.NOT_ERASED if v is ce.ALWAYS_ERASED else
                                                    v + 1 if isinstance(v, int) else v + "x"})
                    with self.assertRaisesRegex(LookupError, f"differs .*{key}="):
                        parts.install_device_info(AK)
                    own.DEVICE_INFO = {k: x for k, x in good.items() if k != key}
                    with self.assertRaisesRegex(LookupError, key):
                        parts.install_device_info(AK)
            self.assertIs(sys.modules[name], own)
        with mock.patch.dict(sys.modules), mock.patch("importlib.util.find_spec", return_value=None):
            sys.modules.pop(name, None)
            with self.assertRaisesRegex(LookupError, "no device info .*never one built"):
                parts.install_device_info(AK)
            self.assertNotIn(name, sys.modules)


if __name__ == "__main__":
    unittest.main()
