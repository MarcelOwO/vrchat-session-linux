"""Production helper against link-time doubles: no runtime/display/device I/O."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import time
import unittest


class OpenXRNativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which('cc')
        headers=('openxr/openxr.h','EGL/egl.h','GL/gl.h')
        if compiler is None or not all((Path('/usr/include')/header).exists() for header in headers):
            raise unittest.SkipTest('Optional OpenXR native build headers/compiler unavailable')
        cls.directory = tempfile.TemporaryDirectory(prefix='sranipal-openxr-native-test-')
        cls.addClassCleanup(cls.directory.cleanup)
        cls.program = Path(cls.directory.name)/'mock-overlay'
        root = Path(__file__).resolve().parents[1]
        subprocess.run([compiler,'-std=c11','-O2','-Wall','-Wextra','-Werror',
                        str(root/'native/openxr_overlay.c'),str(root/'tests/native_openxr_mock.c'),
                        '-lm','-o',str(cls.program)],check=True,capture_output=True)

    @contextmanager
    def child(self, mode='', *, hello=True, interactive=False):
        with tempfile.TemporaryDirectory(prefix='sranipal-openxr-native-log-') as directory:
            log = Path(directory)/'calls'
            env = dict(os.environ,SRXR_TEST_LOG=str(log),SRXR_TEST_CASE=mode)
            args = [str(self.program)] + (['--interactive'] if interactive else [])
            process = subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE,env=env)
            try:
                if hello:
                    self.assertEqual(self.reply(process),(0,b'SRXR1'))
                yield process,log
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill();process.wait(timeout=2)
                stderr=process.stderr.read()
                for stream in (process.stdin,process.stdout,process.stderr):
                    stream.close()
                self.assertEqual(stderr,b'','Unexpected native mock assertion/sanitizer diagnostic')

    def exact(self,process,count):
        result=bytearray()
        until=time.monotonic()+3
        while len(result)<count:
            remaining=until-time.monotonic()
            self.assertGreater(remaining,0,'Timed out reading mocked native helper')
            ready,_,_=select.select([process.stdout],[],[],remaining)
            self.assertTrue(ready,'Mocked native helper did not reply')
            data=os.read(process.stdout.fileno(),count-len(result))
            if not data:
                process.wait(timeout=2)
                self.fail(process.stderr.read().decode(errors='replace') or 'Mocked helper exited before replying')
            result.extend(data)
        return bytes(result)

    def reply(self,process):
        status,length=struct.unpack('<iI',self.exact(process,8))
        self.assertLessEqual(length,512)
        return status,self.exact(process,length)

    def request(self,process,operation,handle=0,payload=b''):
        process.stdin.write(struct.pack('<III',operation,handle,len(payload))+payload)
        process.stdin.flush()
        return self.reply(process)

    def finish(self,process):
        self.assertEqual(self.request(process,9),(0,b''))
        self.assertEqual(process.wait(timeout=2),0)

    @staticmethod
    def pointer_state(log, generation, focused=1, left=(1,0,0,0), right=(1,0,0,0)):
        values = (generation, focused, *left, *right)
        pending = log.with_suffix('.next')
        pending.write_text(' '.join(map(str, values)))
        pending.replace(log.with_suffix('.input'))

    def wait_logged(self, log, line):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if line in log.read_text().splitlines():
                return
            time.sleep(.002)
        self.fail(f'Mocked runtime did not reach {line}: {log.read_text()[-1400:]}')

    def test_interactive_bindings_queued_edges_release_outside_and_focus_loss(self):
        with self.child(interactive=True) as (process, log):
            self.assertIn('attach-actions', log.read_text())
            handle, = struct.unpack('<I', self.request(process,1)[1])
            self.assertEqual(self.request(process,10,999)[0],1)
            self.assertEqual(self.request(process,10,handle,b'oops')[0],1)
            self.assertEqual(self.request(process,3,handle,struct.pack('<f',1.)),(0,b''))
            self.assertEqual(self.request(process,7,handle,struct.pack('<II',20,10)+bytes(800)),(0,b''))
            self.assertEqual(self.request(process,5,handle),(0,b''))

            def read():
                status, data = self.request(process,10,handle)
                self.assertEqual(status,0)
                return list(struct.iter_unpack('<IIff',data))

            # Activating with a held trigger and the first release supply no click.
            self.pointer_state(log,1,left=(1,1,0,0))
            read()
            self.wait_logged(log,'sync 1')
            self.pointer_state(log,2)
            self.wait_logged(log,'sync 2')
            edge,left,right=read()
            self.assertEqual(edge[0],0)
            self.assertEqual((left,right),((1,0,10.,5.),(1,0,10.,5.)))

            # Both clicks complete entirely between application polls.
            for generation,lp,rp,rx in ((3,1,0,0),(4,0,1,0),(5,0,0,2)):
                self.pointer_state(log,generation,left=(1,lp,.125,.125),right=(1,rp,rx,0))
                self.wait_logged(log,f'sync {generation}')
            self.assertEqual([read()[0] for _ in range(4)], [
                (1,0,12.5,2.5),(2,0,12.5,2.5),(1,1,10.,5.),(2,1,-1.,-1.)])

            self.pointer_state(log,6,left=(1,1,0,0))
            self.wait_logged(log,'sync 6')
            self.assertEqual(read()[0],(1,0,10.,5.))
            self.pointer_state(log,7,focused=0)
            self.wait_logged(log,'focus 0 generation 7')
            cancelled = [read(),read()]
            self.assertEqual([s[0][:2] for s in cancelled],[(3,0),(3,1)])
            self.assertEqual(cancelled[0][1],(0,0,-1.,-1.))
            self.pointer_state(log,8,left=(1,1,0,0))
            self.wait_logged(log,'sync 8')
            self.pointer_state(log,9)
            self.wait_logged(log,'sync 9')
            self.assertEqual(read()[0][0],0)
            self.finish(process)
            self.assertIn('destroy-session\ndestroy-action-set\ndestroy-instance',log.read_text())
            self.assertEqual(log.read_text().count('destroy-space\n'),3)

    def test_interactive_setup_failure_releases_partial_input_and_runtime(self):
        for mode, spaces in (('right-space-failure',2),('no-controller-profiles',1)):
            with self.subTest(mode=mode), self.child(mode,hello=False,interactive=True) as (process,log):
                self.assertEqual(self.reply(process)[0],1)
                self.assertEqual(process.wait(timeout=2),1)
                self.assertEqual(log.read_text().count('destroy-space\n'),spaces)
                self.assertIn('destroy-action-set',log.read_text())

    def test_default_helper_never_installs_controller_actions(self):
        with self.child() as (process,log):
            handle, = struct.unpack('<I',self.request(process,1)[1])
            self.assertEqual(self.request(process,10,handle)[0],1)
            self.finish(process)
            self.assertNotIn('action-set',log.read_text())

    def test_pure_self_test_never_calls_mocked_graphics_or_runtime(self):
        result=subprocess.run([str(self.program),'--self-test'],capture_output=True,text=True,check=True,timeout=2)
        self.assertEqual(result.stderr,'')
        self.assertEqual(json.loads(result.stdout),{'passed':True,'runtime_calls':0,'checks':11})

    def test_required_overlay_extension_fails_before_session_or_egl(self):
        with self.child('no-overlay',hello=False) as (process,log):
            status,error=self.reply(process)
            self.assertEqual(status,1)
            self.assertIn(b'no scene-session fallback',error)
            self.assertEqual(process.wait(timeout=2),1)
            self.assertEqual(log.read_text(),'extensions 1\n')

    def test_live_command_contract_handle_limit_upright_texture_and_cleanup(self):
        with self.child() as (process,log):
            handles=[]
            for _ in range(4):
                status,payload=self.request(process,1)
                self.assertEqual(status,0);handles.append(struct.unpack('<I',payload)[0])
            self.assertEqual(len(set(handles)),4)
            self.assertEqual(self.request(process,1)[0],1)
            handle=handles[0]
            status,error=self.request(process,5,handle)
            self.assertEqual(status,1);self.assertIn(b'texture',error)
            self.assertEqual(self.request(process,3,handle,struct.pack('<f',float('nan')))[0],1)
            self.assertEqual(self.request(process,3,999,struct.pack('<f',.2))[0],1)
            self.assertEqual(self.request(process,4,handle,struct.pack('<3f',0,0,1))[0],1)
            self.assertEqual(self.request(process,7,handle,struct.pack('<II',2,2)+bytes(15))[0],1)
            texture=struct.pack('<II',2,2)+bytes([11])*8+bytes([22])*8
            self.assertEqual(self.request(process,7,handle,texture),(0,b''))
            self.assertEqual(self.request(process,3,handle,struct.pack('<f',.25)),(0,b''))
            self.assertEqual(self.request(process,4,handle,struct.pack('<3f',-.2,.1,-1)),(0,b''))
            self.assertEqual(self.request(process,5,handle),(0,b''))
            self.assertIn('layers 1\n',log.read_text())  # Reply follows submitted target.
            self.assertEqual(self.request(process,6,handle),(0,b''))
            self.assertEqual(self.request(process,7,handle,texture),(0,b''))
            self.assertEqual(self.request(process,7,handle,struct.pack('<II',3,1)+bytes([33])*12),(0,b''))
            status,value=self.request(process,8)
            self.assertEqual(status,0);self.assertAlmostEqual(struct.unpack('<f',value)[0],.064,places=6)
            self.assertEqual(self.request(process,2,handle),(0,b''))
            self.assertEqual(self.request(process,5,handle)[0],1)
            self.finish(process)
            calls=log.read_text()
            self.assertIn('overlay-session 100\n',calls)
            self.assertIn('upload 2 2 22 11\n',calls)
            self.assertEqual(calls.count('swapchain 2 2\n'),1)
            self.assertEqual(calls.count('destroy-swapchain\n'),2)
            self.assertIn('destroy-space\ndestroy-session\ndestroy-instance\ndestroy-egl\n',calls)

    def test_fragmented_header_and_large_texture_are_buffered(self):
        with self.child() as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            payload=struct.pack('<II',512,512)+bytes([17])*(512*512*4)
            message=struct.pack('<III',7,handle,len(payload))+payload
            process.stdin.write(message[:5]);process.stdin.flush()
            self.assertFalse(select.select([process.stdout],[],[],.02)[0])
            for index in range(5,len(message),4096):
                process.stdin.write(message[index:index+4096]);process.stdin.flush()
            self.assertEqual(self.reply(process),(0,b''))
            self.assertIn('upload 512 512 17 17\n',log.read_text())
            self.finish(process)

    def test_oversized_header_and_partial_eof_fail_without_upload(self):
        for packet in (struct.pack('<III',7,1,4*1024*1024+1),struct.pack('<III',4,1,12)+bytes(2)):
            with self.subTest(packet=packet),self.child() as (process,log):
                process.stdin.write(packet);process.stdin.close()
                self.assertEqual(self.reply(process)[0],1)
                self.assertEqual(process.wait(timeout=2),1)
                self.assertNotIn('upload ',log.read_text())
                self.assertIn('destroy-session\n',log.read_text())

    def test_unavailable_ipd_is_nonfatal_status_two(self):
        with self.child('no-ipd') as (process,_):
            self.assertEqual(self.request(process,8)[0],2)
            self.assertEqual(self.request(process,1)[0],0)
            self.finish(process)

    def test_runtime_loss_is_not_reported_as_unavailable_ipd(self):
        for mode in ('locate-failure','session-loss-pending'):
            with self.subTest(mode=mode),self.child(mode,hello=False) as (process,log):
                self.assertEqual(self.reply(process)[0],1)
                self.assertEqual(process.wait(timeout=2),1)
                self.assertIn('destroy-session\n',log.read_text())

    def test_startup_waits_for_renderable_frame(self):
        with self.child('hidden-then-visible') as (process,log):
            self.assertIn('frame 1 render=0\n',log.read_text())
            self.assertIn('frame 3 render=1\n',log.read_text())
            self.finish(process)
        with self.child('never-rendering',hello=False) as (process,log):
            self.assertFalse(select.select([process.stdout],[],[],.05)[0])
            process.terminate();self.assertEqual(process.wait(timeout=2),0)
            self.assertEqual(process.stdout.read(),b'')
            self.assertIn('frame 1 render=0\n',log.read_text())

    def test_lost_rendering_is_fatal_after_readiness(self):
        with self.child('lost-rendering') as (process,log):
            status,error=self.reply(process)
            self.assertEqual(status,1);self.assertIn(b'no longer rendering',error)
            self.assertEqual(process.wait(timeout=2),1)
            self.assertIn('destroy-session\n',log.read_text())

    def test_failed_target_submission_replaces_success_acknowledgement(self):
        with self.child('end-failure-on-show') as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            self.assertEqual(self.request(process,7,handle,struct.pack('<II',1,1)+bytes([255])*4),(0,b''))
            status,error=self.request(process,5,handle)
            self.assertEqual(status,1);self.assertIn(b'xrEndFrame failed',error)
            self.assertEqual(process.wait(timeout=2),1)
            self.assertIn('layers 1\n',log.read_text())

    def test_repeated_show_waits_for_its_own_frame(self):
        with self.child('end-failure-on-second-target-frame') as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            texture=struct.pack('<II',1,1)+bytes([255])*4
            self.assertEqual(self.request(process,7,handle,texture),(0,b''))
            # Both requests are available before the first target frame is submitted.
            process.stdin.write(struct.pack('<III',5,handle,0)*2)
            process.stdin.flush()
            self.assertEqual(self.reply(process),(0,b''))
            status,error=self.reply(process)
            self.assertEqual(status,1);self.assertIn(b'xrEndFrame failed',error)
            self.assertEqual(process.wait(timeout=2),1)

    def test_final_show_is_submitted_when_writer_closes_stdin(self):
        with self.child() as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            texture=struct.pack('<II',1,1)+bytes([255])*4
            self.assertEqual(self.request(process,7,handle,texture),(0,b''))
            # Make both the command and EOF readable in a single input iteration.
            process.send_signal(signal.SIGSTOP)
            self.assertTrue(os.WIFSTOPPED(os.waitpid(process.pid,os.WUNTRACED)[1]))
            try:
                process.stdin.write(struct.pack('<III',5,handle,0))
                process.stdin.close()
            finally:
                process.send_signal(signal.SIGCONT)
            self.assertEqual(self.reply(process),(0,b''))
            self.assertIn('layers 1\n',log.read_text())
            self.assertEqual(process.wait(timeout=2),0)

    def test_signal_during_visible_update_cannot_acknowledge_an_empty_frame(self):
        with self.child('stop-on-texture-update') as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            self.assertEqual(self.request(process,7,handle,struct.pack('<II',1,1)+bytes(4)),(0,b''))
            self.assertEqual(self.request(process,5,handle),(0,b''))
            status,error=self.request(process,7,handle,struct.pack('<II',1,1)+bytes([42])*4)
            self.assertEqual(status,1);self.assertIn(b'stopped before submitting',error)
            self.assertEqual(process.wait(timeout=2),1)
            self.assertIn('layers 1\n',log.read_text())

    def test_image_wait_timeout_does_not_upload_or_release_unavailable_image(self):
        with self.child('image-timeout') as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            self.assertEqual(self.request(process,7,handle,struct.pack('<II',1,1)+bytes(4))[0],1)
            self.assertEqual(process.wait(timeout=2),1)
            self.assertNotIn('upload ',log.read_text());self.assertNotIn('release-image',log.read_text())

    def test_acquire_session_loss_is_not_hidden_by_a_successful_wait(self):
        with self.child('acquire-session-loss') as (process,log):
            handle=struct.unpack('<I',self.request(process,1)[1])[0]
            status,error=self.request(process,7,handle,struct.pack('<II',1,1)+bytes(4))
            self.assertEqual(status,1)
            self.assertIn(b'acquisition/wait did not complete',error)
            self.assertEqual(process.wait(timeout=2),1)
            calls=log.read_text()
            for forbidden in ('wait-image', 'upload ', 'release-image'):
                self.assertNotIn(forbidden,calls)
            self.assertIn('destroy-swapchain',calls)
            self.assertIn('destroy-session',calls)

    def test_python_visuals_and_pipe_transport_drive_production_helper_with_runtime_doubles(self):
        from unittest.mock import patch
        from sranipal_linux.openxr_calibration_presenter import OpenXRCalibrationPresenter
        from sranipal_linux.calibration_targets import UNITY_TO_OPENVR_AXES
        now = [0.]
        def sleep(seconds):
            now[0] += seconds
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory)/'calls'
            with patch.dict(os.environ, SRXR_TEST_LOG=str(log), SRXR_TEST_CASE=''), OpenXRCalibrationPresenter(
                    coordinate_map=UNITY_TO_OPENVR_AXES, command=[str(self.program)], animate=True,
                    clock=lambda:now[0], sleep=sleep) as presenter:
                process = presenter.transport.process
                presenter.present((0.,0.,1.),0,5)
                presenter.begin_running_hint()
                presenter.present((.2,.1,1.),1,5)
                presenter.point_collected()
                self.assertAlmostEqual(presenter.read_ipd().selected_meters(),.064)
                presenter.show_result(True)
            self.assertEqual(process.poll(),0)
            calls = log.read_text()
            self.assertIn('overlay-session 100\n',calls)
            self.assertIn('swapchain 64 64\n',calls)
            self.assertIn('swapchain 658 519\n',calls)
            self.assertIn('layers 2\n',calls)
            self.assertIn('destroy-session\ndestroy-instance\ndestroy-egl\n',calls)

    def test_presenter_cleanup_after_renderer_loss_preserves_handled_result(self):
        from unittest.mock import patch
        from sranipal_linux.openxr_calibration_presenter import OpenXRCalibrationPresenter
        from sranipal_linux.openxr_overlay_transport import OpenXROverlayError
        from sranipal_linux.calibration_targets import UNITY_TO_OPENVR_AXES
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, SRXR_TEST_LOG=str(Path(directory)/'calls'), SRXR_TEST_CASE='end-failure-on-show'):
            with OpenXRCalibrationPresenter(coordinate_map=UNITY_TO_OPENVR_AXES,
                                             command=[str(self.program)]) as presenter:
                process = presenter.transport.process
                with self.assertRaises(OpenXROverlayError) as caught:
                    presenter.present((0,0,1),0,5)
                self.assertEqual(caught.exception.status,1)
                self.assertIn('xrEndFrame failed',str(caught.exception))
                # A caller can now acknowledge its separate device Stop and
                # return that result; cleanup must not replace it with pipe EOF.
            self.assertIsNotNone(process.poll())


if __name__=='__main__':unittest.main()
