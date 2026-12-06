"""Java-free debugger for dsPIC33AK through a PKOB4 (prototype): attach / halt / run / until / step / pc / peek / poke /
regs / detach.

Replays the GEN4 sequence MPLAB `mdb` v6.35 sends for a debug session. It was captured with JDWP on a
dsPIC33AK512MPS512 Curiosity board on 2026-12-06, and every reply layout below was read back on the same board:

  attach  ICSP (resets the target) -> the debug executive (DE) must be in the test zone at 0x7F0000; if it is
          not, the zone page is saved to a file, then erased and written as MDB does -> ExitTMOD -> EnterDebugMode
          -> GetVersionDE -> WritePeripheralFreeze. The target is then HALTED at its reset vector.
  run     debug-module set-up writes (0x2E10 / 0x2E24 / 0x2E6C, MDB's constants: no breakpoints) ->
          WritePeripheralFreeze -> GetPC -> Run
  until   the same with up to 5 hardware breakpoints in the 0x2E24 block, then poll until halted. The block
          layout is what the MPLAB X IDE v6.35 GUI wrote (JDWP capture, 2026-12-06 14:18, ak-curio-164), see
          run_set_up(). MDB's `break` wrote 0x2E10 = 0x2402 instead of 0x24C2 and never halted -- the PKOB4 then
          hung on Halt, under MDB and here alike; the IDE's values halt on the breakpoint.
  step    SingleStep (one instruction) -> GetPC, as the IDE does
  halt    Halt -> GetHaltStatus
  detach  run (if halted) and end. The image keeps running under the DE. A reset does NOT restart it: with
          FICD.BKBUG=0, which debugging needs (attach refuses BKBUG=1), the CPU then waits at its reset vector
          for a debugger. To run standalone again, program the image normally (BKBUG=1).

The debug session lives in the target, not in this process: after one `attach`, later calls (new processes,
new USB claims) can halt / run / peek without ICSP. DE replies carry a value length at byte 20 and the value
at byte 24. GetHaltStatus answers 0xAAAAAAAA (halted) or 0x55555555 (running).

Nothing Microchip-authored is shipped: the scripts come from the installed PKOB4_TP scripts.xml, the DE from
its firmware/ directory (the only RIDE_*.hex that starts at the test zone), and the peripheral-freeze list
is built from the device's .PIC <edc:FreezeBit> entries (byte-identical to what MDB sends).

Out of scope (SPEC_debugger_ak): software breakpoints, data breakpoints, source-line step / step over, symbols,
dsPIC33CK, PIC32CK.
"""
import glob
import json
import os
import re
import struct
import time

from intelhex import IntelHex

from . import ops, packs
from .gen4 import Gen4Error, ReleaseError

SCRIPTS = ("EnterDebugMode", "GetVersionDE", "GetPC", "Run", "Halt", "GetHaltStatus",
           "ReadRAM", "WriteRAM", "WritePeripheralFreeze", "EraseTestmemRange", "SingleStep")
SCHEMA = 2                    # bump when what _extract() keeps changes (it is part of the cache name)
TEST_ZONE = 0x7F0000
HALTED, RUNNING = 0xAAAAAAAA, 0x55555555
REGS_ADDR, REGS_LEN = 0x7BFE20, 0xE8   # the DE's register cache, read by MDB after every halt
HW_BREAKS = 5                 # <edc:Breakpoints edc:hwbpcount="5"> in the .PIC
BP_OFF, BP_ON = 0x30, 0x04    # per-breakpoint control byte (IDE: 0x04 = user breakpoint; 0x00 = its temporary one)
REGS = {0x40: "SR", 0xE0: "FCR"}   # DE register-cache words after W0-W15, matched against MDB on 2026-12-06


