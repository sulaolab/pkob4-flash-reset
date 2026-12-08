"""Command-line front ends, argument- and exit-code-compatible with the retired .NET/Java exes.

  flash_pkob4      --serial SN --hex F [--reset-after-flash | --debug] [--device D] [--fast] [--backup-before OUT]
  reset_pkob4      --serial SN | --list [--probe --serial SN[,SN] | --probe-all]   (--device accepted, not checked)
  read_udid_pkob4  --serial SN [--device D]
  pkob4_cli.py dbg --serial SN ACTION [ACTION ...]   (prototype debugger, see dbg_main)
The chip family (dsPIC33AK / dsPIC33CK) is chosen from --device before the target is touched
(packs.family_for); within the family the chip is identified from its Device ID. dsPIC33CK: flash
(single partition), UDID (5 words) and --probe; --debug is dsPIC33AK only.
Accepted for compatibility and ignored: --timeout --warm-timeout --cold-timeout --reset-device.
Any other option -- including the removed Java ones (--check-java --shutdown-boost --clean-java) -- is an
error (exit 1) and nothing is done. So is an abbreviation of a real option (--verb, --fas): every
option must be spelt out, so that no shortened or mistyped word is quietly read as a different option.

exit codes (same meaning as the old exes)
  0 ok
  1 invalid arguments
  2 not found: PKOB4 serial, HEX file, MPLAB packs (scripts.xml / DFP) or a Python package
  3 operation failed (no PKOB4 connected for --list, device mismatch, erase/verify failure, script error,
    all probes failed)
  5 unexpected exception
  6 the target may have been left held in reset: ExitTMOD or the MCLR release failed (flash
    --reset-after-flash, reset, UDID read, or any board of a --probe), either after the operation
    succeeded or while an error was being handled (the message then quotes that original error).
    Not retried; replug / power-cycle. For --probe it outranks 0 and 3: one stuck board is
    reported even if the others read fine.
  7 flash --debug only: programmed and verified, but the debug attach / run after it failed. Not retried
    (the flash is fine; run `dbg attach` / `dbg run`, or program a normal image). New with --debug.
default --retry: flash 0, reset 1, udid 1 (as before).
"""
import argparse
import os
import re
import struct
import sys
import time

USAGE_ERR, NOT_FOUND, FAILED, UNEXPECTED, LEAVE_FAILED, DEBUG_FAILED = 1, 2, 3, 5, 6, 7


def _deps():
    try:
        import intelhex, libusb_package, usb  # noqa: F401
    except ImportError as e:
        print(f"missing Python package: {e.name}. Run:  python -m pip install -r "
              f"{os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'requirements.txt')}",
              file=sys.stderr)
        sys.exit(NOT_FOUND)


def _norm(tok):
    return tok.lower().replace("dspic", "") if tok else None


def _retries(text):
    """argparse type for --retry: an integer >= 0 (the old exes rejected a negative count as exit 1;
    a negative value here would otherwise skip every attempt and report a bogus operation failure)."""
    try:
        n = int(text)
    except ValueError:
        n = -1
    if n < 0:
        raise argparse.ArgumentTypeError("must be an integer >= 0")
    return n


def _common(ap):
    ap.add_argument("--serial")
    ap.add_argument("--device", help="optional guard for flash / read_udid: refuse if the Device ID names another "
                                     "chip (omit it to auto-detect). Ignored by reset: a reset needs no device")
    ap.add_argument("--list", action="store_true", help="list connected PKOB4 serials (no target contact)")
    ap.add_argument("--retry", type=_retries, default=None, help="retries after attempt 1 (flash 0, reset/udid 1)")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    for legacy in ("--timeout", "--warm-timeout", "--cold-timeout", "--reset-device"):
        ap.add_argument(legacy, help=argparse.SUPPRESS)


