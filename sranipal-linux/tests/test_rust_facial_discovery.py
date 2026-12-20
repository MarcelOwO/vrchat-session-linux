"""Native facial discovery uses only temporary sysfs fixtures or fake C calls."""
import ctypes as C
from dataclasses import replace
import errno
import os
from pathlib import Path
import random
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from sranipal_linux import rust_facial_discovery as native
from sranipal_linux.facial_discovery_backend import facial_discovery_backend
from sranipal_linux.lip_discovery import (FacialCameraCandidate, discover_facial_cameras, select_facial_camera,
    select_reconnected_camera, FacialCameraNotFound, FacialDiscoveryError, FacialCameraChanged)
from sranipal_linux.rust_usb_io import Response

BASE = FacialCameraCandidate('/dev/video7','0bb4:0321','HTC Multimedia Camera',0,'/sys/usb/unit/iface',0,b'A\xff')


def add(root,index,name,vid='0bb4',pid='0321',serial=b'A\xff\n',video_index='0\n'):
    usb=root/'devices'/str(index);interface=usb/'interface';interface.mkdir(parents=True)
    (usb/'idVendor').write_text(vid);(usb/'idProduct').write_text(pid)
    if serial is not None:(usb/'serial').write_bytes(serial)
    entry=root/'class/video4linux'/f'video{index}';entry.mkdir(parents=True)
    (entry/'device').symlink_to(interface);(entry/'name').write_text(name)
    if video_index is not None:(entry/'index').write_text(video_index)


class Boundary:
    def __init__(self):self.calls=[];self.status=0;self.number=0;self.flags=1;self.value=0
    def srl_facial_select(self,raw,length,mode,flags,selector,selector_length,response):
        self.calls.append(('select',native._decode(C.string_at(raw,length)),mode,flags,C.string_at(selector,selector_length)))
        C.cast(response,C.POINTER(Response))[0]=Response(errno=self.number,value=self.value);return self.status
    def srl_facial_probe(self,raw,length,response):
        self.calls.append(('probe',C.string_at(raw,length)))
        C.cast(response,C.POINTER(Response))[0]=Response(errno=self.number,flags=self.flags,value=self.value);return self.status


