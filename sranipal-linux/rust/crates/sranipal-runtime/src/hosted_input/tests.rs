use super::*;
use std::{
    fs,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};
static DIRS: AtomicU64 = AtomicU64::new(0);
struct Dir(PathBuf);
impl Dir {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!(
            "sr-input-{}-{}",
            std::process::id(),
            DIRS.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        Self(root)
    }
}
impl Drop for Dir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn connect(dir: &Dir) -> UnixStream {
    let sock = UnixStream::connect(dir.0.join(NAME)).unwrap();
    sock.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
    sock
}
fn wait(f: impl Fn() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(3);
    while !f() {
        assert!(Instant::now() < deadline, "timed out in test");
        thread::sleep(Duration::from_millis(2));
    }
}
fn batch() -> Batch {
    Batch {
        sequence: 9,
        timestamp: -3,
        legacy: None,
        modern: None,
        pixels: vec![37; IMAGE_BYTES],
        raw: std::array::from_fn(|i| i as f32 / 32.),
        expressions_active: false,
    }
}
#[test]
fn python_wire_model_hash_and_ordered_fields() {
    let dir = Dir::new();
    let mut server = FacialInputServer::start(&dir.0, "fixture").unwrap();
    let b = batch();
    server.publish(&b, 600, 0).unwrap();
    let mut client = connect(&dir);
    let hello = handshake();
    assert_eq!(
        &hello[8..40],
        &[
            237, 213, 178, 121, 178, 178, 90, 173, 182, 107, 108, 45, 39, 178, 15, 145, 252, 88, 7,
            107, 191, 96, 57, 9, 160, 18, 46, 98, 93, 43, 191, 86
        ]
    );
    for chunk in hello.chunks(7) {
        client.write_all(chunk).unwrap();
    }
    let mut echo = [0; 48];
    client.read_exact(&mut echo).unwrap();
    assert_eq!(echo, hello);
    wait(|| server.snapshot()["clients"] == 1);
    let generation = server.next_generation().unwrap();
    assert!(!server.publish(&b, 700, 0).unwrap());
    assert!(server.publish(&b, 701, generation).unwrap());
    let mut packet = vec![0; 4 + PAYLOAD_SIZE];
    client.read_exact(&mut packet).unwrap();
    assert_eq!(&packet[..4], &320196u32.to_le_bytes());
    assert_eq!(&packet[4..20], &server.producer);
    assert_eq!(&packet[20..52], &Sha256::digest(b"fixture")[..]);
    assert_eq!(&packet[52..60], &1u64.to_le_bytes());
    assert_eq!(&packet[60..68], &2u64.to_le_bytes());
    assert_eq!(&packet[68..72], &(-3i32).to_le_bytes());
    assert_eq!(&packet[72..80], &701u64.to_le_bytes());
    assert_eq!(&packet[80..320080], &b.pixels);
    for (value, actual) in b.raw.iter().zip(packet[320080..].as_chunks::<4>().0) {
        assert_eq!(actual, &value.to_le_bytes());
    }
    wait(|| server.snapshot()["sent"] == 1);
    let report = server.snapshot();
    assert_eq!(report["stale_generation_inputs"], 1);
    assert_eq!(report["published"], 2);
    drop(client);
    wait(|| server.snapshot()["peer_count"] == 0);
    server.close().unwrap();
    assert!(!dir.0.join(NAME).exists());
    assert!(server.publish(&b, 1000, 1).is_err());
    assert!(server.next_generation().is_err());
}
#[test]
fn facial_output_invalidation_notifies_subscriber_and_reuses_endpoint_after_reopen() {
    use crate::facial::{Sink, Versions};
    use crate::publication::{FacialOutputs, Publisher};

    let dir = Dir::new();
    let files = Publisher::new(&dir.0, Versions::Both, true).unwrap();
    let mut outputs = FacialOutputs::new(files, &dir.0, "same camera", true).unwrap();
    outputs.begin_generation().unwrap();
    let handshake_client = || {
        let mut client = connect(&dir);
        client.write_all(&handshake()).unwrap();
        let mut hello = [0; 48];
        client.read_exact(&mut hello).unwrap();
        assert_eq!(hello, handshake());
        client
    };
    let mut b = batch();
    b.legacy = Some([0.; 27]);
    b.modern = Some([0.; 60]);
    let mut first = handshake_client();
    wait(|| outputs.hosted_status().unwrap()["server"]["clients"] == 1);
    let mut packet = vec![0; 4 + PAYLOAD_SIZE];
    outputs.publish(&b, 100).unwrap();
    first.read_exact(&mut packet).unwrap();
    let producer_and_source = packet[4..52].to_vec();
    assert_eq!(&packet[52..60], &1u64.to_le_bytes());

    outputs.invalidate().unwrap();
    assert_eq!(first.read(&mut [0]).unwrap(), 0);
    assert!(!dir.0.join("lip.frame").exists());
    let mut second = handshake_client();
    wait(|| outputs.hosted_status().unwrap()["server"]["clients"] == 1);
    outputs.invalidate().unwrap(); // Reopen retries must not disconnect the waiting receiver.
    outputs.begin_generation().unwrap();
    b.pixels.fill(81);
    outputs.publish(&b, 200).unwrap();
    second.read_exact(&mut packet).unwrap();
    assert_eq!(&packet[4..52], producer_and_source.as_slice());
    assert_eq!(&packet[52..60], &2u64.to_le_bytes());
    assert_eq!(&packet[80..320080], b.pixels.as_slice());
    assert_eq!(
        outputs.hosted_status().unwrap()["server"]["transport_errors"],
        0
    );
}
#[test]
fn bounded_queues_drop_oldest_and_generation_discards_pending() {
    let dir = Dir::new();
    let mut server = FacialInputServer::start(&dir.0, "fixture").unwrap();
    let (a, _) = UnixStream::pair().unwrap();
    server.shared.lock().peers.insert(
        99,
        Peer {
            socket: a,
            ready: true,
            pending: Default::default(),
        },
    );
    let mut b = batch();
    for i in 1..=5 {
        b.pixels[0] = i;
        server.publish(&b, 100, 0).unwrap();
    }
    {
        let s = server.shared.lock();
        let q = &s.peers[&99].pending;
        assert_eq!(q.len(), 2);
        assert_eq!(q[0][80], 4);
        assert_eq!(q[1][80], 5);
        assert_eq!(s.stats.queue_drops, 3);
    }
    server.next_generation().unwrap();
    assert_eq!(server.snapshot()["generation_drops"], 2);
    b.raw[0] = f32::NAN;
    assert!(server.publish(&b, 100, 1).is_err());
    assert_eq!(server.snapshot()["index"], 5);
    b.raw[0] = 0.5;
    assert!(server.publish(&b, 105, 1).unwrap());
    server.retire_generation();
    server.retire_generation();
    assert_eq!(server.snapshot()["generation_drops"], 3);
    assert!(!server.publish(&b, 106, 1).unwrap());
    assert_eq!(server.snapshot()["index"], 6);
}
#[test]
fn lock_excludes_other_producers_and_preserves_replacement() {
    let dir = Dir::new();
    let path = dir.0.join(NAME);
    let mut server = FacialInputServer::start(&dir.0, "first").unwrap();
    assert!(FacialInputServer::start(&dir.0, "second").is_err());
    fs::remove_file(&path).unwrap();
    fs::write(&path, b"replacement").unwrap();
    server.close().unwrap();
    assert!(FacialInputServer::start(&dir.0, "second").is_err());
    assert_eq!(fs::read(path).unwrap(), b"replacement");
}
#[test]
fn only_recorded_stale_socket_can_be_reclaimed() {
    let dir = Dir::new();
    let path = dir.0.join(NAME);
    drop(UnixListener::bind(&path).unwrap());
    assert!(FacialInputServer::start(&dir.0, "test").is_err());
    let meta = fs::symlink_metadata(&path).unwrap();
    let ns = i128::from(meta.ctime()) * 1_000_000_000 + i128::from(meta.ctime_nsec());
    fs::write(
        dir.0.join(".facial-input.sock.lock"),
        format!("{} {} {ns}\n", meta.dev(), meta.ino()),
    )
    .unwrap();
    let server = FacialInputServer::start(&dir.0, "test").unwrap();
    assert_eq!(
        fs::metadata(&path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    drop(server);
    assert!(!path.exists());
}
#[test]
fn handshake_rejects_mismatch_or_partial_timeout_and_limits_peers() {
    let dir = Dir::new();
    let mut server = FacialInputServer::start(&dir.0, "test").unwrap();
    let mut wrong = connect(&dir);
    wrong.write_all(&[0; 48]).unwrap();
    assert_eq!(wrong.read(&mut [0]).unwrap(), 0);
    wait(|| server.snapshot()["transport_errors"] == 1);
    let peers: Vec<_> = (0..4).map(|_| connect(&dir)).collect();
    wait(|| server.snapshot()["peer_count"] == 4);
    let mut extra = connect(&dir);
    assert_eq!(extra.read(&mut [0]).unwrap(), 0);
    assert_eq!(server.snapshot()["rejected_clients"], 1);
    wait(|| server.snapshot()["peer_count"] == 0);
    drop(peers);
    let _idle = connect(&dir);
    wait(|| server.snapshot()["peer_count"] == 1);
    server.close().unwrap();
    assert_eq!(server.snapshot()["peer_count"], 0);
}

#[test]
fn stalled_subscriber_does_not_block_healthy_subscriber() {
    let dir = Dir::new();
    let mut server = FacialInputServer::start(&dir.0, "test").unwrap();
    let mut clients = Vec::new();
    for _ in 0..2 {
        let mut client = connect(&dir);
        client.write_all(&handshake()).unwrap();
        let mut hello = [0; 48];
        client.read_exact(&mut hello).unwrap();
        clients.push(client);
    }
    wait(|| server.snapshot()["clients"] == 2);
    // One client never drains its socket. Synchronously consume the other at
    // every publication and require an uninterrupted sequence at that reader.
    let mut healthy = clients.pop().unwrap();
    let mut packet = vec![0; 4 + PAYLOAD_SIZE];
    let batch = batch();
    for index in 1u64..=48 {
        server.publish(&batch, index, 0).unwrap();
        healthy.read_exact(&mut packet).unwrap();
        assert_eq!(&packet[60..68], &index.to_le_bytes());
    }
    wait(|| server.snapshot()["peer_count"] == 1);
    let snapshot = server.snapshot();
    assert!(snapshot["queue_drops"].as_u64().unwrap() > 0);
    assert_eq!(snapshot["transport_errors"], 1);
    server.publish(&batch, 49, 0).unwrap();
    healthy.read_exact(&mut packet).unwrap();
    assert_eq!(&packet[60..68], &49u64.to_le_bytes());
}
