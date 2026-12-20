import ctypes as C
import unittest
from sranipal_linux.openvr_calibration_presenter import OpenVRCalibrationPresenter,OpenVROverlayError,Matrix34,_SLOTS

class Function:
    def __init__(self,fn):self.fn=fn
    def __call__(self,*args):return self.fn(*args)

class FakeOpenVR:
    def __init__(self):
        self.calls=[];self.fail=None;self.callbacks=[];self.table=(C.c_void_p*69)()
        self.dashboard_open = False
        self.next_handle = 123
        self.visible = set()
        visibility = C.CFUNCTYPE(C.c_bool, C.c_uint64)(lambda handle: handle in self.visible)
        self.callbacks.append(visibility)
        self.table[45] = C.cast(visibility, C.c_void_p)
        dashboard = C.CFUNCTYPE(C.c_bool)(lambda: self.dashboard_open)
        self.callbacks.append(dashboard)
        self.table[68] = C.cast(dashboard, C.c_void_p)
        def add(name,signature,fn):
            callback=C.CFUNCTYPE(C.c_int32,*signature)(fn);self.callbacks.append(callback)
            self.table[_SLOTS[name]]=C.cast(callback,C.c_void_p).value
        def call(name,*values):self.calls.append((name,*values));return 1 if self.fail==name else 0
        def create(key,name,handle):
            code=call('create',key,name)
            if not code:
                handle[0] = self.next_handle
                self.next_handle += 1
            return code
        add('create',(C.c_char_p,C.c_char_p,C.POINTER(C.c_uint64)),create)
        def display(name, handle):
            code = call(name, handle)
            if not code:
                if name == 'show':
                    self.visible.add(handle)
                else:
                    self.visible.discard(handle)
            return code
        for name in ('destroy','show','hide'):
            add(name,(C.c_uint64,),lambda handle,name=name:display(name,handle))
        add('width',(C.c_uint64,C.c_float),lambda handle,width:call('width',handle,width))
        def transform(handle,device,matrix):
            return call('transform',handle,device,tuple(tuple(row) for row in matrix.contents.m))
        add('transform',(C.c_uint64,C.c_uint32,C.POINTER(Matrix34)),transform)
        def absolute(handle,origin,matrix):
            return call('absolute',handle,origin,tuple(tuple(row) for row in matrix.contents.m))
        add('absolute',(C.c_uint64,C.c_int32,C.POINTER(Matrix34)),absolute)
        add('raw',(C.c_uint64,C.c_void_p,C.c_uint32,C.c_uint32,C.c_uint32),
            lambda handle,buffer,w,h,bpp:call('raw',handle,w,h,bpp))
        self.VR_InitInternal=Function(self.init);self.VR_GetGenericInterface=Function(self.get);self.VR_ShutdownInternal=Function(self.shutdown)
    def init(self,error,kind):self.calls.append(('init',kind));return 1
    def get(self,name,error):
        self.calls.append(('interface',name))
        if name == b'FnTable:IVRSystem_026':
            return None
        return C.addressof(self.table)
    def shutdown(self):self.calls.append(('shutdown',))

