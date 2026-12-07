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
    dev = re.search(r"<edc:DeviceIDSector [^>]*>", text)
    worm = re.search(r"<edc:WORMHoleSector [^>]*>", text)
    fsign = re.search(r'<edc:DCRDef [^>]*edc:cname="FSIGN"[^>]*>', text)
    if not (dev and worm and fsign):
        raise LookupError(f"{name}: DeviceIDSector / WORMHoleSector / FSIGN not found in {pic or 'the .PIC'}")
    return Part(name=name, pic=pic, scripts=scripts,
                device_id=_attr(dev.group(0), "value") >> 16,
                flash_words=_attr(worm.group(0), "endaddr"),
                fsign_pc=_attr(fsign.group(0), "_addr"),
                fsign_factory=_attr(fsign.group(0), "factorydefault"))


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
        return parse_pic(fh.read(), name, best[1], best[2])


def device_info(part, chiperase_effect):
    """pymcuprog DEVICE_INFO for `part` (chiperase_effect = pymcuprog's ChiperaseEffect enum)."""
    info = {"name": part.name, "device_id": part.device_id, "flash_size_words": part.flash_words,
            "flash_chiperase_effect": chiperase_effect.ALWAYS_ERASED,
            "icd_chiperase_effect": chiperase_effect.NOT_ERASED}
    info.update(CK_CONSTANTS)
    return info


def install_device_info(part):
    """Make `import pymcuprog.deviceinfo.devices.<part>` work. A device module pymcuprog ships itself
    is left as it is (returns False); otherwise one is built from the DFP values (returns True).
    site-packages is not written to: the module only lives in sys.modules of this process."""
    import importlib.util
    import sys
    import types
    from pymcuprog.deviceinfo.eraseflags import ChiperaseEffect
    modname = "pymcuprog.deviceinfo.devices." + part.name
    if modname in sys.modules or importlib.util.find_spec(modname) is not None:
        return False
    mod = types.ModuleType(modname, f"pymcuprog device info for {part.name}, built by nedbg from {part.pic}")
    mod.DEVICE_INFO = device_info(part, ChiperaseEffect)
    sys.modules[modname] = mod
    return True
