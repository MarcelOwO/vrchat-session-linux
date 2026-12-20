import unittest
import io
import errno
import tempfile
from pathlib import Path
from unittest.mock import patch
from sranipal_linux.eye_service import EyeServiceState
from sranipal_linux.eye_service_cli import parser,run

class Transport:
    def __init__(self,node):self.node=node;self.calls=[];self.closed=False
    def read_device_info(self,deadline):self.calls.append('read')
    def query_device_info(self,deadline):self.calls.append('query')
    def next_unused_channel(self):self.calls.append('select-channel');return 3
    def probe_clock_method(self,deadline):self.calls.append('clock-probe');return 'ctrl1'
    def close(self):self.closed=True
class Link:
    def __init__(self,transport,*,platform_channel,clock):self.transport=transport;self.channel=platform_channel;self.calls=[]
    def open_platform_channel(self,deadline):self.calls.append('open')
    def close(self):self.transport.close()
class Service:
    instance=None
    def __init__(self,session,**kwargs):
        Service.instance=self;self.session=session;self.options=kwargs;self.state=EyeServiceState.NEW;self.calls=[]
    def start(self):self.calls.append('start');self.state=EyeServiceState.STARTING
    def step(self,deadline):
        self.calls.append('step')
        if self.state==EyeServiceState.STARTING:self.state=EyeServiceState.STREAMING
        elif self.state==EyeServiceState.STOPPING:self.state=EyeServiceState.CLOSED
    def stop(self):self.calls.append('stop');self.state=EyeServiceState.STOPPING
    def close(self):self.calls.append('close');self.session.link.transport.close();self.state=EyeServiceState.CLOSED
class Session:
    def __init__(self,link,**kwargs):self.link=link;self.options=kwargs

