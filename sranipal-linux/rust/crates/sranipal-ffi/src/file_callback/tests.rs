use super::*;
use std::{
    io::{Read, Write},
    net::Shutdown,
    os::{fd::AsRawFd, unix::net::UnixStream},
    ptr,
    time::Duration,
};

unsafe extern "C" fn retired(_: *mut c_void, generation: *mut u64) -> i32 {
    generation.write(u64::MAX);
    0
}

#[test]
fn invalid_arguments_do_not_enter_the_stream() {
    let (_peer, server) = UnixStream::pair().unwrap();
    let dir = b"unused";
    let versions = [2, 1];
    let serve = |fd, dir, len, kind, versions, count, state| unsafe {
        srl_file_callback_serve(fd, dir, len, kind, versions, count, state, ptr::null_mut())
    };
    let fd = server.as_raw_fd();
    let state: Option<State> = Some(retired);
    assert_eq!(srl_file_callback_abi_version(), 1);
    assert_eq!(
        serve(-1, dir.as_ptr(), 6, 9, versions.as_ptr(), 2, state),
        1
    );
    assert_eq!(serve(fd, ptr::null(), 1, 11, ptr::null(), 0, state), 1);
    assert_eq!(serve(fd, dir.as_ptr(), 0, 11, ptr::null(), 0, state), 1);
    assert_eq!(
        serve(fd, dir.as_ptr(), usize::MAX, 11, ptr::null(), 0, state),
        1
    );
    assert_eq!(serve(fd, b"a\0b".as_ptr(), 3, 11, ptr::null(), 0, state), 1);
    assert_eq!(serve(fd, dir.as_ptr(), 6, 11, ptr::null(), 0, None), 1);
    assert_eq!(serve(fd, dir.as_ptr(), 6, 13, ptr::null(), 0, state), 1);
    assert_eq!(serve(fd, dir.as_ptr(), 6, 9, ptr::null(), 0, state), 1);
    assert_eq!(serve(fd, dir.as_ptr(), 6, 9, ptr::null(), 1, state), 1);
    assert_eq!(
        serve(fd, dir.as_ptr(), 6, 9, versions.as_ptr(), 3, state),
        1
    );
    assert_eq!(serve(fd, dir.as_ptr(), 6, 9, [1, 1].as_ptr(), 2, state), 1);
    assert_eq!(serve(fd, dir.as_ptr(), 6, 9, [0].as_ptr(), 1, state), 1);
}

#[test]
fn synchronous_callback_retires_and_reports_failures_without_consuming_fd() {
    unsafe extern "C" fn report(user: *mut c_void, generation: *mut u64) -> i32 {
        generation.write(123);
        *user.cast::<i32>()
    }
    for (mut response, expected) in [(0_i32, 0), (-1, 7), (3, 7)] {
        let (mut peer, mut server) = UnixStream::pair().unwrap();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        peer.write_all(b"\0SP\0\0\x21\0\0").unwrap();
        let root = b"unused\xff";
        let status = unsafe {
            srl_file_callback_serve(
                server.as_raw_fd(),
                root.as_ptr(),
                root.len(),
                11,
                ptr::null(),
                0,
                Some(report),
                ptr::from_mut(&mut response).cast(),
            )
        };
        assert_eq!(status, expected);
        server.write_all(b"end").unwrap();
        server.shutdown(Shutdown::Write).unwrap();
        let mut bytes = Vec::new();
        peer.read_to_end(&mut bytes).unwrap();
        assert!(bytes.ends_with(b"end"));
    }
}
