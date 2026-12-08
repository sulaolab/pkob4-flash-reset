# pkob4 (Python) -- Java-free flash / reset / UDID for dsPIC33AK Curiosity boards

(Curiosity Nano boards, which have an nEDBG: see [`flash_nedbg` / `reset_nedbg`](#nedbg-curiosity-nano-flash_nedbg--reset_nedbg).)

Drop-in replacement for the retired `flash_pkob4.exe` / `reset_pkob4.exe` / `read_udid_pkob4.exe`
(35 MB each, which drove MPLAB X `mdb` / `ipecmdboost` Java). This version talks to the PKOB4
directly over USB (GEN4 protocol, WinUSB via libusb). No Java and no MPLAB X tool process is started.
The old C# wrappers were removed; they remain in the git history (last present in `d100618`).

The quickest ready-to-use setup is the `dspic33ak-hal-starter`
[`buildtools/`](https://github.com/sulaolab/dspic33ak-hal-starter/tree/main/buildtools) directory: it vendors this
tool (`buildtools/_flash_reset_tools/`, kept identical with `vendor_sync.py --check`) and its `flashauto.ps1` runs
build output -> flash -> reset by PKOB4 serial.

## Requirements
- Windows, Python 3.10+, `python -m pip install -r requirements.txt` (pyusb, libusb-package, intelhex)
- MPLAB X installed as before: the GEN4 scripts are read **at run time** from the installed
  PKOB4 tool pack (`PKOB4_TP/<ver>/firmware/scripts.xml`) and the memory map from the installed
  dsPIC33AK DFPs. First run extracts them (~12 s) into `%LOCALAPPDATA%\pkob4tool`.
  Nothing Microchip-authored is shipped here.

## Usage (same options and exit codes as the old exes)
```powershell
.\flash_pkob4.cmd --serial <SN> --hex <file.hex> [--reset-after-flash] [--fast] [--backup-before OUT.hex]
.\flash_pkob4.cmd --serial <SN> --hex <debug-build.hex> --debug   # BKBUG=0, then attach + run (see "Debugger")
.\reset_pkob4.cmd --serial <SN>
.\read_udid_pkob4.cmd --serial <SN>                 # UDID1..4, UDID128, Serial:, Device:
.\reset_pkob4.cmd --list                            # USB enumeration only
.\reset_pkob4.cmd --list --probe --serial <SN>[,<SN>]   # identify by Device ID (RESETS those boards)
```
From bash use the extension-less `flash_pkob4` / `reset_pkob4` / `read_udid_pkob4`.
`--device` is optional for dsPIC33AK: the chip is always identified from its Device ID (see "Device type" below).
**dsPIC33CK needs `--device`** (any CK part name), because it selects the family before the target is touched (see "dsPIC33CK").
Ignored legacy options: `--timeout --warm-timeout --cold-timeout --reset-device`.
Any other option is refused (exit 1, nothing is done) -- including the removed Java options `--check-java --shutdown-boost --clean-java`, so an old caller fails loudly instead of resetting a board.
Abbreviations are refused too (`--verb` for `--verbose`, `--fas` for `--fast`): spell every option out.

| exit | meaning |
|---|---|
| 0 | ok |
| 1 | invalid arguments (incl. `--probe` without `--serial`, and a negative or non-numeric `--retry`) |
| 2 | not found: PKOB4 serial, HEX file, MPLAB packs (scripts.xml / DFP), Python package |
| 3 | operation failed: no PKOB4 connected for `--list`, device mismatch, HEX outside the chip's memory map, erase/verify failure, script error, every probe failed |
| 5 | unexpected exception |
| 6 | the target may have been left held in reset: ExitTMOD / MCLR release failed, either after the operation succeeded or while an error was being handled (the message then quotes that original error). Not retried; replug or power-cycle. For `read_udid_pkob4` the UDID is still printed. For `--probe`, one board that could not be released gives exit 6 even if the others read fine |
| 7 | `flash --debug` only: programmed and verified, but the debug attach / run after it failed. Not retried |

Default `--retry`: flash 0, reset 1, udid 1 (as before). A failed attempt after ICSP entry always leaves
ICSP and releases the target, and a failed data transfer ends the GEN4 session, before the error is reported.
This includes a lost `EnterTMOD_LV` or `HoldMCLR` reply (the PKOB4 may have executed it although the answer never
arrived, so the target may already be in ICSP / held in reset): `ExitTMOD` + MCLR release are still attempted. If that
cleanup fails too, the exit is 6 (not retried) and the message quotes the original error.

## Device type (`--device`)
The PKOB4 does not know which chip is on the DIM (it only knows the base board; its firmware reply, USB strings and
`scripts.xml` carry no target name). The only firmware-independent source is the **Device ID read over ICSP**
(~0.3 s, resets the target); the name is looked up in the installed DFPs. So for dsPIC33AK `--device` is never needed
(dsPIC33CK needs it to select the family, see "dsPIC33CK"):
- `flash_pkob4`: omit it and the detected device is printed (`target dsPIC33AK512MPS512 (...; auto-detected from the Device ID)`).
  Give it (`dsPIC33AK512MPS512` or `33AK512MPS512`, any case) as a **guard**: if the Device ID names another chip the flash is
  refused (exit 3) before anything is erased, and the target is released so the old image keeps running. Use it to stop an image
  built for one chip from going onto a swapped DIM. A name that is not a supported part of the installed tool pack (a typo) is
  refused with exit 1 before the PKOB4 is opened.
- `read_udid_pkob4`: the same optional guard.
- `reset_pkob4`: **`--device` is accepted and not checked.** A reset is an MCLR pulse that needs no device (the old exe needed a
  token only because the Java IPECMDBoost it drove did), so a wrong `-Device` after a DIM swap can no longer fail a reset.

## dsPIC33CK (flash / UDID / probe)
**Verified on one board:** ck-ev97 (dsPIC33CK1024MP710, EV97U97A DIM, single partition), 2026-12-07, tool at 21a763a:
`read_udid_pkob4` and `reset_pkob4 --list --probe` (Device ID 0xA065); full flash with `--backup-before` (EraseChip, 31542
instructions + 15 config words, verify PASS, FSIGN read back 0xFF7FFF) and the board booted (console banner); the backup
flashed back the same way (18 config words); `--fast` (31 pages) after it; every run exit 0; LED checked by eye. The full
flash ran under `java_watch`: no Java process started (the other runs were not watched). The
other dsPIC33CK parts are taken on the identity of their scripts and DFP memory map, not on hardware. Not exercised on
hardware: the refusals (dual-partition FBOOT, bad FSIGN, `--fast` on a chip with a bad FSIGN) -- those are tested against a
fake chip only.

Even `EnterTMOD_LV` and `GetDeviceID` are family scripts, so the family must be known before the first byte goes to
the target. It is taken from the `--device` **name**: `dsPIC33AK...` / `33AK...` = dsPIC33AK, `dsPIC33CK...` / `33CK...` =
dsPIC33CK, any case; no `--device` = dsPIC33AK (as before). Within the family the chip is still identified from its Device ID,
and a `--device` naming another chip of the family is refused as for dsPIC33AK.
- `--device` must name a part of the installed PKOB4 tool pack that has the family's reference scripts (dsPIC33AK: the 150
  parts with dsPIC33AK512MPS512's; dsPIC33CK: the 84 MP / MPS / MPT parts with dsPIC33CK1024MP710's). Any other name -- a typo,
  a part that does not exist, the dsPIC33CK **MC** parts (different `EnterTMOD_LV` / `EraseChip`), a non-AK/CK part -- is
  refused with exit 1 before the PKOB4 is opened. Only if the tool pack cannot be read is the prefix alone used (the
  operation then fails on the missing pack, exit 2). (The EV08P02A, dsPIC33CK256MC005, is an nEDBG board anyway.)
- **Limit:** the name cannot prove the chip's family before the first ICSP script, because asking the chip
  (`EnterTMOD_LV` + `GetDeviceID`) already uses the named family's scripts. A dsPIC33CK name on a dsPIC33AK board (or the reverse)
  sends the other family's ICSP entry; the Device ID check after it then refuses (measured once, CK scripts on a
  dsPIC33AK512MPS512 board: Device ID 0x0000, exit 3, board released and fine afterwards) -- an observation, not a guarantee.
- `flash_pkob4`: **single-partition chips only.** Single or dual partition is the application's choice; this tool only knows the
  single-partition memory map (config words and FSIGN at the top of flash). So before anything is erased it reads the chip's
  FBOOT and refuses a chip in a dual-partition mode (BTMODE != SINGLE; the field and its SINGLE value are read from the DFP,
  a part without FBOOT has one partition), even when the HEX has no FBOOT. Also refused before any erase: a HEX whose FBOOT
  differs from the chip's (changing the mode would need WriteFBOOT), a dual-partition image (data at PC >= 0x400000), and a
  HEX whose FSIGN double-word is not blank / factory.
- FSIGN (the hidden ROM boot flag, PC 0xAFF14 on the CK1024): the full flash uses EraseChip(0), which puts it back to 0xFF7FFF,
  and reads it back after programming. FSIGN in the HEX may be absent, blank or factory (as `--backup-before` saves it): it is
  never written and left out of the HEX verify (its own read-back must give 0xFF7FFF), so a backup flashes back as it is; any
  other value, or a non-blank word next to it in the same double-word, is refused. That neighbour word is verified as usual. `--fast` page-erases program pages only, refuses when the config words differ, and refuses
  a chip whose FSIGN is not factory (a page erase cannot repair it: flash without `--fast`). `--debug` is dsPIC33AK only.
- `read_udid_pkob4`: prints the 5 UDID words. `reset_pkob4 --list --probe --device <CK part>` probes CK boards.

## Debugger (prototype): `pkob4_cli.py dbg`
Stop the running chip and read or write its SFRs and RAM, without `mdb` or Java. Only dsPIC33AK. It was verified on a dsPIC33AK512MPS512
Curiosity board, and the values matched `mdb` (`x /r1xw 0x3188` = `0x80028101`, `0x31A0` = `0x00740081`).
```powershell
python pkob4_cli.py dbg --serial <SN> attach            # RESETS the target; it is left halted at its reset vector
python pkob4_cli.py dbg --serial <SN> run
python pkob4_cli.py dbg --serial <SN> halt pc peek 0x3188 peek 0x4000 4 regs
python pkob4_cli.py dbg --serial <SN> poke 0x4000 0x12345678 run
python pkob4_cli.py dbg --serial <SN> halt until 0x812b40 regs step 3   # run to a hardware breakpoint, then 3 single steps
python pkob4_cli.py dbg --serial <SN> detach            # = run and end
```
- The image must be programmed with **FICD.BKBUG = 0** (0x7F3010 bit 7, the debugger is enabled), as `mdb` programs a debug session.
  `attach` reads FICD and refuses BKBUG=1 (exit 3). Nothing is written in that case and the image runs again.
- `flash --debug` does that: it clears BKBUG in a copy of the HEX (the file is not changed), programs it, then
  attaches and runs, so the board does not look dead. Give it a HEX from a **debug build** (it reserves the DE's RAM
  at 0x4000-0x404F; MPLAB's own debug HEX still has BKBUG=1, MPLAB clears it while programming, as `--debug` does).
  Everything the debug session needs is checked **before any flash erase or write**: the debug scripts, that the device
  is supported, its peripheral-freeze list and FICD in the DFP, the DE file, and the FICD word in the HEX. A refusal
  there releases the target so the old image runs again (exit 2 for missing pack files, 3 otherwise).
  If the attach or run after a verified flash fails, the exit is **7** and the flash is **not retried** (`--retry`
  does not apply): the chip is fine, use `dbg attach` / `dbg run`. If the target could not be released then, it is 6.
  `--debug` does not combine with `--reset-after-flash` or `--fast`.
  An image with BKBUG=0 does **not run on its own after a reset**: the CPU waits at its reset vector for a debugger.
  To run it, use `attach` + `run`, or program a normal image again.
- `attach` checks the debug executive in the test zone (0x7F0000). If it is missing or different, `attach` first
  saves that page to `--backup-dir`, then writes the DE as `mdb` does.
  The DE is the one `RIDE_*.hex` of the installed PKOB4_TP that starts at 0x7F0000.
- The debug session lives in the target. After one `attach`, each later call is a new process and needs no ICSP.
  These calls skip the tool set-up on connect: re-sending it to a running session made a later command hang about 1 time in 10.
- `peek`/`poke`/`pc`/`regs`/`until`/`step` need a halted target. `regs` shows W0-W15, SR and FCR from the DE
  register cache (0x7BFE20). Other non-zero words of that cache are printed raw (not decoded yet).
- `until ADDR [ADDR ...]` sets up to 5 hardware breakpoints (program addresses, e.g. from `xc-dsc-nm`), runs and
  waits for a hit (`--timeout`, default 5 s). No hit: the target is halted and the call fails (exit 3). A halt
  at a PC that is none of the breakpoints is not a hit: `unexpected halt at PC ...` (exit 3, the target stays
  halted there). The breakpoints last for that run only. The register values are the ones the MPLAB X IDE writes (captured 2026-12-06);
  the ones `mdb`'s `break` writes never halted on AK512 and left the PKOB4 hung until it was re-plugged.
- `step [N]` = N single instruction steps, printing the PC after each. A step into a call goes into it.
- Not yet: software or data breakpoints, source-line step / step over, symbols, dsPIC33CK.

## nEDBG (Curiosity Nano): `flash_nedbg` / `reset_nedbg`
Curiosity Nano boards carry an nEDBG, not a PKOB4. For these, `flash_nedbg` / `reset_nedbg` drive the
nEDBG through [pymcuprog](https://pypi.org/project/pymcuprog/) (Microchip, MIT, pip) with the DFP's own
programming scripts. No Java and no MPLAB X tool process.

    python -m pip install -r requirements-nedbg.txt          # pymcuprog, intelhex (separate from requirements.txt)
    flash_nedbg --serial MC020162801RYN000270 --device dsPIC33CK256MC005 --hex app.hex --reset-after-flash
    reset_nedbg --serial MC020162801RYN000270 --device dsPIC33CK256MC005
    flash_nedbg --serial MC020129402AUR000835 --device dsPIC33AK512MPS506 --hex app.hex --backup-before before.hex
    flash_nedbg --list                                         # connected nEDBG serials (no target contact)

- Options: `--serial` (the nEDBG USB serial, in full), `--device` (required), `--hex`, `--reset-after-flash`,
  `--backup-before OUT.hex` (read the whole flash first; it may not name the `--hex` file -- relative / absolute
  path, letter case and links are compared -- or exit 1 before USB), `--dry-run` (check the arguments, the HEX
  and the DFP; nothing is sent), `--allow-untested-pymcuprog`, `--verbose`. No abbreviations; an unknown option is exit 1. The exit codes are the ones above
  (0 / 1 / 2 / 3 / 5 / 6).
- Python: `NEDBG_PYTHON`, else `PKOB4_PYTHON`, else `python`. Install `requirements-nedbg.txt` into a venv of
  its own and point `NEDBG_PYTHON` at it, so that pymcuprog's dependencies never change the PKOB4 tool's
  Python. The PKOB4 tool does not import pymcuprog.
- Versions: pymcuprog 3.19.4.61 / pyedbglib 2.24.2.18 are pinned; they are the versions checked on the
  board. `flash_nedbg` refuses another version (exit 1, before USB) unless `--allow-untested-pymcuprog` is
  given, and then warns; `reset_nedbg` only warns. A missing package is exit 2. Each operation starts by printing the pymcuprog / pyedbglib
  versions, the DFP (folder and version) and where the device info came from.
- Board selection: `--serial` is required and must be the full serial. pyedbglib itself matches a serial
  *suffix*, so the serial must also be the suffix of exactly one connected nEDBG. Otherwise the result is
  exit 1, and nothing is opened. Only the nEDBG's HID interface is used, never its CDC (COM) port, so a
  serial-monitor on the console keeps running. `--list` only enumerates USB HID: no session, no reset.
- PKOB4-only options (`--fast`, `--debug`, `--retry`, `--probe`, `--probe-all` and the legacy timeouts) are
  refused by name with exit 1. They are not silently ignored.
- Supported parts: **dsPIC33CK256MC005** (EV08P02A) and **dsPIC33AK512MPS506** (EV17P63A, see "dsPIC33AK512MPS506"
  below). A part is added after the same bench check (flash a build HEX, verify, read-back, reset, boot banner);
  the dsPIC33AK512MPS506's was run on 2026-12-08 (see below). No other dsPIC33AK Curiosity Nano is supported.
- What the wrapper adds to pymcuprog:
  - the part's device info, built at run time from the installed `dsPIC33CK-MC_DFP` (`edc/<PART>.PIC`:
    Device ID, program memory size, FSIGN). It lives only in the process; site-packages is not written.
    The DFP values are first checked:
    - program memory must be whole 1024-word erase pages and 128-word rows;
    - FSIGN must lie inside the configuration-word area (0x2BF00-0x2BFFF) and on a double-word boundary;
    - pymcuprog's write size must be one double-word;
    - the values must be the bench-verified ones (`parts.VERIFIED`, from `dsPIC33CK-MC_DFP` 1.11.412: Device ID
      0xA272, program memory 0x2C000, configuration area from 0x2BF00, 1024-word page, 128-word row, FSIGN
      0x2BF14 = 0xFF7FFF). A later DFP that changes any of them is refused until it is checked on a board.

    Why the double-word matters: dsPIC33CK flash is written in ECC double-words, and a double-word can be
    written only once after an erase. A part that fails these checks gives exit 3. If a future pymcuprog
    ships its own device info for the part, that definition is used and never replaced, but only when every
    field the flow depends on (`parts.DEPENDS`: Device ID, size, flash address, page / write / read size,
    isolated erase, chip-erase effect, architecture, interface) agrees with the values built from the DFP.
    If one differs or is missing, the result is exit 3.
  - the DFP scripts path (`scripts/<part>/`).
  - **FSIGN** (PC 0x2BF14, factory 0xFF7FFF). The ROM does not boot the chip without it. An XC-DSC HEX does
    not carry it and pymcuprog's bulk erase leaves it blank. `flash_nedbg` therefore adds the factory
    value to the image when the HEX lacks it, keeps it when the HEX holds exactly that value (a read-back
    backup), and refuses any other value before anything is erased. The value is added to a temporary
    copy; the given HEX is never changed. The bulk erase is not relied on to restore FSIGN, unlike the
    PKOB4 tool's EraseChip. Exit 0 requires both the full verify and a separate FSIGN read-back to pass.
- **dsPIC33AK512MPS506** (EV17P63A Curiosity Nano). Drag-and-drop onto the nano's drive stays the normal way
  to program it (the nano repo's scripts are not changed); `flash_nedbg` is the extra path that verifies, reads
  back, backs up and resets by serial. What differs from the dsPIC33CK:
  - no FSIGN, and nothing is added to the image: the HEX is written as it is. Its configuration words (FICD,
    FICDBKUP, FBOOT, FBOOTBKUP in an XC-DSC build) are pymcuprog's own `config_words` memory (0x7F3000, 0x2000
    bytes) and are written, verified and read back like the flash. No configuration word gets any special
    treatment. (This part has no FBTSEQ; its boot word is FBOOT 0x7F40D0 / FBOOTBKUP 0x7F48D0.)
  - the HEX must lie inside the program flash 0x800000-0x87FFFF (single partition) and the configuration-word
    memory 0x7F3000-0x7F4FFF, or it is refused (exit 3) before USB. A dual-partition HEX falls outside and is
    refused.
  - **Single Boot only.** FBOOT (0x7F40D0) and FBOOTBKUP (0x7F48D0) hold the boot mode: BTMODE bits 1:0 (11
    Single, 10 Dual, 01 Protected Dual, 00 Reserved) and PROG bit 2. The Flash Programming Specification
    (dsPIC33AK512MC510 / dsPIC33AK512MPS512 families, section 1.6) says BTMODE cannot be written as 11 or 00:
    Single Boot is set by erasing FBOOT. So:
    - in the HEX, each of them must be absent or 0xFFFFFFFF (bytes the HEX leaves out of a word count as FF).
      Any other value -- Dual, Protected Dual, Reserved, a written Single, other bits -- is refused with exit 3
      before USB, the fields named. The HEX is not changed.
    - on the target, both are read before anything else is done, and both must be 0xFFFFFFFF. A chip in a
      dual-partition mode is refused (exit 3, nothing erased, no backup taken): in that mode its second
      partition (flash 0xC00000, configuration words 0x7FB000 in the DFP map) lies outside what this tool backs
      up, writes and checks, so a full backup is not possible. Dual-boot targets are not supported; use
      drag-and-drop or MPLAB X for them.
    - after programming, both are checked again in the configuration read-back and must still be 0xFFFFFFFF,
      also when the HEX does not hold them. Anything else is exit 3, not a warning: the target was left out of
      Single Boot, so this tool refuses it next time; use drag-and-drop or MPLAB X for it.
    - the field layout is read from the DFP (DCRDef FBOOT / FBOOTBKUP) and checked; a DFP that lays them out
      otherwise is refused.
  - pymcuprog's own device info (`dspic33ak512mps506.py`) is used and never built here; it must agree with the
    DFP and with the values the flow was written against (`parts.DEPENDS_AK`, `parts.AK_CONSTANTS`,
    `parts.VERIFIED` from `dsPIC33AK-MP_DFP` 1.7.283: Device ID 0xA779, flash 0x800000-0x880000, configuration
    sectors 0x7F3000-0x7F48D4, 1024-word page, 128-word row, FBOOT 0x7F40D0 / FBOOTBKUP 0x7F48D0 erased
    0xFFFFFFFF), or the result is exit 3.
  - every read of a whole memory must come back as one segment of that memory (name, address, HEX address as
    pymcuprog defines it) holding exactly its size: flash 0x80000 bytes (524288) from 0x800000, configuration
    words 0x2000 bytes (8192) from 0x7F3000. pymcuprog 3.19.4.61 returns what the DFP script read without
    checking its length, so the tool checks it: anything else (empty, short, not whole words, more segments) is
    exit 3.
  - `--backup-before` reads the flash **and** the configuration words (532480 bytes), so the backup restores
    both. Before the erase, the backup file is read back and compared byte for byte with what was read: it must
    hold exactly 0x7F3000-0x7F4FFF and 0x800000-0x87FFFF. An incomplete read or a file that does not read back
    stops the run (exit 3) before anything is erased; do not use that file.
  - after the verify, the configuration words are read back: every word the HEX writes must read back as
    written and FBOOT / FBOOTBKUP must read back erased (else exit 3), and any other word that is not blank is
    named in a warning (named only).
  - **Configuration-word protection.** The tool writes the configuration words of the HEX as they are and
    never changes them. Some protection settings in them (code protection, write protection, a boot or
    debug lock) can make the chip impossible to program again or to restore from a backup with this tool, or
    at all. The intended target is the ordinary development Curiosity Nano with no protection set; Secure
    Boot and permanent protection are out of scope. Check the configuration words of a HEX before flashing it.
  - bench check on EV17P63A (nEDBG MC020129402AUR000835, Device ID 0xA779), 2026-12-08, with a build HEX of
    the nano repo (CLASSIC production, its configuration words FICD / FICDBKUP 0xFFFFFFDF, FBOOT / FBOOTBKUP
    0xFFFFFFFF):
    - every run first read the configuration words (0.4-0.5 s) and found FBOOT / FBOOTBKUP erased (Single Boot);
    - the build HEX was flashed twice in a row with `--backup-before` and `--reset-after-flash`: backup 29 s,
      write 18 s, verify 11 s, 60 s in total each; the configuration read-back gave the four words as written
      and every other word blank;
    - the first backup (the firmware that was on the board) was then restored twice in a row: write 18 s +
      verify 29 s, 78 s in total each, every configuration word read back as written;
    - each backup was 532480 bytes, exactly 0x7F3000-0x7F4FFF and 0x800000-0x87FFFF, and read back from the
      file before the erase. After the restore, the chip read back byte for byte equal to the first backup,
      the configuration words included;
    - every flash and a separate `reset_nedbg` showed the boot banner (Build ID) on the console, and the
      serial-monitor on the CDC port stayed connected throughout;
    - java_watch reported NO JAVA for every run; no step reached its watchdog limit.
    The firmware that was on the board was the same build as the HEX, so the restore is shown by the byte
    compare, not by the banner. The audio was not checked.
- `flash_nedbg` runs: Device ID check (another part: exit 3, nothing erased), then optional backup, bulk
  erase, write, verify, FSIGN read-back, and optional reset. If an error occurs once the session has started,
  the target gets a reset pulse. If that pulse fails too, the exit code is 6.
- Cleanup: whatever is up is taken down, every step attempted even when an earlier one failed -- the session
  (or a session whose start failed half way: pymcuprog's own `session_active` / device model is what is
  believed), then the tool connection, then the USB handle if pyedbglib still holds it. A cleanup failure never
  hides the original error (the message quotes it first); one that may leave the target held (end of session,
  stop of a partly started session, reset release) makes the exit code 6, also after a successful write.
- A USB step that does not come back ends the process with exit 6. pyedbglib can wait on the nEDBG with no
  end: this was seen once on EV08P02A on 2026-12-07, more than 7 minutes after the backup, cause unknown.
  - A watchdog thread gives each step a limit: 300 s for backup, write and verify, and 60 s for the rest
    (the USB enumeration that finds the nEDBG, connect / start session, Device ID, erase, FSIGN read-back,
    reset, cleanup). Both are far above the measured times (13-36 s and 1-3 s), so a slow hub is not cut
    off. They are in `nedbg/cli.py` `STEP_LIMIT`.
  - `--list` is watched the same way (its USB enumeration, 60 s). A dry run (`--dry-run` without `--list`)
    starts no watchdog and still touches no USB.
  - Python cannot interrupt a thread that is blocked in hidapi, so the process ends at once. The process
    exit closes the USB handle, and no cleanup is sent.
  - The message names the step, its limit and what is in the flash at that point (for example
    `flash: UNKNOWN` for an erase that hung). A hang in the USB enumeration says that the target was not
    contacted.
  - When the hang is in the reset pulse or the cleanup after an error (for example a verify failure), the
    message also quotes that original error. The error is logged (`[flash_nedbg] error: ...; cleaning up`,
    stdout, flushed) before the reset pulse and the cleanup start, so it is not lost either way.
  - Replug the Curiosity Nano USB before the next try.
  - Not covered (recorded, not fixed; a separate watchdog process is not planned for now):
    - A hang in native code that keeps the Python GIL stops the watchdog thread too, and the process hangs
      as before. End it by its PID and replug.
    - After an exit 6 the temporary HEX (`nedbg_*.hex` in the temp directory) is left behind.
    - After an exit 6 in the backup step, the `--backup-before` file may be missing, partly written, or an
      older file of the same name. Do not use it as a backup.
    - After an exit 6 the target's state (held in reset, in programming mode, or running) is not known.
- A session that started is taken down by pymcuprog's own end_session (or its release, which ends the
  session); the device model pymcuprog keeps afterwards is never stopped a second time. Only a session whose
  start failed half way gets the extra `programmer.stop()`.
- What is in the flash is reported apart from the cleanup: an erase that did not finish says
  `flash: UNKNOWN ...` (erased in part, in whole or not at all); an error after the erase says
  `flash: ERASED ... the old firmware is gone`, even when the reset pulse and the cleanup worked. A FSIGN
  read-back that fails is reported as not known, apart from a read-back value that is not the factory one.
  The tool never checks that the firmware starts; look at the console for that.
- Without `--reset-after-flash` the target still starts when the session ends, because pymcuprog
  releases MCLR. This was seen on EV08P02A: the boot banner and the audio both came up.
- Bench check on EV08P02A, 2026-12-07:
  - a build HEX was flashed twice in a row (FSIGN added): write 15 s + verify 13 s, 30 s in total;
  - a read-back backup was restored (FSIGN kept): write 37 s + verify 35 s;
  - every run passed the FSIGN read-back, showed the boot banner (Build ID), and had the audio
    passthrough running with TDM blocks advancing and miss=0;
  - java_watch reported NO JAVA for every run.

## Tests / vendoring
- `python -m unittest discover -s tests -v` -- failure paths and exit codes with a fake PKOB4 and a fake
  pymcuprog (no hardware; pymcuprog itself is only needed for the two tests that compare with it).
- `python vendor_sync.py <repo>/buildtools/_flash_reset_tools` copies the runtime files into a firmware repo
  and makes sure its `.gitattributes` really makes the shims LF and the `.cmd` files CRLF (creates it, or appends
  the rules that do not take effect to an existing one, and re-checks). "Takes effect" is judged by `git check-attr`
  when the folder is inside a work tree (so a later `* text eol=crlf`, a parent `.gitattributes` or
  `.git/info/attributes` are all accounted for), else by reading the file. Add `--check` to prove a vendored copy
  equals the source of truth, including that.

## Behaviour
- Every operation that touches the target **resets it** (ICSP entry holds MCLR).
- `flash` default = chip erase + program memory + configuration words + full verify (what `mdb program` did).
  As `mdb` does, it erases the chip twice with a reset (leave and re-enter ICSP) in between. It then writes the
  FBTSEQ boot-sequence words (0x7F48D0, then 0x7F40D0) one at a time, with a reset after each. Without those resets,
  a chip that already had FBTSEQ programmed ignores the new FBTSEQ write (verify FAIL at 0x7F40D0).
  After a successful `flash`,
  the target is left **held in reset** unless `--reset-after-flash`. `--fast` erases only the pages the HEX touches
  and refuses if the configuration words on the chip differ from the HEX.
- When `flash` fails (exit 3, or 6), it first prints **what the flash holds now**, as `[flash] flash: ...`, and
  then the error. It does not restore anything by itself (decided 2026-12-08). Each state says only what the
  tool saw; it does not say whether the firmware still starts (except the CK FSIGN case). The states are:
  - `not changed by this attempt`: the failure came before any erase, for example in the `--backup-before` read
    or a `--fast` refusal. A `--fast` HEX with no program page (configuration words only, already matching)
    erases and writes nothing, so it stays here even if its verify fails.
  - `UNKNOWN`: the erase did not finish; the previous contents cannot be relied on.
  - `ERASED and NOT (fully) written`: the previous contents cannot be relied on and the new image is incomplete,
    for example after a program-memory or configuration-word write failure.
  - `ERASED and rewritten but NOT verified`: the previous contents cannot be relied on and the new image failed
    verify.
  - CK only: `written and verified, but FSIGN did not read back as the factory value -- the chip will not boot`.
    A `--fast` run that wrote nothing stays `not changed`; the error itself still says FSIGN is wrong and the
    chip will not boot.

  For a `--fast` run the line says "the pages the HEX touches" instead of "the chip's flash". Unless the state is
  a clean `not changed`, it says to flash again, and, if the `--backup-before` file was written, names it: it holds
  the flash as read before this command's first erase. Flashing it back is manual and not checked by the tool.
  A good flash prints no such line.
- With `--retry N`, the attempts of one command share that state:
  - `--backup-before` is read **once**, in the first attempt that gets that far, and never again: a later
    attempt says `backup kept from the first attempt: OUT.hex (not read again)`, so the file is never
    overwritten with a flash that an earlier attempt erased. A backup that failed is not offered as a backup,
    and nothing is erased after it.
  - When an earlier attempt started an erase or write -- even one that then passed verify and failed only
    afterwards, in the USB cleanup -- a later attempt that fails before its own erase (even while opening or
    identifying the chip) says `not changed by this attempt, but an earlier attempt of this command may have
    erased or written it`. A `--fast` run with no program page never counts as a change.
- An attempt that fails **after** a good program() (USB cleanup, target release) says
  `flash: new image written and verified. The error came after programming ...: whether the target runs is not
  known` (or `not changed by this attempt (nothing needed erasing or writing; the HEX verified)` for a `--fast`
  run with no program page).
  - Exit codes and the default (`--retry` 0 for `flash`) are unchanged.
- Before anything is erased, **every HEX segment is checked against the chip's memory map** from the installed DFP
  (reset + vector + code sectors, or one configuration sector). A HEX with an address outside it (address 0,
  the OTP/unique-ID zones, a gap between sectors) is refused with exit 3 and nothing is erased or written.
  A HEX with no data at all is refused the same way, before the board is even opened.
  The device list is cached per DFP version and cache-layout version (`devices_v<N>_...json`).
- No power command is ever sent (Curiosity boards are self-powered; target Vdd must read >= 2.7 V).
- Stale replies are drained on open and close (a left-over zero-length packet makes a later mdb/ipecmd fail).
- Measured on dsPIC33AK512MPS512 (2026-11-30): UDID 1.3 s, reset 0.9 s, flash 11.7 s (chip erase) / 7.7 s (`--fast`),
  vs 45 s / 15-30 s / 40 s with the Java path.
