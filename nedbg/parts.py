"""The parts nedbg supports, and what it reads about them from the installed DFP at run time.

Nothing Microchip-authored is shipped: the Device ID, the size of program memory and the FSIGN
address / factory value come from the DFP's edc/<PART>.PIC; the programming scripts pymcuprog runs
are the DFP's scripts/<part>/ folder. The pymcuprog device info (DEVICE_INFO) of a part pymcuprog
does not ship is built from those values and the dsPIC33CK constants below.

FSIGN (dsPIC33CK, PC 0x2BF14 on the dsPIC33CK256MC005) is a hidden configuration word, the ROM boot
flag: if it does not hold its factory value (0xFF7FFF) the chip does not boot. The XC-DSC HEX does not
carry it, and pymcuprog's bulk erase leaves it erased (0xFFFFFF; measured on EV08P02A 2026-12-07),
so a plain pymcuprog write of a build HEX leaves a chip that does not start. hexprep adds the
factory value to the image (and refuses any other value); cli reads it back after the write.
"""
import glob
import os
import re
from dataclasses import dataclass

USER_PACKS = os.path.join(os.path.expanduser("~"), ".mchp_packs", "Microchip")
MPLAB_PACKS = r"C:\Program Files\Microchip\MPLABX\v*\packs\Microchip"

# Parts checked on a board, lower case -> DFP family folder. Add a part only after the same bench
# check (flash of a build HEX, verify, FSIGN read-back, reset, boot banner).
SUPPORTED = {"dspic33ck256mc005": "dsPIC33CK-MC_DFP"}  # EV08P02A, 2026-12-07

# What the bench check was done with (dsPIC33CK-MC_DFP 1.11.412): the DFP a later run reads must
# still give exactly these values, or the part is refused (exit 3) until it is checked again.
VERIFIED = {
    "dspic33ck256mc005": dict(device_id=0xA272, flash_words=0x2C000, cfg_begin=0x2BF00,
                              erase_page_words=1024, row_words=128, fsign_pc=0x2BF14, fsign_factory=0xFF7FFF),
}

# dsPIC33CK flash is programmed in double-words (2 instruction words, one ECC code): a double-word
# can be written once after an erase, never patched. pymcuprog's flash_write_size_bytes (8 = 2 words
# x 4 HEX bytes) is that double-word; validate() checks the DFP agrees and FSIGN is aligned to one.
DOUBLE_WORD_PC = 4  # PC units per double-word

# dsPIC33CK program memory as pymcuprog models it (the same values as pymcuprog's own
# dspic33ck64mc105.py): 2-word write latches, 4-word reads, the debug executive at 0x800000.
CK_CONSTANTS = {
    "architecture": "dsPIC33",
    "interface": "icsp",
    "flash_address_byte": 0,
    "flash_page_size_bytes": 8,
    "flash_write_size_bytes": 8,
    "flash_read_size_bytes": 16,
    "flash_isolated_erase": True,
    "icd_address_byte": 0x800000 * 2,
    "icd_size_bytes": 512 * 16,
    "icd_page_size_bytes": 8,
    "icd_write_size_bytes": 8,
    "icd_read_size_bytes": 16,
    "icd_isolated_erase": True,
}


@dataclass(frozen=True)
class Part:
    name: str             # lower case, as pymcuprog names its device modules
    pic: str              # the DFP .PIC it was read from
    scripts: str          # the DFP scripts folder pymcuprog runs (packpath)
    device_id: int        # 16-bit Device ID (the DeviceIDSector value >> 16)
    flash_words: int      # program memory incl. the configuration words, in PC units
    fsign_pc: int         # FSIGN address (PC units)
    fsign_factory: int    # FSIGN factory value (24 bit)
    cfg_begin: int = 0    # configuration-word area (WORMHoleSector) start, PC units; it ends at flash_words
    erase_page_words: int = 0  # Programming erasepagesize (instruction words)
    row_words: int = 0    # ProgrammingRowSize progop="pgm" (instruction words)

    @property
    def dfp(self):
        """DFP folder name and version, e.g. dsPIC33CK-MC_DFP 1.11.412 (from the .PIC path)."""
        parts = os.path.normpath(self.pic).split(os.sep)
        return " ".join(parts[-4:-2]) if len(parts) >= 4 else self.pic

    @property
    def fsign_hex(self):
        """Byte address of FSIGN in a dsPIC HEX / in pymcuprog's flash memory (2 bytes per PC unit,
        4 bytes per instruction word, the 4th a phantom 0x00)."""
        return self.fsign_pc * 2


