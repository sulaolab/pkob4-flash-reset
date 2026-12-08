"""dsPIC33CK through a PKOB4: the same ICSP session as ops.Target, with dsPIC33CK memory.
Verified on ck-ev97 (dsPIC33CK1024MP710, 2026-12-07): UDID, probe, full flash + backup, flash of the backup, --fast,
boot after each. The refusals below are tested against a fake chip only (tests/test_ck.py).

What differs from dsPIC33AK (learned on ck-ev97 = dsPIC33CK1024MP710, 2026-12-01 / 12-02):
- Addresses are PC units (HEX byte address / 2). One instruction = 24 bits, 4 HEX bytes (the 4th,
  the "phantom" byte, is not stored).
- ReadProgmem / WriteProgmem params are (PC, packed bytes); the data is packed two instructions in
  6 bytes: lo16(A) hi8(A) hi8(B) lo16(B). Writes are double-words: a pair starting at PC % 4 == 0.
  A read of 2 instructions (6 B) times out, so every read is rounded up to 4 instructions.
- The configuration words are the top 0x100 PC of the last flash page (DFP WORMHoleSector
  "cfgmem", 0xAFF00 on the CK1024), so a page erase of that page erases them. That page also holds
  FSIGN (cfg + 0x14), a hidden word the HEX does not carry: if it is not 0xFF7FFF the chip does
  not boot, and verify cannot see it. EraseChip with parameter 0 erases the chip AND puts FSIGN
  back to 0xFF7FFF; a page erase of the config page leaves it blank (= dead board, 12-01).
  A HEX may carry FSIGN only at its factory value (a backup() of a good chip does): it is never
  written -- EraseChip(0) puts it back and the read-back after programming proves it.
- FBOOT (DFP WORMHoleSector "bootcfg", PC 0x801800) selects single / dual partition (BTMODE field,
  definition read from the DFP: packs._fboot). Single or dual is the application's choice; this
  tool only knows the single-partition memory map (config words and FSIGN at the top of flash), so
  it programs a chip only after reading that its FBOOT says single partition, refuses a chip in a
  dual-partition mode, a HEX whose FBOOT differs from the chip's (changing the mode needs WriteFBOOT,
  not implemented) and a dual-partition image (data at PC >= 0x400000). Dual-partition support would
  be an addition (its own map), not a change of this check.
Every refusal comes before the first erase.
"""
import struct
import time

from intelhex import IntelHex

from . import ops
from .gen4 import Gen4Error

PAGE = 0x800                # PC span of one flash page (1024 instructions)
PAGE_B = PAGE // 2 * 3      # packed bytes per page (0xC00)
BLANK = 0xFFFFFF
UDID_PC, UDID_N = 0x801200, 5
PART2 = 0x400000            # dual-partition: partition 2 (not supported)
BOOTCFG = 0x800000          # FBOOT and the other words above program memory
FSIGN_OFF, FSIGN_FACTORY = 0x14, 0xFF7FFF
READ_MAX = 1364             # instructions per ReadProgmem (multiple of 4, < 4 KiB packed)
WRITE_MAX = 0x3000          # packed bytes per WriteProgmem (multiple of 6)


def unpack(b):
    out = []
    for i in range(0, len(b) - 5, 6):
        lo1, hi1, hi2, lo2 = struct.unpack_from("<HBBH", b, i)
        out += [(hi1 << 16) | lo1, (hi2 << 16) | lo2]
    return out


def pack(ins):
    if len(ins) % 2:
        raise ValueError("dsPIC33CK data goes in pairs of instructions")
    out = bytearray()
    for a, b in zip(ins[0::2], ins[1::2]):
        out += struct.pack("<HBBH", a & 0xFFFF, a >> 16, b >> 16, b & 0xFFFF)
    return bytes(out)


