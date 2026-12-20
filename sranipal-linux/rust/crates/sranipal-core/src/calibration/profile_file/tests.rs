use super::*;
use std::{
    ffi::OsStr,
    fs::{self, File, OpenOptions},
    io::Read,
    os::unix::{ffi::OsStrExt, fs::PermissionsExt},
    process::Command,
    sync::{mpsc, Barrier},
    thread,
    time::Duration,
};

#[test]
fn saved_archive_is_private_and_exclusive_create_preserves_existing_bytes() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join(OsStr::from_bytes(b"archive-\xff"));
    save_archive(&path, b"first", false).unwrap();
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let error = save_archive(&path, b"second", false).unwrap_err();
    assert_eq!(error.raw_os_error(), Some(libc::EEXIST));
    assert_eq!(read(&path, FileKind::Archive).unwrap(), b"first");

    let mut old = File::open(&path).unwrap();
    save_archive(&path, b"second", true).unwrap();
    let mut previous_contents = Vec::new();
    old.read_to_end(&mut previous_contents).unwrap();
    assert_eq!(previous_contents, b"first");
    assert_eq!(read(&path, FileKind::Archive).unwrap(), b"second");
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
fn read_follows_symlink_and_save_replaces_the_selected_entry() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("original");
    let link = dir.path().join("selected");
    fs::write(&source, b"source").unwrap();
    std::os::unix::fs::symlink(&source, &link).unwrap();
    assert_eq!(read(&link, FileKind::Windows).unwrap(), b"source");
    assert_eq!(
        save_archive(&link, b"new", false).unwrap_err().kind(),
        io::ErrorKind::AlreadyExists
    );
    save_archive(&link, b"new", true).unwrap();
    assert!(!link.is_symlink());
    assert_eq!(read(&link, FileKind::Archive).unwrap(), b"new");
    assert_eq!(fs::read(&source).unwrap(), b"source");
}

#[test]
fn concurrent_exclusive_creators_publish_one_whole_profile() {
    const WRITERS: usize = 6;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profile.json");
    let ready = Barrier::new(WRITERS);
    thread::scope(|scope| {
        let attempts: Vec<_> = (0..WRITERS as u8)
            .map(|id| {
                let ready = &ready;
                let path = &path;
                scope.spawn(move || {
                    ready.wait();
                    (id, save_archive(path, &[id; 8192], false))
                })
            })
            .collect();
        let mut successes = Vec::new();
        for attempt in attempts {
            let (id, result) = attempt.join().unwrap();
            match result {
                Ok(()) => successes.push(id),
                Err(e) => assert_eq!(e.raw_os_error(), Some(libc::EEXIST)),
            }
        }
        assert_eq!(successes.len(), 1);
        assert_eq!(
            read(&path, FileKind::Archive).unwrap(),
            [successes[0]; 8192]
        );
    });
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
fn concurrent_readers_only_observe_complete_replacements() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profile.json");
    save_archive(&path, &[0; 65536], false).unwrap();
    let ready = Barrier::new(2);
    thread::scope(|scope| {
        scope.spawn(|| {
            ready.wait();
            for byte in 1..=24 {
                save_archive(&path, &[byte; 65536], true).unwrap();
            }
        });
        ready.wait();
        for _ in 0..64 {
            let bytes = read(&path, FileKind::Archive).unwrap();
            assert_eq!(bytes.len(), 65536);
            assert!(bytes.iter().all(|b| *b == bytes[0]));
        }
    });
    assert_eq!(read(&path, FileKind::Archive).unwrap(), [24; 65536]);
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
fn read_preserves_os_errors_and_enforces_each_file_budget() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("missing");
    for (kind, limit) in [
        (FileKind::Archive, MAX_ARCHIVE_BYTES),
        (FileKind::Windows, MAX_WINDOWS_FILE_BYTES),
    ] {
        assert!(
            matches!(read(&path, kind), Err(ReadError::Io(e)) if e.raw_os_error() == Some(libc::ENOENT))
        );
        assert!(
            matches!(read(dir.path(), kind), Err(ReadError::Io(e)) if e.raw_os_error() == Some(libc::EISDIR))
        );
        let file = File::create_new(&path).unwrap();
        file.set_len(limit as u64).unwrap();
        assert_eq!(read(&path, kind).unwrap().len(), limit);
        file.set_len(limit as u64 + 1).unwrap();
        assert!(matches!(read(&path, kind), Err(ReadError::TooLarge(k)) if k == kind));
        fs::remove_file(&path).unwrap();
    }
}

#[test]
fn writerless_fifo_is_rejected_without_blocking() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("fifo");
    assert!(Command::new("mkfifo")
        .arg(&path)
        .status()
        .unwrap()
        .success());
    for kind in [FileKind::Archive, FileKind::Windows] {
        thread::scope(|scope| {
            let (tx, rx) = mpsc::channel();
            let path = path.as_path();
            scope.spawn(move || {
                let _ = tx.send(read(path, kind));
            });
            match rx.recv_timeout(Duration::from_secs(2)) {
                Ok(outcome) => {
                    assert!(matches!(outcome, Err(ReadError::NotRegular(k)) if k == kind))
                }
                Err(e) => {
                    // Release a regressed blocking open so the test can report a failure.
                    let _unblock = OpenOptions::new()
                        .read(true)
                        .write(true)
                        .open(path)
                        .unwrap();
                    panic!("FIFO read failed to return: {e}");
                }
            }
        });
    }
}

#[test]
fn failed_publication_leaves_directory_and_previous_profile_intact() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("directory");
    fs::create_dir(&path).unwrap();
    assert!(save_archive(&path, b"new", true).is_err());
    assert!(path.is_dir());
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    let archive = dir.path().join("good");
    save_archive(&archive, b"old", false).unwrap();
    let too_large = vec![0; MAX_ARCHIVE_BYTES + 1];
    assert_eq!(
        save_archive(&archive, &too_large, true).unwrap_err().kind(),
        io::ErrorKind::InvalidInput
    );
    assert_eq!(fs::read(&archive).unwrap(), b"old");
    let no_parent = dir.path().join("absent/target");
    assert_eq!(
        save_archive(&no_parent, b"new", false)
            .unwrap_err()
            .raw_os_error(),
        Some(libc::ENOENT)
    );
}

#[test]
fn archive_name_hashes_the_whole_utf8_serial_as_one_component() {
    let directory = Path::new("tracker state");
    assert_eq!(
        local_archive_path(directory, "cam/é雪"),
        directory.join("8f5bc9e66f8ddd388b9db12dede6903a4049ba1abb39b4b71049f23cac028176.json")
    );
}
