//! Use a dedicated test process so resource limits and file descriptors are
//! independent of the runtime's concurrent publisher and listener unit tests.
use sranipal_runtime::master_listener::MasterListener;
use std::{
    fs::File,
    io::{self, Read},
    net::{Ipv4Addr, TcpStream},
    sync::{mpsc, Arc},
    thread,
    time::Duration,
};

const LIMIT: Duration = Duration::from_secs(3);

fn connect(listener: &MasterListener) -> TcpStream {
    let peer = TcpStream::connect((Ipv4Addr::LOCALHOST, listener.port())).unwrap();
    peer.set_read_timeout(Some(LIMIT)).unwrap();
    peer
}

#[test]
fn descriptor_pressure_is_retried_and_cancellable() {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    assert_eq!(
        unsafe { libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) },
        0
    );
    limit.rlim_cur = limit.rlim_cur.min(64);
    assert_eq!(unsafe { libc::setrlimit(libc::RLIMIT_NOFILE, &limit) }, 0);
    for stop in [false, true] {
        let listener = Arc::new(MasterListener::bind(0, 5).unwrap());
        let mut first = connect(&listener);
        let mut occupied = Vec::new();
        loop {
            match File::open("/dev/null") {
                Ok(fd) => occupied.push(fd),
                Err(error) => {
                    assert_eq!(error.raw_os_error(), Some(libc::EMFILE));
                    break;
                }
            }
        }
        let (tx, rx) = mpsc::channel();
        let worker = {
            let listener = listener.clone();
            thread::spawn(move || tx.send(listener.accept().unwrap()).unwrap())
        };
        // With no descriptor available the peer stays queued. After releasing
        // one fd, accept succeeds but duplicating the admission socket fails.
        first
            .set_read_timeout(Some(Duration::from_millis(80)))
            .unwrap();
        assert!(matches!(
            first.read(&mut [0]).unwrap_err().kind(),
            io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut
        ));
        assert!(occupied.pop().is_some());
        first.set_read_timeout(Some(LIMIT)).unwrap();
        assert_eq!(first.read(&mut [0]).unwrap(), 0);
        if stop {
            listener.stop();
            assert!(rx.recv_timeout(LIMIT).unwrap().is_none());
        } else {
            drop(occupied);
            let second = connect(&listener);
            let (token, fd) = rx.recv_timeout(LIMIT).unwrap().unwrap();
            assert_eq!(
                TcpStream::from(fd).peer_addr().unwrap(),
                second.local_addr().unwrap()
            );
            listener.release(token);
        }
        worker.join().unwrap();
    }
}
