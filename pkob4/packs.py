"""Find the installed Microchip packs and read what we need from them at run time.

Nothing Microchip-authored is shipped with this tool: the GEN4 scripts come from the installed
PKOB4 tool pack (firmware/scripts.xml) and the memory map / Device ID from the installed
dsPIC33AK DFPs (edc/*.PIC). Both are cached under %LOCALAPPDATA%/pkob4tool keyed by pack version.
"""
import glob
import json
import os
import re

USER_PACKS = os.path.join(os.path.expanduser("~"), ".mchp_packs", "Microchip")
MPLAB_PACKS = r"C:\Program Files\Microchip\MPLABX\v*\packs\Microchip"
CACHE = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "pkob4tool")
FAMILY = "dsPIC33AK"          # processor prefix whose scripts we extract
REF_PROCESSOR = "dsPIC33AK512MPS512"
DEVICES_SCHEMA = 2            # 1 = Code+Reset sectors only (no VectorSector); see load_devices()
NEEDED = ("SetSpeedFromDevice", "EnterTMOD_LV", "ExitTMOD", "GetDeviceID", "ReadProgmem",
          "EraseChip", "EraseProgmemRange", "WriteProgmem", "WriteProgmemWords")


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


def load_scripts():
    """{function: bytes} for the dsPIC33AK family (verified identical across all AK processors)."""
    src = scripts_xml()
    if not src:
        raise FileNotFoundError("PKOB4 tool pack scripts.xml not found (install MPLAB X / PKOB4_TP)")
    os.makedirs(CACHE, exist_ok=True)
    cache = os.path.join(CACHE, "scripts_PKOB4_TP_%s.json" % ".".join(map(str, _ver(src))))
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            d = json.load(fh)
    else:
        d = _extract(src)
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1)
    ref = d["by_processor"].get(REF_PROCESSOR)
    if not ref:
        raise LookupError(f"{REF_PROCESSOR} scripts missing in {src}")
    missing = [f for f in NEEDED if f not in ref]
    if missing:
        raise LookupError(f"scripts missing in {src}: {missing}")
    return {k: bytes.fromhex(v) for k, v in ref.items()}, d["identical"], src


def _extract(src):
    """Stream the ~330 MB XML once; keep scripts of every dsPIC33AK processor (~12 s)."""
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
                if p.startswith(FAMILY) and cur.get("function") in NEEDED:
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
    ref = by.get(REF_PROCESSOR, {})
    identical = sorted(p for p, f in by.items() if f == ref)
    return {"source": src, "by_processor": by, "identical": identical}


def load_devices():
    """{devid: {name, code: [(lo, hi)], config: [(lo, hi)]}} from the newest dsPIC33AK DFPs.

    `code` is all of program memory: CodeSector + ResetSector + VectorSector. The vector sector
    (0x800004-0x801000, the interrupt vector table) sits between the 4-byte reset sector and the code
    sector and holds real image data; leaving it out would make every genuine HEX look out of range.
    """
    os.makedirs(CACHE, exist_ok=True)
    dfps = {}
    for root in (USER_PACKS, *glob.glob(MPLAB_PACKS)):
        for d in glob.glob(os.path.join(root, FAMILY + "*_DFP", "*")):
            fam = os.path.basename(os.path.dirname(d))
            if fam not in dfps or _ver(d + os.sep) > _ver(dfps[fam] + os.sep):
                dfps[fam] = d
    key = "_".join(f"{f}-{os.path.basename(p)}" for f, p in sorted(dfps.items()))
    # The schema version is part of the name so a cache written by an older layout (no VectorSector) is
    # never read back: bump it whenever what is extracted below changes.
    cache = os.path.join(CACHE, f"devices_v{DEVICES_SCHEMA}_{key}.json")
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            return {int(k): v for k, v in json.load(fh).items()}
    out = {}
    attr = r'edc:beginaddr="(0x[0-9A-Fa-f]+)" edc:endaddr="(0x[0-9A-Fa-f]+)"'
    for d in dfps.values():
        for pic in glob.glob(os.path.join(d, "edc", "*.PIC")):
            with open(pic, encoding="utf-8", errors="replace") as fh:
                t = fh.read()
            m = re.search(r'<edc:DeviceIDSector [^>]*edc:value="(0x[0-9A-Fa-f]+)"', t)
            if not m:
                continue
            name = re.search(r'edc:name="([^"]+)"', t)
            rng = lambda tagname: sorted({(int(a, 16), int(b, 16)) for a, b in
                                          re.findall(r"<edc:%s [^>]*?%s" % (tagname, attr), t)})
            out[int(m.group(1), 16) & 0xFFFF] = {
                "name": name.group(1) if name else os.path.splitext(os.path.basename(pic))[0],
                "code": rng("CodeSector") + rng("ResetSector") + rng("VectorSector"),
                "config": rng("ConfigFuseSector"),
                "dfp": d,
            }
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump({str(k): v for k, v in out.items()}, fh, indent=1)
    return out
