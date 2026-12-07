"""Find the installed Microchip packs and read what we need from them at run time.

Nothing Microchip-authored is shipped with this tool: the GEN4 scripts come from the installed
PKOB4 tool pack (firmware/scripts.xml) and the memory map / Device ID from the installed
DFPs (edc/*.PIC). Both are cached under %LOCALAPPDATA%/pkob4tool keyed by pack version.

Two families are supported, and the family must be known BEFORE the target is touched: even
EnterTMOD_LV and GetDeviceID are family scripts. See Family and family_for().
"""
import glob
import json
import os
import re
from dataclasses import dataclass

USER_PACKS = os.path.join(os.path.expanduser("~"), ".mchp_packs", "Microchip")
MPLAB_PACKS = r"C:\Program Files\Microchip\MPLABX\v*\packs\Microchip"
CACHE = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "pkob4tool")
DEVICES_SCHEMA = 2            # 1 = Code+Reset sectors only (no VectorSector); see load_devices()
CK_DEVICES_SCHEMA = 1         # dsPIC33CK entries: + "fboot" (partition mode field, see _fboot)


@dataclass(frozen=True)
class Family:
    prefix: str               # processor-name prefix in scripts.xml, and DFP folder prefix
    ref: str                  # processor whose scripts are used; others must have identical scripts
    needed: tuple             # scripts the tool sends
    config_tag: str           # .PIC element that declares the configuration words
    devid_shift: int          # Device ID = (GetDeviceID word >> shift) & 0xFFFF

    def devid_from_raw(self, raw):
        return (raw >> self.devid_shift) & 0xFFFF


# dsPIC33AK: 32-bit flash words, byte addresses (= hex addresses), config in ConfigFuseSector.
AK = Family("dsPIC33AK", "dsPIC33AK512MPS512",
            ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
             "EraseChip", "EraseProgmemRange", "WriteProgmem", "WriteProgmemWords"),
            "ConfigFuseSector", 0)
# dsPIC33CK: 24-bit instructions, PC addresses (hex address / 2), config words at the top of the last
# flash page (WORMHoleSector "cfgmem") plus FBOOT ("bootcfg"). The Device ID is the upper half of the
# GetDeviceID word (the DFP's DeviceIDSector mask is 0xFFFF0000; the low half is the revision).
# The scripts of 84 dsPIC33CK MP/MPS parts are identical to CK1024MP710's (scripts.xml of PKOB4_TP
# 2.x, 2026-12-06); the CK MC parts differ (EnterTMOD_LV, EraseChip) and are refused.
CK = Family("dsPIC33CK", "dsPIC33CK1024MP710",
            ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
             "EraseChip", "EraseProgmemRange", "WriteProgmem"),
            "WORMHoleSector", 16)
FAMILIES = (AK, CK)

# Kept for the callers written before there were two families (dbg.py is dsPIC33AK only).
FAMILY = AK.prefix
REF_PROCESSOR = AK.ref
NEEDED = AK.needed


def family_for(device):
    """The family to talk to, from the optional --device name (e.g. "dsPIC33CK1024MP710"), or None
    when no --device was given. Called before any script is sent: a wrong family's EnterTMOD_LV is
    sent to the wrong chip.

    The name is matched without case and with or without "dsPIC" ("33AK512MPS512" is accepted, as the
    --device guard accepts it). It must be one of the parts the installed PKOB4 tool pack gives the
    family's reference scripts to (load_scripts' `identical` list), so a mistyped or unsupported name --
    including the dsPIC33CK MC parts, whose EnterTMOD_LV / EraseChip differ from CK.ref's -- raises
    ValueError and nothing is sent. Only when the tool pack cannot be read is the prefix alone used
    (the operation then fails on the missing pack anyway).

    What this can NOT do: prove that the chip on the board is of that family. The only way to ask the
    chip is EnterTMOD_LV + GetDeviceID, and those are already the family's scripts. So a dsPIC33CK name
    on a dsPIC33AK board (or the reverse) sends the other family's ICSP entry; the Device ID check
    after it then refuses the operation (the CK scripts on a dsPIC33AK512MPS512 board, 2026-12-07: DevID
    0x0000, refused as a device mismatch, board released), but that is one observation, not a guarantee.
    """
    if not device:
        return None
    name = device.strip().upper()
    if name.startswith("DSPIC"):
        name = name[len("DSPIC"):]
    for fam in FAMILIES:
        if name.startswith(fam.prefix.upper()[len("DSPIC"):]):
            break
    else:
        raise ValueError(f"--device {device}: not a dsPIC33AK or dsPIC33CK part")
    if fam is CK and re.match(r"33CK\d+MC", name):
        raise ValueError(f"--device {device}: dsPIC33CK MC parts are not supported (their PKOB4 scripts "
                         f"differ from {CK.ref}'s; only the CK MP/MPS/MPT parts are)")
    try:
        _, identical, _ = load_scripts(fam)
    except (OSError, LookupError, ValueError):  # no / unreadable tool pack: reported by the operation itself
        return fam
    if "DSPIC" + name not in {p.upper() for p in identical}:
        raise ValueError(f"--device {device}: not a {fam.prefix} part this tool supports (not among the "
                         f"{len(identical)} parts with {fam.ref}'s scripts in the installed PKOB4 tool pack)")
    return fam