class CliTests(unittest.TestCase):
    def test_session_abis_are_checked_before_platform_discovery(self):
        from sranipal_linux.eye_service_cli import _run_once

        class DiscoveryReached(Exception):
            pass

        for backend, profile in (('rust', 'platform-service'), ('rust', 'revision'),
                                 ('python', 'platform-service')):
            args = self.args('wearable-only')
            args.device = 'auto'
            args.response_profile = profile
            for missing in ('metadata', 'calibration'):
                with self.subTest(backend=backend, profile=profile, missing=missing), patch(
                        'sranipal_linux.wire_backend.wire_backend', return_value=backend), patch(
                        'sranipal_linux.rust_startup_metadata.library') as metadata, patch(
                        'sranipal_linux.rust_calibration.library') as calibration, patch(
                        'sranipal_linux.eye_discovery.discover_eye_usb', side_effect=DiscoveryReached) as discover:
                    loader = metadata if missing == 'metadata' else calibration
                    loader.side_effect = RuntimeError(f'missing {missing} ABI')
                    if backend == 'rust' and profile == 'platform-service':
                        with self.assertRaisesRegex(RuntimeError, f'missing {missing} ABI'):
                            _run_once(args)
                        loader.assert_called_once_with()
                        discover.assert_not_called()
                    else:
                        with self.assertRaises(DiscoveryReached):
                            _run_once(args)
                        metadata.assert_not_called()
                        calibration.assert_not_called()
                        discover.assert_called_once_with()

    def test_profile_abi_is_checked_before_discovery_only_when_profiles_are_used(self):
        from sranipal_linux.eye_service_cli import _run_once
        for enabled in (False, True):
            args = self.args('wearable-only')
            args.device = 'auto'
            args.calibration_api = enabled
            with self.subTest(enabled=enabled), patch(
                    'sranipal_linux.wire_backend.wire_backend', return_value='rust'), patch(
                    'sranipal_linux.rust_startup_metadata.library'), patch(
                    'sranipal_linux.rust_calibration.library'), patch(
                    'sranipal_linux.rust_calibration_profile.library', side_effect=RuntimeError('missing profile ABI')
            ) as profiles, patch('sranipal_linux.eye_discovery.discover_eye_usb', side_effect=OSError('discovery')) as discover:
                if enabled:
                    with self.assertRaisesRegex(RuntimeError, 'missing profile ABI'):
                        _run_once(args)
                    profiles.assert_called_once_with()
                    discover.assert_not_called()
                else:
                    with self.assertRaisesRegex(OSError, 'discovery'):
                        _run_once(args)
                    profiles.assert_not_called()

    def test_wearable_only_trial_requests_gaze_and_requires_fresh_measurements(self):
        from itertools import count
        from types import SimpleNamespace
        now = 2_000_000_000
        for stamp, expected in ((now,0), (None,2), (now-500_000_001,2)):
            args = self.args('wearable-only')
            args.require_fresh_output = True
            def factory(*values, **options):
                service = Service(*values, **options)
                service.runtime = SimpleNamespace(last_publication={'publication_complete_monotonic_ns':stamp})
                return service
            ticks = count()
            with self.subTest(stamp=stamp):
                self.assertEqual(run(args,transport_factory=Transport,link_factory=Link,
                                     pipeline_factory=lambda:self.fail('loaded an image model'),
                                     session_factory=Session,service_factory=factory,
                                     clock=lambda:next(ticks)*.05,clock_ns=lambda:now), expected)
                self.assertEqual(Service.instance.session.options['streams'],(0x505,))
                self.assertEqual(set(Service.instance.session.options['stream_fields']),{0x505})
                self.assertFalse(Service.instance.options['publish_eye_image'])
                self.assertIn('stop', Service.instance.calls)

    def args(self, association='latest-image'):
        return parser().parse_args(['--device','/dev/bus/usb/001/002','--channel','0','--info-method','read',
            '--response-profile','platform-service','--clock-method','ctrl1',*(['--association',association] if association else []),
            '--sync-interval','5','--duration','1'])
    def test_first_trial_checks_both_cameras_before_acknowledged_shutdown(self):
        from types import SimpleNamespace
        from itertools import count
        now = 2_000_000_000
        for images, expected in (([now, now-500_000_000], 0), ([now, now-500_000_001], 2),
                                 ([None, now], 2)):
            args = self.args()
            args.require_fresh_output = True
            def factory(*values, **options):
                service = Service(*values, **options)
                service.runtime = SimpleNamespace(last_publication={'publication_complete_monotonic_ns': now},
                                                  last_image_update_ns=images)
                return service
            ticks = count()
            with self.subTest(images=images):
                self.assertEqual(run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                                     session_factory=Session,service_factory=factory,clock=lambda:next(ticks)*.05,
                                     clock_ns=lambda:now), expected)
                self.assertIn('stop',Service.instance.calls)
                self.assertEqual(Service.instance.calls[-1],'close')

    def test_capture_path_is_private_closed_and_never_overwritten(self):
        import stat
        with tempfile.TemporaryDirectory() as tmp:
            args = self.args()
            path = Path(tmp)/'eye.bin'
            args.record_eye_events = str(path)
            now = [0.]
            def clock():
                now[0] += .05
                return now[0]
            opts = dict(transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                        session_factory=Session,service_factory=Service,clock=clock)
            self.assertEqual(run(args,**opts),0)
            self.assertTrue(Service.instance.event_capture.closed)
            self.assertEqual(path.read_bytes(), b'')
            args.record_clock_offsets = True
            args.record_eye_events = str(Path(tmp)/'timed.bin')
            self.assertEqual(run(args,**opts),0)
            from sranipal_linux.timed_eye_capture import read_header
            with Path(args.record_eye_events).open("rb") as stream:
                self.assertEqual(read_header(stream), args.association)
                self.assertEqual(stream.read(), b"")
            args.record_eye_events = str(path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0)
            path.write_bytes(b'prior capture')
            opts['transport_factory'] = lambda node:self.fail('device opened before capture validation')
            with self.assertRaises(FileExistsError):
                run(args,**opts)
            self.assertEqual(path.read_bytes(), b'prior capture')

    def test_explicit_preparation_run_and_acknowledged_cleanup(self):
        made=[];events=[];time=[0.]
        def factory(node):
            events.append('open');made.append(Transport(node));return made[-1]
        def pipeline():events.append('model');return object()
        def clock():time[0]+=.1;return time[0]
        self.assertEqual(run(self.args(association=None),transport_factory=factory,pipeline_factory=pipeline,link_factory=Link,
                             session_factory=Session,service_factory=Service,clock=clock),0)
        service=Service.instance
        self.assertEqual(service.options['association'],'htc-buffer')
        self.assertEqual(events,['model','open']);self.assertEqual(made[0].calls,['read'])
        self.assertEqual(service.session.options['streams'],(0x505,0x50b))
        self.assertEqual(service.session.link.calls,['open'])
        self.assertIn('stop',service.calls);self.assertTrue(made[0].closed)

    def test_auto_channel_uses_transport_selection_after_device_info(self):
        args=self.args();args.channel='auto';now=[0.];made=[]
        def clock():now[0]+=.1;return now[0]
        def factory(node):made.append(Transport(node));return made[-1]
        run(args,transport_factory=factory,pipeline_factory=object,link_factory=Link,
            session_factory=Session,service_factory=Service,clock=clock)
        self.assertEqual(made[0].calls,['read','select-channel'])
        self.assertEqual(Service.instance.session.link.channel,3)

    def test_service_empty_subscription_field_profile(self):
        args=self.args();args.subscription_fields='service-empty';now=[0.]
        def clock():now[0]+=.1;return now[0]
        run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
            session_factory=Session,service_factory=Service,clock=clock)
        self.assertEqual(Service.instance.session.options['stream_fields'],{})
        self.assertEqual(Service.instance.session.options['streams'],(0x505,0x50b))

    def test_service_empty_rejects_explicit_convergence_before_io(self):
        args=self.args();args.subscription_fields='service-empty';args.include_convergence=True;called=[]
        with self.assertRaisesRegex(ValueError,'convergence'):
            run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_measurement_freshness_option_reaches_service(self):
        args=self.args();args.max_measurement_age=.75;now=[0.]
        def clock():now[0]+=.1;return now[0]
        run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
            session_factory=Session,service_factory=Service,clock=clock)
        self.assertEqual(Service.instance.options['max_measurement_age'],.75)

    def test_unit_identity_requirement_passes_to_session(self):
        args=self.args();args.unit_serial='known-unit';now=[0.]
        def clock():now[0]+=.1;return now[0]
        run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
            session_factory=Session,service_factory=Service,clock=clock)
        self.assertEqual(Service.instance.session.options['expected_unit_serial'],'known-unit')

    def test_conflicting_unit_and_calibration_serials_fail_before_io(self):
        args=self.args();args.unit_serial='one';args.calibration_restore_serial='two'
        args.calibration_restore_file='/unused';args.calibration_api=True;called=[]
        with self.assertRaisesRegex(ValueError,'must match'):
            run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_auto_clock_probe_runs_before_channel_open(self):
        args=self.args();args.clock_method='auto';now=[0.];made=[]
        def clock():now[0]+=.1;return now[0]
        def factory(node):made.append(Transport(node));return made[-1]
        run(args,transport_factory=factory,pipeline_factory=object,link_factory=Link,
            session_factory=Session,service_factory=Service,clock=clock)
        self.assertEqual(made[0].calls,['read','clock-probe'])
        self.assertEqual(Service.instance.options['clock_method'],'ctrl1')
    def test_failure_during_profile_check_closes_usb_without_opening_channel(self):
        class Fail(Transport):
            def read_device_info(self,deadline):raise ValueError('bad profile')
        made=[]
        def factory(node):made.append(Fail(node));return made[-1]
        with self.assertRaises(ValueError):run(self.args(),transport_factory=factory,pipeline_factory=object,clock=lambda:0)
        self.assertTrue(made[0].closed)
    def test_invalid_configuration_does_not_load_model_or_open_usb(self):
        args=self.args();args.sync_interval=-1;called=[]
        with self.assertRaises(ValueError):run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_restore_requires_opt_in_and_serial_before_io(self):
        for use_api,serial in ((False,'source'),(True,None)):
            args=self.args();args.calibration_restore_file='/nonexistent';args.calibration_restore_serial=serial
            args.calibration_api=use_api;called=[]
            with self.subTest(use_api=use_api,serial=serial),self.assertRaises(ValueError):
                run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
            self.assertEqual(called,[])

    def test_no_profile_policy_requires_calibration_api_before_io(self):
        args=self.args();args.calibration_no_local_profile=True;called=[]
        with self.assertRaises(ValueError):
            run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_image_age_limit_requires_latest_image_before_io(self):
        args=self.args();args.association='matching-frame-id';args.max_image_age=.5;called=[]
        with self.assertRaises(ValueError):
            run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_match_age_limit_requires_matching_policy_before_io(self):
        args=self.args();args.association='latest-image';args.max_match_age=.5;called=[]
        with self.assertRaises(ValueError):
            run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_auto_usb_resolves_only_unique_candidate_before_opening(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate,DiscoveryError
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';now=[0.];opened=[]
        def clock():now[0]+=.1;return now[0]
        candidate=EyeUsbCandidate('1-2.4','/dev/bus/usb/001/008','1-2.4')
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',return_value=(candidate,)), patch(
            'sranipal_linux.usb_transport.LinuxEyeUsb', return_value=Transport(candidate.device_node)
        ) as transport:
            run(args,pipeline_factory=object,link_factory=Link,
                session_factory=Session,service_factory=Service,clock=clock)
        transport.assert_called_once_with(candidate.device_node, expected_topology=candidate.topology,
                                          response_profile=args.response_profile)
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',return_value=()):
            with self.assertRaises(DiscoveryError):
                run(args,transport_factory=lambda _:opened.append('opened'),pipeline_factory=object)
        self.assertNotIn('opened',opened)

    def test_hid_starts_before_waiting_for_eye_enumeration(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.hid_node='/dev/hidraw-test';args.device_wait=2.
        events=[];now=[0.];candidate=EyeUsbCandidate('1-2.4','/dev/bus/usb/001/008','1-2.4')
        class Hid:
            def require_usb_port(self, port):pass
            def require_status_usage(self):pass
            def __init__(self,node,*,writable):events.append('hid-open')
            def serial_bytes(self):return b'serial'
            def close(self):events.append('hid-close')
        class Worker:
            def __init__(self,hid,*args,**kwargs):self.hid=hid
            def start(self):events.append('hid-start')
            def wait_ready(self,timeout):events.append('hid-ready')
            def check(self):events.append('hid-check')
            def stop(self):events.append('hid-stop');self.hid.close()
        observations=iter(((),(candidate,)))
        def discover():events.append('discover');return next(observations)
        def sleep(seconds):now[0]+=seconds
        def clock():now[0]+=.05;return now[0]
        def transport(node):events.append(('usb-open',node));return Transport(node)
        with patch('sranipal_linux.hid_control.LinuxHid',Hid),patch('sranipal_linux.hid_keepalive.HidKeepaliveWorker',Worker),\
             patch('sranipal_linux.eye_discovery.discover_eye_usb',side_effect=discover):
            run(args,transport_factory=transport,pipeline_factory=object,link_factory=Link,session_factory=Session,
                service_factory=Service,clock=clock,sleep=sleep)
        self.assertLess(events.index('hid-ready'),events.index('discover'))
        self.assertEqual(events.count('discover'),2)
        self.assertIn(('usb-open',candidate.device_node),events)
        self.assertLess(events.index('hid-stop'),events.index('hid-close'))

    def test_eye_enumeration_wait_times_out_and_stops_hid(self):
        from sranipal_linux.eye_discovery import EyeDeviceNotFound
        args=self.args();args.device='auto';args.hid_node='/dev/hidraw-test';args.device_wait=.3
        events=[];now=[0.]
        class Hid:
            def require_usb_port(self, port):pass
            def require_status_usage(self):pass
            def __init__(self,node,*,writable):pass
            def serial_bytes(self):return b'serial'
            def close(self):events.append('closed')
        class Worker:
            def __init__(self,hid,*args,**kwargs):self.hid=hid
            def start(self):pass
            def wait_ready(self,timeout):pass
            def check(self):pass
            def stop(self):events.append('stopped');self.hid.close()
        def sleep(seconds):now[0]+=seconds
        with patch('sranipal_linux.hid_control.LinuxHid',Hid),patch('sranipal_linux.hid_keepalive.HidKeepaliveWorker',Worker),\
             patch('sranipal_linux.eye_discovery.discover_eye_usb',return_value=()):
            with self.assertRaises(EyeDeviceNotFound):
                run(args,transport_factory=lambda _:self.fail('USB opened'),pipeline_factory=object,clock=lambda:now[0],sleep=sleep)
        self.assertEqual(events,['stopped','closed'])

    def test_passive_enumeration_wait_opens_only_selected_usb_device(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        args=self.args()
        args.device, args.device_sysfs, args.device_wait = 'auto','1-2.4',1.
        selected=EyeUsbCandidate('1-2.4','/dev/bus/usb/001/009','1-2.4')
        other=EyeUsbCandidate('1-2.3','/dev/bus/usb/001/008','1-2.3')
        discoveries=iter(((),(other,),(other,selected)))
        now=[0.]
        opened=[]
        def clock():
            now[0]+=.01
            return now[0]
        def transport(node):
            opened.append(node)
            return Transport(node)
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',side_effect=lambda:next(discoveries)), \
             patch('sranipal_linux.hid_control.LinuxHid',side_effect=AssertionError('unexpected HID open')):
            self.assertEqual(run(args,transport_factory=transport,pipeline_factory=object,link_factory=Link,
                                 session_factory=Session,service_factory=Service,clock=clock,
                                 sleep=lambda dt:now.__setitem__(0,now[0]+dt)),0)
        self.assertEqual(opened,[selected.device_node])

    def test_wait_pins_port_while_node_and_access_appear(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected, EyeUsbNodeMissing, EyeUsbNodePermissionDenied
        args = self.args()
        args.device, args.device_wait = 'auto', 2.
        first = EyeUsbCandidate('1-2','/dev/bus/usb/001/004','1-2')
        moved = EyeUsbCandidate('1-2','/dev/bus/usb/001/005','1-2')
        other = EyeUsbCandidate('1-3','/dev/bus/usb/001/006','1-3')
        now = [0.]
        def clock():
            now[0] += .01
            return now[0]
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',
                   side_effect=[(first,), (other,), (other,moved), (other,moved), (other,moved)]), patch(
            'sranipal_linux.usb_transport.LinuxEyeUsb',
            side_effect=[EyeUsbDisconnected(errno.ENODEV,'removed during claim'),
                         EyeUsbNodeMissing(errno.ENOENT,'absent'), EyeUsbNodePermissionDenied(errno.EACCES,'udev pending'), Transport(moved.device_node)]
        ) as opener:
            self.assertEqual(run(args,pipeline_factory=object,link_factory=Link,session_factory=Session,
                                 service_factory=Service,clock=clock,sleep=lambda dt:now.__setitem__(0,now[0]+dt)),0)
        self.assertEqual([c.args[0] for c in opener.call_args_list],
                         [first.device_node, moved.device_node, moved.device_node, moved.device_node])
        self.assertTrue(all(c.kwargs['expected_topology']=='1-2' for c in opener.call_args_list))

    def test_wait_does_not_retry_a_permission_error_from_interface_claim(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        args = self.args()
        args.device, args.device_wait = 'auto', 2.
        candidate = EyeUsbCandidate('1-2','/dev/bus/usb/001/004','1-2')
        with patch('sranipal_linux.eye_discovery.discover_eye_usb', return_value=(candidate,)), patch(
            'sranipal_linux.usb_transport.LinuxEyeUsb', side_effect=PermissionError(errno.EACCES,'claim denied')
        ) as opener, self.assertRaises(PermissionError):
            run(args,pipeline_factory=object,sleep=lambda _:self.fail('Unexpected second open attempt'))
        opener.assert_called_once()

    def test_passive_wait_expires_or_rejects_ambiguity_without_opening_device(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate, DiscoveryError, EyeDeviceNotFound
        args=self.args()
        args.device, args.device_wait='auto',.3
        camera=EyeUsbCandidate('1-2','/dev/bus/usb/001/004','1-2')
        for candidates,error,elapsed in (((),EyeDeviceNotFound,.3),((camera,camera),DiscoveryError,0.)):
            now=[0.]
            with self.subTest(candidates=candidates), patch('sranipal_linux.eye_discovery.discover_eye_usb',
                    return_value=candidates), self.assertRaises(error):
                run(args,transport_factory=lambda _:self.fail('USB opened'),pipeline_factory=object,
                    clock=lambda:now[0],sleep=lambda dt:now.__setitem__(0,now[0]+dt))
            self.assertEqual(now[0],elapsed)

    def test_eye_enumeration_wait_requires_auto_before_io(self):
        args=self.args()
        args.device_wait=1
        with self.assertRaises(ValueError):
            run(args,pipeline_factory=lambda:self.fail('Model loaded'))

    def test_opt_in_reconnect_uses_same_topology_and_serial_after_read_disconnect(self):
        from unittest.mock import Mock
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1'
        args.reconnect=True;args.reconnect_interval=.1;args.duration=2.
        now=[0.];opened=[];instances=[]
        candidates=iter(((EyeUsbCandidate('1-2.4','/dev/bus/usb/001/008','1-2.4'),),
                         (EyeUsbCandidate('1-2.4','/dev/bus/usb/001/010','1-2.4'),)))
        class ReconnectingService(Service):
            def __init__(self,session,**kwargs):
                super().__init__(session,**kwargs);self.index=len(instances);instances.append(self)
            def step(self,deadline):
                if self.state==EyeServiceState.STARTING:self.state=EyeServiceState.STREAMING
                elif self.state==EyeServiceState.STOPPING:self.state=EyeServiceState.CLOSED
                elif self.index==0:raise EyeUsbDisconnected(errno.ENODEV,'disconnected')
                else:now[0]=2.
        def transport(node):opened.append(node);return Transport(node)
        pipeline_factory = Mock(return_value=object())
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',side_effect=lambda:next(candidates)):
            result=run(args,transport_factory=transport,pipeline_factory=pipeline_factory,link_factory=Link,
                session_factory=Session,service_factory=ReconnectingService,clock=lambda:now[0],
                sleep=lambda n:now.__setitem__(0,now[0]+n))
        self.assertEqual(result,0)
        self.assertEqual(opened,['/dev/bus/usb/001/008','/dev/bus/usb/001/010'])
        self.assertEqual([x.session.options['expected_unit_serial'] for x in instances],['unit-1','unit-1'])
        self.assertTrue(all(x.session.link.transport.closed for x in instances))
        pipeline_factory.assert_called_once_with()
        self.assertIs(instances[0].options['pipeline'],instances[1].options['pipeline'])

    def test_reconnect_keeps_actual_runtime_context_and_face_service_available(self):
        import fcntl
        import os
        import time
        from contextlib import ExitStack
        from types import SimpleNamespace
        from unittest.mock import Mock
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.facial_input import FacialInputServer
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_protocol import ModuleCommand
        from sranipal_linux.runtime_tcp import open_registration
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args('wearable-only')
        args.device, args.device_sysfs, args.unit_serial = 'auto', '1-2.4', 'unit-1'
        args.reconnect, args.reconnect_interval, args.runtime_ports = True, .1, (0,0)
        candidate = EyeUsbCandidate('1-2.4','/dev/bus/usb/001/010','1-2.4')
        hosts, cameras, clients, handles, gaps = [], [], [], [], []
        now = [0.]
        owner = self
        original_start = RuntimeHost.start
        def publish_face():
            deadline = time.monotonic()+2
            while not facial.snapshot()['clients']:
                owner.assertLess(time.monotonic(), deadline, 'Facial input client did not connect')
                time.sleep(.005)
            stamp = time.monotonic_ns()
            facial.publish(bytes(320000), (.9,)*30, timestamp_ms=12,
                           published_ns=stamp, generation=facial.generation)
            while hosts[0]._facial_last_input_ns != stamp:
                owner.assertLess(time.monotonic(), deadline, 'Facial input was not delivered')
                time.sleep(.005)
        def start(host,*ports):
            actual = original_start(host,*ports)
            hosts.append(host)
            return actual
        class Tracking(Service):
            def __init__(self,*values,**options):
                super().__init__(*values,**options)
                self.index = len(cameras)
                cameras.append(self)
                self.runtime = SimpleNamespace(association='wearable-only',publish_eye_image=False)
            def enable_calibration_api(self,**options):
                self.calibration_control = Mock()
                self.calibration_control.retire_on_disconnect.return_value = False
            def step(self,deadline):
                if self.state == EyeServiceState.STREAMING:
                    if self.index == 0:
                        publish_face()
                        client = resources.enter_context(open_registration(hosts[0].ports[0],88,'linux'))
                        owner.assertEqual(client.connect(),0)
                        clients.append(client)
                        for kind in (11,15):
                            status, handle = client.create_module(kind)
                            owner.assertEqual(status,0)
                            owner.assertEqual(client.module_command(ModuleCommand.INITIALIZE,handle),0)
                            owner.assertEqual(client.module_command(ModuleCommand.START,handle),0)
                            handles.append(handle)
                        raise EyeUsbDisconnected(errno.ENODEV,'simulated USB read disconnect')
                    owner.assertEqual(hosts[0].context_count,1)
                    owner.assertIs(hosts[0].service,self)
                    owner.assertEqual(clients[0].get_module_info(handles[0])[1].record[4],2)
                    owner.assertEqual(clients[0].disconnect(),0)
                    raise KeyboardInterrupt
                super().step(deadline)
        def sleep(delay):
            publish_face()
            owner.assertEqual(hosts[0].context_count,1)
            owner.assertEqual(clients[0].get_module_info(handles[0])[1].record[4],3)
            owner.assertEqual(clients[0].get_module_info(handles[1])[1].record[4],2)
            gaps.append(hosts[0].ports)
            now[0] += delay
        with ExitStack() as resources:
            directory = resources.enter_context(tempfile.TemporaryDirectory())
            resources.enter_context(patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory,
                SRANIPAL_LINUX_USER_CONFIG=str(Path(directory, 'missing.ini'))))
            errors = resources.enter_context(patch('sys.stderr', new_callable=io.StringIO))
            output = resources.enter_context(patch('sys.stdout', new_callable=io.StringIO))
            facial = resources.enter_context(FacialInputServer('same-test-camera'))
            resources.enter_context(patch('sranipal_linux.eye_discovery.discover_eye_usb',return_value=(candidate,)))
            resources.enter_context(patch.object(RuntimeHost,'start',start))
            self.assertEqual(run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                session_factory=Session,service_factory=Tracking,clock=lambda:now[0],sleep=sleep),0)
            self.assertEqual((len(hosts),len(cameras),len(gaps)),(1,2,1))
            self.assertEqual(errors.getvalue().count('sranipal-linux-dashboard and select "Use eye tracking"'), 1)
            self.assertNotIn('sranipal-linux-dashboard', output.getvalue())
            self.assertIsNone(hosts[0].ports)
            # The immutable record remains, but an unlocked record is retired.
            with open(Path(directory,'eye.ports'),'rb') as record:
                fcntl.flock(record,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_calibration_reconnect_retires_endpoint_and_preserves_uncertain_ownership(self):
        from sranipal_linux.calibration_dispatcher import CalibrationDispatcher
        from test_calibration_dispatcher import Session as CalibrationSession
        from sranipal_linux.calibration_control import CalibrationControl, CalibrationHandleError, CalibrationNotInitializedError
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args()
        args.device, args.device_sysfs, args.unit_serial = 'auto', '1-2.4', 'unit-1'
        args.reconnect, args.calibration_api, args.duration = True, True, 2.
        candidate = EyeUsbCandidate('1-2.4','/dev/bus/usb/001/010','1-2.4')
        for ownership in ('released', 'unused', 'queued', 'command', 'start_rejected', 'inactive', 'active', 'stopped'):
            now = [0.]
            sessions, handles = [], []
            class Camera(Service):
                def enable_calibration_api(self, **options):
                    session = CalibrationSession()
                    dispatcher = CalibrationDispatcher(session)
                    dispatcher.set_no_local_profile()
                    self.calibration_control = CalibrationControl(dispatcher)
                    sessions.append(self)
                    handles.append(self.calibration_control.initial())
                    if ownership in ('queued', 'command') and len(sessions) == 1:
                        self.calibration_control.send(handles[0], 8)
                        if ownership == 'command':
                            dispatcher.advance()
                    if ownership in ('start_rejected', 'inactive', 'active') and len(sessions) == 1:
                        self.calibration_control.send(handles[0], 8)
                        dispatcher.advance()
                        if ownership == 'start_rejected':
                            session.reply(17)
                        else:
                            session.calibration.transport_failed()
                        dispatcher.advance()
                        if ownership != 'start_rejected':
                            self.calibration_control.result(handles[0])
                            self.calibration_control.reconcile(handles[0], ownership == 'active')
                            dispatcher.advance()
                        session.calibration.disconnect()
                    if ownership == 'stopped' and len(sessions) == 1:
                        for command in (8, 12):
                            self.calibration_control.send(handles[0], command)
                            dispatcher.advance()
                            session.reply()
                            dispatcher.advance()
                            if command == 8:
                                self.calibration_control.result(handles[0])
                    if ownership == 'released' and len(sessions) == 1:
                        self.calibration_control.release(handles[0])
                def step(self, deadline):
                    if self.state == EyeServiceState.STREAMING:
                        if len(sessions) == 1:
                            raise EyeUsbDisconnected(errno.ENODEV, 'unplugged')
                        now[0] = 2.
                    super().step(deadline)
            def launch():
                return run(args, transport_factory=Transport, pipeline_factory=object, link_factory=Link,
                           session_factory=Session, service_factory=Camera, clock=lambda:now[0],
                           sleep=lambda delay:now.__setitem__(0,now[0]+delay))
            with self.subTest(ownership=ownership), patch('sranipal_linux.eye_discovery.discover_eye_usb', return_value=(candidate,)):
                if ownership in ('command', 'active'):
                    with self.assertRaisesRegex(RuntimeError, 'outcome is unknown'):
                        launch()
                    self.assertEqual(len(sessions), 1)
                else:
                    self.assertEqual(launch(), 0)
                    self.assertEqual(len(sessions), 2)
                    with self.assertRaises(CalibrationHandleError):
                        sessions[1].calibration_control.send(handles[0], 8)
                with self.assertRaises(CalibrationNotInitializedError):
                    sessions[0].calibration_control.initial()
                self.assertTrue(all(camera.session.link.transport.closed for camera in sessions))

    def test_reconnect_keeps_separate_event_captures(self):
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args()
        args.device, args.device_sysfs, args.unit_serial = 'auto', '1-2.4', 'unit-1'
        args.reconnect, args.record_eye_events = True, 'trial.bin'
        paths = []
        def once(current, **options):
            paths.append(current.record_eye_events)
            if len(paths) == 1:
                raise EyeUsbDisconnected(errno.ENODEV, 'unplugged')
            return 0
        with patch('sranipal_linux.eye_service_cli._run_once', side_effect=once):
            self.assertEqual(run(args, clock=lambda:0., sleep=lambda _:None), 0)
        self.assertEqual(paths,['trial.bin','trial.bin.part2'])

    def test_disconnect_with_unacknowledged_startup_calibration_is_not_reopened(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args()
        args.device, args.device_sysfs, args.unit_serial = 'auto','1-2.4','unit-1'
        args.reconnect = args.calibration_api = True

        class PendingService(Service):
            def step(self, deadline):
                self.session.startup_calibration_write_pending = True
                raise EyeUsbDisconnected(errno.ENODEV, 'disconnected before acknowledgment')

        camera = EyeUsbCandidate('1-2.4','/dev/bus/usb/001/006','1-2.4')
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',return_value=(camera,)), self.assertRaisesRegex(
                RuntimeError,'startup calibration.*unknown'):
            run(args, transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                session_factory=Session,service_factory=PendingService,clock=lambda:0.,
                sleep=lambda _:self.fail('reopened during an uncertain profile write'))
        service = Service.instance
        self.assertEqual(service.session.options['startup_calibration'],'saved-profile')
        self.assertTrue(service.session.link.transport.closed)

    def test_reconnect_reuses_selected_profile_after_file_changes(self):
        import struct
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args()
        args.device, args.device_sysfs, args.unit_serial = 'auto', '1-2.4', 'unit-1'
        args.reconnect = args.calibration_api = True
        args.calibration_restore_serial = args.unit_serial
        profiles = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'calibration.setpm'
            path.write_bytes(struct.pack('<IBII', 1, 1, 7, 42) + b'abc')
            args.calibration_restore_file = str(path)
            def once(current, *, restore_profile, **options):
                profiles.append(restore_profile)
                if len(profiles) == 1:
                    path.unlink()
                    raise EyeUsbDisconnected(errno.ENODEV, 'unplugged')
                return 0
            with patch('sranipal_linux.eye_service_cli._run_once', side_effect=once):
                self.assertEqual(run(args, clock=lambda:0., sleep=lambda _:None), 0)
        self.assertIs(profiles[0], profiles[1])
        self.assertEqual(profiles[1].archive.device_identity, args.unit_serial)
        self.assertEqual(profiles[1].profile_id, 42)

    def test_archive_serial_binds_initial_and_reconnected_sessions(self):
        import json
        from sranipal_linux.calibration_results import CalibrationArchive
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        from unittest.mock import Mock
        args = self.args()
        args.device = 'auto'
        args.reconnect_after_streaming = args.calibration_api = True
        profiles = []
        serials = []
        class Camera(Service):
            def enable_calibration_api(self, **options):
                profiles.append(options['restore_profile'])
                self.calibration_control = Mock()
                self.calibration_control.retire_on_disconnect.return_value = False
            def step(self, deadline):
                if self.state == EyeServiceState.STARTING:
                    serials.append(self.session.options['expected_unit_serial'])
                    self.session.unit_info = {'serial': 'tracker-42'}
                elif self.state == EyeServiceState.STREAMING:
                    if len(profiles) == 1:
                        path.unlink()
                        raise EyeUsbDisconnected(errno.ENODEV, 'gone')
                    raise KeyboardInterrupt
                super().step(deadline)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'profile.json'
            args.calibration_restore_archive = str(path)
            archive = CalibrationArchive('tracker-42', b'saved', 15)
            archive.save(path)
            candidate = EyeUsbCandidate('1-2', '/dev/bus/usb/001/008', '1-2')
            with patch('sranipal_linux.eye_discovery.discover_eye_usb', return_value=(candidate,)):
                self.assertEqual(run(args, pipeline_factory=object, transport_factory=Transport,
                                     session_factory=Session, service_factory=Camera, link_factory=Link,
                                     clock=lambda:0., sleep=lambda _:None), 0)
            self.assertEqual(serials, ['tracker-42', 'tracker-42'])
            self.assertIs(profiles[0], profiles[1])
            self.assertEqual(profiles[0], archive)
            archive.save(path)
            args.unit_serial = 'another-tracker'
            with self.assertRaisesRegex(ValueError, 'must match'):
                run(args, pipeline_factory=self.fail)
            args.unit_serial = None
            contents = json.loads(path.read_text())
            contents['device_identity'] = 'another-tracker'
            path.write_text(json.dumps(contents))
            with self.assertRaisesRegex(ValueError, 'checksum'):
                run(args, pipeline_factory=self.fail)

    def test_usb_node_disappears_between_discovery_and_open(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import LinuxEyeUsb
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1'
        args.reconnect=True;args.reconnect_attempts=1;args.duration=2.;args.reconnect_interval=.1
        now=[0.];opened=[]
        paths=['/dev/bus/usb/001/008','/dev/bus/usb/001/010']
        def discover():
            return [EyeUsbCandidate('1-2.4',paths[len(opened)],'1-2.4')]
        def transport(node):
            opened.append(node)
            if len(opened)==1:
                with patch('sranipal_linux.usb_transport.os.open',side_effect=FileNotFoundError(errno.ENOENT,'gone')):
                    return LinuxEyeUsb(node)
            return Transport(node)
        def clock():now[0]+=.025;return now[0]
        with patch('sranipal_linux.eye_discovery.discover_eye_usb',side_effect=discover):
            self.assertEqual(run(args,transport_factory=transport,pipeline_factory=object,link_factory=Link,
                                 session_factory=Session,service_factory=Service,clock=clock,
                                 sleep=lambda delay:now.__setitem__(0,now[0]+delay)),0)
        self.assertEqual(opened,paths)
        self.assertEqual(Service.instance.session.options['expected_unit_serial'],'unit-1')

    def test_eye_unit_reconnects_only_after_learning_port_and_serial(self):
        import shlex
        from unittest.mock import Mock
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        unit = Path(__file__).resolve().parents[1]/'systemd'/'sranipal-linux-eye.service'
        start = next(line.split('=',1)[1] for line in unit.read_text().splitlines()
                     if line.startswith('ExecStart='))
        args = parser().parse_args(shlex.split(start)[2:])
        self.assertTrue(args.reconnect_after_streaming)
        self.assertTrue(args.allow_wearable_fallback)
        self.assertEqual((args.info_method, args.clock_method), ('query','auto'))
        self.assertEqual(args.subscription_fields,'service-empty')
        self.assertTrue(args.allow_partial_measurements)
        original = EyeUsbCandidate('1-2.4', '/dev/bus/usb/001/005', '1-2.4')
        other = EyeUsbCandidate('1-2.5', '/dev/bus/usb/001/010', '1-2.5')
        moved = EyeUsbCandidate('1-2.4', '/dev/bus/usb/001/009', '1-2.4')
        discoveries = iter(((original,), (other,), (other, moved)))
        sessions = []
        smoothers = []
        class CameraService(Service):
            def enable_calibration_api(self, **kwargs):
                self.calibration_control = Mock()
                self.calibration_control.retire_on_disconnect.return_value = False

            def step(self, deadline):
                if self.state == EyeServiceState.STARTING:
                    self.session.unit_info = {'serial': 'unit-42'}
                    sessions.append(self.session)
                    smoother = self.options['gaze_smoother']
                    smoothers.append((smoother.sensitivity,smoother.enabled))
                    if len(sessions) == 1:
                        smoother.set_sensitivity(.375)
                elif self.state == EyeServiceState.STREAMING:
                    if len(sessions) == 1:
                        raise EyeUsbDisconnected(errno.ENODEV, 'removed during read')
                    raise KeyboardInterrupt
                super().step(deadline)

        now = [0.]
        host = Mock()
        host.start.return_value = (1001, 1002)
        host.ports = (1001, 1002)
        host.replace_service.side_effect = lambda service, **options: setattr(host,'service',service)
        self.assertTrue(args.wake_on_discovery)
        with patch('sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=()), patch(
                'sranipal_linux.eye_discovery.discover_eye_usb', side_effect=discoveries.__next__), patch(
                'sranipal_linux.runtime_host.RuntimeHost',return_value=host):
            self.assertEqual(run(args, pipeline_factory=object, transport_factory=Transport,
                                 session_factory=Session, service_factory=CameraService, link_factory=Link,
                                 clock=lambda:now[0], sleep=lambda dt:now.__setitem__(0,now[0]+dt)), 0)
        self.assertEqual([s.link.transport.node for s in sessions], [original.device_node, moved.device_node])
        self.assertEqual([s.link.transport.calls for s in sessions], [['query','clock-probe','select-channel']]*2)
        self.assertEqual([s.options.get('expected_unit_serial') for s in sessions], [None, 'unit-42'])
        self.assertEqual(smoothers,[(.007,False),(.375,False)])
        self.assertTrue(all(s.link.transport.closed for s in sessions))
        host.start.assert_called_once_with(*args.runtime_ports)
        attachments = host.replace_service.call_args_list
        self.assertEqual([call.args[0].session for call in attachments], sessions)
        self.assertTrue(all(call.kwargs == {'preparing':True} for call in attachments))
        host.close.assert_called_once()

    def test_wake_on_discovery_binds_verified_hid_before_reconnect(self):
        from unittest.mock import Mock
        from sranipal_linux.eye_discovery import EyeUsbCandidate, EyeHidCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args()
        args.device = 'auto'
        args.device_wait = 1.
        args.wake_on_discovery = args.reconnect_after_streaming = True
        args.reconnect_interval = .01
        eye = EyeUsbCandidate('1-2.4','/dev/bus/usb/001/005','1-2.4')
        hid1 = EyeHidCandidate('/dev/hidraw3','1-2.3')
        waiting = EyeHidCandidate('/dev/hidraw5','1-2.3')
        hid2 = EyeHidCandidate('/dev/hidraw7','1-2.3')
        other = EyeHidCandidate('/dev/hidraw8','1-3.3')

        class Trial(Service):
            def step(self, deadline):
                if self.state == EyeServiceState.STARTING:
                    self.session.unit_info = {'serial':'test-unit'}
                elif self.state == EyeServiceState.STREAMING:
                    raise EyeUsbDisconnected(errno.ENODEV, 'removed')
                super().step(deadline)

        for replacement in (b'original',b'different'):
            with self.subTest(replacement=replacement):
                first, second = Mock(), Mock()
                first.serial_bytes.return_value = b'original'
                second.serial_bytes.return_value = replacement
                now = [0.]
                args.reconnect_attempts = 1
                with patch('sranipal_linux.eye_discovery.discover_eye_status_hid',
                           side_effect=[(),(hid1,),(waiting,),(other,hid2)]), patch(
                        'sranipal_linux.eye_discovery.discover_eye_usb',side_effect=[(),(eye,),(eye,)]), patch(
                        'sranipal_linux.hid_control.LinuxHid',
                        side_effect=[first,PermissionError(errno.EACCES,'ACL pending'),second]) as open_hid, patch(
                        'sranipal_linux.hid_keepalive.HidKeepaliveWorker') as worker:
                    expected = EyeUsbDisconnected if replacement == b'original' else ValueError
                    with self.assertRaises(expected):
                        run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                            session_factory=Session,service_factory=Trial,clock=lambda:now[0],
                            sleep=lambda dt:now.__setitem__(0,now[0]+dt))
                    self.assertEqual([c.args[0] for c in open_hid.call_args_list], [hid1.node,waiting.node,hid2.node])
                    self.assertTrue(all(c.kwargs['own_transport'] for c in worker.call_args_list))
                    for opened in (first,second):
                        opened.require_usb_port.assert_called_once_with('1-2.3')
                        opened.require_status_usage.assert_called_once()
                    first.close.assert_not_called()  # Ownership was passed to the mocked worker.
                    self.assertEqual(second.close.call_count, int(replacement != b'original'))
                    self.assertEqual(worker.call_count,2 if replacement == b'original' else 1)
                    self.assertTrue(all(c.kwargs['request_status'] for c in worker.call_args_list))
                    self.assertEqual(worker.return_value.stop.call_count,worker.call_count)

    def test_paired_hid_access_deadline_and_stop(self):
        from sranipal_linux.eye_discovery import EyeHidCandidate
        from sranipal_linux.eye_service_cli import _run_once
        args = self.args('wearable-only')
        args.device, args.device_wait, args.reconnect = 'auto', .5, True
        args.hid_node, args.hid_sysfs = 'auto', '1-2.3'
        selected = EyeHidCandidate('/dev/hidraw4', args.hid_sysfs)
        denied = PermissionError(errno.EPERM, 'node still inaccessible')
        for stop, deadline, elapsed, opens in ((False, None, .5, 3), (False, .15, .15, 1),
                                               (True, None, .2, 1)):
            now = [0.]
            args._stop_requested = lambda: stop and now[0] > 0
            args.require_fresh_output = True
            with self.subTest(stop=stop, deadline=deadline), patch(
                    'sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=(selected,)), patch(
                    'sranipal_linux.hid_control.LinuxHid', side_effect=denied) as acquire, patch(
                    'sranipal_linux.eye_discovery.discover_eye_usb') as usb, patch(
                    'sranipal_linux.hid_keepalive.HidKeepaliveWorker') as worker:
                options = dict(expected_hid_serial=b'original', clock=lambda: now[0], overall_deadline=deadline,
                               sleep=lambda seconds: now.__setitem__(0, now[0]+seconds))
                if stop:
                    self.assertEqual(_run_once(args, **options), 2)
                else:
                    with self.assertRaises(PermissionError) as error:
                        _run_once(args, **options)
                    self.assertIs(error.exception, denied)
                self.assertAlmostEqual(now[0], elapsed)
                self.assertEqual(acquire.call_count, opens)
                worker.assert_not_called()
                usb.assert_not_called()

    def test_hid_access_shares_usb_wait_and_never_retries_a_status_request(self):
        from unittest.mock import Mock
        from sranipal_linux.eye_discovery import EyeDeviceNotFound, EyeHidCandidate
        from sranipal_linux.eye_service_cli import _run_once
        args = self.args('wearable-only')
        args.device, args.device_wait, args.reconnect = 'auto', .5, True
        args.hid_node, args.hid_sysfs, args.hid_request_status = 'auto', '1-2.3', True
        selected = EyeHidCandidate('/dev/hidraw4', args.hid_sysfs)
        for worker_error in (None, PermissionError(errno.EACCES, 'status request denied')):
            now = [0.]
            hid = Mock()
            hid.serial_bytes.return_value = b'original'
            with self.subTest(worker_error=worker_error), patch(
                    'sranipal_linux.eye_discovery.discover_eye_status_hid', return_value=(selected,)), patch(
                    'sranipal_linux.hid_control.LinuxHid',
                    side_effect=[PermissionError(errno.EACCES, 'ACL pending'), hid]) as acquire, patch(
                    'sranipal_linux.hid_keepalive.HidKeepaliveWorker') as worker, patch(
                    'sranipal_linux.eye_discovery.discover_eye_usb', return_value=()) as usb:
                worker.return_value.wait_ready.side_effect = worker_error
                with self.assertRaises(PermissionError if worker_error else EyeDeviceNotFound) as failure:
                    _run_once(args, expected_hid_serial=b'original', clock=lambda: now[0],
                              sleep=lambda seconds: now.__setitem__(0, now[0]+seconds))
                if worker_error:
                    self.assertIs(failure.exception, worker_error)
                    usb.assert_not_called()
                self.assertAlmostEqual(now[0], .2 if worker_error else .5)
                self.assertEqual(acquire.call_count, 2)
                worker.return_value.start.assert_called_once()
                worker.return_value.stop.assert_called_once()

    def test_warm_eye_usb_available_with_inaccessible_optional_hid(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate, EyeHidCandidate
        args = self.args()
        args.device, args.device_wait, args.wake_on_discovery = 'auto', 1., True
        eye = EyeUsbCandidate('1-2.4','/dev/bus/usb/001/005','1-2.4')
        hid = EyeHidCandidate('/dev/hidraw3','1-2.3')
        now = [0.]
        def clock():
            now[0] += .05
            return now[0]
        with patch('sranipal_linux.eye_discovery.discover_eye_usb', return_value=[eye]), patch(
                'sranipal_linux.eye_discovery.discover_eye_status_hid',return_value=[hid]), patch(
                'sranipal_linux.hid_control.LinuxHid',side_effect=PermissionError(errno.EACCES,'node inaccessible')), patch(
                'sranipal_linux.hid_keepalive.HidKeepaliveWorker') as worker:
            self.assertEqual(run(args,transport_factory=Transport,pipeline_factory=object,
                                 link_factory=Link,session_factory=Session,service_factory=Service,clock=clock),0)
            worker.assert_not_called()

    def test_unbound_reconnect_stops_on_removal_before_first_stream(self):
        from sranipal_linux.eye_discovery import EyeUsbCandidate
        from sranipal_linux.usb_transport import EyeUsbDisconnected
        args = self.args()
        args.device = 'auto'
        args.reconnect_after_streaming = True
        candidate = EyeUsbCandidate('1-2.4', '/dev/bus/usb/001/005', '1-2.4')
        with patch('sranipal_linux.eye_discovery.discover_eye_usb', return_value=(candidate,)), self.assertRaises(EyeUsbDisconnected):
            def removed(node):
                raise EyeUsbDisconnected(errno.ENODEV, 'removed on open')
            run(args, pipeline_factory=object, transport_factory=removed, clock=lambda:0.,
                sleep=lambda _:self.fail('retried without an established identity'))

    def test_reconnect_policy_rejects_unsafe_or_ambiguous_modes_before_io(self):
        for field,value in (('unit_serial',None),('device_sysfs',None),
                            ('hid_node','auto'),('calibration_restore_file','/profile'),('calibration_console',True)):
            args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1';args.reconnect=True
            setattr(args,field,value);calls=[]
            with self.subTest(field=field),self.assertRaises(ValueError):
                run(args,transport_factory=lambda node:calls.append('open'),pipeline_factory=lambda:calls.append('model'))
            self.assertEqual(calls,[])

    def test_reconnect_does_not_retry_non_read_transport_failure(self):
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1';args.reconnect=True
        attempts=[]
        def fail(*a,**k):attempts.append(1);raise OSError(errno.ENODEV,'write outcome unknown')
        with patch('sranipal_linux.eye_service_cli._run_once',side_effect=fail):
            with self.assertRaises(OSError):run(args,clock=lambda:0.,sleep=lambda _:self.fail('unexpected retry'))
        self.assertEqual(len(attempts),1)

    def test_reconnect_waits_for_missing_device_and_obeys_retry_limit(self):
        from sranipal_linux.eye_discovery import EyeDeviceNotFound
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1'
        args.reconnect=True;args.reconnect_attempts=1;args.duration=5
        now=[0.];attempts=[]
        def missing(*a,**k):attempts.append(1);raise EyeDeviceNotFound('absent')
        with patch('sranipal_linux.eye_service_cli._run_once',side_effect=missing):
            with self.assertRaises(EyeDeviceNotFound):
                run(args,clock=lambda:now[0],sleep=lambda n:now.__setitem__(0,now[0]+n))
        self.assertEqual(len(attempts),2)

    def test_discovery_backend_is_pinned_through_retry_and_released_at_exit(self):
        import os
        from sranipal_linux.eye_discovery import EyeDeviceNotFound
        from sranipal_linux.eye_discovery_backend import eye_discovery_backend
        args = self.args()
        args.device, args.device_sysfs, args.unit_serial = 'auto', '1-2.4', 'unit-1'
        args.reconnect, args.reconnect_attempts = True, 1
        selected = []

        def attempt(*args, **kwargs):
            selected.append(eye_discovery_backend())
            if len(selected) == 1:
                os.environ['SRANIPAL_LINUX_EYE_DISCOVERY'] = 'invalid'
                raise EyeDeviceNotFound('synthetic disconnect')
            return 0

        with patch.dict(os.environ, SRANIPAL_LINUX_EYE_DISCOVERY='python'), patch(
                'sranipal_linux.eye_service_cli._run_once', side_effect=attempt) as run_once:
            self.assertEqual(run(args, clock=lambda: 0., sleep=lambda _: None), 0)
            self.assertEqual(selected, ['python', 'python'])
            with self.assertRaisesRegex(ValueError, 'SRANIPAL_LINUX_EYE_DISCOVERY'):
                run(args)
            self.assertEqual(run_once.call_count, 2)

    def test_reconnect_does_not_retry_identity_mismatch(self):
        from sranipal_linux.eye_session import EyeSessionError
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1';args.reconnect=True
        with patch('sranipal_linux.eye_service_cli._run_once',side_effect=EyeSessionError('unit serial mismatch')) as once:
            with self.assertRaises(EyeSessionError):run(args,clock=lambda:0.,sleep=lambda _:self.fail('unexpected retry'))
        self.assertEqual(once.call_count,1)

    def test_auto_hid_ambiguity_is_rejected_before_model_or_device_open(self):
        from sranipal_linux.eye_discovery import DiscoveryError, EyeHidCandidate
        args=self.args();args.hid_node='auto';called=[]
        matches = [EyeHidCandidate('/dev/hidraw1','1-2'), EyeHidCandidate('/dev/hidraw2','1-3')]
        with patch('sranipal_linux.eye_discovery.discover_eye_status_hid',return_value=matches):
            with self.assertRaises(DiscoveryError):
                run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_auto_hid_without_port_rechecks_product_before_status_request(self):
        from unittest.mock import Mock
        from sranipal_linux.eye_discovery import EyeHidCandidate
        args = self.args('wearable-only')
        args.hid_node, args.hid_request_status = 'auto', True
        selected = EyeHidCandidate('/dev/hidraw7', '1-2.3')
        for descriptor_visible in (False, True):
            hid = Mock()
            hid.require_usb_port.side_effect = ValueError('replaced device')
            with self.subTest(descriptor_visible=descriptor_visible), patch(
                    'sranipal_linux.eye_discovery.discover_eye_status_hid',
                    return_value=(selected,) if descriptor_visible else ()), patch(
                    'sranipal_linux.eye_discovery.discover_eye_hid', return_value=(selected,)), patch(
                    'sranipal_linux.hid_control.LinuxHid', return_value=hid) as open_hid, patch(
                    'sranipal_linux.hid_keepalive.HidKeepaliveWorker') as worker:
                with self.assertRaisesRegex(ValueError, 'replaced device'):
                    run(args, transport_factory=lambda _: self.fail('unexpected USB open'))
                open_hid.assert_called_once_with(selected.node, writable=True)
                hid.require_usb_port.assert_called_once_with(selected.usb_topology)
                hid.serial_bytes.assert_not_called()
                hid.close.assert_called_once_with()
                worker.assert_not_called()

    def test_explicit_hid_keepalive_lifetime_wraps_eye_service(self):
        args=self.args();args.hid_node='/dev/hidraw1';args.hid_request_status=True
        calls=[];now=[0.]
        def clock():now[0]+=.1;return now[0]
        class Hid:
            def require_usb_port(self, port):pass
            def require_status_usage(self):pass
            def __init__(self,node,*,writable):calls.append(('hid_open',node,writable))
            def serial_bytes(self):return b'private'
            def close(self):calls.append(('hid_close',))
        class Worker:
            def __init__(self,hid,serial,*,request_status,clock,own_transport):
                self.hid=hid;calls.append(('worker_init',request_status))
            def start(self):calls.append(('worker_start',))
            def wait_ready(self,timeout):calls.append(('worker_ready',))
            def check(self):calls.append(('worker_check',))
            def stop(self):calls.append(('worker_stop',));self.hid.close()
        with patch('sranipal_linux.hid_control.LinuxHid',Hid),patch('sranipal_linux.hid_keepalive.HidKeepaliveWorker',Worker):
            self.assertEqual(run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                                 session_factory=Session,service_factory=Service,clock=clock),0)
        self.assertEqual(calls[:3],[('hid_open','/dev/hidraw1',True),('worker_init',True),('worker_start',)])
        self.assertIn(('worker_check',),calls)
        self.assertEqual(calls[-2:],[('worker_stop',),('hid_close',)])

    def test_startup_timeout_leaves_inflight_hid_owned_until_ioctl_returns(self):
        import threading
        from unittest.mock import Mock
        from sranipal_linux.hid_keepalive import HidKeepaliveWorker
        args = self.args()
        args.hid_node = '/dev/hidraw1'
        args.hid_request_status = True
        args.io_timeout = .02
        hid = Mock()
        hid.serial_bytes.return_value = b'unit'
        released, closed = threading.Event(), threading.Event()
        hid.send_feature.side_effect = lambda report: released.wait(3)
        hid.close.side_effect = closed.set
        class QuickStop(HidKeepaliveWorker):
            def stop(self):
                super().stop(timeout=.02)
        with patch('sranipal_linux.hid_control.LinuxHid', return_value=hid), patch(
                'sranipal_linux.hid_keepalive.HidKeepaliveWorker',QuickStop):
            try:
                with self.assertRaisesRegex(TimeoutError,'still in use'):
                    run(args,pipeline_factory=object,transport_factory=lambda node:self.fail('USB opened'))
                hid.close.assert_not_called()
            finally:
                released.set()
                self.assertTrue(closed.wait(1))
            hid.close.assert_called_once_with()

    def test_status_request_requires_explicit_hid_before_any_io(self):
        args=self.args();args.hid_request_status=True;called=[]
        with self.assertRaises(ValueError):run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_hub_and_exact_port_must_agree_before_device_wake(self):
        args=self.args()
        args.headset_hub='1-2'
        args.hid_node='auto'
        args.device='auto'
        args.device_wait=.5
        args.device_sysfs='1-20.4'
        with self.assertRaisesRegex(ValueError,'outside --headset-hub'):
            run(args,pipeline_factory=lambda:self.fail('model initialized before device validation'))

    def test_hid_sysfs_requires_auto_before_open(self):
        args=self.args();args.hid_node='/dev/hidraw3';args.hid_sysfs='1-2.3';called=[]
        with self.assertRaises(ValueError):run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_hid_sysfs_selection_rejects_ambiguous_candidates_before_open(self):
        from sranipal_linux.eye_discovery import EyeHidCandidate,DiscoveryError
        args=self.args();args.hid_node='auto';args.hid_sysfs='1-2.3';called=[]
        matches=[EyeHidCandidate('/dev/hidraw1','1-2.3'),EyeHidCandidate('/dev/hidraw2','1-2.3')]
        with patch('sranipal_linux.eye_discovery.discover_eye_status_hid',return_value=matches):
            with self.assertRaises(DiscoveryError):run(args,transport_factory=lambda _:called.append('usb'),pipeline_factory=lambda:called.append('model'))
        self.assertEqual(called,[])

    def test_hid_sysfs_selects_requested_interface(self):
        from sranipal_linux.eye_discovery import EyeHidCandidate
        args=self.args();args.hid_node='auto';args.hid_sysfs='1-2.4';opened=[];now=[0.]
        def clock():now[0]+=.1;return now[0]
        class Hid:
            def require_usb_port(self, port):pass
            def require_status_usage(self):pass
            def __init__(self,node,*,writable):opened.append(node)
            def serial_bytes(self):return b'private'
            def close(self):pass
        class Worker:
            def __init__(self,*a,**k):pass
            def start(self):pass
            def wait_ready(self,*a):pass
            def check(self):pass
            def stop(self):pass
        candidates=[EyeHidCandidate('/dev/hidraw1','1-2.3'),EyeHidCandidate('/dev/hidraw2','1-2.4')]
        same_port = EyeHidCandidate('/dev/hidraw3', '1-2.4')
        with patch('sranipal_linux.eye_discovery.discover_eye_hid',return_value=[*candidates, same_port]),\
             patch('sranipal_linux.eye_discovery.discover_eye_status_hid',return_value=candidates),\
             patch('sranipal_linux.hid_control.LinuxHid',Hid),\
             patch('sranipal_linux.hid_keepalive.HidKeepaliveWorker',Worker):
            run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                session_factory=Session,service_factory=Service,clock=clock)
        self.assertEqual(opened,['/dev/hidraw2'])

    def test_hid_identity_mismatch_prevents_keepalive_or_eye_open(self):
        args=self.args();args.hid_node='/dev/hidraw1';calls=[]
        class Hid:
            def require_usb_port(self, port):pass
            def require_status_usage(self):pass
            def __init__(self,node,*,writable):calls.append('hid-open')
            def serial_bytes(self):return b'other-device'
            def close(self):calls.append('hid-close')
        class Worker:
            def __init__(self,*a,**kw):calls.append('worker')
        with tempfile.TemporaryDirectory() as directory:
            serial=Path(directory)/'serial';serial.write_bytes(b'expected\n');args.hid_serial_file=str(serial)
            with patch('sranipal_linux.hid_control.LinuxHid',Hid),patch('sranipal_linux.hid_keepalive.HidKeepaliveWorker',Worker):
                with self.assertRaisesRegex(ValueError,'HID serial does not match'):
                    run(args,transport_factory=lambda _:calls.append('usb'),pipeline_factory=object,clock=lambda:0)
        self.assertEqual(calls,['hid-open','hid-close'])

    def test_reconnect_reopens_both_devices_after_hid_read_disconnect(self):
        self.check_hid_reconnect(use_hub=False)

    def test_hub_selection_keeps_both_interfaces_on_selected_branch_across_reconnect(self):
        self.check_hid_reconnect(use_hub=True)

    def check_hid_reconnect(self,use_hub):
        from sranipal_linux.eye_discovery import EyeUsbCandidate,EyeHidCandidate
        from sranipal_linux.hid_keepalive import HidKeepaliveDisconnected
        args=self.args();args.device='auto';args.device_sysfs='1-2.4';args.unit_serial='unit-1';args.reconnect=True
        args.hid_node='auto';args.hid_sysfs='1-2.3';args.duration=2.;args.reconnect_interval=.1
        if use_hub:
            args.headset_hub='1-2'
            args.device_sysfs=None
            args.hid_sysfs=None
        now=[0.];hid_open=[];usb_open=[];workers=[];instances=[]
        usb_candidates=iter(((EyeUsbCandidate('1-2.4','/dev/bus/usb/001/008','1-2.4'),),
                             (EyeUsbCandidate('1-2.4','/dev/bus/usb/001/009','1-2.4'),)))
        hid_candidates=iter(((EyeHidCandidate('/dev/hidraw1','1-2.3'),),(EyeHidCandidate('/dev/hidraw4','1-2.3'),)))
        if use_hub:
            other_usb=EyeUsbCandidate('1-20.4','/dev/bus/usb/001/020','1-20.4')
            other_hid=EyeHidCandidate('/dev/hidraw20','1-20.3')
            usb_candidates=iter([(other_usb,*batch) for batch in usb_candidates])
            hid_candidates=iter([(other_hid,*batch) for batch in hid_candidates])
        class Hid:
            def require_usb_port(self, port):pass
            def require_status_usage(self):pass
            def __init__(self,node,*,writable):hid_open.append(node)
            def serial_bytes(self):return b'expected'
            def close(self):pass
        class Worker:
            def __init__(self,*a,**kw):self.index=len(workers);workers.append(self)
            def start(self):pass
            def wait_ready(self,*a):pass
            def stop(self):pass
            def check(self):
                if self.index==0:raise HidKeepaliveDisconnected('gone')
        class RunningService(Service):
            def __init__(self,session,**kwargs):super().__init__(session,**kwargs);instances.append(self)
            def step(self,deadline):
                if self.state==EyeServiceState.STARTING:self.state=EyeServiceState.STREAMING
                elif self.state==EyeServiceState.STOPPING:self.state=EyeServiceState.CLOSED
                else:now[0]=2.
        def transport(node):usb_open.append(node);return Transport(node)
        with tempfile.TemporaryDirectory() as directory:
            serial=Path(directory)/'serial';serial.write_bytes(b'expected');args.hid_serial_file=str(serial)
            with patch('sranipal_linux.eye_discovery.discover_eye_usb',side_effect=lambda:next(usb_candidates)),\
                 patch('sranipal_linux.eye_discovery.discover_eye_status_hid',return_value=()),\
                 patch('sranipal_linux.eye_discovery.discover_eye_hid',side_effect=lambda:next(hid_candidates)),\
                 patch('sranipal_linux.hid_control.LinuxHid',Hid),patch('sranipal_linux.hid_keepalive.HidKeepaliveWorker',Worker):
                self.assertEqual(run(args,transport_factory=transport,pipeline_factory=object,link_factory=Link,
                    session_factory=Session,service_factory=RunningService,clock=lambda:now[0],
                    sleep=lambda n:now.__setitem__(0,now[0]+n)),0)
        self.assertEqual(hid_open,['/dev/hidraw1','/dev/hidraw4'])
        self.assertEqual(usb_open,['/dev/bus/usb/001/008','/dev/bus/usb/001/009'])
        self.assertTrue(all(s.session.link.transport.closed for s in instances))

    def test_console_is_opt_in_and_polled_by_launcher(self):
        args=self.args();args.calibration_console=True;calls=[];now=[0.]
        def clock():now[0]+=.1;return now[0]
        class Console:
            def __init__(self,service,output):calls.append('init')
            def help(self):calls.append('help')
            def report(self):calls.append('report')
            def poll_input(self,fd):calls.append(('poll',fd))
        class Input(io.StringIO):
            def fileno(self):return 42
        with patch('sranipal_linux.calibration_console.CalibrationConsole',Console),patch('sys.stdin',Input()):
            self.assertEqual(run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                                 session_factory=Session,service_factory=Service,clock=clock),0)
        self.assertEqual(calls[:2],['init','help'])
        self.assertIn(('poll',42),calls)

    def test_optional_foveated_stream_uses_selected_field_profile(self):
        for mode in ('explicit','service-empty'):
            args=self.args()
            args.include_foveated=True
            args.subscription_fields=mode
            now=[0.]
            def clock():now[0]+=.1;return now[0]
            run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                session_factory=Session,service_factory=Service,clock=clock)
            options=Service.instance.session.options
            self.assertEqual(options['streams'],(0x505,0x50b,0x509))
            self.assertTrue(options['optional_foveated'])
            self.assertEqual(options['stream_fields'].get(0x509), (1,2,3,4,5,6) if mode=='explicit' else None)

    def test_convergence_fields_are_requested_only_when_explicit(self):
        args=self.args();args.include_convergence=True;now=[0.]
        def clock():now[0]+=.1;return now[0]
        run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
            session_factory=Session,service_factory=Service,clock=clock)
        fields=Service.instance.session.options['stream_fields'][0x505]
        self.assertEqual(fields[-2:],(28,29))

