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

dsPIC33AK (family "ak"; the dsPIC33AK512MPS506 of the EV17P63A Curiosity Nano) has no FSIGN. Its
flash is byte addressed from 0x800000 (4 bytes per instruction word, no phantom byte) and its
configuration words are a memory of their own (pymcuprog "config_words", 0x7F3000), written from the
HEX as they are -- no word gets a special treatment. pymcuprog ships the device info of this part:
it is used, never built here, and only after the fields the flow depends on (DEPENDS_AK) agree with
the DFP values and with the pymcuprog 3.19.4.61 module the flow was written against (AK_CONSTANTS).
Only the single-partition memory map and Single Boot mode are handled: a dual-partition HEX falls
outside that map, and a HEX or a target whose FBOOT / FBOOTBKUP is not erased is refused (AK_BOOT_*).
"""
import glob
import os
import re
from dataclasses import dataclass

USER_PACKS = os.path.join(os.path.expanduser("~"), ".mchp_packs", "Microchip")
MPLAB_PACKS = r"C:\Program Files\Microchip\MPLABX\v*\packs\Microchip"

# Parts checked on a board, lower case -> DFP family folder. Add a part only after the same bench
# check (flash of a build HEX, verify, FSIGN read-back, reset, boot banner).
SUPPORTED = {"dspic33ck256mc005": "dsPIC33CK-MC_DFP",     # EV08P02A, 2026-12-07
             "dspic33ak512mps506": "dsPIC33AK-MP_DFP"}   # EV17P63A: bench check not run yet (README)
# Family of each part (how the .PIC is read, how the HEX is checked, what flash does after the verify);
# a part not named here is a dsPIC33CK.
FAMILY = {"dspic33ak512mps506": "ak"}

# The DFP values each part was checked with (dsPIC33CK-MC_DFP 1.11.412: on the bench; dsPIC33AK-MP_DFP
# 1.7.283: read from the DFP, bench check not run yet): the DFP a later run reads must still give exactly
# these values, or the part is refused (exit 3) until it is checked again.
VERIFIED = {
    "dspic33ck256mc005": dict(device_id=0xA272, flash_words=0x2C000, cfg_begin=0x2BF00,
                              erase_page_words=1024, row_words=128, fsign_pc=0x2BF14, fsign_factory=0xFF7FFF),
    "dspic33ak512mps506": dict(device_id=0xA779, flash_begin_byte=0x800000, flash_end_byte=0x880000,
                               cfg_begin_byte=0x7F3000, cfg_end_byte=0x7F48D4, erase_page_words=1024, row_words=128,
                               fboot_byte=0x7F40D0, fbootbkup_byte=0x7F48D0, fboot_factory=0xFFFFFFFF),
}

# dsPIC33AK boot mode words (DFP DCRDef FBOOT and its copy FBOOTBKUP): BTMODE bits 1:0 (11 Single Boot,
# 10 Dual Boot, 01 Protected Dual Boot, 00 Reserved), PROG bit 2 (0 = programmed), bits 31:3 not
# implemented (read 1). The Flash Programming Specification of the dsPIC33AK512MC510 / dsPIC33AK512MPS512
# families (section 1.6, "Programming the FBOOT Configuration Register") says BTMODE cannot be written as
# 11 or 00: Single Boot is set by erasing FBOOT. So a single-partition image has FBOOT / FBOOTBKUP absent
# or erased (fboot_factory 0xFFFFFFFF), and a target is in Single Boot only with both erased. The field
# layout is checked in the DFP (_parse_pic_ak); no value of these words is ever changed by the tool.
AK_BOOT_WORDS = ("FBOOT", "FBOOTBKUP")
AK_BOOT_FIELDS = [("BTMODE", 0x3), ("PROG", 0x1)]                    # in bit order from bit 0
AK_BOOT_BTMODE = [("SINGLE", 0x3), ("DUAL", 0x2), ("DUALPROT", 0x1)]  # the DFP's BTMODE semantics
AK_BOOT_IMPL = 0x7
AK_BTMODE_TEXT = {3: "Single Boot", 2: "Dual Boot", 1: "Protected Dual Boot", 0: "Reserved"}

# dsPIC33AK memory as pymcuprog 3.19.4.61 models it in its own dspic33ak512mps506.py, the values this flow
# was written and tested against: 4-byte reads of flash, isolated page erase; the configuration words a memory of
# 0x2000 bytes from the start of the DFP's configuration area, written in quad-words (16 bytes) and
# erased by the bulk erase. The rest (Device ID, flash address / size, page and write size) comes from
# the DFP (device_info_ak).
AK_CONSTANTS = {
    "architecture": "dsPIC33A",
    "interface": "icsp",
    "flash_read_size_bytes": 4,
    "flash_isolated_erase": True,
    "config_words_size_bytes": 0x2000,
    "config_words_page_size_bytes": 16,
    "config_words_write_size_bytes": 16,
    "config_words_read_size_bytes": 4,
}
AK_WORD_BYTES = 4  # one dsPIC33AK instruction / configuration word in the HEX and in pymcuprog's memories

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
    # dsPIC33AK only (family "ak"; flash_words / fsign_* / cfg_begin are then unused: 0 / None)
    family: str = "ck"
    flash_begin_byte: int = 0  # single-partition program flash (ProgramSubspace "single"), byte address = HEX address
    flash_end_byte: int = 0    # its end (exclusive)
    cfg_begin_byte: int = 0    # configuration-word sectors of that map: first byte
    cfg_end_byte: int = 0      # ... end of the last one (exclusive)
    fboot_byte: int = 0        # FBOOT (DCRDef _addr), byte address; FBOOTBKUP its copy
    fbootbkup_byte: int = 0
    fboot_factory: int = 0     # their factory (erased) value, the only one a single-partition image may hold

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
    if FAMILY.get(name) == "ak":
        return _parse_pic_ak(text, name, pic, scripts)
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


def _parse_pic_ak(text, name, pic, scripts):
    """dsPIC33AK: the single-partition map -- its ProgramSubspace (program flash) and the configuration
    sectors that belong to it (those inside that subspace and those outside every subspace)."""
    prog = re.search(r"<edc:Programming [^>]*>", text)
    row = re.search(r'<edc:ProgrammingRowSize [^>]*edc:progop="pgm"[^>]*>', text)
    dev = re.search(r"<edc:DeviceIDSector [^>]*>", text)
    space = re.search(r"<edc:ProgramSpace>(.*?)</edc:ProgramSpace>", text, re.S)
    sub = re.search(r'(<edc:ProgramSubspace [^>]*edc:partitionmode="single"[^>]*>)(.*?)</edc:ProgramSubspace>',
                    text, re.S)
    outside = re.sub(r"<edc:ProgramSubspace .*?</edc:ProgramSubspace>", "", space.group(1), flags=re.S) if space else ""
    cfg = re.findall(r"<edc:ConfigFuseSector [^>]*>", (sub.group(2) if sub else "") + outside)
    if not (prog and row and dev and space and sub and cfg):
        raise LookupError(f"{name}: Programming / ProgrammingRowSize / DeviceIDSector / ProgramSpace / single-partition "
                          f"ProgramSubspace / ConfigFuseSector not found in {pic or 'the .PIC'}")
    boot = [_boot_word(text, n, name, pic) for n in AK_BOOT_WORDS]
    if boot[0][1] != boot[1][1]:
        raise LookupError(f"{name}: FBOOT / FBOOTBKUP factory values differ in {pic or 'the .PIC'}")
    num = lambda tag, a: int(re.search(r'edc:%s="(\d+)"' % a, tag).group(1))  #heredoc-ok
    return Part(name=name, pic=pic, scripts=scripts, family="ak",
                fboot_byte=boot[0][0], fbootbkup_byte=boot[1][0], fboot_factory=boot[0][1],
                device_id=_attr(dev.group(0), "value"),
                flash_words=0, fsign_pc=None, fsign_factory=None,
                erase_page_words=num(prog.group(0), "erasepagesize"),
                row_words=num(row.group(0), "nzsize"),
                flash_begin_byte=_attr(sub.group(1), "beginaddr"),
                flash_end_byte=_attr(sub.group(1), "endaddr"),
                cfg_begin_byte=min(_attr(t, "beginaddr") for t in cfg),
                cfg_end_byte=max(_attr(t, "endaddr") for t in cfg))


def _boot_word(text, word, name, pic):
    """(byte address, factory value) of the DCRDef FBOOT / FBOOTBKUP, after checking that its fields are
    the AK_BOOT_* layout (BTMODE bits 1:0 with the SINGLE / DUAL / DUALPROT values, PROG bit 2)."""
    m = re.search(r'(<edc:DCRDef [^>]*edc:cname="%s"[^>]*>)(.*?)</edc:DCRDef>' % word, text, re.S)
    if not m:
        raise LookupError(f"{name}: DCRDef {word} not found in {pic or 'the .PIC'}")
    tag, body = m.groups()
    fields = [(f, int(mask, 16)) for f, mask in
              re.findall(r'<edc:DCRFieldDef [^>]*?edc:cname="(\w+)"[^>]*?edc:mask="(0x[0-9A-Fa-f]+)"', body)]
    btmode = re.search(r'<edc:DCRFieldDef [^>]*?edc:cname="BTMODE".*?</edc:DCRFieldDef>', body, re.S)
    sem = [(c, int(v, 16)) for c, v in re.findall(
        r'<edc:DCRFieldSemantic [^>]*?edc:cname="(\w+)"[^>]*?edc:when="\(field &amp; 0x3\) == (0x[0-9A-Fa-f]+)"',
        btmode.group(0) if btmode else "")]
    if fields != AK_BOOT_FIELDS or "AdjustPoint" in body or sem != AK_BOOT_BTMODE \
            or _attr(tag, "impl") != AK_BOOT_IMPL:
        raise LookupError(f"{name}: {word} in {pic or 'the .PIC'} is not laid out as this tool reads it (fields "
                          f"{fields}, BTMODE values {sem}; expected {AK_BOOT_FIELDS}, {AK_BOOT_BTMODE}, impl "
                          f"0x{AK_BOOT_IMPL:X})")
    return _attr(tag, "_addr"), _attr(tag, "factorydefault")


def _validate_ak(part):
    """dsPIC33AK: program flash a whole number of erase pages and of rows, the configuration sectors below
    it and inside the config_words memory pymcuprog writes (AK_CONSTANTS), FBOOT / FBOOTBKUP inside that
    memory, and the values in VERIFIED."""
    page, row = part.erase_page_words * AK_WORD_BYTES, part.row_words * AK_WORD_BYTES
    size = part.flash_end_byte - part.flash_begin_byte
    cfg_top = part.cfg_begin_byte + AK_CONSTANTS["config_words_size_bytes"]
    checks = [
        (part.device_id not in (0, 0xFFFF), f"Device ID 0x{part.device_id:04X}"),
        (page > 0 and size > 0 and size % page == 0,
         f"program flash 0x{part.flash_begin_byte:X}-0x{part.flash_end_byte:X} is not a whole number of "
         f"{part.erase_page_words}-word erase pages"),
        (row > 0 and page % row == 0, f"erase page {part.erase_page_words} / row {part.row_words} words"),
        (0 < part.cfg_begin_byte < part.cfg_end_byte <= cfg_top and cfg_top <= part.flash_begin_byte,
         f"configuration sectors 0x{part.cfg_begin_byte:X}-0x{part.cfg_end_byte:X} not inside 0x{part.cfg_begin_byte:X}"
         f"-0x{cfg_top:X} below the program flash"),
        (all(a % AK_WORD_BYTES == 0 and part.cfg_begin_byte <= a and a + AK_WORD_BYTES <= cfg_top
             for a in (part.fboot_byte, part.fbootbkup_byte)),
         f"FBOOT 0x{part.fboot_byte:X} / FBOOTBKUP 0x{part.fbootbkup_byte:X} not words of 0x{part.cfg_begin_byte:X}"
         f"-0x{cfg_top:X}"),
    ]
    return _verdict(part, [why for ok, why in checks if not ok])


def _verdict(part, bad):
    want = VERIFIED.get(part.name)
    if want is None:
        bad.append("no checked values (parts.VERIFIED)")
    else:
        bad += [f"{k} 0x{getattr(part, k):X}, checked value 0x{v:X} (parts.VERIFIED)"
                for k, v in want.items() if getattr(part, k) != v]
    if bad:
        raise LookupError(f"{part.name} ({part.pic}): " + "; ".join(bad))
    return part


def validate(part):
    """Refuse (LookupError) a part whose DFP values do not fit what the tool assumes: program memory a
    whole number of erase pages and of rows, the configuration-word area inside program memory, FSIGN
    inside it and on a double-word boundary (so the FSIGN double-word is written once, after the erase,
    as the ECC needs), and pymcuprog's write size = one double-word."""
    if part.family == "ak":
        return _validate_ak(part)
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


