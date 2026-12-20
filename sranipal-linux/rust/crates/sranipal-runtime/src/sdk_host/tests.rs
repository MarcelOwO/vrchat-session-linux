use super::*;
use std::{
    fs::{self, File},
    io::{Read, Write},
    net::TcpStream,
    os::{fd::AsRawFd, unix::fs::DirBuilderExt},
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
    time::Duration,
};

pub(super) struct Directory(pub(super) PathBuf);

impl Directory {
    pub(super) fn new() -> Self {
        static SERIAL: AtomicU64 = AtomicU64::new(0);
        loop {
            let path = std::env::temp_dir().join(format!(
                "srl-sdk-host-{}-{}",
                std::process::id(),
                SERIAL.fetch_add(1, Ordering::Relaxed)
            ));
            match fs::DirBuilder::new().mode(0o700).create(&path) {
                Ok(()) => return Self(path),
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => (),
                Err(error) => panic!("temporary frame directory: {error}"),
            }
        }
    }
}

impl Drop for Directory {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

fn connect(port: u16) -> TcpStream {
    let stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
    let timeout = Some(Duration::from_secs(3));
    stream.set_read_timeout(timeout).unwrap();
    stream.set_write_timeout(timeout).unwrap();
    stream
}

fn handshake(port: u16) -> TcpStream {
    let mut stream = connect(port);
    stream.write_all(b"\0SP\0\x000\0\0").unwrap();
    let mut response = [0; 8];
    stream.read_exact(&mut response).unwrap();
    assert_eq!(&response, b"\0SP\0\x001\0\0");
    stream
}

fn try_read_lock(file: &File) -> io::Result<()> {
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_SH | libc::LOCK_NB) } != 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[test]
fn announcement_is_live_only_until_shutdown_and_idle_readers_are_joined() {
    let dir = Directory::new();
    let mut host = SdkHost::start(&dir.0, 0, 0).unwrap();
    let (master, alive) = host.ports();
    assert_ne!(master, alive);
    assert!(host.running());
    let mut record = File::open(dir.0.join("eye.ports")).unwrap();
    let mut bytes = Vec::new();
    record.read_to_end(&mut bytes).unwrap();
    let expected = [
        b"SRPORT01".as_slice(),
        &master.to_le_bytes(),
        &alive.to_le_bytes(),
    ]
    .concat();
    assert_eq!(bytes, expected);
    assert_eq!(
        try_read_lock(&record).unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );
    let mut readers = [handshake(master), handshake(alive)];
    // A full liveness reply exercises the accepted-worker paths before shutdown.
    let request = [5u64.to_be_bytes().as_slice(), b"\x80\0\0\x05a"].concat();
    readers[1].write_all(&request).unwrap();
    let mut reply = [0; 13];
    readers[1].read_exact(&mut reply).unwrap();
    assert_eq!(
        reply.as_slice(),
        &[5u64.to_be_bytes().as_slice(), b"\x80\0\0\x05\0"].concat()
    );
    readers[0].write_all(&[0, 1]).unwrap(); // Stalled in a partial SDK frame.
    host.shutdown().unwrap();
    assert!(!host.running());
    for mut stream in readers {
        assert_eq!(stream.read(&mut [0]).unwrap(), 0);
    }
    try_read_lock(&record).unwrap();
    host.shutdown().unwrap();
    let replacement = SdkHost::start(&dir.0, master, alive).unwrap();
    assert!(replacement.running());
}

#[test]
fn bind_and_publish_errors_roll_back_all_new_listeners() {
    let dir = Directory::new();
    let free = bind(0).unwrap();
    let taken = bind(0).unwrap();
    let master = free.port();
    let alive = taken.port();
    drop(free);
    let Err(error) = SdkHost::start(&dir.0, master, alive) else {
        panic!("occupied port accepted")
    };
    assert_eq!(error.kind(), io::ErrorKind::AddrInUse);
    assert!(!dir.0.join("eye.ports").exists());
    drop(taken);
    // A directory where the record should go forces announcement failure after
    // both TCP servers have been started.
    fs::create_dir(dir.0.join("eye.ports")).unwrap();
    assert!(SdkHost::start(&dir.0, master, alive).is_err());
    fs::remove_dir(dir.0.join("eye.ports")).unwrap();
    let host = SdkHost::start(&dir.0, master, alive).unwrap();
    assert_eq!(host.ports(), (master, alive));
}

#[test]
fn isolated_hosts_reserve_distinct_callbacks_and_release_ports_on_close() {
    let first_dir = Directory::new();
    let second_dir = Directory::new();
    let mut first = SdkHost::start(&first_dir.0, 0, 0).unwrap();
    let second = SdkHost::start(&second_dir.0, 0, 0).unwrap();
    let first_eye = first.callbacks.for_module(11);
    assert!((9000..10000).contains(&first_eye));
    assert_eq!(first.callbacks.for_module(11), first_eye);
    let second_eye = second.callbacks.for_module(11);
    assert!((9000..10000).contains(&second_eye));
    assert_ne!(first_eye, second_eye);
    // An unregistered module can't yield a subscription, even with a bound port.
    let mut client = connect(first_eye);
    assert_eq!(client.read(&mut [0]).unwrap(), 0);
    first.shutdown().unwrap();
    assert!(bind(first_eye).is_ok());
    assert_eq!(second.callbacks.for_module(11), second_eye);
}
