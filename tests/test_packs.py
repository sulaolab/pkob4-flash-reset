"""packs.load_devices(): what is extracted from a DFP, and that an old cache layout is never reused.

run:  python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pkob4 import packs  # noqa: E402

# Minimal .PIC with the same element shapes as the real dsPIC33AK DFPs (sector layout of an AK512 part).
PIC = """<edc:PIC edc:name="DSPIC33AKTEST">
<edc:DeviceIDSector edc:beginaddr="0x7f2bf0" edc:endaddr="0x7f2bf4" edc:value="0xa77c"/>
<edc:ResetSector edc:beginaddr="0x800000" edc:endaddr="0x800004" edc:regionid="reset"/>
<edc:VectorSector edc:beginaddr="0x800004" edc:endaddr="0x801000" edc:regionid="ivt"/>
<edc:CodeSector edc:beginaddr="0x801000" edc:endaddr="0x880000" edc:regionid="code"/>
<edc:ResetSector edc:beginaddr="0xc00000" edc:endaddr="0xc00004" edc:regionid="reset2"/>
<edc:VectorSector edc:beginaddr="0xc00004" edc:endaddr="0xc01000" edc:regionid="ivt2"/>
<edc:CodeSector edc:beginaddr="0xc01000" edc:endaddr="0xc40000" edc:regionid="code2"/>
<edc:ConfigFuseSector edc:beginaddr="0x7f3000" edc:endaddr="0x7f3800" edc:regionid="cfg"/>
<edc:UserOTPSector edc:beginaddr="0x7f2c00" edc:endaddr="0x7f3000" edc:regionid="otp"/>
</edc:PIC>
"""


class LoadDevices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "Microchip")
        edc = os.path.join(self.root, "dsPIC33AK-MP_DFP", "1.0.0", "edc")
        os.makedirs(edc)
        with open(os.path.join(edc, "DSPIC33AKTEST.PIC"), "w", encoding="utf-8") as fh:
            fh.write(PIC)
        self.cache = os.path.join(tmp.name, "cache")
        for p in (mock.patch.object(packs, "USER_PACKS", self.root),
                  mock.patch.object(packs, "MPLAB_PACKS", os.path.join(tmp.name, "no-mplab", "*")),
                  mock.patch.object(packs, "CACHE", self.cache)):
            p.start()
            self.addCleanup(p.stop)

    def test_program_memory_includes_reset_vector_and_code_sectors(self):
        d = packs.load_devices()[0xA77C]
        self.assertEqual(d["name"], "DSPIC33AKTEST")
        self.assertEqual(sorted(d["code"]), [(0x800000, 0x800004), (0x800004, 0x801000), (0x801000, 0x880000),
                                             (0xC00000, 0xC00004), (0xC00004, 0xC01000), (0xC01000, 0xC40000)])
        self.assertEqual(d["config"], [(0x7F3000, 0x7F3800)])  # OTP / unique-ID zones are not config

    def test_a_cache_written_by_the_old_layout_is_not_reused(self):
        # schema 1 stored Code+Reset only and was named devices_<key>.json: reading it back would make
        # every genuine image (which has data in the vector sector) look out of range.
        os.makedirs(self.cache)
        old = os.path.join(self.cache, "devices_dsPIC33AK-MP_DFP-1.0.0.json")
        with open(old, "w", encoding="utf-8") as fh:
            json.dump({"43900": {"name": "STALE", "code": [[0x800000, 0x800004]], "config": []}}, fh)
        d = packs.load_devices()[0xA77C]
        self.assertEqual(d["name"], "DSPIC33AKTEST")
        self.assertIn((0x800004, 0x801000), [tuple(r) for r in d["code"]])

    def test_the_new_cache_is_written_and_read_back_identically(self):
        first = packs.load_devices()
        files = os.listdir(self.cache)
        self.assertEqual(files, [f"devices_v{packs.DEVICES_SCHEMA}_dsPIC33AK-MP_DFP-1.0.0.json"])
        self.assertEqual(packs.load_devices()[0xA77C]["name"], first[0xA77C]["name"])
        self.assertEqual(sorted(map(tuple, packs.load_devices()[0xA77C]["code"])),
                         sorted(map(tuple, first[0xA77C]["code"])))


if __name__ == "__main__":
    unittest.main()
