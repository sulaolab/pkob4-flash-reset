"""Operations on a dsPIC33AK target through a PKOB4: identify, reset, read, back up, program.

Every operation that enters ICSP RESETS the target (MCLR is held during test-mode entry).
"""
import struct
import time

from intelhex import IntelHex

from . import packs
from .gen4 import OP_MCLR_HIGH, OP_MCLR_LOW, Gen4Error, Pkob4, ReleaseError

PAGE, ROW, QW = 0x1000, 0x200, 0x10
UDID_ADDR = 0x7F2BE0
PART2 = 0xC00000            # dual-partition alias region (not read in backup)
# The boot-sequence words of partition 2 and 1, in the order MDB writes them. A single-partition
# build can carry them too (the hal-starter hex has FE in both).
FBTSEQ = (0x7F48D0, 0x7F40D0)


class Target:
    """ICSP session: enter test mode on __enter__, exit + (optionally) release MCLR on __exit__."""

    def __init__(self, pk, release=True, min_vdd_mv=2700, family=None):
        self.pk, self.release, self.min_vdd = pk, release, min_vdd_mv
        self.family = family or packs.AK
        self.scr, self.identical, self.scripts_src = packs.load_scripts(self.family)
        self.devid = None
        self.raw_id = None
        self.device = None
        self.in_tmod = False
        self.leave_error = None   # set if leaving ICSP / releasing MCLR failed (see leave())
        self.flash_state = "untouched"  # how far program() got; see FLASH_STATE / flash_state_text()
        self.flash_full = True          # program()'s full= (chip erase vs the HEX's pages only)
        self.flash_changed = False      # program() started an erase / write (stays True whatever follows)

    def __enter__(self):
        self.fw = self.pk.fw_info()
        self.vdd = self.pk.target_vdd_mv()
        if self.vdd < self.min_vdd:
            raise Gen4Error(f"target Vdd {self.vdd} mV < {self.min_vdd} mV -- not entering ICSP")
        self.pk.script("SetSpeedFromDevice", self.scr["SetSpeedFromDevice"])
        # From the moment EnterTMOD_LV is SENT the target may be in ICSP (MCLR low), even if the USB
        # reply is lost or times out: the PKOB4 executes the script regardless. So the "must leave"
        # state starts before the send, not after a good reply, and every failure from here on
        # (including EnterTMOD_LV's own) tries ExitTMOD + MCLR release. If the script never reached
        # the target, those two are harmless no-ops.
        self.in_tmod = True
        try:
            self.pk.script("EnterTMOD_LV", self.scr["EnterTMOD_LV"])
            rx = self.pk.script("GetDeviceID", self.scr["GetDeviceID"])
            self.raw_id = struct.unpack_from("<I", rx, 24)[0]
            self.devid = self.family.devid_from_raw(self.raw_id)
            self.device = packs.load_devices(self.family).get(self.devid)
            if self.device:
                same = {p.lower(): p for p in self.identical}  # edc names are upper-case (DSPIC33AK...)
                if self.device["name"].lower() not in same:
                    raise Gen4Error(f"{self.device['name']}: its scripts differ from {self.family.ref} -- not supported yet")
                self.device = dict(self.device, name=same[self.device["name"].lower()])
        except BaseException as e:
            # `with` does not call __exit__ when __enter__ raises: ICSP is already entered (MCLR low),
            # so leave it and let the target run again before reporting the error.
            self._leave_after_failure(e, release=True)
            raise
        return self

    def _leave_after_failure(self, exc, release=None):
        """Leave ICSP because `exc` is being raised. If leaving failed too the target may be held in
        reset, which matters more to the caller than the original error and must not be retried as an
        ordinary failure: raise a ReleaseError (exit 6) that carries the original error's text and
        chains it as __cause__. A KeyboardInterrupt/SystemExit is never converted."""
        self.leave(release)
        if self.leave_error and isinstance(exc, Exception):
            raise ReleaseError(f"{self.leave_error} (while handling {type(exc).__name__}: {exc})") from exc

    def leave(self, release=None):
        """ExitTMOD, then (optionally) release MCLR. Each step is attempted even if the previous one
        failed; the first failure is kept in self.leave_error instead of being raised, so it can never
        mask the error that triggered the exit and the caller can report it (exit code 6)."""
        if not self.in_tmod:
            return
        self.in_tmod = False
        release = self.release if release is None else release
        for what, scr in (("ExitTMOD", self.scr["ExitTMOD"]), ("ReleaseMCLR", OP_MCLR_HIGH)):
            if what == "ReleaseMCLR" and not release:
                continue
            try:
                self.pk.script(what, scr)  # ExitTMOD ends with MCLR low
            except Exception as e:  # noqa: BLE001
                self.leave_error = self.leave_error or ReleaseError(
                    f"{what} failed ({e}): the target may be stuck in reset -- replug / power-cycle the board")

    def reenter(self):
        """Leave and re-enter ICSP (a target reset in between), as MDB does inside its Program. The target
        stays in ICSP the whole time: a failure here is left to __exit__, which leaves ICSP as usual."""
        self.pk.script("ExitTMOD", self.scr["ExitTMOD"])
        self.pk.script("EnterTMOD_LV", self.scr["EnterTMOD_LV"])

    def __exit__(self, et, ev, tb):
        if ev is None:
            self.leave()  # a failure here is left in self.leave_error for the caller to report
        else:
            self._leave_after_failure(ev)  # may replace ev by a ReleaseError chained to it

    @property
    def name(self):
        return self.device["name"] if self.device else f"unknown(DevID 0x{self.devid:04X})"

    # -- memory -----------------------------------------------------------------------------------
    def read(self, addr, n, chunk=4096):
        out = bytearray()
        while n:
            k = min(chunk, n)
            out += self.pk.upload("ReadProgmem", self.scr["ReadProgmem"], struct.pack("<II", addr, k), k)
            addr, n = addr + k, n - k
        return bytes(out)

    def udid(self):
        w = struct.unpack("<4I", self.read(UDID_ADDR, 16))
        return w

    def regions(self):
        if not self.device:
            raise Gen4Error(f"DevID 0x{self.devid:04X} not in the installed DFPs -- memory map unknown")
        code = [r for r in self.device["code"] if r[0] < PART2]
        flash = (min(lo for lo, _ in code) & ~(PAGE - 1), max(hi for _, hi in code))
        return flash, self.device["config"]

    def classify(self, h):
        """Split the HEX into (program segments, config segments), refusing anything the DFP does not
        declare as memory. Runs BEFORE any erase: a HEX with a wrong address must never cost the chip
        its contents (full flash erases the whole chip first, and the stray write/verify only fails
        afterwards).

        Every segment must lie completely inside ONE merged code run (Reset + Vector + Code sectors:
        0x800000-0x800004, 0x800004-0x801000, 0x801000-end -- a real image is one contiguous segment
        across all three) or ONE merged config run. The test is on the HEX's own data bytes: the
        page/row rounding done later for erase/write is padding and is not checked. Anything the DFP
        does not declare as program or config memory (below 0x7F3000, the OTP/unique-ID/test zones,
        gaps between config pieces, the hole before PART2) is refused. PART2 (dual-partition) code is
        whatever the DFP declares.
        """
        self.regions()  # raises when the DevID is not in the installed DFPs (memory map unknown)
        if not h.segments():
            # Nothing to write: a full flash would still run EraseChip and then "verify" zero bytes,
            # i.e. blank the chip and report success.
            raise Gen4Error("HEX file contains no data: nothing was erased or written")
        code, cfg = _merge(self.device["code"]), _merge(self.device["config"])
        inside = lambda runs, s, e: any(lo <= s and e <= hi for lo, hi in runs)
        prog, conf, stray = [], [], []
        for s, e in h.segments():
            if inside(code, s, e):
                prog.append((s, e))
            elif inside(cfg, s, e):
                conf.append((s, e))
            else:
                stray.append((s, e))
        if stray:
            shown = ", ".join(f"0x{s:06X}-0x{e - 1:06X}" for s, e in stray[:3])
            raise Gen4Error(f"HEX has {len(stray)} segment(s) outside {self.name}'s program/config memory "
                            f"({shown}{' ...' if len(stray) > 3 else ''}): nothing was erased or written")
        return prog, conf

    def backup(self, path):
        flash, config = self.regions()
        ih, n = IntelHex(), 0
        for lo, hi in [*config, flash]:
            data = self.read(lo, hi - lo)
            for off in range(0, hi - lo, QW):
                q = data[off:off + QW]
                if q != b"\xFF" * len(q):
                    ih.puts(lo + off, q)
                    n += len(q)
        ih.write_hex_file(path)
        return n

    def verify(self, h):
        bad = []
        for s, e in h.segments():
            s4, e4 = s & ~3, (e + 3) & ~3
            got = self.read(s4, e4 - s4)
            bad += [(x, h[x], got[x - s4]) for x in range(s, e) if got[x - s4] != h[x]]
        return bad

    def program(self, h, full=True, log=print):
        """full=True: EraseChip, program memory, config words, verify (what MPLAB `program` does).
        full=False: erase only the pages the HEX's program data touches; config must already match."""
        _, config = self.regions()
        prog_segs, cfg_segs = self.classify(h)  # validated before the first erase
        cfg_quads = {}
        for s, e in cfg_segs:
            for q in range(s & ~(QW - 1), e, QW):
                cfg_quads[q] = bytes(h.tobinarray(start=q, end=q + QW - 1))
        pages = sorted({p for s, e in prog_segs for p in range(s & ~(PAGE - 1), e, PAGE)})
        if not full:
            diff = [q for q, d in cfg_quads.items() if self.read(q, QW) != d]
            if diff:
                raise Gen4Error(f"config differs at 0x{diff[0]:06X} ({len(diff)} quad-words): use full erase")
        t = time.perf_counter()
        self.flash_full = full
        # A --fast run whose HEX has no program page (config words only, already matching) erases and writes
        # nothing: it stays "untouched" (review P2-1).
        touch = full or bool(pages)
        if touch:
            self.flash_changed = True
            self.flash_state = "erasing"  # from the first erase script on, the old image may be gone
        if full:
            # MDB's Program, production and debug alike (captured on dsPIC33AK512, 2026-12-06): EraseChip, a
            # reset (leave + re-enter ICSP), EraseChip again, then each FBTSEQ word on its own with a reset
            # after it. Without those resets an FBTSEQ write onto a chip whose FBTSEQ was programmed before
            # is silently ignored: verify FAIL at 0x7F40D0 (hex FE, target FF), and the next flash passes.
            self.pk.script("EraseChip", self.scr["EraseChip"])
            self.reenter()
            self.pk.script("EraseChip", self.scr["EraseChip"])
            # EraseChip leaves some config pages unwritable although they read back blank (AK128:
            # 0x7F4000 / 0x7F4800 quad-words silently stay 0xFF). Erasing them page-wise makes them take
            # writes; MPLAB's own Program ends up with the same result.
            for p in sorted({q for s, e in cfg_segs for q in range(s & ~(PAGE - 1), e, PAGE)}):
                self.pk.script("EraseProgmemRange", self.scr["EraseProgmemRange"], struct.pack("<II", p, PAGE))
            check = [(lo, hi) for lo, hi in config] + [(p, p + PAGE) for p in pages]
        else:
            for p in _runs(pages):
                self.pk.script("EraseProgmemRange", self.scr["EraseProgmemRange"], struct.pack("<II", p[0], p[1] - p[0]))
            check = [(p, p + PAGE) for p in pages]
        for lo, hi in check:
            if self.read(lo, hi - lo) != b"\xFF" * (hi - lo):
                raise Gen4Error(f"erase check failed at 0x{lo:06X}")
        if touch:
            self.flash_state = "erased"
        log(f"erase {'chip' if full else f'{len(pages)} pages'} {time.perf_counter() - t:.1f}s")
        t = time.perf_counter()
        seq = [q for q in FBTSEQ if q in cfg_quads] if full else []
        for q in seq:
            self.pk.download("WriteProgmemWords", self.scr["WriteProgmemWords"], struct.pack("<II", q, QW), cfg_quads[q])
            self.reenter()
            if self.read(q, QW) != cfg_quads[q]:
                raise Gen4Error(f"FBTSEQ write at 0x{q:06X} did not take (read back {self.read(q, QW).hex()})")
        for s, e in prog_segs:
            lo, hi = s & ~(ROW - 1), (e + ROW - 1) & ~(ROW - 1)
            data = bytes(h.tobinarray(start=lo, end=hi - 1))
            for off in range(0, len(data), 0x8000):
                blk = data[off:off + 0x8000]
                self.pk.download("WriteProgmem", self.scr["WriteProgmem"], struct.pack("<II", lo + off, len(blk)), blk)
        if full:
            for q, d in cfg_quads.items():
                if q in seq:
                    continue
                self.pk.download("WriteProgmemWords", self.scr["WriteProgmemWords"], struct.pack("<II", q, QW), d)
        if touch:
            self.flash_state = "written"
        log(f"write {sum(e - s for s, e in prog_segs)} B + {len(cfg_quads) if full else 0} config quad-words "
            f"{time.perf_counter() - t:.1f}s")
        t = time.perf_counter()
        bad = self.verify(h)
        log(f"verify {'PASS' if not bad else 'FAIL (%d bytes)' % len(bad)} {time.perf_counter() - t:.1f}s")
        if bad:
            x, want, got = bad[0]
            raise Gen4Error(f"verify failed: {len(bad)} bytes differ, first 0x{x:06X} hex {want:02X} target {got:02X}")
        self.flash_state = "good"


