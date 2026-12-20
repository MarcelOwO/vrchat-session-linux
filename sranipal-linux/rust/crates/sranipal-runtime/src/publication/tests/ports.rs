use super::Dir;
use crate::publication::ports::{PortAnnouncement, PortFamily};
use std::{
    fs::{self, File, Permissions},
    io,
    os::{
        fd::AsRawFd,
        unix::fs::{symlink, MetadataExt, PermissionsExt},
    },
};

fn locked(file: &File) -> bool {
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) } != 0 {
        assert_eq!(io::Error::last_os_error().kind(), io::ErrorKind::WouldBlock);
        return true;
    }
    assert_eq!(unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_UN) }, 0);
    false
}

#[test]
fn retained_locks_are_specific_to_each_family_and_generation() {
    let d = Dir::new();
    let root = d.0.join("nested/runtime");
    let first = PortAnnouncement::publish(&root, PortFamily::Eye, 0xabcd, 0x1234).unwrap();
    let lip = PortAnnouncement::publish(&root, PortFamily::Lip, 50003, 50004).unwrap();
    let eye_path = root.join("eye.ports");
    let old = File::open(&eye_path).unwrap();
    let facial = File::open(root.join("lip.ports")).unwrap();
    assert_eq!(&fs::read(&eye_path).unwrap(), b"SRPORT01\xcd\xab\x34\x12");
    assert_eq!(old.metadata().unwrap().mode() & 0o077, 0);
    assert_eq!(root.metadata().unwrap().mode() & 0o077, 0);
    let second = PortAnnouncement::publish(&root, PortFamily::Eye, 8, 9).unwrap();
    let current = File::open(&eye_path).unwrap();
    assert_ne!(
        old.metadata().unwrap().ino(),
        current.metadata().unwrap().ino()
    );
    assert!(locked(&old) && locked(&current) && locked(&facial));
    drop(first);
    assert!(!locked(&old) && locked(&current) && locked(&facial));
    assert_eq!(&fs::read(&eye_path).unwrap(), b"SRPORT01\x08\0\x09\0");
    drop((second, lip));
    assert!(!locked(&current) && !locked(&facial));
    assert!(eye_path.exists());
}

#[test]
fn validates_target_directory_owner_mode_and_cleans_up_failed_rename() {
    let d = Dir::new();
    let real = d.0.join("runtime");
    fs::create_dir(&real).unwrap();
    let link = d.0.join("link");
    symlink(&real, &link).unwrap();
    let victim = d.0.join("old");
    fs::write(&victim, b"original").unwrap();
    symlink(&victim, real.join("eye.ports")).unwrap();
    let active = PortAnnouncement::publish(&link, PortFamily::Eye, 31, 32).unwrap();
    assert_eq!(fs::read(victim).unwrap(), b"original");
    assert!(locked(&File::open(real.join("eye.ports")).unwrap()));
    fs::set_permissions(&real, Permissions::from_mode(0o777)).unwrap();
    assert_eq!(
        PortAnnouncement::publish(&real, PortFamily::Eye, 41, 42)
            .err()
            .unwrap()
            .raw_os_error(),
        Some(libc::EACCES)
    );
    fs::set_permissions(&real, Permissions::from_mode(0o700)).unwrap();
    assert_eq!(
        &fs::read(real.join("eye.ports")).unwrap(),
        b"SRPORT01\x1f\0\x20\0"
    );
    fs::create_dir(real.join("lip.ports")).unwrap();
    assert!(PortAnnouncement::publish(&real, PortFamily::Lip, 11, 12).is_err());
    assert_eq!(fs::read_dir(&real).unwrap().count(), 2);
    drop(active);
}
