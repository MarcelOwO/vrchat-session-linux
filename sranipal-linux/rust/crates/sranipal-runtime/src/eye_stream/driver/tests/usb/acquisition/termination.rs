use super::*;
use crate::eye_startup::CalibrationPolicy;
use sranipal_core::calibration::{profile::Archive, profile_file};

#[test]
fn stop_between_acquisition_phases_never_sends_service_requests() {
    for marker in [(0xc1, 0x30), (0xc1, 0x46), (0x41, 0x41)] {
        let tmp = Directory::new();
        let (config, mut kernel) = setup(&tmp.0, Fault::None);
        let opened = marker == (0x41, 0x41);
        if opened {
            kernel.usb.channel_controls.extend([(0x41, 0), (0x42, 0)]);
        }
        let mut clock = checked_clock(&kernel.usb);
        let audit = kernel.audit.clone();
        let report = run_generation(config, kernel, &mut clock, &mut || {
            audit.lock().unwrap().controls.contains(&marker)
        });
        assert_eq!(
            (report.outcome, report.stage),
            ("stopped", "acquisition"),
            "{report:?}"
        );
        assert_eq!(report.topology.as_deref(), Some("2-3.4"));
        assert!(report.error.is_none() && report.frames_published == 0);
        let log = audit.lock().unwrap();
        assert_eq!(log.closes, 1);
        assert_eq!(log.operations.last(), Some(&abi::RELEASE));
        assert!(log.bulk_requests.is_empty());
        assert_eq!(
            log.controls.last(),
            Some(&(if opened { (0x41, 0x42) } else { marker }))
        );
    }
}

#[test]
fn expired_acquisition_still_confirms_the_close_of_an_open_channel() {
    for fault in [Fault::None, Fault::CloseTimeout, Fault::OpenTimeout] {
        let tmp = Directory::new();
        let (mut config, mut kernel) = setup(&tmp.0, fault);
        config.duration = Some(Duration::from_secs(1));
        kernel.usb.channel_controls.push_back((0x41, 0));
        if fault != Fault::OpenTimeout {
            kernel.usb.channel_controls.push_back((0x42, 0));
        }
        let audit = kernel.audit.clone();
        let clock = Arc::clone(kernel.usb.clock_ns.as_ref().unwrap());
        let base = clock.load(Ordering::Relaxed);
        let report = run_generation(
            config,
            kernel,
            &mut || {
                let opened = audit.lock().unwrap().controls.contains(&(0x41, 0x41));
                let now = if opened { base + 1_000_000_000 } else { base };
                clock.store(now, Ordering::Relaxed);
                Ok(now)
            },
            &mut || false,
        );
        if fault != Fault::None {
            assert_eq!(report.outcome, "error", "{report:?}");
            assert!(report
                .error
                .unwrap()
                .contains(if fault == Fault::CloseTimeout {
                    "Close"
                } else {
                    "Channel"
                }));
        } else {
            assert_eq!(report.outcome, "duration", "{report:?}");
            assert!(report.error.is_none());
        }
        let log = audit.lock().unwrap();
        let expected = if fault == Fault::OpenTimeout {
            (0x41, 0x41)
        } else {
            (0x41, 0x42)
        };
        assert_eq!(log.controls.last(), Some(&expected));
        assert_eq!(log.closes, 1);
        assert!(log.bulk_requests.is_empty());
    }
}

#[test]
fn info_timeout_only_counts_as_duration_when_the_run_bound_has_elapsed() {
    for expired in [false, true] {
        let tmp = Directory::new();
        let (mut config, kernel) = setup(&tmp.0, Fault::InfoTimeout);
        config.duration = Some(Duration::from_secs(1));
        let time = Arc::clone(kernel.usb.clock_ns.as_ref().unwrap());
        let base = time.load(Ordering::Relaxed);
        let audit = kernel.audit.clone();
        let report = run_generation(
            config,
            kernel,
            &mut || {
                let finished = audit.lock().unwrap().controls.contains(&(0xc1, 0x30));
                let now = if expired && finished {
                    base + 1_000_000_000
                } else {
                    base
                };
                time.store(now, Ordering::Relaxed);
                Ok(now)
            },
            &mut || false,
        );
        assert_eq!(
            report.outcome,
            if expired { "duration" } else { "error" },
            "{report:?}"
        );
        assert_eq!(report.error.is_some(), !expired);
        assert_eq!(report.topology.as_deref(), Some("2-3.4"));
        assert_eq!(audit.lock().unwrap().closes, 1);
    }
}

#[test]
fn interrupted_profile_apply_is_unconfirmed_and_never_replayed() {
    for duration in [false, true] {
        let tmp = Directory::new();
        let (mut config, mut kernel) = setup(&tmp.0, Fault::None);
        let profile = Archive::new("unit".into(), vec![0x79; 512], Some(2)).unwrap();
        let path = profile_file::local_archive_path(&tmp.0, "unit");
        profile_file::save_archive(&path, &profile.encode(), false).unwrap();
        config.acquisition.calibration = CalibrationPolicy::SavedProfile(tmp.0.clone());
        config.duration = duration.then(|| Duration::from_secs(1));
        handshake(&mut kernel);
        kernel.usb.writes.pop_back(); // Replace the subscribe with the profile restore.
        kernel.usb.fragments.pop_back();
        let note = Message {
            words: [0x4e, 0, 0, 3220, 0],
            payload: scalar(11),
        }
        .encode()
        .unwrap();
        let mut chunk = wrap(&note, 1, false).unwrap();
        chunk.extend(kernel.usb.fragments.pop_back().unwrap());
        kernel.usb.fragments.push_back(chunk);
        queue_request(&mut kernel.usb, 7, 1110, profile.blob(), Vec::new());
        let audit = kernel.audit.clone();
        let writes = || {
            audit
                .lock()
                .unwrap()
                .operations
                .iter()
                .filter(|&&op| op == abi::BULK)
                .count()
        };
        let time = Arc::clone(kernel.usb.clock_ns.as_ref().unwrap());
        let base = time.load(Ordering::Relaxed);
        let report = run_generation(
            config,
            kernel,
            &mut || {
                let now = if duration && writes() == 7 {
                    base + 1_000_000_000
                } else {
                    base
                };
                time.store(now, Ordering::Relaxed);
                Ok(now)
            },
            &mut || !duration && writes() == 7,
        );
        assert_eq!(
            (report.outcome, report.stage),
            ("error", "startup"),
            "{report:?}"
        );
        assert!(
            report.calibration_write_unconfirmed && report.error.unwrap().contains("unconfirmed")
        );
        assert_eq!(report.calibration_outcome, Some("apply_pending"));
        assert_eq!(writes(), 7);
        assert_eq!(report.frames_published, 0);
        assert!(!report.shutdown_acknowledged);
        assert_eq!(audit.lock().unwrap().closes, 1);
    }
}

