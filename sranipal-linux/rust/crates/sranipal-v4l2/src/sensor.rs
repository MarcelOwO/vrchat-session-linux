//! Native UVC control sequencing, sharing the capture owner's fd and mutex.
use super::{error, sys::Kernel, Device, Error, Kind, Result, State};
use sranipal_core::uvc::{self, PropertyIo};
impl From<uvc::Error> for Error {
    fn from(_: uvc::Error) -> Self {
        error(Kind::Invalid)
    }
}
#[derive(Clone, Debug)]
pub(super) struct Binding {
    unit: u8,
    length: usize,
    release_pending: bool,
    final_disable_pending: bool,
    start_stop_pending: bool,
    enable_only_pending: bool,
}
#[derive(Clone, Debug, Default)]
pub struct Diagnostics {
    pub managed: bool,
    pub unit: u32,
    pub length: u32,
    pub registers_done: u32,
    pub operation: u32,
    pub argument: u32,
    pub error_operation: u32,
    pub error_argument: u32,
    pub packing: Option<bool>,
    pub start: Option<uvc::Exchange>,
    pub error: Option<Error>,
    pub cleanup_error: Option<Error>,
    pub queries: u64,
    pub waits: u64,
}
struct Client<'a, K: Kernel> {
    kernel: &'a mut K,
    fd: i32,
    unit: u8,
    diagnostics: &'a mut Diagnostics,
}
impl<K: Kernel> Client<'_, K> {
    fn query(&mut self, query: u8, report: &mut [u8]) -> Result<()> {
        self.diagnostics.queries = self.diagnostics.queries.saturating_add(1);
        self.kernel
            .uvc(self.fd, self.unit, query, report)
            .map_err(|e| Error {
                kind: Kind::UvcIo,
                errno: e.raw_os_error().unwrap_or(libc::EIO),
            })
    }
}
impl<K: Kernel> PropertyIo for Client<'_, K> {
    type Failure = Error;
    fn call(&mut self, write: bool, report: &mut [u8]) -> Result<i32> {
        self.query(if write { 1 } else { 0x81 }, report)?;
        Ok(0)
    }
    fn wait_ms(&mut self) -> Result<()> {
        self.diagnostics.waits = self.diagnostics.waits.saturating_add(1);
        self.kernel.delay_ms().map_err(|e| Error {
            kind: Kind::UvcIo,
            errno: e.raw_os_error().unwrap_or(libc::EIO),
        })
    }
}
impl<K: Kernel> Device<K> {
    pub fn controls_owned(&self) -> bool {
        self.sensor_status.managed
    }
    fn stage(&mut self, operation: u32, argument: u32) {
        self.sensor_status.operation = operation;
        self.sensor_status.argument = argument;
    }
    fn binding(&mut self, sensor: bool) -> Result<Binding> {
        self.stage(1, u32::from(sensor));
        if sensor && self.identity.usb_id.as_deref() != Some("0bb4:0321") {
            return Err(error(Kind::Invalid));
        }
        let parent = self
            .verify(&self.identity.clone())?
            .ok_or_else(|| error(Kind::Identity))?;
        let configuration = self
            .text(&parent.join("bConfigurationValue"))?
            .parse::<u8>()
            .map_err(|_| error(Kind::Invalid))?;
        let raw = self.kernel.usb_descriptors(&parent.join("descriptors"))?;
        let unit = uvc::select(&uvc::extensions(&raw)?, configuration, None)?;
        let fd = self.borrow_fd()?;
        let mut client = Client {
            kernel: &mut self.kernel,
            fd,
            unit: unit.unit,
            diagnostics: &mut self.sensor_status,
        };
        let mut len = [0; 2];
        client.query(0x85, &mut len)?;
        let mut info = [0; 1];
        client.query(0x86, &mut info)?;
        let length = u16::from_le_bytes(len) as usize;
        if !(18..=65535).contains(&length)
            || info[0] & 3 != 3
            || (sensor && !matches!(length, 64 | 384))
        {
            return Err(error(Kind::Invalid));
        }
        self.sensor_status.unit = unit.unit as u32;
        self.sensor_status.length = length as u32;
        Ok(Binding {
            unit: unit.unit,
            length,
            release_pending: false,
            final_disable_pending: false,
            start_stop_pending: false,
            enable_only_pending: false,
        })
    }
    fn exchange(&mut self, b: &Binding, report: &[u8], lower_retry: bool) -> Result<uvc::Exchange> {
        let fd = self.borrow_fd()?;
        let mut client = Client {
            kernel: &mut self.kernel,
            fd,
            unit: b.unit,
            diagnostics: &mut self.sensor_status,
        };
        let reply = uvc::exchange(report, &mut client, lower_retry)?;
        if reply.status != 0 || reply.write_status != 0 {
            return Err(error(Kind::Sensor));
        }
        Ok(reply)
    }
    fn register(&mut self, b: &Binding, address: u8, value: u8) -> Result<()> {
        self.stage(
            if address == 0 && value == 0 { 6 } else { 2 },
            address as u32,
        );
        let reply = self.exchange(b, &uvc::register_report(b.length, address, value)?, false)?;
        if reply.last_marker != 0x56 {
            return Err(error(Kind::Sensor));
        }
        Ok(())
    }
    fn switch(&mut self, b: &Binding, enabled: bool, wait: bool) -> Result<Option<uvc::Exchange>> {
        self.stage(if enabled { 4 } else { 5 }, u32::from(wait));
        let mut report = uvc::stream_report(b.length, enabled)?;
        if wait {
            return Ok(Some(self.exchange(b, &report, false)?));
        }
        let fd = self.borrow_fd()?;
        let mut client = Client {
            kernel: &mut self.kernel,
            fd,
            unit: b.unit,
            diagnostics: &mut self.sensor_status,
        };
        client.query(1, &mut report)?;
        Ok(None)
    }
    /// Full native initialization. Flags: configure1, enable-only2, packing4.
    /// The native owner closes itself after a failed transaction; the returned
    /// primary error remains distinct from recorded cleanup failures.
    pub fn start_facial(&mut self, flags: u32) -> Result<()> {
        if flags & !7 != 0 {
            return Err(error(Kind::Invalid));
        }
        if self.state != State::Open || self.sensor_status.managed {
            return Err(error(Kind::State));
        }
        if flags & 3 != 0 && self.identity.usb_id.as_deref() != Some("0bb4:0321") {
            return Err(error(Kind::Invalid));
        }
        self.sensor_status.managed = true;
        let result = self.start_facial_inner(flags);
        if let Err(e) = result {
            self.sensor_status.error_operation = self.sensor_status.operation;
            self.sensor_status.error_argument = self.sensor_status.argument;
            self.sensor_status.error = Some(e);
            let cleanup = self.close().err();
            self.sensor_status.cleanup_error = cleanup;
            return Err(e);
        }
        Ok(())
    }
    fn start_facial_inner(&mut self, flags: u32) -> Result<()> {
        let configure = flags & 1 != 0;
        if configure {
            let mut b = self.binding(true)?;
            b.release_pending = true;
            b.final_disable_pending = true;
            self.sensor = Some(b.clone());
            for (address, value) in uvc::SETTINGS {
                self.register(&b, address, value)?;
                self.sensor_status.registers_done += 1;
            }
        }
        if flags & 4 != 0 {
            // Match the existing independent packing query: rebind identity,
            // GET_LEN and GET_INFO even if setup already negotiated a control.
            let mode = (|| {
                let b = self.binding(false)?;
                self.stage(3, 0);
                let reply = self.exchange(&b, &uvc::mode_report(b.length)?, true)?;
                reply.validated_mode().ok_or_else(|| error(Kind::Packing))
            })()
            .map_err(|e| Error {
                kind: Kind::Packing,
                errno: e.errno,
            })?;
            self.sensor_status.packing = Some(mode);
        }
        self.stage(7, 0);
        self.prepare()?;
        if flags & 2 != 0 && !configure {
            let mut b = self.binding(true)?;
            b.enable_only_pending = true;
            self.sensor = Some(b.clone());
            self.switch(&b, true, false)?;
        }
        self.stage(8, 0);
        self.start()?;
        if configure {
            self.sensor.as_mut().unwrap().start_stop_pending = true;
            let b = self.sensor.clone().unwrap();
            self.sensor_status.start = self.switch(&b, true, true)?;
        }
        self.stage(0, 0);
        Ok(())
    }
    pub(super) fn controls_before_stop(&mut self) -> Result<()> {
        let Some(b) = self.sensor.as_mut() else {
            return Ok(());
        };
        if !b.start_stop_pending {
            return Ok(());
        }
        b.start_stop_pending = false;
        let b = b.clone();
        self.switch(&b, false, true).map(|_| ())
    }
    pub(super) fn controls_before_unmap(&mut self) -> Result<()> {
        let Some(b) = self.sensor.as_mut() else {
            return Ok(());
        };
        if !b.enable_only_pending {
            return Ok(());
        }
        b.enable_only_pending = false;
        let b = b.clone();
        self.switch(&b, false, false).map(|_| ())
    }
    pub(super) fn controls_after_unmap(&mut self) -> Result<()> {
        let mut first = None;
        if self.sensor.as_ref().is_some_and(|b| b.release_pending) {
            let b = self.sensor.as_mut().unwrap();
            b.release_pending = false;
            let b = b.clone();
            if let Err(e) = self.register(&b, 0, 0) {
                first = Some(e);
            }
        }
        if self
            .sensor
            .as_ref()
            .is_some_and(|b| b.final_disable_pending)
        {
            let b = self.sensor.as_mut().unwrap();
            b.final_disable_pending = false;
            let b = b.clone();
            if let Err(e) = self.switch(&b, false, true) {
                first.get_or_insert(e);
            }
        }
        first.map_or(Ok(()), Err)
    }
}
