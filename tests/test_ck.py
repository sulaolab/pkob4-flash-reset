"""dsPIC33CK family: packs (scripts / DFP), and CkTarget read / program / verify on a fake chip -- no hardware.

The fake chip models what was measured on ck-ev97 (dsPIC33CK1024MP710, 2026-12-01 / 12-02):
packed 6-byte pairs in PC units, a 2-instruction read hangs, a double-word can be written once after an
erase (ECC), EraseChip(0) puts FSIGN back to 0xFF7FFF, a page erase of the config page blanks it.

run:  python -m unittest discover -s tests -v
"""
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from intelhex import IntelHex  # noqa: E402

from pkob4 import ops, ops_ck, packs  # noqa: E402
from pkob4.gen4 import Gen4Error  # noqa: E402

SCR = {k: k.encode() for k in packs.CK.needed}
FSIGN = 0xAFF14
FBOOT = 0x801800
DEV = {0xA065: {"name": "DSPIC33CK1024MP710",
                "code": [(0, 4), (4, 0x200), (0x200, 0xAFF00), (0x200, 0x57F00),
                         (0x400000, 0x400004), (0x400004, 0x400200), (0x400200, 0x457F00)],
                "config": [(0x57F00, 0x58000), (0xAFF00, 0xB0000), (0x457F00, 0x458000), (FBOOT, FBOOT + 4)],
                "fboot": {"pc": FBOOT, "mask": 0x3, "single": 0x3}}}
UDID = (0x0E135C, 0x002710, 0x000005, 0x000125, 0x000106)