class PresenterTests(unittest.TestCase):
    def setUp(self):
        import os, tempfile
        from unittest.mock import patch
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict(os.environ, XDG_STATE_HOME=state.name)
        env.start()
        self.addCleanup(env.stop)

    mapping=((1,0,0,0),(0,1,0,0),(0,0,-1,0))
    def test_collection_requires_visibility_of_the_target_overlay(self):
        lib = FakeOpenVR()
        with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib) as presenter:
            with self.assertRaisesRegex(OpenVROverlayError, 'No calibration target'):
                presenter.confirm_visible_target()
            presenter.present((0., 0., 1.), 0, 5)
            presenter.confirm_visible_target()
            lib.visible = {presenter.handle + 1}
            with self.assertRaisesRegex(OpenVROverlayError, 'target is hidden'):
                presenter.confirm_visible_target()
        lib.table[45] = None
        with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib) as presenter:
            presenter.present((0., 0., 1.), 0, 5)
            with self.assertRaisesRegex(OpenVROverlayError, 'query unavailable'):
                presenter.confirm_visible_target()

    def test_hmd_relative_target_is_mapped_and_overlay_is_cleaned_up(self):
        lib=FakeOpenVR()
        with OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib) as presenter:
            presenter.present((.1,.2,1),0,3);presenter.clear()
        self.assertEqual(lib.calls[0],('init',2))
        self.assertEqual(lib.calls[1],('interface',b'FnTable:IVROverlay_028'))
        self.assertIn(('raw',123,64,64,4),lib.calls)
        matrix=next(item[3] for item in lib.calls if item[0]=='transform')
        self.assertAlmostEqual(matrix[0][3],.1);self.assertAlmostEqual(matrix[1][3],.2);self.assertEqual(matrix[2][3],-1.)
        self.assertEqual([item[0] for item in lib.calls[-5:]],['transform','show','hide','destroy','shutdown'])

    def test_finish_boards_render_reference_colors_and_hold_then_hide(self):
        import numpy as np
        for success, accent in ((True,(86,217,246)), (False,(222,45,45))):
            lib = FakeOpenVR()
            with self.subTest(success=success), OpenVRCalibrationPresenter(
                    'test', coordinate_map=self.mapping, library=lib) as presenter:
                def upload(handle, pixels, width, height, channels):
                    self.assertEqual((width,height,channels), (658,519,4))
                    image = np.frombuffer(C.string_at(pixels, width*height*4), dtype=np.uint8).reshape(height,width,4)
                    self.assertTrue(np.any(np.all(image[:height//2,:,:3] == accent, axis=2)))
                    self.assertTrue(np.any(np.all(image[height//2:,:,:3] == accent, axis=2)))
                    self.assertEqual(image[0,0,3], 0)
                    lib.calls.append(('raw-result',))
                    return 0
                presenter._functions['raw'] = upload
                presenter.wait = lambda seconds:lib.calls.append(('wait',seconds))
                presenter.show_result(success)
                ops = lib.calls[-7:]
                self.assertEqual([c[0] for c in ops], ['hide','raw-result','transform','width','show','wait','hide'])
                self.assertEqual(ops[-2][1], 3.)
                self.assertAlmostEqual(ops[3][2], .9212)
                self.assertAlmostEqual(ops[2][3][1][3], -.0326)
                self.assertEqual(ops[2][3][2][3], -2.)

    def test_finish_interruption_hides_result_and_releases_overlay(self):
        from unittest.mock import Mock
        lib = FakeOpenVR()
        with self.assertRaises(KeyboardInterrupt):
            with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib) as presenter:
                presenter.wait = Mock(side_effect=KeyboardInterrupt)
                presenter.show_result(False)
        self.assertEqual([item[0] for item in lib.calls[-4:]], ['show','hide','destroy','shutdown'])

    def test_running_hint_does_not_delay_processor_or_first_target(self):
        now = [0.]
        lib = FakeOpenVR()
        def sleep(seconds):
            now[0] += seconds
        with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib,
                                        animate=True, clock=lambda:now[0], sleep=sleep) as presenter:
            presenter.begin_running_hint()
            self.assertEqual(now, [0.])
            self.assertEqual(lib.calls[-1], ('show',124))
            presenter.present((0.,0.,1.), 0, 5)
            self.assertAlmostEqual(now[0], 3.5)
            self.assertEqual(lib.calls.count(('destroy',124)), 1)
            self.assertEqual(lib.calls.count(('show',123)), 1)
            self.assertLess(lib.calls.index(('destroy',124)), lib.calls.index(('show',123)))
        self.assertEqual(lib.calls.count(('destroy',124)), 1)

    def test_failed_hint_upload_preserves_error_when_hint_destroy_also_fails(self):
        lib = FakeOpenVR()
        with self.assertRaisesRegex(OpenVROverlayError, 'raw failed: 7') as caught:
            with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib) as presenter:
                destroy = presenter._functions['destroy']
                presenter._functions['raw'] = lambda *args: 7
                presenter._functions['destroy'] = lambda handle: 9 if handle == 124 else destroy(handle)
                presenter.begin_running_hint()
        self.assertTrue(any('Hint cleanup also failed' in note and 'destroy failed: 9' in note
                            for note in caught.exception.__notes__))
        self.assertIsNone(presenter._hint_handle)
        self.assertEqual(lib.calls.count(('shutdown',)), 1)

    def test_immediate_processor_failure_waits_for_running_hint_before_result(self):
        now = [0.]
        lib = FakeOpenVR()
        def sleep(seconds):
            now[0] += seconds
        with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib,
                                        clock=lambda:now[0], sleep=sleep) as presenter:
            presenter.begin_running_hint()
            now[0] = .7
            presenter.show_result(False)
            self.assertAlmostEqual(now[0], 5.)
            self.assertLess(lib.calls.index(('destroy',124)), lib.calls.index(('show',123)))
            self.assertEqual(lib.calls[-1], ('hide',123))

    def test_lens_read_uses_existing_overlay_connection(self):
        lib = FakeOpenVR()
        get_interface = lib.get
        system = (C.c_void_p*24)()
        @C.CFUNCTYPE(C.c_float,C.c_uint32,C.c_int32,C.POINTER(C.c_int32))
        def read_float(device, prop, error):
            lib.calls.append(('float', device, prop))
            error[0] = 0
            return .071
        system[23] = C.cast(read_float,C.c_void_p).value
        def interface(name, error):
            if name == b'FnTable:IVRSystem_026':
                return C.addressof(system)
            return get_interface(name, error)
        lib.VR_GetGenericInterface = Function(interface)
        with OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib) as presenter:
            self.assertAlmostEqual(presenter.read_ipd().selected_meters(), .071)
            self.assertIn(('float',0,2003),lib.calls)
            self.assertNotIn(('shutdown',),lib.calls)
        self.assertEqual(lib.calls.count(('init',2)),1)
        self.assertEqual(lib.calls.count(('shutdown',)),1)

    def test_lens_command_error_halts_before_start(self):
        from io import StringIO
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_vr_client import run
        from sranipal_linux.openvr_ipd import DEFAULT_IPD_METERS
        for reply in (CalibrationResult(17,1,'acknowledged',1), CalibrationResult(None,None,'uncertain',1),
                      CalibrationResult(0,0,'acknowledged',2)):
            commands = []
            class Client:
                def send(self, handle, command, payload=None):
                    commands.append((command, payload))
                    return 1
                def result(self, handle): return reply
            with self.subTest(reply=reply), OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,
                    library=FakeOpenVR()) as presenter:
                with self.assertRaisesRegex(RuntimeError, 'Lens configuration'):
                    run(Client(), 1, ((0,0,1),), presenter, set_ipd=True, output=StringIO())
                self.assertEqual(commands, [(7,DEFAULT_IPD_METERS)])

    def test_mapping_is_explicit_and_bad_target_is_not_shown(self):
        lib=FakeOpenVR()
        with self.assertRaises(ValueError):OpenVRCalibrationPresenter('test',coordinate_map=((1,0,0),),library=lib)
        self.assertEqual(lib.calls,[])
        with OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib) as presenter:
            with self.assertRaises(ValueError):presenter.present((0,0,-1),0,1)
            self.assertNotIn('show',[item[0] for item in lib.calls])

    def test_fixed_overlay_uses_selected_tracking_origin(self):
        for frame,origin in (('seated',0),('standing',1)):
            lib=FakeOpenVR()
            with self.subTest(frame=frame),OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,frame=frame,library=lib) as presenter:
                presenter.present((.1,.2,-1),0,1)
                entry=next(item for item in lib.calls if item[0]=='absolute')
                self.assertEqual(entry[2],origin);self.assertEqual(entry[3][2][3],1.)
                self.assertNotIn('transform',[item[0] for item in lib.calls])

    def test_failed_transform_does_not_show_target_and_close_is_idempotent(self):
        lib=FakeOpenVR();presenter=OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib)
        lib.fail='transform'
        with self.assertRaises(OpenVROverlayError):presenter.present((0,0,1),0,1)
        self.assertNotIn('show',[item[0] for item in lib.calls])
        presenter.close();presenter.close();self.assertEqual([i[0] for i in lib.calls].count('shutdown'),1)

    def test_setup_failure_destroys_overlay_and_shuts_down(self):
        lib=FakeOpenVR();lib.fail='raw'
        with self.assertRaises(OpenVROverlayError):OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib)
        self.assertEqual([i[0] for i in lib.calls][-2:],['destroy','shutdown'])

    def test_overlay_presenter_runs_with_sequence_and_explicit_confirmations(self):
        import io
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_sequence import SequenceState
        from sranipal_linux.calibration_vr_client import run
        class Client:
            def __init__(self):self.commands=[]
            def send(self,handle,command,payload=None):self.commands.append((command,payload));return len(self.commands)
            def result(self,handle):return CalibrationResult(0,0,'acknowledged',len(self.commands))
        client=Client();lib=FakeOpenVR();prompts=[]
        with OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib) as presenter:
            result=run(client,1,((0,0,1),(.1,0,1)),presenter,
                       input_fn=lambda prompt:prompts.append(prompt) or '',output=io.StringIO())
            self.assertEqual(result.state,SequenceState.COMPLETE)
        self.assertEqual([command for command,_ in client.commands],[8,10,10,11,12])
        self.assertEqual(len(prompts),4);self.assertEqual([i[0] for i in lib.calls].count('show'),2)

    def test_operator_can_stop_after_overlay_failure_or_leave_handle_active(self):
        import io
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_vr_client import run, CalibrationCancelled
        from test_calibration_sequence import Client, Presenter

        class Immediate(Client):
            def result(self, handle):
                return CalibrationResult(0,0,'acknowledged',len(self.calls))

        class Broken(Presenter):
            def present(self,*args): raise RuntimeError('show failed')
            def clear(self): raise RuntimeError('hide failed')

        for clear_first in (False,True):
            for choice in ('cancel',''):
                with self.subTest(clear_first=clear_first,choice=choice):
                    client = Immediate()
                    responses = iter((('',choice) if clear_first else (choice,)))
                    output = io.StringIO()
                    with self.assertRaises(CalibrationCancelled if choice else RuntimeError):
                        run(client,1,((0,0,1),),Broken(),input_fn=lambda _:next(responses),
                            output=output,clear_before_collect=clear_first)
                    self.assertEqual([call[1] for call in client.calls],[8,12] if choice else [8])
                    self.assertIn('hide failed' if clear_first else 'show failed',output.getvalue())

    def test_target_hide_error_preserves_device_rejection_and_operator_stop(self):
        import io
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_vr_client import run, CalibrationCancelled
        from test_calibration_sequence import Client, Presenter

        class RejectCollection(Client):
            def result(self, handle):
                raw, sdk = (17,1026) if self.calls[-1][1]==10 else (0,0)
                return CalibrationResult(raw,sdk,'acknowledged',len(self.calls))

        class BrokenHide(Presenter):
            def clear(self): raise RuntimeError('hide failed')

        client = RejectCollection()
        choices = iter(('','cancel'))
        output = io.StringIO()
        with self.assertRaises(CalibrationCancelled):
            run(client,1,((0,0,1),),BrokenHide(),input_fn=lambda _:next(choices),output=output)
        self.assertEqual([call[1] for call in client.calls],[8,10,12])
        self.assertIn('device 17, SDK 1026',output.getvalue())
        self.assertIn('hide failed',output.getvalue())

    def test_refresh_reads_feedback_without_collecting(self):
        import io
        import tempfile
        from sranipal_linux.frames import EyeDataV2, publish
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_vr_client import run
        class Client:
            def __init__(self): self.commands = []
            def send(self, handle, command, payload=None):
                self.commands.append(command)
                return len(self.commands)
            def result(self, handle):
                return CalibrationResult(0, 0, 'acknowledged', len(self.commands))
        client = Client()
        output = io.StringIO()
        choices = iter(('refresh', 'cancel'))
        with tempfile.TemporaryDirectory() as directory:
            def respond(prompt):
                self.assertEqual(client.commands, [8])
                frame = EyeDataV2()
                frame.verbose.improvements.count = 3
                frame.verbose.improvements.items[:3] = [4, 4, 99]
                publish(frame, directory=directory)
                return next(choices)
            with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=FakeOpenVR()) as presenter:
                with self.assertRaisesRegex(RuntimeError, 'operator'):
                    run(client, 1, ((0,0,1),), presenter, input_fn=respond,
                        output=output, frame_directory=directory)
        self.assertIn('No fresh eye frame', output.getvalue())
        self.assertIn('increase eye relief, unknown code 99', output.getvalue())
        self.assertEqual(client.commands, [8, 12])

    def test_operator_stop_does_not_send_collection_or_stop(self):
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_vr_client import run
        class Client:
            def __init__(self):self.commands=[]
            def send(self,handle,command,payload=None):self.commands.append(command);return len(self.commands)
            def result(self,handle):return CalibrationResult(0,0,'acknowledged',len(self.commands))
        client=Client();lib=FakeOpenVR()
        with OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib) as presenter:
            with self.assertRaisesRegex(RuntimeError,'operator'):
                run(client,1,((0,0,1),),presenter,input_fn=lambda _: 'quit')
        self.assertEqual(client.commands,[8]);self.assertEqual([i[0] for i in lib.calls][-2:],['destroy','shutdown'])

    def test_operator_cancel_sends_one_stop_and_does_not_collect(self):
        from sranipal_linux.calibration_client import CalibrationResult
        from sranipal_linux.calibration_vr_client import run
        class Client:
            def __init__(self):self.commands=[]
            def send(self,handle,command,payload=None):self.commands.append(command);return len(self.commands)
            def result(self,handle):return CalibrationResult(0,0,'acknowledged',len(self.commands))
        client=Client();lib=FakeOpenVR()
        with OpenVRCalibrationPresenter('test',coordinate_map=self.mapping,library=lib) as presenter:
            with self.assertRaisesRegex(RuntimeError,'not rolled back'):
                run(client,1,((0,0,1),),presenter,input_fn=lambda _: 'cancel')
        self.assertEqual(client.commands,[8,12])

    def test_windows_profile_is_passed_to_vr_controller_with_explicit_map(self):
        from unittest.mock import patch
        from sranipal_linux.calibration_targets import WINDOWS_FIVE_TARGETS
        from sranipal_linux.calibration_vr_client import main
        calls=[]
        class Presenter:
            def __init__(self,library,**kwargs):calls.append((library,kwargs))
            def read_ipd(self):
                from sranipal_linux.openvr_ipd import OpenVRIPDReading
                return OpenVRIPDReading(.064,True,0)
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def target_position(self,point):return point
            def present(self,*args):pass
            def clear(self):pass
        args=['--library','fake','--handle','1','--map',*map(str,(1,0,0,0,0,1,0,0,0,0,-1,.25)),
              '--target-profile','windows-five','--width','.032']
        with patch('sranipal_linux.calibration_vr_client.OpenVRCalibrationPresenter',Presenter),\
             patch('sranipal_linux.calibration_vr_client.run',side_effect=lambda client,handle,targets,presenter,**kwargs:calls.append(targets)):
            self.assertEqual(main(args),0)
        self.assertEqual(calls[0][1]['coordinate_map'][2],(0.,0.,-1.,.25))
        self.assertEqual(calls[0][1]['width_meters'],.032)
        self.assertEqual(calls[-1],WINDOWS_FIVE_TARGETS)
        self.assertEqual(len(WINDOWS_FIVE_TARGETS),5)

    def test_invalid_later_target_or_ipd_never_reserves_handle(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from unittest.mock import patch
        from sranipal_linux import calibration_vr_client as vr
        for issue in ('behind', 'collapsed', 'ipd'):
            lib = FakeOpenVR()
            rows = (1,0,0,0,0,1,0,0,0,0,-1,0)
            if issue == 'collapsed':
                rows = (0,0,0,0,0,0,0,0,0,0,0,-1)
            options = ['--library','fake','--new-handle','--map',*map(str,rows),
                       '--target','0','0','1','--target','.2','0','-1' if issue == 'behind' else '1']
            if issue == 'ipd':
                options.append('--set-ipd')
            def presenter(*args, **kwargs):
                return OpenVRCalibrationPresenter(*args, **kwargs, library=lib)
            with self.subTest(issue=issue), patch.object(vr,'CalibrationClient') as client, patch.object(
                vr,'OpenVRCalibrationPresenter',presenter
            ), patch.object(OpenVRCalibrationPresenter,'read_ipd',side_effect=ValueError('invalid IPD')), redirect_stderr(StringIO()):
                self.assertEqual(vr.main(options), 1)
            client.return_value.initial.assert_not_called()
            client.return_value.send.assert_not_called()
            self.assertFalse(any(call[0]=='show' for call in lib.calls))
            self.assertEqual(lib.calls[-1],('shutdown',))

    def test_new_handle_is_released_only_after_success(self):
        from unittest.mock import patch
        from sranipal_linux.calibration_vr_client import main
        args=['--library','fake','--new-handle','--map',*map(str,(1,0,0,0,0,1,0,0,0,0,-1,0)),
              '--target','0','0','1']
        for fail in (False,True):
            calls=[]
            class Presenter:
                def __init__(self,*args,**kwargs):pass
                def __enter__(self):return self
                def __exit__(self,*args):pass
                def target_position(self,point):return point
                def present(self,*args):pass
                def clear(self):pass
            class Client:
                def __init__(self,**kwargs):pass
                def initial(self):calls.append('initial');return 42
                def release(self,handle):calls.append(('release',handle))
            def run(*args,**kwargs):
                calls.append(('run',args[1]))
                if fail:raise RuntimeError('uncertain')
            with self.subTest(fail=fail),patch('sranipal_linux.calibration_vr_client.OpenVRCalibrationPresenter',Presenter),\
                 patch('sranipal_linux.calibration_vr_client.CalibrationClient',Client),\
                 patch('sranipal_linux.calibration_vr_client.run',side_effect=run):
                self.assertEqual(main(args),1 if fail else 0)
            self.assertEqual(calls,['initial',('run',42)]+([] if fail else [('release',42)]))

    def test_existing_sdk_presenter_profile_retains_manual_mode_unless_automatic_is_selected(self):
        import json
        import os
        from contextlib import redirect_stderr
        from io import StringIO
        from unittest.mock import patch
        from sranipal_linux import calibration_vr_client as vr
        profile = ['--library','simulated','--target-profile','windows-five','--frame','headset',
                   '--new-handle','--no-set-ipd']
        for extra, terminal, mode in (([], False, None), ([], True, False), (['--automatic'], False, True)):
            with self.subTest(extra=extra, terminal=terminal), patch.dict(os.environ, {
                    'SRANIPAL_LINUX_CALIBRATION_ARGS': json.dumps(profile + extra)}), patch.object(
                    vr.sys.stdin, 'isatty', return_value=terminal), patch.object(
                    vr, 'OpenVRCalibrationPresenter') as display, patch.object(
                    vr, 'CalibrationClient') as client, patch.object(vr, 'run') as run, redirect_stderr(StringIO()):
                if mode is None:
                    with self.assertRaises(SystemExit):
                        vr.main(['--from-sdk'])
                    client.assert_not_called()
                    display.assert_not_called()
                else:
                    display.return_value.__enter__.return_value.target_position.side_effect = tuple
                    client.return_value.initial.return_value = 42
                    self.assertEqual(vr.main(['--from-sdk']), 0)
                    self.assertIs(run.call_args.kwargs['automatic'], mode)

    def test_compute_rejection_offers_stop_and_releases_only_owned_handle(self):
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        from unittest.mock import patch
        from sranipal_linux import calibration_vr_client as vr
        from sranipal_linux.calibration_client import CalibrationResult
        actual_run = vr.run
        for new_handle, choice, stop_status, released in (
            (True, 'cancel', 0, True), (False, 'cancel', 0, False),
            (True, '', 0, False), (True, 'cancel', None, False)
        ):
            with self.subTest(new_handle=new_handle, choice=choice, stop=stop_status):
                commands, releases = [], []
                responses = iter(('', '', choice))
                class Client:
                    def __init__(self, **kwargs): pass
                    def initial(self): return 42
                    def release(self, handle): releases.append(handle)
                    def send(self, handle, command, payload=None):
                        commands.append(command)
                        return len(commands)
                    def result(self, handle):
                        command = commands[-1]
                        raw = 17 if command == 11 else 0
                        sdk = 1026 if command == 11 else stop_status if command == 12 else 0
                        return CalibrationResult(raw, sdk, 'acknowledged', len(commands))
                def interact(*args, **kwargs):
                    return actual_run(*args, **kwargs, input_fn=lambda _: next(responses), output=messages)
                messages = StringIO()
                with patch.object(vr, 'CalibrationClient', Client), patch.object(vr, 'run', interact), patch.object(
                    vr, 'OpenVRCalibrationPresenter'
                ), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = vr.main(['--library','fake', *(['--new-handle'] if new_handle else ['--handle','42']),
                                    '--map',*map(str,(1,0,0,0,0,1,0,0,0,0,-1,0)),'--target','0','0','1'])
                self.assertEqual(commands, [8,10,11] + ([12] if choice == 'cancel' else []))
                self.assertEqual(releases, [42] if released else [])
                self.assertIn('device 17, SDK 1026', messages.getvalue())
                self.assertEqual(code, 1)

    def test_windows_target_motion_matches_reference_midpoints(self):
        lib = FakeOpenVR()
        now = [0.]
        def sleep(seconds):
            # Advance a quarter-second per animation frame.
            now[0] += max(.25, seconds)
        with OpenVRCalibrationPresenter('test', coordinate_map=self.mapping, library=lib,
                                        animate=True, width_meters=.05,
                                        clock=lambda: now[0], sleep=sleep) as presenter:
            presenter.present((0, 0, 1), 0, 5)
            widths = [call[2] for call in lib.calls if call[0] == 'width']
            self.assertAlmostEqual(widths[2], .05 * 1.375)
            presenter.point_collected()
            lib.calls.clear()
            presenter.present((.2, .4, 1), 1, 5)
            positions = [event[3] for event in lib.calls if event[0] == 'transform']
            self.assertAlmostEqual(positions[0][0][3], .15)
            self.assertAlmostEqual(positions[0][1][3], .30)
            self.assertEqual(positions[0][2][3], -1.)
            self.assertAlmostEqual(next(event[2] for event in lib.calls if event[0] == 'width'), .0375)

    def test_openvr_client_waits_for_matching_snapshot_before_release(self):
        from contextlib import redirect_stdout, redirect_stderr
        from io import StringIO
        from unittest.mock import Mock, patch
        from sranipal_linux import calibration_vr_client as vr
        from sranipal_linux.calibration_client import CalibrationResult
        for request, outcome, expected in ((15, 'acknowledged', 0), (16, 'acknowledged', 1),
                                           (15, 'rejected', 1)):
            client = Mock()
            client.initial.return_value = 17
            client.save_local.return_value = 15
            client.inspect_result.return_value = CalibrationResult(0, None, outcome, request)
            with patch.object(vr, 'CalibrationClient', return_value=client), patch.object(vr, 'run'), patch.object(
                    vr, 'OpenVRCalibrationPresenter'), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(vr.main(['--library','fake','--new-handle','--save-local',
                                          '--map',*map(str,(1,0,0,0,0,1,0,0,0,0,-1,0)),
                                          '--target','0','0','1']), expected)
            client.save_local.assert_called_once_with(17)
            self.assertEqual(client.release.call_count, int(request == 15))