# What is in the flash when program() stopped, by Target.flash_state (2026-12-08, owner decision "案a":
# stop and say so; no automatic restore). Printed by `flash` whenever programming fails, so that a board
# left without a runnable image is never reported as a plain "failed". Each line says only what was
# observed (review P2-1): whether the chip still starts is not claimed, except for a CK FSIGN read back
# wrong. {what} = the chip's flash (full) or the pages the HEX touches (--fast).
FLASH_STATE = {
    "untouched": "flash: not changed by this attempt (nothing was erased or written)",
    "erasing": "flash: UNKNOWN -- the erase did not finish; {what} may be erased in part or in whole, so the "
               "previous contents cannot be relied on",
    "erased": "flash: ERASED and NOT (fully) written -- the previous contents of {what} cannot be relied on, and "
              "the new image is incomplete; do not trust the firmware to run correctly",
    "written": "flash: ERASED and rewritten but NOT verified -- the previous contents of {what} cannot be relied "
               "on; do not trust the new image",
    "verified": "flash: new image written and verified, but FSIGN did not read back as the factory value -- "
                "the chip will not boot",
    "good": "flash: new image written and verified",
}


def flash_state_text(t, backup=None, earlier=False):
    """The state line for target `t` after a failed program(), plus what to do next.
    earlier: an earlier --retry attempt of the same command already erased or wrote the flash.
    backup: a --backup-before file read before the command's first erase (not checked by a restore)."""
    state = getattr(t, "flash_state", "untouched")
    what = "the chip's flash" if getattr(t, "flash_full", True) else "the pages the HEX touches"
    text = FLASH_STATE.get(state, f"flash: state {state!r}").format(what=what)
    if state == "good":
        return text
    if state == "untouched":
        if not earlier:
            return text
        text += (", but an earlier attempt of this command may have erased or written it: the previous contents "
                 "cannot be relied on")
    text += ". Flash again (this tool, drag-and-drop or MPLAB X)"
    if backup:
        text += (f"; {backup} holds the flash as read before this command's first erase -- flashing it should "
                 "bring that image back (manual, not checked by this tool)")
    return text


