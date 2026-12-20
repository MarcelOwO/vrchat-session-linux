use super::*;
use sranipal_core::uvc;
fn fixture() -> Fake {
    let f = Fake::default();
    let mut raw = vec![
        9, 2, 44, 0, 1, 1, 0, 128, 50, 9, 4, 0, 0, 0, 14, 1, 0, 0, 26, 0x24, 6, 6,
    ];
    raw.extend(uvc::GUID);
    raw.extend([2, 1, 1, 1, 3, 0]);
    {
        let mut d = f.0.lock().unwrap();
        d.files.insert("/sys/usb/1-2/descriptors".into(), raw);
        d.files
            .insert("/sys/usb/1-2/bConfigurationValue".into(), b"1\n".to_vec());
    }
    f
}
fn sets(f: &Fake) -> Vec<Vec<u8>> {
    f.0.lock()
        .unwrap()
        .uvc_calls
        .iter()
        .filter(|(q, _)| *q == 1)
        .map(|(_, b)| b.clone())
        .collect()
}
#[test]
fn configured_both_lengths_mode_and_release_order() {
    for length in [64, 384] {
        let f = fixture();
        f.0.lock().unwrap().uvc_length = length;
        let mut d = Device::open(f.clone(), &candidate()).unwrap();
        d.start_facial(5).unwrap();
        assert_eq!(d.state, State::Streaming);
        assert!(d.controls_owned());
        assert_eq!(d.sensor_status.packing, Some(true));
        assert_eq!(d.sensor_status.registers_done, 11);
        let reply = d.sensor_status.start.as_ref().unwrap();
        assert_eq!(
            (reply.writes, reply.reads, reply.last_marker),
            (1, 12, 0x55)
        );
        let mut expected: Vec<_> = uvc::SETTINGS
            .iter()
            .map(|(a, v)| uvc::register_report(length as usize, *a, *v).unwrap())
            .collect();
        expected.push(uvc::mode_report(length as usize).unwrap());
        expected.push(uvc::stream_report(length as usize, true).unwrap());
        assert_eq!(sets(&f), expected);
        assert_eq!(
            f.0.lock()
                .unwrap()
                .uvc_calls
                .iter()
                .filter(|(q, _)| *q == 0x85)
                .count(),
            2
        );
        let before = f.0.lock().unwrap().events.clone();
        let format = before
            .iter()
            .position(|e| *e == format!("ioctl:{:x}", sys::S_FMT))
            .unwrap();
        let on = before
            .iter()
            .position(|e| *e == format!("ioctl:{:x}", sys::STREAMON))
            .unwrap();
        assert_eq!(
            before[..format].iter().filter(|s| *s == "uvc:1").count(),
            12
        );
        assert_eq!(
            before[format..on].iter().filter(|s| *s == "uvc:1").count(),
            0
        );
        d.close().unwrap();
        d.close().unwrap();
        drop(d);
        expected.push(uvc::stream_report(length as usize, false).unwrap());
        expected.push(uvc::register_report(length as usize, 0, 0).unwrap());
        expected.push(uvc::stream_report(length as usize, false).unwrap());
        assert_eq!(sets(&f), expected);
        let guard = f.0.lock().unwrap();
        let tail = &guard.events[before.len()..];
        let off = tail
            .iter()
            .position(|e| *e == format!("ioctl:{:x}", sys::STREAMOFF))
            .unwrap();
        let unmap = tail.iter().rposition(|e| e.starts_with("unmap:")).unwrap();
        let close = tail.iter().position(|e| e == "close").unwrap();
        assert_eq!(tail[..off].iter().filter(|s| *s == "uvc:1").count(), 1);
        assert_eq!(
            tail[unmap + 1..close]
                .iter()
                .filter(|s| *s == "uvc:1")
                .count(),
            2
        );
        assert_eq!(guard.events.iter().filter(|s| *s == "close").count(), 1);
    }
}
#[test]
fn enable_only_switch_precedes_streamon_and_disable_follows_streamoff() {
    let f = fixture();
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    d.start_facial(2).unwrap();
    assert_eq!(sets(&f), [uvc::stream_report(64, true).unwrap()]);
    assert!(d.sensor_status.start.is_none());
    assert_eq!(d.sensor_status.registers_done, 0);
    d.close().unwrap();
    let g = f.0.lock().unwrap();
    let e = &g.events;
    let switch = e.iter().position(|s| s == "uvc:1").unwrap();
    let on = e
        .iter()
        .position(|s| *s == format!("ioctl:{:x}", sys::STREAMON))
        .unwrap();
    let off = e
        .iter()
        .position(|s| *s == format!("ioctl:{:x}", sys::STREAMOFF))
        .unwrap();
    let disable = e.iter().rposition(|s| s == "uvc:1").unwrap();
    let unmap = e.iter().position(|s| s.starts_with("unmap:")).unwrap();
    assert!(switch < on && on < off && off < disable && disable < unmap);
    assert_eq!(g.uvc_calls.iter().filter(|(q, _)| *q == 0x81).count(), 0);
}
#[test]
fn plain_managed_capture_issues_no_controls_or_sensor_reads() {
    let f = Fake::default();
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    d.start_facial(0).unwrap();
    assert_eq!(d.start_facial(0).unwrap_err().kind, Kind::State);
    d.close().unwrap();
    assert!(f.0.lock().unwrap().uvc_calls.is_empty());
}
#[test]
fn negotiation_identity_and_descriptors_fail_before_set_or_format() {
    for case in 0..9 {
        let f = fixture();
        let mut d = Device::open(f.clone(), &candidate()).unwrap();
        {
            let mut g = f.0.lock().unwrap();
            match case {
                0 => g.uvc_length = 17,
                1 => g.uvc_length = 128,
                2 => g.uvc_info = 1,
                3 => {
                    g.files
                        .get_mut(Path::new("/sys/usb/1-2/descriptors"))
                        .unwrap()[22] ^= 1
                }
                4 => {
                    g.files
                        .get_mut(Path::new("/sys/usb/1-2/bConfigurationValue"))
                        .unwrap()[0] = b'2'
                }
                5 => {
                    g.files
                        .insert("/sys/usb/1-2/serial".into(), b"other".to_vec());
                }
                6 => {
                    g.interface = "/sys/other".into();
                }
                7 => {
                    let raw = g
                        .files
                        .get_mut(Path::new("/sys/usb/1-2/descriptors"))
                        .unwrap();
                    let unit = raw[18..].to_vec();
                    raw.extend(unit);
                    raw[2] = 70;
                }
                _ => {
                    g.uvc_errors.insert(1, libc::ENODEV);
                }
            }
        }
        assert!(d.start_facial(1).is_err());
        assert_eq!(d.state, State::Closed);
        assert!(sets(&f).is_empty());
        assert!(!f
            .0
            .lock()
            .unwrap()
            .events
            .contains(&format!("ioctl:{:x}", sys::S_FMT)));
    }
}
#[test]
fn register_missing_marker_is_not_accepted_but_cleanup_is_attempted() {
    let f = fixture();
    f.0.lock().unwrap().uvc_marker = 0x55;
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    assert_eq!(d.start_facial(1).unwrap_err().kind, Kind::Sensor);
    assert_eq!(d.sensor_status.registers_done, 0);
    assert_eq!(d.sensor_status.error_operation, 2);
    assert_eq!(d.sensor_status.cleanup_error.unwrap().kind, Kind::Sensor);
    assert_eq!(sets(&f).len(), 3);
    assert_eq!(d.state, State::Closed);
    assert!(!f
        .0
        .lock()
        .unwrap()
        .events
        .contains(&format!("ioctl:{:x}", sys::S_FMT)));
}
#[test]
fn errno_is_immediate_and_primary_error_survives_failed_cleanup() {
    let f = fixture();
    {
        let mut g = f.0.lock().unwrap();
        g.uvc_errors.insert(3, libc::EPIPE);
        g.uvc_errors.insert(4, libc::EIO);
    }
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    let e = d.start_facial(1).unwrap_err();
    assert_eq!((e.kind, e.errno), (Kind::UvcIo, libc::EPIPE));
    assert_eq!(d.sensor_status.cleanup_error.unwrap().errno, libc::EIO);
    assert_eq!(d.sensor_status.error_operation, 2);
    assert_eq!(d.sensor_status.error_argument, 0);
    // Exactly one initial register SET; the next SET is release, then disable.
    let s = sets(&f);
    assert_eq!(s.len(), 3);
    assert_eq!(s[0][16], 0x40);
    assert_eq!(s[1][16], 0);
    assert_eq!(s[2][1], 0x14);
    d.close().unwrap();
    assert_eq!(sets(&f).len(), 3);
}
#[test]
fn packing_failure_is_fatal_and_never_reinterpreted_as_capture_retry() {
    for case in 0..3 {
        let f = fixture();
        {
            let mut g = f.0.lock().unwrap();
            match case {
                0 => g.uvc_marker = 0x55,
                1 => {
                    g.uvc_errors.insert(3, libc::ETIMEDOUT);
                }
                _ => {
                    g.files.remove(Path::new("/sys/usb/1-2/descriptors"));
                }
            }
        }
        let mut d = Device::open(f.clone(), &candidate()).unwrap();
        assert_eq!(d.start_facial(4).unwrap_err().kind, Kind::Packing);
        assert_eq!(d.state, State::Closed);
        assert!(!f
            .0
            .lock()
            .unwrap()
            .events
            .contains(&format!("ioctl:{:x}", sys::S_FMT)));
        assert_eq!(sets(&f).len(), usize::from(case != 2));
    }
}
#[test]
fn failed_streamoff_releases_sensor_before_fd_and_unmaps_after_fd() {
    let f = fixture();
    let mut d = Device::open(f.clone(), &candidate()).unwrap();
    d.start_facial(1).unwrap();
    f.0.lock().unwrap().errors.insert(sys::STREAMOFF, libc::EIO);
    assert_eq!(d.close().unwrap_err().errno, libc::EIO);
    d.close().unwrap();
    let g = f.0.lock().unwrap();
    let e = &g.events;
    let last_control = e.iter().rposition(|s| s.starts_with("uvc:")).unwrap();
    let close = e.iter().position(|s| s == "close").unwrap();
    let unmap = e.iter().position(|s| s.starts_with("unmap:")).unwrap();
    assert!(last_control < close && close < unmap);
    assert_eq!(sets_after_count(&g), 15);
}
fn sets_after_count(d: &Data) -> usize {
    d.uvc_calls.iter().filter(|(q, _)| *q == 1).count()
}
#[test]
fn all_partial_capture_failures_retire_configured_sensor_once() {
    for command in [
        sys::S_FMT,
        sys::REQBUFS,
        sys::QUERYBUF,
        sys::QBUF,
        sys::STREAMON,
    ] {
        let f = fixture();
        f.0.lock().unwrap().errors.insert(command, libc::ENOSPC);
        let mut d = Device::open(f.clone(), &candidate()).unwrap();
        assert_eq!(d.start_facial(1).unwrap_err().errno, libc::ENOSPC);
        assert_eq!(
            d.sensor_status.error_operation,
            if command == sys::STREAMON { 8 } else { 7 }
        );
        assert_eq!(d.state, State::Closed);
        let s = sets(&f);
        assert_eq!(s.len(), 13);
        assert_eq!(s[11], uvc::register_report(64, 0, 0).unwrap());
        assert_eq!(s[12], uvc::stream_report(64, false).unwrap());
        d.close().unwrap();
        assert_eq!(sets(&f).len(), 13);
    }
}
#[test]
fn invalid_ioctl_shapes_are_rejected_without_syscalls() {
    let mut k = sys::System;
    for (unit, q, n) in [
        (0, 1, 64),
        (6, 0, 64),
        (6, 0x85, 1),
        (6, 0x86, 2),
        (6, 0x81, 17),
        (6, 1, 65536),
    ] {
        assert_eq!(
            k.uvc(-1, unit, q, &mut vec![0; n])
                .unwrap_err()
                .raw_os_error(),
            Some(libc::EINVAL)
        );
    }
}

