use super::*;
use sranipal_core::gaze::GazeBank;
use sranipal_core::wire::{wrap, Message};
use std::{
    fs,
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

struct Directory(PathBuf);
impl Directory {
    fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        Self(std::env::temp_dir().join(format!(
            "sr-eye-stream-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        )))
    }
}
impl Drop for Directory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn config() -> StreamConfig {
    StreamConfig {
        mode: Mode::Platform(2),
        association: Association::WearableOnly,
        allow_partial: true,
        arrival_limit: None,
        max_clock_age: Some(0.000010),
        bypass: EyeBypass::default(),
    }
}

fn packet(kind: u32, opcode: u32, status: u32) -> Packet {
    Packet {
        direction: 4,
        message: Message {
            words: [kind, 0, 0, opcode, status],
            payload: vec![],
        },
    }
}

fn typed(tag: u8, value: &[u8]) -> Vec<u8> {
    let mut bytes = vec![tag];
    bytes.extend((value.len() as u32).to_be_bytes());
    bytes.extend(value);
    bytes
}

fn word(tag: u8, value: u32) -> Vec<u8> {
    typed(tag, &value.to_be_bytes())
}

fn event(opcode: u32, fields: &[(u32, Vec<u8>)]) -> Packet {
    let mut p = packet(0x53, opcode, 0);
    let data = &mut p.message.payload;
    data.extend(word(5, (fields.len() as u32) << 16 | 0xbb8));
    for (id, value) in fields {
        data.extend(word(5, 0x20bb9));
        data.extend(word(2, *id));
        data.extend(value);
    }
    p
}

pub(super) fn wearable(sequence: u32) -> Packet {
    varying_gaze(sequence, 65536)
}

pub(super) fn convergence_sample(
    sequence: u32,
    flag: Option<u32>,
    value_q16: Option<i32>,
) -> Packet {
    let source_time = 0x1_0000_0000u64 + u64::from(sequence);
    let mut fields = vec![
        (1, typed(6, &source_time.to_be_bytes())),
        (15, word(2, sequence)),
    ];
    if let Some(flag) = flag {
        fields.push((28, word(2, flag)));
    }
    if let Some(q16) = value_q16 {
        fields.push((29, word(3, q16 as u32)));
    }
    event(0x505, &fields)
}

pub(super) fn varying_gaze(sequence: u32, fixed: i32) -> Packet {
    event(0x505, &gaze_fields(sequence, fixed))
}

pub(super) fn centered_fitting_gaze(sequence: u32) -> Packet {
    let mut fields = gaze_fields(sequence, 0);
    // Sensor positions are Q22.42 pairs in fields 16 and 17.
    let half = typed(4, &(1u64 << 41).to_be_bytes());
    let pupil = [word(5, 0x21f40), half.clone(), half].concat();
    fields.extend([(16, pupil.clone()), (17, pupil)]);
    event(0x505, &fields)
}

fn gaze_fields(sequence: u32, fixed: i32) -> Vec<(u32, Vec<u8>)> {
    let vector = [
        word(5, 0x31f42),
        word(3, fixed as u32),
        word(3, 0),
        word(3, 0),
    ]
    .concat();
    vec![
        (1, typed(6, &1000u64.to_be_bytes())),
        (15, word(2, sequence)),
        (2, vector.clone()),
        (3, word(2, 1)),
        (8, vector),
        (9, word(2, 1)),
    ]
}

pub(super) fn binocular_gaze(sequence: u32, x: i32) -> Packet {
    let mut fields = vec![
        (1, typed(6, &1000u64.to_be_bytes())),
        (15, word(2, sequence)),
    ];
    fields.extend(binocular_directions(x));
    event(0x505, &fields)
}

pub(super) fn binocular_gaze_with_origins(sequence: u32, x: i32) -> Packet {
    let mut fields = gaze_fields(sequence, 0);
    fields.extend(binocular_directions(x));
    event(0x505, &fields)
}

fn binocular_directions(x: i32) -> [(u32, Vec<u8>); 4] {
    let direction = [
        word(5, 0x31f42),
        word(3, x as u32),
        word(3, 0),
        word(3, 65_536),
    ]
    .concat();
    [
        (4, direction.clone()),
        (5, word(2, 1)),
        (10, direction),
        (11, word(2, 1)),
    ]
}

pub(super) fn image(eye: u32, sequence: u32, level: u32) -> Packet {
    let mut region = [
        word(5, 0x20100),
        word(2, 0),
        word(5, 0x932c8),
        word(2, eye),
        word(3, 0),
        word(3, 0),
    ]
    .concat();
    for value in [0, 0, 200, 200, 200, 0] {
        region.extend(word(2, value));
    }
    let mut pixels = 40_000u32.to_be_bytes().to_vec();
    for y in 0..200 {
        for x in 0..200 {
            pixels.push((level + (x / 2 + 3 * y / 2 + eye) % 5 - 2) as u8);
        }
    }
    event(
        0x50b,
        &[
            (1, typed(6, &1000u64.to_be_bytes())),
            (2, word(2, 8)),
            (4, word(2, sequence)),
            (8, region),
            (15, typed(0x15, &pixels)),
        ],
    )
}

fn usb(p: &Packet) -> Vec<u8> {
    wrap(&p.message.encode().unwrap(), p.direction, false).unwrap()
}

const SAMPLE: Sample = Sample {
    before: 1000,
    after: 1008,
    device: 4,
};

#[test]
fn reported_rate_changes_only_on_matching_notifications_and_resets_on_reconnect() {
    let dir = Directory::new();
    let cfg = config();
    let mut stream = EyeStream::open(cfg, &dir.0, None).unwrap();
    let mut legacy = packet(0x4e, 1640, 0);
    legacy.message.payload = word(3, (-0x8000i32) as u32);
    let mut advanced = packet(0x4e, 1680, 0);
    advanced.message.payload = [word(5, 0x22af8), word(2, 7), word(2, u32::MAX)].concat();
    let mut other_channel = advanced.clone();
    other_channel.direction = 2;
    let mut stream_kind = advanced.clone();
    stream_kind.message.words[0] = 0x53;
    let unrelated = [packet(0x52, 1660, 0), other_channel, stream_kind];
    let turn = stream
        .feed_packets_with_clock(unrelated.clone(), || Ok(1))
        .unwrap();
    assert_eq!(turn.controls, unrelated);
    assert_eq!(stream.reported_frequency(), ReportedFrequency::default());

    let bad_status = packet(0x4e, 1680, 3);
    let bad_body = packet(0x4e, 1640, 0);
    let controls = [legacy, bad_status, bad_body];
    let mut dispatched = Vec::new();
    stream
        .feed_packets_with_dispatch(
            controls.clone(),
            || Ok(1),
            |p| {
                dispatched.push(p.clone());
                Ok(Dispatch::Continue)
            },
        )
        .unwrap();
    assert_eq!(dispatched, controls);
    assert_eq!(
        stream.reported_frequency(),
        ReportedFrequency {
            hz: Some(-0.5),
            rejected: 2
        }
    );

    let mut trailing = advanced.clone();
    trailing.message.payload.push(0);
    stream
        .feed_packets_with_clock([advanced, trailing], || Ok(1))
        .unwrap();
    assert_eq!(
        stream.reported_frequency(),
        ReportedFrequency {
            hz: Some(u32::MAX as f32),
            rejected: 3
        }
    );
    stream.close().unwrap();
    assert_eq!(
        stream.reported_frequency(),
        ReportedFrequency {
            hz: None,
            rejected: 3
        }
    );
    stream
        .reconnect(
            cfg,
            &dir.0,
            &[0x505],
            Framer::new(cfg.mode).unwrap(),
            Estimator::default(),
        )
        .unwrap();
    assert_eq!(stream.reported_frequency(), ReportedFrequency::default());
}

#[test]
fn handshake_handoff_keeps_partial_usb_packet_clock_and_control_responses() {
    let cfg = config();
    let dir = Directory::new();
    let first = wearable(41);
    let second = wearable(42);
    let mut framer = Framer::new(cfg.mode).unwrap();
    let next = usb(&second);
    let ready = framer
        .feed(&[usb(&first), next[..19].to_vec()].concat())
        .unwrap();
    assert_eq!(ready, [first]);
    let mut clock = Estimator::default();
    clock.update(SAMPLE).unwrap();
    let mut stream =
        EyeStream::from_established(cfg, &dir.0, None, &[0x505], framer, clock).unwrap();
    assert_eq!(stream.offset_us(), Some(1000));
    assert_eq!(
        stream
            .feed_packets_with_clock(ready, || Ok(1_010_000))
            .unwrap()
            .sequences,
        [41]
    );
    let reply = packet(0x52, 1290, 7);
    let unsubscribed = packet(0x53, 0x50b, 1);
    let notification = packet(0x4e, 3020, 0);
    let bytes = [
        next[19..].to_vec(),
        usb(&reply),
        usb(&unsubscribed),
        usb(&notification),
    ]
    .concat();
    let batch = stream.feed(&bytes, 1_011_000).unwrap();
    assert_eq!(batch.sequences, [42]);
    assert_eq!(batch.controls, [reply, unsubscribed, notification]);
    assert_eq!(stream.stats().streaming_image_events, 0);
    let mut other_channel = wearable(111);
    other_channel.direction = 1;
    let unrelated = stream
        .feed_packets_with_clock([other_channel.clone()], || {
            panic!("a different USB channel must never advance tracking")
        })
        .unwrap();
    assert!(unrelated.sequences.is_empty());
    assert_eq!(unrelated.controls, [other_channel]);
    let file = fs::read(dir.0.join("eye.frame")).unwrap();
    assert_eq!(&file[16..24], &1_011_000u64.to_le_bytes());
    assert_eq!(&file[28..32], &42i32.to_le_bytes());
    assert_eq!(&file[32..36], &2i32.to_le_bytes());
    stream.finish().unwrap();
    assert!(!dir.0.join("eye.frame").exists());
    assert!(matches!(stream.feed(&[], 0), Err(Error::Closed)));
}

#[test]
fn wearable_convergence_tracks_validity_and_field_presence_separately_from_sdk_data() {
    let dir = Directory::new();
    let mut stream = EyeStream::open(config(), &dir.0, None).unwrap();
    let feed = |stream: &mut EyeStream, p, now| {
        stream
            .feed_packets_with_clock([p], || Ok(now))
            .unwrap()
            .sequences
    };
    let now = 1_010_000;
    let input = |n, flag| convergence_sample(n, Some(flag), Some(819200));
    let observation = |n: u32, valid| {
        Some(WearableConvergence {
            valid,
            value: 12.5,
            source_timestamp: 0x1_0000_0000 + u64::from(n),
        })
    };
    assert!(feed(&mut stream, input(10, 1), now).is_empty());
    assert_eq!(stream.wearable_convergence(), None);
    assert!(stream.update_clock(SAMPLE).unwrap());
    assert_eq!(feed(&mut stream, input(11, 1), now), [11]);
    assert_eq!(stream.wearable_convergence(), observation(11, true));
    let frame = fs::read(dir.0.join("eye.frame")).unwrap();
    // Header 24, SDK verbose 16, combined-eye convergence flag/value 144/148.
    assert_eq!(&frame[184..192], &[0; 8]);
    assert_eq!(feed(&mut stream, input(12, 0), now), [12]);
    assert_eq!(stream.wearable_convergence(), observation(12, false));
    assert!(feed(&mut stream, input(13, 1), 1_019_000).is_empty());
    let now = 1_020_000;
    assert!(stream
        .update_clock(Sample {
            before: 1020,
            after: 1020,
            device: 20
        })
        .unwrap());
    assert!(feed(&mut stream, packet(0x53, 0x505, 0), now).is_empty());
    assert_eq!(stream.wearable_convergence(), observation(12, false));
    for (flag, value) in [(None, Some(819200)), (Some(1), None), (None, None)] {
        assert_eq!(feed(&mut stream, input(14, 1), now), [14]);
        assert_eq!(
            feed(&mut stream, convergence_sample(15, flag, value), now),
            [15]
        );
        assert_eq!(stream.wearable_convergence(), None);
    }
    assert_eq!(feed(&mut stream, input(16, 99), now), [16]);
    assert_eq!(stream.wearable_convergence(), observation(16, true));
    stream.close().unwrap();
    assert_eq!(stream.wearable_convergence(), None);
}

#[test]
fn checks_age_per_wearable_and_stamps_publication_after_processing() {
    let dir = Directory::new();
    let mut stream = EyeStream::open(config(), &dir.0, None).unwrap();
    assert!(stream
        .feed(&usb(&wearable(1)), 1_000_000)
        .unwrap()
        .sequences
        .is_empty());
    assert_eq!(stream.stats().unsynchronized_measurements, 1);
    assert!(stream.update_clock(SAMPLE).unwrap());
    let mut times = [1_018_000, 1_018_250, 1_018_555, 1_019_000].into_iter();
    let bytes = [usb(&wearable(2)), usb(&wearable(3))].concat();
    let batch = stream
        .feed_with_clock(&bytes, || Ok(times.next().unwrap()))
        .unwrap();
    assert_eq!(batch.sequences, [2]);
    assert_eq!(times.next(), None);
    assert_eq!(stream.stats().streaming_wearable_events, 3);
    assert_eq!(stream.stats().clock_age_dropped_measurements, 1);
    let before = fs::read(dir.0.join("eye.frame")).unwrap();
    assert_eq!(&before[16..24], &1_018_555u64.to_le_bytes());
    assert!(stream
        .update_clock(Sample {
            before: 1020,
            after: 1020,
            device: 20
        })
        .unwrap());
    assert_eq!(
        stream
            .feed(&usb(&wearable(4)), 1_020_000)
            .unwrap()
            .sequences,
        [4]
    );
    assert_eq!(stream.stats().frames_published, 2);
    assert!(stream
        .feed(&usb(&wearable(5))[..10], 1_020_000)
        .unwrap()
        .sequences
        .is_empty());
    assert!(stream.finish().is_err());
    assert!(!dir.0.join("eye.frame").exists());
    assert_eq!(stream.offset_us(), None);
}

#[test]
fn stream_failures_discard_active_lease_and_stop_accepting_input() {
    let dir = Directory::new();
    for failure in 0..4 {
        let mut stream = EyeStream::open(config(), &dir.0, None).unwrap();
        let failed_wearable = packet(0x53, 0x505, 9);
        assert!(stream.feed(&usb(&failed_wearable), 0).is_ok());
        assert_eq!(stream.stats().unsynchronized_measurements, 1);
        stream.update_clock(SAMPLE).unwrap();
        stream.feed(&usb(&wearable(37)), 1_009_000).unwrap();
        assert!(dir.0.join("eye.frame").exists());
        match failure {
            0 => assert!(stream.feed(&usb(&failed_wearable), 1_009_000).is_err()),
            1 => assert!(stream.feed(&[0xff; 8], 1_009_000).is_err()),
            2 => assert!(stream.update_clock(Sample { after: 0, ..SAMPLE }).is_err()),
            _ => assert!(stream
                .feed_with_clock(&usb(&wearable(38)), || Err(Error::Invalid(
                    "clock read failed"
                )))
                .is_err()),
        }
        assert!(!dir.0.join("eye.frame").exists());
        assert!(matches!(stream.update_clock(SAMPLE), Err(Error::Closed)));
        stream.close().unwrap();
    }
}

#[test]
fn rejects_invalid_session_before_claiming_output() {
    let dir = Directory::new();
    let cfg = config();
    for active in [&[][..], &[0x505, 1]] {
        assert!(EyeStream::open_subscribed(cfg, &dir.0, None, active).is_err());
    }
    assert!(EyeStream::open(
        StreamConfig {
            max_clock_age: Some(f64::NAN),
            ..cfg
        },
        &dir.0,
        None
    )
    .is_err());
    assert!(EyeStream::from_established(
        cfg,
        &dir.0,
        None,
        &[0x505],
        Framer::new(Mode::Platform(1)).unwrap(),
        Estimator::default()
    )
    .is_err());
    assert!(!dir.0.exists());
}

#[test]
fn dispatch_precedes_publication_and_a_close_ack_suppresses_the_whole_read() {
    let dir = Directory::new();
    let mut stream = EyeStream::open(config(), &dir.0, None).unwrap();
    stream.update_clock(SAMPLE).unwrap();
    stream.feed(&usb(&wearable(1)), 1_010_000).unwrap();
    let file = dir.0.join("eye.frame");
    let original = fs::read(&file).unwrap();
    let control = packet(0x52, 1290, 0);
    let notification = packet(0x4e, 3020, 0);
    let bytes = [
        usb(&wearable(2)),
        usb(&control),
        usb(&wearable(3)),
        usb(&notification),
    ]
    .concat();
    let mut seen = Vec::new();
    let batch = stream
        .feed_with_dispatch(
            &bytes,
            || Ok(1_010_000),
            |packet| {
                assert_eq!(fs::read(&file).unwrap(), original);
                seen.push(packet.clone());
                Ok(Dispatch::Continue)
            },
        )
        .unwrap();
    assert_eq!(seen, [control, notification.clone()]);
    assert!(batch.controls.is_empty() && !batch.closed);
    assert_eq!(batch.sequences, [2, 3]);
    let before_close = fs::read(&file).unwrap();
    assert_eq!(&before_close[28..32], &3i32.to_le_bytes());
    let shutdown = packet(0x52, 1230, 0);
    let bytes = [
        usb(&wearable(4)),
        usb(&shutdown),
        usb(&wearable(5)),
        usb(&notification),
    ]
    .concat();
    let batch = stream
        .feed_with_dispatch(
            &bytes,
            || panic!("discarded events cannot read the clock"),
            |p| {
                assert_eq!(
                    *p, shutdown,
                    "no callback should follow the close acknowledgment"
                );
                assert_eq!(fs::read(&file).unwrap(), before_close);
                Ok(Dispatch::Close)
            },
        )
        .unwrap();
    assert!(batch.closed && batch.sequences.is_empty() && batch.controls.is_empty());
    assert_eq!(stream.stats().frames_published, 3);
    assert_eq!(stream.stats().streaming_wearable_events, 3);
    assert!(!file.exists());
    assert!(matches!(stream.feed(&bytes, 1_010_000), Err(Error::Closed)));
}

#[test]
fn interrupted_or_fatal_control_dispatch_drops_queued_events_and_invalidates_output() {
    for kind in [
        std::io::ErrorKind::Interrupted,
        std::io::ErrorKind::InvalidData,
    ] {
        let dir = Directory::new();
        let mut stream = EyeStream::open(config(), &dir.0, None).unwrap();
        stream.update_clock(SAMPLE).unwrap();
        stream.feed(&usb(&wearable(1)), 1_010_000).unwrap();
        let file = dir.0.join("eye.frame");
        let prior = fs::read(&file).unwrap();
        let reply = packet(0x52, 1410, 1);
        let result = stream.feed_packets_with_dispatch(
            [
                wearable(2),
                reply.clone(),
                wearable(3),
                packet(0x4e, 3020, 0),
            ],
            || panic!("rejected read must not advance the pipeline"),
            |p| {
                assert_eq!(*p, reply);
                assert_eq!(fs::read(&file).unwrap(), prior);
                Err(std::io::Error::from(kind).into())
            },
        );
        assert!(matches!(result, Err(Error::Io(error)) if error.kind() == kind));
        assert_eq!(stream.stats().frames_published, 1);
        assert!(!file.exists());
        assert!(matches!(stream.feed(&[], 1_010_000), Err(Error::Closed)));
    }
}

#[test]
fn camera_gaze_uses_millisecond_ticks_preserves_verbose_bytes_and_reopens_disabled() {
    let cfg = StreamConfig {
        max_clock_age: None,
        ..config()
    };
    let dir = Directory::new();
    let mut stream = EyeStream::open(cfg, &dir.0, None).unwrap();
    stream.update_clock(SAMPLE).unwrap();
    assert_eq!(stream.gaze_sensitivity().unwrap(), 0.007);
    let mut bank = GazeBank::new(0.007).unwrap();
    let mut decoder = EyeEvents::new(Association::WearableOnly, true);
    let nan = f64::from_bits(0x7ff8_0000_0000_0123);
    let mut changed = false;
    let settings = [
        None,
        Some(0.0),
        None,
        Some(0.4),
        None,
        Some(1.0),
        None,
        Some(nan),
        None,
        Some(0.4),
        None,
        Some(0.4),
    ];
    for (i, setting) in settings.into_iter().enumerate() {
        if let Some(value) = setting {
            stream.set_gaze_sensitivity(value).unwrap();
            bank.set_sensitivity(value).unwrap();
            assert_eq!(
                stream.gaze_sensitivity().unwrap().to_bits(),
                value.to_bits()
            );
        }
        let p = varying_gaze(i as u32, 7000 * i as i32 - 4000);
        let ticks = 1_007_834 + i as u64 * 650_023;
        let measured = decoder.feed_message(&p.message, 1000).unwrap().unwrap();
        let expected = bank
            .apply(&measured.verbose, (ticks / 1_000_000) as f64 / 1000.)
            .unwrap();
        changed |= measured.verbose != expected;
        let frame = eye_processing::wearable(&expected, i as i32, measured.timestamp).unwrap();
        stream.feed(&usb(&p), ticks).unwrap();
        let file = fs::read(dir.0.join("eye.frame")).unwrap();
        assert_eq!(&file[24..], frame.payload());
        assert_eq!(stream.input.gaze.bank.state(), bank.state());
    }
    assert!(
        changed,
        "at least one active filter must change a gaze vector"
    );
    for value in [-0.01, 1.01, f64::INFINITY, f64::NEG_INFINITY] {
        assert!(stream.set_gaze_sensitivity(value).is_err());
        assert_eq!(stream.input.gaze.bank.state(), bank.state());
        assert_eq!(stream.gaze_sensitivity().unwrap(), 0.4);
    }
    stream.close().unwrap();
    assert!(matches!(
        stream.set_gaze_sensitivity(0.3),
        Err(Error::Closed)
    ));
    stream
        .reconnect(
            cfg,
            &dir.0,
            &[0x505],
            Framer::new(cfg.mode).unwrap(),
            Estimator::default(),
        )
        .unwrap();
    assert_eq!(stream.gaze_sensitivity().unwrap(), 0.4);
    assert_eq!(
        stream.input.gaze.bank.state(),
        GazeBank::new(0.4).unwrap().state()
    );
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn htc_dispatch_stages_one_measurement_and_uses_images_at_the_end_of_the_poll() {
    let dir = Directory::new();
    let assets = crate::model_test_assets::root();
    let cfg = StreamConfig {
        association: Association::HtcBuffer,
        ..config()
    };
    let open = |name| {
        let path = dir.0.join(name);
        let mut stream =
            EyeStream::open_subscribed(cfg, &path, Some(&assets), &[0x505, 0x50b]).unwrap();
        stream.update_clock(SAMPLE).unwrap();
        (stream, path)
    };
    let (mut stream, live) = open("live");
    let (mut reference, ordered) = open("reference");
    let mut callbacks: Vec<_> = (10..=16).map(wearable).collect();
    callbacks.extend([image(0, 50, 30), image(1, 50, 240), packet(0x53, 0x505, 0)]);
    let result = stream
        .feed_packets_with_clock(callbacks, || Ok(1_010_000))
        .unwrap();
    assert_eq!(result.sequences, [16]);
    assert_eq!(stream.stats().streaming_wearable_events, 8);
    assert_eq!(stream.event_stats().rejected_wearable_samples, 1);
    for p in [image(0, 50, 30), image(1, 50, 240), wearable(16)] {
        reference
            .feed_packets_with_clock([p], || Ok(1_010_000))
            .unwrap();
    }
    assert_eq!(
        fs::read(live.join("eye.frame")).unwrap(),
        fs::read(ordered.join("eye.frame")).unwrap()
    );
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn reconnect_keeps_warm_predictions_but_replaces_the_transport_clock_and_stereo_pair() {
    let dir = Directory::new();
    let assets = crate::model_test_assets::root();
    let cfg = StreamConfig {
        association: Association::LatestImage,
        ..config()
    };
    let active = [0x505, 0x50b];
    let live = dir.0.join("live");
    let reference = dir.0.join("reference");
    let open = |root: &Path| EyeStream::open_subscribed(cfg, root, Some(&assets), &active).unwrap();
    let mut stream = open(&live);
    let mut uninterrupted = open(&reference);
    let feed = |stream: &mut EyeStream, p: Packet| {
        stream
            .feed_packets_with_clock([p], || Ok(1_010_000))
            .unwrap()
    };
    for run in [&mut stream, &mut uninterrupted] {
        run.update_clock(SAMPLE).unwrap();
        feed(run, image(0, 2, 100));
        feed(run, image(1, 2, 100));
        for sequence in 1..=35 {
            assert_eq!(feed(run, wearable(sequence)).sequences, [sequence as i32]);
        }
    }
    let prior_runs = stream.pipeline.model_runs();
    let prior_hits = stream.pipeline.cache_hits();
    assert_eq!((prior_runs, prior_hits), (1, 34));
    // Part of a subsequent transfer is buffered when the simulated unit leaves.
    stream.feed(&usb(&wearable(99))[..12], 1_010_000).unwrap();
    stream.close().unwrap();
    assert!(!live.join("eye.frame").exists());
    let reopen = |run: &mut EyeStream, c: StreamConfig| {
        run.reconnect(
            c,
            &live,
            &active,
            Framer::new(c.mode).unwrap(),
            Estimator::default(),
        )
    };
    assert!(reopen(
        &mut stream,
        StreamConfig {
            association: Association::HtcBuffer,
            ..cfg
        }
    )
    .is_err());
    assert!(reopen(
        &mut stream,
        StreamConfig {
            bypass: EyeBypass {
                legacy: true,
                v2: false
            },
            ..cfg
        }
    )
    .is_err());
    let mut busy = EyePublisher::new(&live).unwrap();
    assert!(matches!(
        reopen(&mut stream, cfg),
        Err(Error::WriterBusy(_))
    ));
    busy.close().unwrap();
    reopen(&mut stream, cfg).unwrap();
    assert_eq!(stream.offset_us(), None);
    assert!(stream
        .feed(&usb(&wearable(36)), 1_010_000)
        .unwrap()
        .sequences
        .is_empty());
    stream.update_clock(SAMPLE).unwrap();
    assert!(feed(&mut stream, wearable(37)).sequences.is_empty());
    assert!(!live.join("eye.frame").exists());
    assert_eq!(stream.pipeline.cache_hits(), prior_hits);
    let fresh = dir.0.join("fresh");
    let mut cold = open(&fresh);
    cold.update_clock(SAMPLE).unwrap();
    for run in [&mut stream, &mut uninterrupted, &mut cold] {
        feed(run, image(0, 40, 30));
        feed(run, image(1, 40, 240));
        assert_eq!(feed(run, wearable(40)).sequences, [40]);
    }
    let payload = |root: &Path| fs::read(root.join("eye.frame")).unwrap();
    let recovered = payload(&live);
    assert_eq!(recovered, payload(&reference));
    assert_ne!(
        recovered,
        payload(&fresh),
        "a cold predictor must differ for this input"
    );
    assert_eq!(stream.pipeline.model_runs(), prior_runs + 1);
    assert_eq!(stream.stats().frames_published, 1);
}
