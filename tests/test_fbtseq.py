"""Full flash writes FBTSEQ the way MDB does (reset after EraseChip and after each FBTSEQ word) -- no hardware.

The fake chip models what was measured on a dsPIC33AK512 (ak-curio-057, 2026-12-06): a write to an FBTSEQ
word is ignored when that word was programmed at the last ICSP entry, even though EraseChip has blanked it
since. A reset (ExitTMOD + EnterTMOD_LV) after the erase makes it writable.

run:  python -m unittest discover -s tests -v
"""
import os
import struct
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from intelhex import IntelHex  # noqa: E402

from pkob4 import ops  # noqa: E402
from pkob4.gen4 import Gen4Error  # noqa: E402

NAMES = ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
         "EraseChip", "EraseProgmemRange", "WriteProgmem", "WriteProgmemWords")
SCR = {k: k.encode() for k in NAMES}
DEV = {0xA77C: {"name": "DSPIC33AK512MPS512", "code": [(0x800000, 0x880000)], "config": [(0x7F3000, 0x7F5000)]}}
FE = b"\xFE" + b"\xFF" * 15


class FakeChip:
    """A PKOB4 + a dsPIC33AK whose FBTSEQ words follow the measured rule."""

    def __init__(self, fbtseq=FE):
        self.mem = {q: fbtseq for q in ops.FBTSEQ}   # quad-word address -> 16 bytes; absent = blank
        self.calls, self.latched = [], set()

    def fw_info(self):
        return {"app": "000000", "serial": "FAKE"}

    def target_vdd_mv(self):
        return 3300

    def script(self, what, scr, params=b"", kind=0, data_len=0):
        self.calls.append((what, None))
        if what == "EnterTMOD_LV":  # the reset: what is programmed now is what the chip "remembers"
            self.latched = {q for q in ops.FBTSEQ if self.mem.get(q, b"\xFF" * 16) != b"\xFF" * 16}
        if what == "EraseChip":
            self.mem.clear()
        if what == "EraseProgmemRange":
            lo, n = struct.unpack("<II", params)
            for q in [q for q in self.mem if lo <= q < lo + n]:
                del self.mem[q]
        if what == "GetDeviceID":
            return b"\0" * 24 + struct.pack("<I", 0xA77C)
        return b"\0" * 64

    def upload(self, what, scr, params, n):
        addr = struct.unpack_from("<I", params)[0]
        self.calls.append((what, addr))
        out = bytearray(b"\xFF" * n)
        for q, d in self.mem.items():
            for i in range(16):
                if 0 <= q + i - addr < n:
                    out[q + i - addr] = d[i]
        return bytes(out)

    def download(self, what, scr, params, data):
        addr = struct.unpack_from("<I", params)[0]
        self.calls.append((what, addr))
        if what in ("WriteProgmem", "WriteProgmemWords"):
            for off in range(0, len(data), 16):
                q, d = addr + off, data[off:off + 16]
                if q in self.latched:
                    continue  # silently ignored, as on the real chip
                if d != b"\xFF" * 16:
                    self.mem[q] = d


def image(fbtseq=True):
    h = IntelHex()
    h.puts(0x800000, b"\x11\x22\x33\x44" * 8)
    h.puts(0x7F3010, b"\xDF\x7F\xFF\xFF")
    if fbtseq:
        for q in ops.FBTSEQ:
            h.puts(q, FE)
    return h


class FullFlashFbtseq(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ops.packs, "load_scripts", return_value=(SCR, ["dsPIC33AK512MPS512"], "fake")),
                  mock.patch.object(ops.packs, "load_devices", return_value=DEV)):
            p.start()
            self.addCleanup(p.stop)

    def flash(self, chip, h):
        with ops.Target(chip) as t:
            t.program(h, full=True, log=lambda *_: None)

    def test_fbtseq_already_programmed_now_verifies(self):
        chip = FakeChip()
        self.flash(chip, image())
        for q in ops.FBTSEQ:
            self.assertEqual(chip.mem[q], FE)

    def test_without_the_resets_the_fake_reproduces_the_bug(self):  # proves the fake models 057
        chip = FakeChip()
        with mock.patch.object(ops.Target, "reenter", lambda self: None):
            with self.assertRaises(Gen4Error) as cm:
                self.flash(chip, image())
        self.assertIn("did not take", str(cm.exception))

    def test_order_is_mdbs(self):
        chip = FakeChip(fbtseq=b"\xFF" * 16)
        self.flash(chip, image())
        seq = [c for c in chip.calls if c[0] in ("EraseChip", "ExitTMOD", "EnterTMOD_LV", "WriteProgmemWords",
                                                  "WriteProgmem")]
        first = seq.index(("EraseChip", None))
        self.assertEqual(seq[first:first + 10], [
            ("EraseChip", None), ("ExitTMOD", None), ("EnterTMOD_LV", None), ("EraseChip", None),
            ("WriteProgmemWords", 0x7F48D0), ("ExitTMOD", None), ("EnterTMOD_LV", None),
            ("WriteProgmemWords", 0x7F40D0), ("ExitTMOD", None), ("EnterTMOD_LV", None)])
        self.assertEqual(seq[first + 10][0], "WriteProgmem")  # then program memory, then the other config words
        self.assertEqual([a for w, a in seq if w == "WriteProgmemWords"], [0x7F48D0, 0x7F40D0, 0x7F3010])

    def test_image_without_fbtseq_still_erases_twice_and_writes_no_fbtseq(self):
        chip = FakeChip()
        self.flash(chip, image(fbtseq=False))
        names = [w for w, _ in chip.calls]
        self.assertEqual(names.count("EraseChip"), 2)
        self.assertNotIn(("WriteProgmemWords", 0x7F40D0), chip.calls)
        self.assertNotIn(0x7F40D0, chip.mem)  # left blank, as the hex says nothing about it

    def test_fast_flash_is_unchanged(self):
        chip = FakeChip()
        chip.mem[0x7F3010] = b"\xDF\x7F\xFF\xFF" + b"\xFF" * 12
        with ops.Target(chip) as t:
            t.program(image(), full=False, log=lambda *_: None)
        names = [w for w, _ in chip.calls]
        self.assertNotIn("EraseChip", names)
        self.assertEqual(names.count("EnterTMOD_LV"), 1)


if __name__ == "__main__":
    unittest.main()
