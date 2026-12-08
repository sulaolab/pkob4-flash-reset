"""Prepare a dsPIC33CK HEX for pymcuprog: check its range and put the factory FSIGN into it.

A dsPIC HEX holds 4 bytes per instruction word (2 per PC unit): 3 data bytes, then a phantom 0x00.
The FSIGN double-word is FSIGN and the word after it (written together: 2-word latches).
  - neither in the HEX (a normal XC-DSC build):      FSIGN = factory, next word blank, added
  - FSIGN = factory and the next word blank / absent (a read-back backup of a good chip): kept
  - anything else:                                    refused (the chip would not boot)

dsPIC33AK (part.family "ak", see prepare_ak): no FSIGN and nothing is added or changed; the HEX is only
checked to lie inside the program flash and the configuration-word memory pymcuprog writes, and to leave
FBOOT / FBOOTBKUP absent or erased (Single Boot; parts.AK_BOOT_*). ak_check_backup reads a backup HEX
back and compares it with what was read from the chip.
"""
from intelhex import IntelHex

from . import parts

BLANK = 0xFFFFFF
W = parts.AK_WORD_BYTES  # bytes per dsPIC33AK word


def _word(ih, addr):
    """(present, 24-bit value) of the instruction word at byte address addr (missing bytes read 0xFF).
    (IntelHex has no __contains__: `addr in ih` would iterate every address from 0 -- never use it.)"""
    data = ih.todict()
    have = [(addr + i) in data for i in range(3)]
    if not any(have):
        return False, None
    return True, sum((data[addr + i] if have[i] else 0xFF) << (8 * i) for i in range(3))


def _put(ih, addr, value):
    for i in range(3):
        ih[addr + i] = (value >> (8 * i)) & 0xFF
    ih[addr + 3] = 0x00


def prepare(path, part):
    """(IntelHex ready to write, what was done: "added" / "kept"). ValueError when the HEX cannot be
    written to this part (data outside program memory, or an FSIGN double-word other than factory)."""
    ih = IntelHex()
    ih.fromfile(path, format="hex")
    if len(ih) == 0:
        raise ValueError(f"{path}: the HEX holds no data")
    if part.family == "ak":
        return ih, prepare_ak(ih, path, part)
    top = part.flash_words * 2
    if ih.minaddr() < 0 or ih.maxaddr() >= top:
        raise ValueError(f"{path}: data at HEX address 0x{ih.maxaddr():X}, outside {part.name} program memory "
                         f"(0x0-0x{top - 1:X}); refused before the target is touched")
    a = part.fsign_hex
    has_f, f = _word(ih, a)
    has_n, n = _word(ih, a + 4)
    if not has_f and not has_n:
        _put(ih, a, part.fsign_factory)
        _put(ih, a + 4, BLANK)
        return ih, "added"
    if f == part.fsign_factory and (not has_n or n == BLANK):
        if not has_n:
            _put(ih, a + 4, BLANK)
        return ih, "kept"
    show = lambda present, v: f"{v:06X}" if present else "absent"
    raise ValueError(f"{path}: the HEX writes the FSIGN double-word at PC 0x{part.fsign_pc:06X} with "
                     f"{show(has_f, f)} {show(has_n, n)}, not the factory {part.fsign_factory:06X} {BLANK:06X}: "
                     f"refused (the chip would not boot)")


def word_at(data, offset):
    """24-bit word at byte `offset` of raw flash bytes read back by pymcuprog."""
    return data[offset] | data[offset + 1] << 8 | data[offset + 2] << 16


def ak_ranges(part):
    """[(name, first byte, end byte)] of the memories a dsPIC33AK HEX may hold data in (HEX address = byte
    address): the configuration-word memory pymcuprog writes, and the single-partition program flash."""
    cfg_top = part.cfg_begin_byte + parts.AK_CONSTANTS["config_words_size_bytes"]
    return [("configuration words", part.cfg_begin_byte, cfg_top),
            ("program flash", part.flash_begin_byte, part.flash_end_byte)]


def ak_memory(part, name):
    """(first byte, size) of pymcuprog's dsPIC33AK memory `name` ("config_words" or "flash")."""
    _, lo, hi = ak_ranges(part)[{"config_words": 0, "flash": 1}[name]]
    return lo, hi - lo


