use super::*;
use std::{
    fs::{self, DirBuilder},
    os::unix::fs::DirBuilderExt,
    path::PathBuf,
    sync::atomic::{AtomicUsize, Ordering},
    thread,
};

struct Directory(PathBuf);
impl Directory {
    fn new() -> Self {
        static N: AtomicUsize = AtomicUsize::new(0);
        let p = std::env::temp_dir().join(format!(
            "srl-cal-server-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        DirBuilder::new().mode(0o700).create(&p).unwrap();
        Self(p)
    }
}
impl Drop for Directory {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

#[derive(Default)]
struct Device {
    commands: Vec<(i32, [f32; 3])>,
    pending: bool,
    active: bool,
    result: Option<CommandResult>,
    released: usize,
}

impl Control for Device {
    fn submit(&mut self, command: i32, point: [f32; 3]) -> Result<(), i32> {
        if self.result.is_some() || self.pending {
            return Err(BUSY);
        }
        self.commands.push((command, point));
        self.pending = true;
        Ok(())
    }
    fn can_release(&self) -> bool {
        !self.pending && !self.active
    }
    fn take_result(&mut self) -> Option<CommandResult> {
        self.result.take()
    }
    fn released(&mut self) {
        self.released += 1;
    }
}

fn packet(op: i32, handle: i32, cmd: i32, x: f32) -> [u8; 32] {
    let mut out = [0; 32];
    out[..8].copy_from_slice(b"SRCALIB1");
    for (i, word) in [op, handle, cmd].into_iter().enumerate() {
        out[8 + i * 4..12 + i * 4].copy_from_slice(&word.to_le_bytes());
    }
    out[20..24].copy_from_slice(&x.to_le_bytes());
    out
}

struct Fixture {
    root: Directory,
    server: Server,
    device: Device,
}
impl Fixture {
    fn new() -> Self {
        let root = Directory::new();
        let server = Server::bind(&root.0).unwrap();
        Self {
            root,
            server,
            device: Default::default(),
        }
    }
    fn remainder(&mut self, mut socket: UnixStream) -> Vec<u8> {
        let until = Instant::now() + Duration::from_secs(2);
        let mut buf = Vec::new();
        socket.set_nonblocking(true).unwrap();
        loop {
            assert!(Instant::now() < until, "socket produced no reply");
            self.server.service(&mut self.device).unwrap();
            let mut bytes = [0; 2048];
            match socket.read(&mut bytes) {
                Ok(0) => return buf,
                Ok(n) => buf.extend_from_slice(&bytes[..n]),
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(1))
                }
                Err(e) => panic!("socket read: {e}"),
            }
        }
    }
    fn start(&self, command: &[u8]) -> UnixStream {
        let mut s = UnixStream::connect(self.root.0.join(NAME)).unwrap();
        s.write_all(command).unwrap();
        s
    }
    fn exchange(&mut self, command: &[u8]) -> Vec<u8> {
        let socket = self.start(command);
        self.remainder(socket)
    }
    fn fields(&mut self, op: i32, handle: i32, cmd: i32) -> [i32; 5] {
        let bytes = self.exchange(&packet(op, handle, cmd, 1.25));
        assert_eq!(bytes.len(), 20);
        std::array::from_fn(|i| i32::from_le_bytes(bytes[4 * i..4 * i + 4].try_into().unwrap()))
    }
    fn acquire(&mut self) -> i32 {
        let reply = self.fields(1, 31, -7);
        assert_eq!(reply[0], 0);
        assert!(reply[1] > 0);
        reply[1]
    }
}

#[test]
fn both_result_views_and_handle_lifecycle_use_the_original_messages() {
    let mut f = Fixture::new();
    assert_eq!(f.fields(3, 5, 8)[0], -2);
    let h = f.acquire();
    assert_eq!(f.fields(1, 31, -7)[0], BUSY);
    assert_eq!(f.fields(12, 31, -7)[..2], [0, h]);
    assert_eq!(f.fields(12, 30, -7)[0], NO_DATA);
    assert_eq!(f.fields(12, 0, 0)[0], NO_DATA);
    assert_eq!(f.fields(2, h + 1, 0)[0], WRONG_HANDLE);
    assert_eq!(f.fields(3, h, 13)[0], INVALID);
    assert_eq!(f.fields(6, h, 2)[0], INVALID);
    assert_eq!(f.fields(4, h, 0)[0], NO_DATA);
    assert_eq!(f.fields(3, h, 7), [0, 1, -1, i32::MIN, 0]);
    assert_eq!(f.device.commands, [(7, [1.25, 0., 0.])]);
    assert_eq!(f.fields(3, h, 7)[0], BUSY);
    assert_eq!(f.fields(2, h, 0)[0], BUSY);
    f.device.pending = false;
    f.device.result = Some(CommandResult {
        raw: Some(u32::MAX),
        htc: Some(1026),
        outcome: 1,
        detail: Some("bad\nmetric😀".into()),
        followup: Some(11),
        stop_reported_inactive: false,
    });
    assert_eq!(f.fields(3, h, 9)[0], BUSY); // Unread device completion.
    let bytes = f.exchange(&packet(11, h, 0, 0.));
    assert_eq!(
        u16::from_le_bytes(bytes[20..22].try_into().unwrap()) as usize,
        bytes.len() - 22
    );
    assert_eq!(std::str::from_utf8(&bytes[22..]).unwrap(), "bad metric😀");
    assert_eq!(f.fields(13, h, 1)[0], BUSY);
    assert_eq!(f.fields(4, h, 0), [0, 1, -1, 1026, 1]);
    assert_eq!(f.fields(8, h, 0), [0, 1, 11, i32::MIN, 1]);
    assert_eq!(f.fields(5, h, 0), [0, 1, -1, 1026, 1]);
    assert_eq!(f.fields(4, h, 0)[0], NO_DATA);
    f.device.active = true;
    assert_eq!(f.fields(2, h, 0)[0], BUSY);
    f.device.active = false;
    assert_eq!(f.fields(2, h, 0)[0], 0);
    assert_eq!(f.device.released, 1);
    assert_eq!(f.fields(12, 31, -7)[0], NO_DATA);
    let next = f.acquire();
    assert_eq!(next, h + 1);
    assert_eq!(f.fields(3, h, 8)[0], WRONG_HANDLE);
    assert_eq!(f.fields(6, next, 1)[..2], [0, 2]);
    assert_eq!(f.device.commands.last().unwrap(), &(13, [1., 0., 0.]));
}

#[test]
fn fragmented_stalled_and_lost_calls_preserve_the_session_and_its_handle() {
    let mut f = Fixture::new();
    let a = packet(1, -3, 55, 0.);
    let mut first = f.start(&a[..5]);
    let _stalled = f.start(&a[..12]);
    f.server.service(&mut f.device).unwrap();
    assert_eq!(f.fields(12, -3, 55)[0], NO_DATA);
    let mut bad = a;
    bad[7] = 0;
    assert_eq!(f.exchange(&bad), Response::status(INVALID).bytes());
    first.write_all(&a[5..]).unwrap();
    f.server.service(&mut f.device).unwrap(); // Request submitted; response lost.
    drop(first);
    let handle = f.fields(12, -3, 55);
    assert!(handle[0] == 0 && handle[1] > 0);
    assert_eq!(f.fields(1, -3, 55)[0], BUSY);
    let no_client = f.start(&packet(3, handle[1], 12, 0.));
    drop(no_client);
    f.server.service(&mut f.device).unwrap();
    assert!(f.device.commands.is_empty());
    let replacement = Server::bind(&f.root.0);
    assert!(replacement.is_err());
    assert_eq!(f.fields(2, handle[1], 0)[0], 0);

    let root = f.root;
    drop(f.server);
    assert!(!root.0.join(NAME).exists());
    let mut next = Fixture {
        server: Server::bind(&root.0).unwrap(),
        root,
        device: Device::default(),
    };
    assert_eq!(next.fields(12, -3, 55)[0], NO_DATA);
    assert_eq!(next.acquire(), handle[1] + 1);
}

#[test]
fn invalid_or_exhausted_durable_counter_returns_an_error_without_issuing_a_handle() {
    let mut f = Fixture::new();
    fs::write(
        f.root.0.join("calibration-handles.sqlite3"),
        b"broken header",
    )
    .unwrap();
    assert_eq!(f.fields(1, 1, 2)[0], BUSY);
    assert_eq!(f.fields(12, 1, 2)[0], NO_DATA);
    assert_eq!(f.fields(3, 123, 8)[0], -2);
}
