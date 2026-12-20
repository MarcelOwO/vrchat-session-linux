use super::*;
use std::{fs, ptr, sync::Barrier, thread};

fn assets() -> (Vec<u8>, Vec<u8>) {
    let root = crate::model_test_assets::root().join("model/EyePrediction");
    (
        fs::read(root.join("00-0000.params_opencl.json")).unwrap(),
        fs::read(root.join("00-0000.params_opencl.params")).unwrap(),
    )
}

fn create() -> u64 {
    let (graph, params) = assets();
    let mut id = 0;
    unsafe {
        assert_eq!(
            srl_eye_predictor_create(
                graph.as_ptr(),
                graph.len(),
                params.as_ptr(),
                params.len(),
                &mut id
            ),
            0
        );
    }
    assert_ne!(id, 0);
    id
}

fn counts(id: u64) -> [u64; 2] {
    let mut buffer = [u64::MAX; 2];
    unsafe {
        assert_eq!(srl_eye_predictor_stats(id, buffer.as_mut_ptr(), 2), 0);
    }
    buffer
}

const BOTH: u32 = 3;
const RAW: u32 = 4;

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn boundaries_alias_and_failed_calls_preserve_state_outputs_and_stats() {
    let (mut graph, params) = assets();
    let mut id = 987;
    unsafe {
        assert_eq!(
            srl_eye_predictor_create(
                graph.as_ptr(),
                MAX_GRAPH_BYTES + 1,
                params.as_ptr(),
                params.len(),
                &mut id
            ),
            1
        );
        graph[0] ^= 1;
        assert_eq!(
            srl_eye_predictor_create(
                graph.as_ptr(),
                graph.len(),
                params.as_ptr(),
                params.len(),
                &mut id
            ),
            6
        );
    }
    assert_eq!(id, 987);
    let id = create();
    let measurement = [0u8; VERBOSE_BYTES];
    let mut result = vec![0x55; RESULT_BYTES];
    let predict = |out: &mut [u8], v: &[u8], image: *const u8, len: usize, flags: u32| unsafe {
        srl_eye_predictor_process(
            id,
            v.as_ptr(),
            v.len(),
            i32::MIN,
            -11,
            image,
            len,
            flags,
            out.as_mut_ptr(),
            out.len(),
        )
    };

    assert_eq!(RESULT_BYTES, 21468);
    assert_eq!(srl_eye_predictor_abi_version(), 1);
    assert_eq!(
        predict(
            &mut result[..RESULT_BYTES - 1],
            &measurement,
            ptr::null(),
            0,
            0
        ),
        1
    );
    assert_eq!(predict(&mut result, &measurement, ptr::null(), 1, 0), 1);
    assert_eq!(predict(&mut result, &measurement, [3].as_ptr(), 1, 0), 1);
    assert_eq!(predict(&mut result, &measurement, ptr::null(), 0, 8), 1);
    assert_eq!(
        predict(&mut result, &measurement[..199], ptr::null(), 0, 0),
        1
    );
    let mut bad = measurement;
    bad[8..12].copy_from_slice(&f32::NAN.to_le_bytes());
    assert_eq!(predict(&mut result, &bad, ptr::null(), 0, 0), 2);
    assert_eq!(counts(id), [0, 0]);
    assert!(result.iter().all(|b| *b == 0x55));

    // The image may occupy the start of the destination buffer. Both bypass
    // paths retain their histories while a hosted client requests the CNN.
    let mut aliased = vec![0x2a; RESULT_BYTES];
    let image = aliased.as_ptr();
    assert_eq!(
        predict(&mut aliased, &measurement, image, IMAGE_BYTES, BOTH),
        0
    );
    let first_state = aliased[IMAGE_PAYLOAD_BYTES + 20..].to_vec();
    assert!(aliased[IMAGE_PAYLOAD_BYTES..IMAGE_PAYLOAD_BYTES + 20]
        .iter()
        .all(|b| *b == 0));
    assert!(aliased[464..20464].iter().all(|b| *b == 0x2a));
    assert_eq!(counts(id), [0, 0]);
    let pixels = vec![0x2a; IMAGE_BYTES];
    assert_eq!(
        predict(
            &mut result,
            &measurement,
            pixels.as_ptr(),
            pixels.len(),
            BOTH | RAW
        ),
        0
    );
    assert_eq!(
        &result[..IMAGE_PAYLOAD_BYTES],
        &aliased[..IMAGE_PAYLOAD_BYTES]
    );
    assert_eq!(&result[IMAGE_PAYLOAD_BYTES + 20..], first_state);
    assert!(result[IMAGE_PAYLOAD_BYTES..IMAGE_PAYLOAD_BYTES + 20]
        .iter()
        .any(|b| *b != 0));
    assert_eq!(counts(id), [1, 0]);
    assert_eq!(
        predict(&mut result, &measurement, pixels.as_ptr(), pixels.len(), 0),
        0
    );
    assert_eq!(counts(id), [1, 1]);
    let normal_state = result[IMAGE_PAYLOAD_BYTES + 20..].to_vec();
    assert_ne!(normal_state, first_state);
    assert_eq!(
        predict(
            &mut result,
            &measurement,
            pixels.as_ptr(),
            pixels.len(),
            BOTH
        ),
        0
    );
    assert_eq!(&result[IMAGE_PAYLOAD_BYTES + 20..], normal_state);
    assert_eq!(counts(id), [1, 1]);
    assert_eq!(&result[4..12], [0, 0, 0, 128, 245, 255, 255, 255]);
    assert_eq!(srl_eye_predictor_close(id), 0);
    assert_eq!(srl_eye_predictor_close(id), 5);
    let before = result.clone();
    assert_eq!(predict(&mut result, &measurement, ptr::null(), 0, 0), 5);
    assert_eq!(result, before);
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn concurrent_cache_hits_serialize_and_close_cannot_reuse_a_handle() {
    let id = create();
    let threads = 6;
    let start = Arc::new(Barrier::new(threads));
    let work: Vec<_> = (0..threads)
        .map(|i| {
            let start = start.clone();
            thread::spawn(move || {
                let mut result = vec![0; RESULT_BYTES];
                let verbose = [0; VERBOSE_BYTES];
                start.wait();
                unsafe {
                    assert_eq!(
                        srl_eye_predictor_process(
                            id,
                            verbose.as_ptr(),
                            verbose.len(),
                            i as i32,
                            0,
                            ptr::null(),
                            0,
                            BOTH | RAW,
                            result.as_mut_ptr(),
                            result.len()
                        ),
                        0
                    );
                }
                result[IMAGE_PAYLOAD_BYTES..].to_vec()
            })
        })
        .collect();
    let rows: Vec<_> = work.into_iter().map(|t| t.join().unwrap()).collect();
    assert!(rows.windows(2).all(|p| p[0] == p[1]));
    assert_eq!(counts(id), [1, threads as u64 - 1]);
    // An in-flight operation already resolved the model before close.
    let active = lookup(id).unwrap();
    assert_eq!(srl_eye_predictor_close(id), 0);
    assert_eq!(active.lock().unwrap().model_runs(), 1);
    let mut counts = [777; 2];
    unsafe {
        assert_eq!(srl_eye_predictor_stats(id, counts.as_mut_ptr(), 2), 5);
    }
    assert_eq!(counts, [777; 2]);
    let next = create();
    assert!(next > id);
    assert_eq!(srl_eye_predictor_close(next), 0);
}

#[test]
#[cfg_attr(
    not(feature = "model-tests"),
    ignore = "requires local SRanipal models"
)]
fn infer_after_publication_preserves_both_active_histories_and_reuses_pixels() {
    let active = create();
    let reference = create();
    let measured = [0u8; VERBOSE_BYTES];
    let pixels = [0x63; IMAGE_BYTES];
    let mut frame = vec![0; RESULT_BYTES];
    let mut expected = vec![0; RESULT_BYTES];
    let predict = |id, out: &mut Vec<u8>, bypass, seq| unsafe {
        assert_eq!(
            srl_eye_predictor_process(
                id,
                measured.as_ptr(),
                measured.len(),
                seq,
                11,
                pixels.as_ptr(),
                pixels.len(),
                bypass,
                out.as_mut_ptr(),
                out.len()
            ),
            0
        );
    };
    // Separate v1 from v2, then publish with both bypassed. A newly active
    // hosted module receives the image after the continuous publication.
    let mut raw = [-1f32; 5];
    for (seq, flags) in [(1, 1), (2, BOTH)] {
        predict(active, &mut frame, flags, seq);
        predict(reference, &mut expected, flags, seq);
        assert_eq!(frame, expected);
    }
    unsafe {
        assert_eq!(
            srl_eye_predictor_infer(active, ptr::null(), 1, raw.as_mut_ptr(), 5),
            1
        );
        assert_eq!(
            srl_eye_predictor_infer(active, pixels.as_ptr(), pixels.len(), raw.as_mut_ptr(), 4),
            1
        );
        assert_eq!(raw, [-1.; 5]);
        assert_eq!(
            srl_eye_predictor_infer(active, pixels.as_ptr(), pixels.len(), raw.as_mut_ptr(), 5),
            0
        );
    }
    assert_eq!(counts(active), [1, 1]);
    for (seq, flags) in [(3, 0), (4, 2), (5, 0)] {
        predict(active, &mut frame, flags, seq);
        predict(reference, &mut expected, flags, seq);
        assert_eq!(frame, expected);
        for (index, value) in raw.iter().enumerate() {
            let offset = IMAGE_PAYLOAD_BYTES + index * 4;
            assert_eq!(&frame[offset..offset + 4], value.to_le_bytes());
        }
    }
    assert_eq!(srl_eye_predictor_close(active), 0);
    assert_eq!(srl_eye_predictor_close(reference), 0);
}
