"""Native camera ABI and adapter checks. No camera device is opened."""
import ctypes as C
import errno
import gc
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from sranipal_linux.lip_discovery import FacialCameraCandidate,FacialCameraChanged
from sranipal_linux.lip_capture import FacialCaptureError,FacialFrameWaitTimeout
from sranipal_linux.lip_v4l2 import FacialV4L2Capture
from sranipal_linux.rust_v4l2 import RustFacialV4L2Capture,library
from sranipal_linux.rust_usb_io import Response
from sranipal_linux.v4l2_backend import v4l2_backend

CANDIDATE=FacialCameraCandidate('/dev/video7','0bb4:0321','HTC Multimedia Camera',0,'/sys/usb/1-2/1-2:1.0',0,b'unit-A')

class Boundary:
    def __init__(self):
        self.opens=[];self.calls=[];self.closes=[];self.errors={};self.open_error=0;self.close_error=0
        self.state=0;self.sequence=0;self.wait=None;self.fps=True;self.on_call=None
    def srl_v4l2_open(self,raw,length,response):
        self.opens.append(C.string_at(raw,length).split(b'\0'))
        C.cast(response,C.POINTER(Response))[0]=Response(value=42)
        return self.open_error
    def srl_v4l2_call(self,handle,op,timeout,output,capacity,response):
        self.calls.append((handle,op,timeout))
        if self.on_call:self.on_call(op)
        if op==4 and self.wait:self.wait()
        status,number=self.errors.get(op,(0,0));answer=Response(errno=number);raw=b''
        if not status:
            if op==0:
                raw=struct.pack('<8I5Qd',self.state,int(self.state==2),804,2,self.sequence,1,99,0,1,2,3,4,5,6.25)
            elif op==1:answer.value=7
            elif op==2:self.state=1
            elif op==3:self.state=2
            elif op==4:
                raw=struct.pack('<IIQQII',self.sequence,99,10_020_000_000,10_000_000_000,1,2)+bytes(range(256))*1250
                self.sequence+=1
            elif op in (5,6):self.state=3
            elif op==7:
                answer.flags=int(self.fps);answer.value=struct.unpack('<Q',struct.pack('<d',60000/1001))[0]
        if raw: C.memmove(output,raw,len(raw))
        answer.written=len(raw);C.cast(response,C.POINTER(Response))[0]=answer
        return status
    def srl_v4l2_close(self,handle,response):
        self.closes.append(handle);C.cast(response,C.POINTER(Response))[0]=Response(errno=self.close_error)
        return 12 if self.close_error else 0