def flash_after_program_text(t, earlier=False):
    """The state line when an attempt failed AFTER program() returned (USB cleanup, the release): the
    flash is as program() left it (review P2-2); whether the target runs is not known."""
    if getattr(t, "flash_changed", False):
        text = "flash: new image written and verified"
    else:  # --fast with no program page: nothing needed erasing or writing
        text = "flash: not changed by this attempt (nothing needed erasing or writing; the HEX verified)"
        if earlier:
            text += ", but an earlier attempt of this command may have erased or written it"
    return text + ". The error came after programming (USB cleanup / target release): whether the target runs is not known"


def _merge(ranges):
    """Union of half-open (lo, hi) ranges; overlapping or touching ranges become one run
    (the AK1024 DFPs declare overlapping code sectors, and config sectors come in adjacent pieces)."""
    out = []
    for lo, hi in sorted(map(tuple, ranges)):
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return [tuple(r) for r in out]


def _runs(pages):
    """Merge sorted page addresses into contiguous (lo, hi) runs."""
    runs = []
    for p in pages:
        if runs and runs[-1][1] == p:
            runs[-1][1] = p + PAGE
        else:
            runs.append([p, p + PAGE])
    return runs


def _release_mclr(pk):
    try:
        pk.script("ReleaseMCLR", OP_MCLR_HIGH)
    except Exception as e:  # noqa: BLE001
        raise ReleaseError(f"ReleaseMCLR failed ({e}): the target may be stuck in reset -- "
                           "replug / power-cycle the board") from e


def pulse_reset(pk, ms=50):
    try:
        # The PKOB4 may execute HoldMCLR (MCLR low) although its reply is lost, and Ctrl+C can land
        # while the line is held: so the release is owed from the moment HoldMCLR is SENT.
        pk.script("HoldMCLR", OP_MCLR_LOW)
        time.sleep(ms / 1000)
    except BaseException as first:
        try:
            _release_mclr(pk)
        except ReleaseError as stuck:  # not retryable (exit 6); keep what went wrong first
            if isinstance(first, Exception):
                raise ReleaseError(f"{stuck} (while handling {type(first).__name__}: {first})") from first
            raise
        raise  # released fine: the original error stands (and may be retried)
    _release_mclr(pk)


def open_tool(serial, setup=True):
    return Pkob4(serial, setup)


def make_target(pk, family=None, **kw):
    """The ICSP session class for `family` (packs.AK when None): dsPIC33CK memory is 24-bit words at
    PC addresses, so it has its own read / program / verify (ops_ck.CkTarget)."""
    if family is packs.CK:
        from .ops_ck import CkTarget
        return CkTarget(pk, family=family, **kw)
    return Target(pk, family=family or packs.AK, **kw)