class FakeCk:
    def __init__(self):
        self.mem = {FSIGN: ops_ck.FSIGN_FACTORY, FBOOT: 0xFFFFFF}
        self.mem.update({0x801200 + 2 * i: w for i, w in enumerate(UDID)})
        self.mem.update({0x1000: 0x123456, 0x1002: 0x654321})  # an old image
        self.calls = []

    def fw_info(self):
        return {"app": "000000", "serial": "FAKE"}

    def target_vdd_mv(self):
        return 3300

    def word(self, pc):
        return self.mem.get(pc, ops_ck.BLANK)

    def script(self, what, scr, params=b"", kind=0, data_len=0):
        self.calls.append((what, params))
        if what == "GetDeviceID":
            return b"\0" * 24 + struct.pack("<I", 0xA0650001)
        if what == "EraseChip":
            assert params == struct.pack("<I", 0), "EraseChip without parameter 0 does not restore FSIGN"
            keep = {pc: w for pc, w in self.mem.items() if pc >= 0x800000}  # UDID / FBOOT survive
            self.mem = {**keep, FSIGN: ops_ck.FSIGN_FACTORY}
        if what == "EraseProgmemRange":
            lo, n = struct.unpack("<II", params)
            assert lo % ops_ck.PAGE == 0 and n % ops_ck.PAGE_B == 0
            hi = lo + n // ops_ck.PAGE_B * ops_ck.PAGE
            self.mem = {pc: w for pc, w in self.mem.items() if not lo <= pc < hi}
        return b"\0" * 64

    def upload(self, what, scr, params, n):
        pc, nb = struct.unpack("<II", params)
        self.calls.append((what, pc))
        if nb < 12 or nb % 6 or pc % 4:
            raise Gen4Error(f"fake: ReadProgmem pc 0x{pc:X} {nb} B hangs")
        return ops_ck.pack([self.word(pc + 2 * i) for i in range(nb // 3)])

    def download(self, what, scr, params, data):
        pc, nb = struct.unpack("<II", params)
        self.calls.append((what, pc))
        assert what == "WriteProgmem" and pc % 4 == 0 and nb == len(data) and nb % 6 == 0
        for base in range(pc, pc + nb // 3 * 2, 4):
            if self.word(base) != ops_ck.BLANK or self.word(base + 2) != ops_ck.BLANK:
                raise Gen4Error(f"fake: double-word at PC 0x{base:X} written twice (ECC)")
        for i, w in enumerate(ops_ck.unpack(data)):
            if w != ops_ck.BLANK:
                self.mem[pc + 2 * i] = w


def image(fboot=0xFFFFFF, extra=None):
    """A hal-lab-like CK1024 image: reset vector, code, config words (no FSIGN), FBTSEQ, FBOOT."""
    h = IntelHex()
    put = lambda pc, w: h.puts(pc * 2, struct.pack("<I", w))
    put(0, 0x040200)
    put(2, 0x000000)
    for i in range(0x200, 0x600, 2):
        put(i, 0x000000 | i)
    for pc in (0xAFF00, 0xAFF10, 0xAFF18, 0xAFF1C, 0xAFF44):
        put(pc, 0xFFFF7F)
    put(0xAFFFE - 2, 0xFFFFFF)  # FBTSEQ, blank as in the hal-lab hex
    put(FBOOT, fboot)
    for pc, w in (extra or {}).items():
        put(pc, w)
    return h


class CkFamily(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, ["dsPIC33CK1024MP710"], "fake")),
                  mock.patch.object(ops.packs, "load_devices", return_value=DEV)):
            p.start()
            self.addCleanup(p.stop)
        self.chip = FakeCk()

    def target(self):
        return ops.make_target(self.chip, packs.CK)

    def test_identifies_by_the_upper_half_of_the_device_id_word(self):
        with self.target() as t:
            self.assertIsInstance(t, ops_ck.CkTarget)
            self.assertEqual((t.devid, t.name), (0xA065, "dsPIC33CK1024MP710"))

    def test_udid_is_five_24_bit_words(self):
        with self.target() as t:
            self.assertEqual(t.udid(), UDID)

    def test_full_flash_writes_the_image_and_keeps_fsign(self):
        h = image()
        with self.target() as t:
            t.program(h, full=True, log=lambda *_: None)
        for pc, w in ops_ck.hex_words(h).items():
            self.assertEqual(self.chip.word(pc), w, hex(pc))
        self.assertEqual(self.chip.word(FSIGN), ops_ck.FSIGN_FACTORY)
        self.assertNotIn(0x1000, self.chip.mem)  # the old image is gone
        self.assertIn(("EraseChip", struct.pack("<I", 0)), self.chip.calls)
        self.assertNotIn("EraseProgmemRange", [c[0] for c in self.chip.calls])
        self.assertNotIn(("WriteProgmem", FBOOT), self.chip.calls)  # equal to the chip's: never written

    def test_a_different_fboot_is_refused_before_any_erase(self):
        with self.target() as t:
            with self.assertRaises(Gen4Error) as cm:
                t.program(image(fboot=0xFFFFFC), log=lambda *_: None)
        self.assertIn("partition mode", str(cm.exception))
        self.assertNotIn("EraseChip", [c[0] for c in self.chip.calls])
        self.assertIn(0x1000, self.chip.mem)

    def test_partition_2_data_is_refused_before_any_erase(self):
        with self.target() as t:
            with self.assertRaises(Gen4Error) as cm:
                t.program(image(extra={0x400200: 0x000001}), log=lambda *_: None)
        self.assertIn("partition-2", str(cm.exception))
        self.assertNotIn("EraseChip", [c[0] for c in self.chip.calls])

    def test_partition_2_config_words_are_not_taken_for_fboot(self):
        with self.target() as t:
            with self.assertRaises(Gen4Error) as cm:
                t.program(image(extra={0x457F00: 0xFFFF7F}), log=lambda *_: None)
        self.assertIn("partition-2", str(cm.exception))

    def test_a_hex_that_writes_fsign_is_refused(self):
        with self.target() as t:
            with self.assertRaises(Gen4Error) as cm:
                t.program(image(extra={FSIGN: 0x000000}), log=lambda *_: None)
        self.assertIn("FSIGN", str(cm.exception))
        self.assertNotIn("EraseChip", [c[0] for c in self.chip.calls])

    def test_fast_flash_page_erases_program_pages_only(self):
        with self.target() as t:
            t.program(image(), full=True, log=lambda *_: None)
        self.chip.calls.clear()
        h = image(extra={0x2000: 0x00ABCD})
        with self.target() as t:
            t.program(h, full=False, log=lambda *_: None)
        erased = [struct.unpack("<II", p)[0] for w, p in self.chip.calls if w == "EraseProgmemRange"]
        self.assertNotIn(0xAF800, erased)
        self.assertNotIn("EraseChip", [c[0] for c in self.chip.calls])
        self.assertEqual(self.chip.word(0x2000), 0x00ABCD)
        self.assertEqual(self.chip.word(FSIGN), ops_ck.FSIGN_FACTORY)

    def test_fast_flash_refuses_when_config_differs(self):
        with self.target() as t:  # chip config is blank (only FSIGN)
            with self.assertRaises(Gen4Error) as cm:
                t.program(image(), full=False, log=lambda *_: None)
        self.assertIn("config differs", str(cm.exception))
        self.assertNotIn("EraseProgmemRange", [c[0] for c in self.chip.calls])

    def test_fast_flash_refuses_program_data_in_the_config_page(self):
        with self.target() as t:
            t.program(image(), full=True, log=lambda *_: None)
        with self.target() as t:
            with self.assertRaises(Gen4Error) as cm:
                t.program(image(extra={0xAF900: 0x000001}), full=False, log=lambda *_: None)
        self.assertIn("config page", str(cm.exception))

    def test_backup_round_trips_through_a_hex(self):
        with self.target() as t:
            t.program(image(), full=True, log=lambda *_: None)
        with tempfile.TemporaryDirectory() as d, self.target() as t:
            p = os.path.join(d, "b.hex")
            t.backup(p)
            got = ops_ck.hex_words(IntelHex(p))
        self.assertEqual(got[FSIGN], ops_ck.FSIGN_FACTORY)  # the hidden word is in the backup
        for pc, w in ops_ck.hex_words(image()).items():
            self.assertEqual(got.get(pc, ops_ck.BLANK), w, hex(pc))

    def backup_of(self, d):
        p = os.path.join(d, "b.hex")
        with self.target() as t:
            t.backup(p)
        return IntelHex(p)

    def assert_chip_holds(self, h):
        for pc, w in ops_ck.hex_words(h).items():
            self.assertEqual(self.chip.word(pc), w, hex(pc))

    def test_a_backup_flashes_back_full_and_fsign_is_restored_not_written(self):
        a = image(extra={0x3000: 0x00AAAA})
        with self.target() as t:
            t.program(a, full=True, log=lambda *_: None)
        with tempfile.TemporaryDirectory() as d:
            b = self.backup_of(d)
            with self.target() as t:  # another image in between
                t.program(image(extra={0x5000: 0x00BBBB}), full=True, log=lambda *_: None)
            self.chip.calls.clear()
            with self.target() as t:
                t.program(b, full=True, log=lambda *_: None)
        self.assert_chip_holds(a)
        self.assertNotIn(0x5000, self.chip.mem)
        self.assertEqual(self.chip.word(FSIGN), ops_ck.FSIGN_FACTORY)
        self.assertNotIn(("WriteProgmem", FSIGN), self.chip.calls)  # restored by EraseChip(0), not written

    def test_a_backup_flashes_back_fast(self):
        a = image(extra={0x3000: 0x00AAAA})
        with self.target() as t:
            t.program(a, full=True, log=lambda *_: None)
        with tempfile.TemporaryDirectory() as d:
            b = self.backup_of(d)
            self.chip.mem[0x3000] = 0x000001  # the program page drifted; config + FSIGN unchanged
            with self.target() as t:
                t.program(b, full=False, log=lambda *_: None)
        self.assert_chip_holds(a)
        self.assertEqual(self.chip.word(FSIGN), ops_ck.FSIGN_FACTORY)

    FSIGN_CASES = (("absent", None, True), ("blank", {FSIGN: ops_ck.BLANK}, True),
                   ("factory", {FSIGN: ops_ck.FSIGN_FACTORY}, True), ("abnormal", {FSIGN: 0xFF7FFE}, False),
                   ("abnormal zero", {FSIGN: 0x000000}, False), ("neighbour set", {FSIGN + 2: 0x000000}, False))

    def check_fsign_case(self, extra, ok, full):
        self.chip = FakeCk()
        if not full:  # --fast needs the chip's config words to match already
            with self.target() as t:
                t.program(image(), full=True, log=lambda *_: None)
        self.chip.calls.clear()
        h = image(extra=extra)
        if ok:
            with self.target() as t:
                t.program(h, full=full, log=lambda *_: None)  # verify PASS, FSIGN read back factory
            self.assert_chip_holds(image())
            self.assertEqual(self.chip.word(FSIGN), ops_ck.FSIGN_FACTORY)
            self.assertNotIn(("WriteProgmem", FSIGN), self.chip.calls)
        else:
            with self.target() as t, self.assertRaises(Gen4Error) as cm:
                t.program(h, full=full, log=lambda *_: None)
            self.assertIn("FSIGN", str(cm.exception))
            done = [c[0] for c in self.chip.calls]
            for op in ("EraseChip", "EraseProgmemRange", "WriteProgmem"):
                self.assertNotIn(op, done)

    def test_fsign_in_the_hex_full_flash(self):
        for name, extra, ok in self.FSIGN_CASES:
            with self.subTest(fsign=name):
                self.check_fsign_case(extra, ok, full=True)

    def test_fsign_in_the_hex_fast_flash(self):
        for name, extra, ok in self.FSIGN_CASES:
            with self.subTest(fsign=name):
                self.check_fsign_case(extra, ok, full=False)

    def test_the_fsign_neighbour_word_is_still_verified(self):
        with self.target() as t:
            t.program(image(), full=True, log=lambda *_: None)
        self.chip.mem[FSIGN + 2] = 0x000000  # corrupt on the chip; --fast does not erase the config page
        with self.target() as t, self.assertRaises(Gen4Error) as cm:
            t.program(image(extra={FSIGN: ops_ck.FSIGN_FACTORY, FSIGN + 2: ops_ck.BLANK}), full=False,
                      log=lambda *_: None)
        self.assertIn(f"0x{FSIGN + 2:06X}", str(cm.exception))

    def test_verify_skips_only_the_fsign_word(self):
        with self.target() as t:
            t.program(image(), full=True, log=lambda *_: None)
            h = image(extra={FSIGN: ops_ck.BLANK, FSIGN + 2: ops_ck.BLANK})
            self.assertEqual(t.verify(h), [])  # chip FSIGN is factory, HEX says blank: not a mismatch
            self.chip.mem[FSIGN + 2] = 0x000001
            self.assertEqual([pc for pc, _, _ in t.verify(h)], [FSIGN + 2])

    def test_a_dual_partition_chip_is_refused_before_any_erase(self):
        for btmode in (0x2, 0x1, 0x0):
            for full, fboot_in_hex in ((True, True), (True, False), (False, False)):
                with self.subTest(btmode=btmode, full=full, fboot_in_hex=fboot_in_hex):
                    self.chip = FakeCk()
                    self.chip.mem[FBOOT] = 0xFFFFFC | btmode
                    h = image(fboot=0xFFFFFC | btmode)
                    if not fboot_in_hex:
                        for a in range(FBOOT * 2, FBOOT * 2 + 4):
                            del h[a]
                    with self.target() as t, self.assertRaises(Gen4Error) as cm:
                        t.program(h, full=full, log=lambda *_: None)
                    self.assertIn("dual-partition", str(cm.exception))
                    done = [c[0] for c in self.chip.calls]
                    self.assertNotIn("EraseChip", done)
                    self.assertNotIn("EraseProgmemRange", done)
                    self.assertNotIn("WriteProgmem", done)
                    self.assertIn(0x1000, self.chip.mem)

    def test_a_single_partition_chip_is_flashed_without_fboot_in_the_hex(self):
        h = image()
        for a in range(FBOOT * 2, FBOOT * 2 + 4):
            del h[a]
        with self.target() as t:
            t.program(h, full=True, log=lambda *_: None)
        self.assertEqual(self.chip.word(FBOOT), 0xFFFFFF)

    def test_fboot_unknown_in_the_dfp_is_refused_and_absent_is_single(self):
        for fboot, ok in ((None, False), ("absent", True)):
            with self.subTest(fboot=fboot):
                dev = {0xA065: dict(DEV[0xA065], fboot=fboot)}
                self.chip = FakeCk()
                with mock.patch.object(ops.packs, "load_devices", return_value=dev), self.target() as t:
                    if ok:
                        t.program(image(), full=True, log=lambda *_: None)
                    else:
                        with self.assertRaises(Gen4Error) as cm:
                            t.program(image(), full=True, log=lambda *_: None)
                        self.assertIn("cannot be confirmed", str(cm.exception))
                        self.assertNotIn("EraseChip", [c[0] for c in self.chip.calls])

    def test_fast_flash_refuses_a_bad_fsign_before_any_erase(self):
        with self.target() as t:
            t.program(image(), full=True, log=lambda *_: None)
        self.chip.mem[FSIGN] = ops_ck.BLANK  # e.g. after a page erase of the config page
        self.chip.calls.clear()
        with self.target() as t, self.assertRaises(Gen4Error) as cm:
            t.program(image(extra={0x2000: 0x00ABCD}), full=False, log=lambda *_: None)
        self.assertIn("without --fast", str(cm.exception))
        self.assertNotIn("EraseProgmemRange", [c[0] for c in self.chip.calls])

    def test_pack_unpack(self):
        self.assertEqual(ops_ck.pack([0x123456, 0xABCDEF]), bytes.fromhex("5634 12 ab efcd".replace(" ", "")))
        self.assertEqual(ops_ck.unpack(ops_ck.pack([1, 2, 3, 4])), [1, 2, 3, 4])


PIC_CK = """<edc:PIC edc:name="DSPIC33CKTEST">
<edc:ResetSector edc:beginaddr="0x000000" edc:endaddr="0x000004" edc:regionid="reset"/>
<edc:VectorSector edc:beginaddr="0x000004" edc:endaddr="0x000200" edc:regionid="ivt"/>
<edc:CodeSector edc:beginaddr="0x000200" edc:endaddr="0x0AFF00" edc:regionid="program"/>
<edc:WORMHoleSector edc:beginaddr="0x0AFF00" edc:endaddr="0x0B0000" edc:regionid="cfgmem">
</edc:WORMHoleSector>
<edc:WORMHoleSector edc:beginaddr="0x801800" edc:endaddr="0x801804" edc:regionid="bootcfg">
</edc:WORMHoleSector>
<edc:UniqueIDSector edc:beginaddr="0x801200" edc:endaddr="0x80120A" edc:regionid="uniqueID"/>
<edc:DeviceIDSector edc:beginaddr="0xFF0000" edc:endaddr="0xFF0004" edc:mask="0xFFFF0000" edc:regionid="devid" edc:value="0xA0650000"/>
</edc:PIC>
"""


class CkPacks(unittest.TestCase):
    def test_ck_dfp_devid_uses_the_mask_and_config_is_the_wormhole_sectors(self):
        with tempfile.TemporaryDirectory() as tmp:
            edc = os.path.join(tmp, "Microchip", "dsPIC33CK-MP_DFP", "1.0.0", "edc")
            os.makedirs(edc)
            with open(os.path.join(edc, "DSPIC33CKTEST.PIC"), "w", encoding="utf-8") as fh:
                fh.write(PIC_CK)
            with mock.patch.object(packs, "USER_PACKS", os.path.join(tmp, "Microchip")), \
                    mock.patch.object(packs, "MPLAB_PACKS", os.path.join(tmp, "none", "*")), \
                    mock.patch.object(packs, "CACHE", os.path.join(tmp, "cache")):
                d = packs.load_devices(packs.CK)
                self.assertEqual(list(d), [0xA065])
                self.assertEqual(d[0xA065]["config"], [[0xAFF00, 0xB0000], [0x801800, 0x801804]]
                                 if isinstance(d[0xA065]["config"][0], list) else [(0xAFF00, 0xB0000), (0x801800, 0x801804)])
                self.assertEqual(packs.load_devices(packs.AK), {})  # the families do not mix
                self.assertEqual(len(os.listdir(os.path.join(tmp, "cache"))), 2)

    def test_family_for_device_names(self):
        self.assertIsNone(packs.family_for(None))
        self.assertIsNone(packs.family_for(""))
        for name, fam in (("dsPIC33AK512MPS512", packs.AK), ("33AK1024MPS614", packs.AK),
                          ("DSPIC33AK128MC106", packs.AK), (" dspic33ak512mps506 ", packs.AK),
                          ("dsPIC33CK1024MP710", packs.CK), ("33CK256MP508", packs.CK),
                          ("dspic33ck512mpt608", packs.CK)):
            with self.subTest(name=name):
                self.assertIs(packs.family_for(name), fam)
        for name in ("dsPIC33CK256MC005", "33CK64MC105", "dsPIC33CH512MP508", "PIC32CK2051SG01144", "garbage"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                packs.family_for(name)
        try:
            packs.load_scripts(packs.CK)
        except (OSError, LookupError):
            return  # without the tool pack only the prefix rules above apply
        for name in ("dsPIC33CK9999MP710", "33AK512MPS5120", "dsPIC33AK512"):  # right prefix, no such part
            with self.subTest(name=name), self.assertRaises(ValueError):
                packs.family_for(name)

    def test_family_for_falls_back_to_the_prefix_without_a_tool_pack(self):
        with mock.patch.object(packs, "load_scripts", side_effect=FileNotFoundError("no scripts.xml")):
            self.assertIs(packs.family_for("dsPIC33CK9999MP710"), packs.CK)
            with self.assertRaises(ValueError):
                packs.family_for("dsPIC33CK64MC105")

    def test_family_for_takes_exactly_the_parts_whose_scripts_match(self):
        # every CK name family_for accepts has CK.ref's scripts, and every CK name it refuses does not
        try:
            _, identical, _ = packs.load_scripts(packs.CK)
            import json
            with open(os.path.join(packs.CACHE, f"scripts_dsPIC33CK_PKOB4_TP_"
                                   f"{'.'.join(map(str, packs._ver(packs.scripts_xml())))}.json"), encoding="utf-8") as fh:
                every = list(json.load(fh)["by_processor"])
        except (FileNotFoundError, OSError):
            self.skipTest("PKOB4_TP scripts.xml not installed")
        def takes(p):
            try:
                return packs.family_for(p) is packs.CK
            except ValueError:
                return False
        self.assertEqual(sorted(p for p in every if takes(p)), sorted(identical))

    def test_fboot_btmode_is_read_from_the_pic(self):
        dcr = ('<edc:DCRDef edc:cname="FBOOT" edc:name="FBOOT" edc:_addr="0x801800">'
               '<edc:DCRModeList><edc:DCRMode edc:id="DS.0">{first}'
               '<edc:DCRFieldSemantic edc:cname="SINGLE" edc:when="(field &amp; 0x3) == 0x3"/>'
               '<edc:DCRFieldSemantic edc:cname="DUAL" edc:when="(field &amp; 0x3) == 0x2"/>'
               '</edc:DCRFieldDef></edc:DCRMode></edc:DCRModeList></edc:DCRDef>')
        field = '<edc:DCRFieldDef edc:cname="BTMODE" edc:mask="0x3" edc:name="BTMODE" edc:nzwidth="0x2">'
        self.assertEqual(packs._fboot(dcr.format(first=field)), {"pc": 0x801800, "mask": 0x3, "single": 0x3})
        self.assertEqual(packs._fboot("<edc:PIC></edc:PIC>"), "absent")
        # BTMODE not at bit 0 (something before it): not understood -> None (refused when flashing)
        self.assertIsNone(packs._fboot(dcr.format(first='<edc:AdjustPoint edc:offset="2"/>' + field)))

    def test_fboot_of_the_installed_dfps(self):
        try:
            d = packs.load_devices(packs.CK)
        except OSError:
            d = {}
        ck1024 = d.get(0xA065)
        if not ck1024:
            self.skipTest("dsPIC33CK-MP DFP not installed")
        self.assertEqual(ck1024["fboot"], {"pc": 0x801800, "mask": 0x3, "single": 0x3})
        self.assertNotIn(None, [v.get("fboot") for v in d.values()], "a CK .PIC whose FBOOT is not understood")

    def test_devid_from_raw(self):
        self.assertEqual(packs.CK.devid_from_raw(0xA0650001), 0xA065)
        self.assertEqual(packs.AK.devid_from_raw(0x0001A77C), 0xA77C)


if __name__ == "__main__":
    unittest.main()