def hex_words(h):
    """{PC: 24-bit word} for every instruction the HEX has at least one byte of (missing bytes = FF)."""
    out = {}
    for s, e in h.segments():
        for a in range(s & ~3, e, 4):
            b = h.tobinarray(start=a, size=3)
            out[a // 2] = b[0] | (b[1] << 8) | (b[2] << 16)
    return out


class CkTarget(ops.Target):
    # -- memory -----------------------------------------------------------------------------------
    def read_words(self, pc, n):
        """n instructions from PC `pc` (even). Reads start on a pair and cover >= 4 instructions."""
        skip = (pc & 3) // 2
        pc, left, out = pc & ~3, n + skip, []
        while left > 0:
            k = min(READ_MAX, (left + 3) & ~3)
            out += unpack(self.pk.upload("ReadProgmem", self.scr["ReadProgmem"], struct.pack("<II", pc, k * 3), k * 3))
            pc, left = pc + 2 * k, left - k
        return out[skip:skip + n]

    def read(self, addr, n):
        """Bytes in HEX layout (addr = HEX byte address, 4 bytes per instruction, phantom byte 0)."""
        if addr % 4 or n % 4:
            raise ValueError("dsPIC33CK reads are whole instructions (4 HEX bytes)")
        return b"".join(struct.pack("<I", w) for w in self.read_words(addr // 2, n // 4))

    def udid(self):
        return tuple(self.read_words(UDID_PC, UDID_N))

    def regions(self):
        """(flash (lo, hi), config sector (lo, hi), FBOOT sectors) in PC units, single partition."""
        if not self.device:
            raise Gen4Error(f"DevID 0x{self.devid:04X} not in the installed DFPs -- memory map unknown")
        code = ops._merge(r for r in self.device["code"] if r[0] < PART2)
        cfg = [tuple(r) for r in self.device["config"] if r[0] < PART2]
        boot = [tuple(r) for r in self.device["config"] if r[0] >= BOOTCFG]  # not partition 2's config
        if len(code) != 1 or not cfg:
            raise Gen4Error(f"{self.name}: unexpected memory map in the DFP (code {code}, config {cfg})")
        top = max(cfg)  # the single-partition config words sit at the top of flash
        return (code[0][0] & ~(PAGE - 1), (top[1] + PAGE - 1) & ~(PAGE - 1)), top, boot

    def classify(self, h):
        """(program words, config words, FBOOT words) of the HEX, each {PC: word}. Refuses (Gen4Error,
        nothing touched) a HEX with no data, data outside program / config / FBOOT memory, partition-2
        data, or an FSIGN double-word other than blank / factory (0xFF7FFF, 0xFFFFFF). A factory FSIGN
        (as backup() saves it) is dropped from the config words: it is restored by EraseChip(0), never
        written, and checked by verify / the FSIGN read-back."""
        (flo, fhi), (clo, chi), boot = self.regions()
        words = hex_words(h)
        if not words:
            raise Gen4Error("HEX file contains no data: nothing was erased or written")
        code = ops._merge(r for r in self.device["code"] if r[0] < PART2)
        prog, conf, fb, stray = {}, {}, {}, []
        for pc, w in words.items():
            if clo <= pc < chi:
                conf[pc] = w
            elif any(lo <= pc < hi for lo, hi in code):
                prog[pc] = w
            elif any(lo <= pc < hi for lo, hi in boot):
                fb[pc] = w
            else:
                stray.append(pc)
        if stray:
            p2 = [pc for pc in stray if PART2 <= pc < BOOTCFG]
            what = "partition-2 (dual-partition) data, not supported" if p2 else "outside program/config memory"
            raise Gen4Error(f"HEX has {len(stray)} instruction(s) {what} (first PC 0x{min(stray):06X}): "
                            "nothing was erased or written")
        fsign = clo + FSIGN_OFF
        if conf.get(fsign, BLANK) not in (BLANK, FSIGN_FACTORY) or conf.get(fsign + 2, BLANK) != BLANK:
            raise Gen4Error(f"HEX writes the FSIGN double-word at PC 0x{fsign:06X} with "
                            f"{conf.get(fsign, BLANK):06X} {conf.get(fsign + 2, BLANK):06X}, not the factory "
                            f"{FSIGN_FACTORY:06X} {BLANK:06X}: refused (the chip would not boot or the write would fail); "
                            "nothing was erased or written")
        conf.pop(fsign, None)
        conf.pop(fsign + 2, None)
        return prog, conf, fb

    def _check_single_partition(self):
        """Refuse (before any erase) a chip whose FBOOT is not single partition, or whose FBOOT the DFP
        does not describe so that it cannot be read. A part without FBOOT has one partition only."""
        fb = self.device.get("fboot")
        if fb == "absent":
            return
        if not fb:
            raise Gen4Error(f"{self.name}: the DFP's FBOOT / BTMODE definition is not understood, so single-partition "
                            "mode cannot be confirmed: nothing was erased or written")
        w = self.read_words(fb["pc"], 1)[0]
        if w & fb["mask"] != fb["single"]:
            raise Gen4Error(f"{self.name} is in a dual-partition mode (FBOOT 0x{w:06X} at PC 0x{fb['pc']:06X}, "
                            f"BTMODE {w & fb['mask']:X}, single = {fb['single']:X}): this tool supports single-partition "
                            "chips only; nothing was erased or written")

    def _check_fboot(self, fb):
        if not fb:
            return
        lo = min(fb) & ~3
        have = self.read_words(lo, 4)
        diff = [pc for pc, w in fb.items() if have[(pc - lo) // 2] != w]
        if diff:
            pc = diff[0]
            raise Gen4Error(f"FBOOT at PC 0x{pc:06X}: HEX {fb[pc]:06X}, chip {have[(pc - lo) // 2]:06X}. Changing the "
                            "partition mode is not supported: nothing was erased or written")

    def backup(self, path):
        (flo, fhi), _, boot = self.regions()
        ih, n = IntelHex(), 0
        for lo, hi in [(flo, fhi), *boot]:
            ws = self.read_words(lo, (hi - lo) // 2)
            for i in range(0, len(ws), 2):
                pair = ws[i:i + 2]
                if any(w != BLANK for w in pair):
                    for j, w in enumerate(pair):
                        ih.puts((lo + 2 * (i + j)) * 2, struct.pack("<I", w))
                    n += 4 * len(pair)
        ih.write_hex_file(path)
        return n

    def verify(self, h):
        """[(PC, want, got)] for every HEX instruction the chip does not hold. The FSIGN word itself is
        left out: classify() allows it blank or factory and never writes it, and program() checks it with
        its own read-back (must be factory). Its double-word neighbour is verified as usual."""
        words = hex_words(h)
        words.pop(self.regions()[1][0] + FSIGN_OFF, None)
        bad = []
        for lo, n in _word_runs(sorted(words)):
            got = self.read_words(lo, n)
            bad += [(lo + 2 * i, words[lo + 2 * i], g) for i, g in enumerate(got)
                    if lo + 2 * i in words and words[lo + 2 * i] != g]
        return bad

    def program(self, h, full=True, log=print):
        """full=True: EraseChip(0) (restores FSIGN), program memory + config words, verify, FSIGN check.
        full=False: page-erase only the program pages the HEX touches; the config words must already
        match and the config page must not hold program data (its erase would blank FSIGN)."""
        (flo, fhi), (clo, chi), _ = self.regions()
        prog, conf, fb = self.classify(h)  # validated before the first erase
        self._check_single_partition()
        self._check_fboot(fb)
        cfg_page = clo & ~(PAGE - 1)
        fsign = clo + FSIGN_OFF
        if not full:  # a page erase cannot restore FSIGN: a chip whose FSIGN is not factory needs EraseChip(0)
            sign = self.read_words(fsign, 1)[0]
            if sign != FSIGN_FACTORY:
                raise Gen4Error(f"FSIGN (PC 0x{fsign:06X}) is {sign:06X}, not {FSIGN_FACTORY:06X}: the chip will not boot; "
                                "--fast cannot repair it, flash without --fast (EraseChip restores FSIGN). "
                                "Nothing was erased or written")
        t = time.perf_counter()
        if full:
            pages = sorted({pc & ~(PAGE - 1) for pc in (*prog, *conf)} | {cfg_page})
        else:
            pages = sorted({pc & ~(PAGE - 1) for pc in prog})
            if cfg_page in pages:
                raise Gen4Error(f"HEX has program data in the config page 0x{cfg_page:06X}: use full erase "
                                "(a page erase there blanks FSIGN)")
            have = self.read_words(clo, (chi - clo) // 2)
            diff = [pc for pc, w in conf.items() if have[(pc - clo) // 2] != w]
            if diff:
                raise Gen4Error(f"config differs at PC 0x{diff[0]:06X} ({len(diff)} words): use full erase")
        self.flash_full = full
        touch = full or bool(pages)  # --fast with no program page: nothing is erased or written (review P2-1)
        if touch:
            self.flash_changed = True
            self.flash_state = "erasing"  # from the first erase script on, the old image may be gone
        if full:
            self.pk.script("EraseChip", self.scr["EraseChip"], struct.pack("<I", 0))
        else:
            for lo, span in _page_runs(pages):
                self.pk.script("EraseProgmemRange", self.scr["EraseProgmemRange"],
                               struct.pack("<II", lo, span // PAGE * PAGE_B))
        for p in pages:
            ws = self.read_words(p, PAGE // 2)
            nb = [p + 2 * i for i, w in enumerate(ws) if w != BLANK and not (p + 2 * i == fsign and w == FSIGN_FACTORY)]
            if nb:
                raise Gen4Error(f"erase check failed at PC 0x{nb[0]:06X} ({len(nb)} words)")
        if touch:
            self.flash_state = "erased"
        if full and self.read_words(fsign, 1)[0] != FSIGN_FACTORY:
            raise Gen4Error(f"EraseChip did not restore FSIGN (PC 0x{fsign:06X}): the chip is erased and will not "
                            "boot until FSIGN is 0xFF7FFF")
        log(f"erase {'chip' if full else f'{len(pages)} pages'} {time.perf_counter() - t:.1f}s")
        t = time.perf_counter()
        want = {**prog, **conf} if full else prog
        nbytes = 0
        for p in pages:
            src = [want.get(p + 2 * i, BLANK) for i in range(PAGE // 2)]
            i = 0
            while i < len(src):
                if (src[i] == BLANK and src[i + 1] == BLANK) or p + 2 * i == fsign:
                    i += 2
                    continue
                j = i
                while (j < len(src) and not (src[j] == BLANK and src[j + 1] == BLANK) and p + 2 * j != fsign
                       and (j - i) * 3 < WRITE_MAX):
                    j += 2
                data = pack(src[i:j])
                self.pk.download("WriteProgmem", self.scr["WriteProgmem"], struct.pack("<II", p + 2 * i, len(data)), data)
                nbytes += len(data)
                i = j
        if touch:
            self.flash_state = "written"
        log(f"write {len(prog)} instructions + {len(conf) if full else 0} config words ({nbytes} packed B) "
            f"{time.perf_counter() - t:.1f}s")
        t = time.perf_counter()
        bad = self.verify(h)
        sign = self.read_words(fsign, 1)[0]
        log(f"verify {'PASS' if not bad else 'FAIL (%d instructions)' % len(bad)}, FSIGN {sign:06X} "
            f"{time.perf_counter() - t:.1f}s")
        if bad:
            pc, w, g = bad[0]
            raise Gen4Error(f"verify failed: {len(bad)} instructions differ, first PC 0x{pc:06X} hex {w:06X} target {g:06X}")
        if touch:  # (review P2-3) nothing written: a bad FSIGN read-back is reported by the error alone
            self.flash_state = "verified"
        if sign != FSIGN_FACTORY:
            raise Gen4Error(f"FSIGN (PC 0x{fsign:06X}) is {sign:06X}, not {FSIGN_FACTORY:06X}: the chip will not boot")
        self.flash_state = "good"


def _word_runs(pcs):
    """Sorted instruction PCs -> [(lo, n instructions)] of contiguous runs."""
    runs = []
    for pc in pcs:
        if runs and runs[-1][0] + 2 * runs[-1][1] == pc:
            runs[-1][1] += 1
        else:
            runs.append([pc, 1])
    return [tuple(r) for r in runs]


def _page_runs(pages):
    """Sorted page PCs -> [(lo, PC span)] of contiguous runs."""
    runs = []
    for p in pages:
        if runs and runs[-1][0] + runs[-1][1] == p:
            runs[-1][1] += PAGE
        else:
            runs.append([p, PAGE])
    return [tuple(r) for r in runs]