#[test]
fn failed_enable_still_attempts_its_matching_disable_and_all_cleanup() {
    for flags in [1, 2] {
        let f = fixture();
        // Configure has eleven SET/GET pairs after its two negotiation queries.
        f.0.lock()
            .unwrap()
            .uvc_errors
            .insert(if flags == 1 { 25 } else { 3 }, libc::EPIPE);
        let mut d = Device::open(f.clone(), &candidate()).unwrap();
        assert_eq!(d.start_facial(flags).unwrap_err().errno, libc::EPIPE);
        assert_eq!(d.sensor_status.error_operation, 4);
        assert_eq!(d.state, State::Closed);
        assert_eq!(d.stats.sequence, 0);
        let s = sets(&f);
        assert_eq!(s.len(), if flags == 1 { 15 } else { 2 });
        assert_eq!(
            s[if flags == 1 { 11 } else { 0 }],
            uvc::stream_report(64, true).unwrap()
        );
        assert_eq!(
            s[if flags == 1 { 12 } else { 1 }],
            uvc::stream_report(64, false).unwrap()
        );
        let e = &f.0.lock().unwrap().events;
        assert_eq!(
            e.iter()
                .filter(|s| **s == format!("ioctl:{:x}", sys::STREAMOFF))
                .count(),
            1
        );
        assert_eq!(e.iter().filter(|s| s.as_str() == "close").count(), 1);
    }
}
