"""nEDBG (Curiosity Nano on-board debugger) flash / reset without Java, through pymcuprog.

pymcuprog (Microchip, MIT, pip) can drive an nEDBG over USB HID with the DFP's own Python
programming scripts, but three things are missing for a dsPIC33CK Curiosity Nano and are supplied
here: the device info of the part (built at run time from the installed DFP, nothing copied), the
path of the DFP scripts, and the FSIGN word (see parts.py). Only parts in parts.SUPPORTED are
accepted; each one was checked on a board.
"""
