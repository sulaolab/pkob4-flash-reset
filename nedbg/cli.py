"""Command-line front ends of the nEDBG tool (same option style and exit codes as flash_pkob4).

  flash_nedbg  --serial SN --device D --hex F [--reset-after-flash] [--backup-before OUT] [--dry-run]
               [--allow-untested-pymcuprog]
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

Tested with pymcuprog 3.19.4.61 / pyedbglib 2.24.2.18 (pinned in requirements-nedbg.txt). flash
refuses another version (exit 1) unless --allow-untested-pymcuprog is given; reset only warns. The
pymcuprog / pyedbglib versions, the DFP and the source of the device info are printed at the start
of every operation.

flash: Device ID check -> (backup) -> bulk erase -> write -> verify -> FSIGN read-back
(-> reset). The FSIGN factory value is added to a temporary copy of the image when the HEX does not
carry it (the given HEX is never changed; --backup-before may not name it). See parts.py / hexprep.py.
dsPIC33AK (no FSIGN): Device ID check -> configuration-word read (the target must be in Single Boot:
FBOOT / FBOOTBKUP erased) -> (backup of the flash and the configuration words, read back from the file
and compared) -> bulk erase -> write -> verify (the HEX's configuration words included) ->
configuration-word read-back (-> reset). Every read of a whole memory must come back as one segment of
its full size, or nothing more is done (pymcuprog does not check the length the DFP script returns).
The configuration words are written from the HEX as they are; the read-back compares each one the HEX
writes and names any other one that is not blank (named only: nothing is done about it).

Session lifecycle: connect -> start session -> work -> (reset pulse on error) -> end session ->
disconnect. Every cleanup step is attempted even when an earlier one failed, a cleanup failure never
hides the original error, and a session that started only partly is stopped too. Whether the cleanup
worked and what is in the flash are reported separately: after an error past the erase the old
firmware is GONE, whatever the cleanup did. The tool never checks that the firmware starts: look at
the console for that.

exit codes (as flash_pkob4)
  0 ok
  1 invalid arguments, a part that is not supported, an untested pymcuprog (flash)
  2 not found: nEDBG serial, HEX file, DFP (.PIC / scripts), pymcuprog (pip install -r requirements-nedbg.txt)
  3 operation failed: Device ID mismatch, HEX refused (range / FSIGN), DFP / device info not as
    verified, erase / write / verify failure, FSIGN read-back not factory (dsPIC33AK: a configuration
    word read back not as the HEX wrote it, or the read-back failed), pymcuprog error
  5 unexpected exception (or interrupted)
  6 the target may have been left held in reset / in programming mode: the reset release, the end of
    the session or the stop of a partly started session failed, either after the operation succeeded
    or while an error was being handled (the message then quotes that error first). Also when a USB
    step did not come back within its limit (see STEP_LIMIT): the process is then ended at once so
    that the USB handle closes, without the usual cleanup. Replug the Curiosity Nano USB.

USB steps that do not come back: pyedbglib can wait on the nEDBG with no end (seen once on EV08P02A,
2026-12-07: more than 7 minutes after the backup, cause unknown). Python cannot interrupt a thread that
is blocked in hidapi, so a watchdog thread ends the whole process (exit 6) when one step -- the USB
enumeration (also for --list), connect, Device ID, backup, erase, write, verify, FSIGN read-back, reset,
cleanup -- takes longer than its limit. The message names the step, its limit and what is in the flash
at that point. When an error is being handled (reset pulse, cleanup), that error is logged (stdout,
flushed) before the handling starts, and the watchdog message quotes it too, so a hang there does not
lose it. A dry run (--dry-run without --list) starts no watchdog and touches no USB.
Not covered (by design, for now): a hang in native code that keeps the Python GIL stops the watchdog
thread too (the process then hangs as before: end it by PID); after an exit 6 the temporary HEX
(nedbg_*.hex in the temp directory) is left behind, the --backup-before file may be missing, partly
written or an older file of that name (do not use it), and the target's reset / programming state is
not known (replug).
"""
import argparse
import contextlib
import logging
import os
import sys
import tempfile
import threading
import time

from . import hexprep, parts

