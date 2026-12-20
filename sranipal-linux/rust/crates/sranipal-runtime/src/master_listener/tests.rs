use super::*;
use std::{
    io::{Read, Write},
    net::Ipv4Addr,
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

const LIMIT: Duration = Duration::from_secs(3);

fn connect(listener: &MasterListener) -> TcpStream {
    let stream = TcpStream::connect((Ipv4Addr::LOCALHOST, listener.port())).unwrap();
    stream.set_read_timeout(Some(LIMIT)).unwrap();
    stream
}

#[test]
fn fixed_port_can_be_rebound_after_a_partial_start_or_stop() {
    let first = MasterListener::bind(0, 5).unwrap();
    let port = first.port();
    assert_ne!(port, 0);
    assert_eq!(
        first
            .state
            .lock()
            .unwrap()
            .socket
            .as_ref()
            .unwrap()
            .local_addr()
            .unwrap()
            .ip(),
        Ipv4Addr::LOCALHOST
    );
    assert_eq!(
        MasterListener::bind(port, 5).err().unwrap().kind(),
        io::ErrorKind::AddrInUse
    );
    first.stop();
    let rebound = MasterListener::bind(port, 5).unwrap();
    assert_eq!(rebound.port(), port);
    drop(rebound);
    assert!(MasterListener::bind(port, 5).is_ok());
    assert_eq!(
        MasterListener::bind(0, -1).err().unwrap().kind(),
        io::ErrorKind::InvalidInput
    );
}

#[test]
fn full_listener_closes_excess_clients_and_admits_again_after_release() {
    let listener = Arc::new(MasterListener::bind(0, 5).unwrap());
    let mut clients = Vec::new();
    let mut tokens_and_fds = Vec::new();
    for _ in 0..MAX_PEERS {
        clients.push(connect(&listener));
        tokens_and_fds.push(listener.accept().unwrap().unwrap());
    }
    let worker = {
        let listener = Arc::clone(&listener);
        thread::spawn(move || listener.accept().unwrap().unwrap())
    };
    for _ in 0..3 {
        let mut extra = connect(&listener);
        assert_eq!(extra.read(&mut [0; 1]).unwrap(), 0);
    }
    let (old, fd) = tokens_and_fds.remove(0);
    drop(fd);
    listener.release(old);
    let mut last = connect(&listener);
    let (new, fd) = worker.join().unwrap();
    assert_ne!(new, old);
    assert_eq!(
        unsafe { libc::fcntl(fd.as_raw_fd(), libc::F_GETFL) } & libc::O_NONBLOCK,
        0
    );
    assert_ne!(
        unsafe { libc::fcntl(fd.as_raw_fd(), libc::F_GETFD) } & libc::FD_CLOEXEC,
        0
    );
    listener.release(old);
    listener.stop();
    assert_eq!(last.read(&mut [0; 1]).unwrap(), 0);
}

#[test]
fn stop_wakes_pending_accepts_and_idle_peers_but_leaves_released_peers_alone() {
    let listener = Arc::new(MasterListener::bind(0, 5).unwrap());
    let mut detached_client = connect(&listener);
    let (detached_id, detached) = listener.accept().unwrap().unwrap();
    listener.release(detached_id);
    let mut detached = TcpStream::from(detached);
    let mut retained_client = connect(&listener);
    let (retained_id, retained) = listener.accept().unwrap().unwrap();
    let (tx, rx) = mpsc::channel();
    let workers: Vec<_> = (0..2)
        .map(|_| {
            let listener = Arc::clone(&listener);
            let tx = tx.clone();
            thread::spawn(move || tx.send(listener.accept().unwrap().is_none()).unwrap())
        })
        .collect();
    let deadline = Instant::now() + LIMIT;
    while Arc::strong_count(listener.state.lock().unwrap().socket.as_ref().unwrap()) != 3 {
        assert!(Instant::now() < deadline, "accepts did not start");
        thread::yield_now();
    }
    listener.stop();
    listener.stop();
    for worker in workers {
        assert!(rx.recv_timeout(LIMIT).unwrap());
        worker.join().unwrap();
    }
    assert!(listener.accept().unwrap().is_none());
    assert_eq!(retained_client.read(&mut [0; 1]).unwrap(), 0);
    assert_eq!(TcpStream::from(retained).read(&mut [0; 1]).unwrap(), 0);
    listener.release(retained_id);
    detached.write_all(b"ok").unwrap();
    let mut answer = [0; 2];
    detached_client.read_exact(&mut answer).unwrap();
    assert_eq!(&answer, b"ok");
    assert!(MasterListener::bind(listener.port(), 5).is_ok());
}