class NativeFacialDiscoveryTests(unittest.TestCase):
    def test_sysfs_inventory_matches_python_and_grows_output_without_device_io(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for i in range(180):
                add(root,i,'other' if i%3==0 else 'USB Camera-OV580' if i%3==1 else 'HTC Multimedia Camera',
                    '0BB4' if i%3==0 else '05a9','0321' if i%3==0 else '0581',
                    None if i%7==0 else bytes([i,255,10,10]),None if i%5==0 else 'bad' if i%11==0 else str(i%2))
            broken=root/'class/video4linux/video999';broken.mkdir();(broken/'name').write_text('HTC Multimedia Camera')
            (root/'class/video4linux/video999no').mkdir()
            with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='python'):expected=discover_facial_cameras(root)
            with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='rust'):actual=discover_facial_cameras(root)
            self.assertEqual(actual,expected);self.assertEqual(len(actual),180)
            self.assertEqual(native.discover(root/'missing'),())

    def test_unusable_metadata_never_becomes_weaker_identity_or_absent_camera(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);add(root,1,'HTC Multimedia Camera',video_index='-1')
            serial = root/'devices/1/serial'
            index = root/'class/video4linux/video1/index'
            for backend in ('python', 'rust'):
                with self.subTest(backend=backend), patch.dict(os.environ, SRANIPAL_LINUX_FACIAL_DISCOVERY=backend):
                    serial.write_bytes(b'A')
                    index.write_text('-1')
                    with self.assertRaises(ValueError):
                        discover_facial_cameras(root)
                    for attr in (serial, index):
                        serial.write_bytes(b'A')
                        index.write_text('0')
                        attr.write_bytes(b'1' * 4097)
                        with self.assertRaises(OSError) as exc:
                            discover_facial_cameras(root)
                        self.assertEqual(exc.exception.errno, errno.EOVERFLOW)
                        if os.geteuid() != 0:
                            attr.chmod(0)
                            try:
                                with self.assertRaises(PermissionError):
                                    discover_facial_cameras(root)
                            finally:
                                attr.chmod(0o600)

    def test_fingerprint_matches_python_for_unicode_controls_and_raw_serials(self):
        rng=random.Random(912)
        chars='ABC\\\"\n\t\b\f\r\x1c\x7f\x80é中😀/'
        for i in range(250):
            name=''.join(rng.choice(chars) for _ in range(18))
            camera=replace(BASE,name=name,sysfs_device='/tmp/'+''.join(rng.choice(chars) for _ in range(18)),
                           usb_id=None if i%3==0 else BASE.usb_id,video_index=None if i%4==0 else i,
                           usb_serial=None if i%5==0 else rng.randbytes(i%32))
            with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='python'):expected=camera.camera_id
            with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='rust'):actual=camera.camera_id
            self.assertEqual(actual,expected)
            self.assertEqual(native.metadata(replace(camera,node='/dev/video999')),actual)

    def test_pure_selection_returns_original_objects_and_rejects_ambiguity(self):
        preferred=replace(BASE,node='/dev/video8');fallback=replace(BASE,node='/dev/video9',priority=1,name='USB Camera-OV580')
        with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='rust'):
            self.assertIs(select_facial_camera([fallback,BASE]),BASE)
            self.assertIs(select_facial_camera([BASE,preferred],node=preferred.node),preferred)
            with self.assertRaises(FacialDiscoveryError):select_facial_camera([BASE,preferred])
            with self.assertRaises(FacialCameraNotFound):select_facial_camera([],node='auto')
            self.assertIs(select_reconnected_camera([preferred],BASE),preferred)
            with self.assertRaises(FacialDiscoveryError):select_reconnected_camera([replace(preferred,usb_serial=b'other')],BASE)

    def test_selection_and_probe_adapters_route_without_python_syscalls(self):
        from sranipal_linux.lip_v4l2 import probe_capture_node
        boundary=Boundary();other=replace(BASE,node='/dev/video8');boundary.value=1
        with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='rust'),patch.object(native,'library',return_value=boundary),patch('sranipal_linux.lip_v4l2.os.open',side_effect=AssertionError('Python opened device')):
            self.assertIs(select_facial_camera([BASE,other],node='auto',require_confirmed_format=True),other)
            self.assertEqual(boundary.calls[-1][2:4],(2,1))
            self.assertIs(select_reconnected_camera([BASE,other],BASE),other)
            self.assertEqual(boundary.calls[-1][2:4],(3,0))
            self.assertEqual(boundary.calls[-1][4],native.record(BASE))
            self.assertTrue(probe_capture_node(BASE));boundary.value=0;self.assertFalse(probe_capture_node(BASE))
            boundary.flags=0;self.assertIsNone(probe_capture_node(BASE))
            for status,number,error in [(14,0,FacialCameraChanged),(12,errno.EACCES,PermissionError),(12,errno.ENODEV,OSError)]:
                boundary.status=status;boundary.number=number
                with self.assertRaises(error):probe_capture_node(BASE)
            boundary.status=21
            with self.assertRaises(FacialCameraNotFound):select_facial_camera([BASE],node='auto')

    def test_preflight_and_invalid_arguments_never_enumerate_or_probe(self):
        from sranipal_linux.lip_service_cli import parser,run
        args=parser().parse_args(['--version','both','--packing','native','--timestamp','host-monotonic'])
        with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='rust'),patch.object(native,'library',side_effect=RuntimeError('discovery symbols absent')):
            with self.assertRaisesRegex(RuntimeError,'symbols absent'):run(args,discover=lambda:self.fail('discovery before preflight'))
        with patch.dict(os.environ,SRANIPAL_LINUX_FACIAL_DISCOVERY='python',SRANIPAL_LINUX_V4L2='rust'):
            self.assertEqual(facial_discovery_backend(),'python')
        with self.assertRaises(ValueError):facial_discovery_backend('auto')
        for camera in [replace(BASE,video_index=-1),replace(BASE,name='bad\0'),replace(BASE,video_index=True)]:
            with self.assertRaises(ValueError):native.record(camera)

    def test_c_abi_bounds_preserve_buffers_and_try_format_matches_headers(self):
        lib=native.library();response=Response(7,8,9,10);saved=bytes(response);out=C.create_string_buffer(b'X'*64,64)
        raw=native.record(BASE)
        self.assertEqual(lib.srl_facial_metadata(0,raw,len(raw),out,63,C.byref(response)),1)
        self.assertEqual(lib.srl_facial_select(b'\0'*4,4,4,0,b'',0,C.byref(response)),1)
        self.assertEqual(lib.srl_facial_probe(b'bad',3,C.byref(response)),1)
        self.assertEqual(bytes(response),saved);self.assertEqual(out.raw,b'X'*64)
        self.assertEqual(lib.srl_facial_metadata(0,raw,len(raw),out,64,C.cast(out,C.POINTER(Response))),1)
        lib.srl_facial_probe_ioctl.argtypes=[];lib.srl_facial_probe_ioctl.restype=C.c_uint64
        source='''#include <time.h>
#include <linux/videodev2.h>
#include <sys/ioctl.h>
#include <stdio.h>
#include "sranipal_facial_discovery.h"
int main(void){printf("%lu",(unsigned long)VIDIOC_TRY_FMT);return 0;}'''
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'abi.c';path.write_text(source);binary=Path(directory)/'abi'
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-I',str(Path(__file__).resolve().parents[1]/'rust/include'),str(path),'-o',str(binary)],check=True,capture_output=True)
            actual=int(subprocess.check_output([str(binary)],text=True))
        self.assertEqual(lib.srl_facial_probe_ioctl(),actual)

if __name__=='__main__':unittest.main()