def _list(probe=False, only=None, probe_all=False, device=None):
    from . import ops, packs
    from .gen4 import ReleaseError, list_serials
    sns = list_serials()
    if not sns:
        print("No PKOB4 debugger found (USB VID_04D8&PID_810B). Is a board connected?")
        return FAILED
    if not probe:
        print(f"Connected PKOB4 serial(s): {len(sns)}")
        for s in sns:
            print(f"  {s}")
        return 0
    # Probing RESETS the target. Never sweep every board by default: another session may be
    # running a test on one of them (2026-11-30: a sweep reset a board under test).
    if only:
        want = [x for x in only.split(",") if x]
        for x in want:
            if x not in sns:
                print(f"  {x}   <not connected>")
        sns = [s for s in sns if s in want]
        if not sns:
            print("None of the named PKOB4 serials is connected.")
            return FAILED
    elif not probe_all:
        print("--probe resets each probed board: name them with --serial SN[,SN...] "
              "(or pass --probe-all if you are sure no board is in use)", file=sys.stderr)
        return USAGE_ERR
    try:  # refused before any board is touched: a wrong family's EnterTMOD_LV goes to every probed chip
        family = packs.family_for(device)
    except ValueError as e:
        print(e, file=sys.stderr)
        return USAGE_ERR
    print(f"Probing PKOB4: {len(sns)}  (by Device ID -- this resets each probed board)")
    ok = stuck = 0
    for s in sns:
        try:
            with ops.open_tool(s) as pk:
                t = ops.make_target(pk, family)
                with t:
                    print(f"  {s}   {t.name}   Device Id 0x{t.devid:04x}")
                if t.leave_error:  # known only once the `with` has left ICSP
                    print(f"  {s}   <probe read OK but {t.leave_error}>")
                    stuck += 1
                else:
                    ok += 1
        except ReleaseError as e:  # the probe failed AND the board may be held in reset
            print(f"  {s}   <probe failed: {e}>")
            stuck += 1
        except Exception as e:  # keep probing the others
            print(f"  {s}   <probe failed: {e}>")
    # A board left held in reset is the worst outcome of a probe, so it outranks "some probes read OK".
    if stuck:
        return LEAVE_FAILED
    return 0 if ok else FAILED


def _run(tag, a, body):
    """Common attempt loop with the compact '[tag] ...' progress lines the old exes printed."""
    from .gen4 import ReleaseError
    t0 = time.perf_counter()
    rc = FAILED
    for attempt in range(1, a.retry + 2):
        print(f"[{tag}] attempt {attempt}: serial={a.serial}", flush=True)
        try:
            rc = body()
        except (LookupError, FileNotFoundError) as e:  # PKOB4 / packs not found: retrying cannot help
            print(f"[{tag}] {e}", flush=True)
            rc = NOT_FOUND
            break
        except ReleaseError as e:  # the target is stuck in reset: not retryable
            print(f"[{tag}] {e}", flush=True)
            rc = LEAVE_FAILED
            break
        except Exception as e:  # noqa: BLE001 -- Gen4Error, USBError, RuntimeError(device mismatch)...
            print(f"[{tag}] failed: {type(e).__name__}: {e}", flush=True)
            rc = FAILED
        if rc in (0, LEAVE_FAILED, DEBUG_FAILED):  # DEBUG_FAILED: flashed fine, so never program it again
            break
    verdict = "succeeded" if rc == 0 else "FAILED"
    print(f"[{tag}] done: {tag} {verdict} in {time.perf_counter() - t0:.1f}s  serial={a.serial}  exit={rc}", flush=True)
    return rc


def _family(ap, a):
    """The chip family for --device (argparse error, exit 1, for a name no family takes); dsPIC33AK
    when --device is omitted, as before dsPIC33CK was supported."""
    from . import packs
    try:
        return packs.family_for(a.device) or packs.AK
    except ValueError as e:
        ap.error(str(e))


def _check_device(t, a):
    """--device is an opt-in guard (flash, read_udid): the chip is always identified from its Device
    ID, and a --device that names another chip refuses to go on. Returns how the device is known."""
    if not a.device:
        return "auto-detected from the Device ID"
    if _norm(a.device) != _norm(t.name):
        raise RuntimeError(f"device mismatch: --device {a.device} but the target is {t.name} "
                           f"(Device Id 0x{t.devid:04X}); the DIM may have been swapped: "
                           "omit --device to auto-detect, or pass the right one")
    return f"matches --device {a.device}"


