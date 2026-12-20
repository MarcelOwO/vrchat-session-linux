use super::*;
use std::{io::Write, net::Shutdown, os::fd::AsFd, os::unix::net::UnixStream, sync::mpsc, thread};

const WAIT: Option<Duration> = Some(Duration::from_secs(3));
const ID1: [u8; 4] = [0x80, 0, 0, 1];
const ID2: [u8; 4] = [0xff, 7, 0x80, 0x55];

fn frame(id: [u8; 4], body: &[u8]) -> Vec<u8> {
    [(body.len() as u64 + 4).to_be_bytes().as_slice(), &id, body].concat()
}

fn assert_read(reader: &mut UnixStream, expected: &[u8]) {
    let mut data = vec![0; expected.len()];
    reader.read_exact(&mut data).unwrap();
    assert_eq!(data, expected);
}

fn pair() -> (UnixStream, UnixStream) {
    let (server, client) = UnixStream::pair().unwrap();
    client.set_read_timeout(WAIT).unwrap();
    client.set_write_timeout(WAIT).unwrap();
    (server, client)
}

#[test]
fn pipelined_frames_preserve_order_and_identity_when_original_descriptor_closes() {
    let (server, mut client) = pair();
    client
        .write_all(&[REQ.as_slice(), &frame(ID1, &[1; 14]), &frame(ID2, &[2; 15])].concat())
        .unwrap();
    client.shutdown(Shutdown::Write).unwrap();
    let mut peer = MasterPeer::accept(server.as_fd(), WAIT).unwrap();
    drop(server);
    assert_read(&mut client, &REP);
    assert!(peer.reply(&[]).is_err());
    assert_eq!(peer.read_request().unwrap(), Some(&[1u8; 14][..]));
    assert!(peer.read_request().is_err());
    peer.reply(b"first").unwrap();
    assert_eq!(peer.read_request().unwrap(), Some(&[2u8; 15][..]));
    peer.reply(b"").unwrap();
    assert!(peer.read_request().unwrap().is_none());
    assert!(peer.read_request().unwrap().is_none());
    assert!(peer.reply(b"late").is_err());
    assert_read(&mut client, &frame(ID1, b"first"));
    assert_read(&mut client, &frame(ID2, b""));
}

#[test]
fn alive_accepts_empty_and_fragmented_probes_and_discards_larger_payloads() {
    let (server, mut client) = pair();
    let worker = thread::spawn(move || serve_alive(server.as_fd(), WAIT));
    for byte in REQ {
        client.write_all(&[byte]).unwrap();
    }
    assert_read(&mut client, &REP);
    client.write_all(&frame(ID1, &[])).unwrap();
    let large = frame(ID2, &[42; 40_000]);
    for chunk in large.chunks(73) {
        client.write_all(chunk).unwrap();
    }
    client.shutdown(Shutdown::Write).unwrap();
    assert_read(&mut client, &frame(ID1, &[0]));
    assert_read(&mut client, &frame(ID2, &[0]));
    worker.join().unwrap().unwrap();
}

#[test]
fn rejected_frames_and_truncation_are_terminal() {
    let largest = MAX_BODY as u64 + 4;
    let cases = [
        (vec![0; 7], io::ErrorKind::UnexpectedEof),
        (17u64.to_be_bytes().to_vec(), io::ErrorKind::InvalidData),
        (
            (largest + 1).to_be_bytes().to_vec(),
            io::ErrorKind::InvalidData,
        ),
        (u64::MAX.to_be_bytes().to_vec(), io::ErrorKind::InvalidData),
        (frame([0; 4], &[0; 14]), io::ErrorKind::InvalidData),
        // Length/truncation is checked before interpreting the identity.
        (
            frame([0; 4], &[0; 14])[..16].to_vec(),
            io::ErrorKind::UnexpectedEof,
        ),
    ];
    for (wire, error) in cases {
        let (server, mut client) = pair();
        client.write_all(&REQ).unwrap();
        client.write_all(&wire).unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        let mut peer = MasterPeer::accept(server.as_fd(), WAIT).unwrap();
        assert_eq!(peer.read_request().unwrap_err().kind(), error);
        assert!(peer.read_request().is_err());
        assert!(peer.reply(b"unrelated").is_err());
        drop(peer);
        drop(server);
        assert_read(&mut client, &REP);
        assert_eq!(client.read(&mut [0]).unwrap(), 0);
    }
}

