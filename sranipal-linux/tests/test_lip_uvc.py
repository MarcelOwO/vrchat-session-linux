import unittest
import os
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from sranipal_linux.lip_uvc import extension_units,select_camera_extension,UvcPropertyOperation,UVCIOC_CTRL_QUERY,query_candidate_packing
from sranipal_linux.lip_discovery import FacialCameraCandidate
from sranipal_linux.lip_property_call import PROPERTY_SET_GUID_BYTES,property_header
from sranipal_linux.lip_camera_exchange import query_camera_packing_with_property_operation

def descriptors():
    return (bytes((9,2,44,0,1,1,0,128,50))+bytes((9,4,0,0,0,14,1,0,0))+
            bytes((26,0x24,6,6))+PROPERTY_SET_GUID_BYTES+bytes((2,1,1,1,3,0)))

class UvcTests(unittest.TestCase):
    def test_open_fd_binding_and_usb_identity_checked_before_query(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);usb=root/'devices/1-2';interface=usb/'1-2:1.0';interface.mkdir(parents=True)
            for name,value in (('idVendor','0bb4'),('idProduct','0321'),('bConfigurationValue','1')):
                (usb/name).write_text(value)
            (usb/'descriptors').write_bytes(descriptors())
            node=root/'dev/char/81:0';node.mkdir(parents=True);(node/'device').symlink_to(interface)
            candidate=FacialCameraCandidate('/dev/video0','0bb4:0321','camera',0,str(interface))
            info=SimpleNamespace(st_mode=stat.S_IFCHR,st_rdev=os.makedev(81,0))
            with patch('sranipal_linux.lip_discovery.os.fstat',return_value=info),patch('sranipal_linux.lip_uvc.UvcPropertyOperation') as operation,patch('sranipal_linux.lip_camera_exchange.query_camera_packing_with_property_operation',return_value=SimpleNamespace(validated_mode=True)) as query:
                operation.return_value.negotiate.return_value=64
                self.assertTrue(query_candidate_packing(candidate,19,sysfs=root))
                query.assert_called_once()
                operation.reset_mock();query.reset_mock();(usb/'idProduct').write_text('ffff')
                with self.assertRaises(ValueError):query_candidate_packing(candidate,19,sysfs=root)
                operation.assert_not_called();query.assert_not_called()
    def test_stream_switch_selects_only_confirmed_accessory_and_report_sizes(self):
        from sranipal_linux.lip_uvc import facial_stream_control
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','camera',0,'/sys/test')
        with patch('sranipal_linux.lip_uvc._candidate_operation') as resolve:
            from dataclasses import replace
            with self.assertRaises(ValueError):
                facial_stream_control(replace(candidate,usb_id='0bb4:030c'), 19)
            resolve.assert_not_called()
            operation = resolve.return_value
            operation.negotiate.return_value = 128
            with self.assertRaises(ValueError):
                facial_stream_control(candidate, 19)
            operation.assert_not_called()
            for length in (64,384):
                operation.negotiate.return_value = length
                switch = facial_stream_control(candidate, 19)
                for enabled in (True,False):
                    switch(enabled)
                    expected = bytes.fromhex('50 14 00') + bytes([enabled]) + bytes(length-4)
                    operation.assert_called_with(property_header('set',0), expected)

    def test_switch_can_complete_without_marker_and_transport_errors_still_propagate(self):
        from sranipal_linux.lip_uvc import FacialStreamControl, FacialSensorControlError
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','camera',0,'/sys/test')
        with patch('sranipal_linux.lip_uvc._candidate_operation') as resolve, patch('sranipal_linux.lip_uvc.time.sleep'):
            op = resolve.return_value
            op.negotiate.return_value = 384
            control = FacialStreamControl(candidate, 19)
            for enabled, marker in ((True,0x50),(False,0),(True,0x56)):
                op.reset_mock()
                op.side_effect = lambda header, buf: (0, bytes([marker])+bytes(383))
                result = control.set_enabled(enabled,wait_for_reply=True)
                reads = 1 if marker == 0x56 else 12
                self.assertEqual(result, dict(completion_marker_seen=marker==0x56,last_marker=marker,write_calls=1,read_calls=reads))
                self.assertEqual([c.args[0] for c in op.call_args_list], [property_header('set',0)]+[property_header('get',0)]*reads)
                self.assertEqual(op.call_args_list[0].args[1],bytes((0x50,0x14,0,int(enabled)))+bytes(380))
            op.side_effect = ( (0,bytes(384)), OSError('USB disconnected') )
            with self.assertRaisesRegex(FacialSensorControlError,'Facial stream enable transfer failed'):
                control.set_enabled(True,wait_for_reply=True)

    def test_sensor_setup_stops_on_missing_marker_before_stream_enable(self):
        from sranipal_linux.lip_uvc import facial_stream_control
        candidate = FacialCameraCandidate('/dev/video0','0bb4:0321','camera',0,'/sys/test')
        with patch('sranipal_linux.lip_uvc._candidate_operation') as resolve:
            op = resolve.return_value
            op.negotiate.return_value = 384
            op.side_effect = lambda header, report: (0, bytes(384))
            switch = facial_stream_control(candidate, 19, configure_sensor=True)
            with self.assertRaisesRegex(RuntimeError, 'register 0x00'):
                switch(True)
            self.assertEqual(op.call_count,13)
            self.assertEqual(sum(call.args[0] == property_header('set',0) for call in op.call_args_list),1)
            sent = op.call_args_list[0].args[1]
            self.assertEqual(sent[:17],bytes.fromhex('50 ab 60 01 01 00 00 00 00 90 01 00 01 00 00 00 40'))

    def test_descriptor_selection_and_ambiguity(self):
        units=extension_units(descriptors());unit=select_camera_extension(units,configuration=1)
        self.assertEqual((unit.unit,unit.interface,unit.guid),(6,0,PROPERTY_SET_GUID_BYTES))
        self.assertTrue(unit.supports(2));self.assertFalse(unit.supports(3))
        with self.assertRaises(ValueError):select_camera_extension(units*2,configuration=1)
        with self.assertRaises(ValueError):select_camera_extension(units,configuration=2)
        streaming=descriptors().replace(bytes((14,1,0,0)),bytes((14,2,0,0)))
        self.assertEqual(extension_units(streaming),())

    def test_malformed_descriptor_stream_is_rejected(self):
        for data in (b'\x00\x04',descriptors()[:-1],b'\x01',b'\x01\x02'):
            with self.assertRaises(ValueError):extension_units(data)

    def test_explicit_negotiation_and_mode_query_use_recovered_property(self):
        unit=select_camera_extension(extension_units(descriptors()),configuration=1);calls=[]
        def driver(fd,code,request):
            calls.append((request.query,request.size))
            self.assertEqual((fd,code,request.unit,request.selector),(19,UVCIOC_CTRL_QUERY,6,2))
            if request.query==0x85:request.data[0]=64;request.data[1]=0
            elif request.query==0x86:request.data[0]=3
            elif request.query==1:self.assertEqual(bytes(request.data[:13]),bytes.fromhex('51a26004018018111490010001'))
            elif request.query==0x81:
                request.data[0]=0x56;request.data[17]=1
            else:self.fail('Unexpected ioctl query')
            return 0
        with patch('sranipal_linux.lip_uvc.fcntl.ioctl',side_effect=driver):
            operation=UvcPropertyOperation(19,unit)
            self.assertEqual(calls,[])
            with self.assertRaises(RuntimeError):operation(property_header('get',0),bytes(64))
            length=operation.negotiate()
            result=query_camera_packing_with_property_operation(length,0,operation,lambda _:self.fail('Unexpected retry'))
        self.assertTrue(result.validated_mode)
        self.assertEqual(calls,[(0x85,2),(0x86,1),(1,64),(0x81,64)])

    def test_ioctl_failure_does_not_become_false_success_or_retry(self):
        unit=extension_units(descriptors())[0];operation=UvcPropertyOperation(19,unit)
        with patch('sranipal_linux.lip_uvc.fcntl.ioctl',side_effect=OSError('ioctl failed')) as call:
            with self.assertRaises(OSError):operation.negotiate()
            self.assertEqual(call.call_count,1)
        self.assertIsNone(operation.report_length)
