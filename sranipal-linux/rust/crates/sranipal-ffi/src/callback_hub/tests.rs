use super::*;
use std::{
    io::{Read, Write},
    os::{fd::AsRawFd, unix::net::UnixStream},
    ptr,
    sync::mpsc,
    thread,
    time::Duration,
};

fn create(kind: i32) -> u64 {
    let mut handle = 0;
    assert_eq!(unsafe { srl_callback_create(kind, &mut handle) }, 0);
    assert_ne!(handle, 0);
    handle
}

#[test]
fn bounds_handles_and_result_ownership() {
    assert_eq!(srl_callback_abi_version(), 1);
    let mut output = u64::MAX;
    unsafe {
        assert_eq!(srl_callback_create(13, &mut output), 1);
        assert_eq!(output, u64::MAX);
        assert_eq!(srl_callback_create(11, ptr::null_mut()), 1);
        let handle = create(11);
        assert_eq!(srl_callback_publish(handle, ptr::null(), 4), 1);
        assert_eq!(srl_callback_publish(handle, ptr::null(), usize::MAX), 1);
        let mut fields = [const {
            SrlCallbackField {
                data: ptr::null(),
                len: 0,
            }
        }; 4];
        fields[1].len = 4;
        assert_eq!(srl_callback_publish(handle, fields.as_ptr(), 4), 1);
        fields[1].data = usize::MAX as *const u8;
        assert_eq!(srl_callback_publish(handle, fields.as_ptr(), 4), 1);
        fields[1].data = b"abcd".as_ptr();
        fields[1].len = 320_001;
        assert_eq!(srl_callback_publish(handle, fields.as_ptr(), 4), 1);
        assert_eq!(srl_callback_serve(handle, -1, None, ptr::null_mut()), 1);
        assert_eq!(srl_callback_invalidate(handle), 0);
        assert_eq!(srl_callback_close(handle), 0);
        assert_eq!(srl_callback_close(handle), 0);
        assert_eq!(srl_callback_invalidate(handle), 5);
        assert_eq!(srl_callback_publish(handle, fields.as_ptr(), 4), 5);
        let replacement = create(11);
        assert_ne!(handle, replacement);
        assert_eq!(srl_callback_close(replacement), 0);
    }
}

#[test]
fn close_wakes_native_serve_without_taking_the_socket() {
    let handle = create(9);
    let (mut peer, server) = UnixStream::pair().unwrap();
    peer.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
    // Keep the actual socket owned by this test; the native call only borrows it.
    let fd = server.as_raw_fd();
    let served =
        thread::spawn(move || unsafe { srl_callback_serve(handle, fd, None, ptr::null_mut()) });
    peer.write_all(b"\0SP\0\0!\0\0").unwrap();
    let mut ack = [0; 8];
    peer.read_exact(&mut ack).unwrap();
    assert_eq!(&ack, b"\0SP\0\0 \0\0");
    let (notify, done) = mpsc::channel();
    let closer = thread::spawn(move || notify.send(srl_callback_close(handle)).unwrap());
    let result = done.recv_timeout(Duration::from_secs(2));
    if result.is_err() {
        // Allow a bad implementation holding the handle-table lock to unwind.
        drop(peer);
        served.join().unwrap();
        closer.join().unwrap();
        panic!("close blocked behind a subscriber");
    }
    assert_eq!(result.unwrap(), 0);
    assert_eq!(served.join().unwrap(), 0);
    closer.join().unwrap();
    (&server).write_all(b"x").unwrap();
    let mut byte = [0];
    peer.read_exact(&mut byte).unwrap();
    assert_eq!(byte, [b'x']);
}