def flash_main(argv):
    ap = argparse.ArgumentParser(prog="flash_pkob4", allow_abbrev=False)
    _common(ap)
    ap.add_argument("--hex")
    ap.add_argument("--reset-after-flash", action="store_true",
                    help="release the target so it runs (default: leave it held in reset, like mdb program)")
    ap.add_argument("--fast", action="store_true",
                    help="erase only the pages the HEX touches (config words must already match)")
    ap.add_argument("--backup-before", metavar="OUT_HEX", help="read the whole chip to OUT_HEX first")
    ap.add_argument("--debug", action="store_true",
                    help="program with FICD.BKBUG=0 (debugger enabled), then `dbg attach` + `run`: the image runs "
                         "under the debug executive. Use a HEX from a debug build (it reserves the DE's RAM at "
                         "0x4000-0x404F). A reset then stops the CPU at its reset vector. If the DE has to be written to the "
                         "test zone, the old zone page is saved next to the HEX")
    a = ap.parse_args(argv)
    a.retry = 0 if a.retry is None else a.retry
    if a.list:
        return _list()
    if not a.serial or not a.hex:
        ap.error("--serial and --hex are required")
    if a.debug and (a.reset_after_flash or a.fast):
        ap.error("--debug cannot be combined with --reset-after-flash (a reset parks a BKBUG=0 image) or --fast "
                 "(the chip's FICD would have to match already)")
    from . import packs
    family = _family(ap, a)
    if a.debug and family is not packs.AK:
        ap.error(f"--debug is dsPIC33AK only (--device {a.device} is a {family.prefix})")
    if not os.path.isfile(a.hex):
        print(f"HEX file not found: {a.hex}", file=sys.stderr)
        return NOT_FOUND
    if a.dry_run:
        print(f"[flash] dry run: would program {a.hex} -> {a.serial} ({'pages' if a.fast else 'chip erase'}"
              f"{', debug: BKBUG=0 then attach + run' if a.debug else ''})")
        return 0
    from intelhex import IntelHex
    from . import ops
    h = IntelHex(a.hex)
    if not h.segments():  # decided before any PKOB4 is opened: an empty image must not even reset the board
        print(f"[flash] {a.hex} contains no data: nothing to program (the target was not touched)", flush=True)
        return FAILED

    # Shared by every --retry attempt (review P1-1): the --backup-before file is read once, before the
    # command's first erase, and never overwritten by a later attempt (that would save a flash the earlier
    # attempt erased); and a later attempt that fails before its own erase still says the flash was changed.
    # touched: some attempt started an erase / write (Target.flash_changed), whether that attempt then failed,
    # passed, or passed and failed later in the USB cleanup (review P2-2). Updated before any state line.
    run = {"backup": None, "touched": False, "said": False, "t": None}

    def body():
        run["said"], run["t"] = False, None
        try:
            return attempt()
        except BaseException:
            t, earlier = run["t"], run["touched"]
            run["touched"] = earlier or bool(getattr(t, "flash_changed", False))
            if run["said"]:
                pass
            elif t is not None and t.flash_state == "good":  # failed after a good program(): USB cleanup
                print(f"[flash] {ops.flash_after_program_text(t, earlier)}", flush=True)
            elif earlier:  # stopped before the state line (open, identify, refusal)
                print(f"[flash] {ops.flash_state_text(None, run['backup'], True)}", flush=True)
            raise

    def attempt():
        nonlocal h
        with ops.open_tool(a.serial) as pk:
            t = ops.make_target(pk, family, release=a.reset_after_flash)
            run["t"] = t
            d = None
            with t:
                try:  # every refusal here comes BEFORE any flash erase or write
                    how = _check_device(t, a)
                    if a.debug:
                        from . import dbg
                        # Everything the debug session will need that can be known now (debug scripts, device
                        # support, freeze list, FICD, DE file): an attach failure after a chip erase is the worst case.
                        d = dbg.Debugger(pk, log=lambda s: print(f"[flash] {s}", flush=True))
                        d.ready(t)
                        h = _debug_image(h, t)
                except BaseException:
                    t.release = True  # nothing was erased or written: let the image that was running run again
                    raise
                print(f"[flash] target {t.name} (Device Id 0x{t.devid:04X}, Vdd {t.vdd} mV; {how})", flush=True)
                try:
                    if a.backup_before and run["backup"] is None:
                        if run["touched"]:  # cannot happen (the first backup precedes the first erase); be safe
                            print("[flash] backup skipped: an earlier attempt already changed the flash", flush=True)
                        else:
                            print(f"[flash] backup {t.backup(a.backup_before)} B -> {a.backup_before}", flush=True)
                            run["backup"] = a.backup_before
                    elif run["backup"]:
                        print(f"[flash] backup kept from the first attempt: {run['backup']} (not read again)",
                              flush=True)
                    t.program(h, full=not a.fast, log=lambda s: print(f"[flash] {s}", flush=True))
                except BaseException:
                    # Say what the flash holds now before the error is reported: after an erase the old
                    # image is gone, and a plain "failed" would read as "nothing happened". No automatic
                    # restore (owner decision 2026-12-08): the user flashes again or flashes the backup.
                    earlier = run["touched"]
                    run["touched"] = earlier or t.flash_changed
                    run["said"] = True
                    print(f"[flash] {ops.flash_state_text(t, run['backup'], earlier)}", flush=True)
                    raise
            if t.leave_error:  # programmed and verified, but the target is not running
                print(f"[flash] programmed and verified, but {t.leave_error}", flush=True)
                return LEAVE_FAILED
            if d:
                # Without this the board would look dead: a BKBUG=0 image waits at its reset vector.
                # The flash is done and verified, so a failure here is reported as its own exit code and the
                # attempt loop does not program the chip again.
                from .gen4 import ReleaseError
                try:
                    ver = d.attach(os.path.dirname(os.path.abspath(a.hex)))
                    d.run()
                except ReleaseError as e:
                    print(f"[flash] programmed and verified, but debug attach failed and {e}", flush=True)
                    return LEAVE_FAILED
                except Exception as e:  # noqa: BLE001
                    print(f"[flash] programmed and verified (BKBUG=0), but debug attach/run failed: "
                          f"{type(e).__name__}: {e}. Not retried: the flash is fine, run `dbg attach` / `dbg run`, "
                          "or program a normal image to run standalone", flush=True)
                    return DEBUG_FAILED
                print(f"[flash] debug: attached (DE {ver:06X}) and running. `dbg` works now; a reset stops the "
                      "image at its reset vector, program a normal image to run standalone", flush=True)
        return 0

    return _run("flash", a, body)