OK, USAGE_ERR, NOT_FOUND, FAILED, UNEXPECTED, LEAVE_FAILED = 0, 1, 2, 3, 5, 6
TOOL_NAME = "nedbg"
TESTED = {"pymcuprog": "3.19.4.61", "pyedbglib": "2.24.2.18"}
# flash_pkob4 / reset_pkob4 options this tool does not have: refused by name (exit 1), not ignored.
PKOB4_ONLY = ("--fast", "--debug", "--retry", "--probe", "--probe-all",
              "--timeout", "--warm-timeout", "--cold-timeout", "--reset-device")
HELD = "the target may be held in reset / in programming mode; replug the Curiosity Nano USB"

# What is in the flash, by how far flash got (Session.state). Reported apart from the cleanup.
FLASH_STATE = {
    "untouched": "flash: not changed (nothing was erased)",
    "erasing": "flash: UNKNOWN -- the erase did not finish; the flash may be erased in part or in whole, so "
               "do not count on the old firmware. Flash again",
    "erased": "flash: ERASED -- the old firmware is gone and the image is incomplete; the chip will not "
              "start. Flash again",
    "written": "flash: ERASED and rewritten but NOT verified -- the old firmware is gone; do not trust the "
               "image. Flash again",
    "verified": "flash: new image written and verified, but FSIGN could not be read back -- whether the chip "
                "starts is not known. Flash again",
    "fsign_bad": "flash: new image written and verified, but FSIGN is not the factory value -- the chip "
                 "will not start. Flash again",
    "good": "flash: new image written, verified, FSIGN factory",
    # dsPIC33AK (no FSIGN; its configuration words are part of the HEX and of the verify)
    "ak_verified": "flash: new image written and verified (its configuration words included), but the "
                   "configuration words could not be read back -- the words outside the HEX are not known",
    "ak_cfg_bad": "flash: new image written and verified, but the configuration words did not read back right (a "
                  "word not as the HEX wrote it, or FBOOT / FBOOTBKUP not erased = not Single Boot) -- do not trust "
                  "the image. Flash again; a target left out of Single Boot is refused by this tool before the "
                  "erase, so use drag-and-drop or MPLAB X for it",
    "ak_good": "flash: new image written, verified, configuration words read back as the HEX wrote them",
}


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


# Seconds one USB step may take before the watchdog ends the process (exit 6). "long" is for the steps
# that move the whole flash (backup, write, verify: 13-36 s each on EV08P02A), "short" for the rest
# (connect 2-3 s, erase about 1 s). Both are far above what was measured, so that a slow USB hub is
# not cut off; they exist to end a hang, not to time the board.
STEP_LIMIT = {"short": 60.0, "long": 300.0}


def _hard_exit(code, msg):
    """End the process now: the thread that waits on USB cannot be interrupted, and the process exit is
    what closes the HID handle. (A seam for the tests.)"""
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    finally:
        os._exit(code)


class Watchdog:
    """One daemon thread for one operation. `with wd.step(name, kind):` arms it for that step; when the
    step is still running after STEP_LIMIT[kind] seconds, _hard_exit(6, ...) is called once. note() gives
    what is in the flash at that moment (or None). `cause` is the error being handled, if any: the
    message quotes it. target=False is a step before any target contact (the USB enumeration)."""

    def __init__(self, prog, note=lambda: None):
        self.prog, self.note = prog, note
        self.cause = None
        self._cv = threading.Condition()
        self._step = None  # (name, limit, deadline, target)
        self._closed = False
        self._thread = threading.Thread(target=self._watch, name="nedbg-watchdog", daemon=True)
        self._thread.start()

    @contextlib.contextmanager
    def step(self, name, kind="short", target=True):
        limit = STEP_LIMIT[kind]
        with self._cv:
            outer = self._step
            self._step = (name, limit, time.monotonic() + limit, target)
            self._cv.notify()
        try:
            yield
        finally:
            with self._cv:
                self._step = outer
                self._cv.notify()

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify()
        self._thread.join(5)

    def _watch(self):
        with self._cv:
            while not self._closed:
                if self._step is None:
                    self._cv.wait()
                    continue
                name, limit, deadline, target = self._step
                left = deadline - time.monotonic()
                if left > 0:
                    self._cv.wait(left)
                    continue
                bits = [f"{self.prog}: {name} did not finish within {limit:g} s (the nEDBG does not answer on "
                        f"USB): the process ends now so that the USB handle closes; no cleanup was done"]
                if self.cause:
                    bits.append(f"this was while handling the original error: {self.cause}")
                note = self.note()
                if note:
                    bits.append(note)
                bits.append(HELD if target else
                            "the target was not contacted; replug the Curiosity Nano USB")
                _hard_exit(LEAVE_FAILED, "; ".join(bits))
                return


