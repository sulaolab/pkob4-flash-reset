"""GEN4 transport for a PKOB4 (Microchip PICkit-4-class on-board debugger) over WinUSB / libusb.

Protocol cross-checked against avrdude src/pickit5.c and Wiz-IO/XC16 GEN4.py, and verified on
dsPIC33AK512MPS512 / dsPIC33AK1024MPS614 Curiosity boards (2026-11-30).

  EP 0x02 OUT  command        EP 0x81 IN  response (byte0 = 0x0D, error code @16, data @24)
  EP 0x04 OUT  download data  EP 0x83 IN  upload data
  packet = <u32 type><u32 0><u32 total_len><u32 data_len> + <u32 param_len><u32 script_len> + params + script
"""
import struct

import libusb_package
import usb.core
import usb.util

VID, PID = 0x04D8, 0x810B
EP_CMD_OUT, EP_RSP_IN, EP_DATA_OUT, EP_DATA_IN = 0x02, 0x81, 0x04, 0x83
SCR_CMD, SCR_UPLOAD, SCR_DOWNLOAD, SCR_DONE, STATUS_KEY = 0x0100, 0x80000102, 0xC0000101, 0x0103, 0x0105
TIMEOUT_MS = 5000

# Tool-level opcodes (not device scripts). No power opcode (0x40/0x44/0x46) is ever sent:
# Curiosity boards are self-powered.
OP_GET_VDD = bytes([0x47])    # internal Vdd @24, target Vdd @28 [mV]
OP_MCLR_HIGH = bytes([0xB0])  # release from reset
OP_MCLR_LOW = bytes([0xB1])   # hold in reset
TOOL_SETUP = (("SetupUnknown39", bytes([0x39, 0x00])),             # as MDB; meaning unknown
              ("SelectPowerSource", bytes([0x46, 0, 0, 0, 0])),    # 0 = the target powers itself
              ("ShutDownToolPower", bytes([0x44])),                # the tool supplies no power
              ("SetRelay", bytes([0xEF, 0x00])))                   # 0 as MDB sends (EF 01 did not help on a fresh plug)


class Gen4Error(RuntimeError):
    pass


class ReleaseError(Gen4Error):
    """The target could not be left running: ExitTMOD or the MCLR release failed (exit code 6)."""


def _backend():
    return libusb_package.get_libusb1_backend()


def list_serials():
    out = []
    for d in usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=_backend()):
        try:
            out.append(usb.util.get_string(d, d.iSerialNumber))
        except (usb.core.USBError, ValueError):
            out.append("<unreadable>")
    return out