def run_set_up(breaks=()):
    """The debug-module writes before every Run: ((addr, bytes), ...). With no breakpoints this is byte-identical
    to MDB v6.35. 0x2E24 block (52 B): byte 0 = mask of the armed breakpoints, bytes 8+i = control of breakpoint
    i (BP_OFF / BP_ON), u32 at 16+4*i = its address, bytes 36-37 = 0x0C 0x0C. 0x2E10 is rewritten to 0x24C2 every
    time; bit 14 (0x4000) reads back set after any halt (breakpoint or Halt) and this write clears it."""
    if len(breaks) > HW_BREAKS:
        raise ValueError(f"at most {HW_BREAKS} hardware breakpoints")
    blk = bytearray(8) + bytes([BP_OFF] * HW_BREAKS) + bytearray(23) + b"\x0c\x0c" + bytearray(14)
    for i, addr in enumerate(breaks):
        blk[0] |= 1 << i
        blk[8 + i] = BP_ON
        struct.pack_into("<I", blk, 16 + 4 * i, addr)
    return ((0x2E10, struct.pack("<I", 0x24C2)),
            (0x2E24, bytes(blk)),
            (0x2E6C, (bytes.fromhex("03300000") + bytes(24)) * 5))


PRE_RUN = run_set_up()
POLL_S = 1.0


class NotAttached(Gen4Error):
    """A DE command was refused: the target is not in debug mode (run `dbg attach` first)."""


class UnexpectedHalt(Gen4Error):
    """`until` saw the target halted at a PC that is none of its breakpoints."""


# -- installed-pack data ------------------------------------------------------------------------
def load_scripts():
    """({function: bytes} of the reference processor, [processors whose debug scripts are identical])."""
    src = packs.scripts_xml()
    if not src:
        raise FileNotFoundError("PKOB4 tool pack scripts.xml not found (install MPLAB X / PKOB4_TP)")
    os.makedirs(packs.CACHE, exist_ok=True)
    cache = os.path.join(packs.CACHE, "debug_scripts_v%d_PKOB4_TP_%s.json" % (SCHEMA, ".".join(map(str, packs._ver(src)))))
    if os.path.exists(cache):
        with open(cache, encoding="utf-8") as fh:
            by = json.load(fh)
    else:
        by = _extract(src)
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(by, fh, indent=1)
    ref = by.get(packs.REF_PROCESSOR, {})
    missing = [f for f in SCRIPTS if f not in ref]
    if missing:
        raise LookupError(f"debug scripts missing in {src}: {missing}")
    return {k: bytes.fromhex(v) for k, v in ref.items()}, sorted(p for p, f in by.items() if f == ref)


