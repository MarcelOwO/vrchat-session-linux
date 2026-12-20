//! Time-gated USB input. Commands use ordinary mock-kernel write verification.
use super::*;
use std::io::BufReader;

const FPS: u64 = 120;
const FRAMES: usize = 1440;
const FIRST_SEQUENCE: u32 = 2;

#[derive(Clone, Copy, Debug)]
struct Chunk {
    tick: usize,
    gaze_end: bool,
}

#[derive(Debug)]
pub(super) struct Schedule {
    // One tag per queued USB read. Setup and teardown have no source timestamp.
    chunks: Vec<Option<Chunk>>,
    base_ns: Option<u64>,
    // Due time, first transfer available to REAP, gaze available to REAP,
    // producer's frame header timestamp, and timestamp just after publication.
    times: Vec<[u64; 5]>,
    gaze_reads: usize,
}

impl Schedule {
    pub(super) fn device_time_us(&self) -> u64 {
        900_000
            + self
                .base_ns
                .map_or(0, |base| (crate::monotonic_ns().unwrap() - base) / 1_000)
    }

    pub(super) fn ready(&mut self, remaining: usize, timeout_ms: u32) -> bool {
        if remaining == 0 {
            return true;
        }
        let Some(tag) = self.chunks[self.chunks.len() - remaining] else {
            return true;
        };
        let now = crate::monotonic_ns().unwrap();
        let due = *self.base_ns.get_or_insert(now) + tag.tick as u64 * 1_000_000_000 / FPS;
        let wait = due.saturating_sub(now);
        let timeout = u64::from(timeout_ms) * 1_000_000;
        if wait > 0 {
            std::thread::sleep(Duration::from_nanos(wait.min(timeout)));
            if crate::monotonic_ns().unwrap() < due {
                return false;
            }
        }
        let read_time = crate::monotonic_ns().unwrap();
        let row = &mut self.times[tag.tick];
        if row[1] == 0 {
            row[0] = due;
            row[1] = read_time;
        }
        if tag.gaze_end && row[2] == 0 {
            row[2] = read_time;
            self.gaze_reads += 1;
        }
        true
    }
}

#[test]
#[ignore = "12s optimized standalone USB cadence measurement with an external module"]
fn cadence_for_external_reader() {
    let root = PathBuf::from(std::env::var_os("SRANIPAL_TEST_ACQUISITION_EXCHANGE").unwrap());
    let (mut config, mut tracker) = setup(&root, Fault::None);
    config.eye_image_assets = Some(fs::read_to_string(root.join("assets-path")).unwrap().into());
    handshake_catalogue(&mut tracker, true);
    let usb = &mut tracker.usb;
    queue_request(
        usb,
        8,
        1220,
        &[0x50bu32.to_le_bytes(), 0u32.to_le_bytes()].concat(),
        vec![],
    );
    let mut chunks = vec![None; usb.fragments.len()];
    let mut input = BufReader::new(fs::File::open(root.join("input")).unwrap());
    for tick in 0..FRAMES {
        let ops: &[u32] = if tick % 2 == 0 {
            &[0x50b, 0x50b, 0x505]
        } else {
            &[0x505]
        };
        for &op in ops {
            let mut count = [0; 4];
            input.read_exact(&mut count).unwrap();
            let mut inner = vec![0; u32::from_le_bytes(count) as usize];
            input.read_exact(&mut inner).unwrap();
            assert_eq!(Message::decode(&inner).unwrap().words[3], op);
            let wire = wrap(&inner, 1, false).unwrap();
            for part in wire.chunks(16384) {
                usb.fragments.push_back(part.to_vec());
                chunks.push(Some(Chunk {
                    tick,
                    gaze_end: false,
                }));
            }
            chunks.last_mut().unwrap().as_mut().unwrap().gaze_end = op == 0x505;
        }
    }
    assert_eq!(input.read(&mut [0u8; 1]).unwrap(), 0);
    queue_request(usb, 9, 1230, &0x50bu32.to_le_bytes(), vec![]);
    queue_request(usb, 10, 1230, &0x505u32.to_le_bytes(), vec![]);
    chunks.extend([None, None]);
    usb.channel_controls.push_back((0x42, 0));
    let audit = tracker.audit.clone();
    let mut clock = checked_clock(usb);
    audit.lock().unwrap().cadence = Some(Schedule {
        chunks,
        base_ns: None,
        times: vec![[0; 5]; FRAMES],
        gaze_reads: 0,
    });
    let path = config.frame_dir.join("eye.frame");
    let deadline = Instant::now() + Duration::from_secs(60);
    let mut observed = 0;
    let report = run_generation(config, tracker, &mut clock, &mut || {
        let mut locked = audit.lock().unwrap();
        let pace = locked.cadence.as_mut().unwrap();
        if pace.gaze_reads > observed {
            let mut header = [0; 32];
            fs::File::open(&path)
                .unwrap()
                .read_exact(&mut header)
                .unwrap();
            let seq = u32::from_le_bytes(header[28..32].try_into().unwrap());
            assert_eq!(seq, FIRST_SEQUENCE + observed as u32);
            pace.times[observed][3] = u64::from_le_bytes(header[16..24].try_into().unwrap());
            pace.times[observed][4] = crate::monotonic_ns().unwrap();
            observed += 1;
        }
        observed == FRAMES || Instant::now() >= deadline
    });
    assert_eq!(observed, FRAMES, "{report:?}");
    assert_eq!(report.frames_published, FRAMES as u64);
    assert_eq!(report.image_model_runs, (FRAMES / 2) as u64);
    assert_eq!(report.image_cache_hits, (FRAMES / 2) as u64);
    assert_eq!(report.image_events, FRAMES as u64);
    assert_eq!(report.stereo_pairs, (FRAMES / 2) as u64);
    assert!(report.shutdown_acknowledged && !path.exists());
    let locked = audit.lock().unwrap();
    assert_eq!(
        &locked.bulk_requests[6..],
        &[(7, 1220), (8, 1220), (9, 1230), (10, 1230)]
    );
    let pace = locked.cadence.as_ref().unwrap();
    fs::write(
        root.join("cadence.json"),
        serde_json::to_vec(&serde_json::json!({"producer":report, "times":pace.times})).unwrap(),
    )
    .unwrap();
}
