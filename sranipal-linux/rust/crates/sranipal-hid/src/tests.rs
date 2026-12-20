use super::*;
use std::{
    collections::{HashMap, VecDeque},
    ffi::CStr,
    path::PathBuf,
    sync::{Arc, Mutex},
};
const DESC: &[u8] = &[
    6, 0, 255, 9, 1, 0xa1, 1, 0x85, 4, 0x75, 8, 0x95, 63, 0xb1, 2, 0xc0,
];
struct Fake {
    now: f64,
    opens: Vec<bool>,
    closed: usize,
    open_error: Option<i32>,
    close_error: Option<i32>,
    info: [u8; 8],
    character: bool,
    descriptor: Vec<u8>,
    descriptor_size: Option<u32>,
    serial: Vec<u8>,
    serial_size: Option<usize>,
    ioctl_errors: HashMap<u64, i32>,
    feature_result: usize,
    features: Vec<Vec<u8>>,
    commands: Vec<u64>,
    waits: VecDeque<std::result::Result<bool, i32>>,
    reads: VecDeque<std::result::Result<Vec<u8>, i32>>,
    timeouts: Vec<f64>,
    resolved: PathBuf,
    resolved_from: Vec<PathBuf>,
    resolve_error: Option<i32>,
    text_error: Option<i32>,
    vendor: String,
    product_id: String,
    product: String,
}
impl Default for Fake {
    fn default() -> Self {
        Self {
            now: 1.0,
            opens: Vec::new(),
            closed: 0,
            open_error: None,
            close_error: None,
            info: [3, 0, 0, 0, 0xb4, 0x0b, 9, 3],
            character: true,
            descriptor: DESC.to_vec(),
            descriptor_size: None,
            serial: b"unit-A\0".to_vec(),
            serial_size: None,
            ioctl_errors: HashMap::new(),
            feature_result: 64,
            features: Vec::new(),
            commands: Vec::new(),
            waits: VecDeque::new(),
            reads: VecDeque::new(),
            timeouts: Vec::new(),
            resolved: PathBuf::from("/sys/devices/1-2.3/1-2.3:1.0/hid"),
            resolved_from: Vec::new(),
            resolve_error: None,
            text_error: None,
            vendor: "0BB4\n".into(),
            product_id: "0309\n".into(),
            product: "VIVE Pro\n".into(),
        }
    }
}
#[derive(Clone, Default)]
struct Mock(Arc<Mutex<Fake>>);
fn err(n: i32) -> io::Error {
    io::Error::from_raw_os_error(n)
}
impl Kernel for Mock {
    fn open(&mut self, _: &CStr, writable: bool) -> io::Result<i32> {
        let mut s = self.0.lock().unwrap();
        s.opens.push(writable);
        s.open_error.map_or(Ok(17), |e| Err(err(e)))
    }
    fn device_number(&mut self, _: i32) -> io::Result<(bool, u32, u32)> {
        Ok((self.0.lock().unwrap().character, 240, 7))
    }
    fn ioctl(&mut self, _: i32, command: u64, data: &mut [u8]) -> io::Result<usize> {
        let mut s = self.0.lock().unwrap();
        s.commands.push(command);
        if let Some(e) = s.ioctl_errors.get(&command) {
            return Err(err(*e));
        }
        match command {
            sys::INFO => {
                data.copy_from_slice(&s.info);
                Ok(0)
            }
            sys::DESCRIPTOR_SIZE => {
                data.copy_from_slice(
                    &s.descriptor_size
                        .unwrap_or(s.descriptor.len() as u32)
                        .to_le_bytes(),
                );
                Ok(0)
            }
            sys::DESCRIPTOR => {
                assert_eq!(
                    u32::from_le_bytes(data[..4].try_into().unwrap()) as usize,
                    s.descriptor.len()
                );
                data[4..4 + s.descriptor.len()].copy_from_slice(&s.descriptor);
                Ok(0)
            }
            sys::SERIAL => {
                data[..s.serial.len()].copy_from_slice(&s.serial);
                Ok(s.serial_size.unwrap_or(s.serial.len()))
            }
            sys::FEATURE => {
                s.features.push(data.to_vec());
                Ok(s.feature_result)
            }
            _ => panic!("unexpected ioctl"),
        }
    }
    fn wait(&mut self, _: i32, timeout: f64) -> io::Result<bool> {
        let mut s = self.0.lock().unwrap();
        s.timeouts.push(timeout);
        s.now += 0.01;
        s.waits
            .pop_front()
            .unwrap_or(Ok(!s.reads.is_empty()))
            .map_err(err)
    }
    fn read(&mut self, _: i32, data: &mut [u8]) -> io::Result<usize> {
        let mut s = self.0.lock().unwrap();
        match s.reads.pop_front().unwrap_or(Err(libc::EAGAIN)) {
            Ok(v) => {
                data[..v.len()].copy_from_slice(&v);
                Ok(v.len())
            }
            Err(e) => Err(err(e)),
        }
    }
    fn now(&self) -> io::Result<f64> {
        Ok(self.0.lock().unwrap().now)
    }
    fn resolve(&mut self, path: &Path) -> io::Result<PathBuf> {
        let mut s = self.0.lock().unwrap();
        s.resolved_from.push(path.into());
        s.resolve_error
            .map_or_else(|| Ok(s.resolved.clone()), |e| Err(err(e)))
    }
    fn text(&mut self, path: &Path) -> io::Result<String> {
        let s = self.0.lock().unwrap();
        if let Some(e) = s.text_error {
            return Err(err(e));
        }
        Ok(if path.ends_with("idVendor") {
            s.vendor.clone()
        } else if path.ends_with("idProduct") {
            s.product_id.clone()
        } else {
            assert!(path.ends_with("product"));
            s.product.clone()
        })
    }
    fn close(&mut self, _: i32) -> io::Result<()> {
        let mut s = self.0.lock().unwrap();
        s.closed += 1;
        s.close_error.map_or(Ok(()), |e| Err(err(e)))
    }
}
fn open(m: &Mock, writable: bool) -> Device<Mock> {
    Device::open(m.clone(), "/dev/hidraw7", writable).unwrap()
}
#[test]
fn worker_uses_driver_and_transfers_or_borrows_exact_owner() {
    use crate::worker::{DeviceTransport, State, Worker};
    use std::time::{Duration, Instant};
    for own in [false, true] {
        let m = Mock::default();
        let device = Arc::new(Mutex::new(Some(open(&m, true))));
        let transport = DeviceTransport::from_shared(device.clone(), own).unwrap();
        assert_eq!(device.lock().unwrap().is_none(), own);
        if own {
            assert!(DeviceTransport::from_shared(device.clone(), false).is_err());
        }
        let mut report = vec![0; 64];
        report[..3].copy_from_slice(&[3, 0xd0, 0x2c]);
        report[61] = 1;
        {
            let mut fake = m.0.lock().unwrap();
            fake.reads.extend([Ok(report.clone()), Err(libc::ENODEV)]);
        }
        let worker = Worker::new(transport, b"unit-A", true, own).unwrap();
        worker.start().unwrap();
        let end = Instant::now() + Duration::from_secs(1);
        while !worker.snapshot().done {
            assert!(Instant::now() < end);
            std::thread::yield_now();
        }
        worker.stop(Duration::from_secs(1)).unwrap();
        assert_eq!(worker.snapshot().state, State::Failed);
        assert_eq!(worker.check().unwrap_err().kind, Kind::Disconnected);
        {
            let fake = m.0.lock().unwrap();
            assert_eq!(
                fake.features,
                vec![
                    hid::status_request().to_vec(),
                    hid::keepalive(b"unit-A", &report).unwrap().to_vec()
                ]
            );
            assert_eq!(fake.closed, usize::from(own));
        }
        if let Some(mut d) = device.lock().unwrap().take() {
            d.close().unwrap();
        }
        drop(worker);
        assert_eq!(m.0.lock().unwrap().closed, 1);
    }
}
#[test]
fn rejects_identity_without_writes_and_closes_acquisition() {
    for case in 0..4 {
        let m = Mock::default();
        {
            let mut s = m.0.lock().unwrap();
            match case {
                0 => s.character = false,
                1 => s.info[0] = 4,
                2 => s.info[4] = 0,
                _ => {
                    s.ioctl_errors.insert(sys::INFO, libc::ENODEV);
                }
            }
        }
        let error = Device::open(m.clone(), "/dev/hidraw7", true).err().unwrap();
        assert_eq!(
            error.kind,
            if case == 3 {
                Kind::Disconnected
            } else {
                Kind::Invalid
            }
        );
        let s = m.0.lock().unwrap();
        assert_eq!(s.closed, 1);
        assert!(s.features.is_empty());
    }
    for path in ["/dev/null", "/dev/hidraw", "/dev/hidraw7/", "/dev/hidraw-1"] {
        let m = Mock::default();
        assert!(Device::open(m.clone(), path, false).is_err());
        assert!(m.0.lock().unwrap().opens.is_empty());
    }
}
#[test]
fn read_only_close_and_missing_node() {
    let m = Mock::default();
    let mut d = open(&m, false);
    assert_eq!(
        d.send_feature(&hid::status_request()).unwrap_err().kind,
        Kind::Permission
    );
    assert!(m.0.lock().unwrap().features.is_empty());
    m.0.lock().unwrap().close_error = Some(libc::EINTR);
    assert_eq!(d.close().unwrap_err().errno, libc::EINTR);
    d.close().unwrap();
    drop(d);
    assert_eq!(m.0.lock().unwrap().closed, 1);
    for e in [libc::ENOENT, libc::ENODEV, libc::ENXIO, libc::ESHUTDOWN] {
        let m = Mock::default();
        m.0.lock().unwrap().open_error = Some(e);
        assert_eq!(
            Device::open(m.clone(), "/dev/hidraw7", true)
                .err()
                .unwrap()
                .kind,
            Kind::Disconnected
        );
        assert_eq!(m.0.lock().unwrap().closed, 0);
    }
}
#[test]
fn descriptor_and_serial_validation() {
    let m = Mock::default();
    let mut d = open(&m, false);
    assert_eq!(d.descriptor().unwrap(), DESC);
    d.require_status_usage().unwrap();
    d.require_tracking_status_report().unwrap();
    assert_eq!(d.serial().unwrap(), b"unit-A");
    for size in [0, 4097, u32::MAX] {
        m.0.lock().unwrap().descriptor_size = Some(size);
        assert_eq!(d.descriptor().unwrap_err().kind, Kind::Invalid);
    }
    for serial in [&b""[..], b"a", b"a b\0", b"a\0b\0", b"\xff\0", b"a\n\0"] {
        m.0.lock().unwrap().serial = serial.to_vec();
        assert_eq!(d.serial().unwrap_err().kind, Kind::Invalid);
    }
    {
        let mut s = m.0.lock().unwrap();
        s.serial = b"a\0".to_vec();
        s.serial_size = Some(257);
    }
    assert!(d.serial().is_err());
    {
        let mut s = m.0.lock().unwrap();
        s.ioctl_errors.insert(sys::SERIAL, libc::ENODEV);
    }
    assert_eq!(d.serial().unwrap_err().kind, Kind::Disconnected);
}
#[test]
fn opened_descriptor_checks_actual_feature_ownership() {
    let m = Mock::default();
    let mut d = open(&m, false);
    m.0.lock().unwrap().descriptor[4] = 2;
    assert!(d.require_status_usage().is_err());
    assert!(d.require_tracking_status_report().is_err());
    {
        let mut s = m.0.lock().unwrap();
        s.descriptor = DESC.to_vec();
        s.descriptor[14] = 3;
    }
    d.require_status_usage().unwrap();
    assert!(d.require_tracking_status_report().is_err());
}
#[test]
fn physical_port_uses_opened_device_number_and_nearest_usb_ancestor() {
    let m = Mock::default();
    let mut d = open(&m, false);
    d.require_port("1-2.3", Path::new("/fixture")).unwrap();
    assert_eq!(
        m.0.lock().unwrap().resolved_from[0],
        PathBuf::from("/fixture/dev/char/240:7/device")
    );
    assert_eq!(
        d.require_port("1-2.4", Path::new("/fixture"))
            .unwrap_err()
            .kind,
        Kind::Invalid
    );
    m.0.lock().unwrap().resolved = PathBuf::from("/devices/1-2.3/1-9/iface");
    assert!(d.require_port("1-2.3", Path::new("/fixture")).is_err());
    m.0.lock().unwrap().text_error = Some(libc::ENOENT);
    assert_eq!(
        d.require_port("1-2.3", Path::new("/fixture"))
            .unwrap_err()
            .kind,
        Kind::Disconnected
    );
    m.0.lock().unwrap().resolve_error = Some(libc::ENOENT);
    assert_eq!(
        d.require_port("1-2.3", Path::new("/fixture"))
            .unwrap_err()
            .kind,
        Kind::Disconnected
    );
}
#[test]
fn read_retries_only_interruptions_with_original_deadline() {
    let m = Mock::default();
    let mut d = open(&m, false);
    {
        let mut s = m.0.lock().unwrap();
        s.waits.push_back(Err(libc::EINTR));
        s.reads
            .extend([Err(libc::EAGAIN), Err(libc::EINTR), Ok(vec![1, 2, 3])]);
    }
    assert_eq!(d.read(2.0).unwrap(), Some(vec![1, 2, 3]));
    {
        let s = m.0.lock().unwrap();
        assert_eq!(s.timeouts.len(), 4);
        assert!(s.timeouts.windows(2).all(|t| t[1] < t[0]));
    }
    assert_eq!(d.read(1.0), Ok(None));
    assert_eq!(d.read(2.0), Ok(None));
    for failure in [
        Ok(Vec::new()),
        Err(libc::ENODEV),
        Err(libc::ENXIO),
        Err(libc::ESHUTDOWN),
    ] {
        m.0.lock().unwrap().reads.push_back(failure);
        assert_eq!(d.read(2.0).unwrap_err().kind, Kind::Disconnected);
    }
    assert_eq!(d.read(f64::NAN).unwrap_err().kind, Kind::Invalid);
}
#[test]
fn feature_error_is_never_retried_or_reclassified_as_input_loss() {
    let m = Mock::default();
    let mut d = open(&m, true);
    let report = hid::tracking_status(1);
    d.send_feature(&report).unwrap();
    assert_eq!(m.0.lock().unwrap().features, vec![report.to_vec()]);
    for e in [libc::EINTR, libc::EAGAIN, libc::ENODEV, libc::ESHUTDOWN] {
        m.0.lock().unwrap().ioctl_errors.insert(sys::FEATURE, e);
        let before = m.0.lock().unwrap().commands.len();
        let error = d.send_feature(&report).unwrap_err();
        assert_eq!((error.kind, error.errno), (Kind::Io, e));
        assert_eq!(m.0.lock().unwrap().commands.len(), before + 1);
    }
    m.0.lock().unwrap().ioctl_errors.clear();
    for n in [0, 63, 65] {
        m.0.lock().unwrap().feature_result = n;
        assert_eq!(d.send_feature(&report).unwrap_err().errno, libc::EIO);
    }
    for bad in [&report[..63], &[0; 64][..]] {
        let before = m.0.lock().unwrap().commands.len();
        assert!(d.send_feature(bad).is_err());
        assert_eq!(m.0.lock().unwrap().commands.len(), before);
    }
}
#[test]
fn kernel_rejects_wrong_ioctl_sizes_before_syscall() {
    let mut k = sys::System;
    assert_eq!(
        k.ioctl(-1, sys::FEATURE, &mut [0; 63])
            .unwrap_err()
            .raw_os_error(),
        Some(libc::EINVAL)
    );
    assert_eq!(
        k.ioctl(-1, 123, &mut [0; 64]).unwrap_err().raw_os_error(),
        Some(libc::EINVAL)
    );
}