def _parser(prog, flash):
    ap = argparse.ArgumentParser(prog=prog, allow_abbrev=False)
    ap.add_argument("--serial", help="nEDBG USB serial (in full)")
    ap.add_argument("--device", help="part: dsPIC33CK256MC005 or dsPIC33AK512MPS506 (required except for --list)")
    ap.add_argument("--list", action="store_true", help="list connected nEDBG serials (no target contact)")
    ap.add_argument("--dry-run", action="store_true", help="check everything that needs no USB, then stop")
    ap.add_argument("--verbose", action="store_true", help="pymcuprog log at INFO")
    if flash:
        ap.add_argument("--hex", help="HEX to program")
        ap.add_argument("--reset-after-flash", action="store_true", help="reset the target after a verified write")
        ap.add_argument("--backup-before", metavar="OUT_HEX", help="read the whole flash into OUT_HEX first")
        ap.add_argument("--allow-untested-pymcuprog", action="store_true",
                        help=f"write with a pymcuprog / pyedbglib other than the tested "
                             f"{' / '.join(TESTED.values())}")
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
            got[pkg] = None
    return got


def _check_versions(prog, refuse, dry_run):
    """{pkg: version}. Not installed: exit 2 (a dry run only notes it). Untested: exit 1 when `refuse`
    (flash without --allow-untested-pymcuprog), else a warning."""
    vers = _versions()
    missing = [k for k, v in vers.items() if v is None]
    if missing and not dry_run:
        raise Fail(NOT_FOUND, f"{prog}: {', '.join(missing)} not installed: "
                              f"python -m pip install -r requirements-nedbg.txt")
    off = [f"{k} {v} (tested {TESTED[k]})" for k, v in vers.items() if v is not None and v != TESTED[k]]
    if off and refuse:
        raise Fail(USAGE_ERR, f"{prog}: untested {', '.join(off)}: refused before USB. Install the pinned "
                              f"versions (python -m pip install -r requirements-nedbg.txt) or pass "
                              f"--allow-untested-pymcuprog")
    if off:
        print(f"warning: untested {', '.join(off)}", file=sys.stderr)
    return vers


