use super::*;
use std::{
    ffi::CString,
    fs,
    os::unix::{
        ffi::OsStrExt,
        fs::{symlink, DirBuilderExt},
    },
    sync::atomic::{AtomicU64, Ordering},
};

struct Directory(PathBuf);

impl Directory {
    fn new() -> Self {
        static ID: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "sr-file-callback-{}-{}",
            std::process::id(),
            ID.fetch_add(1, Ordering::Relaxed)
        ));
        fs::DirBuilder::new().mode(0o700).create(&path).unwrap();
        Self(path)
    }

    fn publish(&self, format: Format, stamp: u64, body: &[u8]) {
        let mut packet = b"SRLINUX1".to_vec();
        packet.extend(format.code().to_le_bytes());
        packet.extend((body.len() as u32).to_le_bytes());
        packet.extend(stamp.to_le_bytes());
        packet.extend(body);
        let temp = self.0.join("next");
        fs::write(&temp, packet).unwrap();
        fs::rename(temp, self.0.join(format.filename())).unwrap();
    }

    fn cursor(&self, kind: i32, versions: &[i32]) -> FileCallbackCursor {
        FileCallbackCursor::new(self.0.clone(), kind, versions).unwrap()
    }
}

impl Drop for Directory {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

const V1: Format = Format::Lip(Version::V1);
const V2: Format = Format::Lip(Version::V2);
const NOW: u64 = 1_000_000_000;

fn poll(cursor: &mut FileCallbackCursor) -> Option<&[u8]> {
    cursor.prepare_with_clock(|| Ok(NOW)).unwrap()
}

fn face(format: Format, image: Option<u8>) -> Vec<u8> {
    let mut data = vec![0; format.sdk_size()];
    data[..4].copy_from_slice(&(-123i32).to_le_bytes());
    data[4..8].copy_from_slice(&i32::MAX.to_le_bytes());
    let (weights, _) = data[8..].as_chunks_mut::<4>();
    for (i, word) in weights.iter_mut().enumerate() {
        *word = (i as f32 + 0.125).to_le_bytes();
    }
    if let Some(pixel) = image {
        data.resize(data.len() + 320_000, pixel);
    }
    data
}

fn eye() -> Vec<u8> {
    let mut data = vec![0; 240];
    data[4..8].copy_from_slice(&(-8i32).to_le_bytes());
    data[8..12].copy_from_slice(&70i32.to_le_bytes());
    data[16] = 7;
    // A camera publication may contain a different (legacy) verbose record.
    data.extend([21; 200]);
    data.extend([3; 24]);
    data.extend((0..20_000).map(|i| (i % 141) as u8));
    data.extend([5; 120]);
    data
}

#[test]
fn all_six_callbacks_match_their_ordered_fields_to_the_last_byte() {
    let root = Directory::new();
    let eye = eye();
    let legacy = face(V1, Some(31));
    let modern = face(V2, Some(32));
    root.publish(Format::Eye, NOW, &eye);
    root.publish(V1, NOW, &legacy);
    root.publish(V2, NOW, &modern);
    let e = &eye[240..];
    let image = &e[224..20224];
    for (kind, parts) in [
        (9, vec![&modern[248..], &modern[..8]]),
        (10, vec![&legacy[8..116], &legacy[116..], &legacy[..8]]),
        (11, vec![image, &eye[4..12], &e[..200]]),
        (12, vec![&e[200..224], image, &eye[4..12]]),
        (14, vec![&e[20224..], image, &eye[4..12]]),
        (15, vec![&modern[8..248], &modern[248..], &modern[..8]]),
    ] {
        let mut cursor = root.cursor(kind, &[2, 1]);
        let expected = parts.concat();
        assert_eq!(poll(&mut cursor), Some(expected.as_slice()), "kind {kind}");
        assert!(poll(&mut cursor).is_none());
    }
    assert_eq!(poll(&mut root.cursor(9, &[1, 2])).unwrap()[0], 31);
    assert_eq!(poll(&mut root.cursor(9, &[1])).unwrap()[0], 31);
    assert_eq!(poll(&mut root.cursor(9, &[2])).unwrap()[0], 32);
    assert!(FileCallbackCursor::new(root.0.clone(), 9, &[]).is_err());
    assert!(FileCallbackCursor::new(root.0.clone(), 13, &[]).is_err());
}

#[test]
fn camera_only_and_wearable_eye_layouts_gate_the_two_predictors() {
    let root = Directory::new();
    let full = eye();
    root.publish(Format::Eye, NOW, &full[..240 + 20224]);
    for kind in [11, 12] {
        assert!(poll(&mut root.cursor(kind, &[])).is_some());
    }
    assert!(poll(&mut root.cursor(14, &[])).is_none());
    let mut wearable = full[..240].to_vec();
    wearable.extend(&full[16..216]);
    root.publish(Format::Eye, NOW, &wearable);
    let mut camera = root.cursor(11, &[]);
    let out = poll(&mut camera).unwrap();
    assert!(out[..20_000].iter().all(|&v| v == 0));
    assert_eq!(&out[20_000..20_008], &full[4..12]);
    assert_eq!(&out[20_008..], &full[16..216]);
    for kind in [12, 14] {
        assert!(poll(&mut root.cursor(kind, &[])).is_none());
    }
    wearable[240] ^= 1;
    root.publish(Format::Eye, NOW, &wearable);
    assert!(camera.prepare_with_clock(|| Ok(NOW)).is_err());
    root.publish(Format::Eye, NOW, &full[..240]);
    assert!(poll(&mut camera).is_none());
}

#[test]
fn dual_lip_order_duplicate_suppression_and_generation_rollbacks() {
    let root = Directory::new();
    let mut cursor = root.cursor(9, &[2, 1]);
    let a = face(V1, Some(10));
    let b = face(V2, Some(10));
    root.publish(V2, NOW - 100, &b);
    assert_eq!(poll(&mut cursor).unwrap()[0], 10);
    cursor.accept();
    root.publish(V1, NOW - 70, &a);
    assert!(poll(&mut cursor).is_none()); // the other predictor wrote the same image
    cursor.rollback();
    assert!(poll(&mut cursor).is_none());
    cursor.accept(); // now the last camera publication is the newer V1 copy
    root.publish(V2, NOW - 80, &face(V2, Some(11)));
    assert!(poll(&mut cursor).is_none()); // older than the suppressed duplicate
    root.publish(V2, NOW - 60, &b);
    assert!(poll(&mut cursor).is_none());
    root.publish(V2, NOW - 50, &b);
    assert_eq!(poll(&mut cursor).unwrap()[0], 10); // same version, newly published inode
    cursor.rollback();
    assert_eq!(poll(&mut cursor).unwrap()[0], 10);
    cursor.accept();
    assert!(poll(&mut cursor).is_none());
    cursor.reset();
    assert_eq!(poll(&mut cursor).unwrap()[0], 10); // identical fresh publication after producer change
    cursor.accept();
    root.publish(V1, NOW - 10, &face(V1, Some(20)));
    root.publish(V2, NOW - 20, &face(V2, Some(30)));
    assert_eq!(poll(&mut cursor).unwrap()[0], 20);
    cursor.rollback();
    assert_eq!(poll(&mut cursor).unwrap()[0], 20);
    assert!(poll(&mut cursor).is_none()); // the older v2 file was consumed too
}

#[test]
fn checks_freshness_at_both_boundaries_and_distinguishes_replaced_inodes() {
    let root = Directory::new();
    let payload = face(V2, Some(3));
    let mut cursor = root.cursor(15, &[]);
    let stamp = NOW - MAX_AGE_NS;
    root.publish(V2, stamp, &payload);
    assert!(cursor
        .prepare_with_clock(|| Ok(stamp - 1))
        .unwrap()
        .is_none());
    assert!(cursor.prepare_with_clock(|| Ok(NOW + 1)).unwrap().is_none());
    assert!(poll(&mut cursor).is_some());
    assert!(poll(&mut cursor).is_none());
    root.publish(V2, stamp, &payload);
    assert!(poll(&mut cursor).is_some());
    assert!(poll(&mut cursor).is_none());
    root.publish(V2, NOW, &payload[..248]);
    assert!(poll(&mut cursor).is_none());
    assert!(cursor.seen[0].is_some_and(|id| id.stamp == NOW));
}

#[test]
fn checks_framing_sdk_fields_and_file_type_before_delivery() {
    let root = Directory::new();
    let mut modern = root.cursor(15, &[]);
    assert!(poll(&mut modern).is_none());
    let mut body = face(V2, Some(1));
    root.publish(V2, NOW, &body);
    let path = root.0.join("lip.frame");
    let original = fs::read(&path).unwrap();
    for (offset, value) in [(0, b'?'), (8, 4), (15, 0xff)] {
        let mut corrupt = original.clone();
        corrupt[offset] = value;
        fs::write(&path, &corrupt).unwrap();
        assert!(modern.prepare_with_clock(|| Ok(NOW)).is_err());
    }
    for truncated in [&original[..17], &original[..original.len() - 1]] {
        fs::write(&path, truncated).unwrap();
        assert!(modern.prepare_with_clock(|| Ok(NOW)).is_err());
    }
    body[8..12].copy_from_slice(&f32::INFINITY.to_le_bytes());
    root.publish(V2, NOW, &body);
    assert!(modern.prepare_with_clock(|| Ok(NOW)).is_err());
    root.publish(V1, NOW, &face(V1, Some(4)));
    assert_eq!(poll(&mut root.cursor(9, &[2, 1])).unwrap()[0], 4);
    let mut bad_eye = eye();
    bad_eye[0] = 2;
    root.publish(Format::Eye, NOW, &bad_eye);
    assert!(root.cursor(11, &[]).prepare_with_clock(|| Ok(NOW)).is_err());
    fs::remove_file(&path).unwrap();
    symlink(root.0.join("lip-v1.frame"), &path).unwrap();
    assert_eq!(
        modern
            .prepare_with_clock(|| Ok(NOW))
            .unwrap_err()
            .raw_os_error(),
        Some(libc::ELOOP)
    );
    fs::remove_file(&path).unwrap();
    let fifo = CString::new(path.as_os_str().as_bytes()).unwrap();
    assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);
    assert_eq!(
        modern.prepare_with_clock(|| Ok(NOW)).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
}

#[test]
fn atomic_replacement_during_read_keeps_header_and_preview_on_one_inode() {
    let root = Directory::new();
    root.publish(V2, NOW, &face(V2, Some(22)));
    let mut cursor = root.cursor(9, &[2]);
    let old = cursor
        .prepare_with_clock(|| {
            root.publish(V2, NOW, &face(V2, Some(33)));
            Ok(NOW)
        })
        .unwrap()
        .unwrap();
    assert_eq!(old[0], 22);
    assert_eq!(poll(&mut cursor).unwrap()[0], 33);
}

#[test]
fn getters_follow_field_order_and_use_the_newest_eligible_lip_file() {
    let root = Directory::new();
    let old = face(V1, Some(31));
    let mut modern = face(V2, None);
    modern[..4].copy_from_slice(&42i32.to_le_bytes());
    let now = System.now_ns().unwrap();
    root.publish(V1, now - 1, &old);
    root.publish(V2, now, &modern);
    let fields = |kind, ids: &[u16]| read_sdk_fields(&root.0, kind, ids).unwrap();
    // Metadata uses the latest source, even when that source omitted its image.
    assert_eq!(
        fields(9, &[2, 1, 1]).unwrap(),
        [&modern[4..8], &modern[..4], &modern[..4]]
    );
    assert_eq!(
        fields(9, &[1, 0]).unwrap(),
        [&old[..4], &old[V1.sdk_size()..]]
    );
    assert_eq!(
        fields(10, &[1, 2, 0]).unwrap(),
        [&old[V1.sdk_size()..], &old[..4], &old[8..V1.sdk_size()]]
    );
    assert_eq!(
        fields(15, &[3, 0, 0]).unwrap(),
        [&modern[4..8], &modern[8..], &modern[8..]]
    );
    assert!(fields(15, &[0, 1]).is_none());
    assert!(family_ready(&root.0, 9) && family_ready(&root.0, 15));
    assert!(!family_ready(&root.0, 11));
    modern.resize(V2.sdk_size() + FACIAL_PIXELS, 9);
    root.publish(V2, now - 1, &modern);
    assert_eq!(fields(9, &[0]).unwrap()[0], &modern[V2.sdk_size()..]);
    fs::write(root.0.join("lip.frame"), b"damaged").unwrap();
    assert_eq!(fields(9, &[0]).unwrap()[0], &old[V1.sdk_size()..]);
    assert!(!family_ready(&root.0, 15));
    assert!(read_sdk_fields(&root.0, 15, &[2]).is_err());
}

#[test]
fn synchronous_eye_fields_distinguish_base_wearable_camera_and_full_images() {
    let root = Directory::new();
    let full = eye();
    let base = eye_sdk::FRAME_BYTES;
    let publish = |bytes: &[u8]| root.publish(Format::Eye, System.now_ns().unwrap(), bytes);
    let fields = |kind, ids: &[u16]| read_sdk_fields(&root.0, kind, ids).unwrap();
    publish(&full[..base]);
    assert_eq!(eye_wearable_only(&root.0), Some(false));
    assert_eq!(fields(11, &[1, 2]).unwrap(), [&full[4..8], &full[8..12]]);
    assert!(fields(11, &[3]).is_none());
    for kind in [12, 14] {
        assert_eq!(
            fields(kind, &[2, 3, 2]).unwrap(),
            [&full[4..8], &full[8..12], &full[4..8]]
        );
        assert!(fields(kind, &[1]).is_none());
        assert!(family_ready(&root.0, kind));
    }
    let measured = [&full[..base], &full[16..216]].concat();
    publish(&measured);
    assert_eq!(eye_wearable_only(&root.0), Some(true));
    assert!(read_eye_snapshot(&root.0).unwrap().unwrap().wearable_only());
    assert_eq!(fields(11, &[3]).unwrap()[0], &full[16..216]);
    assert!(fields(11, &[0, 1]).is_none());
    assert!(fields(12, &[0]).is_none());
    publish(&full[..base + IMAGE_END]);
    assert_eq!(eye_wearable_only(&root.0), Some(false));
    assert_eq!(
        fields(12, &[0]).unwrap()[0],
        &full[base + VERBOSE_BYTES..base + LEGACY_END]
    );
    assert_eq!(
        fields(14, &[1]).unwrap()[0],
        &full[base + LEGACY_END..base + IMAGE_END]
    );
    assert!(fields(14, &[1, 0]).is_none());
    publish(&full);
    assert_eq!(
        fields(14, &[3, 0]).unwrap(),
        [&full[8..12], &full[base + IMAGE_END..]]
    );
    assert_eq!(
        fields(11, &[3]).unwrap()[0],
        &full[base..base + VERBOSE_BYTES]
    );
    for (kind, ids) in [(13, vec![0]), (11, vec![]), (15, vec![4]), (9, vec![1; 65])] {
        assert_eq!(
            read_sdk_fields(&root.0, kind, &ids).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
    }
}

#[test]
fn eye_snapshot_retains_a_single_publication_across_adjacent_camera_and_predictor_reads() {
    let root = Directory::new();
    let frame = eye();
    let now = System.now_ns().unwrap();
    root.publish(Format::Eye, now, &frame);
    let saved = read_eye_snapshot(&root.0).unwrap().unwrap();
    assert!(saved.fresh() && !saved.wearable_only());
    let mut next = frame.clone();
    next[4..8].copy_from_slice(&83i32.to_le_bytes());
    next[eye_sdk::FRAME_BYTES + IMAGE_END..].fill(12);
    root.publish(Format::Eye, now, &next);
    let fields = [2, 3, 0];
    assert_eq!(
        saved.fields(14, &fields).unwrap(),
        [
            &frame[4..8],
            &frame[8..12],
            &frame[eye_sdk::FRAME_BYTES + IMAGE_END..]
        ]
    );
    assert_eq!(
        read_sdk_fields(&root.0, 14, &fields).unwrap().unwrap(),
        [
            &next[4..8],
            &next[8..12],
            &next[eye_sdk::FRAME_BYTES + IMAGE_END..]
        ]
    );
    root.publish(Format::Eye, now.saturating_sub(MAX_AGE_NS + 1), &next);
    assert!(!family_ready(&root.0, 11));
    assert!(read_eye_snapshot(&root.0).unwrap().is_none());
    assert_eq!(eye_wearable_only(&root.0), None);
}

#[test]
fn sdk_predictions_belong_to_one_captured_inode_and_leave_continuous_bytes_intact() {
    use crate::eye_projection::Prediction;
    let dir = Directory::new();
    let data = eye();
    dir.publish(Format::Eye, NOW, &data);
    let path = dir.0.join("eye.frame");
    let file = fs::File::open(&path).unwrap();
    let legacy = [0., 0.125, 0.625, 0.75, 0.2, 0.8];
    let mut modern = [0.25; 30];
    modern[0] = 1.;
    modern[2] = 0.5;
    modern[3] = 0.875;
    Prediction {
        legacy,
        modern,
        modes: [Some(false), Some(true)],
    }
    .write(&file)
    .unwrap();
    let mut source = Source::new(&dir.0, Format::Eye);
    source.read(None, true, &|| Ok(NOW)).unwrap().unwrap();
    assert_eq!(
        source.field(12, 0).unwrap(),
        legacy.map(f32::to_le_bytes).as_flattened()
    );
    assert_eq!(
        source.field(14, 0).unwrap(),
        modern.map(f32::to_le_bytes).as_flattened()
    );
    assert_eq!(source.field(11, 3).unwrap(), &data[240..440]);
    assert_eq!(source.field(14, 1).unwrap(), &data[464..20464]);
    assert_eq!(source.bytes[0], 1);
    assert_eq!(source.prediction_mode(12), Some(false));
    assert_eq!(source.prediction_mode(14), Some(true));
    assert_eq!(&fs::read(&path).unwrap()[24..], &data);
    let full = source.bytes.clone();
    source.read(None, false, &|| Ok(NOW)).unwrap().unwrap();
    assert_eq!(source.bytes, full[..240]);
    // Even reusing the timestamp and SDK sequence cannot transfer SDK state
    // into a new frame inode written by a producer without the extension.
    dir.publish(Format::Eye, NOW, &data);
    source.read(None, true, &|| Ok(NOW)).unwrap().unwrap();
    assert_eq!(source.bytes, data);
    assert_eq!(source.prediction_mode(14), None);
    let prior = source.bytes.clone();
    Prediction {
        legacy,
        modern: [f32::NAN; 30],
        modes: [Some(false), Some(true)],
    }
    .write(&file)
    .unwrap();
    assert!(Prediction::apply(&file, &mut source.bytes).is_err());
    assert_eq!(source.bytes, prior);
}