fn limit_send_buffer(server: &UnixStream) {
    let capacity: libc::c_int = 4096;
    assert_eq!(
        unsafe {
            libc::setsockopt(
                server.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_SNDBUF,
                (&capacity as *const libc::c_int).cast(),
                std::mem::size_of_val(&capacity) as libc::socklen_t,
            )
        },
        0
    );
}

#[test]
fn fragmented_transfer_resumes_after_each_partial_write() {
    let (server, mut client) = pair();
    limit_send_buffer(&server);
    server.set_nonblocking(true).unwrap();
    let pattern: Vec<u8> = (0..320_000).map(|i| (i % 251) as u8).collect();
    let expected = pattern.clone();
    let worker = thread::spawn(move || {
        let mut peer = MasterPeer::accept(server.as_fd(), WAIT).unwrap();
        assert!(unsafe { libc::fcntl(server.as_raw_fd(), libc::F_GETFL) } & libc::O_NONBLOCK != 0);
        assert_eq!(peer.read_request().unwrap(), Some(&[0xaa; 14][..]));
        peer.reply(&pattern).unwrap();
    });
    client.write_all(&REQ).unwrap();
    assert_read(&mut client, &REP);
    for chunk in frame(ID2, &[0xaa; 14]).chunks(2) {
        client.write_all(chunk).unwrap();
    }
    assert_read(&mut client, &frame(ID2, &expected));
    worker.join().unwrap();
}

#[test]
fn stalled_reply_times_out_or_can_be_interrupted_by_the_original_owner() {
    let large = vec![1; 320_000];
    let (server, mut client) = pair();
    limit_send_buffer(&server);
    client.write_all(&REQ).unwrap();
    client.write_all(&frame(ID1, &[0; 14])).unwrap();
    let mut peer = MasterPeer::accept(server.as_fd(), Some(Duration::from_millis(30))).unwrap();
    assert!(peer.read_request().unwrap().is_some());
    assert_eq!(
        peer.reply(&large).unwrap_err().kind(),
        io::ErrorKind::TimedOut
    );
    assert!(peer.reply(&[]).is_err());

    let (server, mut client) = pair();
    limit_send_buffer(&server);
    client.write_all(&REQ).unwrap();
    client.write_all(&frame(ID2, &[0; 14])).unwrap();
    let mut peer = MasterPeer::accept(server.as_fd(), None).unwrap();
    assert!(peer.read_request().unwrap().is_some());
    assert_read(&mut client, &REP);
    let (tx, rx) = mpsc::channel();
    let worker = thread::spawn(move || {
        tx.send(peer.reply(&large).unwrap_err().kind()).unwrap();
    });
    assert_read(&mut client, &(320_004u64.to_be_bytes()));
    server.shutdown(Shutdown::Both).unwrap();
    assert_eq!(
        rx.recv_timeout(WAIT.unwrap()).unwrap(),
        io::ErrorKind::BrokenPipe
    );
    worker.join().unwrap();
}

#[test]
fn handshake_errors_timeout_and_owner_shutdown_interrupt_reads() {
    for hello in [&[][..], &REQ[..7], &[0; 8]] {
        let (server, mut client) = pair();
        client.write_all(hello).unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        assert_eq!(
            MasterPeer::accept(server.as_fd(), WAIT)
                .err()
                .unwrap()
                .kind(),
            io::ErrorKind::InvalidData
        );
    }
    let (server, mut client) = pair();
    assert_eq!(
        MasterPeer::accept(server.as_fd(), Some(Duration::ZERO))
            .err()
            .unwrap()
            .kind(),
        io::ErrorKind::WouldBlock
    );
    assert_eq!(
        MasterPeer::accept(server.as_fd(), Some(Duration::from_millis(10)))
            .err()
            .unwrap()
            .kind(),
        io::ErrorKind::TimedOut
    );
    assert_eq!(
        unsafe { libc::fcntl(server.as_raw_fd(), libc::F_GETFL) } & libc::O_NONBLOCK,
        0
    );
    client.write_all(&REQ).unwrap();
    let mut peer = MasterPeer::accept(server.as_fd(), None).unwrap();
    assert_read(&mut client, &REP);
    let (tx, rx) = mpsc::channel();
    let worker = thread::spawn(move || {
        tx.send(peer.read_request().unwrap().is_none()).unwrap();
    });
    server.shutdown(Shutdown::Both).unwrap();
    assert!(rx.recv_timeout(WAIT.unwrap()).unwrap());
    worker.join().unwrap();
}
