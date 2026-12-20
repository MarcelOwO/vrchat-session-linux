import tempfile
from pathlib import Path
import unittest
from sranipal_linux.lip_discovery import discover_facial_cameras,select_facial_camera,FacialDiscoveryError

class LipDiscoveryTests(unittest.TestCase):
    def test_usb_ancestor_priority_and_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);cls=root/'class/video4linux';cls.mkdir(parents=True)
            def add(index,name,vid,pid):
                dev=root/'devices'/str(index);interface=dev/'interface';interface.mkdir(parents=True)
                (dev/'idVendor').write_text(vid);(dev/'idProduct').write_text(pid)
                (dev/'serial').write_bytes(b'fixture-serial\n')
                node=cls/f'video{index}';node.mkdir();(node/'name').write_text(name)
                (node/'index').write_text('0\n')
                (node/'device').symlink_to(interface)
            add(0,'USB Camera-OV580','05a9','0581')
            add(1,'Other camera','0bb4','0321')
            add(2,'Unrelated','0bb4','030c')
            cameras=discover_facial_cameras(root)
            self.assertEqual([c.node for c in cameras],['/dev/video1','/dev/video0'])
            selected=select_facial_camera(cameras)
            self.assertEqual((selected.node,selected.video_index,selected.usb_serial),('/dev/video1',0,b'fixture-serial'))
            add(3,'Second interface','0bb4','0321')
            cameras=discover_facial_cameras(root)
            with self.assertRaises(FacialDiscoveryError):select_facial_camera(cameras)
            self.assertEqual(select_facial_camera(cameras,node='/dev/video3').usb_id,'0bb4:0321')

    def test_required_inventory_metadata_permission_is_not_an_empty_scan(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'class/video4linux/video3').mkdir(parents=True)
            with patch.object(Path, 'read_text', side_effect=PermissionError(13, 'camera name denied')):
                with self.assertRaises(PermissionError):
                    discover_facial_cameras(root)
            self.assertEqual(discover_facial_cameras(root), ())

    def test_opened_fd_rechecks_serial_and_video_index(self):
        import os
        import stat
        from types import SimpleNamespace
        from unittest.mock import patch
        from sranipal_linux.lip_discovery import FacialCameraCandidate, verify_open_camera
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            usb=root/'devices/1-2'
            interface=usb/'1-2:1.0'
            interface.mkdir(parents=True)
            for name,value in [('idVendor','0bb4'),('idProduct','0321'),('serial','original')]:
                (usb/name).write_text(value)
            node=root/'dev/char/81:9'
            node.mkdir(parents=True)
            (node/'device').symlink_to(interface)
            (node/'index').write_text('0')
            candidate=FacialCameraCandidate('/dev/video9','0bb4:0321','camera',0,str(interface),0,b'original')
            info=SimpleNamespace(st_mode=stat.S_IFCHR,st_rdev=os.makedev(81,9))
            with patch('sranipal_linux.lip_discovery.os.fstat',return_value=info):
                self.assertEqual(verify_open_camera(candidate,12,sysfs=root),usb)
                (node/'index').write_text('1')
                with self.assertRaisesRegex(ValueError,'index changed'):verify_open_camera(candidate,12,sysfs=root)
                (node/'index').write_text('0')
                (usb/'serial').write_text('replacement')
                with self.assertRaisesRegex(ValueError,'serial changed'):verify_open_camera(candidate,12,sysfs=root)

    def test_auto_selection_queries_node_specific_capture_caps_before_opening_tracker(self):
        import os
        import errno
        from unittest.mock import patch
        from sranipal_linux.lip_discovery import FacialCameraCandidate
        from sranipal_linux.lip_v4l2 import QUERYCAP, TRY_FMT
        from sranipal_linux.lip_service_cli import parser

        args=parser().parse_args(['--version','both','--packing','native','--timestamp','host-monotonic'])
        self.assertEqual(args.node,'auto')
        nodes=[FacialCameraCandidate(f'/dev/video{i}',None,'HTC Multimedia Camera',rank,'/sys/mock')
               for i,rank in ((1,0),(2,0),(3,1))]
        capture=0x04000001
        caps={1:0x00800000, 2:capture, 3:capture}
        modes={}
        def open_node(path,flags):
            self.assertEqual(flags & os.O_ACCMODE,os.O_RDONLY)
            return int(path.removeprefix('/dev/video'))
        def query(fd,cmd,cap,mutate):
            if cmd==QUERYCAP:
                cap.capabilities=0x80000000|capture
                cap.device_caps=caps[fd]
            else:
                self.assertEqual(cmd, TRY_FMT)
                pix=cap.fmt.pix
                self.assertEqual((cap.type,pix.width,pix.height,pix.pixelformat,pix.field),
                                 (1,400,400,int.from_bytes(b'YUYV','little'),1))
                if modes.get(fd)=='unavailable':
                    raise OSError(errno.ENOTTY,'unsupported ioctl')
                if modes.get(fd)=='wrong size':
                    pix.width=640
        with patch('sranipal_linux.lip_v4l2.os.open',side_effect=open_node), \
             patch('sranipal_linux.lip_v4l2.verify_open_camera'), \
             patch('sranipal_linux.lip_v4l2.fcntl.ioctl',side_effect=query), \
             patch('sranipal_linux.lip_v4l2.os.close') as close:
            self.assertEqual(select_facial_camera(nodes,node=args.node),nodes[1])
            self.assertEqual([c.args[0] for c in close.call_args_list],[1,2])
            caps[1]=capture
            with self.assertRaises(FacialDiscoveryError):select_facial_camera(nodes,node=args.node)
            modes[1]='wrong size'
            self.assertEqual(select_facial_camera(nodes,node=args.node),nodes[1])
            modes[1]='unavailable'
            self.assertEqual(select_facial_camera(nodes,node=args.node),nodes[1])
            modes[2]='wrong size'
            self.assertEqual(select_facial_camera(nodes,node=args.node),nodes[0])
            caps[1]=caps[2]=0x00800000
            self.assertEqual(select_facial_camera(nodes,node=args.node),nodes[2])

    def test_reconnect_without_video_index_probes_only_original_interface(self):
        from dataclasses import replace
        from unittest.mock import patch
        from sranipal_linux.lip_discovery import FacialCameraCandidate, select_reconnected_camera, FacialCameraChanged
        original = FacialCameraCandidate('/dev/video4','0bb4:0321','tracker',0,'/sys/cam',usb_serial=b'one')
        moved = replace(original,node='/dev/video9')
        sibling = replace(original,node='/dev/video10')
        replacement = replace(original,usb_serial=b'two')
        for sibling_result in (False, FacialCameraChanged('node reused')):
            with self.subTest(sibling_result=sibling_result), patch('sranipal_linux.lip_v4l2.probe_capture_node',
                    side_effect=[sibling_result,True]) as probe:
                self.assertEqual(select_reconnected_camera((replacement,sibling,moved),original),moved)
                self.assertEqual([call.args[0] for call in probe.call_args_list],[sibling,moved])
        with patch('sranipal_linux.lip_v4l2.probe_capture_node',return_value=True):
            with self.assertRaises(FacialDiscoveryError):
                select_reconnected_camera((sibling,moved),original)

    def test_auto_selection_continues_when_a_probe_node_disappears(self):
        import errno
        from unittest.mock import patch
        from sranipal_linux.lip_discovery import FacialCameraCandidate
        nodes = [FacialCameraCandidate(f'/dev/video{i}', '0bb4:0321', 'camera', 0, f'/sys/{i}')
                 for i in (1, 2)]
        with patch('sranipal_linux.lip_v4l2.probe_capture_node',
                   side_effect=[FileNotFoundError(errno.ENOENT,'gone'), True]):
            self.assertEqual(select_facial_camera(nodes, node='auto'), nodes[1])
        with patch('sranipal_linux.lip_v4l2.probe_capture_node',
                   side_effect=PermissionError(errno.EACCES,'permission denied')):
            with self.assertRaises(PermissionError):
                select_facial_camera(nodes, node='auto')
