use super::*;
use sranipal_core::wire::Message;
use std::sync::atomic::{AtomicU64, Ordering};

struct Fixture {
    root: PathBuf,
    archive: PathBuf,
}

impl Fixture {
    fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(1);
        let root = std::env::temp_dir().join(format!(
            "srl-live-calibration-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        Self {
            archive: profile_file::local_archive_path(&root, "serial"),
            root,
        }
    }

    fn profiles(&self, id: Option<u32>, handled: bool) -> Profiles {
        let generation = u64::from(id.is_some());
        let startup = StartupCalibrationStatus {
            outcome: "unchanged",
            rejection_status: None,
            write_pending: false,
            device_profile_id: id,
            profile_generation: generation,
            startup_profile_generation: handled.then_some(generation),
            device_calibration_active: None,
        };
        Profiles::new("serial".into(), Some(&self.root), &startup)
    }

    fn write(&self, id: u32, data: &[u8]) {
        fs::write(
            &self.archive,
            Archive::new("serial".into(), data.into(), Some(id))
                .unwrap()
                .encode(),
        )
        .unwrap();
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

fn event(id: u32) -> Packet {
    let mut payload = vec![2, 0, 0, 0, 4];
    payload.extend(id.to_be_bytes());
    Packet {
        direction: 1,
        message: Message {
            words: [0x4e, 0, 0, 3220, 0],
            payload,
        },
    }
}

#[test]
fn changed_profile_read_is_bound_to_the_observed_generation_across_an_aba() {
    let f = Fixture::new();
    f.write(2, b"old");
    let mut profiles = f.profiles(Some(2), true);
    let mut malformed = event(77);
    malformed.message.payload.pop();
    profiles.observe(&malformed);
    let mut rejected = event(77);
    rejected.message.words[4] = 3;
    profiles.observe(&rejected);
    assert!(profiles.next_changed().is_none());
    profiles.observe(&event(5));
    let original = profiles.next_changed().unwrap();
    profiles.observe(&event(7));
    profiles.observe(&event(5));
    assert!(profiles
        .finish_read(original, Ok(b"abandoned".to_vec()))
        .is_err());
    assert_eq!(profiles.load().unwrap().unwrap().blob(), b"old");
    let latest = profiles.next_changed().unwrap();
    profiles.observe(&event(5));
    profiles.finish_read(latest, Ok(b"new".to_vec())).unwrap();
    let saved = Archive::decode(&fs::read(&f.archive).unwrap()).unwrap();
    assert_eq!(
        (saved.device_identity(), saved.profile_id(), saved.blob()),
        ("serial", Some(5), b"new".as_slice())
    );
    assert!(profiles.next_changed().is_none());
    assert_eq!(profiles.stop_restore(), Ok(StopRestore::NoChange(None)));
}

#[test]
fn read_failure_blocks_an_old_restore_and_explicit_save_can_recover_it() {
    let f = Fixture::new();
    f.write(9, b"previous");
    let mut profiles = f.profiles(Some(1), false);
    let req = profiles.next_changed().unwrap();
    assert!(profiles
        .finish_read(req, Err("USB retrieve timed out".into()))
        .is_err());
    assert_eq!(
        profiles.stop_restore(),
        Err("USB retrieve timed out".into())
    );
    assert!(profiles.next_changed().is_none());
    assert_eq!(profiles.load().unwrap().unwrap().blob(), b"previous");
    let manual = profiles.explicit_snapshot().unwrap();
    profiles
        .finish_read(manual, Ok(b"recovered".to_vec()))
        .unwrap();
    assert_eq!(profiles.stop_restore(), Ok(StopRestore::NoChange(None)));

    // Replacement after monitoring is looked up at the actual Stop acknowledgment.
    f.write(8, b"replacement");
    assert_eq!(
        profiles.stop_restore(),
        Ok(StopRestore::Apply(b"replacement".to_vec()))
    );
    assert_eq!(
        profiles.explicit_restore(),
        Ok(Some(b"replacement".to_vec()))
    );
}

#[test]
fn stop_tolerates_only_lookup_failures_and_keeps_manual_restore_strict() {
    let f = Fixture::new();
    let mut profiles = f.profiles(None, false);
    assert!(profiles.explicit_snapshot().is_err());
    assert!(profiles.explicit_restore().is_err());
    assert_eq!(profiles.stop_restore(), Ok(StopRestore::NoChange(None)));
    f.write(7, b"valid");
    assert!(profiles.stop_restore().unwrap_err().contains("No device"));
    let wrong = Archive::new("other".into(), vec![55], Some(7))
        .unwrap()
        .encode();
    for payload in [b"{".to_vec(), wrong] {
        fs::write(&f.archive, &payload).unwrap();
        profiles.observe(&event(3));
        assert!(profiles.next_changed().is_none());
        assert!(matches!(
            profiles.stop_restore(),
            Ok(StopRestore::NoChange(Some(_)))
        ));
        assert!(profiles.explicit_restore().is_err());
        assert_eq!(fs::read(&f.archive).unwrap(), payload);
    }
    profiles.observe(&event(0));
    assert!(profiles.next_changed().is_none());
    f.write(0, b"zero");
    assert_eq!(profiles.stop_restore(), Ok(StopRestore::NoChange(None)));
    let manual = profiles.explicit_snapshot().unwrap();
    profiles
        .finish_read(manual, Ok(b"explicit".to_vec()))
        .unwrap();
    assert_eq!(profiles.load().unwrap().unwrap().profile_id(), Some(0));
}

#[test]
fn unusable_blob_preserves_the_current_archive_and_fails_stop() {
    let f = Fixture::new();
    f.write(1, b"saved");
    let mut profiles = f.profiles(Some(1), true);
    profiles.observe(&event(9));
    assert!(profiles.stop_restore().is_err());
    let req = profiles.next_changed().unwrap();
    assert!(profiles.finish_read(req, Ok(Vec::new())).is_err());
    assert!(profiles.stop_restore().is_err());
    assert_eq!(profiles.load().unwrap().unwrap().blob(), b"saved");
    // Source Stop ignores the changed-save error once the device reports zero.
    profiles.observe(&event(0));
    assert_eq!(
        profiles.stop_restore(),
        Ok(StopRestore::Apply(b"saved".to_vec()))
    );
}

mod replay;
