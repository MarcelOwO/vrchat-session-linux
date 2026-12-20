//! File-backed HID inventory and an injected hidraw kernel for runtime integration tests.
use sranipal_hid::sys::{self, Kernel};
use std::{
    collections::VecDeque,
    ffi::CStr,
    fs, io,
    os::unix::fs::symlink,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

pub(super) const STATUS: &[u8] = &[6, 0, 0xff, 9, 1, 0xa1, 1, 0xc0];
pub(crate) fn install_status(root: &Path, node: &str, port: &str) -> Mock {
    Mock::new(install(root, node, port, STATUS))
}
pub(super) fn install(root: &Path, node: &str, port: &str, descriptor: &[u8]) -> PathBuf {
    let usb = root.join("devices").join(port);
    let report = usb.join(node);
    fs::create_dir_all(&report).unwrap();
    for (attr, value) in [
        ("idVendor", "0bb4"),
        ("idProduct", "0309"),
        ("product", "VIVE Pro\n"),
    ] {
        fs::write(usb.join(attr), value).unwrap();
    }
    fs::write(report.join("uevent"), b"HID_ID=0003:00000BB4:00000309\n").unwrap();
    fs::write(report.join("report_descriptor"), descriptor).unwrap();
    let class = root.join("class/hidraw").join(node);
    fs::create_dir_all(&class).unwrap();
    symlink(&report, class.join("device")).unwrap();
    report
}

pub(super) struct State {
    pub(super) opens: Vec<String>,
    pub(super) resolves: Vec<PathBuf>,
    pub(super) closes: u32,
    pub(super) fd_target: PathBuf,
    pub(super) descriptor: Vec<u8>,
    serial: Vec<u8>,
    serial_reads: u32,
    pub(super) open_errno: Option<i32>,
    pub(super) feature_errno: Option<i32>,
    pub(super) close_errno: Option<i32>,
    pub(super) features: Vec<Vec<u8>>,
    pub(super) readouts: VecDeque<Vec<u8>>,
}
#[derive(Clone)]
pub(crate) struct Mock(pub(super) Arc<Mutex<State>>, Instant);
impl Mock {
    pub(super) fn new(target: PathBuf) -> Self {
        Self(
            Arc::new(Mutex::new(State {
                opens: vec![],
                resolves: vec![],
                closes: 0,
                fd_target: target,
                descriptor: STATUS.into(),
                serial: b"vive-hid".to_vec(),
                serial_reads: 0,
                open_errno: None,
                feature_errno: None,
                close_errno: None,
                features: vec![],
                readouts: VecDeque::new(),
            })),
            Instant::now(),
        )
    }
}
impl Kernel for Mock {
    fn open(&mut self, path: &CStr, writable: bool) -> io::Result<i32> {
        assert!(writable);
        let mut state = self.0.lock().unwrap();
        state.opens.push(path.to_str().unwrap().into());
        state
            .open_errno
            .map_or(Ok(21), |n| Err(io::Error::from_raw_os_error(n)))
    }
    fn device_number(&mut self, fd: i32) -> io::Result<(bool, u32, u32)> {
        assert_eq!(fd, 21);
        Ok((true, 240, 27))
    }
    fn ioctl(&mut self, _: i32, cmd: u64, bytes: &mut [u8]) -> io::Result<usize> {
        let mut state = self.0.lock().unwrap();
        match cmd {
            sys::INFO => bytes.copy_from_slice(&[3, 0, 0, 0, 0xb4, 0x0b, 9, 3]),
            sys::DESCRIPTOR_SIZE => {
                bytes.copy_from_slice(&(state.descriptor.len() as u32).to_le_bytes())
            }
            sys::DESCRIPTOR => {
                bytes[4..4 + state.descriptor.len()].copy_from_slice(&state.descriptor)
            }
            sys::SERIAL => {
                state.serial_reads += 1;
                let count = state.serial.len();
                bytes[..count].copy_from_slice(&state.serial);
                bytes[count] = 0;
                return Ok(count + 1);
            }
            sys::FEATURE => {
                state.features.push(bytes.to_vec());
                return state
                    .feature_errno
                    .map_or(Ok(64), |n| Err(io::Error::from_raw_os_error(n)));
            }
            _ => panic!("unexpected HID ioctl {cmd}"),
        }
        Ok(0)
    }
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf> {
        let mut state = self.0.lock().unwrap();
        state.resolves.push(path.into());
        Ok(state.fd_target.clone())
    }
    fn text(&mut self, path: &Path) -> io::Result<String> {
        assert!(path.starts_with(self.0.lock().unwrap().fd_target.parent().unwrap()));
        fs::read_to_string(path)
    }
    fn now(&self) -> io::Result<f64> {
        Ok(self.1.elapsed().as_secs_f64())
    }
    fn wait(&mut self, _: i32, _: f64) -> io::Result<bool> {
        thread::sleep(Duration::from_millis(1));
        Ok(!self.0.lock().unwrap().readouts.is_empty())
    }
    fn read(&mut self, _: i32, data: &mut [u8]) -> io::Result<usize> {
        let bytes = self.0.lock().unwrap().readouts.pop_front().unwrap();
        data[..bytes.len()].copy_from_slice(&bytes);
        Ok(bytes.len())
    }
    fn close(&mut self, fd: i32) -> io::Result<()> {
        assert_eq!(fd, 21);
        let mut state = self.0.lock().unwrap();
        state.closes += 1;
        state
            .close_errno
            .map_or(Ok(()), |n| Err(io::Error::from_raw_os_error(n)))
    }
}

impl Mock {
    pub(crate) fn push_report(&self, bytes: Vec<u8>) {
        self.0.lock().unwrap().readouts.push_back(bytes);
    }
    pub(crate) fn set_serial(&self, serial: &[u8]) {
        self.0.lock().unwrap().serial = serial.into();
    }
    pub(crate) fn serial_reads(&self) -> u32 {
        self.0.lock().unwrap().serial_reads
    }
    pub(crate) fn opened_nodes(&self) -> Vec<String> {
        self.0.lock().unwrap().opens.clone()
    }
    pub(crate) fn set_open_error(&self, errno: Option<i32>) {
        self.0.lock().unwrap().open_errno = errno;
    }
    pub(crate) fn feature_reports(&self) -> Vec<Vec<u8>> {
        self.0.lock().unwrap().features.clone()
    }
    pub(crate) fn closes(&self) -> u32 {
        self.0.lock().unwrap().closes
    }
}