def _extract(src):
    """Stream scripts.xml once (~12 s) and keep SCRIPTS of every dsPIC33AK processor."""
    tag = re.compile(r"<(\w+)>([^<]*)</\1>")
    by, cur = {}, None
    with open(src, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            s = line.strip()
            if s == "<script>":
                cur = {"b": []}
            elif s == "</script>":
                p = cur.get("processor", "") if cur else ""
                if p.startswith(packs.FAMILY) and cur.get("function") in SCRIPTS:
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
    return by


def find_de():
    """(path, image) of the debug executive: the one RIDE_*.hex in the PKOB4_TP firmware/ directory whose data
    starts at the test zone, padded with 0xFF to a whole quad-word (MDB writes 0x540 bytes for a 0x53C file)."""
    src = packs.scripts_xml()
    if not src:
        raise FileNotFoundError("PKOB4 tool pack scripts.xml not found (install MPLAB X / PKOB4_TP)")
    hits = []
    for f in sorted(glob.glob(os.path.join(os.path.dirname(src), "RIDE_*.hex"))):
        with open(f, encoding="ascii", errors="replace") as fh:
            head = fh.read(64).upper()
        if head.startswith(":02000004007F"):
            h = IntelHex(f)
            if h.minaddr() == TEST_ZONE:
                hits.append((f, h))
    if len(hits) != 1:
        raise FileNotFoundError(f"expected one debug executive at 0x{TEST_ZONE:06X} in {os.path.dirname(src)}, "
                                f"found {len(hits)}: {[os.path.basename(f) for f, _ in hits]}")
    f, h = hits[0]
    end = (h.maxaddr() + ops.QW) & ~(ops.QW - 1)
    return f, bytes(h.tobinarray(start=TEST_ZONE, end=end - 1))


def _pic_text(device):
    pic = [p for p in glob.glob(os.path.join(device["dfp"], "edc", "*.PIC"))
           if os.path.splitext(os.path.basename(p))[0].lower() == device["name"].lower()]
    if not pic:
        raise FileNotFoundError(f"{device['name']}.PIC not found in {device['dfp']}")
    with open(pic[0], encoding="utf-8", errors="replace") as fh:
        return pic[0], fh.read()


def ficd_bkbug(device):
    """(address of FICD, bit number of BKBUG) from the .PIC: the first FICD (partition 1; 0x7F3010 bit 7 on
    dsPIC33AK512). BKBUG=0 enables the debugger; MDB programs a debug session's image that way."""
    path, t = _pic_text(device)
    m = re.search(r'<edc:DCRDef\b[^>]*edc:cname="FICD"[^>]*>(.*?)</edc:DCRDef>', t, re.S)
    if not m:
        raise LookupError(f"{path}: no FICD")
    addr = int(re.search(r'edc:_addr="(0x[0-9A-Fa-f]+)"', m.group(0)).group(1), 16)
    pos = 0
    for f in re.finditer(r"<edc:(DCRFieldDef|AdjustPoint)\b([^>]*)>", m.group(1)):
        a = f.group(2)
        if f.group(1) == "AdjustPoint":
            pos += int(re.search(r'edc:offset="(\d+)"', a).group(1))
            continue
        if re.search(r'edc:cname="BKBUG"', a):
            return addr, pos
        pos += int(re.search(r'edc:nzwidth="(0x[0-9A-Fa-f]+|\d+)"', a).group(1), 0)
    raise LookupError(f"{path}: FICD has no BKBUG field")


def freeze_list(device):
    """The WritePeripheralFreeze payload: <u32 n> + n x <u32 addr, u32 and-mask, u32 or-value>, one entry per
    SFR with an <edc:FreezeBit> (document order), then the global <edc:Freeze> register (MDB puts it last)."""
    path, t = _pic_text(device)
    ent = []
    for m in re.finditer(r"<edc:SFRDef\b([^>]*)>(.*?)</edc:SFRDef>", t, re.S):
        fb = re.search(r'<edc:FreezeBit\b[^>]*edc:freezeval="(\d)"[^>]*edc:pos="(\d+)"', m.group(2))
        if fb:
            ent.append((int(re.search(r'edc:_addr="(0x[0-9A-Fa-f]+)"', m.group(1)).group(1), 16),
                        int(fb.group(1)), int(fb.group(2))))
    g = re.search(r'<edc:Freeze edc:addr="(0x[0-9A-Fa-f]+)">\s*<edc:FreezeBit edc:freezeval="(\d)" edc:pos="(\d+)"', t)
    if not g or not ent:
        raise LookupError(f"{path}: no peripheral-freeze description")
    ent.append((int(g.group(1), 16), int(g.group(2)), int(g.group(3))))
    return struct.pack("<I", len(ent)) + b"".join(
        struct.pack("<III", a, ~(1 << p) & 0xFFFFFFFF, v << p) for a, v, p in ent)


def _session_file(serial):
    return os.path.join(packs.CACHE, f"dbg_session_{serial}.json")


def _save_session(serial, info):
    """What attach learnt over ICSP (the device, hence its freeze list), for later calls that have no ICSP."""
    os.makedirs(packs.CACHE, exist_ok=True)
    with open(_session_file(serial), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=1)


def _load_session(serial):
    try:
        with open(_session_file(serial), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise NotAttached(f"no debug session recorded for {serial} -- run `dbg attach` first") from None


# -- session --------------------------------------------------------------------------------------
class Debugger:
    """DE commands on an open Pkob4. attach() needs ICSP; every other call only needs a target that is
    already in debug mode (from an earlier attach, possibly by another process)."""

    def __init__(self, pk, log=print):
        self.pk, self.log = pk, log
        self.scr, self.identical = load_scripts()

    # low level
    def _cmd(self, name, attached=True):
        try:
            return self.pk.script(name, self.scr[name])
        except Gen4Error as e:
            if attached and "script error" in str(e):
                raise NotAttached(f"{name} refused ({e}): the target is not in debug mode -- run `dbg attach`") from e
            raise

    def _value(self, name, attached=True):
        rx = self._cmd(name, attached)
        if struct.unpack_from("<I", rx, 20)[0] != 4:
            raise Gen4Error(f"{name}: no value in the reply")
        return struct.unpack_from("<I", rx, 24)[0]

    def state(self):
        v = self._value("GetHaltStatus")
        if v not in (HALTED, RUNNING):
            raise Gen4Error(f"GetHaltStatus: unexpected 0x{v:08X}")
        return "halted" if v == HALTED else "running"

    def _wait(self, want):
        t = time.monotonic() + POLL_S
        while self.state() != want:
            if time.monotonic() > t:
                raise Gen4Error(f"target did not become {want} within {POLL_S:.1f} s")
            time.sleep(0.02)

    def _halted(self, what):
        if self.state() != "halted":
            raise Gen4Error(f"{what}: the target is running -- halt it first")

    # attach / detach
    def ready(self, t):
        """Everything a debug session needs that can be checked without touching the chip, for the identified
        Target `t`: the debug scripts (loaded in __init__) apply to it, its DFP gives the peripheral-freeze list
        and FICD.BKBUG, and the DE file exists. Returns (freeze list, (FICD address, BKBUG bit), (DE path, DE
        bytes)); raises Gen4Error / LookupError / FileNotFoundError otherwise. `flash --debug` calls it before
        any erase or write, attach before it writes the DE."""
        if t.name.lower() not in {p.lower() for p in self.identical}:
            raise Gen4Error(f"{t.name}: its debug scripts differ from {packs.REF_PROCESSOR} -- not supported yet")
        if not t.device:
            raise Gen4Error(f"{t.name} is not in the installed DFPs -- the freeze list is unknown")
        return freeze_list(t.device), ficd_bkbug(t.device), find_de()

    def attach(self, backup_dir="."):
        """ICSP (resets the target), make sure the DE is in the test zone, enter debug mode. Leaves the target
        halted at its reset vector and returns the DE version. On any failure after ICSP entry the target is
        released (ExitTMOD, then an MCLR pulse); if that fails too a ReleaseError (exit 6) quotes both."""
        path, de = find_de()
        t = ops.Target(self.pk, release=False)
        with t:
            try:
                freeze, (addr, bit), _ = self.ready(t)
                ficd = struct.unpack("<I", t.read(addr, 4))[0]
                if ficd >> bit & 1:
                    raise Gen4Error(
                        f"FICD (0x{addr:06X}) = 0x{ficd:08X}: BKBUG=1, the debugger is disabled in this image "
                        f"(EnterDebugMode would fail 0xC07). Program the image with BKBUG=0 (bit {bit}) first; "
                        "nothing was written and the image runs again")
                if t.read(TEST_ZONE, len(de)) == de:
                    self.log(f"DE {os.path.basename(path)} already in the test zone")
                else:
                    self._write_de(t, de, path, backup_dir)
            except BaseException:
                t.release = True  # leaving ICSP because of an error: let the target run again (D-5)
                raise
        if t.leave_error:  # ExitTMOD failed: still try to let the target run, then report
            err = Gen4Error(f"leaving ICSP before the debug entry failed: {t.leave_error}")
            self._release_after(err)
            raise err
        # From here MCLR is low (ExitTMOD leaves it so); EnterDebugMode takes the target from there.
        try:
            self._cmd("EnterDebugMode", attached=False)
            ver = self._value("GetVersionDE", attached=False)
            self.pk.download("WritePeripheralFreeze", self.scr["WritePeripheralFreeze"], b"", freeze)
            self._wait("halted")
            _save_session(self.pk.serial, {"name": t.name, "devid": t.devid, "device": t.device, "de": path})
        except BaseException as e:
            self._release_after(e)
            raise
        return ver

    def _write_de(self, t, de, path, backup_dir):
        page = t.read(TEST_ZONE, ops.PAGE)
        os.makedirs(backup_dir, exist_ok=True)
        bak = os.path.join(backup_dir, f"testzone_0x{TEST_ZONE:06X}_{self.pk.serial}_{time.strftime('%Y%m%d-%H%M%S')}.bin")
        with open(bak, "wb") as fh:
            fh.write(page)
        self.log(f"test zone differs from {os.path.basename(path)}: saved the page to {bak}, writing the DE")
        t.pk.script("EraseTestmemRange", self.scr["EraseTestmemRange"], struct.pack("<II", TEST_ZONE, len(de)))
        rows = len(de) & ~(ops.ROW - 1)
        if rows:
            t.pk.download("WriteProgmem", t.scr["WriteProgmem"], struct.pack("<II", TEST_ZONE, rows), de[:rows])
        if len(de) > rows:
            t.pk.download("WriteProgmemWords", t.scr["WriteProgmemWords"],
                          struct.pack("<II", TEST_ZONE + rows, len(de) - rows), de[rows:])
        if t.read(TEST_ZONE, len(de)) != de:
            raise Gen4Error(f"DE verify failed at 0x{TEST_ZONE:06X} (the old page is in {bak})")

    def _release_after(self, exc):
        try:
            ops.pulse_reset(self.pk)
        except ReleaseError as stuck:
            if isinstance(exc, Exception):
                raise ReleaseError(f"{stuck} (while handling {type(exc).__name__}: {exc})") from exc
            raise

    def detach(self):
        """Leave the target running (Run if it is halted) and end. Not an MCLR pulse: with FICD.BKBUG=0 a reset
        stops the CPU at its reset vector waiting for a debugger, so the image would NOT run (seen on
        dsPIC33AK512, 2026-12-06). To run standalone after a reset, program an image with BKBUG=1."""
        self.run()

    # run control
    def halt(self):
        if self.state() == "running":
            self._cmd("Halt")
            self._wait("halted")
        return self.pc()

    def run(self):
        if self.state() == "running":
            return
        self._start(())
        self._wait("running")

    def _start(self, breaks):
        for addr, data in run_set_up(breaks):
            self.poke(addr, data)
        self.pk.download("WritePeripheralFreeze", self.scr["WritePeripheralFreeze"], b"",
                         freeze_list(_load_session(self.pk.serial)["device"]))
        self._value("GetPC")
        self._cmd("Run")

    def until(self, breaks, timeout=5.0):
        """Run from a halt with hardware breakpoints at `breaks` (1..5 program addresses) and wait until the
        target halts; return the PC. The breakpoints are gone after this call (the next run writes none). If no
        breakpoint is hit within `timeout` s the target is halted and Gen4Error says where it stopped. A halt
        whose PC is none of `breaks` is not taken as a hit: UnexpectedHalt (the target stays halted)."""
        if not breaks:
            raise ValueError("until: give at least one address")
        self._halted("until")
        self._start(tuple(breaks))
        t = time.monotonic() + timeout
        while self.state() != "halted":
            if time.monotonic() > t:
                self._cmd("Halt")
                self._wait("halted")
                raise Gen4Error(f"no breakpoint hit within {timeout:g} s; halted at PC 0x{self.pc():08X}")
            time.sleep(0.02)
        pc = self.pc()
        if pc not in breaks:
            raise UnexpectedHalt(f"unexpected halt at PC 0x{pc:08X}: not one of the breakpoints "
                                 f"({', '.join(f'0x{b:06X}' for b in breaks)}); the target is halted there")
        return pc

    def step(self, n=1):
        """n single instruction steps from a halt; returns the PC after each."""
        self._halted("step")
        out = []
        for _ in range(n):
            self._cmd("SingleStep")
            out.append(self._value("GetPC"))
        return out

    def pc(self):
        self._halted("pc")
        return self._value("GetPC")

    # memory
    def peek(self, addr, n=4):
        self._halted("peek")
        return self.pk.upload("ReadRAM", self.scr["ReadRAM"], struct.pack("<II", addr, n), n)

    def poke(self, addr, data):
        self._halted("poke")
        self.pk.download("WriteRAM", self.scr["WriteRAM"], struct.pack("<II", addr, len(data)), data)

    def regs(self):
        """{'W0'..'W15', 'SR', 'FCR': value, '+0x44'..: other non-zero raw words} from the DE register cache.
        Only W0-W15, SR and FCR are decoded (checked against MDB); CORCON is not in the cache."""
        raw = self.peek(REGS_ADDR, REGS_LEN)
        w = struct.unpack(f"<{REGS_LEN // 4}I", raw)
        out = {f"W{i}": w[i] for i in range(16)}
        out.update({name: w[off // 4] for off, name in REGS.items()})
        out.update({f"+0x{4 * i:02X}": w[i] for i in range(16, len(w)) if w[i] and 4 * i not in REGS})
        return out