def _ver(path):
    m = re.search(r"[\\/](\d+(?:\.\d+)+)[\\/]", path)
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def _newest(pattern_parts):
    hits = []
    for root in (USER_PACKS, *glob.glob(MPLAB_PACKS)):
        hits += glob.glob(os.path.join(root, *pattern_parts))
    return max(hits, key=_ver) if hits else None


def scripts_xml():
    return _newest(["PKOB4_TP", "*", "firmware", "scripts.xml"])


def load_scripts(family=AK):
    """{function: bytes} of family.ref, the processors whose scripts are identical, and the source."""
    src = scripts_xml()
    if not src:
        raise FileNotFoundError("PKOB4 tool pack scripts.xml not found (install MPLAB X / PKOB4_TP)")
    os.makedirs(CACHE, exist_ok=True)
    ver = ".".join(map(str, _ver(src)))
    # The dsPIC33AK cache keeps the name it had before CK existed, so no PC re-parses the XML for AK.
    name = f"scripts_PKOB4_TP_{ver}.json" if family is AK else f"scripts_{family.prefix}_PKOB4_TP_{ver}.json"
    cache = os.path.join(CACHE, name)
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            d = json.load(fh)
    else:
        d = _extract(src, family)
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
    ref = d["by_processor"].get(family.ref)
    if not ref:
        raise LookupError(f"{family.ref} scripts missing in {src}")
    missing = [f for f in family.needed if f not in ref]
    if missing:
        raise LookupError(f"scripts missing in {src}: {missing}")
    return {k: bytes.fromhex(v) for k, v in ref.items()}, d["identical"], src