# Why only an erased FBOOT / FBOOTBKUP is taken (parts.AK_BOOT_*), quoted in both refusals.
AK_SINGLE_BOOT = ("this tool handles Single Boot (single partition) only, which is FBOOT and FBOOTBKUP left "
                  "erased: BTMODE cannot be written as 11 (Single) or 00 (Reserved), Single Boot is set by erasing "
                  "FBOOT (Flash Programming Specification, section 1.6)")


def ak_boot_text(value):
    """FBOOT / FBOOTBKUP value -> its fields, e.g. "BTMODE 10 = Dual Boot, PROG 0 = programmed"."""
    mode, prog = value & 0x3, (value >> 2) & 1
    text = (f"BTMODE {mode:02b} = {parts.AK_BTMODE_TEXT[mode]}, PROG {prog} = "
            f"{'not programmed' if prog else 'programmed'}")
    if value | parts.AK_BOOT_IMPL != 0xFFFFFFFF:
        text += ", unimplemented bits not 1"
    return text


def ak_boot_problems(words, part):
    """["FBOOT 0x7F40D0 = 0x... (fields)", ...] for each of FBOOT / FBOOTBKUP that `words` {byte address:
    32-bit value} holds with a value other than erased; [] when both are absent or erased."""
    out = []
    for name, ad in zip(parts.AK_BOOT_WORDS, (part.fboot_byte, part.fbootbkup_byte)):
        v = words.get(ad)
        if v is not None and v != part.fboot_factory:
            out.append(f"{name} 0x{ad:06X} = 0x{v:08X} ({ak_boot_text(v)})")
    return out


def prepare_ak(ih, path, part):
    """{byte address: 32-bit value} of the configuration words the HEX writes (bytes the HEX leaves out
    read 0xFF, as pymcuprog pads them). ValueError when any data lies outside ak_ranges(part), or FBOOT /
    FBOOTBKUP is in the HEX with a value other than erased (ak_boot_problems)."""
    ranges = ak_ranges(part)
    for start, stop in ih.segments():
        if not any(lo <= start and stop <= hi for _, lo, hi in ranges):
            where = ", ".join(f"{n} 0x{lo:X}-0x{hi - 1:X}" for n, lo, hi in ranges)
            raise ValueError(f"{path}: data at HEX address 0x{start:X}-0x{stop - 1:X}, outside {part.name} ({where}; "
                             f"single partition); refused before the target is touched")
    data = ih.todict()
    _, lo, hi = ranges[0]
    words = {}
    for a in sorted({a - a % W for a in data if isinstance(a, int) and lo <= a < hi}):
        words[a] = sum(data.get(a + i, 0xFF) << (8 * i) for i in range(W))
    bad = ak_boot_problems(words, part)
    if bad:
        raise ValueError(f"{path}: the HEX writes {'; '.join(bad)}: refused before the target is touched; "
                         f"{AK_SINGLE_BOOT}. Dual-partition images are not supported (the HEX is not changed)")
    return words


def ak_words(data, base):
    """{byte address: 32-bit word} of raw bytes read from byte address `base` (whole words only)."""
    return {base + o: ak_word(data, o) for o in range(0, len(data) - len(data) % W, W)}


def ak_check_backup(path, regions):
    """Read the backup HEX `path` back and compare it with what was read from the chip, regions [(first
    byte, data)]: the file must hold exactly those address ranges, byte for byte. Returns the number of
    bytes; ValueError otherwise."""
    ih = IntelHex()
    ih.fromfile(path, format="hex")
    spans = lambda segs: ", ".join(f"0x{a:X}-0x{b - 1:X}" for a, b in segs) or "nothing"
    want = sorted((lo, lo + len(d)) for lo, d in regions)
    got = sorted(ih.segments())
    if got != want:
        raise ValueError(f"{path} holds {spans(got)}, not {spans(want)}")
    for lo, d in regions:
        if bytes(ih.tobinarray(start=lo, size=len(d))) != bytes(d):
            raise ValueError(f"{path}: 0x{lo:X}-0x{lo + len(d) - 1:X} is not what was read from the chip")
    return sum(len(d) for _, d in regions)



def ak_word(data, offset):
    """32-bit little-endian word at byte `offset` of raw bytes read back by pymcuprog."""
    return int.from_bytes(bytes(data[offset:offset + W]), "little")
