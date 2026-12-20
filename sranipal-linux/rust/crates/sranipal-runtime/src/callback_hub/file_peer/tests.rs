use super::*;
use crate::{
    callback_hub::SUB,
    facial::{Batch, Sink, Versions},
    monotonic_ns,
    publication::Publisher,
};
use std::{
    fs,
    io::{Read, Write},
    os::{
        fd::{AsFd, AsRawFd},
        unix::net::UnixStream,
    },
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering::SeqCst},
        mpsc,
    },
    thread,
};

const LIMIT: Duration = Duration::from_secs(3);
const SIZE: usize = 320008;

struct Directory(PathBuf);

impl Directory {
    fn new() -> Self {
        Self(std::env::temp_dir().join(format!(
            "sranipal-file-peer-{}-{}",
            std::process::id(),
            monotonic_ns().unwrap()
        )))
    }

    fn cursor(&self) -> FileCallbackCursor {
        FileCallbackCursor::new(self.0.clone(), 9, &[2]).unwrap()
    }
}

impl Drop for Directory {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn publish(publisher: &mut Publisher) {
    publisher
        .publish(
            &Batch {
                sequence: 47,
                timestamp: -9,
                legacy: None,
                modern: Some([0.25; 60]),
                pixels: vec![0x55; 320000],
                raw: [0.; 30],
                expressions_active: true,
            },
            monotonic_ns().unwrap(),
        )
        .unwrap();
}

fn handshake_client(peer: &mut UnixStream) {
    peer.set_read_timeout(Some(LIMIT)).unwrap();
    peer.write_all(&SUB).unwrap();
    let mut hello = [0; 8];
    peer.read_exact(&mut hello).unwrap();
    assert_eq!(hello, PUB);
}

fn verify_camera(peer: &mut UnixStream) {
    let mut length = [0; 8];
    peer.read_exact(&mut length).unwrap();
    assert_eq!(u64::from_be_bytes(length), SIZE as u64);
    let mut bytes = vec![0; SIZE];
    peer.read_exact(&mut bytes).unwrap();
    assert!(bytes[..320000].iter().all(|&v| v == 0x55));
    assert_eq!(&bytes[320000..320004], &47i32.to_le_bytes());
    assert_eq!(&bytes[320004..], &(-9i32).to_le_bytes());
}

#[test]
fn readiness_change_during_read_retries_same_file_then_generation_change_reseeds() {
    let root = Directory::new();
    let mut publisher = Publisher::new(&root.0, Versions::V2, true).unwrap();
    let mut cursor = root.cursor();
    let (client, server) = UnixStream::pair().unwrap();
    let ready = AtomicBool::new(false);
    let alive = AtomicBool::new(true);
    let epoch = AtomicU64::new(7);
    let (paused, at_read) = mpsc::channel();
    thread::scope(|scope| {
        let mut client = client;
        let worker = scope.spawn(|| {
            let mut active_checks = 0;
            serve_file_callback(server.as_fd(), &mut cursor, || {
                let mut running = ready.load(SeqCst);
                if running {
                    active_checks += 1;
                    if active_checks == 2 {
                        // The cursor has read the file; return a paused producer
                        // before its first byte can be sent to the subscriber.
                        ready.store(false, SeqCst);
                        running = false;
                        paused.send(()).unwrap();
                    }
                }
                FileCallbackState {
                    alive: alive.load(SeqCst),
                    running,
                    generation: epoch.load(SeqCst),
                }
            })
        });
        handshake_client(&mut client);
        publish(&mut publisher);
        ready.store(true, SeqCst);
        at_read.recv_timeout(LIMIT).unwrap();
        assert_eq!(
            poll(client.as_fd(), libc::POLLIN, Duration::ZERO).unwrap(),
            0
        );
        ready.store(true, SeqCst);
        verify_camera(&mut client);
        epoch.store(8, SeqCst);
        verify_camera(&mut client);
        alive.store(false, SeqCst);
        worker.join().unwrap().unwrap();
    });
}

#[test]
fn partially_written_camera_packet_closes_on_generation_change() {
    let root = Directory::new();
    let mut publisher = Publisher::new(&root.0, Versions::V2, true).unwrap();
    let mut cursor = root.cursor();
    let (client, server) = UnixStream::pair().unwrap();
    let buffer: libc::c_int = 4096;
    assert_eq!(
        unsafe {
            libc::setsockopt(
                server.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_SNDBUF,
                std::ptr::from_ref(&buffer).cast(),
                size_of_val(&buffer) as libc::socklen_t,
            )
        },
        0
    );
    let epoch = AtomicU64::new(1);
    thread::scope(|scope| {
        let mut client = client;
        let epoch_ref = &epoch;
        let worker = scope.spawn(move || {
            serve_file_callback(server.as_fd(), &mut cursor, || FileCallbackState {
                alive: true,
                running: true,
                generation: epoch_ref.load(SeqCst),
            })
        });
        handshake_client(&mut client);
        publish(&mut publisher);
        let mut header = [0; 8];
        client.read_exact(&mut header).unwrap();
        assert_eq!(u64::from_be_bytes(header), SIZE as u64);
        epoch.store(2, SeqCst);
        worker.join().unwrap().unwrap();
        let mut remaining = Vec::new();
        client.read_to_end(&mut remaining).unwrap();
        assert!(remaining.len() < SIZE);
        assert!(remaining.iter().all(|&v| v == 0x55));
    });
}
