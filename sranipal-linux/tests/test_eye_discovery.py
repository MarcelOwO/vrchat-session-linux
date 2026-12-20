import errno
import os
import tempfile
from pathlib import Path
import unittest
from sranipal_linux.eye_discovery import (discover_eye_usb,select_eye_usb,DiscoveryError,HidDeviceNotFound,
    discover_eye_hid,discover_eye_status_hid,select_eye_hid,topology_relationship,EyeUsbCandidate,EyeHidCandidate)
from sranipal_linux.hid_descriptor import HidDescriptorError,has_tracking_status_report,top_level_usages

class EyeDiscoveryTests(unittest.TestCase):
    def test_status_descriptor_filter_is_read_only_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);device=root/'devices/usb1/1-2';device.mkdir(parents=True)
            (device/'idVendor').write_text('0bb4');(device/'idProduct').write_text('0309')
            (device/'product').write_text('VIVE Pro\n')
            for index,descriptor in enumerate((bytes.fromhex('0600ff0901a101190129028102c0'),
                                               bytes.fromhex('0600ff0902a101c0'),
                                               bytes.fromhex('0600ff0901a101'))):
                interface=device/f'1-2:1.{index}'/f'0003:00000BB4:00000309.000{index}'
                interface.mkdir(parents=True)
                (interface/'uevent').write_text('HID_ID=0003:00000BB4:00000309\n')
                (interface/'report_descriptor').write_bytes(descriptor)
                hid=root/f'class/hidraw/hidraw{index}';hid.mkdir(parents=True)
                (hid/'device').symlink_to(interface,target_is_directory=True)
            self.assertEqual(discover_eye_status_hid(root),(EyeHidCandidate('/dev/hidraw0','1-2'),))
            for product in (b'Vive Pro', b'VIVE Pro Eye', b'VIVE Pro \n', b'VIVE Pro#1', b''):
                (device/'product').write_bytes(product)
                self.assertEqual(discover_eye_status_hid(root), ())
                self.assertEqual(len(discover_eye_hid(root)), 3)
            (device/'product').unlink()
            self.assertEqual(discover_eye_status_hid(root), ())
            (device/'product').write_bytes(b'VIVE Pro')
            (root/'class/hidraw/hidraw0/device/report_descriptor').unlink()
            self.assertEqual(discover_eye_status_hid(root),())

    def test_connected_vive_pro_feature_descriptor(self):
        # Kernel-published 71-byte descriptor on the HTC VIVE Pro 0bb4:0309.
        descriptor = bytes.fromhex(
            '0600ff0901a10185010901150026ff007508953f8182850109019182'
            '85020902150026ff007508953f8182850209029182850309001500'
            '26ff007508953f818285040900b182c0')
        self.assertTrue(has_tracking_status_report(descriptor))
        for wrong in ('85 03 09 00 b1 82', '85 04 09 00 91 82', '85 04 09 00 b1 83'):
            with self.subTest(wrong=wrong):
                self.assertFalse(has_tracking_status_report(descriptor[:-7] + bytes.fromhex(wrong) + b'\xc0'))

    def test_tracking_feature_uses_report_type_id_and_collection_ownership(self):
        target = bytes.fromhex('06 00 ff 09 01 a1 01')
        other = bytes.fromhex('06 00 ff 09 02 a1 01')
        end = bytes.fromhex('c0')
        fields = bytes.fromhex('85 04 75 08 95 3f b1 02')
        self.assertTrue(has_tracking_status_report(other + fields.replace(b'\x85\x04', b'\x85\x03')
                                                  + end + target + fields + end))
        # Usage 1 may contain nested physical collections; Feature report 4
        # still belongs to its outer application. Input 4 has a separate offset.
        nested = bytes.fromhex('a1 00 85 04 75 08 95 3f 81 02 b1 02 c0')
        self.assertTrue(has_tracking_status_report(target + nested + end))
        for descriptor in (target + end + other + fields + end,
                           other + fields + end + target + fields + end,
                           # Only the combined count would reach 63 bytes.
                           target + fields.replace(b'\x3f', b'\x01') + end
                           + target + fields.replace(b'\x3f', b'\x3e') + end):
            with self.subTest(descriptor=descriptor):
                self.assertFalse(has_tracking_status_report(descriptor))

    def test_tracking_feature_globals_and_bit_offsets(self):
        target = bytes.fromhex('06 00 ff 09 01 a1 01')
        end = b'\xc0'
        # Split into 21 data bytes, scope unrelated report 5 under push/pop,
        # then add 42 more bytes in restored report 4.
        fields = bytes.fromhex('85 04 75 08 95 15 b1 02 a4 85 05 75 01 95 01 b1 02 b4 95 2a b1 02')
        self.assertTrue(has_tracking_status_report(target + fields + end))
        for count, expected in ((62, False), (63, True), (64, False)):
            field = bytes.fromhex('85 04 75 08 95') + bytes([count]) + bytes.fromhex('b1 02')
            self.assertEqual(has_tracking_status_report(target + field + end), expected)
        # Constant padding at the end is harmless; the first command byte
        # 0x78 must have writable bits at offsets 3 through 6 of the payload.
        trailing_pad = bytes.fromhex('85 04 75 08 95 3e b1 02 95 01 b1 01')
        front_pad = bytes.fromhex('85 04 75 08 95 01 b1 01 95 3e b1 02')
        self.assertTrue(has_tracking_status_report(target + trailing_pad + end))
        self.assertFalse(has_tracking_status_report(target + front_pad + end))
        for fields in ('85 04 b1 02', '85 00 75 08 95 3f b1 02'):
            with self.subTest(fields=fields), self.assertRaises(HidDescriptorError):
                has_tracking_status_report(target + bytes.fromhex(fields) + end)

    def test_descriptor_page_push_extended_usage_and_errors(self):
        self.assertEqual(top_level_usages(bytes.fromhex('0600ffa405010901a101c0b40901a101c0')),
                         ((1,1),(0xff00,1)))
        self.assertEqual(top_level_usages(bytes.fromhex('0b010000ffa101c0')),((0xff00,1),))
        for descriptor in ('fe', 'fe020100', 'b4', 'c0', '0600ff0901a101', '0600ff19012901a101c0'):
            with self.subTest(descriptor=descriptor),self.assertRaises(HidDescriptorError):
                top_level_usages(bytes.fromhex(descriptor))
    def test_discovery_requires_unambiguous_valid_usb_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); devices=root/'bus/usb/devices';devices.mkdir(parents=True)
            def make(name,vendor,product,bus,dev):
                path=devices/name;path.mkdir()
                for field,value in {'idVendor':vendor,'idProduct':product,'busnum':bus,'devnum':dev}.items():
                    (path/field).write_text(str(value))
            make('1-2.3','2104','020f',1,7)
            make('1-2.4','2104','020f',1,8)
            make('1-9','0bb4','0309',1,9)
            make('bad','2104','020f',1,10)
            devices_found=discover_eye_usb(root)
            self.assertEqual(len(devices_found),2)
            with self.assertRaises(DiscoveryError):select_eye_usb(devices_found)
            self.assertEqual(select_eye_usb(devices_found,sysfs_name='1-2.4').device_node,'/dev/bus/usb/001/008')
            with self.assertRaises(DiscoveryError):select_eye_usb(devices_found,sysfs_name='1-9')

    def _backends(self):
        from sranipal_linux.rust_library import default_library
        return ('python', 'rust') if default_library().is_file() else ('python',)

    def test_present_target_requires_a_usable_usb_address(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            devices = root/'bus/usb/devices'
            row = devices/'1-2'
            row.mkdir(parents=True)
            (row/'idVendor').write_text('2104')
            (row/'idProduct').write_text('020f')
            (row/'busnum').write_text('1')
            # Interface rows don't have their own bus addresses, even if they look like a tracker.
            interface = devices/'1-2:1.0'
            interface.symlink_to(row, target_is_directory=True)
            (devices/'1-9').symlink_to(root/'unplugged', target_is_directory=True)
            for backend in self._backends():
                with self.subTest(backend=backend), patch.dict(os.environ, SRANIPAL_LINUX_EYE_DISCOVERY=backend):
                    for invalid_product in (None, b'020?', b''):
                        product = row/'idProduct'
                        if invalid_product is None:
                            product.unlink()
                        else:
                            product.write_bytes(invalid_product)
                        with self.assertRaises(OSError) as exc:
                            discover_eye_usb(root)
                        self.assertEqual(exc.exception.errno, errno.EINVAL)
                    product.write_bytes(b'020f')
                    for invalid in (None, '', '0', '-1', '1000', 'invalid', b'\xff'):
                        if invalid is None:
                            (row/'devnum').unlink(missing_ok=True)
                        else:
                            (row/'devnum').write_bytes(invalid if isinstance(invalid, bytes) else invalid.encode())
                        with self.subTest(devnum=invalid), self.assertRaises(OSError) as exc:
                            discover_eye_usb(root)
                        self.assertEqual(exc.exception.errno, errno.EINVAL)
                    (row/'devnum').write_text('27')
                    self.assertEqual(select_eye_usb(discover_eye_usb(root)).device_node, '/dev/bus/usb/001/027')
                    row.rename(root/'unplugged-tracker')
                    self.assertEqual(discover_eye_usb(root), ())
                    (root/'unplugged-tracker').rename(row)

    @unittest.skipIf(os.geteuid() == 0, 'Root bypasses sysfs fixture permissions')
    def test_denied_metadata_and_inventory_are_distinct_from_absent_usb_and_hid(self):
        from unittest.mock import patch
        from sranipal_linux.hid_control import control_nodes
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            devices = root/'bus/usb/devices'
            eye = devices/'1-2.3'
            eye.mkdir(parents=True)
            for name, value in (('idVendor', '2104'), ('idProduct', '020f'), ('busnum', '1'), ('devnum', '4')):
                (eye/name).write_text(value)
            unrelated = devices/'1-2.4'
            unrelated.mkdir()
            (unrelated/'idVendor').write_text('ffff')
            (unrelated/'idProduct').touch(mode=0)
            interface = devices/'1-2.3:1.0'
            interface.mkdir(mode=0)
            hid_dir = root/'class/hidraw'
            htc = root/'devices/usb1/1-2.5'
            hdev = htc/'1-2.5:1.0/0003:0bb4:0309.1'
            hdev.mkdir(parents=True)
            for name, value in (('idVendor', '0bb4'), ('idProduct', '0309'), ('product', 'VIVE Pro')):
                (htc/name).write_text(value)
            (hdev/'uevent').write_text('HID_ID=0003:0bb4:0309\n')
            (hdev/'report_descriptor').write_bytes(bytes.fromhex('0600ff0901a101c0'))
            (hid_dir/'hidraw5').mkdir(parents=True)
            (hid_dir/'hidraw5/device').symlink_to(hdev)
            for backend in self._backends():
                with self.subTest(backend=backend), patch.dict(os.environ, SRANIPAL_LINUX_EYE_DISCOVERY=backend):
                    self.assertEqual(len(discover_eye_usb(root)), 1)
                    self.assertEqual(len(discover_eye_status_hid(root)), 1)
                    for path, scan, arg in ((devices, discover_eye_usb, root), (eye/'idVendor', discover_eye_usb, root),
                            (eye/'busnum', discover_eye_usb, root), (hid_dir, discover_eye_status_hid, root),
                            (htc/'product', discover_eye_status_hid, root), (hdev/'uevent', discover_eye_hid, root),
                            (hdev/'report_descriptor', discover_eye_status_hid, root), (hid_dir, control_nodes, hid_dir)):
                        with self.subTest(path=path):
                            mode = path.stat().st_mode
                            path.chmod(0)
                            try:
                                with self.assertRaises(PermissionError) as exc:
                                    scan(arg)
                                self.assertEqual(exc.exception.errno, errno.EACCES)
                            finally:
                                path.chmod(mode)
                    self.assertEqual(discover_eye_usb(root/'not-enumerated'), ())
                    self.assertEqual(discover_eye_status_hid(root/'not-enumerated'), ())

    def test_hid_identity_ancestor_and_unproven_usb_relationship(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);device=root/'devices/pci/usb1/1-2/1-2.3';device.mkdir(parents=True)
            (device/'idVendor').write_text('0bb4');(device/'idProduct').write_text('0309')
            interface=device/'1-2.3:1.0'/'0003:00000BB4:00000309.0001';interface.mkdir(parents=True)
            (interface/'uevent').write_text('HID_ID=0003:00000BB4:00000309\n')
            hid=root/'class/hidraw/hidraw4';hid.mkdir(parents=True)
            (hid/'device').symlink_to(interface,target_is_directory=True)
            found=discover_eye_hid(root)
            self.assertEqual(found,(EyeHidCandidate('/dev/hidraw4','1-2.3'),))
            eye=EyeUsbCandidate('1-2.4','/dev/bus/usb/001/008','1-2.4')
            relation=topology_relationship(eye,found[0])
            self.assertEqual((relation.shared_port_prefix,relation.port_distance),('1-2',2))
            other=topology_relationship(eye,EyeHidCandidate('/dev/hidraw5','1-7.3'))
            self.assertIsNone(other.shared_port_prefix);self.assertIsNone(other.port_distance)
            (device/'idProduct').write_text('ffff')
            self.assertEqual(discover_eye_hid(root),())

    def test_common_hub_is_not_automatic_device_identity(self):
        hid=EyeHidCandidate('/dev/hidraw0','1-2.3')
        eyes=[EyeUsbCandidate('1-2.4','/dev/bus/usb/001/004','1-2.4'),
              EyeUsbCandidate('1-2.5','/dev/bus/usb/001/005','1-2.5')]
        self.assertEqual([topology_relationship(eye,hid).port_distance for eye in eyes],[2,2])
        with self.assertRaises(DiscoveryError):select_eye_usb(eyes)
        with self.assertRaises(ValueError):topology_relationship(eyes[0],EyeHidCandidate('/dev/hidraw0','invalid'))

    def test_hid_selection_by_topology_rejects_ambiguity(self):
        first=EyeHidCandidate('/dev/hidraw1','1-2.3');second=EyeHidCandidate('/dev/hidraw2','1-2.4')
        self.assertEqual(select_eye_hid([first,second],usb_topology='1-2.4'),second)
        with self.assertRaises(DiscoveryError):select_eye_hid([first,first],usb_topology='1-2.3')
        with self.assertRaises(DiscoveryError):select_eye_hid([first,second])
        with self.assertRaises(HidDeviceNotFound):select_eye_hid([first],usb_topology='1-9')
