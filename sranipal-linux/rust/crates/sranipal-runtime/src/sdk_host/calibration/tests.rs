use super::*;
use crate::local_endpoint::Endpoint;
use crate::sdk_host::tests::Directory;
use std::{
    io::{Read, Write},
    os::unix::net::{UnixListener, UnixStream},
    thread,
};

fn read_request(listener: &UnixListener) -> (UnixStream, [u8; 32]) {
    let (mut peer, _) = listener.accept().unwrap();
    let mut request = [0; 32];
    peer.read_exact(&mut request).unwrap();
    assert_eq!(&request[..8], b"SRCALIB1");
    (peer, request)
}

#[test]
fn missing_initial_response_is_recovered_by_lookup_only() {
    let root = Directory::new();
    let (_owner, listener) = Endpoint::bind(&root.0, "eye-calibration.sock").unwrap();
    listener.set_nonblocking(false).unwrap();
    let server = thread::spawn(move || {
        let (peer, first) = read_request(&listener);
        assert_eq!(first[8..12], 1u32.to_le_bytes());
        assert_ne!(first[12..20], [0; 8]);
        drop(peer);
        let (mut peer, second) = read_request(&listener);
        assert_eq!(second[8..12], 12u32.to_le_bytes());
        assert_eq!(first[12..], second[12..]);
        let mut response = [0; 20];
        response[4..8].copy_from_slice(&124i32.to_le_bytes());
        peer.write_all(&response).unwrap();
    });
    assert_eq!(acquire(&root.0), Ok(124));
    server.join().unwrap();
}

#[test]
fn lost_mutation_response_leaves_the_command_unrepeated() {
    let root = Directory::new();
    let (_owner, listener) = Endpoint::bind(&root.0, "eye-calibration.sock").unwrap();
    listener.set_nonblocking(false).unwrap();
    let result = thread::scope(|scope| {
        let caller = scope.spawn(|| {
            forward(
                &root.0,
                8,
                ControlOperation::SetCalibration {
                    handle: 73,
                    point: None,
                },
            )
        });
        let (peer, request) = read_request(&listener);
        assert_eq!(request[8..12], 3u32.to_le_bytes());
        assert_eq!(request[12..16], 73i32.to_le_bytes());
        assert_eq!(request[16..20], 8i32.to_le_bytes());
        drop(peer);
        caller.join().unwrap()
    });
    assert_eq!(result, (NO_DATA, ControlReply::Empty));
    listener.set_nonblocking(true).unwrap();
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );
}