class NativeV4L2Tests(unittest.TestCase):
    def make(self, fake=None, **kwargs):
        fake=fake or Boundary()
        with patch('sranipal_linux.rust_v4l2.library',return_value=fake):
            capture=FacialV4L2Capture(CANDIDATE,io_backend='rust',**kwargs)
        self.addCleanup(capture.close)
        return fake,capture

    def test_factory_pins_library_preserves_frames_timestamps_and_stats(self):
        fake,capture=self.make()
        self.assertIsInstance(capture,RustFacialV4L2Capture)
        self.assertEqual(fake.opens,[[b'/dev/video7',b'/sys/usb/1-2/1-2:1.0',b'0bb4:0321',b'HTC Multimedia Camera',b'0',b'756e69742d41',b'/sys']])
        self.assertEqual([op for _,op,_ in fake.calls],[1,2,3])
        with patch('sranipal_linux.rust_v4l2.library',side_effect=AssertionError('library changed')):
            sample=capture.read()
            self.assertEqual((sample.sequence,sample.device_sequence,sample.host_monotonic_ns,sample.device_monotonic_ns,sample.timestamp_source),(0,99,10_020_000_000,10_000_000_000,'start-of-exposure'))
            self.assertEqual(sample.pixels,bytes(range(256))*1250)
            self.assertEqual((capture.sequence,capture.stride,capture.last_driver_sequence),(1,804,99))
            self.assertEqual((capture.damaged_frames,capture.short_frames,capture.missing_driver_frames,capture.superseded_frames,capture.driver_sequence_discontinuities,capture.driver_frame_age_ms),(1,2,3,4,5,6.25))
            self.assertAlmostEqual(capture.reported_fps(),60000/1001);fake.fps=False;self.assertIsNone(capture.reported_fps())
        capture.close();capture.close();self.assertEqual(fake.closes,[42]);self.assertFalse(capture.streaming)
        self.assertIsNone(capture.fd);self.assertIsNone(capture.reported_fps());self.assertEqual(capture.sequence,1)
        self.assertEqual(sample.pixels[:2],b'\0\1')
        with self.assertRaises(FacialCaptureError):capture.read()

    def test_sensor_configuration_and_packing_follow_existing_cleanup_order(self):
        events=[];fake=Boundary();fake.on_call=lambda op:events.append(f'native:{op}')
        with patch('sranipal_linux.lip_uvc.FacialStreamControl') as factory:
            control=factory.return_value
            control.configure_sensor.side_effect=lambda:events.append('configure')
            control.release_sensor.side_effect=lambda:events.append('release')
            control.set_enabled.side_effect=lambda enabled,**kwargs:events.append(('enable',enabled,kwargs)) or {'last_marker':85}
            def packing(fd):self.assertEqual(fd,7);events.append('packing');return True
            fake,capture=self.make(fake,configure_facial_sensor=True,packing_query=packing)
            self.assertTrue(capture.detected_swap_halves);self.assertEqual(capture.stream_start_exchange,{'last_marker':85})
            factory.assert_called_once_with(CANDIDATE,7)
            self.assertEqual(events,['native:1','configure','packing','native:2','native:3',('enable',True,{'wait_for_reply':True})])
            events.clear();capture.close()
            self.assertEqual(events,['native:0',('enable',False,{'wait_for_reply':True}),'native:5','native:6','release',('enable',False,{'wait_for_reply':True})])
            self.assertEqual(fake.closes,[42])

    def test_failed_start_and_sensor_release_still_complete_cleanup(self):
        from sranipal_linux.lip_uvc import FacialSensorControlError
        for operation in (2,3):
            fake=Boundary();fake.errors[operation]=(12,errno.EIO)
            with patch('sranipal_linux.lip_uvc.FacialStreamControl') as factory,patch('sranipal_linux.rust_v4l2.library',return_value=fake):
                with self.assertRaises(FacialSensorControlError):FacialV4L2Capture(CANDIDATE,io_backend='rust',configure_facial_sensor=True)
                factory.return_value.release_sensor.assert_called_once()
                factory.return_value.set_enabled.assert_called_once_with(False,wait_for_reply=True)
                self.assertIn(6,[op for _,op,_ in fake.calls]);self.assertEqual(fake.closes,[42])
        with patch('sranipal_linux.lip_uvc.FacialStreamControl') as factory:
            fake,capture=self.make(configure_facial_sensor=True)
            factory.return_value.release_sensor.side_effect=FacialSensorControlError('release failed')
            with self.assertRaisesRegex(FacialSensorControlError,'release failed'):capture.close()
            self.assertEqual(fake.closes,[42]);capture.close()

    def test_enable_only_switch_and_finalization(self):
        fake=Boundary()
        with patch('sranipal_linux.lip_uvc.FacialStreamControl') as factory,patch('sranipal_linux.rust_v4l2.library',return_value=fake):
            capture=FacialV4L2Capture(CANDIDATE,io_backend='rust',enable_facial_stream=True)
            self.assertEqual([call.args for call in factory.return_value.set_enabled.call_args_list],[(True,)])
            del capture;gc.collect()
            self.assertEqual([call.args for call in factory.return_value.set_enabled.call_args_list],[(True,),(False,)])
            self.assertEqual(fake.closes,[42])

    def test_failed_streamoff_runs_sensor_release_before_final_owner_close(self):
        with patch('sranipal_linux.lip_uvc.FacialStreamControl') as factory:
            fake,capture=self.make(configure_facial_sensor=True)
            fake.errors[5]=(12,errno.EIO);fake.errors[6]=(12,errno.EIO)
            def release():self.assertEqual(fake.closes,[])
            factory.return_value.release_sensor.side_effect=release
            with self.assertRaises(OSError):capture.close()
            factory.return_value.release_sensor.assert_called_once()
            self.assertEqual(fake.closes,[42])

    def test_validation_and_native_error_types(self):
        fake=Boundary()
        with patch('sranipal_linux.rust_v4l2.library',return_value=fake):
            for kwargs in ({'timeout':0},{'timeout':float('nan')},{'timeout':86401},{'clock':lambda:0},{'opener':lambda *_:7},{'enable_facial_stream':1},{'packing_query':True}):
                with self.assertRaises((TypeError,ValueError)):FacialV4L2Capture(CANDIDATE,io_backend='rust',**kwargs)
            self.assertEqual(fake.opens,[])
            fake.open_error=14
            with self.assertRaises(FacialCameraChanged):FacialV4L2Capture(CANDIDATE,io_backend='rust')
        fake,capture=self.make()
        for status,error_type in [(20,FacialFrameWaitTimeout),(12,OSError),(13,FacialCaptureError),(5,FacialCaptureError)]:
            fake.errors[4]=(status,errno.ENODEV)
            with self.assertRaises(error_type):capture.read()
            self.assertEqual(fake.closes,[])
        fake.errors.clear();self.assertEqual(capture.read().sequence,0)
        fake.close_error=errno.EINTR
        with self.assertRaises(InterruptedError):capture.close()
        capture.close();self.assertEqual(fake.closes,[42])

    def test_close_serializes_with_read_and_never_closes_inflight_buffers(self):
        fake,capture=self.make();entered=threading.Event();release=threading.Event();closing=threading.Event();errors=[]
        def wait():
            entered.set()
            if not release.wait(2):raise AssertionError('test did not release read')
            self.assertEqual(fake.closes,[])
        fake.wait=wait
        def read():
            try:capture.read()
            except BaseException as error:errors.append(error)
        def close():closing.set();capture.close()
        reader=threading.Thread(target=read);reader.start();self.assertTrue(entered.wait(1))
        closer=threading.Thread(target=close);closer.start();self.assertTrue(closing.wait(1))
        try:self.assertEqual(fake.closes,[])
        finally:release.set();reader.join(1);closer.join(1)
        self.assertEqual(errors,[]);self.assertFalse(reader.is_alive());self.assertFalse(closer.is_alive());self.assertEqual(fake.closes,[42])

    def test_native_adapter_reaches_both_models_sdk_frames_and_previews(self):
        from sranipal_linux.lip_runtime import FacialRuntime
        fake=Boundary();published=[]
        def publish(frame,*,preview):published.append((frame,preview))
        with patch.dict(os.environ,SRANIPAL_LINUX_V4L2='rust'),patch('sranipal_linux.rust_v4l2.library',return_value=fake):
            with FacialRuntime.open(CANDIDATE,swap_halves=False,capture_backend='v4l2',version='both',publisher=publish,publish_preview=True) as runtime:
                result=runtime.step_device_monotonic()
                self.assertEqual([(frame.frame,frame.time) for frame in result],[(1,10000),(1,10000)]);self.assertEqual(len(published),2)
                self.assertEqual([len(preview) for _,preview in published],[320000,320000])
                self.assertEqual(runtime.frames_published,1)
        self.assertEqual(fake.closes,[42])

    def test_selector_preflights_before_discovery_and_does_not_follow_numerics(self):
        with patch.dict(os.environ,SRANIPAL_LINUX_V4L2='python',SRANIPAL_LINUX_LIP_NUMERICS='rust'):
            self.assertEqual(v4l2_backend(),'python')
        with self.assertRaises(ValueError):v4l2_backend('auto')
        from sranipal_linux.lip_service_cli import parser,run
        args=parser().parse_args(['--node','auto','--capture-backend','v4l2','--packing','native','--version','both','--timestamp','host-monotonic'])
        with patch.dict(os.environ,SRANIPAL_LINUX_V4L2='rust'),patch('sranipal_linux.rust_v4l2.library',side_effect=RuntimeError('missing capture symbols')):
            with self.assertRaisesRegex(RuntimeError,'missing capture symbols'):run(args,discover=lambda:self.fail('discovery before preflight'))

    def test_built_abi_bounds_and_ioctl_layout_match_linux_headers(self):
        lib=library();raw=C.create_string_buffer(b'X'*320032,320032);response=Response(7,8,9,10);saved=bytes(response)
        for op,timeout,capacity,status in [(0,0,79,1),(0,0,80,5),(4,1,320031,1),(4,0,320032,1),(4,float('nan'),320032,1),(4,86401,320032,1),(4,1,320032,5),(2,1,0,1),(8,0,0,1)]:
            self.assertEqual(lib.srl_v4l2_call(0,op,timeout,raw,capacity,C.byref(response)),status)
        self.assertEqual(lib.srl_v4l2_call(0,0,0,raw,80,C.cast(raw,C.POINTER(Response))),1)
        self.assertEqual(lib.srl_v4l2_open(b'bad',3,C.byref(response)),1)
        self.assertEqual(bytes(response),saved)
        malformed=b'\0'.join((b'/dev/null',b'/sys/iface',b'0bb4:0321',b'camera',b'-',b'-',b'/sys'))
        self.assertEqual(lib.srl_v4l2_open(malformed,len(malformed),C.byref(response)),10)
        self.assertEqual(raw.raw,b'X'*320032)
        # Invalid ABI preserves Response; driver validation updates it.
        self.assertEqual(response.errno,0);self.assertEqual(response.value,0)
        self.assertEqual(lib.srl_v4l2_close(0,C.byref(response)),0)
        function=lib.srl_v4l2_ioctls;function.argtypes=[C.POINTER(C.c_uint64),C.c_size_t];function.restype=C.c_int32
        values=(C.c_uint64*9)();self.assertEqual(function(values,9),0)
        source='''#include <time.h>
#include <linux/videodev2.h>
#include <sys/ioctl.h>
#include <stddef.h>
#include <stdio.h>
#include "sranipal_v4l2.h"
int main(void){unsigned long a[]={VIDIOC_QUERYCAP,VIDIOC_S_FMT,VIDIOC_REQBUFS,VIDIOC_QUERYBUF,VIDIOC_QBUF,VIDIOC_DQBUF,VIDIOC_STREAMON,VIDIOC_STREAMOFF,VIDIOC_G_PARM};
for(int i=0;i<9;i++)printf("%lu ",a[i]);
printf("%zu %zu %zu %zu %zu %zu %zu %zu %zu %zu",sizeof(struct v4l2_format),sizeof(struct v4l2_buffer),sizeof(struct v4l2_requestbuffers),sizeof(struct v4l2_streamparm),offsetof(struct v4l2_format,fmt),offsetof(struct v4l2_buffer,timestamp),offsetof(struct v4l2_buffer,sequence),offsetof(struct v4l2_buffer,m),offsetof(struct v4l2_buffer,length),offsetof(struct v4l2_capability,device_caps));return 0;}'''
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'abi.c';path.write_text(source);program=Path(directory)/'abi'
            subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-I',str(Path(__file__).resolve().parents[1]/'rust/include'),str(path),'-o',str(program)],check=True,capture_output=True)
            actual=list(map(int,subprocess.check_output([str(program)],text=True).split()))
        self.assertEqual(list(values),actual[:9]);self.assertEqual(actual[9:],[208,88,20,204,8,24,56,64,72,88])

if __name__=='__main__':unittest.main()
