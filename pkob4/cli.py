"""Command-line front ends, argument- and exit-code-compatible with the retired .NET/Java exes.

  flash_pkob4      --serial SN --hex F [--reset-after-flash] [--device D] [--fast] [--backup-before OUT]
  reset_pkob4      --serial SN | --list [--probe --serial SN[,SN] | --probe-all]   (--device accepted, not checked)
  read_udid_pkob4  --serial SN [--device D]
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
default --retry: flash 0, reset 1, udid 1 (as before).
"""
import argparse
import os
import sys
import time

USAGE_ERR, NOT_FOUND, FAILED, UNEXPECTED, LEAVE_FAILED = 1, 2, 3, 5, 6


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


def _list(probe=False, only=None, probe_all=False):
    from . import ops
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
    print(f"Probing PKOB4: {len(sns)}  (by Device ID -- this resets each probed board)")
    ok = stuck = 0
    for s in sns:
        try:
            with ops.open_tool(s) as pk:
                t = ops.Target(pk)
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
        if rc in (0, LEAVE_FAILED):
            break
    verdict = "succeeded" if rc == 0 else "FAILED"
    print(f"[{tag}] done: {tag} {verdict} in {time.perf_counter() - t0:.1f}s  serial={a.serial}  exit={rc}", flush=True)
    return rc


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
    a = ap.parse_args(argv)
    a.retry = 0 if a.retry is None else a.retry
    if a.list:
        return _list()
    if not a.serial or not a.hex:
        ap.error("--serial and --hex are required")
    if not os.path.isfile(a.hex):
        print(f"HEX file not found: {a.hex}", file=sys.stderr)
        return NOT_FOUND
    if a.dry_run:
        print(f"[flash] dry run: would program {a.hex} -> {a.serial} ({'pages' if a.fast else 'chip erase'})")
        return 0
    from intelhex import IntelHex
    from . import ops
    h = IntelHex(a.hex)
    if not h.segments():  # decided before any PKOB4 is opened: an empty image must not even reset the board
        print(f"[flash] {a.hex} contains no data: nothing to program (the target was not touched)", flush=True)
        return FAILED

    def body():
        with ops.open_tool(a.serial) as pk:
            t = ops.Target(pk, release=a.reset_after_flash)
            with t:
                try:
                    how = _check_device(t, a)  # mismatch -> refuse BEFORE the chip is touched
                except RuntimeError:
                    t.release = True  # nothing was touched: let the image that was running run again
                    raise
                print(f"[flash] target {t.name} (Device Id 0x{t.devid:04X}, Vdd {t.vdd} mV; {how})", flush=True)
                if a.backup_before:
                    print(f"[flash] backup {t.backup(a.backup_before)} B -> {a.backup_before}", flush=True)
                t.program(h, full=not a.fast, log=lambda s: print(f"[flash] {s}", flush=True))
            if t.leave_error:  # programmed and verified, but the target is not running
                print(f"[flash] programmed and verified, but {t.leave_error}", flush=True)
                return LEAVE_FAILED
        return 0

    return _run("flash", a, body)


def reset_main(argv):
    ap = argparse.ArgumentParser(prog="reset_pkob4", allow_abbrev=False)
    _common(ap)
    ap.add_argument("--probe", action="store_true",
                    help="with --list --serial SN[,SN]: identify those boards by Device ID (RESETS them)")
    ap.add_argument("--probe-all", action="store_true", help="with --list --probe: every connected board")
    a = ap.parse_args(argv)
    a.retry = 1 if a.retry is None else a.retry
    if a.list:
        return _list(a.probe, a.serial, a.probe_all)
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

    def body():
        with ops.open_tool(a.serial) as pk:
            t = ops.Target(pk)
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
        for i, x in enumerate(w, 1):
            print(f"UDID{i}={x:08X}")
        print(f"UDID128={w[3]:08X}{w[2]:08X}{w[1]:08X}{w[0]:08X}")
        print(f"Serial: {a.serial}")
        print(f"Device: {out['name']} (Device Id 0x{out['devid']:04X})")
    return rc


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
    tools = {"flash": flash_main, "reset": reset_main, "udid": udid_main}
    if not argv or argv[0] not in tools:
        print("usage: pkob4_cli.py {flash|reset|udid} [options]   (see --help of each)", file=sys.stderr)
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
