"""nedbg on the dsPIC33AK512MPS506 (EV17P63A Curiosity Nano) without a board: the AK part of the DFP
(.PIC) reading, the HEX range check, pymcuprog's own device info check and the flash / reset flow
against the fake pymcuprog Backend of test_nedbg (extended with the config_words memory).

The dsPIC33CK tests in test_nedbg.py are not changed by the AK support; they run as they are.
run:  python -m unittest discover -s tests -v
"""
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

# Shortened from dsPIC33AK-MP_DFP 1.7.283 edc/DSPIC33AK512MPS506.PIC: the single-partition map, both
# dual-partition maps (whose second configuration area 0x7FB000 must not be taken) and the boot
# configuration sectors that sit outside every subspace.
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
  <edc:ConfigFuseSector edc:beginaddr="0x7F40D0" edc:endaddr="0x7F40D4" edc:regionid="bootcfg"></edc:ConfigFuseSector>
  <edc:ConfigFuseSector edc:beginaddr="0x7F48D0" edc:endaddr="0x7F48D4" edc:regionid="bootcfgbackup"></edc:ConfigFuseSector>
  </edc:ProgramSpace>
</edc:PIC>
"""
PIC_AK_PATH = os.path.join("packs", "dsPIC33AK-MP_DFP", "1.7.283", "edc", "DSPIC33AK512MPS506.PIC")
AK = parts.validate(parts.parse_pic(PIC_AK, "dspic33ak512mps506", PIC_AK_PATH, "scripts_ak"))
CFG, CFG_SIZE = 0x7F3000, 0x2000
FICD, FICDBKUP, FBOOT = 0x7F3010, 0x7F3810, 0x7F40D0
# what an XC-DSC build for the EV17P63A carries: FICD / FICDBKUP (factory 0xFFFFFFDF), FBOOT / FBOOTBKUP
# (0xFFFFFFFF), and program flash from 0x800000
APP = {FICD: 0xFFFFFFDF, FICDBKUP: 0xFFFFFFDF, FBOOT: 0xFFFFFFFF, 0x7F48D0: 0xFFFFFFFF,
       0x800000: 0x008005B4, 0x800004: 0x00800914, 0x801000: 0x12345678}


def write_ak_hex(path, words):
    """words: {byte address: 32-bit value} -> dsPIC33AK HEX (4 bytes per word, no phantom byte)."""
    ih = IntelHex()
    for a, v in words.items():
        for i in range(4):
            ih[a + i] = (v >> (8 * i)) & 0xFF
    ih.write_hex_file(path)


class AkRec(T.Rec):
    """The fake pymcuprog of test_nedbg plus the AK's config_words memory: a read of it returns what
    the write put there (blank elsewhere), with `cfg_extra` {byte address: value} on top."""

    def __init__(self):
        super().__init__()
        self.dev_id = 0xA779
        self.cfg_extra = {}
        self.cfg_read_fails = False
        self.segments = None
        rec = self
        Backend, SessionConfig, Conn, _ = self.mods

        class AkBackend(Backend):
            def read_memory(self, name, offset=0, numbytes=0):
                if name != "config_words":
                    return super().read_memory(name, offset, numbytes)
                rec.ops.append(("read", name, offset, numbytes))
                if rec.hang == "config read":
                    rec.unhang.wait(5)
                    raise RuntimeError("config read: unblocked by the test")
                if rec.cfg_read_fails:
                    raise RuntimeError("read: no response")
                data = bytearray([0xFF] * CFG_SIZE)
                for a, b in (rec.written.todict().items() if rec.written is not None else ()):
                    if isinstance(a, int) and CFG <= a < CFG + CFG_SIZE:
                        data[a - CFG] = b
                for a, v in rec.cfg_extra.items():
                    data[a - CFG:a - CFG + 4] = v.to_bytes(4, "little")
                return [mock.Mock(data=data)]

        def write_memories_to_hex(path, segments):
            rec.ops.append(("backup", path))
            rec.backup, rec.segments = path, segments

        self.mods = (AkBackend, SessionConfig, Conn, write_memories_to_hex)


class AkCase(T.CliCase):
    def setUp(self):
        super().setUp()
        self.rec = AkRec()
        parts.find.return_value = AK
        write_ak_hex(self.hex, APP)

    def flash(self, *extra):
        return self.run_cli("flash", "--serial", T.SERIAL, "--device", "dsPIC33AK512MPS506", "--hex", self.hex, *extra)


class AkFlash(AkCase):
    def test_flash_writes_the_hex_as_it_is_and_reads_the_configuration_words_back(self):
        with open(self.hex, "rb") as fh:
            before = fh.read()
        rc, out, err = self.flash()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "erase", "write", "verify", "read",
                                            "end", "disconnect"])
        self.assertEqual(self.rec.ops[1], ("start", "dspic33ak512mps506", "scripts_ak"))
        self.assertEqual(self.rec.ops[6], ("read", "config_words", 0, 0))
        mine = IntelHex()
        mine.fromfile(self.hex, format="hex")
        self.assertEqual(self.rec.written.todict(), mine.todict())  # nothing added (no FSIGN on this part)
        with open(self.hex, "rb") as fh:
            self.assertEqual(fh.read(), before)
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
        self.assertEqual(self.rec.names(), ["connect", "start", "devid", "erase", "write", "verify", "read",
                                            "hold", "release", "end", "programmer stop", "disconnect"])

    def test_reset_after_flash_releases_the_target(self):
        rc, out, _ = self.flash("--reset-after-flash")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names()[7:], ["hold", "release", "disconnect"])
        self.assertIn("reset released", out)

    def test_backup_before_reads_the_flash_and_the_configuration_words(self):
        out_hex = os.path.join(self.tmp, "before.hex")
        rc, out, _ = self.flash("--backup-before", out_hex)
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.names()[3:7], ["read", "read", "backup", "erase"])
        self.assertEqual(self.rec.ops[3:5], [("read", "flash", 0, 0), ("read", "config_words", 0, 0)])
        self.assertEqual(self.rec.backup, out_hex)
        self.assertEqual(len(self.rec.segments), 2)
        self.assertIn("backup (flash + configuration words)", out)

    def test_dry_run_sends_nothing_and_names_the_configuration_words(self):
        rc, out, _ = self.flash("--dry-run", "--reset-after-flash")
        self.assertEqual(rc, 0)
        self.assertEqual(self.rec.ops, [])
        self.assertIn("configuration words in the HEX (written as they are): 0x7F3010=FFFFFFDF", out)
        self.assertIn("erase + write + verify + configuration read-back + reset. Nothing sent.", out)
        self.assertIn("dsPIC33AK-MP_DFP 1.7.283", out)

    def test_verify_failure_is_3_and_reads_nothing_back(self):
        self.rec.verify = False
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("verify FAILED", err)
        self.assertIn(cli.FLASH_STATE["written"], err)
        self.assertNotIn(("read", "config_words", 0, 0), self.rec.ops)

    def test_a_configuration_word_not_as_written_is_3(self):
        self.rec.cfg_extra = {FICD: 0xFFFF7F5F}
        rc, _, err = self.flash()
        self.assertEqual(rc, 3)
        self.assertIn("0x7F3010 HEX FFFFFFDF read FFFF7F5F", err)
        self.assertIn(cli.FLASH_STATE["ak_cfg_bad"], err)
        self.assertEqual(self.rec.names()[-3:], ["hold", "release", "disconnect"])

    def test_a_failed_read_back_is_3_and_says_the_image_is_verified(self):
        self.rec.cfg_read_fails = True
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

    def test_a_configuration_read_back_that_hangs_is_6_and_says_the_image_is_verified(self):
        self.rec.hang = "config read"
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

    def test_ak_word(self):
        self.assertEqual(hexprep.ak_word(bytes([0, 0, 0, 0, 0xDF, 0xFF, 0xFF, 0xFF]), 4), 0xFFFFFFDF)


class AkParts(unittest.TestCase):
    def test_parse_pic_takes_the_single_partition_map(self):
        self.assertEqual((AK.family, AK.device_id, AK.flash_begin_byte, AK.flash_end_byte, AK.cfg_begin_byte,
                          AK.cfg_end_byte, AK.erase_page_words, AK.row_words),
                         ("ak", 0xA779, 0x800000, 0x880000, 0x7F3000, 0x7F48D4, 1024, 128))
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

    def test_validate_refuses_values_the_tool_cannot_handle(self):
        for what, change in (("blank Device ID", dict(device_id=0xFFFF)),
                             ("flash not whole erase pages", dict(flash_end_byte=0x880800)),
                             ("rows do not fill a page", dict(row_words=1000)),
                             ("configuration sectors past the config_words memory", dict(cfg_end_byte=0x7F5004)),
                             ("configuration sectors inside the flash", dict(cfg_begin_byte=0x7FF000,
                                                                             cfg_end_byte=0x7FF100))):
            with self.subTest(what), self.assertRaises(LookupError):
                parts.validate(dataclasses.replace(AK, **change))

    def test_validate_wants_the_bench_verified_values(self):
        self.assertEqual({k: getattr(AK, k) for k in parts.VERIFIED["dspic33ak512mps506"]},
                         parts.VERIFIED["dspic33ak512mps506"])
        # each change passes the structural checks, so only the VERIFIED comparison can refuse it
        for key, value in (("device_id", 0xA77A), ("flash_begin_byte", 0x801000), ("flash_end_byte", 0x870000),
                           ("cfg_begin_byte", 0x7F3100), ("cfg_end_byte", 0x7F48D0), ("erase_page_words", 512),
                           ("row_words", 64)):
            with self.subTest(key), self.assertRaisesRegex(LookupError, f"{key} .*bench-verified"):
                parts.validate(dataclasses.replace(AK, **{key: value}))
        with self.assertRaisesRegex(LookupError, "no bench-verified values"):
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
        self.assertEqual((p.family, p.device_id, p.cfg_end_byte), ("ak", 0xA779, 0x7F48D4))

    @unittest.skipUnless(glob.glob(os.path.join(parts.USER_PACKS, "dsPIC33AK-MP_DFP", "*", "edc",
                                                "DSPIC33AK512MPS506.PIC")), "dsPIC33AK-MP_DFP not installed")
    def test_the_installed_dfp_gives_the_bench_values(self):
        p = parts.find("dsPIC33AK512MPS506")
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