def _same_file(a, b):
    """True when paths a and b name the same file (relative / absolute, case on Windows, links)."""
    norm = lambda p: os.path.normcase(os.path.realpath(os.path.abspath(p)))
    if norm(a) == norm(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _tools(Backend):
    return [(t.serial_number or "", t.product_string or "") for t in Backend.get_available_hid_tools("", TOOL_NAME)]


def _list(prog, Backend):
    wd = Watchdog(prog)
    try:
        with wd.step("USB enumeration (--list)", target=False):
            tools = _tools(Backend)
    finally:
        wd.close()
    if not tools:
        raise Fail(FAILED, "no nEDBG connected")
    for sn, prod in tools:
        print(f"{sn}   {prod}")
    return OK


class Session:
    """One pymcuprog session on one nEDBG.

    __init__ only checks (serial, device info) and opens nothing. open() connects and starts the
    session. release() is the reset pulse (hold, 0.1 s, release; pymcuprog ends the session after a
    release). cleanup() takes down whatever is up -- a whole session, a partly started one, the tool
    connection -- attempting every step, and returns the failures instead of raising. Where pymcuprog
    keeps its own state (Backend.session_active / connected_to_tool) that is what is believed.
    `state` is how far a flash got (see FLASH_STATE)."""

    def __init__(self, mods, serial, part, log, vers):
        Backend, self.SessionConfig, self.Conn, self.write_hex_file = mods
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
        log(", ".join(f"{k} {v}" for k, v in vers.items()) + f"; DFP {part.dfp}; device info: {source}")
        self.serial, self.part, self.log = serial, part, log
        self.b = Backend()
        self._connected = self._active = self._started = self._start_done = self._opened = False
        self.state = None

    def _flag(self, name, own):
        v = getattr(self.b, name, None)
        return v if isinstance(v, bool) else own

    @property
    def connected(self):
        return self._flag("connected_to_tool", self._connected)

    @property
    def active(self):
        return self._flag("session_active", self._active)

    def open(self):
        self._opened = True
        try:
            self.b.connect_to_tool(self.Conn(serialnumber=self.serial, tool_name=TOOL_NAME))
        except Exception as e:  # the HID handle may be open all the same: cleanup() closes it
            raise Fail(NOT_FOUND, f"could not open nEDBG {self.serial}: {type(e).__name__}: {e}")
        self._connected = True
        cfg = self.SessionConfig(self.part.name)
        cfg.packpath = self.part.scripts
        self._started = True
        try:
            self.b.start_session(cfg)
        except Exception as e:
            raise Fail(FAILED, f"start session failed: {type(e).__name__}: {e}")
        self._start_done = True  # from here on pymcuprog's end_session (or release) takes the session down
        self._active = True

    def device_id(self):
        return int.from_bytes(bytes(self.b.read_device_id())[:2], "little")

    def release(self):
        self.b.hold_in_reset()
        time.sleep(0.1)
        self.b.release_from_reset()  # pymcuprog ends the session after this
        self._active = False

    def cleanup(self):
        """[(step, severe, error)] of the cleanup steps that failed. severe = the target may be held."""
        failed = []
        if self.active:
            try:
                self.b.end_session()
            except Exception as e:
                failed.append(("end session", True, e))
        elif self._started and not self._start_done and getattr(self.b, "session_active", None) is False \
                and getattr(getattr(self.b, "programmer", None), "device_model", None) is not None:
            # start_session raised once the device model existed: it may have entered programming mode.
            # Never after a session that did start: its end_session / release already stopped the model,
            # which pymcuprog leaves in place, and a second stop() must not be sent.
            try:
                self.b.programmer.stop()
            except Exception as e:
                failed.append(("stop the partly started session", True, e))
        self._active = False
        if self.connected:
            try:
                self.b.disconnect_from_tool()
            except Exception as e:
                failed.append(("disconnect", False, e))
        self._connected = False
        tr = getattr(self.b, "transport", None)
        if self._opened and getattr(tr, "connected", None) is True:
            # connect_to_tool failed after the HID device was opened, or disconnect stopped half way:
            # pymcuprog then no longer counts it as connected, but pyedbglib still holds the handle
            try:
                tr.disconnect()
            except Exception as e:
                failed.append(("close the USB handle", False, e))
        return failed


def _run(prog, a, part, body, vers, state=None):
    """Check, open, run body(session, log), clean up; see the module docstring for what is reported."""
    log = lambda m: print(f"[{prog}] {m}", flush=True)
    mods = _load()
    t0 = time.monotonic()
    made = []  # the Session once made: the watchdog's flash note follows its state
    wd = Watchdog(prog, lambda: FLASH_STATE.get(made[0].state if made else state))
    try:
        with wd.step(f"USB enumeration (finding nEDBG {a.serial})", target=False):
            s = Session(mods, a.serial, part, log, vers)  # checks only: nothing is open if this raises
        s.state, s.wd = state, wd
        made.append(s)
        return _run_session(s, a, part, body, log, t0)
    finally:
        wd.close()


def _run_session(s, a, part, body, log, t0):
    err, rc, pulse = None, None, None
    try:
        with s.wd.step("connect / start session"):
            s.open()
        with s.wd.step("Device ID read"):
            dev = s.device_id()
        if dev != part.device_id:
            raise Fail(FAILED, f"Device ID 0x{dev:04X} is not {part.name} (0x{part.device_id:04X}): nothing was written")
        log(f"target {part.name} (Device Id 0x{dev:04X}) on nEDBG {a.serial}")
        rc = body(s, log)
    except BaseException as e:  # noqa: B902 -- KeyboardInterrupt too: the cleanup must still run
        err = e if isinstance(e, Fail) else Fail(UNEXPECTED, "interrupted") if isinstance(e, KeyboardInterrupt) \
            else Fail(FAILED, f"{type(e).__name__}: {e}")
        # kept before the reset pulse / cleanup: if one of them hangs, the watchdog's exit must not lose the
        # error that started it. The watchdog message quotes it, and the log line (stdout, flushed) has it
        # already; the final message on stderr is unchanged and repeats it with the cleanup results.
        s.wd.cause = str(err)
        try:
            log(f"error: {err}; cleaning up")
        except (OSError, ValueError):  # a closed stdout / broken pipe: the diagnostic must not skip the cleanup
            pass
        if err.code != LEAVE_FAILED and s.active:  # let the target run again (the old image, if still there)
            try:
                with s.wd.step("reset pulse after the error"):
                    s.release()
                pulse = "reset pulse sent after the error"
            except Exception as e2:
                pulse = e2
    with s.wd.step("cleanup (end session / disconnect)"):
        cleanup = s.cleanup()
    severe = [f"{step} failed ({type(e).__name__}: {e})" for step, sev, e in cleanup if sev]
    minor = [f"{step} failed ({type(e).__name__}: {e})" for step, sev, e in cleanup if not sev]
    flash_note = FLASH_STATE.get(s.state)
    if err is None:
        if severe:
            done = "the operation succeeded" + (f" ({flash_note})" if flash_note else "")
            raise Fail(LEAVE_FAILED, "; ".join([done] + [f"cleanup: {x}" for x in severe + minor] + [HELD]))
        for x in minor:
            print(f"warning: cleanup: {x} (the process exit closes the USB handle)", file=sys.stderr)
        log(f"done in {time.monotonic() - t0:.1f} s")
        return rc
    code, parts_ = err.code, [str(err)]
    if isinstance(pulse, Exception):
        code = LEAVE_FAILED
        parts_.append(f"cleanup: the reset pulse after the error failed too ({type(pulse).__name__}: {pulse})")
    elif pulse:
        parts_.append(f"cleanup: {pulse} (this does not mean the firmware starts)")
    if severe:
        code = LEAVE_FAILED
    parts_ += [f"cleanup: {x}" for x in severe + minor]
    if code == LEAVE_FAILED and HELD not in str(err):
        parts_.append(HELD)
    if flash_note:
        parts_.append(flash_note)
    raise Fail(code, "; ".join(parts_))


def flash_main(argv):
    ap = _parser("flash_nedbg", True)
    a, part = _parse(ap, argv, True)
    if a.list:
        return _list(ap.prog, _load()[0])
    if a.backup_before and _same_file(a.hex, a.backup_before):
        raise Fail(USAGE_ERR, f"flash_nedbg: --backup-before {a.backup_before} is the --hex file itself: it would be "
                              f"overwritten by the read-back; refused, nothing was done")
    if not os.path.isfile(a.hex):
        raise Fail(NOT_FOUND, f"HEX not found: {a.hex}")
    try:
        ih, fsign = hexprep.prepare(a.hex, part)
    except ValueError as e:
        raise Fail(FAILED, str(e))
    vers = _check_versions("flash_nedbg", not a.allow_untested_pymcuprog, a.dry_run)
    if part.family == "ak":
        return _flash_ak(a, part, ih, fsign, vers)
    how = {"added": "not in the HEX: factory value added", "kept": "factory value in the HEX"}[fsign]
    if a.dry_run:
        print(f"[flash_nedbg] dry run: {part.name} (Device Id 0x{part.device_id:04X}) on nEDBG {a.serial}, "
              f"HEX {a.hex}, FSIGN PC 0x{part.fsign_pc:06X} = {part.fsign_factory:06X} ({how}), "
              f"DFP {part.dfp} scripts {part.scripts}; "
              + ", ".join(f"{k} {v or 'NOT INSTALLED'}" for k, v in vers.items())
              + f"; erase + write + verify{' + reset' if a.reset_after_flash else ''}. Nothing sent.")
        return OK
    fd, tmp = tempfile.mkstemp(suffix=".hex", prefix="nedbg_")
    os.close(fd)
    try:
        ih.write_hex_file(tmp)

        def body(s, log):
            if a.backup_before:
                t = time.monotonic()
                with s.wd.step("backup read", "long"):
                    s.write_hex_file(a.backup_before, s.b.read_memory("flash"))
                log(f"backup -> {a.backup_before} ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            s.state = "erasing"
            with s.wd.step("bulk erase"):
                s.b.erase()
            s.state = "erased"
            log(f"bulk erase ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            with s.wd.step("write", "long"):
                s.b.write_hex_to_target(tmp)
            s.state = "written"
            log(f"write ({time.monotonic() - t:.1f} s); FSIGN {how}")
            t = time.monotonic()
            with s.wd.step("verify", "long"):
                same = s.b.verify_hex(tmp)
            if not same:
                raise Fail(FAILED, "verify FAILED")
            s.state = "verified"
            log(f"verify PASS ({time.monotonic() - t:.1f} s)")
            base = part.fsign_hex & ~0xF  # one aligned 16-byte read (4 words)
            try:
                with s.wd.step("FSIGN read-back"):
                    data = s.b.read_memory("flash", base, 16)[0].data
                got = hexprep.word_at(data, part.fsign_hex - base)
            except Exception as e:
                raise Fail(FAILED, f"FSIGN read-back FAILED ({type(e).__name__}: {e}): FSIGN not known")
            if got != part.fsign_factory:
                s.state = "fsign_bad"
                raise Fail(FAILED, f"FSIGN read back {got:06X}, not the factory {part.fsign_factory:06X}")
            s.state = "good"
            log(f"FSIGN {got:06X} (factory)")
            if a.reset_after_flash:
                _release(s, log)
            return OK

        return _run("flash_nedbg", a, part, body, vers, state="untouched")
    finally:
        os.remove(tmp)


def _flash_ak(a, part, ih, cfg, vers):
    """flash of a dsPIC33AK: cfg = {byte address: value} of the configuration words the HEX writes."""
    show = lambda words: ", ".join(f"0x{ad:06X}={v:08X}" for ad, v in sorted(words.items())) or "none"
    if a.dry_run:
        print(f"[flash_nedbg] dry run: {part.name} (Device Id 0x{part.device_id:04X}) on nEDBG {a.serial}, "
              f"HEX {a.hex}, configuration words in the HEX (written as they are): {show(cfg)}, "
              f"DFP {part.dfp} scripts {part.scripts}; "
              + ", ".join(f"{k} {v or 'NOT INSTALLED'}" for k, v in vers.items())
              + f"; configuration read (Single Boot check) + {'backup + ' if a.backup_before else ''}erase + write + "
                f"verify + configuration read-back{' + reset' if a.reset_after_flash else ''}. Nothing sent.")
        return OK
    fd, tmp = tempfile.mkstemp(suffix=".hex", prefix="nedbg_")
    os.close(fd)
    try:
        ih.write_hex_file(tmp)

        def body(s, log):
            t = time.monotonic()
            try:
                cfg_seg = _ak_read(s, part, "config_words", "configuration read (before the erase)")
            except Exception as e:
                raise Fail(FAILED, f"configuration read before the erase FAILED ({type(e).__name__}: {e})")
            boot = hexprep.ak_boot_problems(hexprep.ak_words(cfg_seg.data, part.cfg_begin_byte), part)
            if boot:
                raise Fail(FAILED, f"the target is not in Single Boot mode: {'; '.join(boot)}. In a dual-partition "
                                   f"mode its second partition (flash 0xC00000, configuration words 0x7FB000 in "
                                   f"{part.dfp}) lies outside what this tool backs up, writes and checks: not "
                                   f"supported (use drag-and-drop or MPLAB X); {hexprep.AK_SINGLE_BOOT}")
            log(f"configuration read ({time.monotonic() - t:.1f} s): FBOOT / FBOOTBKUP erased (Single Boot)")
            if a.backup_before:
                t = time.monotonic()
                fl_lo, fl_n = hexprep.ak_memory(part, "flash")
                cfg_lo, cfg_n = hexprep.ak_memory(part, "config_words")
                try:
                    fl_seg = _ak_read(s, part, "flash", "backup read", "long")
                    s.write_hex_file(a.backup_before, [fl_seg, cfg_seg])
                    n = hexprep.ak_check_backup(a.backup_before, [(fl_lo, fl_seg.data), (cfg_lo, cfg_seg.data)])
                except Exception as e:
                    raise Fail(FAILED, f"backup FAILED ({type(e).__name__}: {e}); do not use {a.backup_before}")
                log(f"backup (flash 0x{fl_lo:X}-0x{fl_lo + fl_n - 1:X} + configuration words 0x{cfg_lo:X}-"
                    f"0x{cfg_lo + cfg_n - 1:X}, {n} bytes, read back from the file and compared) -> "
                    f"{a.backup_before} ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            s.state = "erasing"
            with s.wd.step("bulk erase"):
                s.b.erase()
            s.state = "erased"
            log(f"bulk erase ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            with s.wd.step("write", "long"):
                s.b.write_hex_to_target(tmp)
            s.state = "written"
            log(f"write ({time.monotonic() - t:.1f} s)")
            t = time.monotonic()
            with s.wd.step("verify", "long"):
                same = s.b.verify_hex(tmp)
            if not same:
                raise Fail(FAILED, "verify FAILED")
            s.state = "ak_verified"
            log(f"verify PASS ({time.monotonic() - t:.1f} s)")
            try:
                back = hexprep.ak_words(_ak_read(s, part, "config_words", "configuration read-back").data,
                                        part.cfg_begin_byte)
            except Exception as e:
                raise Fail(FAILED, f"configuration read-back FAILED ({type(e).__name__}: {e})")
            bad = {ad: v for ad, v in cfg.items() if back.get(ad) != v}
            if bad:
                s.state = "ak_cfg_bad"
                raise Fail(FAILED, "configuration word(s) read back not as the HEX wrote them: " + ", ".join(
                    f"0x{ad:06X} HEX {v:08X} read " + (f"{back[ad]:08X}" if ad in back else "nothing")
                    for ad, v in sorted(bad.items())))
            # FBOOT / FBOOTBKUP must read back erased also when the HEX does not hold them: a target left in
            # a dual-partition mode is not what this tool wrote, so it is not a warning (exit 3).
            boot = hexprep.ak_boot_problems(back, part)
            if boot:
                s.state = "ak_cfg_bad"
                raise Fail(FAILED, f"after programming, the target is not in Single Boot mode: {'; '.join(boot)}; "
                                   f"{hexprep.AK_SINGLE_BOOT}")
            other = {ad: v for ad, v in back.items() if ad not in cfg and v != 0xFFFFFFFF}
            s.state = "ak_good"
            log(f"configuration read-back: {show(cfg)} as written; "
                + (f"not in the HEX and not blank: {show(other)}" if other else "every other word blank"))
            if other:
                print(f"warning: configuration word(s) not in the HEX and not blank after the erase: {show(other)}",
                      file=sys.stderr)
            if a.reset_after_flash:
                _release(s, log)
            return OK

        return _run("flash_nedbg", a, part, body, vers, state="untouched")
    finally:
        os.remove(tmp)


def _ak_read(s, part, name, step, kind="short"):
    """The whole dsPIC33AK memory `name` (pymcuprog read_memory, watched as `step`), as its one segment.
    pymcuprog returns what the DFP script read without checking its length, so anything but exactly one
    segment of this memory (name, address, HEX address and size as in hexprep.ak_memory) holding exactly
    its size in bytes is refused (ValueError)."""
    with s.wd.step(step, kind):
        got = s.b.read_memory(name)
    lo, size = hexprep.ak_memory(part, name)
    if len(got) != 1:
        raise ValueError(f"pymcuprog returned {len(got)} segments of {name}, not 1")
    seg = got[0]
    info = seg.memory_info if isinstance(seg.memory_info, dict) else {}
    where = tuple(info.get(k) for k in ("name", "address", "hexfile_address", "size"))
    if where != (name, lo, lo, size):
        raise ValueError(f"the {name} segment is name / address / HEX address / size {where}, not "
                         f"{(name, lo, lo, size)}")
    if len(seg.data) != size:
        raise ValueError(f"{len(seg.data)} bytes of {name} read (0x{len(seg.data):X}), not 0x{size:X} from 0x{lo:X}")
    return seg


def _release(s, log):
    try:
        with s.wd.step("reset / release"):
            s.release()
    except Exception as e:
        raise Fail(LEAVE_FAILED, f"reset / release failed ({type(e).__name__}: {e}): {HELD}")
    log("reset released (the tool does not check that the firmware starts: see the console)")


def reset_main(argv):
    ap = _parser("reset_nedbg", False)
    a, part = _parse(ap, argv, False)
    if a.list:
        return _list(ap.prog, _load()[0])
    vers = _check_versions("reset_nedbg", False, a.dry_run)
    if a.dry_run:
        print(f"[reset_nedbg] dry run: would reset {part.name} on nEDBG {a.serial} (Device ID checked first). "
              f"Nothing sent.")
        return OK

    def body(s, log):
        _release(s, log)
        return OK

    return _run("reset_nedbg", a, part, body, vers)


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