class Pkob4:
    """One claimed PKOB4. Use as a context manager: claims IF0, drains stale replies, and always
    drains again on exit (a left-over zero-length packet makes the next mdb/ipecmd fail).

    setup=False skips the tool set-up on connect. Only for talking to a debug session that an earlier
    connection set up (dbg halt / run / peek ...): re-sending the set-up while the debug executive runs
    made a later DE command hang about 1 time in 10 on dsPIC33AK512 (2026-12-06; 0 in 50 without it)."""

    def __init__(self, serial, setup=True):
        self.serial = serial
        self.setup = setup
        self.dev = None
        self.trace = []

    def __enter__(self):
        for d in usb.core.find(find_all=True, idVendor=VID, idProduct=PID, backend=_backend()):
            try:
                if usb.util.get_string(d, d.iSerialNumber) == self.serial:
                    self.dev = d
                    break
            except (usb.core.USBError, ValueError):
                continue
        if self.dev is None:
            raise LookupError(f"PKOB4 {self.serial} not found")
        usb.util.claim_interface(self.dev, 0)
        self.drain()
        if self.setup:
            self.tool_setup()
        return self

    def __exit__(self, *exc):
        try:
            self.drain()
        except usb.core.USBError:
            pass
        usb.util.release_interface(self.dev, 0)
        usb.util.dispose_resources(self.dev)

    # -- raw ------------------------------------------------------------------------------------
    def _w(self, ep, data):
        self.dev.write(ep, data, TIMEOUT_MS)

    def _r(self, ep, n=512):
        for _ in range(3):  # a 512-B reply is followed by a ZLP: skip it
            rx = bytes(self.dev.read(ep, n, TIMEOUT_MS))
            if rx:
                return rx
        raise Gen4Error(f"EP 0x{ep:02X}: only zero-length packets")

    def drain(self):
        n = 0
        for ep in (EP_RSP_IN, EP_DATA_IN):
            while True:
                try:
                    self.dev.read(ep, 512, 50)
                    n += 1
                except usb.core.USBTimeoutError:
                    break
        return n

    # -- protocol -------------------------------------------------------------------------------
    def tool_setup(self):
        """The tool set-up MDB sends at every connection before touching the target (captured from MDB
        v6.35 for dsPIC33CK1024MP710 and dsPIC33AK1024MPS614: identical). Without it a PKOB4 that was just
        plugged in reads the target as all 0 and its MCLR pulses do not reach the target, until some
        MDB session has sent it once (the state survives until the PKOB4 loses power). On a freshly
        plugged PKOB4 the first four were enough (bisected on ck-ev97, 12-02); 0x44 does not cut the
        Curiosity target supply (the board powers itself; Vdd stayed 3300 mV)."""
        for what, scr in TOOL_SETUP:
            self.script(what, scr)

    # -- protocol (target) ------------------------------------------------------------------------
    def fw_info(self):
        self._w(EP_CMD_OUT, bytes([0xE1]))
        rx = self._r(EP_RSP_IN)
        if rx[0] != 0xE1:
            raise Gen4Error(f"fw_info: unexpected reply 0x{rx[0]:02X}")
        return {"app": rx[3:6].hex(), "serial": rx[32:52].split(b"\0")[0].decode(errors="replace")}

    def _response(self, what):
        rx = self._r(EP_RSP_IN)
        status, err = rx[0], struct.unpack_from("<I", rx, 16)[0]
        self.trace.append((what, status, err))
        if status != 0x0D:
            raise Gen4Error(f"{what}: status 0x{status:02X}")
        if err:
            raise Gen4Error(f"{what}: script error 0x{err:02X}")
        return rx

    def script(self, what, scr, params=b"", kind=SCR_CMD, data_len=0):
        total = 24 + len(params) + len(scr)
        self._w(EP_CMD_OUT, struct.pack("<IIIIII", kind, 0, total, data_len, len(params), len(scr)) + params + scr)
        return self._response(what)

    def script_done(self):
        self._w(EP_CMD_OUT, struct.pack("<IIII", SCR_DONE, 0, 16, 0))
        return self._response("script_done")

    def status(self, key="ERROR_STATUS_KEY"):
        k = key.encode() + b"\0"
        self._w(EP_CMD_OUT, struct.pack("<IIII", STATUS_KEY, 0, 16 + len(k), 0) + k)
        rx = self._r(EP_RSP_IN)
        n = min(struct.unpack_from("<I", rx, 8)[0], 64)
        return rx[16:16 + n].split(b"\0")[0].decode(errors="replace")

    def abort_session(self):
        """Best effort: end a GEN4 data session after an error so the tool is not left waiting for
        data (a stuck download/upload makes the same process's retry and a later mdb/ipecmd fail)."""
        try:
            self._w(EP_CMD_OUT, struct.pack("<IIII", SCR_DONE, 0, 16, 0))
            self._r(EP_RSP_IN)
        except Exception:  # noqa: BLE001 -- already failing; never mask the original error
            pass

    def upload(self, what, scr, params, n):
        try:
            self.script(what, scr, params, SCR_UPLOAD, n)
            data = b""
            while len(data) < n:
                data += self._r(EP_DATA_IN, max(n - len(data), 512))
        except BaseException:
            self.abort_session()
            raise
        self.script_done()
        return data[:n]

    def download(self, what, scr, params, data):
        try:
            self.script(what, scr, params, SCR_DOWNLOAD, len(data))
            for i in range(0, len(data), 4096):
                self.dev.write(EP_DATA_OUT, data[i:i + 4096], TIMEOUT_MS)
            st = self.status()
        except BaseException:
            self.abort_session()
            raise
        self.script_done()
        if st != "NONE":
            raise Gen4Error(f"{what}: tool status {st!r}")

    def target_vdd_mv(self):
        return struct.unpack_from("<I", self.script("get_vdd", OP_GET_VDD), 28)[0]