class HostedRuntimeTests(unittest.TestCase):
    def test_host_port_conflict_unsubscribes_before_transport_close(self):
        import socket

        class Camera(Service):
            def enable_calibration_api(self, **options):
                self.calls.append('calibration-api')

        args = CliTests().args()
        args.calibration_no_local_profile = True
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1',0))
            occupied.listen()
            args.runtime_ports = (0,occupied.getsockname()[1])
            with self.assertRaises(OSError) as caught:
                run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                    session_factory=Session,service_factory=Camera)
        self.assertEqual(caught.exception.errno,errno.EADDRINUSE)
        self.assertEqual(Service.instance.calls,['start','step','calibration-api','stop','step','close'])
        self.assertTrue(Service.instance.session.link.transport.closed)

    def test_control_startup_error_survives_failed_unsubscribe(self):
        class Camera(Service):
            def enable_calibration_api(self, **options):
                raise FileExistsError('control path occupied')
            def stop(self):
                self.calls.append('stop')
                raise TimeoutError('unsubscribe failed')

        args = CliTests().args()
        args.calibration_api = True
        with self.assertRaisesRegex(RuntimeError,'control path occupied.*shutdown was not confirmed: unsubscribe failed') as caught:
            run(args,transport_factory=Transport,pipeline_factory=object,link_factory=Link,
                session_factory=Session,service_factory=Camera)
        self.assertIsInstance(caught.exception.__cause__,TimeoutError)
        self.assertEqual(Service.instance.calls,['start','step','stop','close'])

    def test_launcher_owns_both_endpoints_and_cleans_up_an_idle_peer(self):
        import os
        import tempfile
        import socket
        import time
        from contextlib import closing
        from sranipal_linux.runtime_host import RuntimeHost
        from sranipal_linux.runtime_tcp import RuntimeRequestChannel, open_registration

        args = CliTests().args()
        args.runtime_ports = (0, 0)
        args.calibration_no_local_profile = True
        hosts = []
        original = RuntimeHost.start

        def start(host, *ports):
            actual = original(host, *ports)
            hosts.append((host, actual))
            return actual

        owner = self
        class Tracking(Service):
            def enable_calibration_api(self, **options):self.calls.append(("calibration-api", options))
            tested = False
            def step(self, deadline):
                super().step(deadline)
                if hosts and not self.tested:
                    self.tested = True
                    host, (master, alive) = hosts[0]
                    with open_registration(master, 55, "linux") as client:
                        owner.assertEqual(client.connect(), 0)
                        owner.assertEqual(host.context_count, 1)
                    owner.assertEqual(host.context_count, 0)
                    with closing(RuntimeRequestChannel(alive, 1)) as channel:
                        channel.send_request(b"Are you alive?")
                        owner.assertEqual(channel.receive_callback(time.monotonic()+1), bytes(1))
                    idle = socket.create_connection(("127.0.0.1", master), 1)
                    owner.addCleanup(idle.close)

        now = [0.]
        def clock():
            now[0] += .05
            return now[0]
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.dict(os.environ, SRANIPAL_LINUX_FRAME_DIR=directory.name), patch.object(RuntimeHost, 'start', start):
            run(args, transport_factory=Transport, pipeline_factory=object, link_factory=Link,
                session_factory=Session, service_factory=Tracking, clock=clock, clock_ns=lambda: 1234567890)
        self.assertIn(("calibration-api", {"restore_profile": None, "no_local_profile": True}), Service.instance.calls)
        self.assertTrue(Service.instance.tested)
        self.assertEqual(Service.instance.timesync_attempt_limit, 999)
        self.assertTrue(Service.instance.options["publish_eye_image"])
        smoother = Service.instance.options["gaze_smoother"]
        self.assertEqual(smoother.sensitivity, .007)
        self.assertFalse(smoother.enabled)
        self.assertEqual(Service.instance.options["gaze_clock"](), 1.234)
        host, ports = hosts[0]
        self.assertIsNone(host.ports)
        for port in ports:
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", port), .3)
