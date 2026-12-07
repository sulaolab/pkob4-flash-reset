"""Command-line front ends of the nEDBG tool (same option style and exit codes as flash_pkob4).

  flash_nedbg  --serial SN --device D --hex F [--reset-after-flash] [--backup-before OUT] [--dry-run]
  reset_nedbg  --serial SN --device D [--dry-run]
  flash_nedbg / reset_nedbg --list        connected nEDBG serials (no target contact)

SN is the nEDBG USB serial (for example MC020162801RYN000270), matched in full and required: no
other board is ever picked (pyedbglib itself matches a serial SUFFIX, so the serial must also be the
suffix of exactly one connected nEDBG). --device is required: pymcuprog needs the part to load the
DFP scripts, and the part's Device ID is checked before anything is erased. Every option must be
spelt out (no abbreviations); any other option is an error (exit 1) and nothing is done. PKOB4-only
options (--fast, --debug, --retry, --probe, ...) are refused by name. --list only enumerates USB HID:
no session, no target contact, no reset. Only the nEDBG's HID interface is used, never its CDC (COM)
port, so a serial-monitor on the board's console keeps running.

Tested with pymcuprog 3.19.4.61 / pyedbglib 2.24.2.18 (pinned in requirements-nedbg.txt); another
version gives a warning. The pymcuprog / pyedbglib versions, the DFP and the source of the device info
are printed at the start of every operation.

flash: Device ID check -> (backup) -> bulk erase -> write -> verify -> FSIGN read-back
(-> reset). The FSIGN factory value is added to the image when the HEX does not carry it
(see parts.py / hexprep.py).

exit codes (as flash_pkob4)
  0 ok
  1 invalid arguments, or a part that is not supported
  2 not found: nEDBG serial, HEX file, DFP (.PIC / scripts), pymcuprog (pip install -r requirements-nedbg.txt)
  3 operation failed: Device ID mismatch, HEX refused (range / FSIGN), erase / write / verify failure,
    FSIGN read-back not factory, pymcuprog error
  5 unexpected exception
  6 the target may have been left held in reset: the release failed, either after the operation
    succeeded or while an error was being handled (the message then quotes that error). Replug the
    Curiosity Nano USB.
"""
import argparse
import logging
import os
import sys
import tempfile
import time

from . import hexprep, parts

OK, USAGE_ERR, NOT_FOUND, FAILED, UNEXPECTED, LEAVE_FAILED = 0, 1, 2, 3, 5, 6
TOOL_NAME = "nedbg"
TESTED = {"pymcuprog": "3.19.4.61", "pyedbglib": "2.24.2.18"}
# flash_pkob4 / reset_pkob4 options this tool does not have: refused by name (exit 1), not ignored.
PKOB4_ONLY = ("--fast", "--debug", "--retry", "--probe", "--probe-all",
              "--timeout", "--warm-timeout", "--cold-timeout", "--reset-device")


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def _parser(prog, flash):
    ap = argparse.ArgumentParser(prog=prog, allow_abbrev=False)
    ap.add_argument("--serial", help="nEDBG USB serial (in full)")
    ap.add_argument("--device", help="part, for example dsPIC33CK256MC005 (required except for --list)")
    ap.add_argument("--list", action="store_true", help="list connected nEDBG serials (no target contact)")
    ap.add_argument("--dry-run", action="store_true", help="check everything that needs no USB, then stop")
    ap.add_argument("--verbose", action="store_true", help="pymcuprog log at INFO")
    if flash:
        ap.add_argument("--hex", help="HEX to program")
        ap.add_argument("--reset-after-flash", action="store_true", help="reset the target after a verified write")
        ap.add_argument("--backup-before", metavar="OUT_HEX", help="read the whole flash into OUT_HEX first")
    return ap


def _parse(ap, argv, flash):
    pk = sorted({x.split("=", 1)[0] for x in argv if x.split("=", 1)[0] in PKOB4_ONLY})
    if pk:
        raise Fail(USAGE_ERR, f"{ap.prog}: {', '.join(pk)}: PKOB4-only option(s), not supported for the nEDBG; "
                              f"nothing was done")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:  # argparse: --help is 0, an error is 2; an argument error is exit 1 here
        raise Fail(OK if e.code == 0 else USAGE_ERR, "")
    if a.list:
        return a, None
    if not a.serial or not a.device:
        ap.print_usage(sys.stderr)
        raise Fail(USAGE_ERR, f"{ap.prog}: --serial and --device are required")
    if flash and not a.hex:
        ap.print_usage(sys.stderr)
        raise Fail(USAGE_ERR, f"{ap.prog}: --hex is required")
    try:
        part = parts.find(a.device)
    except ValueError as e:
        raise Fail(USAGE_ERR, f"{ap.prog}: {e}")
    except LookupError as e:  # the DFP is there but its values do not fit (parts.validate)
        raise Fail(FAILED, f"{ap.prog}: {e}")
    except (FileNotFoundError, OSError) as e:
        raise Fail(NOT_FOUND, f"{ap.prog}: {e}")
    return a, part