#[test]
fn disconnect_after_publishing_retires_frame_files_without_reopening_the_unit() {
    let tmp = Directory::new();
    let (config, mut kernel) = setup(&tmp.0, Fault::UnplugAfterInput);
    handshake(&mut kernel);
    let mut q16 = scalar(120 << 16);
    q16[0] = 3;
    let note = Message {
        words: [0x4e, 0, 0, 1640, 0],
        payload: q16,
    }
    .encode()
    .unwrap();
    let final_reply = kernel.usb.fragments.back_mut().unwrap();
    final_reply.extend(wrap(&note, 1, false).unwrap());
    final_reply.extend(wrap(&gaze(19)[8..], 1, false).unwrap());
    let audit = kernel.audit.clone();
    let mut clock = checked_clock(&kernel.usb);
    let path = config.frame_dir.join("eye.frame");
    let mut saw_frame = false;
    let report = run_generation(config, kernel, &mut clock, &mut || {
        saw_frame |= path.exists();
        false
    });
    assert!(saw_frame && !path.exists());
    assert_eq!(report.outcome, "disconnected");
    assert_eq!(report.stage, "streaming");
    assert_eq!(report.notified_output_frequency, Some(120.));
    assert_eq!(report.frames_published, 1);
    assert!(report.error.is_some() && !report.shutdown_acknowledged);
    let log = audit.lock().unwrap();
    assert_eq!((log.opens.len(), log.closes), (1, 1));
    assert_eq!(log.operations.last(), Some(&abi::RELEASE));
}

#[test]
fn cancellation_closes_an_open_channel_with_only_read_requests_pending() {
    for (id, opcode) in [(1, 1000), (5, 1490)] {
        for (expires_in_poll, close_fails) in [(false, false), (true, false), (true, true)] {
            let tmp = Directory::new();
            let fault = if close_fails {
                Fault::CloseTimeout
            } else {
                Fault::None
            };
            let (mut config, mut kernel) = setup(&tmp.0, fault);
            handshake(&mut kernel);
            kernel.usb.writes.truncate(id as usize);
            kernel.usb.fragments.truncate(id as usize - 1);
            kernel.usb.channel_controls.push_back((0x42, 0));
            let audit = kernel.audit.clone();
            let time = kernel.usb.clock_ns.as_ref().unwrap().clone();
            let start = time.load(Ordering::Relaxed);
            if expires_in_poll {
                config.duration = Some(Duration::from_millis(100));
            }
            let mut reads_after_request = 0;
            let report = run_generation(
                config,
                kernel,
                &mut || {
                    if audit.lock().unwrap().bulk_requests.last() == Some(&(id, opcode)) {
                        reads_after_request += 1;
                        // Top of the generation loop is still inside the trial.
                        // The startup owner then hits the run cutoff in its poll.
                        if expires_in_poll && reads_after_request >= 2 {
                            time.store(start + 100_000_000, Ordering::Relaxed);
                        }
                    }
                    Ok(time.load(Ordering::Relaxed))
                },
                &mut || {
                    !expires_in_poll
                        && audit.lock().unwrap().bulk_requests.last() == Some(&(id, opcode))
                },
            );
            assert_eq!(report.frames_published, 0);
            assert!(!report.subscription_unconfirmed && !report.shutdown_acknowledged);
            if close_fails {
                assert_eq!(report.outcome, "error", "{report:?}");
                assert_eq!(report.stage, "close_startup_channel");
                assert!(report.error.as_deref().unwrap().contains("errno 110"));
            } else {
                assert_eq!(
                    report.outcome,
                    if expires_in_poll {
                        "duration"
                    } else {
                        "stopped"
                    },
                    "{report:?}"
                );
                assert_eq!(report.stage, "closed");
                assert!(report.error.is_none());
            }
            let hist = audit.lock().unwrap();
            assert_eq!(hist.bulk_requests.len(), id as usize);
            assert_eq!(hist.controls.last(), Some(&(0x41, 0x42)));
            assert_eq!(
                hist.controls.iter().filter(|&&c| c == (0x41, 0x42)).count(),
                1
            );
            assert_eq!(hist.closes, 1);
            let end = hist
                .operations
                .iter()
                .rposition(|&i| i == abi::CONTROL)
                .unwrap();
            let expected = if close_fails {
                vec![abi::RELEASE]
            } else {
                [
                    vec![abi::DISCARD; 4],
                    vec![abi::REAP; 4],
                    vec![abi::RELEASE],
                ]
                .concat()
            };
            assert_eq!(hist.operations[end + 1..], expected);
        }
    }
}