def _extract(src, family=AK):
    """Stream the ~330 MB XML once; keep the scripts of every processor of `family` (~12-18 s)."""
    tag = re.compile(r"<(\w+)>([^<]*)</\1>")
    by = {}
    cur = None
    with open(src, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s == "<script>":
                cur = {"b": []}
            elif s == "</script>":
                p = cur.get("processor", "") if cur else ""
                if p.startswith(family.prefix) and cur.get("function") in family.needed:
                    by.setdefault(p, {})[cur["function"]] = "".join(x[2:].zfill(2) for x in cur["b"]).upper()
                cur = None
            elif cur is not None:
                m = tag.match(s)
                if m:
                    k, v = m.groups()
                    if k == "byte":
                        cur["b"].append(v)
                    else:
                        cur[k] = v
    ref = by.get(family.ref, {})
    identical = sorted(p for p, f in by.items() if f == ref)
    return {"source": src, "by_processor": by, "identical": identical}


def _devid(tag_text):
    """Device ID of a DeviceIDSector element: value & mask, shifted down to bit 0 (dsPIC33CK declares
    mask 0xFFFF0000 and value 0xA0650000); without a mask (dsPIC33AK) the low 16 bits."""
    v = int(re.search(r'edc:value="(0x[0-9A-Fa-f]+)"', tag_text).group(1), 16)
    m = re.search(r'edc:mask="(0x[0-9A-Fa-f]+)"', tag_text)
    if not m:
        return v & 0xFFFF
    mask = int(m.group(1), 16)
    shift = (mask & -mask).bit_length() - 1
    return ((v & mask) >> shift) & 0xFFFF


def _fboot(pic_text):
    """dsPIC33CK partition mode from the .PIC: {"pc", "mask", "single"} of the FBOOT register's BTMODE
    field (CK1024MP710: PC 0x801800, mask 0x3, SINGLE when (field & 0x3) == 0x3; DUAL / DUALPROT /
    DUALPRIV otherwise), "absent" for a part without FBOOT (single partition only, e.g. CK64MP105),
    or None when the .PIC has an FBOOT this parser does not understand (then nothing is flashed)."""
    m = re.search(r'<edc:DCRDef [^>]*edc:cname="FBOOT"[^>]*>(.*?)</edc:DCRDef>', pic_text, re.S)
    if not m:
        return "absent"
    head = re.search(r'edc:_addr="(0x[0-9A-Fa-f]+)"', m.group(0)[:m.start(1) - m.start(0)])
    mode = re.search(r"<edc:DCRMode [^>]*>(.*?)</edc:DCRMode>", m.group(1), re.S)
    if not head or not mode:
        return None
    first = re.search(r"<edc:(\w+) ([^>]*)>", mode.group(1))  # BTMODE must be the first field (bit 0)
    if not first or first.group(1) != "DCRFieldDef" or 'edc:cname="BTMODE"' not in first.group(2):
        return None
    mask = int(re.search(r'edc:mask="(0x[0-9A-Fa-f]+)"', first.group(2)).group(1), 16)
    single = re.search(r'edc:cname="SINGLE"[^>]*edc:when="\(field &amp; (0x[0-9A-Fa-f]+)\) == (0x[0-9A-Fa-f]+)"',
                       mode.group(1))
    if not single or int(single.group(1), 16) != mask:
        return None
    return {"pc": int(head.group(1), 16), "mask": mask, "single": int(single.group(2), 16)}


def load_devices(family=AK):
    """{devid: {name, code: [(lo, hi)], config: [(lo, hi)]}} from the newest DFPs of `family`.

    `code` is all of program memory: CodeSector + ResetSector + VectorSector. The vector sector
    (0x800004-0x801000, the interrupt vector table) sits between the 4-byte reset sector and the code
    sector and holds real image data; leaving it out would make every genuine HEX look out of range.
    Addresses are as the .PIC declares them: bytes for dsPIC33AK, PC units for dsPIC33CK. A dsPIC33CK
    .PIC declares both the single- and the dual-partition layout; both are kept.
    """
    os.makedirs(CACHE, exist_ok=True)
    dfps = {}
    for root in (USER_PACKS, *glob.glob(MPLAB_PACKS)):
        for d in glob.glob(os.path.join(root, family.prefix + "*_DFP", "*")):
            fam = os.path.basename(os.path.dirname(d))
            if fam not in dfps or _ver(d + os.sep) > _ver(dfps[fam] + os.sep):
                dfps[fam] = d
    key = "_".join(f"{f}-{os.path.basename(p)}" for f, p in sorted(dfps.items())) or family.prefix
    # The schema version is part of the name so a cache written by an older layout (no VectorSector) is
    # never read back: bump it whenever what is extracted below changes.
    # dsPIC33CK entries also carry "fboot" (see _fboot), so their cache has its own schema suffix and the
    # dsPIC33AK cache keeps its name.
    ck = "" if family is AK else f"ck{CK_DEVICES_SCHEMA}"
    cache = os.path.join(CACHE, f"devices_v{DEVICES_SCHEMA}{ck}_{key}.json")
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            return {int(k): v for k, v in json.load(fh).items()}
    out = {}
    attr = r'edc:beginaddr="(0x[0-9A-Fa-f]+)" edc:endaddr="(0x[0-9A-Fa-f]+)"'
    for d in dfps.values():
        for pic in glob.glob(os.path.join(d, "edc", "*.PIC")):
            with open(pic, encoding="utf-8", errors="replace") as fh:
                t = fh.read()
            m = re.search(r'<edc:DeviceIDSector [^>]*edc:value="0x[0-9A-Fa-f]+"[^>]*>', t)
            if not m:
                continue
            name = re.search(r'edc:name="([^"]+)"', t)
            rng = lambda tagname: sorted({(int(a, 16), int(b, 16)) for a, b in
                                          re.findall(r"<edc:%s [^>]*?%s" % (tagname, attr), t)})
            out[_devid(m.group(0))] = {
                "name": name.group(1) if name else os.path.splitext(os.path.basename(pic))[0],
                "code": rng("CodeSector") + rng("ResetSector") + rng("VectorSector"),
                "config": rng(family.config_tag),
                "dfp": d,
            }
            if family is CK:
                out[_devid(m.group(0))]["fboot"] = _fboot(t)
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump({str(k): v for k, v in out.items()}, fh, indent=1)
    return out