def _ver(path):
    m = re.search(r"[\\/](\d+(?:\.\d+)+)[\\/]", path)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def _attr(tag, name):
    m = re.search(r'edc:%s="(0x[0-9A-Fa-f]+)"' % name, tag)
    if not m:
        raise LookupError(f"{name} missing in {tag[:80]}...")
    return int(m.group(1), 16)


def parse_pic(text, name, pic="", scripts=""):
    """Part from the text of a .PIC (separate from find() so it can be tested without packs)."""
    prog = re.search(r"<edc:Programming [^>]*>", text)
    row = re.search(r'<edc:ProgrammingRowSize [^>]*edc:progop="pgm"[^>]*>', text)
    dev = re.search(r"<edc:DeviceIDSector [^>]*>", text)
    worm = re.search(r"<edc:WORMHoleSector [^>]*>", text)
    fsign = re.search(r'<edc:DCRDef [^>]*edc:cname="FSIGN"[^>]*>', text)
    if not (dev and worm and fsign and prog and row):
        raise LookupError(f"{name}: Programming / ProgrammingRowSize / DeviceIDSector / WORMHoleSector / FSIGN "
                          f"not found in {pic or 'the .PIC'}")
    num = lambda tag, a: int(re.search(r'edc:%s="(\d+)"' % a, tag).group(1))  #heredoc-ok
    return Part(name=name, pic=pic, scripts=scripts,
                device_id=_attr(dev.group(0), "value") >> 16,
                flash_words=_attr(worm.group(0), "endaddr"),
                fsign_pc=_attr(fsign.group(0), "_addr"),
                fsign_factory=_attr(fsign.group(0), "factorydefault"),
                cfg_begin=_attr(worm.group(0), "beginaddr"),
                erase_page_words=num(prog.group(0), "erasepagesize"),
                row_words=num(row.group(0), "nzsize"))


def validate(part):
    """Refuse (LookupError) a part whose DFP values do not fit what the tool assumes: program memory a
    whole number of erase pages and of rows, the configuration-word area inside program memory, FSIGN
    inside it and on a double-word boundary (so the FSIGN double-word is written once, after the erase,
    as the ECC needs), and pymcuprog's write size = one double-word."""
    pc_page, pc_row = part.erase_page_words * 2, part.row_words * 2
    checks = [
        (part.device_id not in (0, 0xFFFF), f"Device ID 0x{part.device_id:04X}"),
        (pc_page > 0 and part.flash_words % pc_page == 0,
         f"program memory 0x{part.flash_words:X} is not a whole number of {part.erase_page_words}-word erase pages"),
        (pc_row > 0 and pc_page % pc_row == 0, f"erase page {part.erase_page_words} / row {part.row_words} words"),
        (0 < part.cfg_begin < part.flash_words, f"configuration area at 0x{part.cfg_begin:X}"),
        (part.cfg_begin <= part.fsign_pc < part.flash_words, f"FSIGN 0x{part.fsign_pc:X} outside the configuration area"),
        (part.fsign_pc % DOUBLE_WORD_PC == 0, f"FSIGN 0x{part.fsign_pc:X} not on a double-word boundary"),
        (CK_CONSTANTS["flash_write_size_bytes"] == DOUBLE_WORD_PC * 2, "pymcuprog write size is not a double-word"),
        (0 <= part.fsign_factory <= 0xFFFFFF, f"FSIGN factory value 0x{part.fsign_factory:X}"),
    ]
    bad = [why for ok, why in checks if not ok]
    want = VERIFIED.get(part.name)
    if want is None:
        bad.append("no bench-verified values (parts.VERIFIED)")
    else:
        bad += [f"{k} 0x{getattr(part, k):X}, bench-verified 0x{v:X}" for k, v in want.items() if getattr(part, k) != v]
    if bad:
        raise LookupError(f"{part.name} ({part.pic}): " + "; ".join(bad))
    return part