def device_info_ak(part, chiperase_effect):
    """What pymcuprog's own dsPIC33AK device info must hold (DEPENDS_AK): the DFP values + AK_CONSTANTS."""
    info = {"device_id": part.device_id,
            "flash_address_byte": part.flash_begin_byte,
            "flash_size_bytes": part.flash_end_byte - part.flash_begin_byte,
            "flash_page_size_bytes": part.erase_page_words * AK_WORD_BYTES,
            "flash_write_size_bytes": part.row_words * AK_WORD_BYTES,
            "flash_chiperase_effect": chiperase_effect.ALWAYS_ERASED,
            "config_words_address_byte": part.cfg_begin_byte,
            "config_words_chiperase_effect": chiperase_effect.ALWAYS_ERASED}
    info.update(AK_CONSTANTS)
    return info


# The device-info fields the dsPIC33AK flow depends on (erase / write / verify / read of the flash and of
# the configuration words; the bulk erase must clear both, since a word cannot be rewritten without one).
DEPENDS_AK = ("device_id", "flash_address_byte", "flash_size_bytes", "flash_page_size_bytes",
              "flash_write_size_bytes", "flash_chiperase_effect", "config_words_address_byte",
              "config_words_chiperase_effect", *AK_CONSTANTS)


def _install_ak(part):
    """dsPIC33AK: pymcuprog's own device module, checked (DEPENDS_AK); none is ever built."""
    import importlib
    import importlib.util
    import sys
    from pymcuprog.deviceinfo.eraseflags import ChiperaseEffect
    modname = "pymcuprog.deviceinfo.devices." + part.name
    mod = sys.modules.get(modname)
    if mod is None and importlib.util.find_spec(modname) is None:
        raise LookupError(f"pymcuprog has no device info for {part.name} ({modname}): refused (for this part the "
                          f"tool uses pymcuprog's own device info, never one built from the DFP)")
    info = (mod or importlib.import_module(modname)).DEVICE_INFO
    mine = device_info_ak(part, ChiperaseEffect)
    diff = [f"{k}={info.get(k)!r} (expected: {mine[k]!r})" for k in DEPENDS_AK if info.get(k) != mine[k]]
    if diff:
        raise LookupError(f"pymcuprog's own device info for {part.name} differs from {part.dfp} / AK_CONSTANTS: "
                          f"{', '.join(diff)}: refused")
    return f"pymcuprog's own {modname} (checked against {part.dfp})"


def install_device_info(part):
    """Make `import pymcuprog.deviceinfo.devices.<part>` work and say where its device info came from.

    A device module pymcuprog itself has (a future pymcuprog that supports the part) is used as it is,
    never replaced -- but only after every field this tool depends on (DEPENDS: Device ID, size,
    address, page / write / read size, erase behaviour, architecture, interface) is checked against
    the values built from the DFP (LookupError if any differs). Otherwise one is built from the DFP
    values. site-packages is not written to: a built module only lives in sys.modules.
    (dsPIC33AK: see _install_ak -- pymcuprog's own module only.)"""
    if part.family == "ak":
        return _install_ak(part)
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
