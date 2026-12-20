//! Keep process creation separate from concurrent file-lock unit tests.
use sranipal_runtime::publication::ports::{PortAnnouncement, PortFamily};
use std::{
    fs::{self, File},
    io::{self, Read},
    os::{fd::AsRawFd, unix::fs::DirBuilderExt},
    path::PathBuf,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

struct Temp(PathBuf);
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn process_death_releases_advertised_ports() {
    const CHILD: &str = "SRL_MASTER_ANNOUNCEMENT_TEST_OWNER_PID";
    if let Ok(owner) = std::env::var(CHILD) {
        let root = std::env::temp_dir().join(format!(
            "srl-master-owner-{}",
            owner.parse::<u32>().unwrap()
        ));
        let _lease = PortAnnouncement::publish(&root, PortFamily::Lip, 201, 202).unwrap();
        let mut byte = [0; 1];
        let _ = io::stdin().read(&mut byte);
        return;
    }
    let pid = std::process::id();
    let root = std::env::temp_dir().join(format!("srl-master-owner-{pid}"));
    fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
    let root = Temp(root);
    let mut child = Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "process_death_releases_advertised_ports"])
        .env(CHILD, pid.to_string())
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    let path = root.0.join("lip.ports");
    let record = loop {
        if let Ok(file) = File::open(&path) {
            break file;
        }
        assert!(
            child.try_wait().unwrap().is_none(),
            "child exited before publishing its lease"
        );
        assert!(Instant::now() < deadline, "port record was never published");
        thread::sleep(Duration::from_millis(5));
    };
    let fd = record.as_raw_fd();
    assert_eq!(
        unsafe { libc::flock(fd, libc::LOCK_SH | libc::LOCK_NB) },
        -1
    );
    assert_eq!(io::Error::last_os_error().kind(), io::ErrorKind::WouldBlock);
    child.kill().unwrap();
    child.wait().unwrap();
    assert_eq!(unsafe { libc::flock(fd, libc::LOCK_SH | libc::LOCK_NB) }, 0);
    assert_eq!(fs::read(path).unwrap(), *b"SRPORT01\xc9\0\xca\0");
}
