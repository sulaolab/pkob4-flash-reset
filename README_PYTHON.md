# pkob4 (Python) -- Java-free flash / reset / UDID for dsPIC33AK Curiosity boards

Drop-in replacement for the retired `flash_pkob4.exe` / `reset_pkob4.exe` / `read_udid_pkob4.exe`
(35 MB each, which drove MPLAB X `mdb` / `ipecmdboost` Java). This version talks to the PKOB4
directly over USB (GEN4 protocol, WinUSB via libusb). The old C# sources are in `legacy_csharp/`.

## Requirements
- Windows, Python 3.10+, `python -m pip install -r requirements.txt` (pyusb, libusb-package, intelhex)
- MPLAB X installed as before: the GEN4 scripts are read **at run time** from the installed
  PKOB4 tool pack (`PKOB4_TP/<ver>/firmware/scripts.xml`) and the memory map from the installed
  dsPIC33AK DFPs. First run extracts them (~12 s) into `%LOCALAPPDATA%\pkob4tool`.
  Nothing Microchip-authored is shipped here.

## Usage (same options and exit codes as the old exes)
```powershell
.\flash_pkob4.cmd --serial <SN> --hex <file.hex> [--reset-after-flash] [--fast] [--backup-before OUT.hex]
.\reset_pkob4.cmd --serial <SN>
.\read_udid_pkob4.cmd --serial <SN>                 # UDID1..4, UDID128, Serial:, Device:
.\reset_pkob4.cmd --list                            # USB enumeration only
.\reset_pkob4.cmd --list --probe --serial <SN>[,<SN>]   # identify by Device ID (RESETS those boards)
```
From bash use the extension-less `flash_pkob4` / `reset_pkob4` / `read_udid_pkob4`.
`--device` is optional (the chip is identified from its Device ID) and, if given, is only checked.
Ignored legacy options: `--timeout --warm-timeout --cold-timeout --reset-device --check-java --shutdown-boost --clean-java`.

| exit | meaning |
|---|---|
| 0 | ok |
| 1 | invalid arguments |
| 2 | PKOB4 / pack / Python package not found |
| 3 | operation failed (device mismatch, erase/verify failure, script error) |
| 5 | unexpected exception |

## Behaviour
- Every operation that touches the target **resets it** (ICSP entry holds MCLR).
- `flash` default = chip erase + program memory + configuration words + full verify (what `mdb program` did);
  the target is left **held in reset** unless `--reset-after-flash`. `--fast` erases only the pages the HEX touches
  and refuses if the configuration words on the chip differ from the HEX.
- No power command is ever sent (Curiosity boards are self-powered; target Vdd must read >= 2.7 V).
- Stale replies are drained on open and close (a left-over zero-length packet makes a later mdb/ipecmd fail).
- Measured on dsPIC33AK512MPS512 (2026-11-30): UDID 1.3 s, reset 0.9 s, flash 11.7 s (chip erase) / 7.7 s (`--fast`),
  vs 45 s / 15-30 s / 40 s with the Java path.
