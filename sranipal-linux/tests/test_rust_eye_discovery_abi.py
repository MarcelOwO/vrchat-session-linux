"""Offline ABI checks for eye discovery; all inventory scans use temporary trees."""
import ctypes as C
from pathlib import Path
import subprocess
import tempfile
import unittest

from sranipal_linux.eye_discovery import EyeDeviceNotFound, EyeUsbCandidate, DiscoveryError
from sranipal_linux.rust_eye_discovery import (
    _VISITOR, _row, discover_eye_usb, htc_usb_port, library, select_eye_usb,
)
from sranipal_linux.rust_library import default_library
from sranipal_linux.rust_usb_io import Response

ROOT = Path(__file__).resolve().parents[1]


class EyeInventoryAbiTests(unittest.TestCase):
    def test_one_scan_even_when_an_entry_disappears_during_visit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name, dev in [('1-3', 8), ('1-4', 9)]:
                entry = root / 'bus/usb/devices' / name
                entry.mkdir(parents=True)
                for attr, value in [('idVendor','2104'), ('idProduct','020f'),
                                    ('busnum','1'), ('devnum',str(dev))]:
                    (entry/attr).write_text(value)
            seen = []

            @_VISITOR
            def visitor(data, length, _):
                seen.append(_row(C.string_at(data, length), 3))
                if len(seen) == 1:
                    (root / 'bus/usb/devices/1-4').rename(root / 'disconnected')
                return 0

            raw = bytes(root)
            result = Response()
            self.assertEqual(library().srl_eye_inventory(
                1, raw, len(raw), visitor, None, C.byref(result)), 0)
            self.assertEqual(result.value, 2)
            self.assertEqual([row[0] for row in seen], ['1-3', '1-4'])
            self.assertEqual([row.sysfs_name for row in discover_eye_usb(root)], ['1-3'])
            stop = _VISITOR(lambda _data, _size, _context: 1)
            self.assertEqual(library().srl_eye_inventory(1, raw, len(raw), stop, None, C.byref(result)), 7)
            self.assertEqual(result.value, 0)

    def test_selection_keeps_caller_objects_and_error_details(self):
        a = EyeUsbCandidate('1-2.1','/dev/bus/usb/001/002','1-2.1')
        b = EyeUsbCandidate('1-20.1','/dev/bus/usb/001/003','1-20.1')
        self.assertIs(select_eye_usb(iter([a, b]), hub='1-2'), a)
        with self.assertRaisesRegex(DiscoveryError, 'found 2'):
            select_eye_usb([a, a])
        with self.assertRaises(EyeDeviceNotFound):
            select_eye_usb([a], sysfs_name='')
        with self.assertRaises(ValueError):
            select_eye_usb([], hub='')

        with tempfile.TemporaryDirectory() as temp:
            missing = Path(temp) / '1-2.3'
            with self.assertRaises(FileNotFoundError):
                htc_usb_port(missing)

    def test_only_status_port_requires_exact_name_on_the_nearest_usb_device(self):
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp) / '1-2'
            child = parent / '1-2.3'
            path = child / 'hid'
            path.mkdir(parents=True)
            for usb in (parent, child):
                (usb/'idVendor').write_bytes(b'0bb4\n')
                (usb/'idProduct').write_bytes(b'0309\n')
            (parent/'product').write_bytes(b'VIVE Pro\n')
            with self.assertRaises(FileNotFoundError):
                htc_usb_port(path, require_product=True)
            for value in (b'VIVE Pro', b'VIVE Pro\n', b'VIVE Pro Eye', b'VIVE Pro\r\n',
                          b'VIVE Pro ', b'VIVE Pro\n\n', b'VIVE Pro\x00', b'vive pro', b'\xff', b''):
                with self.subTest(value=value):
                    (child/'product').write_bytes(value)
                    self.assertEqual(htc_usb_port(path), '1-2.3')
                    self.assertEqual(htc_usb_port(path, require_product=True),
                                     '1-2.3' if value in (b'VIVE Pro', b'VIVE Pro\n') else None)

    def test_c_header_topology_aliasing_and_invalid_packets(self):
        source = r'''
#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "sranipal_eye_discovery.h"
int main(void) {
    uint8_t pair[] = {5,0,0,0,'1','-','2','.','1',5,0,0,0,'1','-','2','.','2'};
    srl_usb_io_response r = {0};
    assert(srl_eye_discovery_abi_version() == 1);
    assert(srl_eye_topology(2,pair,sizeof(pair),pair,1,&r)==6);
    assert(r.written==3 && pair[0]==5);
    assert(srl_eye_topology(2,pair,sizeof(pair),pair,3,&r)==0);
    assert(r.written==3 && r.value==2 && r.flags==1 && !memcmp(pair,"1-2",3));

    uint8_t trailing[] = {255,255,255,255,255,255,255,255,0,0,0,0,1};
    r.value=98; r.written=99;
    assert(srl_eye_select(1,trailing,sizeof(trailing),&r)==1);
    assert(srl_eye_topology(2,pair,1,(uint8_t*)&r,2,&r)==1);
    assert(srl_eye_inventory(1,NULL,1,NULL,NULL,&r)==1);
    assert(srl_eye_inventory(1,(const uint8_t*)"/unused",7,NULL,NULL,&r)==1);
    assert(r.value==98 && r.written==99);
    return 0;
}'''
        so = default_library()
        with tempfile.TemporaryDirectory() as temp:
            c, exe = Path(temp)/'caller.c', Path(temp)/'caller'
            c.write_text(source)
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-I',str(ROOT/'rust/include'),
                            str(c),str(so),f'-Wl,-rpath,{so.parent}','-o',str(exe)],
                           check=True, capture_output=True)
            subprocess.run([exe], check=True, capture_output=True)


if __name__ == '__main__':
    unittest.main()