def find(device, roots=None):
    """Part for --device from the newest installed DFP that has both its .PIC and its scripts.
    ValueError: not a supported part. FileNotFoundError: no such DFP installed."""
    name = device.lower()
    if name not in SUPPORTED:
        raise ValueError(f"--device {device}: not supported (checked on a board: "
                         f"{', '.join(sorted(SUPPORTED))})")
    roots = roots if roots is not None else (USER_PACKS, *glob.glob(MPLAB_PACKS))
    best = None
    for root in roots:
        for d in glob.glob(os.path.join(root, SUPPORTED[name], "*")):
            pic = next((p for p in glob.glob(os.path.join(d, "edc", "*.PIC"))
                        if os.path.basename(p).lower() == name + ".pic"), None)
            scripts = os.path.join(d, "scripts", name)
            if pic and os.path.isfile(os.path.join(scripts, name + "pds.py")):
                if best is None or _ver(d + os.sep) > _ver(best[0] + os.sep):
                    best = (d, pic, scripts)
    if best is None:
        raise FileNotFoundError(f"{SUPPORTED[name]} with edc/{name.upper()}.PIC and scripts/{name}/ not found "
                                f"under {USER_PACKS} or {MPLAB_PACKS} (install the DFP in MPLAB X)")
    with open(best[1], encoding="utf-8", errors="replace") as fh:
        return validate(parse_pic(fh.read(), name, best[1], best[2]))


def device_info(part, chiperase_effect):
    """pymcuprog DEVICE_INFO for `part` (chiperase_effect = pymcuprog's ChiperaseEffect enum)."""
    info = {"name": part.name, "device_id": part.device_id, "flash_size_words": part.flash_words,
            "flash_chiperase_effect": chiperase_effect.ALWAYS_ERASED,
            "icd_chiperase_effect": chiperase_effect.NOT_ERASED}
    info.update(CK_CONSTANTS)
    return info


# The device-info fields the flash flow depends on (erase / write / verify / FSIGN read of program memory).
DEPENDS = ("device_id", "flash_size_words", "flash_address_byte", "flash_page_size_bytes",
           "flash_write_size_bytes", "flash_read_size_bytes", "flash_isolated_erase", "flash_chiperase_effect",
           "architecture", "interface")


def install_device_info(part):
    """Make `import pymcuprog.deviceinfo.devices.<part>` work and say where its device info came from.

    A device module pymcuprog itself has (a future pymcuprog that supports the part) is used as it is,
    never replaced -- but only after every field this tool depends on (DEPENDS: Device ID, size,
    address, page / write / read size, erase behaviour, architecture, interface) is checked against
    the values built from the DFP (LookupError if any differs). Otherwise one is built from the DFP
    values. site-packages is not written to: a built module only lives in sys.modules."""
    import importlib
    import importlib.util
    import sys
    import types
    from pymcuprog.deviceinfo.eraseflags import ChiperaseEffect
    modname = "pymcuprog.deviceinfo.devices." + part.name
    mod = sys.modules.get(modname)
    if mod is not None and getattr(mod, "NEDBG_BUILT", False):
        return f"built from {part.pic} ({part.dfp})"
    if mod is not None or importlib.util.find_spec(modname) is not None:
        info = (mod or importlib.import_module(modname)).DEVICE_INFO
        mine = device_info(part, ChiperaseEffect)
        diff = [f"{k}={info.get(k)!r} (DFP: {mine[k]!r})" for k in DEPENDS if info.get(k) != mine[k]]
        if diff:
            raise LookupError(f"pymcuprog's own device info for {part.name} differs from {part.dfp}: "
                              f"{', '.join(diff)}: refused")
        return f"pymcuprog's own {modname} (checked against {part.dfp})"
    mod = types.ModuleType(modname, f"pymcuprog device info for {part.name}, built by nedbg from {part.pic}")
    mod.DEVICE_INFO = device_info(part, ChiperaseEffect)
    mod.NEDBG_BUILT = True
    sys.modules[modname] = mod
    return f"built from {part.pic} ({part.dfp})"
