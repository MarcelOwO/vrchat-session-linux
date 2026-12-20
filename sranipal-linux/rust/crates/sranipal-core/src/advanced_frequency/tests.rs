use super::*;
use std::fs::File;
use std::io::Read;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::sync::Barrier;
use std::thread;

#[test]
fn utf8_serial_is_hashed_before_path_construction() {
    let dir = Path::new("frequency");
    assert_eq!(
        local_path(dir, "").unwrap_err().kind(),
        io::ErrorKind::InvalidInput
    );
    assert_eq!(
        local_path(dir, "cam/é雪").unwrap(),
        dir.join("8f5bc9e66f8ddd388b9db12dede6903a4049ba1abb39b4b71049f23cac028176.bin")
    );
}

#[test]
fn exactly_four_little_endian_bytes_cover_the_full_rate_range() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path().join("state/frequency");
    let path = local_path(&dir, "Tracker").unwrap();
    let other = local_path(&dir, "tracker").unwrap();
    assert_eq!(load(&path).unwrap(), None);
    assert!(!dir.exists());
    for rate in [0, 60, 120, 0x12345678, u32::MAX] {
        save(&path, rate).unwrap();
        assert_eq!(fs::read(&path).unwrap(), rate.to_le_bytes());
        assert_eq!(load(&path).unwrap(), Some(rate));
    }
    assert_eq!(
        fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
        0o700
    );
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(load(&other).unwrap(), None);
}

#[test]
fn invalid_records_preserve_os_errors_and_do_not_read_unbounded_input() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("rate");
    for count in [0, 1, 2, 3, 5, 1u64 << 32] {
        File::create(&path).unwrap().set_len(count).unwrap();
        let error = load(&path).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert_eq!(error.to_string(), "Invalid saved advanced output frequency");
    }
    assert_eq!(
        load(tmp.path()).unwrap_err().raw_os_error(),
        Some(libc::EISDIR)
    );
    let special = tmp.path().join("device");
    symlink("/dev/null", &special).unwrap();
    let error = load(&special).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::InvalidInput);
    assert_eq!(error.to_string(), "Saved frequency must be a regular file");
    let blocked = path.join("child/rate");
    assert_eq!(
        load(&blocked).unwrap_err().raw_os_error(),
        Some(libc::ENOTDIR)
    );
    assert!(save(&blocked, 90).is_err());
}

#[test]
fn saving_replaces_the_chosen_entry_and_preserves_open_readers() {
    let tmp = tempfile::tempdir().unwrap();
    let entry = tmp.path().join("rate");
    let source = tmp.path().join("original");
    fs::write(&source, 90u32.to_le_bytes()).unwrap();
    symlink(&source, &entry).unwrap();
    assert_eq!(load(&entry).unwrap(), Some(90));
    let mut before = File::open(&entry).unwrap();
    save(&entry, 120).unwrap();
    let mut previous = Vec::new();
    before.read_to_end(&mut previous).unwrap();
    assert_eq!(previous, 90u32.to_le_bytes());
    assert_eq!(load(&source).unwrap(), Some(90));
    assert_eq!(load(&entry).unwrap(), Some(120));
    assert!(!entry.is_symlink());
}

#[test]
fn competing_first_saves_share_a_private_directory_and_leave_one_record() {
    let tmp = tempfile::tempdir().unwrap();
    let path = tmp.path().join("state/frequency/serial.bin");
    let ready = Barrier::new(8);
    thread::scope(|workers| {
        for hz in 0..8 {
            let path = &path;
            let ready = &ready;
            workers.spawn(move || {
                ready.wait();
                save(path, hz).unwrap();
                assert!(load(path).unwrap().unwrap() < 8);
            });
        }
    });
    assert_eq!(fs::read_dir(path.parent().unwrap()).unwrap().count(), 1);
}

#[test]
fn first_matching_rate_decides_even_if_a_later_mode_is_selectable() {
    assert_eq!(select_mode(&[], 120), None);
    let pairs = [(0, 60), (9, 60), (11, 120), (2, 120), (u32::MAX, 0)];
    assert_eq!(select_mode(&pairs, 60), None);
    assert_eq!(select_mode(&pairs, 90), None);
    assert_eq!(select_mode(&pairs, 120), Some(11));
    assert_eq!(select_mode(&pairs, 0), Some(u32::MAX));
}