def _debug_image(h, t):
    """A copy of HEX `h` with FICD.BKBUG cleared (debugger enabled), as MPLAB's debug Program writes it.
    RuntimeError (nothing touched) if the HEX has no FICD word: the erased chip would then keep BKBUG=1."""
    from intelhex import IntelHex
    from . import dbg
    if not t.device:
        raise RuntimeError(f"--debug: {t.name} is not in the installed DFPs -- FICD is unknown")
    addr, bit = dbg.ficd_bkbug(t.device)
    if not any(s <= addr and addr + 4 <= e for s, e in h.segments()):
        raise RuntimeError(f"--debug: {t.name}: the HEX has no FICD word at 0x{addr:06X}, so BKBUG cannot be "
                           "cleared (nothing was written)")
    word = bytes(h.tobinarray(start=addr, size=4))
    out = IntelHex(h)
    out[addr + bit // 8] = word[bit // 8] & ~(1 << bit % 8)
    new = bytes(out.tobinarray(start=addr, size=4))
    print(f"[flash] debug: FICD 0x{addr:06X} 0x{int.from_bytes(word, 'little'):08X} -> "
          f"0x{int.from_bytes(new, 'little'):08X} (BKBUG=0, bit {bit})", flush=True)
    return out


def reset_main(argv):
    ap = argparse.ArgumentParser(prog="reset_pkob4", allow_abbrev=False)
    _common(ap)
    ap.add_argument("--probe", action="store_true",
                    help="with --list --serial SN[,SN]: identify those boards by Device ID (RESETS them)")
    ap.add_argument("--probe-all", action="store_true", help="with --list --probe: every connected board")
    a = ap.parse_args(argv)
    a.retry = 1 if a.retry is None else a.retry
    if a.list:
        return _list(a.probe, a.serial, a.probe_all, a.device)  # --device picks the probe family
    if not a.serial:
        ap.error("--serial is required")
    if a.dry_run:
        print(f"[reset] dry run: would reset {a.serial}")
        return 0
    from . import ops

    def body():
        # A reset is an MCLR pulse: it needs no ICSP entry and no device. The old exe needed a device
        # token only because the Java IPECMDBoost it drove did, so --device is accepted and not checked
        # (a DIM swap must not fail a reset that cannot go wrong).
        if a.device:
            print(f"[reset] --device {a.device} is not checked: a reset needs no device", flush=True)
        with ops.open_tool(a.serial) as pk:
            pk.fw_info()
            ops.pulse_reset(pk)
        return 0

    return _run("reset", a, body)


def udid_main(argv):
    ap = argparse.ArgumentParser(prog="read_udid_pkob4", allow_abbrev=False)
    _common(ap)
    a = ap.parse_args(argv)
    a.retry = 1 if a.retry is None else a.retry
    if a.list:
        return _list()
    if not a.serial:
        ap.error("--serial is required")
    if a.dry_run:
        print(f"[udid] dry run: would read the UDID on {a.serial} (resets the target)")
        return 0
    from . import ops
    out = {}
    family = _family(ap, a)

    def body():
        with ops.open_tool(a.serial) as pk:
            t = ops.make_target(pk, family)
            with t:
                _check_device(t, a)
                out["w"], out["name"], out["devid"] = t.udid(), t.name, t.devid
            if t.leave_error:  # UDID read, but the target is stuck in reset
                print(f"PKOB4 UDID read OK but {t.leave_error}", file=sys.stderr)
                return LEAVE_FAILED
        return 0

    rc = _run("udid", a, body) if a.verbose else _quiet(body, a)
    if rc in (0, LEAVE_FAILED) and out:
        w = out["w"]
        if len(w) == 4:  # dsPIC33AK: 4 x 32 bit
            for i, x in enumerate(w, 1):
                print(f"UDID{i}={x:08X}")
            print(f"UDID128={w[3]:08X}{w[2]:08X}{w[1]:08X}{w[0]:08X}")
        else:  # dsPIC33CK: 5 x 24 bit (PC 0x801200..0x801208)
            for i, x in enumerate(w, 1):
                print(f"UDID{i}={x:06X}")
            print(f"UDID{24 * len(w)}={''.join(f'{x:06X}' for x in reversed(w))}")
        print(f"Serial: {a.serial}")
        print(f"Device: {out['name']} (Device Id 0x{out['devid']:04X})")
    return rc


DBG_ACTIONS = {  # name: (number of numeric arguments, how many of them are optional)
    "attach": (0, 0), "detach": (0, 0), "status": (0, 0), "halt": (0, 0), "run": (0, 0), "pc": (0, 0),
    "regs": (0, 0), "peek": (2, 1), "poke": (2, 0), "until": (5, 4), "step": (1, 1)}


def _dbg_actions(tokens):
    """['peek', '0x3188', 'halt'] -> [('peek', [0x3188]), ('halt', [])]. ValueError on anything else, so a
    mistyped action never reaches the board."""
    out, i = [], 0
    while i < len(tokens):
        name = tokens[i]
        if name not in DBG_ACTIONS:
            raise ValueError(f"unknown action {name!r} (one of: {', '.join(DBG_ACTIONS)})")
        n, optional = DBG_ACTIONS[name]
        args, i = [], i + 1
        while len(args) < n and i < len(tokens) and tokens[i] not in DBG_ACTIONS:
            try:
                v = int(tokens[i], 0)
            except ValueError:
                raise ValueError(f"{name}: {tokens[i]!r} is not a number") from None
            if not 0 <= v <= 0xFFFFFFFF:
                raise ValueError(f"{name}: {tokens[i]} is out of the 32-bit range")
            args.append(v)
            i += 1
        if len(args) < n - optional:
            raise ValueError(f"{name}: needs {n - optional} number(s)")
        if i < len(tokens) and tokens[i] not in DBG_ACTIONS and re.fullmatch(r"(0[xX])?[0-9a-fA-F]+", tokens[i]):
            raise ValueError(f"{name}: takes at most {n} number(s), got {tokens[i]!r} after them")
        if name == "peek" and len(args) == 2 and not 1 <= args[1] <= 256:
            raise ValueError("peek: the word count must be 1..256")
        if name == "peek" and len(args) == 1:
            args.append(1)
        if name == "step" and args and not 1 <= args[0] <= 1000:
            raise ValueError("step: the count must be 1..1000")
        if name == "step" and not args:
            args.append(1)
        out.append((name, args))
    return out


def dbg_main(argv):
    """Prototype debugger (dsPIC33AK only; SPEC_debugger_ak). Actions run in order on one connection:
      attach         ICSP (RESETS the target), DE into the test zone if missing (old page saved to --backup-dir),
                     enter debug mode; the target is left halted at its reset vector
      halt | run | status | pc | regs
      peek ADDR [N]  N 32-bit words of data memory (SFR/RAM) at ADDR (default 1)
      poke ADDR VAL  write one 32-bit word
      until ADDR [ADDR ...]
                     run from a halt with hardware breakpoints at up to 5 program addresses and wait until one
                     is hit (--timeout s, default 5; on timeout the target is halted and the call fails, exit 3).
                     The breakpoints last for this run only
      step [N]       N single instruction steps (default 1), printing the PC after each
      detach         run (if halted) and end: the image keeps running under the debug executive. A reset then
                     stops it at the reset vector (FICD.BKBUG=0); program a normal image to run standalone
    attach needs an image programmed with FICD.BKBUG=0 (debugger enabled) and refuses otherwise.
    The session lives in the target: attach once, then later calls need no attach.
    exit: 0 ok, 1 usage, 2 PKOB4 / packs / DE file not found, 3 failed (incl. not attached, BKBUG=1), 6 the target
    may be held in reset (a failed attach could not release it)."""
    ap = argparse.ArgumentParser(prog="pkob4_cli.py dbg", allow_abbrev=False,
                                 description=dbg_main.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial")
    ap.add_argument("--backup-dir", default=".", help="where attach saves the test-zone page before writing the DE")
    ap.add_argument("--dry-run", action="store_true", help="check the arguments and stop")
    ap.add_argument("--timeout", type=float, default=5.0, help="seconds `until` waits for a breakpoint (default 5)")
    ap.add_argument("actions", nargs="+", metavar="ACTION")
    a = ap.parse_intermixed_args(argv)
    if not a.serial:
        ap.error("--serial is required")
    if not 0 < a.timeout <= 3600:
        ap.error("--timeout must be in (0, 3600] s")
    try:
        acts = _dbg_actions(a.actions)
    except ValueError as e:
        ap.error(str(e))
    if a.dry_run:
        print(f"[dbg] dry run: would do {' '.join(n for n, _ in acts)} on {a.serial}")
        return 0
    a.retry = 0  # never retried: an attach resets the board, a run/poke must not happen twice
    from . import dbg, ops

    def body():
        # The tool set-up is sent only when this call starts or ends a session: re-sending it to a running
        # debug session sometimes makes the next DE command hang (see gen4.Pkob4).
        setup = any(n == "attach" for n, _ in acts)
        with ops.open_tool(a.serial, setup=setup) as pk:
            d = dbg.Debugger(pk, log=lambda s: print(f"[dbg] {s}", flush=True))
            for name, args in acts:
                if name == "attach":
                    ver = d.attach(a.backup_dir)
                    print(f"[dbg] attached: DE version {ver:06X}, halted at PC 0x{d.pc():08X}", flush=True)
                elif name == "detach":
                    d.detach()
                    print("[dbg] detached: left running (a reset stops it while FICD.BKBUG=0)", flush=True)
                elif name == "status":
                    print(f"[dbg] {d.state()}", flush=True)
                elif name == "halt":
                    print(f"[dbg] halted at PC 0x{d.halt():08X}", flush=True)
                elif name == "run":
                    d.run()
                    print("[dbg] running", flush=True)
                elif name == "pc":
                    print(f"[dbg] PC 0x{d.pc():08X}", flush=True)
                elif name == "until":
                    print(f"[dbg] breakpoint hit: halted at PC 0x{d.until(args, a.timeout):08X}", flush=True)
                elif name == "step":
                    for i, pc in enumerate(d.step(args[0]), 1):
                        print(f"[dbg] step {i}: PC 0x{pc:08X}", flush=True)
                elif name == "regs":
                    for k, v in d.regs().items():
                        print(f"[dbg] {k:>5s} = 0x{v:08X}", flush=True)
                elif name == "peek":
                    addr, n = args
                    data = d.peek(addr, 4 * n)
                    for i in range(0, len(data), 16):
                        words = " ".join(f"0x{w:08X}" for w in struct.unpack_from(f"<{min(16, len(data) - i) // 4}I", data, i))
                        print(f"[dbg] 0x{addr + i:06X}: {words}", flush=True)
                elif name == "poke":
                    addr, val = args
                    d.poke(addr, struct.pack("<I", val))
                    print(f"[dbg] 0x{addr:06X} <- 0x{val:08X}", flush=True)
        return 0

    return _run("dbg", a, body)


def _quiet(body, a):
    """Same attempt/retry policy as _run, without the progress lines (the old udid tool was quiet)."""
    from .gen4 import ReleaseError
    rc = FAILED
    for attempt in range(1, a.retry + 2):
        try:
            return body()
        except (LookupError, FileNotFoundError) as e:
            print(f"PKOB4 UDID read failed: {e}", file=sys.stderr)
            return NOT_FOUND
        except ReleaseError as e:
            print(f"PKOB4 UDID read failed: {e}", file=sys.stderr)
            return LEAVE_FAILED
        except Exception as e:  # noqa: BLE001
            print(f"PKOB4 UDID read failed{' (retrying)' if attempt <= a.retry else ''}: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
            rc = FAILED
    return rc


class _Tolerant:
    """stdout/stderr that never raise. A closed pipe (`| Select-Object -First 2`, a dead parent) makes
    print() fail with OSError; in the middle of a flash that would abort the run between the erase and
    the write and leave the chip blank. Progress output is best effort, the operation is not."""

    def __init__(self, stream):
        self._s = stream

    def write(self, text):
        try:
            return self._s.write(text)
        except (OSError, ValueError):
            return len(text)

    def flush(self):
        try:
            self._s.flush()
        except (OSError, ValueError):
            pass

    def __getattr__(self, name):
        return getattr(self._s, name)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    tools = {"flash": flash_main, "reset": reset_main, "udid": udid_main, "dbg": dbg_main}
    if not argv or argv[0] not in tools:
        print("usage: pkob4_cli.py {flash|reset|udid|dbg} [options]   (see --help of each)", file=sys.stderr)
        return USAGE_ERR
    sys.stdout, sys.stderr = _Tolerant(sys.stdout), _Tolerant(sys.stderr)
    _deps()
    try:
        return tools[argv[0]](argv[1:])
    except SystemExit as e:  # argparse errors -> 1 (argparse uses 2, which here means "not found")
        return USAGE_ERR if e.code not in (0, None) else 0
    except Exception as e:  # noqa: BLE001
        print(f"unexpected: {type(e).__name__}: {e}", file=sys.stderr)
        return UNEXPECTED