def _pymcuprog():
    try:
        from pymcuprog.backend import Backend, SessionConfig
        from pymcuprog.toolconnection import ToolUsbHidConnection
        from pymcuprog.hexfileutils import write_memories_to_hex
    except ImportError as e:
        raise Fail(NOT_FOUND, f"pymcuprog not installed ({e}): python -m pip install -r requirements-nedbg.txt")
    return Backend, SessionConfig, ToolUsbHidConnection, write_memories_to_hex


# Seams for the tests (a fake Backend); nothing else replaces them.
def _load():
    return _pymcuprog()


def _versions():
    from importlib import metadata
    got = {}
    for pkg in TESTED:
        try:
            got[pkg] = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            got[pkg] = "unknown"
    return got


def _tools(Backend):
    return [(t.serial_number or "", t.product_string or "") for t in Backend.get_available_hid_tools("", TOOL_NAME)]


def _list(Backend):
    tools = _tools(Backend)
    if not tools:
        raise Fail(FAILED, "no nEDBG connected")
    for sn, prod in tools:
        print(f"{sn}   {prod}")
    return OK


class Session:
    """One pymcuprog session on one nEDBG. close() always ends the session and disconnects; release()
    is the reset pulse (hold, 0.1 s, release) that also ends the session."""

    def __init__(self, mods, serial, part, log):
        Backend, SessionConfig, ToolUsbHidConnection, self.write_hex_file = mods
        found = [sn for sn, _ in _tools(Backend)]
        if serial.upper() not in (s.upper() for s in found):
            raise Fail(NOT_FOUND, f"nEDBG {serial} not connected (connected: {', '.join(found) or 'none'})")
        # pyedbglib connects to the tool whose serial ENDS with the given string: make sure that is one tool
        same = [s for s in found if s.lower().endswith(serial.lower())]
        if len(same) != 1:
            raise Fail(USAGE_ERR, f"nEDBG serial {serial} is the end of {len(same)} connected serials "
                                  f"({', '.join(same)}): refused, nothing was opened")
        try:
            source = parts.install_device_info(part)
        except LookupError as e:
            raise Fail(FAILED, str(e))
        vers = _versions()
        log(", ".join(f"{k} {v}" for k, v in vers.items()) + f"; DFP {part.dfp}; "
            f"device info: {source}")
        off = [f"{k} {vers[k]} (tested {v})" for k, v in TESTED.items() if vers[k] != v]
        if off:
            print(f"warning: untested {', '.join(off)}: python -m pip install -r requirements-nedbg.txt",
                  file=sys.stderr)
        self.b = Backend()
        self.log = log
        self.in_session = False
        try:
            self.b.connect_to_tool(ToolUsbHidConnection(serialnumber=serial, tool_name=TOOL_NAME))
        except Exception as e:
            raise Fail(NOT_FOUND, f"could not open nEDBG {serial}: {e}")
        cfg = SessionConfig(part.name)
        cfg.packpath = part.scripts
        self.b.start_session(cfg)
        self.in_session = True

    def device_id(self):
        return int.from_bytes(bytes(self.b.read_device_id())[:2], "little")

    def release(self):
        self.b.hold_in_reset()
        time.sleep(0.1)
        self.b.release_from_reset()  # ends the session
        self.in_session = False

    def close(self):
        try:
            if self.in_session:
                self.b.end_session()
        finally:
            self.in_session = False
            self.b.disconnect_from_tool()


