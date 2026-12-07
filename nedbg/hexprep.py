"""Prepare a dsPIC33CK HEX for pymcuprog: check its range and put the factory FSIGN into it.

A dsPIC HEX holds 4 bytes per instruction word (2 per PC unit): 3 data bytes, then a phantom 0x00.
The FSIGN double-word is FSIGN and the word after it (written together: 2-word latches).
  - neither in the HEX (a normal XC-DSC build):      FSIGN = factory, next word blank, added
  - FSIGN = factory and the next word blank / absent (a read-back backup of a good chip): kept
  - anything else:                                    refused (the chip would not boot)
"""
from intelhex import IntelHex

BLANK = 0xFFFFFF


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
