use super::*;
use std::{cell::RefCell, collections::VecDeque, rc::Rc};
fn frame(index: u32) -> Frame {
    Frame {
        sequence: 1000 + index,
        device_sequence: 2000 + index,
        host_ns: u64::from(index) * 17_000_000,
        device_ns: Some(u64::from(index) * 16_000_000),
        source: 1,
        pixels: vec![index as u8; 320000],
    }
}
fn camera_error(kind: sranipal_v4l2::Kind) -> Error {
    Error::Camera(sranipal_v4l2::Error {
        kind,
        errno: libc::EIO,
    })
}
struct Input {
    events: VecDeque<Result<Option<Frame>>>,
    log: Rc<RefCell<Vec<&'static str>>>,
    close_fails: bool,
}
impl Input {
    fn new(count: u32) -> Self {
        Self {
            events: (1..=count).map(|i| Ok(Some(frame(i)))).collect(),
            log: Default::default(),
            close_fails: false,
        }
    }
}
impl Source for Input {
    fn read(&mut self) -> Result<Option<Frame>> {
        self.events.pop_front().unwrap_or(Ok(None))
    }
    fn close(&mut self) -> Result<()> {
        self.log.borrow_mut().push("close");
        if self.close_fails {
            Err(Error::Invalid("close fault"))
        } else {
            Ok(())
        }
    }
}
struct Predict {
    raw: [f32; 30],
    runs: u32,
    first_pixel: u8,
}
impl Predict {
    fn new() -> Self {
        Self {
            raw: [0.9; 30],
            runs: 0,
            first_pixel: 0,
        }
    }
}
impl Predictor for Predict {
    fn predict(&mut self, image: &[u8]) -> Result<[f32; 30]> {
        self.runs += 1;
        self.first_pixel = image[0];
        Ok(self.raw)
    }
}
#[derive(Default)]
struct Output {
    batches: Vec<(Vec<u8>, Vec<u8>, u64)>,
    fail: bool,
    invalidations: u32,
    closes: u32,
}
impl Sink for Output {
    fn publish(&mut self, b: &Batch, ns: u64) -> Result<()> {
        if self.fail {
            return Err(Error::Invalid("publication fault"));
        }
        self.batches.push((
            b.legacy
                .as_ref()
                .map(|_| b.payload(true, false).unwrap())
                .unwrap_or_default(),
            b.modern
                .as_ref()
                .map(|_| b.payload(false, false).unwrap())
                .unwrap_or_default(),
            ns,
        ));
        Ok(())
    }
    fn invalidate(&mut self) -> Result<()> {
        self.invalidations += 1;
        Ok(())
    }
    fn close(&mut self) -> Result<()> {
        self.closes += 1;
        Ok(())
    }
}
struct Time(u64);
impl Clock for Time {
    fn now_ns(&mut self) -> Result<u64> {
        self.0 += 1_000_000;
        Ok(self.0)
    }
}
fn runtime(count: u32, v: Versions) -> Runtime<Input, Predict, Output, Time> {
    Runtime::new(
        Input::new(count),
        Processor::new(Predict::new(), v),
        Output::default(),
        Time(20_000_000),
        false,
        Timestamp::Host,
    )
}
#[test]
fn all_versions_infer_once_and_emit_compatible_metadata() {
    for version in [Versions::V1, Versions::V2, Versions::Both] {
        let mut rt = runtime(2, version);
        rt.metrics.camera_reported_fps = Some(60.);
        assert_eq!(rt.step().unwrap(), Step::Published);
        assert_eq!(rt.step().unwrap(), Step::Published);
        assert_eq!(rt.step().unwrap(), Step::End);
        assert_eq!(rt.processor.predictor.runs, 2);
        assert_eq!(rt.metrics.pixel_changes, 1);
        assert_eq!(rt.metrics.processing_total_ns, 2_000_000);
        assert_eq!(rt.metrics.frames_published, 2);
        assert_eq!(rt.metrics.capture_to_output_samples, 1);
        let (v1, v2, _) = &rt.sink.batches[1];
        for payload in [v1, v2] {
            if !payload.is_empty() {
                assert_eq!(i32::from_le_bytes(payload[..4].try_into().unwrap()), 2);
                assert_eq!(i32::from_le_bytes(payload[4..8].try_into().unwrap()), 34);
            }
        }
        assert_eq!(v1.len(), if version == Versions::V2 { 0 } else { 116 });
        assert_eq!(v2.len(), if version == Versions::V1 { 0 } else { 248 });
    }
}
#[test]
fn packing_is_applied_before_prediction_and_preview() {
    let mut pixels = vec![0; 320000];
    for row in pixels.as_chunks_mut::<800>().0 {
        row[..400].fill(7);
        row[400..].fill(19);
    }
    let mut p = Processor::new(Predict::new(), Versions::Both);
    let batch = p.process(pixels, true, -1, 42).unwrap();
    assert_eq!(p.predictor.first_pixel, 19);
    assert_eq!(&batch.pixels[..400], &[19; 400]);
    assert_eq!(&batch.pixels[400..800], &[7; 400]);
    assert_eq!(batch.payload(false, true).unwrap().len(), 320248);
}
#[test]
fn bad_outputs_restore_both_histories() {
    let mut p = Processor::new(Predict::new(), Versions::Both);
    for _ in 0..40 {
        p.process(vec![0; 320000], false, 1, 0).unwrap();
    }
    let legacy = p.legacy.clone().unwrap();
    let modern = p.modern.clone().unwrap();
    for bad in [f32::NAN, f32::INFINITY, -0.1] {
        p.predictor.raw[3] = bad;
        let result = p.process(vec![0; 320000], false, 2, 0);
        assert!(result.is_err());
        assert_eq!(p.legacy.as_ref().unwrap().state(), legacy.state());
        assert_eq!(p.legacy.as_ref().unwrap().storage(), legacy.storage());
        assert_eq!(p.modern.as_ref().unwrap().state(), modern.state());
        assert_eq!(p.modern.as_ref().unwrap().storage(), modern.storage());
    }
    assert!(p.process(vec![0; 2], false, 1, 0).is_err());
}
#[test]
fn sdk_counter_and_timestamp_wrap_independently_of_driver_sequence() {
    let mut rt = runtime(3, Versions::Both);
    rt.metrics.source_frame_counter = 0x7fff_ffff;
    rt.timestamp = Timestamp::Explicit(-123);
    rt.step().unwrap();
    assert_eq!(
        &rt.sink.batches[0].0[..8],
        &[0, 0, 0, 128, 133, 255, 255, 255]
    );
    rt.metrics.source_frame_counter = u32::MAX;
    rt.timestamp = Timestamp::Device;
    rt.step().unwrap();
    assert_eq!(&rt.sink.batches[1].0[..8], &[0, 0, 0, 0, 32, 0, 0, 0]);
    rt.timestamp = Timestamp::Host;
    rt.source
        .events
        .front_mut()
        .unwrap()
        .as_mut()
        .unwrap()
        .as_mut()
        .unwrap()
        .host_ns = (u64::from(u32::MAX) + 4) * 1_000_000;
    rt.step().unwrap();
    assert_eq!(&rt.sink.batches[2].0[4..8], &3i32.to_le_bytes());
}
#[test]
fn timeouts_keep_source_then_capture_error_invalidates_without_inference() {
    let mut rt = runtime(1, Versions::Both);
    rt.step().unwrap();
    rt.source
        .events
        .push_back(Err(camera_error(sranipal_v4l2::Kind::Timeout)));
    assert_eq!(rt.step().unwrap(), Step::Timeout);
    assert_eq!(rt.metrics.consecutive_wait_timeouts, 1);
    assert_eq!(rt.sink.invalidations, 0);
    assert!(rt.source.log.borrow().is_empty());
    rt.source
        .events
        .push_back(Err(camera_error(sranipal_v4l2::Kind::Io)));
    assert!(rt.step().is_err());
    assert_eq!(rt.metrics.failure_stage, Some("capture"));
    assert_eq!(rt.sink.invalidations, 1);
    assert_eq!(rt.processor.predictor.runs, 1);
    assert!(matches!(rt.step(), Err(Error::Closed)));
}
#[test]
fn processing_and_publication_errors_preserve_primary_stage_and_close() {
    let mut rt = runtime(1, Versions::Both);
    rt.processor.predictor.raw[1] = f32::NAN;
    rt.source.close_fails = true;
    assert!(matches!(
        rt.step(),
        Err(Error::Invalid("invalid lip model output"))
    ));
    assert_eq!(rt.metrics.failure_stage, Some("processing"));
    assert_eq!(rt.sink.invalidations, 1);
    assert!(rt.close().is_err());
    assert_eq!(rt.sink.closes, 1);
    rt.close().unwrap();
    assert_eq!(rt.sink.closes, 1);
    let mut rt = runtime(1, Versions::Both);
    rt.sink.fail = true;
    assert!(rt.step().is_err());
    assert_eq!(rt.metrics.failure_stage, Some("publication"));
    assert_eq!(rt.metrics.frames_published, 0);
    assert_eq!(rt.sink.invalidations, 1);
}
#[test]
fn missing_device_timestamp_fails_before_predict() {
    let mut rt = runtime(1, Versions::Both);
    rt.timestamp = Timestamp::Device;
    rt.source
        .events
        .front_mut()
        .unwrap()
        .as_mut()
        .unwrap()
        .as_mut()
        .unwrap()
        .device_ns = None;
    assert!(rt.step().is_err());
    assert_eq!(rt.processor.predictor.runs, 0);
    assert_eq!(rt.metrics.failure_stage, Some("processing"));
}
#[test]
fn recovery_closes_before_open_retains_numerical_histories_and_resets_counter() {
    let mut rt = runtime(40, Versions::Both);
    let mut reference = runtime(80, Versions::Both);
    for _ in 0..40 {
        rt.step().unwrap();
        reference.step().unwrap();
    }
    let state = rt.processor.modern.as_ref().unwrap().state().to_vec();
    let log = rt.source.log.clone();
    assert!(rt
        .reopen_with(|| {
            assert_eq!(*log.borrow(), vec!["close"]);
            Err(Error::Invalid("still absent"))
        })
        .is_err());
    assert_eq!(
        rt.processor.modern.as_ref().unwrap().state().as_slice(),
        state.as_slice()
    );
    assert!(matches!(rt.step(), Err(Error::Closed)));
    rt.reopen_with(|| Ok((Input::new(40), true, Some(60.))))
        .unwrap();
    for _ in 0..40 {
        rt.step().unwrap();
        reference.step().unwrap();
        assert_eq!(
            rt.processor.modern.as_ref().unwrap().state(),
            reference.processor.modern.as_ref().unwrap().state()
        );
        assert_eq!(
            rt.processor.legacy.as_ref().unwrap().storage(),
            reference.processor.legacy.as_ref().unwrap().storage()
        );
    }
    assert_eq!(rt.processor.predictor.runs, 80);
    assert_eq!(rt.metrics.source_frame_counter, 40);
    assert_eq!(rt.metrics.frames_published, 80);
    assert!(rt.swap);
}
#[test]
fn cleanup_failure_blocks_reopening_but_still_invalidates() {
    let mut rt = runtime(0, Versions::Both);
    rt.source.close_fails = true;
    assert!(rt.reopen_with(|| panic!("must not open")).is_err());
    assert_eq!(rt.sink.invalidations, 1);
}

#[test]
fn idle_camera_polls_honor_stop_deadline_and_logical_timeout() {
    use std::cell::Cell;
    let start = Instant::now();
    for (user_stop, deadline_ms, expected_ms, is_timeout) in [
        (true, None, 200, false),
        (false, Some(450), 450, false),
        (false, None, 1000, true),
    ] {
        let elapsed = Cell::new(Duration::ZERO);
        let result = read_camera::<()>(
            Duration::from_secs(1),
            deadline_ms.map(|ms| start + Duration::from_millis(ms)),
            || start + elapsed.get(),
            || user_stop && !elapsed.get().is_zero(),
            |wait| {
                assert!(wait <= Duration::from_millis(200));
                elapsed.set(elapsed.get() + wait);
                Err(sranipal_v4l2::Error {
                    kind: sranipal_v4l2::Kind::Timeout,
                    errno: 0,
                })
            },
        );
        assert_eq!(elapsed.get(), Duration::from_millis(expected_ms));
        if is_timeout {
            assert!(
                matches!(result, Err(Error::Camera(e)) if e.kind == sranipal_v4l2::Kind::Timeout)
            );
        } else {
            assert_eq!(result.unwrap(), None);
        }
    }
}
