use super::*;
use std::{
    io::{Error, ErrorKind, Read, Write},
    net::{Ipv4Addr, TcpStream},
    os::fd::FromRawFd,
    ptr,
    sync::Arc,
    thread,
    time::{Duration, Instant},
};

fn bind() -> (u64, u16) {
    let (mut handle, mut port) = (0, 0);
    assert_eq!(
        unsafe { srl_master_listener_bind(0, 5, &mut handle, &mut port) },
        0
    );
    assert_ne!(handle, 0);
    assert_ne!(port, 0);
    (handle, port)
}

fn connect(handle: u64, port: u16) -> (TcpStream, TcpStream, u64) {
    let client = TcpStream::connect((Ipv4Addr::LOCALHOST, port)).unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let (mut fd, mut token) = (-1, 0);
    assert_eq!(
        unsafe { srl_master_listener_accept(handle, &mut token, &mut fd) },
        0
    );
    assert!(fd >= 0 && token != 0);
    (client, unsafe { TcpStream::from_raw_fd(fd) }, token)
}

#[test]
fn failed_bind_and_accept_preserve_outputs_and_expose_address_in_use() {
    assert_eq!(srl_master_listener_abi_version(), 1);
    let (handle, port) = bind();
    let (mut id, mut bound, mut fd) = (u64::MAX, u16::MAX, -8);
    let id_ptr = ptr::addr_of_mut!(id);
    unsafe {
        assert_eq!(srl_master_listener_bind(0, 5, id_ptr, ptr::null_mut()), 1);
        assert_eq!(srl_master_listener_bind(0, 5, id_ptr, id_ptr.cast()), 1);
        let code = srl_master_listener_bind(port, 5, id_ptr, &mut bound);
        assert!(code < 0);
        assert_eq!(Error::from_raw_os_error(-code).kind(), ErrorKind::AddrInUse);
        assert_eq!(srl_master_listener_accept(handle, id_ptr, id_ptr.cast()), 1);
        assert_eq!(srl_master_listener_accept(0, id_ptr, &mut fd), 5);
    }
    assert_eq!((id, bound, fd), (u64::MAX, u16::MAX, -8));
    assert_eq!(srl_master_listener_close(handle), 0);
}

#[test]
fn release_forgets_only_the_selected_peer_and_stop_interrupts_the_other() {
    let (handle, port) = bind();
    let (mut first, mut first_handler, first_token) = connect(handle, port);
    let (mut second, second_handler, second_token) = connect(handle, port);
    assert_ne!(first_token, second_token);
    assert_eq!(srl_master_listener_release(handle, first_token), 0);
    assert_eq!(srl_master_listener_release(handle, first_token), 0);
    assert_eq!(srl_master_listener_stop(handle), 0);
    assert_eq!(srl_master_listener_stop(handle), 0);
    let mut byte = [0; 1];
    assert_eq!(second.read(&mut byte).unwrap(), 0);
    first_handler.write_all(b"q").unwrap();
    first.read_exact(&mut byte).unwrap();
    assert_eq!(byte, *b"q");
    let (mut token, mut fd) = (41, 55);
    assert_eq!(
        unsafe { srl_master_listener_accept(handle, &mut token, &mut fd) },
        2
    );
    assert_eq!((token, fd), (41, 55));
    assert_eq!(srl_master_listener_release(handle, second_token), 0);
    assert_eq!(srl_master_listener_close(handle), 0);
    assert_eq!(srl_master_listener_close(handle), 0);
    assert_eq!(srl_master_listener_stop(handle), 5);
    // The caller still owns both accepted descriptors.
    drop((first_handler, second_handler));
}

#[test]
fn close_wakes_a_blocked_accept_after_handle_lookup() {
    let (handle, _) = bind();
    let observed = LISTENERS.get(handle).unwrap();
    let worker = thread::spawn(move || {
        let (mut token, mut fd) = (88, 9);
        let status = unsafe { srl_master_listener_accept(handle, &mut token, &mut fd) };
        (status, token, fd)
    });
    let deadline = Instant::now() + Duration::from_secs(3);
    while Arc::strong_count(&observed) < 3 {
        assert!(
            Instant::now() < deadline,
            "accept did not obtain its listener"
        );
        thread::yield_now();
    }
    assert_eq!(srl_master_listener_close(handle), 0);
    assert_eq!(worker.join().unwrap(), (2, 88, 9));
}
