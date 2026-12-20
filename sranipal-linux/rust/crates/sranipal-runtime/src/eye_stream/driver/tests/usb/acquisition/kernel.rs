use super::*;
use std::ffi::{c_void, CStr};

#[derive(Clone, Copy, Default, Eq, PartialEq, Debug)]
pub(super) enum Fault {
    #[default]
    None,
    OpenErr(i32),
    WrongPort,
    BusyClaim,
    InfoRefused,
    InfoTimeout,
    OpenTimeout,
    CloseTimeout,
    UnplugAfterInput,
    MalformedInfo,
    LegacyClock,
    AccessRequired,
}

#[derive(Debug, Default)]
pub(super) struct Audit {
    pub(super) cadence: Option<super::cadence::Schedule>,
    pub(super) calibration: Option<super::calibration::SimulatedDevice>,
    pub(super) opens: Vec<String>,
    pub(super) closes: u32,
    pub(super) operations: Vec<u64>,
    pub(super) controls: Vec<(u8, u8)>,
    pub(super) bulk_requests: Vec<(u32, u32)>,
}

pub(super) struct Tracker {
    pub(super) usb: Usb,
    pub(super) fault: Fault,
    pub(super) audit: Arc<Mutex<Audit>>,
}

// SAFETY: queued URBs belong to the existing test kernel. Control data is copied
// synchronously within the kernel-provided buffer, without retaining its pointer.
unsafe impl Kernel for Tracker {
    fn open(&mut self, node: &CStr) -> io::Result<i32> {
        self.audit
            .lock()
            .unwrap()
            .opens
            .push(node.to_str().unwrap().into());
        if let Fault::OpenErr(errno) = self.fault {
            return Err(io::Error::from_raw_os_error(errno));
        }
        self.usb.open(node)
    }
    fn usb_node(&mut self, fd: i32) -> io::Result<bool> {
        self.usb.usb_node(fd)
    }
    fn descriptor(&mut self, fd: i32) -> io::Result<Vec<u8>> {
        self.usb.descriptor(fd)
    }
    fn now(&self) -> io::Result<f64> {
        self.usb.now()
    }
    fn now_us(&self) -> io::Result<u64> {
        self.usb.now_us()
    }
    fn poll(&mut self, fd: i32, timeout: u32) -> io::Result<i16> {
        if self.fault == Fault::UnplugAfterInput && self.usb.fragments.is_empty() {
            return Ok(libc::POLLHUP);
        }
        if self.usb.fragments.is_empty() {
            if let Some(peer) = &mut self.audit.lock().unwrap().calibration {
                if let Some(bytes) = peer.next_transfer()? {
                    self.usb.fragments.push_back(bytes);
                }
            }
        }
        if let Some(schedule) = self.audit.lock().unwrap().cadence.as_mut() {
            if !schedule.ready(self.usb.fragments.len(), timeout) {
                return Ok(0);
            }
        }
        self.usb.poll(fd, timeout)
    }
    fn close(&mut self, fd: i32) -> io::Result<()> {
        self.audit.lock().unwrap().closes += 1;
        self.usb.close(fd)
    }
    unsafe fn ioctl(&mut self, fd: i32, op: u64, arg: *mut c_void) -> io::Result<i32> {
        self.audit.lock().unwrap().operations.push(op);
        if op == abi::CONNECTION {
            let mut record = [0u8; 24];
            record[0] = 24;
            record[4] = 2;
            let audit = self.audit.lock().unwrap();
            let node = Path::new(audit.opens.last().unwrap());
            let devnum = node
                .file_name()
                .unwrap()
                .to_str()
                .unwrap()
                .parse::<u32>()
                .unwrap();
            record[8..12].copy_from_slice(&devnum.to_ne_bytes());
            record[16..19].copy_from_slice(&[
                2,
                3,
                if self.fault == Fault::WrongPort { 9 } else { 4 },
            ]);
            std::ptr::copy_nonoverlapping(record.as_ptr(), arg.cast(), record.len());
            return Ok(0);
        }
        if matches!(op, abi::CLAIM | abi::RELEASE) {
            assert_eq!(*arg.cast::<u32>(), 0);
        }
        if op == abi::CLAIM && self.fault == Fault::BusyClaim {
            return Err(io::Error::from_raw_os_error(libc::EBUSY));
        }
        if op == abi::BULK {
            let bulk = &*arg.cast::<abi::Bulk>();
            if bulk.endpoint == 0x05 {
                let bytes =
                    std::slice::from_raw_parts(bulk.data.cast::<u8>(), bulk.length as usize);
                if let Some(msg) = bytes.get(8..).and_then(|body| Message::decode(body).ok()) {
                    let mut audit = self.audit.lock().unwrap();
                    audit.bulk_requests.push((msg.words[1], msg.words[3]));
                    if let Some(peer) = &mut audit.calibration {
                        if self.usb.writes.is_empty() {
                            peer.request(&msg)?;
                            if msg.words[3] == 1230 {
                                self.usb.channel_controls.push_back((0x42, 0));
                            }
                            return Ok(bulk.length as i32);
                        }
                    }
                }
            }
        }
        if op != abi::CONTROL {
            return self.usb.ioctl(fd, op, arg);
        }
        let c = &*arg.cast::<abi::Control>();
        self.audit.lock().unwrap().controls.push((c.typ, c.request));
        assert_eq!(c.index, 0);
        if (c.typ, c.request) == (0xc1, 0x46) {
            if let Some(schedule) = &self.audit.lock().unwrap().cadence {
                assert_eq!((c.value, c.length), (1, 8));
                let clock = schedule.device_time_us().to_le_bytes();
                std::ptr::copy_nonoverlapping(clock.as_ptr(), c.data.cast(), clock.len());
                return Ok(8);
            }
        }
        match (c.typ, c.request) {
            (0x41, 0x41 | 0x42)
                if (c.request == 0x41 && self.fault == Fault::OpenTimeout)
                    || (c.request == 0x42 && self.fault == Fault::CloseTimeout) =>
            {
                assert_eq!(
                    self.usb.channel_controls.pop_front(),
                    Some((c.request, c.value))
                );
                Err(io::Error::from_raw_os_error(libc::ETIMEDOUT))
            }
            (0x41, 0x30) | (0x41, 0x45) => {
                let (length, value, marks): (_, _, &[usize]) = if c.request == 0x30 {
                    (24, 0, &[0, 8, 12])
                } else {
                    (22, 1, &[4])
                };
                assert_eq!((c.length, c.value), (length, value));
                let mut expected = vec![0; length as usize];
                for &mark in marks {
                    expected[mark] = if mark == 12 { 4 } else { 1 };
                }
                assert_eq!(
                    std::slice::from_raw_parts(c.data.cast::<u8>(), length as usize),
                    expected
                );
                Ok(length.into())
            }
            (0xc1, 0x30) => {
                assert_eq!((c.length, c.value), (512, 0));
                if self.fault == Fault::InfoRefused {
                    return Err(io::Error::from_raw_os_error(libc::EPIPE));
                }
                if self.fault == Fault::InfoTimeout {
                    return Err(io::Error::from_raw_os_error(libc::ETIMEDOUT));
                }
                let properties = b"/hw/platformtype=VR4U2P2\n/fw/fwversion=2.41.0-942e3e4\n";
                let mut body = vec![0; 20];
                body.extend((properties.len() as u32).to_le_bytes());
                body.extend(properties);
                if self.fault == Fault::MalformedInfo {
                    body.pop();
                }
                std::ptr::copy_nonoverlapping(body.as_ptr(), c.data.cast(), body.len());
                Ok(body.len() as i32)
            }
            (0xc1, 0x46) if self.fault == Fault::LegacyClock => {
                Err(io::Error::from_raw_os_error(libc::EPIPE))
            }
            (0xc1, 0x45) => {
                assert_eq!((c.length, c.value), (22, 1));
                let mut reply = [0u8; 22];
                reply[16..20].copy_from_slice(&900_000u32.to_le_bytes());
                std::ptr::copy_nonoverlapping(reply.as_ptr(), c.data.cast(), reply.len());
                Ok(22)
            }
            _ => self.usb.ioctl(fd, op, arg),
        }
    }
}