def _run(prog, a, part, body):
    """Open a session, run body(session), close. An error after the session started gets a reset pulse
    so the old image runs again (when it is still there); if that pulse fails too, exit 6."""
    log = lambda m: print(f"[{prog}] {m}", flush=True)
    mods = _load()
    t0 = time.monotonic()
    s = Session(mods, a.serial, part, log)
    try:
        dev = s.device_id()
        if dev != part.device_id:
            raise Fail(FAILED, f"Device ID 0x{dev:04X} is not {part.name} (0x{part.device_id:04X}): nothing was written")
        log(f"target {part.name} (Device Id 0x{dev:04X}) on nEDBG {a.serial}")
        rc = body(s, log)
    except Exception as e:
        err = e if isinstance(e, Fail) else Fail(FAILED, f"{type(e).__name__}: {e}")
        if s.in_session:
            try:
                s.release()
            except Exception as e2:
                raise Fail(LEAVE_FAILED, f"{err} -- and the release afterwards failed too ({e2}): "
                                         f"the target may be held in reset; replug the Curiosity Nano USB")
        raise err
    finally:
        s.close()
    log(f"done in {time.monotonic() - t0:.1f} s")
    return rc


def flash_main(argv):
    ap = _parser("flash_nedbg", True)
    a, part = _parse(ap, argv, True)
    if a.list:
        return _list(_load()[0])
    if not os.path.isfile(a.hex):
        raise Fail(NOT_FOUND, f"HEX not found: {a.hex}")
    try:
        ih, fsign = hexprep.prepare(a.hex, part)
    except ValueError as e:
        raise Fail(FAILED, str(e))
    how = {"added": "not in the HEX: factory value added", "kept": "factory value in the HEX"}[fsign]
    if a.dry_run:
        print(f"[flash_nedbg] dry run: {part.name} (Device Id 0x{part.device_id:04X}) on nEDBG {a.serial}, "
              f"HEX {a.hex}, FSIGN PC 0x{part.fsign_pc:06X} = {part.fsign_factory:06X} ({how}), "
              f"DFP scripts {part.scripts}; erase + write + verify"
              f"{' + reset' if a.reset_after_flash else ''}. Nothing sent.")
        return OK
    fd, tmp = tempfile.mkstemp(suffix=".hex", prefix="nedbg_")
    os.close(fd)
    try:
        ih.write_hex_file(tmp)

        def body(s, log):
            if a.backup_before:
                t = time.monotonic()
                s.write_hex_file(a.backup_before, s.b.read_memory("flash"))
                log(f"backup -> {a.backup_before} ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            s.b.erase()
            log(f"bulk erase ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            s.b.write_hex_to_target(tmp)
            log(f"write ({time.monotonic() - t:.1f} s); FSIGN {how}")
            t = time.monotonic()
            if not s.b.verify_hex(tmp):
                raise Fail(FAILED, "verify FAILED")
            log(f"verify PASS ({time.monotonic() - t:.1f} s)")
            base = part.fsign_hex & ~0xF  # one aligned 16-byte read (4 words)
            data = s.b.read_memory("flash", base, 16)[0].data
            got = hexprep.word_at(data, part.fsign_hex - base)
            if got != part.fsign_factory:
                raise Fail(FAILED, f"FSIGN read back {got:06X}, not the factory {part.fsign_factory:06X}: "
                                   f"the chip will not boot; flash again")
            log(f"FSIGN {got:06X} (factory)")
            if a.reset_after_flash:
                _release(s, log)
            return OK

        return _run("flash_nedbg", a, part, body)
    finally:
        os.remove(tmp)


def _release(s, log):
    try:
        s.release()
    except Exception as e:
        raise Fail(LEAVE_FAILED, f"reset / release failed ({e}): the target may be held in reset; "
                                 f"replug the Curiosity Nano USB")
    log("reset released")


def reset_main(argv):
    ap = _parser("reset_nedbg", False)
    a, part = _parse(ap, argv, False)
    if a.list:
        return _list(_load()[0])
    if a.dry_run:
        print(f"[reset_nedbg] dry run: would reset {part.name} on nEDBG {a.serial} (Device ID checked first). "
              f"Nothing sent.")
        return OK

    def body(s, log):
        _release(s, log)
        return OK

    return _run("reset_nedbg", a, part, body)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    tools = {"flash": flash_main, "reset": reset_main}
    if not argv or argv[0] not in tools:
        print("usage: nedbg_cli.py {flash|reset} [options]   (see --help of each)", file=sys.stderr)
        return USAGE_ERR
    verbose = "--verbose" in argv
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(name)s: %(message)s")
    try:
        return tools[argv[0]](argv[1:])
    except Fail as e:
        if str(e):
            print(str(e), file=sys.stderr)
        return e.code
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return UNEXPECTED
    except Exception as e:  # pragma: no cover - the last line of defence
        print(f"unexpected {type(e).__name__}: {e}", file=sys.stderr)
        return UNEXPECTED
