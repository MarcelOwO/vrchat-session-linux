mod stereo;
use super::*;

enum Reply {
    Accepted,
    Rejected,
    Malformed,
    Missing,
    Late,
}

#[test]
fn stop_after_subscribe_waits_for_its_exact_reply_and_never_publishes() {
    for duration in [false, true] {
        for reply in [
            Reply::Accepted,
            Reply::Rejected,
            Reply::Malformed,
            Reply::Missing,
            Reply::Late,
        ] {
            let dir = Directory::new();
            let (mut config, mut kernel) = setup(&dir.0, Fault::None);
            handshake(&mut kernel);
            let mut frame = kernel.usb.fragments.pop_back().unwrap();
            match reply {
                Reply::Accepted => {
                    frame.extend(wrap(&gaze(51)[8..], 1, false).unwrap());
                    kernel.usb.fragments.push_back(frame);
                    queue_request(&mut kernel.usb, 8, 1230, &0x505u32.to_le_bytes(), vec![]);
                    kernel.usb.channel_controls.push_back((0x42, 0));
                }
                Reply::Rejected | Reply::Malformed => {
                    if matches!(reply, Reply::Rejected) {
                        kernel.usb.channel_controls.push_back((0x42, 0));
                    }
                    let response = Message {
                        words: [
                            0x52,
                            7,
                            0,
                            1220,
                            u32::from(matches!(reply, Reply::Rejected)),
                        ],
                        payload: if matches!(reply, Reply::Malformed) {
                            vec![1]
                        } else {
                            vec![]
                        },
                    }
                    .encode()
                    .unwrap();
                    kernel
                        .usb
                        .fragments
                        .push_back(wrap(&response, 1, false).unwrap());
                }
                Reply::Late => {
                    kernel.usb.fragments.push_back(frame);
                }
                Reply::Missing => {}
            }
            let audit = kernel.audit.clone();
            let clock = Arc::clone(kernel.usb.clock_ns.as_ref().unwrap());
            let base = clock.load(Ordering::Relaxed);
            if duration {
                config.duration = Some(Duration::from_millis(5));
            }
            config.acquisition.startup.request_timeout = 0.125;
            config.acquisition.startup.deadline_ns = base + 5_000_000_000;
            let mut clock_fn = || {
                let mut now = clock.load(Ordering::Relaxed);
                if audit.lock().unwrap().bulk_requests.contains(&(7, 1220)) {
                    if matches!(reply, Reply::Late) {
                        // The hard startup deadline permits this reply. The
                        // original per-request deadline independently excludes it.
                        now = base + 125_000_000;
                    } else {
                        now += 6_000_000;
                    }
                }
                clock.store(now, Ordering::Relaxed);
                Ok(now)
            };
            let report = run_generation(config, kernel, &mut clock_fn, &mut || {
                !duration && audit.lock().unwrap().bulk_requests.contains(&(7, 1220))
            });
            let expected = if duration { "duration" } else { "stopped" };
            match reply {
                Reply::Accepted => {
                    assert_eq!(report.outcome, expected, "{report:?}");
                    assert!(report.shutdown_acknowledged);
                    assert!(!report.subscription_unconfirmed);
                }
                Reply::Rejected => {
                    assert_eq!(report.outcome, expected, "{report:?}");
                    assert!(!report.shutdown_acknowledged && !report.subscription_unconfirmed);
                }
                Reply::Malformed | Reply::Missing | Reply::Late => {
                    assert_eq!(report.outcome, "error", "{report:?}");
                    assert!(report
                        .error
                        .as_deref()
                        .unwrap()
                        .contains("subscription was not confirmed"));
                    assert!(report.subscription_unconfirmed);
                    assert!(!report.shutdown_acknowledged);
                }
            }
            assert_eq!(report.frames_published, 0);
            assert!(!dir.0.join("frames/eye.frame").exists());
            let history = audit.lock().unwrap();
            assert_eq!(
                history
                    .bulk_requests
                    .iter()
                    .filter(|(_, op)| *op == 1220)
                    .count(),
                1
            );
            let unsubs = usize::from(matches!(reply, Reply::Accepted));
            let closes = usize::from(matches!(reply, Reply::Accepted | Reply::Rejected));
            assert_eq!(
                history
                    .bulk_requests
                    .iter()
                    .filter(|(_, op)| *op == 1230)
                    .count(),
                unsubs
            );
            assert_eq!(
                history
                    .controls
                    .iter()
                    .filter(|&&c| c == (0x41, 0x42))
                    .count(),
                closes
            );
            assert_eq!(
                history
                    .controls
                    .iter()
                    .filter(|&&c| c == (0xc1, 0x46))
                    .count(),
                1
            );
            assert_eq!(history.closes, 1);
        }
    }
}

#[test]
fn draining_a_subscribe_is_bounded_by_both_the_original_handshake_and_cleanup_deadlines() {
    for hard_ns in [200_000_000, 60_000_000_000] {
        let dir = Directory::new();
        let (mut config, mut kernel) = setup(&dir.0, Fault::None);
        handshake(&mut kernel);
        // No acknowledgment is returned; without either guard the broker would
        // wait 30 seconds. Keep time deterministic and independent of wall time.
        kernel.usb.fragments.pop_back();
        let audit = kernel.audit.clone();
        let clock = kernel.usb.clock_ns.as_ref().unwrap().clone();
        let start = clock.load(Ordering::Relaxed);
        config.acquisition.startup.deadline_ns = start + hard_ns;
        config.acquisition.startup.request_timeout = 30.;
        let report = run_generation(
            config,
            kernel,
            &mut || {
                if audit.lock().unwrap().bulk_requests.contains(&(7, 1220)) {
                    clock.fetch_add(10_000_000, Ordering::Relaxed);
                }
                Ok(clock.load(Ordering::Relaxed))
            },
            &mut || audit.lock().unwrap().bulk_requests.contains(&(7, 1220)),
        );
        assert!(report.subscription_unconfirmed && !report.shutdown_acknowledged);
        assert_eq!(report.outcome, "error");
        assert!(report.error.as_deref().unwrap().contains("deadline"));
        let elapsed = clock.load(Ordering::Relaxed) - start;
        let cutoff = hard_ns.min(3_010_000_000);
        assert!(
            (cutoff..=cutoff + 10_000_000).contains(&elapsed),
            "elapsed {elapsed} cutoff {cutoff}"
        );
        assert_eq!(audit.lock().unwrap().bulk_requests.last(), Some(&(7, 1220)));
    }
}
