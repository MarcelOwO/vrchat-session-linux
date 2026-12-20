use super::*;
use std::{
    io::{Read, Write},
    net::Shutdown,
    os::{fd::AsRawFd, unix::net::UnixStream},
    ptr,
};

const REQ: &[u8] = b"\0SP\0\x00\x30\0\0";
const REP: &[u8] = b"\0SP\0\x00\x31\0\0";
const TIMEOUT_NS: i64 = 1_000_000_000;

fn client_pair() -> (UnixStream, UnixStream) {
    let (client, original) = UnixStream::pair().unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    (client, original)
}

fn open() -> (UnixStream, UnixStream, u64) {
    let (mut client, original) = client_pair();
    client.write_all(REQ).unwrap();
    let mut handle = 0;
    assert_eq!(
        unsafe { srl_master_peer_open(original.as_raw_fd(), TIMEOUT_NS, &mut handle) },
        0
    );
    let mut hello = [0; 8];
    client.read_exact(&mut hello).unwrap();
    assert_eq!(hello, REP);
    assert_ne!(handle, 0);
    (client, original, handle)
}

fn send(client: &mut UnixStream, id: [u8; 4], body: &[u8]) {
    client
        .write_all(&(4 + body.len() as u64).to_be_bytes())
        .unwrap();
    client.write_all(&id).unwrap();
    client.write_all(body).unwrap();
}

fn assert_reply(client: &mut UnixStream, id: [u8; 4], body: &[u8]) {
    let mut size = [0; 8];
    client.read_exact(&mut size).unwrap();
    assert_eq!(u64::from_be_bytes(size), 4 + body.len() as u64);
    let mut identity = [0; 4];
    client.read_exact(&mut identity).unwrap();
    assert_eq!(identity, id);
    let mut data = vec![0; body.len()];
    client.read_exact(&mut data).unwrap();
    assert_eq!(data, body);
}

#[test]
fn consecutive_requests_keep_their_ids_and_publish_borrowed_payloads() {
    let (mut client, mut original, handle) = open();
    let mut packet = SrlMasterPacket {
        data: ptr::null(),
        len: 0,
    };
    unsafe {
        for (id, body, reply) in [
            (
                [0xff, 0x12, 0, 0x34],
                &b"fourteen bytes"[..],
                &b"\0a\0b"[..],
            ),
            ([0x80, 0xfe, 0, 0xff], &b"second payload"[..], &[][..]),
        ] {
            send(&mut client, id, body);
            assert_eq!(srl_master_peer_next(handle, &mut packet), 0);
            assert_eq!(slice::from_raw_parts(packet.data, packet.len), body);
            assert_eq!(srl_master_peer_next(handle, &mut packet), 1);
            assert_eq!(srl_master_peer_reply(handle, ptr::null(), 1), 1);
            assert_eq!(srl_master_peer_reply(handle, packet.data, packet.len), 1);
            let data = if reply.is_empty() {
                ptr::null()
            } else {
                reply.as_ptr()
            };
            assert_eq!(srl_master_peer_reply(handle, data, reply.len()), 0);
            assert_reply(&mut client, id, reply);
            assert_eq!(srl_master_peer_reply(handle, ptr::null(), 0), 1);
        }
        client.shutdown(Shutdown::Write).unwrap();
        packet = SrlMasterPacket {
            data: ptr::null(),
            len: usize::MAX,
        };
        assert_eq!(srl_master_peer_next(handle, &mut packet), 2);
        assert!(packet.data.is_null());
        assert_eq!(packet.len, usize::MAX);
        assert_eq!(srl_master_peer_close(handle), 0);
        assert_eq!(srl_master_peer_close(handle), 0);
        assert_eq!(srl_master_peer_next(handle, &mut packet), 5);
    }
    original.write_all(b"x").unwrap();
    let mut byte = [0; 1];
    client.read_exact(&mut byte).unwrap();
    assert_eq!(byte, *b"x");
}

#[test]
fn an_open_handle_owns_a_duplicate_and_truncation_does_not_publish_a_view() {
    let (mut client, original, handle) = open();
    drop(original);
    client.write_all(&[0; 3]).unwrap();
    client.shutdown(Shutdown::Write).unwrap();
    let mut result = SrlMasterPacket {
        data: ptr::null(),
        len: 99,
    };
    assert_eq!(unsafe { srl_master_peer_next(handle, &mut result) }, 9);
    assert!(result.data.is_null());
    assert_eq!(result.len, 99);
    assert_eq!(srl_master_peer_close(handle), 0);
}

#[test]
fn invalid_open_handshakes_and_timeouts_do_not_create_handles() {
    assert_eq!(srl_master_transport_abi_version(), 1);
    let (mut client, original) = client_pair();
    let fd = original.as_raw_fd();
    let mut sentinel = u64::MAX;
    unsafe {
        assert_eq!(srl_master_peer_open(-1, TIMEOUT_NS, &mut sentinel), 1);
        assert_eq!(srl_master_peer_open(fd, -2, &mut sentinel), 1);
        assert_eq!(srl_master_peer_open(fd, TIMEOUT_NS, ptr::null_mut()), 1);
        assert_eq!(srl_master_peer_open(fd, 0, &mut sentinel), 10);
        assert_eq!(srl_master_peer_open(fd, 5_000_000, &mut sentinel), 7);
        client.write_all(b"short").unwrap();
        client.shutdown(Shutdown::Write).unwrap();
        assert_eq!(srl_master_peer_open(fd, TIMEOUT_NS, &mut sentinel), 6);
        assert_eq!(srl_master_serve_alive(-1, -1), 1);
    }
    assert_eq!(sentinel, u64::MAX);
    assert_eq!(io_status(io::Error::from_raw_os_error(104)), -104);
}

#[test]
fn alive_replies_to_each_probe_and_leaves_original_owned_by_the_caller() {
    let (mut client, mut original) = client_pair();
    client.write_all(REQ).unwrap();
    let ids = [[0x80, 1, 2, 0], [0xff, 0, 0, 0xff]];
    send(&mut client, ids[0], &[]);
    send(&mut client, ids[1], b"opaque\0probe");
    client.shutdown(Shutdown::Write).unwrap();
    assert_eq!(
        unsafe { srl_master_serve_alive(original.as_raw_fd(), -1) },
        0
    );
    let mut hello = [0; 8];
    client.read_exact(&mut hello).unwrap();
    assert_eq!(hello, REP);
    for id in ids {
        assert_reply(&mut client, id, &[0]);
    }
    original.write_all(b"z").unwrap();
    let mut byte = [0; 1];
    client.read_exact(&mut byte).unwrap();
    assert_eq!(byte, *b"z");
}
